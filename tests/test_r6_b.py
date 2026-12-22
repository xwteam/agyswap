"""第六轮 B：只用临时 HOME 和 fake_agy；启动故障在独立管理进程里注入。"""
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
import tempfile
import time
from unittest import mock

from crashkit import run_and_exit_at
from test_agyswap import A, AGYSWAP, B, LEGACY, S, SCOPE, SESSION, UNIFIED
from test_r4_w2 import Lane, U
from test_review2 import _load_old_020_bytes


class Ownership(Lane):
    def shared(self, rel):
        before, _ = self.seed_pair()
        self.run_swap('status')
        other = Path(self.home, 'other')
        alias = other / rel
        alias.parent.mkdir(parents=True)
        alias.symlink_to(Path(self.home, rel))
        self.clear_calls()
        with mock.patch.dict(os.environ, HOME=str(other)):
            rc, _, err = self.call('status')
        self.assertEqual(rc, 1, err)
        self.assertIn('绑定', err)
        self.assertEqual(self.agy_calls(), [])
        self.assertFalse((other / '.agyswap.data').is_symlink())
        self.assertEqual(self.live_files(), before)
        link = Path(self.home, 'alias')
        link.symlink_to(self.home)
        with mock.patch.dict(os.environ, HOME=str(link)):
            self.assertEqual(self.call('status')[0], 0)

    def test_a1_shared_auth(self):
        self.shared(S.AUTH_DIR)

    def test_a1_shared_config(self):
        self.shared(S.CONF_DIR)

    def test_a1_changed_path(self):
        self.seed_pair()
        self.run_swap('status')
        conf = Path(self.home, S.CONF_DIR)
        conf.rename(conf.with_name('other'))
        conf.symlink_to(conf.with_name('other'))
        self.assertIn('绑定', self.run_swap('list', '--cached', ok=False).stderr)

    def foreign(self, *args):
        other = Path(self.home, 'H2')
        other.mkdir()
        with mock.patch.dict(os.environ, HOME=str(other), AGYSWAP_DIR=str(self.d)):
            rc, _, err = self.call(*args)
        self.assertEqual(rc, 1, err)
        self.assertIn('HOME', err)
        self.assertFalse((self.d / '.agyswap.home').is_symlink())
        self.assertFalse((other / '.agyswap.data').is_symlink())

    def test_c3_pause_alone(self):
        self.d.mkdir(parents=True)
        pause = self.d / 'paused'
        pause.write_text('forever')
        self.foreign('resume')
        self.assertEqual(pause.read_bytes(), b'forever')
        self.run_swap('resume')
        self.assertFalse(pause.exists())

    def test_d1_old_pool(self):
        self.seed_pair()
        old = _load_old_020_bytes()
        if old is not None:
            script = Path(self.home, 'old.py')
            script.write_bytes(old)
            Path(self.pool_path).unlink()
            subprocess.run([sys.executable, str(script), 'save'], env=self.env,
                           capture_output=True, check=True, timeout=10)
        else:  # 变异工具的无 Git 副本也要实际跑此项
            self.write_pool(dict(self.pool(), version=2))
        self.assertEqual(self.pool()['version'], 2)
        original = Path(self.pool_path).read_bytes()
        self.foreign('status')
        self.run_swap('list')
        self.assertEqual([p.read_bytes() for p in self.d.glob('accounts.json.before-*')], [original])

    def test_d2_half_binding(self):
        custom = Path(self.home, 'custom')
        sync = S._fsync_dir
        def fail_first(path):
            if Path(path) in (custom, Path(self.home)):
                raise OSError(errno.EIO, 'sync')
            sync(path)
        with mock.patch.dict(os.environ, AGYSWAP_DIR=str(custom)), mock.patch.object(S, '_fsync_dir', fail_first):
            self.assertEqual(self.call('status')[0], 1)
        self.assertIn(str(custom), self.run_swap('status', ok=False).stderr)
        self.env['AGYSWAP_DIR'] = str(custom)
        self.run_swap('status')
        self.assertEqual(os.readlink(custom / '.agyswap.home'), self.home)
        self.assertEqual(os.readlink(self.path('.agyswap.data')), str(custom))

    def test_d2_old_reverse_only(self):
        self.d.mkdir(parents=True)
        (self.d / '.agyswap.home').symlink_to(self.home)
        self.run_swap('pause')
        self.assertEqual(os.readlink(self.path('.agyswap.data')), str(self.d))

    def test_d11_and_m12(self):
        for name in ('GEMINI_HOME', 'ANTIGRAVITY_APP_DATA_DIR', 'ANTIGRAVITY_CONFIG_REL_DIR',
                     'ANTIGRAVITY_GEMINI_DIR', 'AGY_ADC_AUTH', 'AGY_ACCOUNT', 'AGY_CLI_FORCE_FILE_TOKEN_STORAGE',
                     'AGY_CLI_TOKEN_SEEDED', 'AGY_UNIFIED_LOGIN', 'ANTIGRAVITY_CREDENTIAL_SCOPE'):
            with self.subTest(variable=name), mock.patch.dict(os.environ, {name: '1'}):
                rc, _, err = self.call('list', '--cached')
                self.assertEqual(rc, 1)
                self.assertIn(name, err)
                self.assertNotIn(name, S.agy_env(self.path('iso')))
        self.assertFalse(self.d.exists())
        self.assertEqual(self.agy_calls(), [])


