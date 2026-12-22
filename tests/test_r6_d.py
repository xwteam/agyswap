"""第六轮 d：只用临时 HOME、合成登录和 fake_agy 检查最终落盘结果。"""
import datetime as dt
import json
import os
from pathlib import Path
import tempfile
from unittest.mock import patch

from test_r4_w3 import A, B, U, LEGACY, UNIFIED, SESSION, SCOPE, LaneBase, S, cred


class StableReads(LaneBase):
    def setUp(self):
        super().setUp()
        self.a, self.u = self.seed_au()
        self.original = self.pool()
        self.clear_calls()

    def next_read(self):
        d = json.loads(self.run_swap('list', '--cached', '--json').stdout)
        return d['active']

    def command(self, args):
        if args[0] == 'auto':
            return 0, self.auto(min_dwell=0), ''
        return self.call(*args)

    def miss(self, path, at=lambda: True, *, opening=False):
        real = open if opening else os.lstat
        hit = []

        def injected(p, *a, **kw):
            if p == path and not hit and at() and (not opening or a[:1] == ('rb',)):
                hit.append(p)
                raise FileNotFoundError(p)
            return real(p, *a, **kw)

        return patch('builtins.open' if opening else 'os.lstat', injected), hit

    def source(self, files):
        src = tempfile.mkdtemp(dir=self.home)
        for rel, value in files.items():
            p = Path(src, rel)
            p.parent.mkdir(parents=True, exist_ok=True)
            p.write_text(value)
        return src

    def test_r1_source_does_not_import_a_missing_session_or_mixed_login(self):
        for files, missing in ((self.u, SESSION),
                               ({**self.u, LEGACY: json.dumps(cred(A, rt='new-A')), SCOPE: 'U-scope'}, UNIFIED)):
            for opening in (False, True):
                with self.subTest(missing=missing, opening=opening):
                    src = self.source(files)
                    fault, hit = self.miss(os.path.join(src, missing), opening=opening)
                    self.clear_calls()
                    with fault:
                        rc, out, err = self.call('add', '--from', src)
                    self.assertEqual(len(hit), 1)
                    self.assertIn('读不完整', out + err)
                    self.assertEqual(rc, 1)
                    self.assertEqual(self.agy_calls(), [])
                    self.assertEqual(self.next_read(), A)
                    self.assertEqual(self.pool(), self.original)
                    self.assertEqual(Path(src, missing).read_text(), files[missing])

    def test_r1_isolated_import_final_sample_retains_unaccepted_copy(self):
        src = self.source(self.u)
        real = os.lstat
        hit = []

        def miss(path, *a, **kw):
            if (not hit and '/iso-' in str(path) and str(path).endswith(SESSION)
                    and len(self.calls_in('iso')) == 2):
                hit.append(path)
                raise FileNotFoundError(path)
            return real(path, *a, **kw)

        with patch('os.lstat', miss):
            rc, out, err = self.call('add', '--from', src)
        self.assertEqual(len(hit), 1)
        self.assertEqual(rc, 1, out + err)
        self.assertEqual(self.next_read(), A)
        self.assertEqual(self.pool(), self.original)
        kept = self.leftovers('kept-iso-')
        self.assertEqual(len(kept), 1)
        self.assertEqual(Path(self.data_dir, kept[0], SESSION).read_text(), self.u[SESSION])

    def test_r1_interactive_login_keeps_new_session_after_false_absence(self):
        real = os.lstat
        hits = []

        def miss(path, *a, **kw):
            if not hits and '/login-' in str(path) and str(path).endswith(SESSION):
                hits.append(path)
                raise FileNotFoundError(path)
            return real(path, *a, **kw)

        with tempfile.TemporaryFile(mode='w+') as stdin:
            stdin.write('user@fake.test\n')
            stdin.seek(0)
            run_child = S._run_child

            def inherited_stdin(argv, **kwargs):
                # Popen 默认继承描述符 0；测试把虚拟终端的输入交给实际 fake 进程。
                if argv[1:] == ['login', '--no-browser']:
                    kwargs['stdin'] = stdin
                return run_child(argv, **kwargs)

            with patch('os.lstat', miss), patch.object(S, '_run_child', inherited_stdin):
                rc, out, err = self.call('add')
        self.assertEqual(len(hits), 1)
        self.assertEqual(rc, 1, out + err)
        self.assertEqual(Path(hits[0]).read_bytes(), b'')
        self.assertEqual(self.next_read(), A)
        self.assertEqual(self.pool(), self.original)

    def test_r1_target_does_not_commit_after_false_absence(self):
        fault, hit = self.miss(self.path(SESSION), lambda: len(self.calls_in('live')) == 3)
        with fault:
            rc, out, err = self.call('use', U)
        self.assertEqual(len(hit), 1)
        self.assertEqual(rc, 1, out + err)
        self.next_read()
        self.assertNotIn('last_txn', self.pool())
        self.assertEqual([a['files'] for a in self.pool()['accounts']], [self.a, self.u])
        self.assertEqual(self.acct(1)['usage'], self.original['accounts'][1]['usage'])

    def test_r2_each_live_route_rejects_foreign_usage_and_auth(self):
        for args in (('list', '--json'), ('save',), ('use', U), ('auto',)):
            for change in ('false-miss', 'real-move'):
                for auth in (False, True):
                    with self.subTest(args=args, change=change, auth=auth):
                        self.apply_live(self.a)
                        self.write_pool(self.original)
                        self.clear_calls()
                        self.set_quota(**{A: {'gemini-weekly': .03}, U: {'gemini-weekly': .93}})
                        self.behavior(per_email={U: {'usage_stderr': 'invalid_grant'}} if auth else {})
                        launch, read = S._run_agy, S._read_known
                        moved = []

                        def both(*a, **kw):
                            self.put(UNIFIED, self.u[UNIFIED])
                            return launch(*a, **kw)

                        def moving(h, rel):
                            result = read(h, rel)
                            if rel == LEGACY and not moved and self.agy_calls():
                                os.replace(self.path(UNIFIED), self.path(LEGACY))
                                moved.append(True)
                            return result

                        if change == 'false-miss':
                            fault, hit = self.miss(self.path(UNIFIED), lambda: bool(self.agy_calls()))
                        else:
                            fault, hit = patch.object(S, '_read_known', moving), moved
                        with patch.object(S, '_run_agy', both), fault:
                            rc, out, err = self.command(args)
                        self.assertEqual(len(hit), 1)
                        self.assertEqual(self.calls_in('live'), [['usage', '--json']])
                        self.assertIn('这次的结果没记' if args[0] == 'list' else '改了', out + err)
                        self.assertEqual(rc, int(args[0] in ('save', 'use')))
                        if args[0] == 'list':
                            self.assertFalse(json.loads(out)['accounts'][0]['fresh'])
                        self.assertEqual(self.next_read(), U if moved else None)
                        self.assertEqual(self.pool(), self.original)

    def test_r3_truncation_during_open_or_read_never_overwrites_scope(self):
        for after_open in (False, True):
            with self.subTest(after_open=after_open):
                real, opened = open, []
                self.clear_calls()

                def truncate(p, *a, **kw):
                    if p != self.path(SCOPE) or a[:1] != ('rb',) or opened or not self.agy_calls():
                        return real(p, *a, **kw)
                    if not after_open:
                        opened.append(real(p, 'w'))
                        opened[0].write('new-late')
                        return real(p, *a, **kw)

                    class TruncateDuringRead:
                        def __enter__(inner):
                            return inner

                        def __exit__(inner, *exc):
                            fd.close()

                        def fileno(inner):
                            return fd.fileno()

                        def read(inner, *args):
                            opened.append(real(p, 'w'))
                            opened[0].write('new-late')
                            return fd.read(*args)

                    fd = real(p, *a, **kw)
                    return TruncateDuringRead()

                try:
                    with patch('builtins.open', truncate):
                        rc, out, err = self.call('use', U)
                finally:
                    for f in opened:
                        f.close()
                self.assertEqual(len(opened), 1)
                self.assertEqual(rc, 1, out + err)
                self.assertEqual(self.next_read(), A)
                self.assertEqual(self.pool(), self.original)
                self.assertEqual(self.read(SCOPE), 'new-late')
                self.apply_live(self.a)

    def test_r3_short_read_with_unchanged_fstat_is_not_a_valid_empty_scope(self):
        real, hits = open, []

        def short(p, *a, **kw):
            f = real(p, *a, **kw)
            if p == self.path(SCOPE) and a[:1] == ('rb',) and self.agy_calls():
                hits.append(p)
                f.read = lambda *args: b''
            return f

        with patch('builtins.open', short):
            rc, out, err = self.call('use', U)
        self.assertTrue(hits)
        self.assertEqual(rc, 1, out + err)
        self.assertEqual(self.next_read(), A)
        self.assertEqual(self.pool(), self.original)
        self.assert_no_switch(self.a)

    def test_6b_e5_protects_validated_import_when_live_main_read_misses(self):
        self.put(SCOPE, 'A-visible')
        self.behavior(write_scope_on_usage='A-imported')
        fault, hit = self.miss(self.path(LEGACY), lambda: len(self.calls_in('iso')) == 2)
        with fault:
            rc, out, err = self.call('add', '--from', self.home)
        self.assertEqual(len(hit), 1)
        self.assertEqual(rc, 0, out + err)
        imported = self.acct(0)['files']
        self.assertEqual(imported[SCOPE], 'A-imported')
        self.behavior()
        before = self.live_files()
        self.assertIn('没收进池', self.run_swap('list').stdout)
        self.assertEqual(self.acct(0)['files'], imported)
        self.assertEqual(self.live_files(), before)
        r = self.run_swap('save')
        self.assertEqual(self.acct(0)['files'], before)
        self.assertEqual(self.acct(1), self.original['accounts'][1])
        backup, = [n for n in self.leftovers('replaced-') if n in r.stdout]
        self.assertFalse(backup.startswith(('replaced-isolated-', 'replaced-unadopted-')))
        self.assertIn(imported, [b['files'] for b in self.read_backups()])

    def test_6b_e7_dangling_auth_or_config_parent_is_not_deleted(self):
        for rel in (S.CONF_DIR, S.AUTH_DIR, '.gemini', '.config'):
            parent = Path(self.path(rel))
            moved = parent.with_name(parent.name + '-offline')
            parent.rename(moved)
            parent.symlink_to('dangling')
            try:
                for args in (('save',), ('list',), ('use', U), ('auto',)):
                    with self.subTest(parent=rel, args=args):
                        # 认证 / 配置目录已纳入归属绑定（PLAN 第十五节甲1）：真实目录变了，
                        # 拿锁时就拒绝，比读现场更早；自动切换的主循环把它记成「没法继续」。
                        try:
                            rc, out, err = self.command(args)
                        except S.SwapError as e:
                            rc, out, err = 1, '', str(e)
                        self.assertEqual(rc, 1, out + err)
                        self.assertIn('核实归属', out + err)
                        # 绑定检查之外，稳定快照自己也要认出读不全（两道各自成立）
                        self.assertTrue(S.snapshot().problems)
                        # 只看缓存的入口同样不能把这份现场报成「没有附件」或某个号
                        crc, cout, cerr = self.call('list', '--cached', '--json')
                        self.assertEqual(crc, 1, cout + cerr)
                        self.assertIn('核实归属', cout + cerr)
                        self.assertEqual(self.pool(), self.original)
                        self.assertEqual(self.agy_calls(), [])
            finally:
                parent.unlink()
                moved.rename(parent)
            self.assertEqual(self.next_read(), A)

    def test_stable_snapshot_bounds_retries_for_content_that_keeps_changing(self):
        read = S._read_known
        hits = []

        def changing(h, rel):
            got = read(h, rel)
            if rel == SCOPE:
                hits.append(got[0])
                self.put(SCOPE, str(len(hits)))
            return got

        with patch.object(S, '_read_known', changing):
            rc, out, err = self.call('save')
        self.assertEqual(rc, 1, out + err)
        self.assertIn('读不完整', out + err)
        self.assertGreater(len(hits), 1)
        self.assertLessEqual(len(hits), 8)
        self.assertEqual(self.agy_calls(), [])
        self.assertEqual(self.next_read(), A)
        self.assertEqual(self.pool(), self.original)


