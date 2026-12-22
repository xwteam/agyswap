"""第六轮各项修正合并之后补的回归。只用临时 HOME 和 fake_agy。

正常切入隔离刷新过的号时也不能证明不同同代现场的版本来源：保留此前的完整组，但反复切换不得累积副本。
"""
import hashlib
import json

import io
import os
import types
from unittest import mock

from test_agyswap import A, B, LEGACY, S, SCOPE, SESSION, UNIFIED, cred
from test_r4_w2 import Lane, U


class SwitchIntoIsolatedRefresh(Lane):
    def check(self, same_path):
        _, target = self.seed_pair(same_path)
        email = B if same_path else U
        key = hashlib.sha256(email.encode()).hexdigest()[:16]
        slot = self.d / f'replaced-isolated-{key}.json'
        self.assertEqual(self.leftovers('replaced-'), [])
        for i in range(3):
            # 隔离查询时 agy 照常刷新令牌，还改写 scope。
            self.behavior(per_email={email: dict(write_scope_on_usage=f'newest-{i}')})
            self.run_swap('list', '-r')
            refreshed = self.acct(1)['files']
            self.assertNotEqual(refreshed, target)
            self.assertIs(self.acct(1).get('isolated_update'), True)
            self.assertEqual(self.leftovers('replaced-'), [slot.name] if i else [])
            self.behavior()
            self.run_swap('use', '2')
            live = self.live_files()
            self.assertNotEqual(live, refreshed)  # agy 以目标身份查额度时又刷新了一次
            self.assertEqual(self.acct(1)['files'], live)
            self.assertNotIn('isolated_update', self.acct(1))
            self.assertEqual(self.leftovers('replaced-'), [slot.name])
            self.assertEqual(json.loads(slot.read_bytes())['files'], refreshed)
            self.assertFalse(self.journal_exists())
            self.run_swap('use', '1')
            self.run_swap('list')
            self.assertEqual(self.acct(0)['files'], self.live_files())
            self.assertNotIn('isolated_update', self.acct(1))
            self.assertEqual(self.leftovers('replaced-'), [slot.name])
            self.assertEqual(json.loads(slot.read_bytes())['files'], refreshed)

    def test_unified_target(self):
        self.check(False)

    def test_legacy_target_with_scope(self):
        self.check(True)


class ProcScanNoise(Lane):
    """找正在运行的 agy：读不了 exe 的进程到处都是（别的用户的、自己名下受保护的），
    不能因此每次都提醒「有进程状态未知」；只有可能真是 agy 的才提醒。"""

    def scan(self, error, owner, comm='systemd'):
        ls, link, st, op = os.listdir, os.readlink, os.stat, open

        def names(path):
            return ['9000003'] if path == '/proc' else ls(path)

        def exe(path, *a, **kw):
            if path == '/proc/9000003/exe':
                raise error
            return link(path, *a, **kw)

        def stat(path, *a, **kw):
            if path == '/proc/9000003':
                if owner is None:
                    raise FileNotFoundError(path)
                return types.SimpleNamespace(st_uid=owner)
            return st(path, *a, **kw)

        def opener(path, *a, **kw):
            if path == '/proc/9000003/comm':
                if isinstance(comm, BaseException):
                    raise comm
                return io.StringIO(comm + '\n')
            return op(path, *a, **kw)

        with mock.patch('os.listdir', names), mock.patch('os.readlink', exe), \
                mock.patch('os.stat', stat), mock.patch('builtins.open', opener):
            return S.running_agy_pids()

    def test_other_users_process_is_not_unknown(self):
        self.assertEqual(self.scan(PermissionError(13, 'denied'), os.geteuid() + 1), ([], False))

    def test_vanished_process_or_kernel_thread_is_not_unknown(self):
        self.assertEqual(self.scan(FileNotFoundError(2, 'gone'), os.geteuid()), ([], False))
        self.assertEqual(self.scan(PermissionError(13, 'denied'), os.geteuid(), FileNotFoundError(2, 'gone')),
                         ([], False))

    def test_own_protected_process_with_other_name_is_not_unknown(self):
        for name in ('systemd', 'sshd', '(sd-pam)', 'gpg-agent'):
            self.assertEqual(self.scan(PermissionError(13, 'denied'), os.geteuid(), name), ([], False), name)

    def test_own_unreadable_process_that_may_be_agy_is_unknown(self):
        agy = os.path.basename(os.path.realpath(self.env['AGYSWAP_AGY']))[:15]
        self.assertEqual(self.scan(PermissionError(13, 'denied'), os.geteuid(), agy), ([], True))
        self.assertEqual(self.scan(OSError(5, 'io'), os.geteuid(), agy), ([], True))
        # 名字读不出、或连属主都查不出：保守按未知算
        self.assertEqual(self.scan(PermissionError(13, 'denied'), os.geteuid(), OSError(5, 'io')), ([], True))
        self.assertEqual(self.scan(PermissionError(13, 'denied'), None), ([], True))


