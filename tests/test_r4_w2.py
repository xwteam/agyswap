"""第四轮 W2：只在临时 HOME 操作，进程、锁和崩溃测试都用 fake_agy。"""
import contextlib
import ctypes
import errno
import fcntl
import json
import os
from pathlib import Path
import signal
import subprocess
import sys
import time
import unittest
from unittest import mock

from crashkit import run_and_exit_at
from test_agyswap import A, AGYSWAP, B, LEGACY, S, SCOPE, SESSION, UNIFIED, cred
from test_round3 import TxnBase, U


class Lane(TxnBase):
    def setUp(self):
        super().setUp()
        self.d = Path(self.data_dir)
        self.behavior(refresh_on_usage=False)
        self.clear_calls()

    def behavior(self, **kw):
        path = self.path('behavior.json')
        Path(path).write_text(json.dumps(kw))
        self.env['FAKE_AGY_BEHAVIOR'] = os.environ['FAKE_AGY_BEHAVIOR'] = path

    def seed_pair(self, same_path=False):
        before = {LEGACY: json.dumps(cred(A)), SCOPE: 'A-scope'}
        target = ({LEGACY: json.dumps(cred(B)), SCOPE: 'B-scope'} if same_path else
                  {UNIFIED: json.dumps(cred(U, unified=True)), SESSION: ''})
        S.apply_exact(self.home, before)
        S.save_pool({'version': S.POOL_VERSION, 'accounts': [S.new_account(A, before),
                     S.new_account(B if same_path else U, target)]})
        return before, target

    def recover_orphan(self, target, rel):
        # 锁放开时孤儿已刷新，但父进程没核对；不能把新版当成已确认的目标覆盖。
        pending = S.load_journal()
        self.assertEqual(self.run_swap('recover', ok=False).returncode, 1)
        live = self.live_files()
        self.assertEqual(S._tok(live[rel])['access'], S._tok(target[rel])['access'] + '+r')
        self.assertEqual({**live, rel: target[rel]}, target)
        self.assert_hold(pending, rel)
        self.assertEqual(self.acct(1)['files'], target)
        self.run_swap('recover', '--restore')

    def round_trip(self, before, target):
        self.behavior(refresh_on_usage=False)
        self.run_swap('list', '-r')
        self.assertEqual(self.live_files(), before)
        self.assertEqual([a['files'] for a in self.pool()['accounts']], [before, target])
        self.run_swap('use', '2')
        self.assertEqual(self.live_files(), target)
        committed = self.pool()['last_txn']
        self.run_swap('use', '1')
        self.assertNotEqual(self.pool()['last_txn'], committed)
        self.assertEqual(self.live_files(), before)
        self.assertFalse(self.journal_exists())
        self.assertEqual([a['files'] for a in self.pool()['accounts']], [before, target])


