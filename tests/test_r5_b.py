"""第五轮 B：每例独立 HOME；除 /proc 枚举那条拿 bash 当替身程序外只启动 fake_agy。"""
import contextlib
import ctypes
import errno
import fcntl
import json
import os
from pathlib import Path
import shutil
import signal
import subprocess
import sys
import time
from unittest import mock

from crashkit import run_and_exit_at
from test_agyswap import A, AGYSWAP, B, LEGACY, S, SCOPE, SESSION, UNIFIED, cred
from test_r4_w2 import Lane, U


class Imports(Lane):
    def backups(self):
        return [json.loads(p.read_bytes()) for p in self.d.glob('replaced-*.json')]

    def test_a1_reimport_after_switch(self):
        before, target = self.seed_pair()
        src = self.path('source')
        S.apply_exact(src, target)
        self.run_swap('add', '--from', src)
        self.behavior(refresh_on_usage=False, per_email={U: dict(write_scope_on_usage='U-new')})
        self.run_swap('use', '2')
        updated = dict(target, **{SCOPE: 'U-new'})
        self.assertIn('没收进池', self.run_swap('list').stdout)
        self.assertEqual(self.acct(1)['files'], target)
        self.assertEqual(self.live_files(), updated)
        self.run_swap('save')
        self.run_swap('use', '1')
        self.assertEqual(self.acct(1)['files'], updated)
        self.behavior(refresh_on_usage=False)
        r = self.run_swap('add', '--from', src)
        self.run_swap('use', '2')
        self.assertEqual(self.live_files(), target)  # 不拼两代附件
        self.assertIn(updated, [b['files'] for b in self.backups()])
        self.assertIn('同一次登录', r.stdout)
        self.run_swap('use', '1')
        self.assertEqual(self.live_files(), before)

    def test_a1_import_refreshed_copy_then_live_sync(self):
        before, target = self.seed_pair()
        self.behavior(refresh_on_usage=False, write_scope_on_usage='A-new')
        r = self.run_swap('add', '--from', self.home)
        updated = dict(before, **{SCOPE: 'A-new'})
        self.assertEqual(self.acct(0)['files'], updated)
        self.assertEqual(self.live_files(), before)
        self.behavior(refresh_on_usage=False)
        self.assertIn('没收进池', self.run_swap('list').stdout)
        self.assertEqual(self.acct(0)['files'], updated)
        self.run_swap('use', '2')
        self.assertEqual(self.live_files(), target)
        self.assertEqual([a['files'] for a in self.pool()['accounts']], [updated, target])
        self.assertIn(before, [b['files'] for b in self.backups()])
        self.run_swap('use', '1')
        self.assertEqual(self.live_files(), updated)
        self.assertNotIn('就是这一份', r.stdout)

    def test_a3_source_symlink_dotdot(self):
        self.set_live(cred(A))
        child = Path(self.home, 'child')
        (child / 'inner').mkdir(parents=True)
        alias = Path(self.home, 'alias')
        alias.symlink_to(child / 'inner')
        files = {LEGACY: json.dumps(cred(B))}
        S.apply_exact(str(child), files)
        self.run_swap('add', '--from', str(alias / '..'))
        self.run_swap('list')
        self.assertEqual(self.emails(), [B])
        self.run_swap('use', '1')
        self.assertEqual(self.live_files(), files)

    def test_source_alias_sample_under_both_locks(self):
        before, target = self.seed_pair()
        alias = Path(self.home, 'alias')
        alias.symlink_to(self.home)
        original = S.snapshot
        samples = []

        def sample(h=None):
            if h == os.path.realpath(self.home):
                samples.append(h)
                for lock in (Path(self.home, '.agyswap.lock'), self.d / '.lock'):
                    with lock.open() as fd, self.assertRaises(BlockingIOError):
                        fcntl.flock(fd, fcntl.LOCK_SH | fcntl.LOCK_NB)
            return original(h)

        with mock.patch.object(S, 'snapshot', sample):
            rc, _, err = self.call('add', '--from', str(alias))
        self.assertEqual(rc, 0, err)
        self.assertEqual(samples, [os.path.realpath(self.home)])
        self.round_trip(before, target)

    def test_b3_switch_while_import_verifies(self):
        before, target = self.seed_pair()
        original = S.query_usage
        hits = []
        def interleave(h=None):
            result = original(h)
            self.behavior(refresh_on_usage=False, per_email={A: dict(
                write_scope_on_usage='A-new', refresh_on_usage=True)})
            hits.append(self.run_swap('use', '2').stdout)
            return result
        with mock.patch.object(S, 'query_usage', interleave):
            rc, _, err = self.call('add', '--from', self.home)
        self.behavior(refresh_on_usage=False)
        self.run_swap('list')
        self.assertEqual(self.live_files(), target)
        self.run_swap('use', '1')
        self.assertEqual(rc, 1, err)
        self.assertIn('池', err)
        self.assertIn('重新', err)
        out, = hits
        backup, = self.leftovers('replaced-unadopted-')
        self.assertIn(backup, out)
        kept = self.acct(0)['files']
        tok = json.loads(kept[LEGACY])
        self.assertEqual(tok['token']['access_token'], 'ok+r')
        self.assertEqual(tok['token']['refresh_token'], json.loads(before[LEGACY])['token']['refresh_token'])
        self.assertEqual(kept, {**before, LEGACY: kept[LEGACY]})
        self.assertEqual(self.live_files(), kept)
        self.assertEqual(self.backups()[0]['files'], {**kept, SCOPE: 'A-new'})