class Storage(Lane):
    def test_a2_stale_files(self):
        self.seed_pair()
        self.run_swap('status')
        keep = []
        foreign = self.path('foreign-data')
        with mock.patch.object(S, 'data_dir', return_value=foreign):
            foreign_name = S._temp_prefix() + 'abcdefgh'
        for root in (self.d, Path(self.home, S.AUTH_DIR), Path(self.home, S.CONF_DIR)):
            for name in ('.agyswap-login-backup.json', '.agyswap-abcdefgh', foreign_name):
                p = root / name
                p.write_bytes(b'mine')
                p.chmod(0o600)
                os.utime(p, (1, 1))
                keep.append(p)
            link = root / '.agyswap-12345678'
            link.symlink_to('missing')
            os.utime(link, (1, 1), follow_symlinks=False)
            keep.append(link)
        self.run_swap('list')
        self.assertEqual([p.name for p in keep if not os.path.lexists(p)], [])
        for p in keep:
            if not p.is_symlink():
                self.assertEqual(p.read_bytes(), b'mine')

    def test_a2_own_crash_and_lookalikes(self):
        self.seed_pair()
        self.assertEqual(run_and_exit_at(['list'], self.env, 'tempfile.mkstemp', when='after').returncode, 77)
        tmp, = self.d.glob('.agyswap-*')
        link = tmp.with_name(tmp.name[:-8] + '12345678')
        link.symlink_to('missing')
        public = tmp.with_name(tmp.name[:-8] + 'abcdefgh')
        public.write_bytes(b'public')
        public.chmod(0o644)
        for p in (tmp, link, public):
            os.utime(p, (1, 1), follow_symlinks=False)
        self.run_swap('list')
        self.assertFalse(tmp.exists())
        self.assertTrue(link.is_symlink())
        self.assertEqual(public.read_bytes(), b'public')

    def test_b6_marker_false_missing(self):
        self.seed_pair()
        self.behavior(refresh_on_usage=False, per_email={U: dict(write_scope_on_usage='newest')})
        r = run_and_exit_at(['list', '-r'], self.env, 'save_pool', nth=2)
        self.assertEqual(r.returncode, 77)
        root, = self.d.glob('iso-*')
        self.assertEqual((root / SCOPE).read_text(), 'newest')
        os.utime(root, (1, 1))
        real = os.lstat
        hits = []
        def missing(path, *args, **kwargs):
            if not hits and path == str(root / S.KEEP_MARK):
                hits.append(path)
                raise FileNotFoundError
            return real(path, *args, **kwargs)
        with mock.patch('os.lstat', missing):
            self.assertEqual(self.call('list')[0], 0)
        self.assertEqual(len(hits), 1)
        self.assertTrue((root / S.KEEP_MARK).is_file())
        self.assertEqual((root / SCOPE).read_text(), 'newest')
        self.assertNotIn(SCOPE, self.acct(1)['files'])

    def test_b6_marker_eio_even_if_absent(self):
        # 即便之后能列目录且没记号，明确的 I/O 错误也不是 ENOENT。
        with S.isolated_home({}) as iso:
            root = Path(iso.path)
            mark = root / S.KEEP_MARK
            mark.unlink()
            os.utime(root, (1, 1))
            real = os.lstat
            hits = []
            def unreadable(path, *args, **kwargs):
                if path == str(mark) and not hits:
                    hits.append(path)
                    raise OSError(errno.EIO, 'marker')
                return real(path, *args, **kwargs)
            with mock.patch('os.lstat', unreadable):
                S.cleanup_stale()
            self.assertEqual(hits, [str(mark)])
            self.assertTrue((root / S.CREATED_MARK).is_file())

    def test_b6_unreadable_proof(self):
        with S.isolated_home({}) as iso:
            root = Path(iso.path)
            (root / S.KEEP_MARK).unlink()
            os.utime(root, (1, 1))
            proof = root / S.CREATED_MARK
            real = open
            def unreadable(path, *args, **kwargs):
                if path == str(proof):
                    raise OSError(errno.EIO, 'proof')
                return real(path, *args, **kwargs)
            with mock.patch('builtins.open', unreadable):
                S.cleanup_stale()
            self.assertTrue(proof.is_file())
            self.assertTrue(S._created_here(str(root)))

    def test_b6_unreadable_directory(self):
        with S.isolated_home({}) as iso:
            root = Path(iso.path)
            (root / S.KEEP_MARK).unlink()
            os.utime(root, (1, 1))
            real = os.listdir
            def unreadable(path):
                if path == str(root):
                    raise PermissionError
                return real(path)
            with mock.patch('os.listdir', unreadable):
                S.cleanup_stale()
            self.assertTrue((root / S.CREATED_MARK).is_file())

    def test_b2_first_read(self):
        before, _ = self.seed_pair()
        self.write_pool(dict(self.pool(), version=2))
        real = S._read_known
        hits = []
        def fail(h, rel):
            if not hits and h == self.home and rel == LEGACY:
                hits.append(rel)
                return None, f'{rel}（EIO）'
            return real(h, rel)
        self.behavior(refresh_on_usage=False, per_email={A: dict(write_scope_on_usage='newest')})
        with mock.patch.object(S, '_read_known', fail):
            rc, out, err = self.call('list', '-r', '--json')
        self.assertEqual(rc, 0, err)
        self.assertEqual(hits, [LEGACY])
        calls = self.agy_calls()
        notices = json.loads(out)['warnings']
        self.behavior(refresh_on_usage=False)
        self.run_swap('save')
        self.assertEqual(self.acct(0)['files'], before)
        self.assertEqual(calls, [])
        self.assertIn('EIO', str(notices))

    def test_b2_unreadable_second_token(self):
        _, target = self.seed_pair()
        self.put(UNIFIED, target[UNIFIED])
        real = os.lstat
        def fault(path, *a, **kw):
            if path == self.path(UNIFIED):
                raise OSError(errno.EIO, 'EIO')
            return real(path, *a, **kw)
        with mock.patch('os.lstat', fault):
            rc, out, err = self.call('list', '-r', '--json')
        self.assertEqual(rc, 0, err)
        self.assertIn('EIO', str(json.loads(out)['warnings']))
        self.assertEqual(self.agy_calls(), [])

    def test_b2_aux_error_skip_only_possible_live(self):
        before, _ = self.seed_pair()
        self.put(SCOPE, 'x' * (S.MAX_AUTH_FILE + 1))
        out = json.loads(self.run_swap('list', '-r', '--json').stdout)
        self.assertEqual([a['fresh'] for a in out['accounts']], [False, True])
        self.assertEqual(self.acct(0)['files'], before)
        self.assertEqual(len(self.agy_calls()), 1)

    def isolated_then_live(self, old, command):
        _, target = self.seed_pair(old)
        email = B if old else U
        if command == ['list']:
            self.behavior(refresh_on_usage=False, per_email={email: dict(refresh_on_usage=True)})
        else:
            self.behavior(refresh_on_usage=False, per_email={email: dict(write_scope_on_usage='newest')})
        self.run_swap('list', '-r')
        refreshed = self.acct(1)['files']
        if command == ['list']:
            self.assertEqual(refreshed.keys(), target.keys())
            self.assertEqual(json.loads(refreshed[UNIFIED])['token']['access_token'], 'ok+r')
        else:
            self.assertEqual(refreshed, {**target, SCOPE: 'newest'})
        S.apply_exact(self.home, target)
        self.behavior(refresh_on_usage=False)
        self.run_swap(*command)
        self.assertEqual(self.acct(1)['files'], target)
        backup, = self.d.glob('replaced-*.json')
        self.assertEqual(backup.name.startswith('replaced-isolated-'), command == ['list'])
        self.assertEqual(json.loads(backup.read_bytes())['files'], refreshed)

    def test_b2_legacy(self):
        self.isolated_then_live(True, ['save'])

    def test_b2_unified(self):
        self.isolated_then_live(False, ['list'])

    def test_b2_backup_failure(self):
        _, target = self.seed_pair()
        self.behavior(refresh_on_usage=False, per_email={U: dict(write_scope_on_usage='newest')})
        self.run_swap('list', '-r')
        S.apply_exact(self.home, target)
        self.behavior(refresh_on_usage=False)
        original = Path(self.pool_path).read_bytes()
        with mock.patch.object(S, 'backup_files', side_effect=OSError('full')):
            self.assertEqual(self.call('save')[0], 1)
        self.assertEqual(Path(self.pool_path).read_bytes(), original)

    def interactive(self, email, error=None, stranger=None):
        child = S._run_child
        roots = []
        def run(argv, **options):
            if '--no-browser' not in argv:
                return child(argv, **options)
            with tempfile.TemporaryFile() as f:
                f.write((email + '\n').encode())
                f.seek(0)
                r = child(argv, stdin=f, stdout=subprocess.DEVNULL, **options)
            root = Path(options['cwd'])
            roots.append(root)
            if stranger:
                (root / stranger).parent.mkdir(parents=True, exist_ok=True)
                (root / stranger).write_bytes(b'unknown')
            if error:
                raise error
            return r
        real = os.listdir
        failures = []
        def fail_scan(path):
            # 异常处理和 finally 都会枚举登录目录；两次都读不清也不能删掉它。
            if error and email and roots and path == str(roots[0] / S.AUTH_DIR):
                failures.append(path)
                raise OSError(errno.EIO, 'listdir')
            return real(path)
        with mock.patch.object(S, '_run_child', run), mock.patch('os.listdir', fail_scan):
            rc, _, err = self.call('add')
        self.assertEqual(rc, 130 if error is KeyboardInterrupt else 1 if error or not email else 0, err)
        root, = roots
        if error and email:
            self.assertEqual(failures, [str(root / S.AUTH_DIR)] * 2)
            self.assertIn(str(root), err)
        if email:
            self.assertEqual(S.ident(S.snapshot(str(root)).files), ('ok', email))
            if email == U:
                self.assertEqual((root / SESSION).read_bytes(), b'')
        if stranger:
            self.assertEqual((root / stranger).read_bytes(), b'unknown')
            self.assertIn(str(root), err)
        if error or not email:
            self.assertFalse(Path(self.pool_path).exists())

    def test_b4_interrupt_unified(self):
        self.interactive(U, KeyboardInterrupt)

    def test_b4_error_legacy(self):
        self.interactive(A, OSError('after login'))

    def test_b8_interactive_success(self):
        self.interactive(A, stranger=UNIFIED + '-extra')

    def test_b8_interactive_cancel(self):
        self.interactive('', stranger=SCOPE + '-extra')

    def test_b8_interactive_interrupt(self):
        self.interactive('', KeyboardInterrupt, SCOPE + '-extra')

    def test_b8_isolated(self):
        before, _ = self.seed_pair()
        real = S.query_usage
        for argv, name, ok in [(('list', '-r'), UNIFIED + '-extra', True),
                               (('list', '-r'), SCOPE + '-extra', False),
                               (('add', '--from', self.home), SCOPE + '-extra', True)]:
            def inject(h=None):
                result = real(h)
                if h:
                    (Path(h) / name).parent.mkdir(parents=True, exist_ok=True)
                    (Path(h) / name).write_bytes(b'unknown')
                    if not ok:
                        return S.Q(None, 'read error', 'other')
                return result
            with self.subTest(argv=argv, name=name), mock.patch.object(S, 'query_usage', inject):
                old = set(self.d.glob('kept-iso-*'))
                rc, _, err = self.call(*argv)
                self.assertEqual(rc, 0, err)
                new = set(self.d.glob('kept-iso-*')) - old
                self.assertEqual(len(new), 1)
                kept, = new
                self.assertEqual((kept / name).read_bytes(), b'unknown')
                self.assertIn(kept.name, err)
                self.assertEqual(self.live_files(), before)