@unittest.skipUnless(sys.platform == 'linux', 'Linux 子进程回收')
class Orphan(Lane):
    def kill_switch(self, sig, same_path, auto=False):
        before, target = self.seed_pair(same_path)
        self.behavior(refresh_on_usage=False, per_email={B if same_path else U:
                      dict(sleep_before=0.6, refresh_on_usage=True)})
        self.set_quota(**{A: {'gemini-5h': 0}})
        # 收养并回收假 agy，不能只检查 recover 刚返回那一下。
        libc = ctypes.CDLL(None)
        previous = ctypes.c_int()
        self.assertEqual(libc.prctl(37, ctypes.byref(previous), 0, 0, 0), 0)
        self.assertEqual(libc.prctl(36, 1, 0, 0, 0), 0)
        self.addCleanup(libc.prctl, 36, previous.value, 0, 0, 0)
        argv = ['auto', '--once'] if auto else ['use', '2']
        proc = subprocess.Popen([sys.executable, AGYSWAP, *argv], env=self.env,
                                stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
        child = None
        try:
            deadline = time.monotonic() + 12
            while time.monotonic() < deadline and proc.poll() is None:
                with contextlib.suppress(json.JSONDecodeError):
                    calls = [c['args'] for c in self.agy_calls() if c['home'] == self.home]
                    if calls[-2:] == [['login', '--status'], ['usage', '--json']]:
                        # 日志在读令牌前写；等它读完进入 sleep，再发信号。
                        pids = Path(f'/proc/{proc.pid}/task/{proc.pid}/children').read_text().split()
                        if len(pids) == 1 and Path(f'/proc/{pids[0]}/stat').read_text().split()[2] == 'S':
                            child = int(pids[0])
                            break
                time.sleep(0.01)
            self.assertIsNotNone(child)
            if auto:  # 候选在隔离目录的预查也会刷新，放到现场的是更新后的版本
                target = self.acct(1)['files']
                self.assertEqual(S._tok(target[UNIFIED])['access'], 'ok+r')
            self.assertEqual(self.live_files(), target)
            self.assertTrue(self.journal_exists())
            proc.send_signal(sig)
            self.assertEqual(proc.wait(5), -sig)
            self.recover_orphan(target, LEGACY if same_path else UNIFIED)
            self.assertEqual(self.live_files(), before)
        finally:
            if proc.poll() is None:
                proc.kill()
                proc.wait(5)
            if child:
                os.waitpid(child, 0)
        self.assertEqual(self.live_files(), before, '孤儿 agy 退出后不能把目标又写回来')
        self.assertFalse(self.journal_exists())
        self.assertNotIn('last_txn', self.pool())
        self.assertEqual(self.acct(1)['files'], target)
        self.round_trip(before, target)

    def test_kill_use_same_filename(self):
        self.kill_switch(signal.SIGKILL, True)

    def test_term_use_different_filenames(self):
        self.kill_switch(signal.SIGTERM, False)

    def test_kill_auto_different_filenames(self):
        self.kill_switch(signal.SIGKILL, False, auto=True)


class Coordination(Lane):
    def test_import_home_cannot_sample_partial_switch(self):
        before, target = self.seed_pair()
        alias = Path(self.path('alias'))
        alias.symlink_to(self.home)
        real = S.snapshot
        canonical_home = os.path.realpath(self.home)
        locks = (Path(canonical_home, '.agyswap.lock'), self.d / '.lock')
        samples, contention = [], []
        target_record = self.acct(1)

        def sample(h=None):
            # 只探显式来源快照，不把默认现场检查或隔离验证算进去。
            if h != canonical_home:
                return real(h)
            for lock in locks:
                with lock.open() as fd, self.assertRaises(BlockingIOError):
                    fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
                contention.append(lock)
            snap = real(h)
            samples.append((h, snap.files, snap.problems))
            return snap

        with mock.patch.object(S, 'snapshot', sample):
            rc, out, err = self.call('add', '--from', str(alias))
        self.assertEqual(rc, 0, err)
        self.assertEqual(samples, [(canonical_home, before, [])])
        self.assertEqual(contention, list(locks))
        self.assertIn(f'从 {canonical_home} 导入', out)
        self.assertIn(A, out)
        self.assertEqual(self.emails(), [A, U])
        self.assertEqual(self.acct(0)['files'], before)
        self.assertTrue(self.acct(0)['check_ok'])
        self.assertEqual(self.acct(1), target_record)
        self.assertFalse(self.journal_exists())
        self.assertNotIn('last_txn', self.pool())
        self.assertEqual(self.live_files(), before)
        calls = self.agy_calls()
        self.assertEqual([c['args'] for c in calls], [['login', '--status'], ['usage', '--json']])
        iso = Path(calls[0]['home'])
        self.assertEqual(calls[1]['home'], str(iso))
        self.assertEqual(iso.parent, self.d)
        self.assertTrue(iso.name.startswith('iso-'))
        self.round_trip(before, target)

    def test_second_data_dir_cannot_steal_half_switch(self):
        before, target = self.seed_pair()
        r = run_and_exit_at(['use', '2'], self.env, 'os.unlink', when='after', match_path=self.path(LEGACY))
        self.assertEqual(r.returncode, 77)
        partial = {UNIFIED: target[UNIFIED], SCOPE: 'A-scope'}
        self.assertEqual(self.live_files(), partial)
        journal = Path(S.journal_path()).read_bytes()
        self.clear_calls()
        with mock.patch.dict(os.environ, XDG_DATA_HOME=self.path('other')):
            rc, _, err = self.call('save')
            self.assertFalse(Path(S.pool_path()).exists())
            self.assertEqual(rc, 1)
            self.assertIn(self.data_dir, err)
        self.assertEqual(Path(S.journal_path()).read_bytes(), journal)
        self.assertEqual(self.live_files(), partial)
        self.assertEqual(self.agy_calls(), [])
        self.run_swap('recover')
        self.assertNotIn('last_txn', self.pool())
        self.round_trip(before, target)

    def test_pause_other_dir_never_reports_false_success(self):
        before, target = self.seed_pair()
        self.run_swap('save')
        self.clear_calls()
        with mock.patch.dict(os.environ, AGYSWAP_DIR=self.path('another')):
            rc, out, err = self.call('pause')
            self.assertEqual(rc, 1, out)
            self.assertIn(self.data_dir, err)
            self.assertFalse(Path(S.pause_path()).exists())
        alias = Path(self.path('alias'))
        alias.symlink_to(self.data_dir)
        with mock.patch.dict(os.environ, AGYSWAP_DIR=str(alias)):
            self.assertEqual(self.call('pause')[0], 0)
        self.set_quota(**{A: {'gemini-5h': 0}})
        self.assertIn('暂停', S.auto_cycle(dict(S.CONFIG_DEFAULTS)))
        self.assertEqual(self.agy_calls(), [])
        self.assertEqual(self.live_files(), before)
        self.run_swap('resume')
        self.assertIn('已切换', S.auto_cycle(dict(S.CONFIG_DEFAULTS)))
        self.assertEqual(self.live_files(), target)

    def test_home_lock_survives_pool_lock_replacement(self):
        self.seed_pair()
        with S.pool_lock():
            os.rename(self.d / '.lock', self.d / 'moved')
            with self.assertRaises(S.LockBusy), S.pool_lock(wait=0):
                pass
        with S.pool_lock(wait=0):
            self.assertFalse(self.journal_exists())

    def test_status_cannot_mix_two_switch_epochs(self):
        before, target = self.seed_pair()
        real = S.pool_lock

        @contextlib.contextmanager
        def switch_first(wait=None):
            self.run_swap('use', '2')
            with real(wait):
                yield

        with mock.patch.object(S, 'pool_lock', switch_first):
            rc, out, err = self.call('status')
        self.assertEqual(rc, 0, err)
        self.assertIn('Signed in as ' + U, out)
        self.assertIn('登录的是：' + U, out)
        self.assertNotIn(A, out)
        self.assertEqual(self.live_files(), target)
        self.assertEqual(self.acct(0)['files'], before)
        self.assertFalse(self.journal_exists())

    def test_status_skips_unreadable_or_pending(self):
        before, target = self.seed_pair()
        pool = Path(self.pool_path).read_bytes()
        self.put(SCOPE, 'x' * (S.MAX_AUTH_FILE + 1))
        rc, out, _ = self.call('status')
        self.assertEqual(self.agy_calls(), [])
        self.assertIn('读不完整', out)
        self.assertIn('没去问', out)
        self.assertEqual(rc, 1)
        S.apply_exact(self.home, target)
        journal = self.make_journal(before, U, target)
        rc, out, _ = self.call('status')
        self.assertEqual(self.agy_calls(), [])
        self.assertIn('没做完', out)
        self.assertIn('没去问', out)
        self.assertEqual(rc, 0)
        self.assertEqual(S.load_journal(), journal)
        self.assertEqual(Path(self.pool_path).read_bytes(), pool)
        self.assertEqual(self.live_files(), target)
        self.run_swap('recover')
        self.round_trip(before, target)

    def test_old_default_journal_before_first_binding(self):
        before, target = self.seed_pair()
        journal = self.make_journal(before, U, target)
        S.apply_exact(self.home, {UNIFIED: target[UNIFIED], SCOPE: before[SCOPE]})
        with mock.patch.dict(os.environ, AGYSWAP_DIR=self.path('other')):
            rc, _, err = self.call('save')
            self.assertEqual(rc, 1)
            self.assertIn('recover', err)
            self.assertFalse(Path(S.pool_path()).exists())
        self.assertEqual(S.load_journal(), journal)
        self.assertEqual(self.agy_calls(), [])
        self.run_swap('recover')
        self.assertEqual(self.live_files(), before)

    def test_first_pause_binds_home_not_just_pool(self):
        alias = self.path('same-home')
        os.symlink(self.home, alias)
        other = Path(self.path('other'))
        bound = Path(self.path('.agyswap.data'))
        self.assertFalse(self.d.exists(), '默认目录没有既有池、暂停文件或事务')
        self.assertFalse(bound.is_symlink())
        with mock.patch.dict(os.environ, HOME=alias, AGYSWAP_DIR=str(other)):
            rc, out, err = self.call('pause')
            self.assertEqual(rc, 0, err)
            self.assertIn('已暂停', out)
            self.assertEqual(S.paused_until(), 'forever')
        self.assertEqual(os.readlink(bound), str(other))
        self.assertEqual(os.readlink(other / '.agyswap.home'), os.path.realpath(self.home))
        rc, _, err = self.call('auto', '--once')
        self.assertEqual(rc, 1)
        self.assertIn(str(other), err)
        self.assertFalse(self.d.exists())
        self.assertEqual((other / 'paused').read_text(), 'forever')
        self.assertFalse((other / 'accounts.json').exists())
        self.assertFalse((other / 'switch-journal.json').exists())
        self.assertEqual(self.live_files(), {})
        self.assertEqual(self.agy_calls(), [])

    def test_first_pause_cannot_bypass_existing_default_pool(self):
        before, target = self.seed_pair()
        pool = Path(self.pool_path).read_bytes()
        alias = self.path('same-home')
        os.symlink(self.home, alias)
        other = self.path('other')
        with mock.patch.dict(os.environ, HOME=alias, AGYSWAP_DIR=other):
            rc, _, err = self.call('pause')
            self.assertEqual(rc, 1)
            self.assertIn(self.pool_path, err)
        self.assertFalse(os.path.lexists(other))
        self.assertFalse(os.path.lexists(self.path('.agyswap.data')))
        self.assertFalse((self.d / '.agyswap.home').is_symlink())
        self.assertFalse((self.d / 'paused').exists())
        self.assertFalse(self.journal_exists())
        self.assertEqual(Path(self.pool_path).read_bytes(), pool)
        self.assertEqual([a['files'] for a in self.pool()['accounts']], [before, target])
        self.assertEqual(self.live_files(), before)
        self.assertEqual(self.agy_calls(), [])

    def test_status_changed_while_asking(self):
        before, target = self.seed_pair()
        real = S.login_status

        def changed(*, diagnostic):
            self.assertTrue(diagnostic)
            result = real(diagnostic=diagnostic)
            S.apply_exact(self.home, target)
            return result

        with mock.patch.object(S, 'login_status', changed):
            rc, out, _ = self.call('status')
        self.assertEqual(rc, 1)
        self.assertIn('结果不算', out)
        self.assertNotIn('Signed in as ' + A, out)
        self.assertIn(U, out)
        self.assertEqual(self.acct(0)['files'], before)
        self.assertEqual(self.live_files(), target)

    def test_status_pending_alone_does_not_invoke_agy(self):
        before, target = self.seed_pair()
        S.apply_exact(self.home, target)
        journal = self.make_journal(before, U, target)
        r = self.run_swap('status')
        self.assertEqual(self.agy_calls(), [])
        self.assertIn('没做完', r.stdout)
        self.assertIn('没去问', r.stdout)
        self.assertEqual(S.load_journal(), journal)
        self.assertEqual(self.live_files(), target)

    def test_status_journal_stat_error_does_not_authorize_agy(self):
        self.seed_pair()
        real = os.lstat

        def bad(path, *a, **kw):
            if path == S.journal_path():
                raise OSError(errno.EIO, 'journal stat')
            return real(path, *a, **kw)

        with mock.patch('os.lstat', bad):
            rc, out, err = self.call('status')
        self.assertEqual(self.agy_calls(), [])
        self.assertEqual(rc, 1)
        self.assertIn('journal stat', out + err)


class Copies(Lane):
    def kept(self, target):
        names = self.leftovers('kept-iso-') + self.leftovers('iso-')
        self.assertEqual(len(names), 1)
        d = self.d / names[0]
        self.assertEqual(S._tok((d / UNIFIED).read_text())['access'], 'ok+r')
        self.assertEqual((d / SESSION).read_text(), target[SESSION])
        self.assertTrue((d / S.KEEP_MARK).is_file())
        return d

    def test_oversize_after_refresh(self):
        before, target = self.seed_pair()
        self.behavior(refresh_on_usage=False, per_email={U: dict(refresh_on_usage=True,
                      write_scope_on_usage='x' * (S.MAX_AUTH_FILE + 1))})
        rc, _, err = self.call('list', '-r')
        self.assertEqual(rc, 0, err)
        self.assertEqual(self.acct(1)['last_kind'], 'other')
        self.assertFalse(self.acct(1)['check_ok'])
        self.assertEqual(self.acct(1)['files'], target)
        self.assertEqual((self.kept(target) / SCOPE).stat().st_size, S.MAX_AUTH_FILE + 1)
        self.assertEqual(self.live_files(), before)
        self.round_trip(before, target)

    def eio_after_usage(self, importing):
        before, target = self.seed_pair()
        self.behavior(refresh_on_usage=False, per_email={U: dict(refresh_on_usage=True)})
        source = self.path('source')
        S.apply_exact(source, target)
        real, hit = os.lstat, []

        def eio(path, *a, **kw):
            if (not hit and isinstance(path, str) and path.startswith(str(self.d / 'iso-'))
                    and path.endswith(SCOPE) and len(self.agy_calls()) == 2):
                hit.append(path)
                raise OSError(errno.EIO, 'scope')
            return real(path, *a, **kw)

        pool = self.pool()
        with mock.patch('os.lstat', eio):
            rc, out, err = self.call(*(['add', '--from', source] if importing else ['list', '-r']))
        self.assertEqual(len(hit), 1)
        self.assertEqual(rc, int(importing), out + err)
        self.assertEqual(S.snapshot(source).files, target)
        self.assertEqual(self.acct(1)['files'], target)
        if importing:
            self.assertEqual(self.pool(), pool)
        else:
            self.assertEqual(self.acct(1)['last_kind'], 'other')
        self.kept(target)
        self.round_trip(before, target)

    def test_query_eio(self):
        self.eio_after_usage(False)

    def test_import_eio(self):
        self.eio_after_usage(True)

    def test_refresh_then_explicit_failure(self):
        before, target = self.seed_pair()
        self.behavior(refresh_on_usage=False, per_email={U: dict(refresh_on_usage=True, omit_groups=True)})
        self.assertEqual(self.call('list', '-r')[0], 0)
        self.assertEqual(self.acct(1)['files'], target)
        self.assertFalse(self.acct(1)['check_ok'])
        self.kept(target)
        self.round_trip(before, target)

    def test_import_identity_change_is_not_permission_to_delete(self):
        before, target = self.seed_pair()
        source = self.path('source')
        S.apply_exact(source, target)
        pool, real = self.pool(), S.login_status
        other = {LEGACY: json.dumps(cred(B)), SCOPE: 'foreign'}

        def changed(h):
            result = real(h)
            S.apply_exact(h, other)
            return result

        with mock.patch.object(S, 'login_status', changed):
            rc, _, err = self.call('add', '--from', source)
        self.assertEqual(rc, 1, err)
        self.assertEqual([c['args'] for c in self.agy_calls()], [['login', '--status']])
        self.assertEqual(self.pool(), pool)
        self.assertEqual(self.live_files(), before)
        self.assertEqual(S.snapshot(source).files, target)
        copies = [S.snapshot(str(d)).files for d in self.d.glob('kept-iso-*')]
        self.assertEqual(copies, [other])

    def test_import_refresh_then_refusal_keeps_newer_copy(self):
        _, target = self.seed_pair()
        source = self.path('source')
        S.apply_exact(source, target)
        pool = self.pool()
        self.behavior(refresh_on_usage=True, omit_groups=True)
        rc, _, err = self.call('add', '--from', source)
        self.assertEqual(rc, 1, err)
        self.assertEqual(self.pool(), pool)
        self.assertEqual(S.snapshot(source).files, target)
        self.kept(target)

    def test_marker_lstat_eio(self):
        _, target = self.seed_pair()
        self.behavior(refresh_on_usage=True)
        with mock.patch.object(S, 'save_pool', side_effect=OSError(errno.ENOSPC, 'pool')), \
                mock.patch('os.rename', side_effect=OSError(errno.EIO, 'rename')), self.assertRaises(OSError):
            S.query_account(S.load_pool(), 1)
        d = self.kept(target)
        self.assertTrue(d.name.startswith('iso-'))
        os.utime(d, (1, 1))
        real, hit = os.lstat, []

        def eio(path, *a, **kw):
            if path == str(d / S.KEEP_MARK):
                hit.append(path)
                raise OSError(errno.EIO, 'marker')
            return real(path, *a, **kw)

        with mock.patch('os.lstat', eio):
            S.cleanup_stale()
        self.assertEqual(len(hit), 1)
        self.assertTrue(d.is_dir())
        self.kept(target)

    def test_no_protection_means_no_refresh(self):
        before, target = self.seed_pair()
        self.behavior(refresh_on_usage=True)
        pool, real = self.pool(), open

        def full(path, *a, **kw):
            if isinstance(path, str) and path.endswith(S.KEEP_MARK):
                raise OSError(errno.ENOSPC, 'marker')
            return real(path, *a, **kw)

        with mock.patch('builtins.open', full), mock.patch('os.rename', side_effect=OSError(errno.EIO, 'rename')):
            with self.assertRaises(OSError):
                S.query_account(S.load_pool(), 1)
        self.assertEqual(self.agy_calls(), [])
        self.assertEqual(self.pool(), pool)
        self.assertEqual(self.live_files(), before)
        self.assertEqual(self.leftovers('iso-'), [])
        self.assertEqual(self.acct(1)['files'], target)

    def test_hard_exit_before_pool_write(self):
        before, target = self.seed_pair()
        self.behavior(refresh_on_usage=False, per_email={U: dict(refresh_on_usage=True)})
        r = run_and_exit_at(['list', '-r'], self.env, 'save_pool', nth=2)
        self.assertEqual(r.returncode, 77)
        d = self.kept(target)
        os.utime(d, (1, 1))
        S.cleanup_stale()
        self.assertEqual(self.kept(target), d)
        self.assertIn(d.name, self.run_swap('status').stdout)
        self.assertEqual(self.acct(1)['files'], target)
        self.round_trip(before, target)


class Upgrade(Lane):
    def old(self):
        self.seed_pair()
        self.write_pool(dict(self.pool(), version=2))
        return Path(self.pool_path).read_bytes()

    def test_upgrade_stat_eio_never_skips_backup(self):
        old, real = self.old(), os.stat

        def bad(path, *a, **kw):
            if path == self.pool_path:
                raise OSError(errno.EIO, 'stat')
            return real(path, *a, **kw)

        with mock.patch('os.stat', bad):
            rc, out, err = self.call('list')
        self.assertEqual(rc, 0, out + err)
        self.assertEqual(self.pool()['version'], S.POOL_VERSION)
        backups = list(self.d.glob('accounts.json.before-*'))
        self.assertEqual(len(backups), 1)
        self.assertEqual(backups[0].read_bytes(), old)
        self.run_swap('list')
        self.assertEqual(list(self.d.glob('accounts.json.before-*')), backups)

    def test_upgrade_missing_source_must_stop(self):
        self.old()
        pool = S.load_pool()
        os.unlink(self.pool_path)
        with self.assertRaises(FileNotFoundError):
            S.save_pool(pool)
        self.assertFalse(Path(self.pool_path).exists())
        self.assertTrue(pool['_migrated'])
        self.assertEqual(self.leftovers('accounts.json.before-'), [])