class Paths(Lane):
    def test_a2_foreign_and_live_home(self):
        before, target = self.seed_pair()
        for name in ('iso-user', 'probe-user', 'iso-home'):
            p = self.d / name
            S.apply_exact(str(p), before)
            os.utime(p, (1, 1))
        h = str(self.d / 'iso-home')
        (self.d / '.agyswap.home').symlink_to(h)  # 人工确认自定义旧池的原 HOME
        with mock.patch.dict(os.environ, HOME=h, AGYSWAP_DIR=str(self.d)):
            rc, _, err = self.call('list')
            self.assertEqual(S.snapshot(h).files, before)
            self.assertEqual(rc, 0, err)
            out = self.call('status')[1]
            for name in ('iso-user', 'probe-user', 'iso-home'):
                self.assertEqual(S.snapshot(str(self.d / name)).files, before)
                self.assertIn(name, out)
            self.assertEqual(self.acct(1)['files'], target)

    def test_a2_only_created_unprotected_directories_expire(self):
        before, target = self.seed_pair()
        # 在创建记号写完、留存记号写入前硬退出，模拟确定可删的目录。
        r = run_and_exit_at(['list', '-r'], self.env, '_seed_install_id')
        self.assertEqual(r.returncode, 77)
        own, = self.d.glob('iso-*')
        copied = self.d / 'iso-copied'
        shutil.copytree(own, copied)
        for path in (own, copied):
            os.utime(path, (1, 1))
        self.run_swap('list')
        self.assertFalse(own.exists())
        self.assertTrue(copied.exists())
        self.assertIn(copied.name, self.run_swap('status').stdout)
        self.round_trip(before, target)

    def test_a2_never_delete_auth_ancestor(self):
        before, _ = self.seed_pair()
        self.run_swap('list')
        with S.isolated_home({}) as iso:
            root = Path(iso.path)
            (root / S.KEEP_MARK).unlink()
            old = Path(self.home, '.config')
            old.rename(root / 'config')
            old.symlink_to(root / 'config')
            os.utime(root, (1, 1))
            self.assertIn('绑定', self.run_swap('list', ok=False).stderr)
            S.cleanup_stale()  # 即使绕开入口拒绝，祖先也不可删
            self.assertEqual(self.live_files(), before)
            self.assertTrue(root.exists())
            old.unlink()
            (root / 'config').rename(old)

    def test_b6_legacy_copy_survives_upgrade(self):
        before, target = self.seed_pair()
        self.write_pool(dict(self.pool(), version=2))
        old = Path(self.pool_path).read_bytes()
        refreshed = {UNIFIED: json.dumps(cred(U, unified=True, access='ok+r+r')), SESSION: ''}
        legacy = self.d / 'iso-legacy'
        S.apply_exact(str(legacy), refreshed)
        os.utime(legacy, (1, 1))
        self.run_swap('list', '--cached')
        out = self.run_swap('status').stdout
        self.run_swap('list')
        self.assertEqual(S.snapshot(str(legacy)).files, refreshed)
        self.assertIn(legacy.name, out)
        self.assertEqual([p.read_bytes() for p in self.d.glob('accounts.json.before-*')], [old])
        self.round_trip(before, target)
        self.assertEqual(S.snapshot(str(legacy)).files, refreshed)

    def test_b4_other_home_cannot_clear_half_switch(self):
        before, target = self.seed_pair()
        r = run_and_exit_at(['use', '2'], self.env, 'os.unlink', when='after', match_path=self.path(LEGACY))
        self.assertEqual(r.returncode, 77)
        journal = Path(S.journal_path()).read_bytes()
        other = Path(self.home, 'other')
        other.mkdir()
        with mock.patch.dict(os.environ, HOME=str(other), AGYSWAP_DIR=str(self.d)):
            rc, _, err = self.call('list')
        self.assertEqual(rc, 1, err)
        self.assertEqual(Path(S.journal_path()).read_bytes(), journal)
        self.assertFalse((other / '.agyswap.data').is_symlink())
        self.run_swap('list')
        self.round_trip(before, target)

    def test_b4_unbound_custom_journal_needs_home_confirmation(self):
        before, target = self.seed_pair()
        j = self.make_journal(before, U, target)
        other = self.path('other')
        S.apply_exact(other, target)
        with mock.patch.dict(os.environ, HOME=other, AGYSWAP_DIR=str(self.d)):
            rc, _, err = self.call('recover')
        self.assertEqual(rc, 1, err)
        self.assertEqual(S.snapshot(other).files, target)
        self.assertEqual(S.load_journal(), j)
        self.run_swap('recover')
        self.round_trip(before, target)

    def test_b4_other_home_cannot_recover(self):
        before, target = self.seed_pair()
        r = run_and_exit_at(['use', '2'], self.env, '_verify_target')
        self.assertEqual(r.returncode, 77)
        other = self.path('other')
        S.apply_exact(other, target)
        with mock.patch.dict(os.environ, HOME=other, AGYSWAP_DIR=str(self.d)):
            rc, _, err = self.call('recover')
        self.assertEqual(S.snapshot(other).files, target)
        self.assertEqual(rc, 1, err)
        self.assertTrue(self.journal_exists())
        alias = self.path('alias')
        os.symlink(self.home, alias)
        with mock.patch.dict(os.environ, HOME=alias):
            self.assertEqual(self.call('recover')[0], 0)
        self.round_trip(before, target)

    def test_d4_data_symlink_dotdot(self):
        hop = Path(self.home, 'hop')
        child = Path(self.home, 'other', 'inner')
        child.mkdir(parents=True)
        hop.symlink_to(child)
        bound, wrong = child.parent / 'd', Path(self.home, 'd')
        wrong.mkdir()
        bound.mkdir()
        before = {LEGACY: json.dumps(cred(A))}
        S.apply_exact(self.home, before)
        old = json.dumps({'version': 2, 'accounts': [S.new_account(A, before),
                          S.new_account(B, {LEGACY: json.dumps(cred(B))})]}).encode()
        (bound / 'accounts.json').write_bytes(old)
        self.env['AGYSWAP_DIR'] = str(hop / '..' / 'd')
        self.assertIn('未绑定', self.run_swap('list', '-r', ok=False).stderr)
        self.assertEqual((bound / 'accounts.json').read_bytes(), old)
        (bound / '.agyswap.home').symlink_to(self.home)
        self.run_swap('list', '-r')
        self.assertEqual(os.readlink(self.path('.agyswap.data')), str(bound))
        self.assertEqual(os.readlink(bound / '.agyswap.home'), os.path.realpath(self.home))
        self.assertEqual(list(bound.glob('iso-*')), [])
        self.run_swap('rm', '-y', '2')
        out = self.run_swap('status').stdout
        self.assertEqual(list(wrong.iterdir()), [])
        self.assertEqual([p.read_bytes() for p in bound.glob('accounts.json.before-*')], [old])
        self.assertEqual([json.loads(p.read_bytes())['email'] for p in bound.glob('replaced-*')], [B])
        self.assertIn('accounts.json.before-', out)

    def test_d5_first_status_wrong_xdg(self):
        self.seed_pair()
        self.write_pool(dict(self.pool(), version=2))
        with mock.patch.dict(os.environ, XDG_DATA_HOME=self.path('other')):
            rc, _, err = self.call('status')
        self.assertFalse(os.path.lexists(self.path('.agyswap.data')))
        self.assertEqual(rc, 1, err)
        self.assertIn('accounts.json', err)
        self.run_swap('list', '--cached')
        self.assertEqual(self.pool()['version'], 2)
        self.run_swap('list')
        self.assertEqual(self.pool()['version'], 5)

    def test_m08_default_pause_alone(self):
        self.d.mkdir(parents=True)
        Path(S.pause_path()).write_text('forever')
        with mock.patch.dict(os.environ, AGYSWAP_DIR=self.path('elsewhere')):
            rc, _, err = self.call('status')
        self.assertEqual(rc, 1, err)
        self.assertIn('paused', err)
        self.assertFalse(os.path.lexists(self.path('.agyswap.data')))
        self.assertIn('暂停', self.run_swap('auto', '--once').stdout)
        self.assertEqual(self.agy_calls(), [])

    def test_d6_not_a_directory(self):
        before, target = self.seed_pair()
        parent = Path(self.home, S.CONF_DIR)
        saved = parent.rename(parent.with_name('saved'))
        parent.write_text('not a directory')
        out = self.run_swap('list').stdout
        self.assertEqual(self.acct(0)['files'], before)
        self.assertIn('读不完整', out)
        self.assertEqual(self.agy_calls(), [])
        parent.unlink()
        saved.rename(parent)
        self.round_trip(before, target)

    def test_d7_empty_or_missing_home(self):
        for val in ('', None, 'relative'):
            with self.subTest(val=val), mock.patch.dict(os.environ):
                if val is None:
                    del os.environ['HOME']
                else:
                    os.environ['HOME'] = val
                # 旧版可能回退到真实用户目录，绝不允许进入绑定检查。
                with mock.patch.object(S, '_check_binding'), self.assertRaisesRegex(S.SwapError, 'HOME'):
                    S.check_env()


