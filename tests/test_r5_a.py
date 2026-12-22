"""第五轮事务审查。用真实命令 + 临时 HOME 的 fake_agy，检查下一次收录和往返切换。"""
import inspect
import json
import os
from pathlib import Path
import signal
import sys
from unittest import mock

from crashkit import run_and_exit_at
from test_agyswap import A, B, C, LEGACY as L, UNIFIED as N, SESSION as Z, SCOPE as K, Base, S, cred

U = 'u@z.com'
a = {L: json.dumps(cred(A)), K: 'A-scope'}
b = {L: json.dumps(cred(B)), K: 'B-scope'}
c = {L: json.dumps(cred(C)), K: 'C-scope'}
u = {N: json.dumps(cred(U, unified=True)), Z: ''}


class Transactions(Base):
    def setUp(self):
        super().setUp()
        self.addCleanup(signal.signal, signal.SIGTERM, signal.getsignal(signal.SIGTERM))
        self.behavior = self.env['FAKE_AGY_BEHAVIOR'] = os.environ['FAKE_AGY_BEHAVIOR'] = self.path('behavior')
        self.start(a, u)

    def config(self, email='', **kw):
        Path(self.behavior).write_text(json.dumps(dict(refresh_on_usage=False, per_email={email: kw})))

    def start(self, *groups):
        self.config()
        self.groups = list(groups)
        S.save_pool({'version': S.POOL_VERSION, 'accounts': [S.new_account(S.ident(f)[1], f) for f in groups]})
        S.apply_exact(self.home, groups[0])
        self.clear_calls()

    def check(self, command, code=0):
        rc, out, err = self.call(*command.split())
        self.assertEqual(rc, code, (command, out, err))
        self.assertNotIn('意外错误', err)
        return out + err

    def crash(self, func, **kw):
        r = run_and_exit_at(['use', '2'], self.env, func, **kw)
        self.assertEqual(r.returncode, 77, (r.stdout, r.stderr))

    def files_ok(self):
        self.assertEqual([r['files'] for r in self.pool()['accounts']], self.groups)

    def blocked(self, expected):
        self.clear_calls()
        for cmd in ('list', 'save', 'use 1'):
            self.check(cmd, 1)
            self.assertTrue(self.journal_exists())
            self.assertEqual(self.live_files(), expected)
            self.files_ok()
        self.assertEqual(self.agy_calls(), [])

    def roundtrip(self):
        self.config()
        self.check('list')
        self.files_ok()
        for i in (2, 1):
            self.check(f'use {i}')
            self.assertEqual(self.live_files(), self.groups[i - 1])
            self.assertFalse(self.journal_exists())
            self.files_ok()

    def test_a1_a2_auto_rejected(self):
        for before, target, effect in (({L: a[L]}, u, {'write_scope_on_usage': 'new'}),
                                       (u, {L: a[L]}, {'write_scope_on_usage': 'new'}),
                                       (a, b, {'migrate_on_usage': True})):
            with self.subTest(effect=effect, before=tuple(before)):
                self.start(before, target)
                self.set_quota()
                self.check('list -r')
                self.set_quota(**{e: {'gemini-5h': 0} for e in (A, B, U)})
                self.config(S.ident(target)[1], **effect)
                self.assertIn('实际只剩', self.run_swap('auto', '--once').stdout)
                self.assertNotIn('last_txn', self.pool())
                self.assertFalse(self.journal_exists())
                self.assertEqual(self.live_files(), before)
                self.roundtrip()

    def test_a1_a2_crash_without_seen(self):
        for effect in ({'migrate_on_usage': True}, {'write_scope_on_usage': 'new'}):
            self.start({L: a[L]}, {L: b[L]})
            self.config(B, **effect)
            self.crash('save_pool', nth=2)
            self.assertTrue(S.load_journal()['verifying'])
            live = self.live_files()
            self.assertTrue(N in live or K in live)
            self.blocked(live)
            self.check('recover --restore')
            self.roundtrip()

    def test_a2_move_to_removed_path(self):
        self.start(u, b)
        self.config(B, migrate_on_usage=True)
        self.crash('save_pool', nth=2)
        live = self.live_files()
        self.assertNotIn(L, live)
        self.assertEqual(S.ident(live), ('ok', B))
        self.blocked(live)  # N 在放入计划里，但放入操作是删除，不是写入 B 的迁移版本
        self.check('recover --restore')
        self.roundtrip()

    def test_a2_access_only_refresh(self):
        val = cred(U, unified=True)
        del val['token']['refresh_token']
        self.start(a, {N: json.dumps(val)})
        self.config(U, refresh_on_usage=True)
        self.check('use 2', 1)
        self.blocked(self.live_files())
        self.check('recover --restore')
        self.roundtrip()

    def test_b1_never_spawned(self):
        real = S.subprocess.Popen

        def fail(cls):
            # 在对象分配阶段中断，此时确定没有进入构造器，不可能已经派生。
            if self.journal_exists():
                self.put(K, 'external')
                raise KeyboardInterrupt
            return real.__new__(cls)
        class BeforeSpawn(real):
            __new__ = fail
        with mock.patch.object(S.subprocess, 'Popen', BeforeSpawn):
            self.check('use 2', 130)
        self.assertEqual(len(self.agy_calls()), 1)
        self.blocked({**u, K: 'external'})
        self.check('recover --restore')
        self.roundtrip()

    def test_b1_started_but_interrupted(self):
        self.config(U, write_scope_on_usage='during')
        real = S.query_usage

        def interrupt(*args, **kw):
            q = real(*args, **kw)
            if self.live_files().get(K) == 'during':
                raise KeyboardInterrupt
            return q
        with mock.patch.object(S, 'query_usage', interrupt):
            self.assertIn('已恢复', self.check('use 2', 130))
        self.assertEqual(self.live_files(), a)
        self.assertFalse(self.journal_exists())
        self.roundtrip()

    def test_b1_auto_stops_at_conflict(self):
        self.start(a, u, b)
        self.set_quota(**{A: {'gemini-5h': 0}, U: {'gemini-5h': .99}, B: {'gemini-5h': .51}})
        self.check('list -r')
        self.config(U, status_stdout='Not signed in.')
        real = S._verify_target

        def change(*args):
            self.put(K, 'foreign')
            return real(*args)
        with mock.patch.object(S, '_verify_target', side_effect=change) as verify:
            self.check('auto --once', 1)
        self.assertEqual(verify.call_count, 1)
        self.assertNotIn('broken', self.acct(1))
        self.blocked({**u, K: 'foreign'})
        self.check('recover --restore')
        self.roundtrip()

    def test_b1_before_each_call(self):
        real = S._run_agy
        for phase in ('login', 'usage'):
            def change(args, *rest, **kw):
                if args[0] == phase and self.live_files() == u:
                    self.put(K, 'alien')
                return real(args, *rest, **kw)
            with mock.patch.object(S, '_run_agy', change):
                self.check('use 2', 1)
            self.blocked({**u, K: 'alien'})
            self.assertNotIn('broken', self.acct(1))
            self.check('recover --restore')
            self.roundtrip()

    def test_b1_preflight_target_token_changed(self):
        updated = json.dumps(cred(U, access='outside', unified=True))
        real = S._run_agy

        def change(args, *rest, **kw):
            if args[0] == 'login':
                self.put(N, updated)
            return real(args, *rest, **kw)
        with mock.patch.object(S, '_run_agy', change):
            self.check('use 2', 1)
        self.blocked({**u, N: updated})
        self.check('recover --restore')
        self.roundtrip()

    def test_b1_failed_check_not_retried(self):
        real, same = S.login_status, S._same_live

        def status():
            st = real()
            S.apply_exact(self.home, c)
            return st

        def back(*args):
            result = same(*args)
            if self.live_files() == c:
                S.apply_exact(self.home, {**u, K: 'other'})
            return result
        with mock.patch.object(S, 'login_status', status), mock.patch.object(S, '_same_live', back):
            self.check('use 2', 1)
        self.blocked({**u, K: 'other'})
        self.check('recover --restore')
        self.roundtrip()

    def test_b2_skip(self):
        self.start(a, u, c)
        real = S._run_ops

        def collide(h, ops, expect):
            if ops == [(L, None)]:
                self.put(L, c[L])
            real(h, ops, expect)
        with mock.patch.object(S, '_run_ops', collide):
            self.check('use 2', 1)
        self.assertEqual(self.read(K), a[K])
        self.blocked(self.live_files())
        self.check('recover --restore')
        self.roundtrip()

    def test_b2_third_logout_and_untouched(self):
        for live, step in (({L: c[L], K: b[K]}, 2), ({K: b[K]}, 2), ({**b, K: 'B-new'}, 1)):
            self.start(a, b, c)
            self.make_journal(a, B, b, step=step)
            S.apply_exact(self.home, live)
            self.blocked(live)
            self.check('recover --restore')
            self.roundtrip()

    def test_b2_third_after_undo_wrote_scope(self):
        self.start(a, b, c)
        self.crash('login_status')
        real = S._run_ops

        def change(h, ops, expect):
            if ops == [(L, a[L])]:
                self.assertEqual(self.read(K), a[K])
                self.put(L, c[L])
            real(h, ops, expect)
        with mock.patch.object(S, '_run_ops', change):
            self.check('recover', 1)
        self.blocked({L: c[L], K: a[K]})
        self.check('recover --restore')
        self.roundtrip()

    def test_b3_status_then_usage(self):
        self.start(a, b, c)
        self.config(B, write_scope_on_usage='final')
        status, save = S.login_status, S.save_pool

        def first():
            result = status()
            self.put(K, 'intermediate')
            return result

        def commit(pool):
            save(pool)
            if 'last_txn' in pool:
                S.apply_exact(self.home, {L: c[L], K: 'intermediate'})
        with mock.patch.object(S, 'login_status', first), mock.patch.object(S, 'save_pool', commit):
            self.check('use 2', 1)
        j = S.load_journal()
        self.assertEqual(j['status_aux'], {K: 'intermediate'})
        self.assertEqual(j['verified_aux'], {K: 'final'})
        self.blocked({L: c[L], K: 'intermediate'})
        S.apply_exact(self.home, {**b, K: 'final'})
        self.check('recover', 1)
        self.check('recover --discard')
        self.assertIn('没收进池', self.check('list'))
        self.assertEqual(self.live_files(), {**b, K: 'final'})
        self.check('use 1')
        self.roundtrip()

    def test_b3_target_with_old_scope(self):
        real = S.save_pool

        def change(pool):
            real(pool)
            if 'last_txn' in pool:
                self.put(K, a[K])
        with mock.patch.object(S, 'save_pool', change):
            self.assertIn('记了账', self.check('use 2', 1))
        self.blocked({**u, K: a[K]})
        S.apply_exact(self.home, u)
        self.check('recover', 1)
        self.check('recover --discard')
        self.roundtrip()

    def test_x15_b3_committed_third(self):
        for target, written, left in ((b, None, b[K]), (b, 'Bv', 'Bv'), (b, 'Bv', b[K]),
                                      ({L: b[L]}, 'new', 'new')):
            self.start(a, target, c)
            if written:
                self.config(B, write_scope_on_usage=written)
            self.crash('clear_journal')
            j = S.load_journal()
            self.assertEqual(j['id'], self.pool()['last_txn'])
            if written:
                self.assertEqual(j['verified_aux'], {K: written})
            live = {L: c[L], K: left}
            S.apply_exact(self.home, live)
            self.blocked(live)
            verified = {**target, K: written} if written else target
            S.apply_exact(self.home, verified)
            self.check('recover', 1)
            self.check('recover --discard')
            self.assertEqual(self.live_files(), verified)
            self.check('use 1')
            self.roundtrip()

    def test_b4_unwritten_step(self):
        real = S.write_journal
        updated = json.dumps(cred(U, access='fresh', unified=True))
        for replaced in (False, True):
            self.start(a, u)

            def fail(j):
                if j['step'] == 1 and not j.get('undone'):
                    if replaced:
                        real(j)
                    self.put(N, updated)
                    raise OSError('io')
                real(j)
            with mock.patch.object(S, 'write_journal', fail):
                self.check('use 2', 1)
            self.assertEqual(self.live_files(), {**a, N: updated})
            self.assertFalse(self.journal_exists())  # 本进程知道第一步根本没有发起
            self.check('list')
            self.assertEqual(self.live_files(), {**a, N: updated})
            self.files_ok()
            S.apply_exact(self.home, a)
            self.roundtrip()

    def test_b5_undo_collision(self):
        real = S._run_ops
        self.crash('login_status')
        updated = json.dumps(cred(U, access='fresh', unified=True))

        def collide(h, ops, expect):
            if ops == [(N, None)]:
                self.put(N, updated)
            real(h, ops, expect)
        with mock.patch.object(S, '_run_ops', collide):
            self.check('recover', 1)
        self.blocked({**a, N: updated})
        self.check('recover --restore')
        self.roundtrip()

    def test_b7_same_bytes(self):
        self.start({**a, Z: ''}, {**u, Z: {'b64': ''}})
        self.assertEqual([r for r, _ in S.switch_plan(*self.groups)], [N, L, K])
        self.crash('login_status')
        self.assertEqual(S.load_journal()['step'], 3)
        self.check('list')
        self.files_ok()
        out = self.check('use 2')
        self.assertNotIn('没收进池', out)
        self.assertEqual(self.live_files(), u)  # 字节相同，池仍保留原写法
        self.files_ok()
        self.check('use 1')
        self.assertEqual(self.live_files(), self.groups[0])
        self.files_ok()
        self.assertEqual(self.leftovers('replaced-unadopted-'), [])

    def test_d1_invalid_progress(self):
        for fields in (dict(step=1, undone=[K]), dict(step=0, undone=[N]), dict(step=1, skip=N, undone=[N]),
                       dict(verifying=1), dict(step=1, verifying=True), dict(step=4, verifying=True, skip=K),
                       dict(conflict=N, undone=[Z]), dict(verified_aux={L: a[L]}),
                       dict(verifying=True, status_aux={K: 'intermediate'})):
            with self.subTest(fields=fields):
                self.make_journal(a, U, u, **fields)
                with self.assertRaises(S.Unrecovered):
                    S.load_journal()
                self.blocked(a)
                self.check('recover --discard')
        self.roundtrip()

    def test_d2_shared_identity(self):
        before = {**a, N: u[N]}
        self.make_journal(before, U, u)
        live = {**u, N: json.dumps(cred(C, rt='rt-' + U))}
        S.apply_exact(self.home, live)
        self.blocked(live)
        self.check('recover --restore')
        self.assertEqual(self.live_files(), before)
        S.apply_exact(self.home, a)
        self.roundtrip()

    def test_d4_handoff(self):
        # 配置问题在执行前处理；常驻轮次交接后，分别在进入日志保护和判断是否输出时打断。
        for fn, prefix, cmd in ((S.cmd_use, 'with _defer_interrupts()', 'use 2'), (S._auto_cycle, 'try:', 'auto'),
                                (S.cmd_auto, 'with _defer_interrupts()', 'auto'), (S.cmd_auto, 'log_now = msg != last_msg', 'auto')):
            self.start(a, u)
            Path(self.data_dir, 'auto.lock').unlink(missing_ok=True)
            self.set_quota(**{A: {'gemini-5h': 0}})
            hits = []
            lines, first = inspect.getsourcelines(fn)

            def trace(frame, event, arg):
                if (event == 'line' and frame.f_code == fn.__code__ and
                        lines[frame.f_lineno - first].strip().startswith(prefix) and
                        self.pool().get('last_txn') and not self.journal_exists()):
                    hits.append(frame.f_lineno)
                    raise KeyboardInterrupt
                return trace
            prev = sys.gettrace()
            try:
                sys.settrace(trace)
                real_sleep = S.time.sleep

                def sleep(delay):
                    self.assertLess(delay, 30, '未命中交接点')
                    real_sleep(delay)

                with mock.patch.object(S.time, 'sleep', sleep):
                    msg = self.check(cmd, 130)
            finally:
                sys.settrace(prev)
            self.assertEqual(len(hits), 1)
            self.assertEqual(msg.count('已切换到'), 1, msg)
            self.assertIn(U, msg)
            self.assertEqual(self.live_files(), u)
            self.roundtrip()

    def test_d4_rejected_before_undo(self):
        self.config(U, status_stdout='Not signed in.')
        lines, first = inspect.getsourcelines(S.do_switch)

        def trace(frame, event, arg):
            if (event == 'line' and frame.f_code == S.do_switch.__code__ and
                    'out = undo(why=vf.reason)' in lines[frame.f_lineno - first]):
                raise KeyboardInterrupt
            return trace
        prev = sys.gettrace()
        try:
            sys.settrace(trace)
            msg = self.check('use 2', 130)
        finally:
            sys.settrace(prev)
        self.assertIn('未提交', msg)
        self.assertIn('recover', msg)
        self.assertTrue(self.journal_exists())
        self.assertEqual(self.live_files(), u)
        self.roundtrip()

    def test_d5_interrupt_after_unlink(self):
        self.config(U, status_stdout='Not signed in.')
        real = S.clear_journal

        def interrupt():
            real()
            raise KeyboardInterrupt
        with mock.patch.object(S, 'clear_journal', interrupt):
            msg = self.check('use 2', 130)
        self.assertNotIn('切换记录留在', msg)
        self.assertIn('已清', msg)
        self.assertFalse(self.journal_exists())
        self.assertEqual(self.live_files(), a)
        self.roundtrip()

    def test_d6_transient_read(self):
        real = S._read_known
        hit = []

        def once(h, rel):
            if rel == K and not hit and not self.journal_exists() and self.pool().get('last_txn'):
                hit.append(rel)
                return None, 'io'
            return real(h, rel)
        with mock.patch.object(S, '_read_known', once):
            self.assertIn('已切换到', self.check('use 2'))
        self.assertEqual(hit, [K])
        self.roundtrip()

    def test_x13_discard_backup(self):
        # 规矩（第五轮审查 c 乙3 之后）：账号池缺失或读不了时，不知道这次切换提交了没有，
        # 连 --discard 也拒绝：现场、记录原样留着，不另存、不替人造池；池找回后照常了结。
        self.make_journal(a, U, u)
        pp = Path(self.pool_path)
        raw = pp.read_bytes()
        journal = Path(S.journal_path()).read_bytes()
        for damaged in (None, b'{'):
            if damaged is None:
                pp.unlink()
            else:
                pp.write_bytes(damaged)
            old = set(self.leftovers('replaced-'))
            msg = self.check('recover --discard', 1)
            self.assertIn('账号池', msg)
            self.assertEqual(set(self.leftovers('replaced-')), old, '拒绝时不另存')
            self.assertEqual(Path(S.journal_path()).read_bytes(), journal)
            self.assertEqual(self.live_files(), a)
            self.assertEqual(pp.exists(), damaged is not None, '不替人造池')
            pp.write_bytes(raw)
        old = set(self.leftovers('replaced-'))
        self.check('recover --discard')
        name, = set(self.leftovers('replaced-')) - old
        saved = json.loads((Path(self.data_dir) / name).read_text())
        self.assertEqual(saved['files'], {'before': a, 'target_files': u})
        self.assertFalse(self.journal_exists())
        self.assertEqual(self.live_files(), a)
        self.roundtrip()

    def test_x14_sync_both_dirs(self):
        self.make_journal(a, U, u, undone=[Z, K, L])
        real = S._fsync_dir
        dirs = {os.path.dirname(self.path(r)) for r in (K, L)}
        hits = set()

        def sync(d):
            if d in dirs:
                self.assertTrue(self.journal_exists())
                hits.add(d)
                if d == os.path.dirname(self.path(K)):
                    raise OSError('io')
            real(d)
        with mock.patch.object(S, '_fsync_dir', sync):
            self.check('list', 1)
        self.assertTrue(self.journal_exists())
        with mock.patch.object(S, '_fsync_dir', wraps=real) as calls:
            self.check('recover')
        self.assertTrue(hits)
        self.assertTrue(dirs <= {call.args[0] for call in calls.call_args_list})
        self.roundtrip()
