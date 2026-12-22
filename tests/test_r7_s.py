"""第七轮 B 路：升级、隔离留存、进程提示、绑定中断和清理。只用临时 HOME 和假 agy。"""
import contextlib
import errno
import json
import os
from pathlib import Path
import subprocess
import sys
import tempfile
from unittest import mock

from crashkit import run_and_exit_at
from test_agyswap import AGYSWAP, S, UNIFIED
from test_r4_w2 import Lane, U


class Upgrade(Lane):
    def check_read(self, fault):
        self.seed_pair()
        path = Path(self.pool_path)
        real_open = open
        hits = []

        @contextlib.contextmanager
        def faulty_open(*args, **kwargs):
            with real_open(*args, **kwargs) as src:
                read = src.read

                def faulty_read(*a, **kw):
                    raw = read(*a, **kw)
                    hits.append(raw)
                    if fault == 'short':
                        return raw[:-3]
                    if fault == 'stamp':
                        os.utime(path, (1, 1))  # 长度不变，仍是同一文件
                    else:
                        path.with_suffix('.new').replace(path)  # 打开的描述符没变，路径换成了别的文件
                    return raw

                with mock.patch.object(src, 'read', faulty_read):
                    yield src

        def inject(name, mode='r', *args, **kw):
            if name == self.pool_path and mode == 'rb':
                return faulty_open(name, mode, *args, **kw)
            return real_open(name, mode, *args, **kw)

        for version in (2, 3, 4):
            with self.subTest(version=version):
                self.write_pool(dict(self.pool(), version=version))
                original = path.read_bytes()
                if fault == 'replace':
                    path.with_suffix('.new').write_bytes(original + b' ')
                hits.clear()
                with mock.patch('builtins.open', inject):
                    rc, _, err = self.call('list')
                self.assertEqual(hits, [original])
                self.assertEqual(rc, 1, err)
                self.assertIn('旧池', err)
                self.assertEqual(path.read_bytes(), original + (b' ' if fault == 'replace' else b''))
                self.assertEqual(list(self.d.glob('accounts.json.before-*')), [])
                self.run_swap('list')
                backup, = self.d.glob('accounts.json.before-*')
                self.assertEqual(backup.read_bytes(), original + (b' ' if fault == 'replace' else b''))
                self.assertEqual(self.pool()['version'], S.POOL_VERSION)
                backup.unlink()

    def test_short_read(self):
        self.check_read('short')

    def test_stamp_changed(self):
        self.check_read('stamp')

    def test_path_replaced(self):
        self.check_read('replace')


class Retained(Lane):
    def test_list_refresh(self):
        before, target = self.seed_pair()
        self.behavior(refresh_on_usage=False, per_email={U: dict(refresh_on_usage=True, usage_exit_code=1)})
        for flags in ([], ['--json']):
            with self.subTest(flags=flags):
                old = set(self.d.glob('kept-iso-*'))
                result = self.run_swap('list', '-r', *flags)
                kept, = set(self.d.glob('kept-iso-*')) - old
                self.assertEqual(S._tok((kept / UNIFIED).read_text())['access'], 'ok+r')
                output = '\n'.join(json.loads(result.stdout)['warnings']) if flags else result.stdout
                self.assertIn('额度失败', output)
                self.assertIn(str(kept), output)
                self.assertEqual(self.live_files(), before)
                self.assertEqual(self.acct(1)['files'], target)
                self.assertNotIn(str(kept), self.acct(1)['last_error'])

    def test_add_from(self):
        before, target = self.seed_pair()
        src = self.path('source')
        S.apply_exact(src, target)
        original = Path(self.pool_path).read_bytes()
        self.behavior(refresh_on_usage=True, usage_exit_code=1)
        result = self.run_swap('add', '--from', src, ok=False)
        kept, = self.d.glob('kept-iso-*')
        self.assertEqual(S._tok((kept / UNIFIED).read_text())['access'], 'ok+r')
        self.assertIn('没存进池里', result.stderr)
        self.assertIn(str(kept), result.stderr)
        self.assertEqual(S.snapshot(src).files, target)
        self.assertEqual(self.live_files(), before)
        self.assertEqual(Path(self.pool_path).read_bytes(), original)


