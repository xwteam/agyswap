"""第四轮，事务与恢复。仅临时 HOME 和 fake_agy；不依赖行号。"""
import base64
import hashlib
import itertools
import json
import os
from pathlib import Path
from unittest import mock

from crashkit import run_and_exit_at
from test_agyswap import A, B, C, LEGACY as L, UNIFIED as N, SESSION as Z, SCOPE as K, S, cred
from test_round3 import TxnBase, U


def token(email, **kw):
    return json.dumps(cred(email, **kw))


OLD = {L: token(A), K: 'A-scope'}
NEW = {N: token(U, unified=True), Z: ''}
OTHER = {L: token(B), K: 'B-scope'}
DUAL = {**OLD, N: token(A, access='new', unified=True), Z: ''}


class Recovery(TxnBase):
    def setUp(self):
        super().setUp()
        os.makedirs(self.data_dir)
        self.behavior = self.path('behavior.json')
        os.environ['FAKE_AGY_BEHAVIOR'] = self.env['FAKE_AGY_BEHAVIOR'] = self.behavior
        self.stable()
        self.jp = Path(S.journal_path())
        self.pp = Path(self.pool_path)
        self.setup_pair()

    def stable(self, **kw):
        Path(self.behavior).write_text(json.dumps(dict(refresh_on_usage=False, **kw)))

    def setup_pair(self, before=OLD, target=NEW):
        accounts = [S.new_account(S.ident(f)[1], f) for f in (before, target)]
        self.write_pool({'version': S.POOL_VERSION, 'accounts': accounts})
        S.apply_exact(self.home, before)
        self.clear_calls()

    def crash(self, args, func, **kw):
        r = run_and_exit_at(args.split(), self.env, func, **kw)
        self.assertEqual(r.returncode, 77, (r.stdout, r.stderr))

    def check(self, cmd, code=0):
        rc, out, err = self.call(*cmd.split())
        self.assertEqual(rc, code, (cmd, out, err))
        self.assertNotIn('意外错误', err)
        return out + err

    def assert_hold_added(self, raw, live):
        current = json.loads(self.jp.read_bytes())
        hold = current.pop('hold')
        self.assertEqual(current, json.loads(raw))
        self.assertTrue(hold['reason'])
        self.assertTrue(hold['files'])
        for r, digest in hold['files'].items():
            self.assertEqual(digest, hashlib.sha256(live[r].encode()).hexdigest() if r in live else None)

    def blocked(self, live, cmd='list', *, first=False):
        self.assertEqual(self.live_files(), live)
        self.assertTrue(self.jp.exists())
        raw = self.pp.read_bytes(), self.jp.read_bytes()
        self.clear_calls()
        msg = self.check(cmd, 1)
        self.assertEqual(self.live_files(), live)
        if first:
            self.assertEqual(self.pp.read_bytes(), raw[0])
            self.assert_hold_added(raw[1], live)
        else:
            self.assertEqual(raw, (self.pp.read_bytes(), self.jp.read_bytes()))
        self.assertEqual(self.agy_calls(), [])
        return msg

    def test_y1_missing_committed_pool(self):
        self.crash('use 2', 'clear_journal')
        self.assertEqual(self.pool()['last_txn'], S.load_journal()['id'])
        raw, journal = self.pp.read_bytes(), self.jp.read_bytes()
        self.pp.unlink()
        for cmd in ('recover', 'recover --restore', 'recover --discard', 'list'):
            self.assertIn('账号池', self.check(cmd, 1))
            self.assertFalse(self.pp.exists())
            self.assertEqual(self.jp.read_bytes(), journal)
            self.assertEqual(self.live_files(), NEW)
        self.pp.write_bytes(raw)
        self.assertIn('已经做完', self.check('list'))
        self.assertEqual(self.live_files(), NEW)
        self.assertFalse(self.jp.exists())
        self.check('use 1')
        self.assertEqual(self.live_files(), OLD)

    def fail_open(self, path, error):
        real = open
        hits = []

        def fail_once(p, *args, **kw):
            if p == path and not hits:
                hits.append(p)
                raise error
            return real(p, *args, **kw)
        return mock.patch('builtins.open', fail_once)

    def test_y1_transient_enoent(self):
        self.crash('use 2', 'clear_journal')
        for exc in (FileNotFoundError(2, 'enoent'), OSError(5, 'io')):
            with self.fail_open(self.pool_path, exc):
                self.blocked(NEW)
        self.check('list')
        self.assertEqual(self.live_files(), NEW)
        with self.fail_open(self.pool_path, FileNotFoundError(2, 'enoent')):
            self.assertIn('账号池', self.check('list', 1))
        self.assertEqual(self.emails(), [A, U])

    def test_y1_migration_backup_required(self):
        self.write_pool({**self.pool(), 'version': 4})
        pool = S.load_pool()
        self.pp.unlink()
        with self.assertRaises((S.SwapError, OSError)):
            S.save_pool(pool)
        self.assertFalse(self.pp.exists())
        self.assertFalse(self.leftovers('accounts.json.before-'))

    def test_y1_corrupt_commit_id(self):
        self.crash('use 2', 'clear_journal')
        self.write_pool({**self.pool(), 'last_txn': []})
        self.assertIn('last_txn', self.blocked(NEW))

    def test_y1_uncertain_commit_during_switch(self):
        real = S.save_pool
        saved = []

        def lose_pool(pool):
            real(pool)
            if 'last_txn' in pool:
                saved.append(self.pp.read_bytes())
                self.pp.unlink()
                raise OSError(5, 'io')
        with mock.patch.object(S, 'save_pool', lose_pool):
            self.assertIn('没法确认', self.check('use 2', 1))
        self.assertEqual(self.live_files(), NEW)
        self.pp.write_bytes(saved[0])
        self.assertEqual(self.pool()['last_txn'], S.load_journal()['id'])
        self.check('list')
        self.assertEqual(self.live_files(), NEW)

    def test_y3_no_unconditional_seen(self):
        real = S._run_ops

        def collide(h, ops, expect):
            real(h, ops, expect)
            if ops == [(K, None)]:
                self.put(K, 'external')
                raise OSError(5, 'io')
        with mock.patch.object(S, '_run_ops', collide):
            self.check('use 2', 1)
        self.assertEqual([c['args'] for c in self.agy_calls()], [['usage', '--json']])
        self.blocked({**NEW, K: 'external'})
        self.check('recover --restore')
        self.stable(per_email={U: {'status_stdout': 'Not signed in.'}})
        verify = S._verify_target

        def after_check(*args):
            try:
                return verify(*args)
            finally:
                self.put(K, 'external')
        with mock.patch.object(S, '_verify_target', after_check):
            self.check('use 2', 1)
        self.blocked({**NEW, K: 'external'})
        self.assertNotIn('broken', self.acct(1))

    def test_y4_skip_survives_restart(self):
        real = S._run_ops
        injected = []
        target = self.acct(1)

        def collide(h, ops, expect):
            if ops == [(L, None)]:
                os.unlink(self.path(L))
                injected.append(L)
            real(h, ops, expect)
        # 发现冲突之后，刚要进入撤回就断；不能再把外部删除算成本次删除。
        with mock.patch.object(S, '_run_ops', collide), mock.patch.object(
                S, '_rollback', side_effect=KeyboardInterrupt) as rollback:
            self.check('use 2', 130)
        self.assertEqual(injected, [L])
        rollback.assert_called_once()
        self.assertEqual([c['args'] for c in self.agy_calls()], [['usage', '--json']])
        self.assertEqual(S.load_journal()['skip'], L)
        partial = {N: NEW[N], K: OLD[K]}
        self.assertEqual(self.live_files(), partial)
        self.assertEqual(self.emails(), [A, U])
        self.assertEqual(self.acct(0)['files'], OLD)
        self.assertEqual(self.acct(1), {**target, 'auto_recheck': True})
        self.assertNotIn('last_txn', self.pool())
        pool, journal = self.pp.read_bytes(), self.jp.read_bytes()
        self.clear_calls()

        # 新进程也不能补回外部删除的 L，或拿走 N 留下孤立的 K。
        r = self.run_swap('recover', ok=False)
        self.assertEqual(r.returncode, 1, (r.stdout, r.stderr))
        self.assertIn('归属分不清', r.stdout)
        self.assertIn(K, r.stdout)
        self.assertEqual(self.live_files(), partial)
        self.assertEqual(self.pp.read_bytes(), pool)
        self.assert_hold_added(journal, partial)
        self.assertEqual(self.agy_calls(), [])
        self.blocked(partial, 'list')
        self.assertFalse(self.exists(L))

        self.check('recover --restore')
        self.assertEqual(self.live_files(), OLD)
        self.assertFalse(self.jp.exists())
        self.assertEqual(self.pp.read_bytes(), pool)
        backup, = Path(self.data_dir).glob('replaced-*.json')
        self.assertEqual(json.loads(backup.read_bytes())['files'], partial)
        self.assertEqual(self.agy_calls(), [])

    def test_y4_no_foreign_scope(self):
        real = S._run_ops
        third = {L: token(C)}
        p = self.pool()
        p['accounts'].append(S.new_account(C, third))
        self.write_pool(p)

        def collide(h, ops, expect):
            if ops == [(L, None)]:
                self.put(L, third[L])
                os.unlink(self.path(K))
            real(h, ops, expect)
        with mock.patch.object(S, '_run_ops', collide):
            self.check('use 2', 1)
        self.assertEqual(self.live_files(), third)
        self.check('list')
        self.assertEqual(self.acct(2)['files'], third)
        self.assertEqual(self.acct(0)['files'], OLD)
        self.assertFalse(self.jp.exists())

    def test_y5_manual_restore_interrupted(self):
        for before, target in ((OLD, NEW), (NEW, OLD), (OLD, OTHER)):
            for step in (len(S.switch_plan(before, target)), 1):
                with self.subTest(direction=S.ident(target), step=step):
                    self.setup_pair(before, target)
                    self.make_journal(before, S.ident(target)[1], target, step=step)
                    S.apply_exact(self.home, {**target, K: 'alien'})
                    op = 'atomic_write' if K in before else 'os.unlink'
                    self.crash('recover --restore', op, match_path=self.path(K))
                    half = {**before, K: 'alien'}
                    self.assertEqual(self.live_files(), half)
                    self.blocked(half, first=True)
                    self.assertEqual(self.acct(0)['files'], before)
                    self.check('recover --restore')
                    self.check('list')
                    self.assertEqual(self.live_files(), before)
                    self.assertEqual(self.acct(0)['files'], before)
                    self.assertFalse(self.jp.exists())

    def test_y5_manual_io_before_aux(self):
        self.make_journal(OLD, U, NEW, step=1)
        S.apply_exact(self.home, {**NEW, K: 'alien'})
        real = S.atomic_write

        def fail(path, data):
            if path == self.path(K):
                raise OSError(5, 'io')
            real(path, data)
        with mock.patch.object(S, 'atomic_write', fail):
            self.check('recover --restore', 1)
        self.assertEqual(len(self.leftovers('replaced-')), 1)
        self.blocked({**OLD, K: 'alien'}, first=True)
        self.assertEqual(self.acct(0)['files'], OLD)
        self.check('recover --restore')
        self.assertEqual(self.live_files(), OLD)

    def test_y6_committed_with_target_aux_left_behind(self):
        for before, target in ((OLD, NEW), (NEW, OLD), (OLD, OTHER)):
            with self.subTest(direction=S.ident(target)):
                self.setup_pair(before, target)
                real = S.save_pool
                suspect = {r: v for r, v in before.items() if r in S.TOKEN_FILES}
                suspect.update({r: v for r, v in target.items() if r in S.AUX_FILES})

                def old_session(pool):
                    real(pool)
                    if 'last_txn' in pool:
                        S.apply_exact(self.home, suspect)
                with mock.patch.object(S, 'save_pool', old_session):
                    self.assertIn('记了账', self.check('use 2', 1))
                self.assertEqual(self.live_files(), suspect)
                self.assertTrue(self.jp.exists())
                txn = self.pool()['last_txn']
                self.assertEqual(txn, S.load_journal()['id'])
                self.assertIn('附属', self.blocked(suspect))
                self.blocked(suspect, 'recover --restore')
                self.assertEqual(self.acct(0)['files'], before)
                self.assertEqual(self.acct(1)['files'], target)
                self.assertTrue(self.acct(1)['check_ok'])
                self.check('recover --discard')
                self.assertEqual(self.live_files(), suspect)
                self.assertEqual(self.pool()['last_txn'], txn)
                S.apply_exact(self.home, target)
                self.check('list')
                self.check('use 1')
                self.assertEqual(self.live_files(), before)

    def test_y6_after_clear_or_crash(self):
        for after_clear in (True, False):
            self.setup_pair(OLD, OTHER)
            real = S.clear_journal

            def collide():
                real()
                self.put(L, OLD[L])
            if after_clear:
                with mock.patch.object(S, 'clear_journal', collide):
                    self.check('use 2', 1)
            else:
                self.crash('use 2', 'clear_journal')
                self.put(L, OLD[L])
            self.assertTrue(self.jp.exists())
            self.blocked({L: OLD[L], K: OTHER[K]}, first=not after_clear)
            S.apply_exact(self.home, OLD)
            self.check('list', 1)
            self.check('recover --discard')
            self.check('list')
            self.assertFalse(self.jp.exists())
            self.assertEqual(self.acct(0)['files'], OLD)

    def test_y6_committed_recovery_cleanup_race(self):
        self.crash('use 2', 'clear_journal')
        real = S.clear_journal
        suspect = {L: OLD[L], Z: ''}

        def collide():
            real()
            S.apply_exact(self.home, suspect)
        with mock.patch.object(S, 'clear_journal', collide):
            self.assertIn('附属', self.check('list', 1))
        self.assertEqual(self.live_files(), suspect)
        self.assertEqual(self.acct(0)['files'], OLD)
        self.assertEqual(self.pool()['last_txn'], S.load_journal()['id'])
        self.blocked(suspect)

    def test_y9_dual_resume(self):
        self.setup_pair(DUAL, OTHER)
        self.stable(per_email={B: {'status_stdout': 'Not signed in.'}})
        self.crash('use 2', '_run_ops', when='after', nth=2, match_path=self.path(L))
        self.assertEqual(S.load_journal()['undone'][-1], L)
        self.assertEqual(self.live_files(), {**OLD, Z: ''})
        self.assertEqual(self.acct(0)['files'], DUAL)
        self.check('recover')
        self.assertEqual(self.live_files(), DUAL)
        self.check('list')
        self.assertEqual(self.acct(0)['files'], DUAL)
        self.assertFalse(self.jp.exists())
        self.stable()
        self.check('use 2')
        self.check('use 1')
        self.assertEqual(self.live_files(), DUAL)

    def test_y10_conflicting_identity(self):
        for live in ({N: token(C, rt='rt-' + U)}, {N: token('', rt='rt-' + U)},
                     {N: NEW[N], L: token(C, rt='rt-' + U)}, {L: token(C, rt='rt-' + A)}):
            with self.subTest(files=sorted(live), state=S.ident(live)):
                self.make_journal(OLD, U, NEW)
                S.apply_exact(self.home, live)
                self.assertEqual(S.live_kind(live, OLD, NEW), 'unknown')
                self.blocked(live, 'recover', first=True)
                self.blocked(live)
        S.apply_exact(self.home, {N: token(U, access='refresh'), Z: ''})
        self.check('recover', 1)
        self.assertEqual(self.live_files(), {N: token(U, access='refresh'), Z: ''})
        self.check('recover --restore')
        self.assertEqual(self.live_files(), OLD)

    def test_y10_verify_conflict(self):
        real = S.login_status
        live = {N: token(C, rt='rt-' + U), Z: ''}
        injected = []

        def change():
            result = real()
            self.put(N, live[N])
            injected.append(N)
            return result
        target = self.acct(1)
        with mock.patch.object(S, 'login_status', change):
            self.check('use 2', 1)
        self.assertEqual(injected, [N])
        self.assertEqual(self.emails(), [A, U])
        self.assertEqual(self.acct(0)['files'], OLD)
        self.assertEqual(self.acct(1), {**target, 'auto_recheck': True})
        self.assertNotIn('last_txn', self.pool())
        self.assertEqual(self.live_files(), live)
        self.assertEqual([c['args'] for c in self.agy_calls()], [['usage', '--json'], ['login', '--status']])
        self.blocked(live)
        pool = self.pp.read_bytes()
        self.check('recover --restore')
        self.assertEqual(self.live_files(), OLD)
        self.assertFalse(self.jp.exists())
        self.assertEqual(self.pp.read_bytes(), pool)
        backup, = Path(self.data_dir).glob('replaced-*.json')
        self.assertEqual(json.loads(backup.read_bytes())['files'], live)
        self.assertEqual(self.agy_calls(), [])

    def test_d3_interrupt_while_building_result(self):
        # 已提交、最后核对也做完；恰在读取 q.usage 组装成功提示时收到中断。
        verify = S._verify_target
        case = self

        class DelayedInterrupt:
            def __init__(self, q):
                self.q = q

            def __getattr__(self, name):
                if name == 'usage' and not case.jp.exists() and case.pool().get('last_txn'):
                    raise KeyboardInterrupt
                return getattr(self.q, name)

        def wrapped(*args):
            q, files = verify(*args)
            return DelayedInterrupt(q), files
        with mock.patch.object(S, '_verify_target', wrapped):
            msg = self.check('use 2', 130)
        self.assertIn('账也记好了', msg)
        self.assertEqual(self.live_files(), NEW)
        self.assertTrue(self.pool()['last_txn'])
        self.assertFalse(self.jp.exists())

    def test_d3_interrupt_reporting(self):
        real = print
        interrupted = []

        def interrupt(msg, *a, **kw):
            if '已切换到' in msg and not interrupted:
                interrupted.append(msg)
                raise KeyboardInterrupt
            real(msg, *a, **kw)
        with mock.patch('builtins.print', interrupt):
            msg = self.check('use 2', 130)
        self.assertTrue(interrupted)
        self.assertIn('已切换到', msg)
        self.assertIn(U, msg)
        self.assertEqual(self.live_files(), NEW)
        self.assertTrue(self.pool()['last_txn'])
        self.assertFalse(self.jp.exists())

    def test_d3_auto_interrupt(self):
        import contextlib
        import io
        import signal

        self.set_quota(**{A: {'gemini-5h': 0}})
        real = S.effective_remaining

        def fail_summary(*args):
            if self.pool().get('last_txn'):
                raise SystemExit(0)
            return real(*args)
        buf = io.StringIO()
        with mock.patch.object(S, 'effective_remaining', fail_summary), contextlib.redirect_stdout(buf):
            with self.assertRaises(SystemExit):
                S.auto_cycle(dict(S.CONFIG_DEFAULTS))
        self.assertIn('已切换到', buf.getvalue())
        self.assertEqual(self.live_files(), NEW)
        self.assertFalse(self.jp.exists())
        self.setup_pair()
        lines = []

        def stop_logging(msg):
            lines.append(msg)
            if len(lines) == 2:
                raise SystemExit(0)
        buf = io.StringIO()
        self.addCleanup(signal.signal, signal.SIGTERM, signal.getsignal(signal.SIGTERM))
        with mock.patch.object(S, '_log', stop_logging), contextlib.redirect_stdout(buf):
            with self.assertRaises(SystemExit):
                S.main(['auto'])
        self.assertIn('已切换到', buf.getvalue())
        self.assertEqual(self.live_files(), NEW)
        self.assertTrue(self.pool()['last_txn'])

    def test_d3_not_committed_is_not_unverified(self):
        for cmd in ('recover', 'list'):
            self.crash('use 2', 'save_pool', nth=2)
            self.assertEqual(self.live_files(), NEW)
            msg = self.check(cmd)
            self.assertNotIn('还没验证完', msg)
            self.assertIn('未提交', msg)
            self.assertEqual(self.live_files(), OLD)
            self.assertNotIn('last_txn', self.pool())

    def test_d4_partial_io(self):
        self.make_journal(OLD, U, NEW)
        S.apply_exact(self.home, NEW)
        real = S._run_ops

        def fail(h, ops, expect):
            if ops[0][0] == L:
                raise OSError(5, 'io')
            real(h, ops, expect)
        with mock.patch.object(S, '_run_ops', fail):
            msg = self.check('recover', 1)
        self.assertNotIn('没有动它', msg)
        self.assertIn('io', msg)
        self.assertIn('半路', msg)
        self.assertEqual(self.live_files(), {N: NEW[N], K: OLD[K]})
        self.assertEqual(S.load_journal()['undone'], [Z, K, L])
        self.check('list')
        self.assertEqual(self.acct(0)['files'], OLD)

    def test_d5_exception_contract(self):
        pool = self.pool()
        pool['accounts'][1]['files'] = {}
        with self.assertRaises(S.Rejected):
            S.do_switch(pool, 1, OLD, say=lambda _: None)
        self.assertEqual(self.agy_calls(), [])
        self.assertFalse(self.jp.exists())
        self.assertEqual(self.live_files(), OLD)
        self.assertIn('没动手', S.Rejected.__doc__)

        real = S.save_pool

        def change_after_commit(pool):
            real(pool)
            if 'last_txn' in pool:
                S.apply_exact(self.home, OLD)
        with mock.patch.object(S, 'save_pool', change_after_commit), \
                mock.patch.object(S, 'clear_journal', side_effect=OSError(5, 'io')):
            with self.assertRaises(S.Aborted):
                S.do_switch(self.pool(), 1, OLD, say=lambda _: None)
        self.assertEqual(self.live_files(), OLD)
        self.assertEqual(S.load_journal()['id'], self.pool()['last_txn'])
        self.assertIn('留着记录', S.Aborted.__doc__)
        self.check('list')
        self.assertFalse(self.jp.exists())

        self.setup_pair()
        self.make_journal(OLD, U, NEW)
        S.apply_exact(self.home, {**NEW, K: 'alien'})
        self.set_quota(**{A: {'gemini-5h': 0}})
        with self.assertRaises(S.Unrecovered):
            S.auto_cycle(dict(S.CONFIG_DEFAULTS))
        self.assertTrue(self.jp.exists())
        self.assertEqual(self.agy_calls(), [])
        os.unlink(self.path(K))
        with self.assertRaises(S.Unrecovered):
            S.auto_cycle(dict(S.CONFIG_DEFAULTS))
        self.check('recover --restore')
        self.assertIn('已切换到', S.auto_cycle(dict(S.CONFIG_DEFAULTS)))
        self.assertEqual(self.live_files(), NEW)
        self.assertFalse(self.jp.exists())
        self.assertIn('下次运行', S.Unrecovered.__doc__)

    def test_d7_bad_pool(self):
        for version in ('6', 6.0, False, 0, None, S.POOL_VERSION + 1):
            with self.subTest(version=version):
                self.write_pool({**self.pool(), 'version': version})
                raw = self.pp.read_bytes()
                self.assertIn('账号池', self.check('list', 1))
                self.assertEqual(self.pp.read_bytes(), raw)
        self.write_pool({'version': 2, 'accounts': [dict(email=A, files={**OLD, 'old': 'x'}, other_files=[])]})
        self.assertIn('账号池', self.check('list', 1))
        self.assertFalse(self.leftovers('accounts.json.before-'))
        self.assertFalse(self.agy_calls())

    def test_d7_bad_metadata(self):
        b64 = {'b64': base64.b64encode(OLD[L].encode()).decode()}
        for change in (dict(id=' '), dict(id='wrong'), dict(started_at=''), dict(started_at='bad'),
                       dict(undo=False), dict(v=2.0), dict(before_state='unknown', before={L: b64})):
            with self.subTest(field=list(change)):
                j = self.make_journal(OLD, U, NEW)
                S.write_journal({**j, **change})
                S.apply_exact(self.home, NEW)
                self.assertIn('不合格', self.blocked(NEW, 'recover'))

    def test_d9_stat_io(self):
        self.make_journal(OLD, U, NEW)
        S.apply_exact(self.home, NEW)
        real = os.stat

        def io(p, *a, **kw):
            if p == str(self.jp):
                raise OSError(5, 'journal io')
            return real(p, *a, **kw)
        with mock.patch('os.stat', io):
            self.assertIn('切换', self.check('list --cached'))
            self.assertIn('已恢复', self.check('recover'))  # 能直接打开，不依赖 stat
        self.assertEqual(self.live_files(), OLD)
        self.assertFalse(self.jp.exists())

    def test_d9_read_io(self):
        self.make_journal(OLD, U, NEW)
        S.apply_exact(self.home, NEW)
        for exc in (FileNotFoundError(2, 'enoent'), OSError(5, 'io')):
            with self.fail_open(str(self.jp), exc):
                self.assertIn('切换', self.blocked(NEW))
        self.check('recover')
        self.assertEqual(self.live_files(), OLD)
        self.assertIn('没有没做完', self.check('recover'))

    def test_d10_resume_after_unlink(self):
        for before, target, removed in ((OLD, NEW, N), (NEW, OLD, L)):
            self.setup_pair(before, target)
            self.make_journal(before, S.ident(target)[1], target)
            S.apply_exact(self.home, target)
            self.crash('recover', 'os.unlink', when='after', match_path=self.path(removed))
            self.assertEqual(self.live_files(), before)
            self.assertTrue(self.jp.exists())
            real = S._fsync_dir
            order = []

            def sync(d):
                order.append((d, self.jp.exists()))
                real(d)
            with mock.patch.object(S, '_fsync_dir', sync):
                self.check('recover')
            self.assertIn((self.path(S.AUTH_DIR), True), order)
            self.assertFalse(self.jp.exists())
            self.assertEqual(self.pool()['accounts'][0]['files'], before)

    def test_rollback_prefixes(self):
        starts = [OLD, NEW, OTHER, DUAL, {**OLD, N: NEW[N]}, {L: 'invalid'}, {}, {K: 'aux'}]
        outputs = [OLD, NEW, OTHER, DUAL]
        real = S._run_ops
        trials = 0
        for before, target in itertools.product(starts, outputs):
            if S.same_login(before, target):
                continue
            plan = S.switch_plan(before, target)
            for count in range(len(plan) + 1):
                S.apply_exact(self.home, before)
                real(self.home, plan[:count], before)
                live = self.live_files()
                for step in range(count, min(len(plan), count + 1) + 1):
                    S.apply_exact(self.home, live)
                    j = self.make_journal(before, S.ident(target)[1], target, step=step)
                    with mock.patch.object(S, '_run_ops', wraps=real) as ops:
                        out = S._rollback(j)
                    self.assertEqual(out.kind, 'restored', (out, step, count))
                    self.assertEqual(self.live_files(), before)
                    prefix = dict(live)
                    undone = []
                    for call in ops.call_args_list:
                        (rel, data), = call.args[1]
                        undone.append(rel)
                        for applied in (False, True):
                            if applied:
                                if data is None:
                                    prefix.pop(rel, None)
                                else:
                                    prefix[rel] = data
                            S.apply_exact(self.home, prefix)
                            j = self.make_journal(before, S.ident(target)[1], target, step=step, undone=undone[:])
                            out = S._rollback(j)
                            trials += 1
                            self.assertEqual(out.kind, 'restored', (out, step, count, undone, applied))
                            self.assertEqual(self.live_files(), before)
                            self.assertFalse(self.jp.exists())
        self.assertGreater(trials, 300)

    def test_rollback_skip_seen_matrix(self):
        third = token(C)
        states = [OLD, NEW, {}, {L: third}, {**NEW, K: 'foreign'}, {**NEW, L: third},
                  {**NEW, L: OLD[L]}, {L: 'bad-token', N: NEW[N]}]
        for flags, seen, live in itertools.product(itertools.product((False, True), repeat=4),
                                                   (None, NEW, {}, {**NEW, K: 'foreign'}), states):
            skip = tuple(r for r, flag in zip(S.KNOWN_FILES, flags) if flag)
            j = self.make_journal(OLD, U, NEW)
            S.apply_exact(self.home, live)
            out = S._rollback(j, skip=skip, seen=seen)
            after = self.live_files()
            self.assertEqual(self.jp.exists(), out.kind == 'stuck')
            for rel in skip:
                self.assertEqual(after.get(rel), live.get(rel))
            if out.kind == 'restored':
                self.assertFalse(skip)
                self.assertEqual(after, OLD)
            if after.get(L) == third:
                self.assertNotEqual(after.get(K), OLD[K], (skip, live, out))