class UndoRelookNeedsTargetLogin(Lane):
    """切换验证途中被打断，撤回之前会补看一眼现场，当作「目标期间的样子」——只有现场还是目标这一次登录时才能这样用。
    旧号的会话这时把自己的令牌和附属文件写了回来（现场成了两次登录混着）：补看到的不能算这次切换放的，撤回必须停手。
    （最终版全量变异复跑时发现这条判断没有可靠的测试：把它改成「不管现场是谁都拿来用」，旧会话写回来的东西会被盖掉。）"""

    def test_interrupted_verification_after_old_session_writeback_is_left_alone(self):
        before, target = self.seed_pair()  # A：老文件名令牌 + scope；U：新版令牌 + 空 session
        self.behavior(refresh_on_usage=False)
        back = {LEGACY: json.dumps(cred(A, access='旧会话刷新过')), SCOPE: '旧会话写回来的 scope'}
        self.assertTrue(S.same_login({LEGACY: back[LEGACY]}, before))
        real, hits = S._run_agy, []

        def run(args, *rest, **kw):
            result = real(args, *rest, **kw)
            live = self.live_files()
            if args[:1] == ['usage'] and UNIFIED in live and LEGACY not in live:
                hits.append(live)
                for rel, value in back.items():  # 目标的额度查询刚返回、还没核对：旧号会话写回，随即被打断
                    self.put(rel, value)
                raise KeyboardInterrupt
            return result

        with mock.patch.object(S, '_run_agy', run):
            rc, out, err = self.call('use', '2')
        self.assertEqual(hits, [target], '注入时现场正好是放进去的目标那一组')
        self.assertEqual(rc, 130, out + err)
        self.assertIn('agyswap recover', out + err)
        self.assertNotIn('已切换到', out + err)
        scene = {**target, **back}
        self.assertEqual(self.live_files(), scene, '旧会话写回来的令牌和 scope 一个字节都不能动')
        self.assertTrue(self.journal_exists())
        self.assertNotIn('last_txn', self.pool())
        self.assertEqual([a['files'] for a in self.pool()['accounts']], [before, target])
        # 下一条普通命令也停在这里
        rc, out, err = self.call('list')
        self.assertEqual(rc, 1, out + err)
        self.assertIn('需人工了结', out + err)
        self.assertEqual(self.live_files(), scene)
        self.assertTrue(self.journal_exists())
        # 人来了结：回到切换前，现场先另存
        rc, out, err = self.call('recover', '--restore')
        self.assertEqual(rc, 0, out + err)
        self.assertEqual(self.live_files(), before)
        self.assertFalse(self.journal_exists())
        saved = [json.loads((self.d / n).read_text())['files'] for n in self.leftovers('replaced-')]
        self.assertIn(scene, saved, '了结之前的现场（含旧会话写回的两份）要有留底')