class Notices(Lane):
    def test_d8_proc_unknown(self):
        _, target = self.seed_pair()
        real = os.listdir
        def denied(path):
            if path == '/proc':
                raise PermissionError
            return real(path)
        with mock.patch('os.listdir', denied):
            rc, out, err = self.call('use', '2')
            status = self.call('status')
        self.assertEqual(self.live_files(), target)
        self.assertIn('last_txn', self.pool())
        self.assertFalse(self.journal_exists())
        self.assertEqual(rc, 0, err)
        self.assertIn('进程状态未知', out + err)
        self.assertEqual(status[0], 0)
        self.assertIn('进程状态未知', status[1])

    def test_d9_guess(self):
        self.seed_pair()
        with mock.patch.object(S, 'running_agy_pids', return_value=([123], False)):
            rc, out, err = self.call('use', '2')
        self.assertEqual(rc, 0, err)
        self.assertIn('123', out)
        self.assertIn('可能仍', out)
        self.assertNotIn('它们还在用旧号', out)

    def test_d10_truncated(self):
        self.seed_pair()
        p = self.d / 'accounts.json.before-0.5.0-truncated'
        p.write_bytes(b'{')
        out = self.run_swap('status').stdout
        self.assertIn(p.name, out)
        self.assertIn('未验证内容', out)
        self.assertEqual(p.read_bytes(), b'{')