class State(Lane):
    def test_c1_dangling_pause(self):
        before, target = self.seed_pair()
        self.set_quota(**{A: {'gemini-5h': 0}})
        Path(S.pause_path()).symlink_to('missing')
        for _ in range(2):
            self.assertIn('暂停', self.run_swap('auto', '--once').stdout)
            self.assertEqual(self.agy_calls(), [])
            self.assertEqual(self.live_files(), before)
        self.run_swap('resume')
        self.run_swap('auto', '--once')
        self.assertEqual(self.live_files(), target)
        self.run_swap('use', '1')
        self.assertEqual(self.live_files(), before)

    def test_c1_pause_wins_final_gate(self):
        before, _ = self.seed_pair()
        self.set_quota(**{A: {'gemini-5h': 0}})
        query, fopen = S.query_usage, open
        queries, injected = [], []
        def ask(h=None):
            result = query(h)
            if not h:
                queries.append(result)
                if len(queries) == 2:
                    self.run_swap('pause')
            return result
        def faulty(path, *a, **kw):
            if path == S.pause_path() and len(queries) == 2 and not injected:
                injected.append(self.journal_exists())
                raise FileNotFoundError(errno.ENOENT, 'once')
            return fopen(path, *a, **kw)
        with mock.patch.object(S, 'query_usage', ask), mock.patch('builtins.open', faulty):
            msg = S.auto_cycle(dict(S.CONFIG_DEFAULTS))
        self.assertEqual(injected, [False])
        self.assertEqual(self.live_files(), before, msg)
        self.assertNotIn('last_txn', self.pool())
        self.assertIn('暂停', self.run_swap('auto', '--once').stdout)

    def test_d1_status_identity(self):
        before, target = self.seed_pair()
        for files, email, rc in [(before, A.upper(), 0), (before, B, 1), ({}, B, 1),
                                 ({**before, **target}, B, 1), ({LEGACY: json.dumps(cred(''))}, B, 1)]:
            with self.subTest(files=list(files), email=email):
                S.apply_exact(self.home, files)
                self.behavior(status_stdout=f'Signed in as {email} (Google OAuth).', status_exit_code=0)
                actual, out, err = self.call('status')
                self.assertEqual(actual, rc, out + err)
                if rc:
                    self.assertIn('不一致', out)
                self.assertEqual(self.live_files(), files)
        S.apply_exact(self.home, before)
        self.round_trip(before, target)

    def test_d2_unknown_overrides_busy(self):
        before, _ = self.seed_pair()
        lstat = os.lstat
        path = S.journal_path()
        def faulty(p, *a, **kw):
            if p == path:
                raise OSError(errno.EIO, 'journal')
            return lstat(p, *a, **kw)
        for files in (before, {}):
            S.apply_exact(self.home, files)
            with mock.patch.object(S, 'pool_lock', side_effect=S.LockBusy()), mock.patch('os.lstat', faulty):
                rc, out, _ = self.call('status')
            self.assertIn(S.JOURNAL_UNKNOWN, out)
            self.assertEqual(rc, 1, out)
            self.assertEqual(self.agy_calls(), [])

    def test_m12_pending_no_token(self):
        before, target = self.seed_pair()
        S.apply_exact(self.home, {SCOPE: 'remains'})
        j = self.make_journal(before, U, target)
        self.assertIn('没去问', self.run_swap('status').stdout)
        self.assertEqual(self.agy_calls(), [])
        self.assertEqual(S.load_journal(), j)
        self.assertEqual(self.live_files(), {SCOPE: 'remains'})

    def test_d3_fsync_before_publication_then_directory_before_pool(self):
        self.seed_pair()
        self.run_swap('status')
        self.write_pool(dict(self.pool(), version=2))
        original = Path(self.pool_path).read_bytes()
        sync, link, replace = os.fsync, os.link, os.replace
        events, synced = [], {}

        def trace_sync(fd):
            path = Path(os.readlink(f'/proc/self/fd/{fd}'))
            if path == self.d:
                events.append('directory')
            elif path.parent == self.d:
                synced[path] = path.read_bytes()
            return sync(fd)

        def publish(src, dst):
            self.assertFalse(Path(dst).exists())
            self.assertEqual(synced.get(Path(src)), Path(src).read_bytes())
            if Path(dst).name.startswith('replaced-'):
                self.assertEqual(json.loads(synced[Path(src)])['email'], U)
            else:
                self.assertEqual(synced[Path(src)], original)
            events.append('publish')
            return link(src, dst)

        def write(src, dst):
            if dst == self.pool_path:
                events.append('pool')
            return replace(src, dst)

        with mock.patch('os.fsync', trace_sync), mock.patch('os.link', publish), mock.patch('os.replace', write):
            for argv in [('list',), ('rm', '-y', '2')]:
                events.clear()
                rc, _, err = self.call(*argv)
                self.assertEqual(rc, 0, err)
                self.assertEqual(events, ['publish', 'directory', 'pool', 'directory'])

    def test_d3_crash_before_writing_backup(self):
        self.seed_pair()
        self.write_pool(dict(self.pool(), version=2))
        old = Path(self.pool_path).read_bytes()
        r = run_and_exit_at(['list'], self.env, 'tempfile.mkstemp', when='after')
        self.assertEqual(r.returncode, 77)
        self.assertEqual(Path(self.pool_path).read_bytes(), old)
        out = self.run_swap('status').stdout
        incomplete = list(self.d.glob('accounts.json.before-*'))
        self.run_swap('list')
        self.assertEqual([p.read_bytes() for p in self.d.glob('accounts.json.before-*')], [old])
        self.assertEqual(incomplete, [])
        self.assertNotIn('升级前的旧账号池备份', out)