class Decisions(LaneBase):
    def setUp(self):
        super().setUp()
        self.a, self.u = self.seed_au()
        self.original = self.pool()
        self.clear_calls()

    def reset(self):
        self.apply_live(self.a)
        self.write_pool(self.original)
        self.clear_calls()
        self.behavior()

    def active(self):
        return json.loads(self.run_swap('list', '--cached', '--json').stdout)['active']

    def test_r6_json_does_not_reverse_auth_decision(self):
        for msg, stderr in [('Error: Slack: 401 Unauthorized', ''), ('[Slack] invalid_grant', ''),
                            ('invalid_grant', 'Slack: refreshing credentials'),
                            ('invalid_grant', 'MCP server foo: refreshing credentials'),
                            ('Warning: Not signed in to Antigravity.', ''),
                            ('Error: Not signed in to Antigravity.', '')]:
            for wrapped in (False, True):
                with self.subTest(msg=msg, wrapped=wrapped):
                    self.reset()
                    rendered = json.dumps({'status': 'ERROR', 'command': {'errors': [
                        {'message': '\x1b[31m' + msg + '\x1b[0m'}]}}) if wrapped else msg
                    self.behavior(per_email={A: {'usage_stdout': rendered, 'usage_stderr': stderr}})
                    direct = not wrapped and msg == 'Error: Not signed in to Antigravity.'
                    self.assertEqual(S.classify_error(rendered, stderr), 'auth' if direct else 'error')
                    if direct:
                        self.auto(min_dwell=0)
                        self.assertEqual(self.active(), U)
                        self.assertEqual(self.acct(0)['last_kind'], 'auth')
                        self.assertTrue(self.acct(0)['broken'])
                    else:
                        self.auto(min_dwell=0)
                        self.assertEqual(self.active(), A)
                        self.assertEqual(self.calls_in('live'), [['usage', '--json']])
                        self.assertEqual(self.acct(0)['last_kind'], 'other')
                        self.assertEqual(self.acct(1), self.original['accounts'][1])
                        self.assertNotIn('broken', self.acct(0))
                    self.assertEqual([a['files'] for a in self.pool()['accounts']], [self.a, self.u])

    def test_r6_manual_use_rejects_wrapped_primary_usage_without_marking_broken(self):
        self.behavior(per_email={U: {'usage_stdout': json.dumps({'status': 'ERROR', 'error': [
            'Error: Not signed in to Antigravity.']})}})
        self.run_swap('use', U, ok=False)
        self.assertEqual(self.active(), A)
        self.assertEqual(self.acct(1)['last_kind'], 'other')
        self.assertNotIn('broken', self.acct(1))
        self.assertEqual([a['files'] for a in self.pool()['accounts']], [self.a, self.u])
        self.assert_no_switch(self.a)

    def test_r7_contradictory_status_never_commits_or_marks_broken(self):
        for text in ('Warning: Not signed in to Antigravity.',
                     'Not signed in to Antigravity. Run agy login to sign in.',
                     'Antigravity: Not signed in.', 'Not signed in to github.com.'):
            foreign = 'github.com' in text
            for automatic in (False, True):
                for wrapped in (False, True):
                    with self.subTest(text=text, automatic=automatic, wrapped=wrapped):
                        self.reset()
                        sign_in = f'Signed in as {U}.'
                        if wrapped:
                            # 只包装反证；登录正证据必须是真正的 stdout 状态行。
                            message = json.dumps({'warnings': [{'message': text}]})
                        else:
                            message = text
                        self.behavior(per_email={U: dict(status_stdout=sign_in, status_stderr=message,
                                                         status_exit_code=0, **({} if automatic else
                                                         {'usage_stderr': 'network timeout'}))})
                        if automatic:
                            self.set_quota(**{A: {'gemini-5h': 0}})
                            out = self.auto(min_dwell=0)
                        else:
                            r = self.run_swap('use', U, ok=foreign)
                            out = r.stdout + r.stderr
                        self.assertEqual(self.active(), U if foreign else A)
                        self.assertEqual(bool(self.pool().get('last_txn')), foreign)
                        self.assertFalse(self.acct(1).get('broken'))
                        self.assertEqual([a['files'] for a in self.pool()['accounts']], [self.a, self.u])
                        if not foreign:
                            self.assertIn('互相矛盾', out)
                            self.assertEqual(self.acct(1)['last_kind'], 'other')

    def test_contradictory_usage_output_is_not_auth_or_manual_network_allowance(self):
        def contradiction(email):
            return dict(usage_stdout=json.dumps({'status': 'ERROR', 'details': [
                f'Signed in as {email}.', {'message': 'Warning: Not signed in to Antigravity.'}]}))

        self.behavior(per_email={A: contradiction(A)})
        self.auto(min_dwell=0)
        self.assertEqual(self.active(), A)
        self.assertFalse(self.acct(0).get('broken'))
        self.assertEqual(self.acct(0)['usage'], self.original['accounts'][0]['usage'])
        self.assertEqual(self.acct(1), self.original['accounts'][1])
        self.assert_no_switch(self.a)

        self.reset()
        self.behavior(per_email={U: contradiction(U)})
        r = self.run_swap('use', U, ok=False)
        self.assertIn('矛盾', r.stderr)
        self.assertEqual(self.active(), A)
        self.assertFalse(self.acct(1).get('broken'))
        self.assertEqual(self.acct(1)['usage'], self.original['accounts'][1]['usage'])
        self.assertEqual([a['files'] for a in self.pool()['accounts']], [self.a, self.u])
        self.assert_no_switch(self.a)

    def test_r11_future_dwell_cooling_and_caches(self):
        future = (S.now_utc() + dt.timedelta(days=2)).isoformat()
        for field in ('dwell', 'cooling', 'ok-low', 'ok-high', 'other', 'auth', 'usage-at'):
            with self.subTest(field=field):
                self.reset()
                self.set_quota(**{A: {'gemini-5h': 0}})
                p = self.pool()
                u = p['accounts'][1]
                if field == 'dwell':
                    p['last_switch_at'] = future
                elif field == 'cooling':
                    u.update(live_rejects=S.LIVE_REJECT_LIMIT, live_rejected_at=future)
                elif field == 'usage-at':
                    u['usage']['at'] = future
                    u['usage']['buckets']['gemini-weekly']['remaining'] = 0
                else:
                    u['checked_at'] = future
                    if field == 'ok-low':
                        u['usage']['buckets']['gemini-weekly']['remaining'] = 0
                    if field in ('other', 'auth'):
                        u.update(last_kind=field, check_ok=False, broken=field == 'auth')
                self.write_pool(p)
                self.auto(min_dwell=0)
                self.assertEqual(self.active(), U)
                self.assertEqual(len(self.calls_in('iso')), int(field != 'dwell'))
                self.assertTrue(self.acct(1)['check_ok'])
                self.assertEqual([a['files'] for a in self.pool()['accounts']], [self.a, self.u])

    def test_future_cooldown_probe_failure_cannot_repeat_each_round(self):
        p = self.pool()
        p['accounts'][1].update(live_rejects=S.LIVE_REJECT_LIMIT,
                                live_rejected_at=(S.now_utc() + dt.timedelta(days=2)).isoformat())
        self.write_pool(p)
        self.set_quota(**{A: {'gemini-5h': 0}})
        self.behavior(per_email={U: {'usage_stderr': 'network timeout'}})
        self.auto(min_dwell=0)
        self.assertEqual(self.calls_in('iso'), [['usage', '--json']])
        self.assertEqual(self.active(), A)
        self.assertEqual(self.acct(1)['last_kind'], 'other')
        first = self.acct(1)
        self.clear_calls()
        self.auto(min_dwell=0)
        self.assertEqual(self.calls_in('iso'), [])
        self.assertEqual(self.active(), A)
        self.assertEqual(self.acct(1), first)
        self.assert_no_switch(self.a)

    def test_pct_display_is_short_and_respects_integer_threshold_side(self):
        self.set_quota(**{U: {'gemini-weekly': .349411189556, 'gemini-5h': .04999,
                             '3p-weekly': .05001, '3p-5h': .345}})
        r = self.run_swap('use', U)
        for text in ('34.94%', '<5%', '>5%', '34.5%'):
            self.assertIn(text, r.stdout)
        self.assertNotIn('34.941', r.stdout)
        self.assertEqual(self.active(), U)
        self.assertEqual(self.weekly(1), .349411189556)


    def test_b08_scope_all_needs_each_of_four_buckets(self):
        ids = ('gemini-5h', 'gemini-weekly', '3p-5h', '3p-weekly')
        for bucket in ids:
            for state in ('low', 'missing', 'duplicate'):
                with self.subTest(bucket=bucket, state=state):
                    self.reset()
                    self.set_quota(**{A: {'gemini-5h': 0}, U: {r: .9 for r in ids}})
                    data = [{'id': r, 'remaining_fraction': 0 if r == bucket and state == 'low' else .9}
                            for r in ids if r != bucket or state != 'missing']
                    if state == 'duplicate':
                        data.append({'id': bucket, 'remaining_fraction': .97})
                    response = {'status': 'SUCCESS', 'command': {'data': {'groups': [{'buckets': data}]}}}
                    self.behavior(per_email={U: {'usage_stdout': json.dumps(response), 'usage_exit_code': 0}})
                    self.backdate([1], 901)
                    self.auto(scope='all', min_dwell=0)
                    self.assertEqual(self.active(), A)
                    self.assert_no_switch(self.a)
                    self.assertEqual(self.calls_in('live'), [['usage', '--json']])
                    self.assertEqual(self.calls_in('iso'), [['usage', '--json']])
                    self.assertEqual([a['files'] for a in self.pool()['accounts']], [self.a, self.u])
                    buckets = self.acct(1)['usage']['buckets']
                    if state == 'missing':
                        self.assertNotIn(bucket, buckets)
                    else:
                        self.assertEqual(buckets[bucket]['remaining'], 0 if state == 'low' else None)

    def test_c14_rejection_then_attachment_change_stops_before_next_candidate(self):
        self.run_swap('add', stdin=B + '\n')
        p = self.pool()
        b = p['accounts'][2]['files']
        for candidate, weekly in zip(p['accounts'][1:], (.95, .8)):
            candidate['checked_at'] = S.now_iso()
            candidate['usage']['buckets']['gemini-weekly']['remaining'] = weekly
        self.write_pool(p)
        self.clear_calls()
        self.set_quota(**{A: {'gemini-5h': 0}, U: {'gemini-5h': 0}, B: {'gemini-weekly': .8}})
        save, hits = S.save_pool, []

        def remove_scope_after_rejection(pool):
            save(pool)
            if not hits and self.acct(1).get('live_rejects') == 1:
                hits.append((self.live_files(), self.journal_exists()))
                os.unlink(self.path(SCOPE))

        with patch.object(S, 'save_pool', remove_scope_after_rejection):
            msg = self.auto(min_dwell=0)
        self.assertEqual(hits, [(self.a, False)])
        self.assertIn('现场变了，这轮到此为止', msg)
        self.assertEqual(self.active(), A)
        self.assertEqual(self.live_files(), {LEGACY: self.a[LEGACY]})
        self.assertNotIn('last_txn', self.pool())
        self.assertEqual(self.calls_in('live'), [['usage', '--json'], ['usage', '--json'],
                                                  ['login', '--status'], ['usage', '--json']])
        self.assertEqual([a['files'] for a in self.pool()['accounts']], [self.a, self.u, b])
        self.assertEqual(self.acct(1)['usage']['buckets']['gemini-5h']['remaining'], 0)
        self.assertEqual(self.acct(2), p['accounts'][2])
        # 第十六节新乙6：撤回之后现场又变了，要重新留下带证据的记录；
        # 后面的命令不能把少了附件的这组现场收给原号，只能由人了结。
        self.assertTrue(self.journal_exists())
        self.clear_calls()
        r = self.run_swap('list', ok=False)
        self.assertEqual(r.returncode, 1, r.stdout + r.stderr)
        self.assertIn('需人工了结', r.stdout + r.stderr)
        self.assertEqual(self.agy_calls(), [])
        self.assertEqual([a['files'] for a in self.pool()['accounts']], [self.a, self.u, b])
        self.assertEqual(self.live_files(), {LEGACY: self.a[LEGACY]})