class Processes(Lane):
    def check_stop(self, pid):
        # 在独立管理进程中模拟 Popen 两种构造现场；若走了普通退栈，finally 会改成退出码 99。
        code = '''
import os, subprocess, sys
sys.path.insert(0, os.path.dirname(sys.argv[1]))
import agyswap as s
class Failed(subprocess.Popen):
    def __init__(self, *a, **kw):
        self.pid = int(sys.argv[2]) or None
        raise OSError(int(sys.argv[3]), 'injected')
    def lost(self, *a, **kw):
        raise OSError('lost')
    kill = wait = lost
subprocess.Popen = Failed
try:
    s._run_child([s.agy_bin()])
finally:
    os._exit(99)
'''
        errnum = errno.EIO if pid else errno.EAGAIN
        r = subprocess.run([sys.executable, '-c', code, AGYSWAP, str(pid), str(errnum)],
                           env=self.env, capture_output=True, text=True, timeout=10)
        self.assertEqual(r.returncode, 1, r.stderr)
        if pid:
            self.assertIn('无法确认 agy 子进程已退出', r.stderr)
            self.assertIn(str(pid), r.stderr)
            self.assertNotIn('资源不足', r.stderr)
        else:
            self.assertIn('未取得 PID', r.stderr)
            self.assertIn('资源不足', r.stderr)
            self.assertNotIn('无法确认 agy 子进程已退出', r.stderr)
        self.assertRegex(r.stderr, '确认相关进程已结束.*agyswap status.*未完成的切换.*agyswap recover')
        self.assertIn('不要先删除临时目录或切换记录', r.stderr)

    def test_no_pid(self):
        self.check_stop(0)

    def test_unreaped(self):
        self.check_stop(12345)

    def check_proc(self, denied):
        _, target = self.seed_pair()
        ls, link = os.listdir, os.readlink
        hits = []

        def names(path):
            if path == '/proc':
                return ['9000001', '9000002'] if denied else []
            return ls(path)

        def exe(path, *a, **kw):
            if path == '/proc/9000001/exe':
                hits.append(path)
                raise PermissionError
            if path == '/proc/9000002/exe':
                return self.env['AGYSWAP_AGY']
            return link(path, *a, **kw)

        with mock.patch('os.listdir', names), mock.patch('os.readlink', exe):
            results = self.call('use', '2'), self.call('status')
        self.assertEqual(self.live_files(), target)
        self.assertEqual(len(hits), 2 if denied else 0)
        for rc, out, err in results:
            self.assertEqual(rc, 0, err)
            if denied:
                self.assertIn('进程状态未知', out)
                self.assertIn('9000002', out)
            else:
                self.assertNotIn('进程状态未知', out)
            self.assertIn('不是账号归属证明', out)
            self.assertIn('数量为 0 也不保证没有旧会话', out)

    def test_partial_proc(self):
        self.check_proc(True)

    def test_empty_proc(self):
        self.check_proc(False)


class BindingAndCleanup(Lane):
    def test_retry_all_links(self):
        for tag, rel in (('auth', S.AUTH_DIR), ('config', S.CONF_DIR)):
            for side in ('forward', 'owner'):
                for when in ('before', 'after'):
                    with self.subTest(tag=tag, side=side, when=when), tempfile.TemporaryDirectory(dir=self.home) as tmp:
                        self.retry_link(Path(tmp), tag, rel, side, when)

    def retry_link(self, h, tag, rel, side, when):
        data = h / '.local/share/agyswap'
        links = {h / '.agyswap.data': data, data / '.agyswap.home': h}
        for name, root in (('auth', h / S.AUTH_DIR), ('config', h / S.CONF_DIR)):
            links[h / ('.agyswap.' + name)] = root
            links[root / '.agyswap.owner'] = h / '.agyswap.lock'
        cut = h / ('.agyswap.' + tag) if side == 'forward' else h / rel / '.agyswap.owner'
        env = dict(self.env, HOME=str(h))
        r = run_and_exit_at(['list'], env, 'os.symlink', match=str(cut), when=when)
        self.assertEqual(r.returncode, 77, r.stderr)
        self.assertEqual(cut.is_symlink(), when == 'after')
        with mock.patch.dict(os.environ, env):
            rc, _, err = self.call('list')
            self.assertEqual(rc, 0, err)
            for link, target in links.items():
                self.assertTrue(link.is_symlink(), link)
                self.assertEqual(link.readlink(), target)
            root = h / rel
            moved = root.with_name('moved')
            root.rename(moved)
            root.symlink_to(moved)
            rc, _, err = self.call('list')
            self.assertEqual(rc, 1, err)
            self.assertIn('已绑定', err)
            self.assertIn(str(moved), err)

    def test_double_link_temp(self):
        self.seed_pair()
        tmp = self.d / (S._temp_prefix() + 'abcdefgh')
        single = self.d / (S._temp_prefix() + '12345678')
        for p in (tmp, single):
            p.write_bytes(b'mine')
            p.chmod(0o600)
            os.utime(p, (1, 1))
        other = self.d / 'published'
        other.hardlink_to(tmp)
        self.assertEqual(tmp.stat().st_uid, os.geteuid())
        self.assertEqual(tmp.stat().st_nlink, 2)
        self.run_swap('list')
        self.assertFalse(single.exists())
        self.assertTrue(tmp.exists())
        self.assertTrue(other.exists())
        self.assertTrue(tmp.samefile(other))
        self.assertEqual(tmp.read_bytes(), b'mine')