# 失败点位于真实 fork 之后。子进程先读完自己的假登录再睡，不能只测父进程返回那一刻。
FAULT = '''
import errno, inspect, os, runpy, signal, subprocess, sys, time
from pathlib import Path
main = runpy.run_path(sys.argv[1])['main']
mode, root = sys.argv[2], Path(os.environ['HOME'])
journal = root / '.local/share/agyswap/switch-journal.json'
read, communicate = os.read, subprocess.Popen.communicate

def target(proc):
    return proc.args[1:] == ['usage', '--json'] and (mode == 'iso' or journal.exists())

def ready(proc):
    deadline = time.monotonic() + 3
    while 'nanosleep' not in Path(f'/proc/{proc.pid}/wchan').read_text():
        if time.monotonic() > deadline:
            raise RuntimeError('fake not sleeping')
        time.sleep(.002)
    (root / 'pid').write_text(str(proc.pid))

def broken(fd, n):
    frame = sys._getframe(1)
    proc = frame.f_locals.get('self')
    if frame.f_code.co_name == '_execute_child' and target(proc) and mode not in ('double', 'nested'):
        ready(proc)
        if mode == 'interrupt':
            os.kill(os.getpid(), signal.SIGINT)
            (root / 'deferred').touch()
        else:
            raise OSError(errno.EIO, 'pipe')
    return read(fd, n)

if mode == 'nested':
    def first(sig, frame):
        if not (root / 'second').exists():
            (root / 'second').touch()
            os.kill(os.getpid(), signal.SIGINT)
            (root / 'deferred').touch()
        raise KeyboardInterrupt
    signal.signal(signal.SIGINT, first)

def interrupt(proc, *a, **kw):
    if target(proc) and mode == 'nested':
        ready(proc)
        os.kill(os.getpid(), signal.SIGINT)
    if target(proc) and mode == 'double':
        ready(proc)
        frame = sys._getframe(1)
        while frame.f_code.co_name != '_run_child':
            frame = frame.f_back
        def trace(f, event, arg):
            if f is frame and event == 'line':
                sys.settrace(None)
                (root / 'second').touch()
                os.kill(os.getpid(), signal.SIGINT)
            return trace
        sys.settrace(trace)
        frame.f_trace = trace
        os.kill(os.getpid(), signal.SIGINT)
    return communicate(proc, *a, **kw)
os.read = broken
subprocess.Popen.communicate = interrupt
sys.exit(main(['add', '--from', str(root / 'source')] if mode == 'iso' else ['use', '2']))
'''


