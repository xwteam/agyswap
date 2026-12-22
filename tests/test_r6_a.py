"""第六轮事务：不只看首次停止，还检查同一记录在后续命令中的效果。"""
import contextlib
import hashlib
import inspect
import io
import json
import os
from pathlib import Path
import signal
import sys
from unittest import mock

import test_r5_a as r5
from test_agyswap import Base, S, A, B, C, cred
from test_r5_a import a, b, c, u, U, L, N, Z, K


class Recovery(Base):
    config = r5.Transactions.config
    start = r5.Transactions.start
    check = r5.Transactions.check
    crash = r5.Transactions.crash
    files_ok = r5.Transactions.files_ok

    def setUp(self):
        super().setUp()
        self.addCleanup(signal.signal, signal.SIGTERM, signal.getsignal(signal.SIGTERM))
        self.behavior = self.env['FAKE_AGY_BEHAVIOR'] = os.environ['FAKE_AGY_BEHAVIOR'] = self.path('behavior')
        self.jp = Path(S.journal_path())
        self.start(a, u)

    def held(self, expected, path):
        self.clear_calls()
        raw = self.jp.read_bytes()
        # 乙6 首次 auto 在测试进程中注入并发；仅在临时 HOME 中隔离它留下的单例锁。
        Path(self.data_dir, 'auto.lock').unlink(missing_ok=True)
        for cmd in ('list', 'save', 'auto --once', 'use 2', 'recover', 'list'):
            result = self.run_swap(*cmd.split(), ok=False)
            self.assertEqual(result.returncode, 1, (cmd, result.stderr))
            self.assertIn('需人工了结', result.stdout + result.stderr, cmd)
            self.files_ok()
            self.assertEqual(self.live_files(), expected, cmd)
            self.assertEqual(self.jp.read_bytes(), raw, cmd)
        self.assertEqual(self.agy_calls(), [])
        self.assertIn('hold', S.load_journal())
        hold = S.load_journal()['hold']
        self.assertTrue(hold['reason'])
        digest = hashlib.sha256(expected[path].encode()).hexdigest() if path in expected else None
        self.assertEqual(hold['files'][path], digest)
        with self.assertRaises(S.Unrecovered):
            S.recover_journal(self.fail)
        self.assertEqual(self.jp.read_bytes(), raw)

    def test_b1_only_original_token_returns(self):
        for before, target, step, rel in ((a, u, 2, Z), (u, a, 2, K), (a, b, 1, K)):
            with self.subTest(target=S.ident(target)):
                self.start(before, target)
                self.crash('_run_ops', nth=step, when='after')
                self.put(rel, target[rel])
                self.check('list', 1)
                self.files_ok()
                mixed = {**before, rel: target[rel]}
                S.apply_exact(self.home, mixed)
                self.held(mixed, rel)
                S.apply_exact(self.home, before)
                self.check('recover', 1)  # 只由人了结
                self.check('recover --restore')
                self.assertFalse(self.jp.exists())
                self.files_ok()

    def test_b2_new_scope_then_third_login(self):
        for phase in ('immediate', 'delayed', 'after_clear'):
            with self.subTest(phase=phase):
                self.start(a, b, c)
                save, clear = S.save_pool, S.clear_journal

                def commit(pool):
                    save(pool)
                    if 'last_txn' in pool:
                        self.put(K, 'B2')

                def cleanup():
                    clear()
                    self.put(K, 'B2')

                if phase == 'immediate':
                    with mock.patch.object(S, 'save_pool', commit):
                        self.check('use 2', 1)
                else:
                    self.crash('clear_journal')
                    if phase == 'delayed':
                        self.put(K, 'B2')
                        self.check('list', 1)
                    else:
                        with mock.patch.object(S, 'clear_journal', cleanup):
                            self.check('recover', 1)
                self.assertEqual(S.load_journal()['id'], self.pool()['last_txn'])
                self.put(L, c[L])
                self.held({**c, K: 'B2'}, K)
                self.check('recover --restore', 1)
                self.check('recover --discard')
                self.assertEqual(self.live_files(), {**c, K: 'B2'})
                self.files_ok()

    def test_b3_crash_before_validation(self):
        for before, target, rel in ((a, u, N), (u, a, L), (a, b, L)):
            with self.subTest(target=S.ident(target)):
                self.start(before, target)
                self.crash('_run_ops', when='after')
                self.assertNotIn('verifying', S.load_journal())
                val = json.dumps(cred(S.ident(target)[1], access='new', unified=rel == N))
                self.put(rel, val)
                expected = self.live_files()
                self.check('list', 1)
                self.held(expected, rel)
                self.check('recover --restore')

    def test_b3_spawn_failure_or_after_check(self):
        for stage in ('status', 'usage', 'rejected', 'save'):
            with self.subTest(stage=stage):
                self.start(a, u)
                updated = json.dumps(cred(U, access='new', unified=True))
                real, verify, save = S.subprocess.Popen, S._verify_target, S.save_pool

                case = self
                completed = []

                class spawn(real):
                    # _run_child 先造出 Popen 对象再初始化（第十五节乙1），所以替身必须是 Popen 的子类；
                    # 没派生出子进程就中断会被当成「确认不了」直接退出，这里让子进程真的起来并跑完，
                    # 再模拟「它刷新了目标文件、父进程还没来得及核对就被打断」。
                    def __init__(proc, argv, **kwargs):
                        hit = case.live_files() == u and ('login' if stage == 'status' else 'usage') in argv
                        super().__init__(argv, **kwargs)
                        if hit:
                            proc.communicate()
                            completed.append((argv[1:], proc.pid, proc.returncode))
                            case.put(N, updated)
                            raise KeyboardInterrupt

                def reject(*args):
                    try:
                        return verify(*args)
                    finally:
                        self.put(N, updated)

                def fail(pool):
                    if 'last_txn' in pool:
                        self.put(N, updated)
                        raise OSError(5, 'io')
                    save(pool)

                if stage in ('status', 'usage'):
                    with mock.patch.object(S.subprocess, 'Popen', spawn):
                        self.check('use 2', 130)
                    # 只覆盖已派生、构造未正常返回；未启动另见 test_r5_a。
                    (args, pid, rc), = completed
                    self.assertGreater(pid, 0)
                    self.assertEqual(rc, 0)
                    self.assertEqual(args, ['login', '--status'] if stage == 'status' else ['usage', '--json'])
                    self.assertEqual(self.agy_calls()[-1]['args'], args)
                elif stage == 'rejected':
                    self.config(U, status_stdout='Not signed in.')
                    with mock.patch.object(S, '_verify_target', reject):
                        self.check('use 2', 1)
                else:
                    with mock.patch.object(S, 'save_pool', fail):
                        self.check('use 2', 1)
                self.assertEqual(self.live_files(), {**u, N: updated})
                self.held({**u, N: updated}, N)
                self.check('recover --restore')

    def test_b3_latest_checked_after_restart(self):
        for before, target, rel in ((a, u, N), (u, a, L), (a, b, L)):
            with self.subTest(target=S.ident(target)):
                self.start(before, target)
                self.config(S.ident(target)[1], refresh_on_usage=True)
                self.crash('save_pool', nth=2)
                latest = self.read(rel)
                self.assertNotEqual(latest, target[rel])
                live = {**target, rel: latest}
                self.assertEqual(self.live_files(), live)
                self.assertEqual(S.load_journal()['checked'], {
                    name: hashlib.sha256(live[name].encode()).hexdigest() if name in live else None
                    for name in (L, N, Z, K)})
                self.put(rel, target[rel])  # 初始版本已不是最后核对的版本
                self.check('recover', 1)
                self.held(target, rel)
                self.check('recover --restore')
                self.assertEqual(self.live_files(), before)

    def test_b3_latest_aux_only(self):
        self.start(a, b)
        self.config(B, write_scope_on_usage='latest')
        save = S.save_pool

        def fail(pool):
            if 'last_txn' in pool:
                self.assertEqual(self.read(K), 'latest')
                self.put(K, b[K])
                raise OSError(5, 'io')
            save(pool)
        with mock.patch.object(S, 'save_pool', fail):
            self.check('use 2', 1)
        self.assertEqual(self.live_files(), b)
        self.held(b, K)

    def test_b4_rewritten_after_last_undo(self):
        self.config(U, usage_stdout='invalid_grant', usage_exit_code=1)
        real = S._run_ops

        def rewrite(h, ops, expect):
            real(h, ops, expect)
            if ops == [(N, None)]:
                self.put(N, u[N])
        with mock.patch.object(S, '_run_ops', rewrite):
            self.assertIn('核对不上', self.check('use 2', 1))
        self.held({**a, N: u[N]}, N)

    def test_b4_first_observation_not_a_later_reread(self):
        self.crash('login_status')
        read = S._read_known

        def change(h, rel):
            if rel == Z and S.load_journal().get('undone') == [Z]:
                self.put(Z, 'first')
                result = read(h, rel)
                self.put(Z, 'later')
                return result
            return read(h, rel)
        with mock.patch.object(S, '_read_known', change):
            self.check('recover', 1)
        self.assertEqual(S.load_journal()['hold']['files'], {Z: hashlib.sha256(b'first').hexdigest()})
        self.assertEqual(self.live_files(), {**u, Z: 'later'})
        self.check('list', 1)
        self.files_ok()

    def test_b5_manual_conflict(self):
        for final in (False, True):
            with self.subTest(final=final):
                self.start(a, b)
                self.crash('login_status')
                self.put(K, 'X')
                read, apply = S._read_known, S.apply_exact

                def change(h, rel):
                    if not final and rel == K and self.read(L) == a[L]:
                        self.put(K, b[K])
                    return read(h, rel)

                def restore(*args, **kw):
                    apply(*args, **kw)
                    if final:
                        self.put(K, b[K])
                with mock.patch.object(S, '_read_known', change), mock.patch.object(S, 'apply_exact', restore):
                    self.assertIn('核对不上' if final else '又被别的程序改了', self.check('recover --restore', 1))
                self.held({**a, K: b[K]}, K)
                self.check('recover --restore')
                self.assertEqual(self.live_files(), a)

    def auto_setup(self):
        self.start(a, b, c)
        self.set_quota(**{A: {'gemini-5h': 0}, B: {'gemini-5h': .99}, C: {'gemini-5h': .51}})
        self.check('list -r')
        self.config(B, status_stdout='Not signed in.', status_exit_code=1)

    def test_b6_same_generation_changed_after_rejection(self):
        self.auto_setup()
        new = json.dumps(cred(A, access='external'))
        rollback = S._rollback

        def change(*args, **kw):
            result = rollback(*args, **kw)
            self.assertEqual(result.kind, 'restored')
            self.put(L, new)
            return result
        with mock.patch.object(S, '_rollback', change):
            self.assertIn('现场变了', self.check('auto --once'))
        self.held({**a, L: new}, L)

    def test_b6_same_name_scope_after_rejection(self):
        self.auto_setup()
        switch = S.do_switch

        def change(*args, **kwargs):
            try:
                return switch(*args, **kwargs)
            except S.Rejected:
                self.assertEqual(self.live_files(), a)
                self.put(K, b[K])
                raise
        with mock.patch.object(S, 'do_switch', change):
            self.assertIn('现场变了', self.check('auto --once'))
        self.assertNotIn('last_txn', self.pool())
        self.held({**a, K: b[K]}, K)

    def test_c1_external_exact_return(self):
        self.auto_setup()
        verify = S._verify_target

        def change(*args):
            try:
                return verify(*args)
            except S._VerifyFailed:
                self.assertEqual(self.live_files(), b)
                S.apply_exact(self.home, a)
                raise
        with mock.patch.object(S, '_verify_target', change):
            self.assertNotIn('已切换', self.check('auto --once'))
        self.assertEqual(self.live_files(), a)
        self.assertFalse(self.jp.exists())
        self.assertNotIn('last_txn', self.pool())
        self.files_ok()

    def test_b7_unreadable_journal(self):
        self.crash('_run_ops', nth=2, when='after')
        raw, pool, live = self.jp.read_bytes(), self.pool(), self.live_files()
        real = open

        def eio(path, *args, **kw):
            if path == str(self.jp):
                raise OSError(5, 'io')
            return real(path, *args, **kw)
        for bad in (None, dict(pool, last_txn='?'), pool):
            if bad is None:
                Path(self.pool_path).unlink()
            else:
                self.write_pool(bad)
            for cmd in ('recover', 'recover --restore', 'recover --discard'):
                with mock.patch('builtins.open', eio):
                    self.assertIn('读不了', self.check(cmd, 1))
                self.assertEqual(self.jp.read_bytes(), raw)
                self.assertEqual(self.live_files(), live)
                self.assertEqual(self.leftovers('switch-journal.json.bad-'), [])
        self.check('recover')
        self.files_ok()

    def test_d2_publish_only_complete_bad_record(self):
        raw = b'{broken\xff'
        self.jp.write_bytes(raw)
        real = S.tempfile.mkstemp

        def stop(**kw):
            fd, path = real(**kw)
            os.close(fd)
            raise KeyboardInterrupt
        with mock.patch.object(S.tempfile, 'mkstemp', stop):
            self.check('recover --discard', 130)
        self.assertEqual(self.jp.read_bytes(), raw)
        self.assertEqual(self.leftovers('switch-journal.json.bad-'), [])
        with mock.patch.object(os, 'link', side_effect=FileExistsError):
            self.check('recover --discard', 1)
        self.assertEqual(self.jp.read_bytes(), raw)
        publish = S._publish_backup

        def replace(prefix, data):
            kept = publish(prefix, data)
            self.jp.write_bytes(b'other')
            return kept
        with mock.patch.object(S, '_publish_backup', replace):
            self.assertIn('又变了', self.check('recover --discard', 1))
        self.assertEqual(self.jp.read_bytes(), b'other')
        kept, = self.jp.parent.glob('switch-journal.json.bad-*')
        self.assertEqual(kept.read_bytes(), raw)
        self.check('recover --discard')
        self.assertEqual({p.read_bytes() for p in self.jp.parent.glob('switch-journal.json.bad-*')}, {raw, b'other'})
        self.assertFalse(self.jp.exists())

    def test_bad_evidence_cannot_authorize_recovery(self):
        for extra in (dict(hold={'files': {K: None}, 'reason': ''}),
                      dict(hold={'files': {'elsewhere': None}, 'reason': 'changed'}),
                      dict(hold={'files': {K: 'bad'}, 'reason': 'changed'}),
                      dict(checked={N: '0'*64}, verifying=True),
                      dict(checked=dict.fromkeys(S.KNOWN_FILES))):
            with self.subTest(fields=extra):
                self.make_journal(a, U, u, **extra)
                S.apply_exact(self.home, u)
                raw = self.jp.read_bytes()
                for cmd in ('list', 'recover', 'recover --restore'):
                    self.assertIn('不合格', self.check(cmd, 1))
                    self.assertEqual(self.jp.read_bytes(), raw)
                    self.assertEqual(self.live_files(), u)
                    self.files_ok()
                self.check('recover --discard')

    def test_d3_invalid_previous_id(self):
        for invalid in ('?', None, False, 1, 'X'*16):
            pool = dict(self.pool(), last_txn=invalid)
            self.write_pool(pool)
            msg = self.check('use 2', 1)
            self.assertIn('last_txn', msg)
            self.assertIn('修好', msg)
            self.assertEqual(self.pool(), pool)
            self.assertFalse(self.jp.exists())
            self.assertEqual(self.live_files(), a)
            self.assertEqual(self.agy_calls(), [])

    def test_p07_missing_unplanned_shared_scope(self):
        self.start(a, {**b, K: a[K]}, c)
        self.crash('login_status')
        S.apply_exact(self.home, {L: c[L]})
        self.check('recover', 1)
        self.held({L: c[L]}, K)

    def test_p08_legacy_aux_conflict(self):
        self.start(a, b)
        self.make_journal(a, B, b, verifying=True, undone=[K], conflict=K)
        S.apply_exact(self.home, b)
        self.check('list', 1)
        self.assertEqual(self.live_files(), b)
        self.assertEqual(S.load_journal()['conflict'], K)
        self.files_ok()

    def test_p10_second_preflight(self):
        real = S._run_agy
        updated = json.dumps(cred(U, access='external', unified=True))

        def change(args, *rest, **kw):
            if args[0] == 'usage' and self.live_files() == u:
                self.put(N, updated)
            return real(args, *rest, **kw)
        with mock.patch.object(S, '_run_agy', change):
            self.check('use 2', 1)
        self.assertEqual(len(self.agy_calls()), 2)
        self.assertEqual(self.live_files(), {**u, N: updated})
        self.assertEqual(S.load_journal().get('conflict'), N)
        self.held({**u, N: updated}, N)

    def test_p11_one_step_short(self):
        self.make_journal(a, U, u, step=3, verifying=True)
        live = {**u, K: a[K]}
        S.apply_exact(self.home, live)
        raw = self.jp.read_bytes()
        self.assertIn('不合格', self.check('recover', 1))
        self.assertEqual(self.live_files(), live)
        self.assertEqual(self.jp.read_bytes(), raw)
        self.files_ok()

    def interrupt_at(self, fn, prefix, cmd='use 2', *, nth=1):
        lines, first = inspect.getsourcelines(fn)
        hits = []

        def trace(frame, event, arg):
            if (event == 'line' and frame.f_code == fn.__code__ and
                    lines[frame.f_lineno-first].strip().startswith(prefix)):
                hits.append(frame.f_lineno)
                if len(hits) == nth:
                    sys.settrace(None)
                    signal.raise_signal(signal.SIGTERM if cmd.startswith('auto') else signal.SIGINT)
            return trace
        buf, previous = io.StringIO(), sys.gettrace()
        try:
            sys.settrace(trace)
            if cmd.startswith('auto'):
                with contextlib.redirect_stdout(buf), contextlib.redirect_stderr(buf), self.assertRaises(SystemExit) as e:
                    S.main(cmd.split())
                self.assertEqual(e.exception.code, 0)
                msg = buf.getvalue()
            else:
                msg = self.check(cmd, 130)
        finally:
            sys.settrace(previous)
        self.assertEqual(len(hits), nth)
        return msg

    def test_d1_handoff(self):
        for fn, point in ((S.do_switch, 'try:  # 收尾'), (S.do_switch, 'return {"msg": f"已切换到'),
                          (S.cmd_use, 'print(res["msg"])')):
            with self.subTest(point=point):
                self.start(a, u)
                msg = self.interrupt_at(fn, point)
                self.assertEqual(msg.count('已切换到'), 1, msg)
                self.assertEqual(self.live_files(), u)
                self.assertTrue(self.pool()['last_txn'])
                self.check('recover')

    def test_d1_pending_during_exception_dispatch(self):
        # 目标查询抛异常，连匹配处理分支时都可能再收到一次中断。
        with mock.patch.object(S, '_verify_target', side_effect=OSError(5, 'io')):
            msg = self.interrupt_at(S.do_switch, 'except Aborted:')
        self.assertIn('未提交', msg)
        self.assertIn('recover', msg)
        self.assertEqual(self.live_files(), u)
        self.assertTrue(self.jp.exists())
        self.files_ok()

    def test_d1_rejected(self):
        for point, word in (('except _VerifyFailed', '未提交'), ('out = undo(why=vf.reason)', '未提交'),
                            ('if vf.concurrent', '已恢复'), ('record_check(target, vf.q', '已恢复'),
                            ('hint = ', '拒绝结果已记账')):
            with self.subTest(point=point):
                self.start(a, u)
                self.config(U, status_stdout='Not signed in.')
                msg = self.interrupt_at(S.do_switch, point)
                self.assertIn(word, msg)
                if word == '未提交':
                    self.assertIn('recover', msg)
                    self.assertTrue(self.jp.exists())
                    self.assertEqual(self.live_files(), u)
                    self.check('recover')
                else:
                    self.assertNotIn('recover', msg)
                    self.assertFalse(self.jp.exists())
                    self.assertEqual(self.live_files(), a)
                    self.assertEqual(bool(self.acct(1).get('broken')), word == '拒绝结果已记账')

    def test_d1_auto_committed(self):
        for fn, point in ((S.do_switch, 'try:  # 收尾'), (S.do_switch, 'return {"msg": f"已切换到'),
                          (S._auto_cycle, 'real = effective_remaining(res'), (S.cmd_auto, 'print(msg)')):
            with self.subTest(point=point):
                Path(self.data_dir, 'auto.lock').unlink(missing_ok=True)
                self.start(a, u)
                self.set_quota(**{A: {'gemini-5h': 0}})
                msg = self.interrupt_at(fn, point, 'auto --once')
                self.assertEqual(msg.count('已切换到'), 1, msg)
                self.assertTrue(self.pool()['last_txn'])
                self.assertEqual(self.live_files(), u)
                self.files_ok()
                self.check('recover')

    def test_d1_auto_term(self):
        self.auto_setup()
        msg = self.interrupt_at(S.do_switch, 'hint = ', 'auto --once')
        self.assertIn('拒绝结果已记账', msg)
        self.assertTrue(self.acct(1)['broken'])
        self.assertEqual(self.live_files(), a)
