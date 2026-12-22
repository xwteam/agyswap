"""审查 6c：故障下的拒写、只读诊断与删除意愿。只用临时 HOME 和 fake_agy。"""
import datetime as dt
import errno
import json
import math
import os
from pathlib import Path
import signal
from unittest.mock import patch

from test_r4_w3 import A, B, U, LEGACY, SCOPE, LaneBase, S, cred
from test_r5_c import fail_nth


class LocalGuards(LaneBase):
    def setUp(self):
        super().setUp()
        self.a, self.u = self.seed_au()
        self.clear_calls()
        self.original = Path(self.pool_path).read_bytes()

    def unchanged(self):
        self.assertEqual(Path(self.pool_path).read_bytes(), self.original)
        self.assertEqual(self.live_files(), self.a)
        self.assertEqual(self.agy_calls(), [])

    def cached(self):
        return json.loads(self.run_swap('list', '--cached', '--json').stdout)

    def test_r8_pending_even_if_first_stat_misses(self):
        self.make_journal(self.a, U, self.u)
        journal = Path(S.journal_path())
        raw = journal.read_bytes()
        for cmd in [('status',), ('list', '--cached', '--json')]:
            with self.subTest(cmd=cmd), patch('os.lstat', fail_nth(os.lstat, lambda p: p == str(journal), 1)):
                rc, out, err = self.call(*cmd)
                self.assertEqual(rc, 0, err)
                self.assertIn('有一次切换没做完', out)
                if cmd[0] == 'status':
                    self.assertIn('本地登录文件显示：' + A, out)
                    self.assertNotIn('agy 登录的是', out)
                else:
                    self.assertTrue(json.loads(out)['warnings'])
        self.assertEqual(journal.read_bytes(), raw)
        self.unchanged()

    def test_r8_unknown_on_confirmation_error(self):
        with patch('os.lstat', fail_nth(os.lstat, lambda p: p == S.journal_path(), 2, errno.EIO)):
            rc, out, err = self.call('status')
        self.assertEqual(rc, 1, err)
        self.assertIn(S.JOURNAL_UNKNOWN, out)
        self.assertNotIn('agy 登录的是', out)
        self.assertEqual(self.cached()['active'], A)
        self.unchanged()

    def test_r8_signed_out_not_described_as_signed_in(self):
        self.behavior(status_stdout='Not signed in.', status_exit_code=1)
        r = self.run_swap('status', ok=False)
        self.assertEqual(r.returncode, 1)
        self.assertIn('Not signed in.', r.stdout)
        self.assertIn('本地登录文件显示：' + A, r.stdout)
        self.assertNotIn('agy 登录的是', r.stdout)
        self.assertEqual(self.calls_in('live'), [['login', '--status']])
        self.assertEqual(self.cached()['active'], A)
        self.assertEqual(Path(self.pool_path).read_bytes(), self.original)

    def test_6b_d3_broken_journal_one_miss_still_blocks(self):
        journal = Path(S.journal_path())
        journal.write_bytes(b'{broken')
        for cmd in [('status',), ('list', '--cached', '--json')]:
            seen = []
            real = os.lstat

            def miss_once(path, *args, **kwargs):
                if path == str(journal):
                    seen.append(path)
                    if len(seen) == 1:
                        raise FileNotFoundError(path)
                return real(path, *args, **kwargs)

            with self.subTest(cmd=cmd), patch('os.lstat', miss_once):
                rc, out, err = self.call(*cmd)
                self.assertEqual(rc, 0, err)
                self.assertGreaterEqual(len(seen), 2)
                message = out if cmd[0] == 'status' else ' '.join(json.loads(out)['warnings'])
                self.assertIn('有一次切换没做完', message)
                self.assertEqual(journal.read_bytes(), b'{broken')
                self.unchanged()

    def test_6b_d4_busy_and_unreadable_is_failure(self):
        oversized = 'x' * (S.MAX_AUTH_FILE + 1)
        self.put(SCOPE, oversized)
        with S.pool_lock():
            result = self.run_swap('status', ok=False)
        self.assertEqual(result.returncode, 1)
        self.assertIn('占着账号池', result.stdout)
        self.assertIn('读不完整', result.stdout)
        self.assertNotIn('agy 登录的是', result.stdout)
        self.assertEqual(self.read(SCOPE), oversized)
        self.assertIsNone(self.cached()['active'])
        self.put(SCOPE, self.a[SCOPE])
        self.assertEqual(self.cached()['active'], A)
        self.unchanged()

    def test_6b_d5_expired_is_only_a_local_identity(self):
        text = 'Error: not signed in (saved credentials are expired or revoked); run agy login'
        self.behavior(status_stderr=text, status_exit_code=1)
        result = self.run_swap('status', ok=False)
        self.assertEqual(result.returncode, 1)
        self.assertIn('本地登录文件显示：' + A, result.stdout)
        self.assertNotIn('agy 登录的是', result.stdout)
        self.assertIn(text, result.stdout)
        self.assertEqual(self.cached()['active'], A)
        self.assertEqual(self.calls_in('live'), [['login', '--status']])
        self.assertEqual(self.live_files(), self.a)
        self.assertEqual(Path(self.pool_path).read_bytes(), self.original)

    def test_6b_d6_status_case_only_and_conflicts(self):
        for second, code, expected in [
                (f'Signed in as {A}.', 0, 0), (f'Signed in as {A.upper()}.', 0, 0),
                (f'Signed in as {B}.', 0, 1), (f'Signed in as {A}.', 1, 1),
                (f'Signed in as {A}.\nNot signed in.', 0, 1),
                ('Warning: Not signed in to Antigravity.', 0, 1),
                ('Not signed in to Antigravity. Run agy login to sign in.', 0, 1),
                ('Antigravity: Not signed in.', 0, 1),
                (json.dumps({'errors': [{'message': 'Warning: Not signed in to Antigravity.'}]}), 0, 1),
                (json.dumps({'errors': ['Not signed in.']}), 0, 1),
                ('Not signed in to github.com.', 0, 0)]:
            with self.subTest(second=second, code=code):
                self.clear_calls()
                self.behavior(status_stdout=f'Signed in as {A.upper()}.', status_stderr=second,
                              status_exit_code=code)
                rc, out, err = self.call('status')
                self.assertEqual(rc, expected, out + err)
                self.assertEqual('agy 登录的是：' + A in out, expected == 0)
                self.assertEqual('本地登录文件显示：' + A in out, expected != 0)
                self.assertEqual(self.cached()['active'], A)
                self.assertEqual(self.calls_in('live'), [['login', '--status']])
                self.assertEqual(self.live_files(), self.a)
                self.assertEqual(Path(self.pool_path).read_bytes(), self.original)

    def test_r9_invalid_pool_never_published(self):
        for bad in [dict(email=A.upper()), dict(email=' ' + A + ' '), dict(other_files=[]), dict(files=[])]:
            with self.subTest(bad=bad):
                pool = self.pool()
                pool['accounts'][1].update(bad)
                with self.assertRaises(S.SwapError):
                    S.save_pool(pool)
                self.assertEqual([a['email'] for a in self.cached()['accounts']], [A, U])
                self.unchanged()

    def test_r9_refuse_whitespace_instead_of_adding_duplicate(self):
        pool = self.pool()
        pool['accounts'][0]['email'] = ' ' + A.upper() + ' '
        for version in (2, 5):
            with self.subTest(version=version):
                self.write_pool(dict(pool, version=version))
                before = Path(self.pool_path).read_bytes()
                for cmd in [('save',), ('list', '--cached')]:
                    rc, _, err = self.call(*cmd)
                    self.assertEqual(rc, 1, err)
                    self.assertIn('邮箱', err)
                self.assertEqual(Path(self.pool_path).read_bytes(), before)
                self.assertEqual(self.agy_calls(), [])
                self.assertEqual(self.leftovers('accounts.json.before-'), [])

    def test_r10_config_open_error_blocks_one_round(self):
        self.run_swap('config', 'scope', 'all')
        path = S.config_path()
        for code in (errno.ENOENT, errno.EIO):
            with self.subTest(code=code):
                r = self.config_fault(code, once=True)
                self.assertIn('本轮跳过', r)
                self.assertEqual(self.run_swap('config', 'scope').stdout.strip(), 'all')
                self.unchanged()
                self.assertEqual(json.loads(Path(path).read_bytes()), {'scope': 'all'})

    def config_fault(self, code, *, once):
        # 在本进程注入，显式关闭原本会随 CLI 进程退出释放的 auto.lock。
        opened = []
        real = os.open

        def capture(path, *args, **kwargs):
            fd = real(path, *args, **kwargs)
            if path == os.path.join(self.data_dir, 'auto.lock'):
                opened.append(fd)
            return fd

        try:
            with patch('os.open', capture), patch.object(signal, 'signal'), \
                    patch('builtins.open', fail_nth(open, lambda p, *a: p == S.config_path(), 1, code)), \
                    patch('time.sleep', side_effect=KeyboardInterrupt):
                rc, out, err = self.call('auto', *(['--once'] if once else []))
            self.assertEqual(rc, 0 if once else 130, err)
            return out
        finally:
            for fd in opened:
                os.close(fd)

    def test_r10_service_skips_broken_config(self):
        self.run_swap('config', 'scope', 'all')
        self.assertIn('本轮跳过', self.config_fault(errno.EIO, once=False))
        self.unchanged()

    def test_r10_no_overwrite_on_unreliable_read(self):
        self.run_swap('config', 'scope', 'all')
        path = S.config_path()
        raw = Path(path).read_bytes()
        with patch('builtins.open', fail_nth(open, lambda p, *a: p == path, 2)):
            rc, _, err = self.call('config', 'interval', '350')
        self.assertEqual(rc, 1, err)
        self.assertIn('没保存', err)
        self.assertEqual(Path(path).read_bytes(), raw)
        self.assertEqual(self.run_swap('config', 'scope').stdout.strip(), 'all')
        self.unchanged()

    def test_r10_valid_json_short_read_is_not_the_whole_file(self):
        path = S.config_path()
        Path(path).write_text('{}   ')
        real = open

        def short(p, *args, **kwargs):
            f = real(p, *args, **kwargs)
            if p == path:
                read = f.read
                f.read = lambda *a: read(2)
            return f

        with patch('builtins.open', short):
            rc, _, err = self.call('config', 'interval', '350')
        self.assertEqual(rc, 1, err)
        self.assertIn('没保存', err)
        self.assertEqual(Path(path).read_text(), '{}   ')
        self.unchanged()

    def test_r11_future_usage_not_shown_as_recent(self):
        pool = self.pool()
        for account in pool['accounts']:
            account['usage']['at'] = (S.now_utc() + dt.timedelta(days=2)).isoformat()
        self.write_pool(pool)
        out = self.run_swap('list', '--cached').stdout
        self.assertNotIn('刚刚', out)
        self.assertEqual(out.count('时间异常'), 2)
        self.assertEqual(self.pool(), pool)
        self.assertEqual(self.agy_calls(), [])

    def test_r12_aborted_recheck_does_not_report_stale_failure(self):
        self.behavior(per_email={A: {'usage_stderr': 'invalid_grant'}})
        query = S.query_usage

        def initial_failure(*args, **kwargs):
            result = query(*args, **kwargs)
            self.behavior(migrate_on_usage=True)
            return result

        with patch.object(S, 'query_usage', initial_failure):
            out = self.auto()
        self.assertIn('文件集合不一致', out)
        self.assertNotIn('invalid_grant', out)
        self.assertNotIn('登录失效', out)
        self.assertFalse(self.cached()['accounts'][0]['broken'])
        self.assertEqual(self.acct(0)['last_kind'], 'ok')
        self.assertEqual(self.acct(0)['files'], self.a)
        self.assertEqual(self.acct(1), json.loads(self.original)['accounts'][1])
        self.assertNotIn('last_txn', self.pool())

    def test_r12_use_distinguishes_recorded_from_last_attempt(self):
        for failure in ('invalid_grant', 'network timeout'):
            self.behavior(per_email={A: {'usage_stderr': failure}})
            self.assertIn(failure, self.run_swap('save', ok=False).stderr)
        before = self.pool()
        self.clear_calls()
        out = self.run_swap('use', '1', ok=False).stdout
        self.assertIn('记入池', out)
        self.assertIn('invalid_grant', out)
        self.assertEqual(self.pool(), before)
        self.assertEqual(self.agy_calls(), [])
        self.assertTrue(self.cached()['accounts'][0]['broken'])

    def test_r12_precision_in_table(self):
        pool = self.pool()
        for v, text in [(.051, '5.1%'), (math.nextafter(.05, 1), '>5%'), (math.nextafter(.05, 0), '<5%')]:
            with self.subTest(v=v):
                pool['accounts'][0]['usage']['buckets']['gemini-5h']['remaining'] = v
                self.write_pool(pool)
                self.assertIn(text, self.run_swap('list', '--cached').stdout)
                self.assertEqual(self.pool(), pool)
                self.assertEqual(self.agy_calls(), [])

    def test_r13_message_describes_only_last_observation(self):
        self.put('src/' + LEGACY, self.a[LEGACY])
        self.put('src/' + SCOPE, 'different')
        original = S._import_login

        def concurrent_save(files):
            result = original(files)
            self.assertEqual(self.acct(0)['files'][SCOPE], 'different')
            self.run_swap('save')
            return result

        with patch.object(S, '_import_login', concurrent_save):
            rc, out, err = self.call('add', '--from', self.path('src'))
        self.assertEqual(rc, 0, err)
        self.assertIn('当前现场与池中记录一致', out)
        self.assertNotIn('就是这一份', out)
        self.assertEqual(self.cached()['active'], A)
        self.assertEqual(self.live_files(), self.a)
        self.assertEqual(self.acct(0)['files'], self.a)
        self.assertEqual(self.acct(1), json.loads(self.original)['accounts'][1])

    def test_r14_unlink_false_absence(self):
        self.run_swap('pause')
        with patch('os.unlink', fail_nth(os.unlink, lambda p: p == S.pause_path(), 1)):
            rc, out, err = self.call('resume')
        self.assertEqual(rc, 1, err)
        self.assertNotIn('已恢复', out)
        self.assertIn('暂停文件', err)
        self.assertIn('已暂停', self.run_swap('auto', '--once').stdout)
        self.unchanged()

    def test_r14_postcheck_error_not_success(self):
        self.run_swap('pause')
        with patch('os.lstat', fail_nth(os.lstat, lambda p: p == S.pause_path(), 1, errno.EIO)):
            rc, out, err = self.call('resume')
        self.assertEqual(rc, 1, err)
        self.assertNotIn('已恢复', out)
        self.assertIn('暂停文件', err)
        self.assertIn('已恢复', self.run_swap('resume').stdout)
        self.unchanged()

    def test_b10_removal_retention_limit(self):
        # 预置 199 个不同的历史指纹，实际删除第 200、201 份；只读检查最早的标记。
        self.run_swap('rm', '1', '-y')
        pool = self.pool()
        first = pool['unmanaged'][0]
        pool['unmanaged'].extend(f'{n:032x}' for n in range(198))
        for n in (200, 201):
            self.set_live(cred(A, rt=f'test-{n}'))
            pool['accounts'].append(dict(json.loads(self.original)['accounts'][0], files=self.live_files()))
            self.write_pool(pool)
            self.run_swap('rm', A, '-y')
            pool = self.pool()
            self.assertEqual(len(set(pool['unmanaged'])), 200)
            self.assertEqual(first in pool['unmanaged'], n == 200)
            self.apply_live(self.a)
            warnings = ''.join(self.cached()['warnings'])
            self.assertIn('从池里删掉' if n == 200 else '还不在池里', warnings)
            self.assertEqual(pool['accounts'], json.loads(self.original)['accounts'][1:])
        self.assertEqual(self.agy_calls(), [])

    def test_c11_removal_honors_changed_contents(self):
        def confirm(_):
            self.set_live(cred(B))
            self.assertEqual(self.live_files().keys(), self.a.keys())
            return 'y'

        with patch('builtins.input', confirm):
            rc, out, err = self.call('rm', '1')
        self.assertEqual(rc, 0, err)
        self.assertIn('现场不一致', out)
        self.assertEqual(self.live_email(), B)
        self.apply_live(self.a)
        self.assertIn('从池里删掉', ''.join(self.cached()['warnings']))
        self.assertEqual(self.pool()['accounts'], json.loads(self.original)['accounts'][1:])
        self.assertEqual(self.agy_calls(), [])
