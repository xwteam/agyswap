"""第五轮 5c：只用 LaneBase 的临时 HOME、假 agy 和合成登录。"""
import base64
import errno
import json
import os
from pathlib import Path
from unittest.mock import patch

from crashkit import run_and_exit_at
from test_r4_w3 import A, B, U, LEGACY, UNIFIED, SCOPE, SESSION, LaneBase, S, cred


def fail_nth(fn, matches, n, code=errno.ENOENT):
    def wrapped(*args, **kw):
        nonlocal n
        if matches(*args):
            n -= 1
            if n == 0:
                raise OSError(code, '5c probe')
        return fn(*args, **kw)
    return wrapped


class Review5c(LaneBase):
    def setUp(self):
        super().setUp()
        self.a, self.u = self.seed_au()
        self.clear_calls()

    def sequence(self):
        return ''.join('i' if c['home'] != self.home else 's' if 'login' in c['args'] else 'v'
                       for c in self.agy_calls())

    def assert_pair(self, live):
        self.assertFalse(self.journal_exists())
        self.assertEqual(self.live_files(), live)
        self.assertEqual([(a['email'], a['files']) for a in self.pool()['accounts']], [(A, self.a), (U, self.u)])

    def low(self):
        self.set_quota(**{A: {'gemini-5h': 0}})

    def round_trip(self):
        self.behavior()
        self.run_swap('list')
        self.run_swap('use', U)
        self.assert_pair(self.u)
        self.run_swap('use', A)
        self.assert_pair(self.a)

    def test_scope_false_absence(self):
        self.low()
        cases = [(('list', '--json'), 0), (('list', '--json'), 1), (('save',), 1),
                 (('use', U), 1), (('auto', '--once'), 1), (('auto', '--once'), 2)]
        for cmd, queries in cases:
            with self.subTest(cmd=cmd, queries=queries):
                self.clear_calls()
                pool = self.pool()
                pool['accounts'][0]['usage']['buckets']['gemini-5h']['remaining'] = .95
                self.write_pool(pool)
                lstat, hits = os.lstat, []

                def miss(path, *a, **kw):
                    if path == self.path(SCOPE) and not hits and len(self.agy_calls()) == queries:
                        hits.append(path)
                        raise FileNotFoundError(path)
                    return lstat(path, *a, **kw)

                with patch('os.lstat', miss):
                    if cmd[0] == 'auto':
                        rc, out, err = 0, self.auto(), ''
                    else:
                        rc, out, err = self.call(*cmd)
                self.assertEqual(hits, [self.path(SCOPE)])
                self.assertEqual(self.sequence(), 'v' * queries)
                self.assert_pair(self.a)
                if queries < 2:
                    self.assertEqual(self.pool(), pool)
                else:
                    # 初查是真的且已经记账；切走前这笔假缺失不可覆写初查。
                    self.assertEqual(self.acct(0)['usage']['buckets']['gemini-5h']['remaining'], 0)
                    self.assertEqual(self.acct(1), pool['accounts'][1])
                self.assertEqual(rc, int(cmd[0] in ('save', 'use')), (out, err))
                self.assertIn('改了' if queries else '读不完整', out + err)
                if cmd[0] == 'list':
                    self.assertFalse(json.loads(out)['accounts'][0]['fresh'])
        self.round_trip()

    def test_scope_parent_is_not_directory(self):
        parent = Path(self.path(SCOPE)).parent
        moved = parent.with_name('moved')
        parent.rename(moved)
        parent.touch()
        try:
            out = self.run_swap('list', '--json').stdout
            self.assertEqual(self.acct(0)['files'], self.a)
            self.assertFalse(json.loads(out)['accounts'][0]['fresh'])
            self.assertEqual(self.sequence(), '')
        finally:
            parent.unlink()
            moved.rename(parent)
        self.round_trip()

    def test_migration_needs_stable_second_query(self):
        self.behavior(migrate_on_usage=True)
        out = json.loads(self.run_swap('list', '--json').stdout)
        self.assertTrue(out['accounts'][0]['fresh'])
        self.assertEqual(self.acct(0)['files'], self.a)
        self.assertIn(UNIFIED, self.live_files())
        self.a = self.live_files()
        self.round_trip()

    def test_rm_false_absence(self):
        lstat, hits = os.lstat, []

        def miss(path, *a, **kw):
            if path == self.path(LEGACY) and not hits and self.leftovers('replaced-'):
                hits.append(path)
                raise FileNotFoundError(path)
            return lstat(path, *a, **kw)

        with patch('os.lstat', miss):
            rc, out, err = self.call('rm', '1', '-y')
        self.assertEqual(hits, [self.path(LEGACY)])
        self.assertEqual(rc, 0, err)
        self.assertEqual(len(self.pool().get('unmanaged', [])), 1)
        self.assertNotIn('它就是', out)
        self.run_swap('use', U)
        self.set_quota(**{U: {'gemini-5h': 0}})
        self.assertIn('一个号', self.auto(min_dwell=0))
        self.assertEqual(self.emails(), [U])
        self.assertEqual(self.live_files(), self.u)
        self.assertEqual(self.acct(0)['files'], self.u)
        self.assertEqual([b['files'] for b in self.read_backups()], [self.a, self.a])

    def test_discard_cannot_expose_partial_switch(self):
        r = run_and_exit_at(['use', '2'], self.env, 'os.unlink', when='after', match_path=self.path(LEGACY))
        self.assertEqual(r.returncode, 77)
        half = {UNIFIED: self.u[UNIFIED], SCOPE: 'A-scope'}
        self.assertEqual(self.live_files(), half)
        journal = Path(S.journal_path()).read_bytes()
        bad = fail_nth(open, lambda p, *a: p == self.pool_path, 1, errno.EIO)
        with patch('builtins.open', bad):
            rc, _, err = self.call('recover', '--discard')
        self.assertEqual(rc, 1)
        for text in ('accounts.json.before-*', 'replaced-*.json', 'switch-journal.json', '自己确认'):
            self.assertIn(text, err)
        self.assertEqual(Path(S.journal_path()).read_bytes(), journal)
        self.assertEqual(self.live_files(), half)
        self.auto()
        self.assert_pair(self.a)
        self.round_trip()

    def test_duplicate_email_blocks_read_and_delete(self):
        pool = self.pool()
        for email in (A, A.upper()):
            with self.subTest(email=email):
                duplicate = dict(pool['accounts'][0], email=email, files={**self.a, SCOPE: 'second'})
                self.write_pool(dict(pool, accounts=[pool['accounts'][0], duplicate, pool['accounts'][1]]))
                before = Path(self.pool_path).read_bytes()
                for cmd in (('rm', '2', '-y'), ('list', '--json'), ('list', '--cached'), ('auto', '--once')):
                    result = self.run_swap(*cmd, ok=False)
                    self.assertIn('重复', result.stderr)
                    self.assertEqual(result.returncode, 1)
                    self.assertEqual(Path(self.pool_path).read_bytes(), before)
                self.assertEqual(self.read_backups(), [])
                self.assertEqual(self.sequence(), '')
        self.write_pool(pool)
        self.round_trip()

    def test_foreign_auth(self):
        for text in ('Error: Slack: 401 Unauthorized', '[Slack] 401 Unauthorized', 'Slack:401 Unauthorized',
                     'MCP server Foo:\nnot signed in; run agy mcp login Foo', 'Error: [Slack] invalid_grant'):
            with self.subTest(text=text):
                self.behavior(per_email={A: {'usage_stderr': text}})
                self.clear_calls()
                self.auto(min_dwell=0)
                self.assertEqual(self.sequence(), 'v')
                self.assertNotIn('broken', self.acct(0))
                self.assertEqual(self.acct(0)['last_kind'], 'other')
                self.assert_pair(self.a)
        self.assertEqual(S.classify_error('Not signed in to Antigravity.'), 'auth')
        self.assertEqual(S.classify_error('Not signed in to Antigravity.example.org.'), 'error')
        self.round_trip()

    def test_manual_rejection_requires_isolated_retry(self):
        self.low()
        self.behavior(per_email={U: {'status_stderr': 'You are not logged into Antigravity.',
                                     'usage_stderr': 'invalid_grant'}})
        bad = fail_nth(os.replace, lambda src, dst: dst == self.pool_path, 2, errno.EIO)
        with patch('os.replace', bad):
            rc, _, err = self.call('use', U)
        self.assertEqual(rc, 1)
        self.assertIn('没能把这次的结果记进账号池', err)
        self.assertEqual(self.sequence(), 'vs')
        self.assert_pair(self.a)
        self.assertTrue(self.acct(1).get('auto_recheck'))
        self.clear_calls()
        self.run_swap('auto', '--once')
        self.assertEqual(self.sequence(), 'vi')
        self.assertTrue(self.acct(1)['broken'])
        self.assertNotIn('auto_recheck', self.acct(1))
        self.assert_pair(self.a)
        self.round_trip()

    def test_manual_recheck_without_outgoing_account(self):
        self.apply_live({})
        self.behavior(per_email={U: {'status_stderr': 'Not signed in.', 'usage_stderr': 'invalid_grant'}})
        bad = fail_nth(os.replace, lambda src, dst: dst == self.pool_path, 2, errno.EIO)
        with patch('os.replace', bad):
            self.assertEqual(self.call('use', U)[0], 1)
        self.assert_pair({})
        self.assertTrue(self.acct(1).get('auto_recheck'))
        self.apply_live(self.a)
        self.low()
        self.clear_calls()
        self.run_swap('auto', '--once')
        self.assertEqual(self.sequence(), 'vi')
        self.assert_pair(self.a)

    def test_duplicate_bucket(self):
        self.low()
        for values in ((0, .91), (.91, 0), (0, .91, .99)):
            with self.subTest(values=values):
                self.backdate([1], 901)
                buckets = [{'id': 'gemini-weekly', 'remaining_fraction': 1}]
                buckets.extend({'id': 'gemini-5h', 'remaining_fraction': v} for v in values)
                response = {'status': 'SUCCESS', 'command': {'data': {'groups': [{'buckets': buckets}]}}}
                self.behavior(per_email={U: {'usage_stdout': json.dumps(response), 'usage_exit_code': 0}})
                self.clear_calls()
                self.auto()
                self.assertEqual(self.sequence(), 'vi')
                self.assertIsNone(self.acct(1)['usage']['buckets']['gemini-5h']['remaining'])
                self.assert_pair(self.a)
        self.round_trip()

    def test_status_contradiction(self):
        for text in ('Error: Please sign in to view account usage.', 'not signed in to Antigravity.',
                     'Antigravity: You are not logged into Antigravity.'):
            with self.subTest(text=text):
                self.behavior(per_email={U: {'status_stdout': f'Signed in as {U}.', 'status_stderr': text,
                                             'status_exit_code': 0, 'usage_stderr': 'timeout'}})
                self.clear_calls()
                rc, _, err = self.call('use', U)
                self.assertEqual(rc, 1)
                self.assertIn('矛盾', err)
                self.assertEqual(self.sequence(), 'vs')
                self.assertNotIn('last_txn', self.pool())
                self.assertNotIn('broken', self.acct(1))
                self.assert_pair(self.a)
        self.round_trip()

    def test_add_message_after_replacement(self):
        self.put('src/' + LEGACY, json.dumps(cred(A, rt='second')))
        self.put('other/' + LEGACY, json.dumps(cred(A, rt='third')))
        real = S._import_login
        for cmd in (('save',), ('add', '--from', self.path('other'))):
            def replace(files):
                result = real(files)
                self.run_swap(*cmd)
                return result
            with self.subTest(cmd=cmd), patch.object(S, '_import_login', replace):
                rc, out, err = self.call('add', '--from', self.path('src'))
                self.assertEqual(rc, 0, err)
                self.assertIn('已被替换', out)
                self.assertNotIn('就是这一份', out)
                self.assertNotIn('agyswap use', out)
                self.assertEqual(self.acct(0)['files'], self.a if cmd[0] == 'save' else {LEGACY: self.read('other/' + LEGACY)})
                self.assertEqual(self.live_files(), self.a)
                self.assertEqual(self.acct(1)['files'], self.u)
        self.run_swap('save')
        self.round_trip()

    def test_add_message_incomplete_live(self):
        self.put('src/' + LEGACY, self.a[LEGACY])
        self.put('src/' + SCOPE, self.a[SCOPE])
        # 只让 add 最后判断「现场是不是这一份」的那次快照读不全（导入本身照常）
        import inspect
        real_live = S.Live

        def live(pool):
            got = real_live(pool)
            if inspect.stack()[1].function == 'cmd_add':
                got.snap.problems.append(f'{SCOPE}（Input/output error）')
            return got

        with patch.object(S, 'Live', live):
            rc, out, err = self.call('add', '--from', self.path('src'))
        self.assertEqual(rc, 0, err)
        self.assertIn('读不完整', out)
        self.assertNotIn('就是这一份', out)
        self.round_trip()

    def test_historical_auth(self):
        for error in ('invalid_grant', 'network timeout'):
            self.behavior(per_email={A: {'usage_stderr': error}})
            self.run_swap('list')
        self.assertTrue(self.acct(0)['broken'])
        self.assertEqual(self.acct(0)['last_kind'], 'other')
        rc, out, _ = self.call('use', A)
        self.assertEqual(rc, 1)
        self.assertIn('此前', out)
        self.assertIn('最近一次', out)
        self.assertIn('network timeout', out)
        self.assertNotIn('失效的（network timeout', out)
        self.round_trip()

    def test_latest_recheck_summary(self):
        real = S.query_usage
        for level in (.82, .04):
            with self.subTest(level=level):
                self.behavior(per_email={A: {'usage_stderr': 'invalid_grant'}})
                self.set_quota(**{A: {'gemini-5h': level, 'gemini-weekly': 1}})

                def first_failure(*args):
                    q = real(*args)
                    self.behavior()
                    return q

                with patch.object(S, 'query_usage', first_failure):
                    msg = self.auto(min_dwell=0)
                self.assertNotIn('登录失效', msg)
                self.assertNotIn('invalid_grant', msg)
                self.assertIn('82%' if level > .05 else '剩 4%', msg)
                self.assertNotIn('broken', self.acct(0))
                self.assertEqual(self.acct(0)['last_kind'], 'ok')
                self.assert_pair(self.a if level > .05 else self.u)
        self.round_trip()

    def test_threshold_precision(self):
        self.set_quota(**{A: {'gemini-5h': .051}})
        self.assertIn('5.1%，够用', self.auto())
        self.assert_pair(self.a)

    def test_old_mark_after_twenty_more(self):
        self.run_swap('rm', A, '-y')
        for n in range(20):
            self.set_live(cred(A, rt=f'generation-{n}'))
            self.assertEqual(self.call('save')[0], 0)
            self.assertEqual(self.call('rm', A, '-y')[0], 0)
        self.apply_live(self.a)
        self.run_swap('use', U)
        self.assertEqual(self.emails(), [U])
        self.assertEqual(len(set(self.pool()['unmanaged'])), 21)
        self.assertEqual(self.live_files(), self.u)
        self.assertEqual(self.acct(0)['files'], self.u)

    def test_identity_metadata(self):
        def jwt(email):
            payload = base64.urlsafe_b64encode(json.dumps({'email': email}).encode()).decode().rstrip('=')
            return f'h.{payload}.s'

        data = cred(A)
        data['token']['id_token'] = jwt(B)
        embedded = dict(data, id_token=jwt(A))
        del embedded['id_token_email']
        for bad in (dict(cred(A), id_token=jwt(B)), data, embedded, cred('s'), cred('a b@x.com')):
            with self.subTest(bad=bad):
                self.set_live(bad)
                self.clear_calls()
                self.assertEqual(S.ident(self.live_files()), ('unknown', None))
                if 'id_token' in bad or 'id_token' in bad['token']:
                    self.assertIn('邮箱信息冲突', self.call('list', '--cached')[1])
                self.assertEqual(self.call('save')[0], 1)
                self.auto()
                self.assertEqual(self.sequence(), '')
                self.assertEqual(self.acct(0)['files'], self.a)
                self.assertEqual(self.acct(1)['files'], self.u)
        same = dict(cred(A), id_token=jwt(A.upper()))
        self.assertEqual(S.ident({LEGACY: json.dumps(same)}), ('ok', A))
        del same['id_token_email']
        self.assertEqual(S.ident({LEGACY: json.dumps(same)}), ('ok', A.upper()))
        self.apply_live(self.a)
        self.round_trip()

    # 全套漏过的独立变异：预期不调用 _mark、resolve 或生产备份逻辑计算。
    def test_r5_01_distinct_generation(self):
        self.run_swap('rm', A, '-y')
        self.set_live(cred(A, rt='another-generation'))
        new = self.live_files()
        self.run_swap('use', U)
        self.assertEqual(self.emails(), [U, A])
        self.assertEqual(self.acct(1)['files'], {LEGACY: new[LEGACY]})
        backup, = self.leftovers('replaced-unadopted-')
        self.assertEqual(json.loads(Path(self.data_dir, backup).read_bytes())['files'], new)
        self.run_swap('rm', A, '-y')
        self.apply_live(self.a)
        self.run_swap('use', U)
        self.assertEqual(self.emails(), [U])
        self.assertEqual(self.live_files(), self.u)
        self.assertEqual(self.acct(0)['files'], self.u)

    def test_r5_03_exact_email_case(self):
        near = 'other' + U
        self.run_swap('add', stdin=near + '\n')
        third = self.acct(2)['files']
        self.run_swap('use', U.upper())
        self.assertEqual(self.live_files(), self.u)
        self.run_swap('use', A)
        self.run_swap('rm', U.upper(), '-y')
        self.assertEqual(self.emails(), [A, near])
        self.assertEqual([a['files'] for a in self.pool()['accounts']], [self.a, third])
        self.assertEqual(self.live_files(), self.a)
        self.assertEqual([b['files'] for b in self.read_backups()], [self.u])

    def test_r5_05_backup_aux_only(self):
        for error in ('timeout', 'invalid_grant'):
            for rel, value in ((SCOPE, 'only scope'), (SESSION, 'only session'), (SCOPE, None), (SESSION, None)):
                with self.subTest(error=error, rel=rel, value=value):
                    email, other = (A, U) if rel == SCOPE else (U, A)
                    original = self.a if email == A else self.u
                    changed = dict(original)
                    if value is None:
                        del changed[rel]
                    else:
                        changed[rel] = value
                    self.apply_live(changed)
                    self.behavior(per_email={email: {'usage_stderr': error}})
                    r = self.run_swap('use', other)
                    slots = [n for n in self.leftovers('replaced-unadopted-')
                             if json.loads((Path(self.data_dir) / n).read_text())['email'] == email]
                    self.assertEqual(len(slots), 1)
                    self.assertIn(slots[0], r.stdout)
                    self.assertEqual(json.loads((Path(self.data_dir) / slots[0]).read_text())['files'], changed)
                    self.assert_pair(self.u if email == A else self.a)
                    self.behavior()
                    self.run_swap('use', email)
                    self.assert_pair(original)