class Processes(Lane):
    def setUp(self):
        super().setUp()
        libc = ctypes.CDLL(None)
        old = ctypes.c_int()
        self.assertEqual(libc.prctl(37, ctypes.byref(old), 0, 0, 0), 0)
        self.assertEqual(libc.prctl(36, 1, 0, 0, 0), 0)
        self.addCleanup(libc.prctl, 36, old.value, 0, 0, 0)

    def fault(self, mode, old=False):
        before, target = self.seed_pair(old)
        S.apply_exact(self.path('source'), target)
        self.behavior(refresh_on_usage=False, per_email={B if old else U: dict(
            refresh_on_usage=True, sleep_before=.45, write_scope_on_usage='late')})
        r = subprocess.run([sys.executable, '-c', FAULT, AGYSWAP, mode], env=self.env,
                           capture_output=True, text=True, timeout=10)
        pid = Path(self.home, 'pid')
        self.assertTrue(pid.exists(), r.stderr)
        orphan = None
        with contextlib.suppress(ChildProcessError):
            orphan = os.waitpid(int(pid.read_text()), 0)
        if mode in ('double', 'nested'):
            self.assertTrue(self.exists('second'), r.stderr)
        if mode in ('interrupt', 'nested'):
            self.assertTrue(self.exists('deferred'), r.stderr)
        self.assertEqual(r.returncode, 130 if mode in ('double', 'nested', 'interrupt') else 1, r.stderr)
        self.assertEqual(self.live_files(), before)
        self.assertFalse(self.journal_exists())
        if mode == 'iso':
            self.assertEqual(list(self.d.glob('iso-*')), [])
            kept, = self.d.glob('kept-iso-*')
            self.assertTrue(S._created_here(str(kept)))
            self.assertTrue((kept / S.KEEP_MARK).exists())
            self.assertEqual(S.snapshot(str(kept)).files, target)
        self.assertIsNone(orphan, '管理进程未收割直接子进程')
        self.behavior(refresh_on_usage=False)
        self.run_swap('list')
        self.assertEqual(self.live_files(), before)

    def test_b1a_pipe_legacy(self):
        self.fault('pipe', True)

    def test_b1a_pipe_unified(self):
        self.fault('pipe')

    def test_b1b_double(self):
        self.fault('double')

    def test_b1b_nested(self):
        self.fault('nested', True)

    def test_b1c_isolated(self):
        self.fault('iso')

    def test_b1_unconfirmed_isolated_writer(self):
        before, target = self.seed_pair()
        S.apply_exact(self.path('source'), target)
        self.behavior(refresh_on_usage=False, per_email={U: dict(sleep_before=.45, write_scope_on_usage='late')})
        # 模拟 kill 和 wait 都不可用；父进程必须直接停，原目录仍由孤儿使用。
        # 仅在目标 usage 启动管道故障后注入，之前的 login --status 正常等待。
        code = FAULT.replace('os.read = broken', '''
def lost(*a, **kw):
    raise OSError('lost')
os.read = broken''').replace(
            "raise OSError(errno.EIO, 'pipe')", "proc.kill = proc.wait = lost; raise OSError(errno.EIO, 'pipe')")
        r = subprocess.run([sys.executable, '-c', code, AGYSWAP, 'iso'], env=self.env,
                           capture_output=True, text=True, timeout=10)
        pid = int(Path(self.home, 'pid').read_text())
        os.waitpid(pid, 0)
        self.assertEqual(r.returncode, 1, r.stderr)
        self.assertIn('无法确认', r.stderr)
        self.assertEqual(self.live_files(), before)
        self.assertEqual(list(self.d.glob('kept-iso-*')), [])
        iso, = self.d.glob('iso-*')
        self.assertTrue(S._created_here(str(iso)))
        self.assertTrue((iso / S.KEEP_MARK).exists())
        os.utime(iso, (1, 1))
        self.run_swap('list')
        self.assertEqual(S.snapshot(str(iso)).files, {**target, SCOPE: 'late'})

    def test_m01_defer(self):
        self.fault('interrupt')

    def orphan(self, command, close_stderr):
        before, _ = self.seed_pair()
        self.behavior(refresh_on_usage=False, sleep_before=.65)
        code = 'import os,runpy,sys; ' + ('os.close(2); ' if close_stderr else '')
        code += 'sys.argv.pop(0); runpy.run_path(sys.argv[0],run_name="__main__")'
        p = subprocess.Popen([sys.executable, '-c', code, AGYSWAP, command], env=self.env,
                             stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
        child = None
        try:
            deadline = time.monotonic() + 5
            while time.monotonic() < deadline and p.poll() is None:
                children = Path(f'/proc/{p.pid}/task/{p.pid}/children').read_text().split()
                if children and 'nanosleep' in Path(f'/proc/{children[0]}/wchan').read_text():
                    child = int(children[0])
                    break
                time.sleep(.003)
            self.assertIsNotNone(child)
            p.kill()
            self.assertEqual(p.wait(5), -signal.SIGKILL)
            held = []
            for path in (Path(self.home, '.agyswap.lock'), self.d / '.lock'):
                with path.open() as fd:
                    try:
                        fcntl.flock(fd, fcntl.LOCK_SH | fcntl.LOCK_NB)
                    except BlockingIOError:
                        held.append(path.name)
        finally:
            if p.poll() is None:
                p.kill()
                p.wait(5)
            if child:
                os.waitpid(child, 0)
        self.assertEqual(self.agy_calls()[0]['args'], ['login', '--status'] if command == 'status' else ['usage', '--json'])
        self.assertEqual(held, ['.agyswap.lock', '.lock'])
        self.assertEqual(self.live_files(), before)

    def test_m02_status_locks(self):
        self.orphan('status', False)

    def test_m03_stderr_closed(self):
        self.orphan('list', True)