class Processes(Lane):
    def interrupt(self, mode, same_path=False):
        before, target = self.seed_pair(same_path)
        self.write_pool(dict(self.pool(), version=2))
        self.set_quota(**{A: {'gemini-5h': 0}})
        self.behavior(refresh_on_usage=False, per_email={B if same_path else U:
                      dict(sleep_before=0.35, refresh_on_usage=True)})
        src = self.path('source')
        S.apply_exact(src, target)
        cli = {'use': ['use', '2'], 'auto': ['auto', '--once'], 'add': ['add', '--from', src]}[mode]
        children = []
        enter = subprocess.Popen.__enter__
        def interrupt_at_enter(proc):
            if proc.args[1:] == ['usage', '--json'] and (mode == 'add' or self.journal_exists()):
                children.append(proc)
                # fake_agy 在读完令牌后 sleep；等在内核的 nanosleep 上再中断交接。
                self.wait_sleep(proc.pid)
                os.kill(os.getpid(), signal.SIGTERM if mode == 'auto' else signal.SIGINT)
            return enter(proc)
        orig_term = signal.getsignal(signal.SIGTERM)
        try:
            with mock.patch.object(subprocess.Popen, '__enter__', interrupt_at_enter):
                if mode == 'auto':
                    with self.assertRaises(SystemExit) as exc:
                        self.call(*cli)
                    self.assertEqual(exc.exception.code, 0)
                else:
                    self.assertEqual(self.call(*cli)[0], 130)
            alive = [p.pid for p in children if p.poll() is None]
        finally:
            signal.signal(signal.SIGTERM, orig_term)
            for child in children:
                child.communicate(timeout=5)
        self.assertEqual(len(children), 1)
        if mode == 'add':
            self.assertEqual(list(self.d.glob('iso-*')), [])
            kept, = self.d.glob('kept-iso-*')
            os.utime(kept, (1, 1))
            self.run_swap('list')
            self.assertEqual(S.snapshot(str(kept)).files, target)
        elif mode == 'auto':
            target = self.acct(1)['files']
            self.assertIn('ok+r', target[LEGACY if same_path else UNIFIED])
        self.assertEqual(self.live_files(), before)
        self.assertFalse(self.journal_exists())
        self.assertEqual(alive, [])
        self.round_trip(before, target)

    def wait_sleep(self, pid):
        deadline = time.monotonic() + 4
        while time.monotonic() < deadline:
            if 'nanosleep' in Path(f'/proc/{pid}/wchan').read_text():
                return
            time.sleep(0.003)
        self.fail('假 agy 没有进入 sleep')

    def test_unconfirmed_wait_leaves_journal_for_recover(self):
        before, target = self.seed_pair()
        # 在独立管理进程中模拟回收结果丢失，不能让 os._exit 结束测试进程。
        code = '''
import os, runpy, subprocess, sys
parent = subprocess.Popen
class LostWait(parent):
    def communicate(self, *a, **kw):
        if self.args[1:] == ['usage', '--json'] and os.path.exists(sys.argv[1]):
            raise KeyboardInterrupt
        return super().communicate(*a, **kw)
    def wait(self, *a, **kw):
        rc = super().wait(*a, **kw)
        if rc < 0:
            self.returncode = None
            raise OSError('wait failed')
        return rc
subprocess.Popen = LostWait
main = runpy.run_path(sys.argv[2])['main']
sys.exit(main(['use', '2']))
'''
        self.behavior(refresh_on_usage=False, per_email={U: dict(sleep_before=0.2)})
        r = subprocess.run([sys.executable, '-c', code, S.journal_path(), AGYSWAP],
                           env=self.env, capture_output=True, text=True, timeout=10)
        self.assertEqual(r.returncode, 1, r.stderr)
        self.assertIn('无法确认', r.stderr)
        self.assertTrue(self.journal_exists())
        self.assertEqual(self.live_files(), target)
        self.run_swap('recover')
        self.round_trip(before, target)

    def test_b1_interrupt_use(self):
        self.interrupt('use')

    def test_b1_term_auto(self):
        self.interrupt('auto', same_path=True)

    def test_b5_interactive_interrupt_while_registering(self):
        self.seed_pair()
        self.behavior(sleep_before=0.35)
        enter = subprocess.Popen.__enter__
        children = []
        def interrupt(proc):
            children.append(proc)
            self.wait_sleep(proc.pid)
            os.kill(os.getpid(), signal.SIGINT)
            return enter(proc)
        try:
            with mock.patch.object(subprocess.Popen, '__enter__', interrupt):
                rc, _, _ = self.call('add')
            self.assertEqual(rc, 130)
            self.assertEqual(len(children), 1)
            self.assertEqual(children[0].poll(), -signal.SIGKILL)
            self.assertEqual(list(self.d.glob('login-*')), [])
        finally:
            for child in children:
                if child.poll() is None:
                    child.kill()
                child.wait(5)

    def test_b5_interrupt_import(self):
        self.interrupt('add')

    def orphan(self, closed):
        before, target = self.seed_pair()
        self.behavior(refresh_on_usage=False, per_email={U: dict(sleep_before=0.7, refresh_on_usage=True)})
        libc = ctypes.CDLL(None)
        old = ctypes.c_int()
        self.assertEqual(libc.prctl(37, ctypes.byref(old), 0, 0, 0), 0)
        self.assertEqual(libc.prctl(36, 1, 0, 0, 0), 0)
        self.addCleanup(libc.prctl, 36, old.value, 0, 0, 0)
        code = 'import os,runpy,sys; [os.close(n) for n in ' + repr(closed) + ']; sys.argv.pop(0); runpy.run_path(sys.argv[0],run_name="__main__")'
        parent = subprocess.Popen([sys.executable, '-c', code, AGYSWAP, 'use', '2'], env=self.env,
                                  stdin=subprocess.DEVNULL, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
        child = None
        try:
            deadline = time.monotonic() + 8
            while time.monotonic() < deadline and parent.poll() is None:
                with contextlib.suppress(json.JSONDecodeError, FileNotFoundError):
                    if [c['args'] for c in self.agy_calls()][-2:] == [['login', '--status'], ['usage', '--json']]:
                        children = Path(f'/proc/{parent.pid}/task/{parent.pid}/children').read_text().split()
                        if len(children) == 1:
                            child = int(children[0])
                            break
                time.sleep(0.005)
            self.assertIsNotNone(child)
            self.wait_sleep(child)
            parent.kill()
            self.assertEqual(parent.wait(5), -signal.SIGKILL)
            held = []
            for path in (Path(self.home, '.agyswap.lock'), self.d / '.lock'):
                with path.open() as fd:
                    try:
                        fcntl.flock(fd, fcntl.LOCK_SH | fcntl.LOCK_NB)
                    except BlockingIOError:
                        held.append(path.name)
            self.recover_orphan(target, UNIFIED)
        finally:
            if parent.poll() is None:
                parent.kill()
                parent.wait(5)
            if child:
                os.waitpid(child, 0)
        self.assertEqual(held, ['.agyswap.lock', '.lock'])
        self.assertEqual(self.live_files(), before)
        self.assertFalse(self.journal_exists())
        self.round_trip(before, target)

    def test_b2_closed_standard_fds(self):
        for closed in ((0, 1), (1, 2), (0,)):
            with self.subTest(closed=closed):
                self.clear_calls()
                self.orphan(closed)

    def test_m07_both_locks_inherited(self):
        self.orphan(())

    def test_m03_status_exclusive(self):
        before, _ = self.seed_pair()
        self.behavior(refresh_on_usage=False, sleep_before=0.6)
        with subprocess.Popen([sys.executable, AGYSWAP, 'status'], env=self.env,
                              stdout=subprocess.PIPE, stderr=subprocess.PIPE) as first:
            deadline = time.monotonic() + 5
            while time.monotonic() < deadline and not self.agy_calls():
                time.sleep(0.005)
            self.assertEqual(len(self.agy_calls()), 1)
            busy = []
            for path in (Path(self.home, '.agyswap.lock'), self.d / '.lock'):
                with path.open() as fd:
                    try:
                        fcntl.flock(fd, fcntl.LOCK_SH | fcntl.LOCK_NB)
                    except BlockingIOError:
                        busy.append(path.name)
            # 另一条真实 status 直到第一条现场查询结束才可以问 agy。
            with subprocess.Popen([sys.executable, AGYSWAP, 'status'], env=self.env,
                                  stdout=subprocess.PIPE, stderr=subprocess.PIPE) as second:
                time.sleep(0.2)
                overlapping = len(self.agy_calls())
                first.communicate(timeout=6)
                second.communicate(timeout=6)
        self.assertEqual(first.returncode, 0)
        self.assertEqual(second.returncode, 0)
        self.assertEqual(busy, ['.agyswap.lock', '.lock'])
        self.assertEqual(overlapping, 1)
        self.assertEqual(len(self.agy_calls()), 2)
        self.assertEqual(self.live_files(), before)

    def test_m09_replaced_elf(self):
        elf = Path(self.home, 'stand-in')
        alias = Path(self.home, 'alias')
        alias.symlink_to(elf)
        # 拿 bash 当替身程序：它是独立的可执行文件，换个名字运行也照常工作。
        # （有的系统上 sleep 是「多合一」工具集里的一个名字，换了文件名就拒绝运行。）
        shutil.copy(shutil.which('bash'), elf)
        with mock.patch.dict(os.environ, AGYSWAP_AGY=str(alias)):
            with subprocess.Popen([alias, '-c', 'read _'], stdin=subprocess.PIPE) as proc:   # 等标准输入，一直活着
                try:
                    self.assertIn(proc.pid, S.running_agy_pids()[0])
                    replacement = elf.with_suffix('.new')
                    shutil.copy(shutil.which('bash'), replacement)
                    replacement.replace(elf)
                    self.assertTrue(os.readlink(f'/proc/{proc.pid}/exe').endswith(' (deleted)'))
                    self.assertIn(proc.pid, S.running_agy_pids()[0])
                finally:
                    proc.terminate()
            self.assertNotIn(proc.pid, S.running_agy_pids()[0])
