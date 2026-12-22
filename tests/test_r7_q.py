"""第七轮 C1/C2/C9、M3/M9：临时 HOME，只调用 fake_agy。"""
import copy
import errno
import hashlib
import json
from pathlib import Path
import subprocess
import sys
from unittest import mock

from test_agyswap import A, B, LEGACY, S, SCOPE, SESSION, UNIFIED, cred
from test_r4_w2 import Lane, U
from test_review2 import _load_old_020_bytes


class ReviewQ(Lane):
    def backups(self):
        return {p.name: json.loads(p.read_bytes()) for p in self.d.glob('replaced-*.json')}

    def slot(self, email, kind='isolated'):
        digest = hashlib.sha256(email.lower().encode()).hexdigest()[:16]
        return f'replaced-{kind}-{digest}.json'

    def assert_saved(self, email, files, kind='isolated'):
        item = self.backups().get(self.slot(email, kind))
        self.assertIsNotNone(item, f'缺少 {email} 的轮替留底')
        self.assertEqual(item['email'], email)
        self.assertEqual(item['files'], files)

    def isolate_a(self, *, scope=True):
        a, u = self.seed_pair()
        self.run_swap('use', '2')
        cfg = {'refresh_on_usage': True}
        if scope:
            cfg['write_scope_on_usage'] = 'A-isolated'
        self.behavior(refresh_on_usage=False, per_email={A: cfg})
        self.run_swap('list', '-r')
        isolated = self.acct(0)['files']
        self.assertNotEqual(isolated, a)
        self.assertIs(self.acct(0).get('isolated_update'), True)
        self.assertEqual(self.backups(), {})
        return a, u, isolated

    def check_switch_late_write(self, when, auto=False):
        a, u, isolated = self.isolate_a(scope=when != 'main')
        self.behavior(refresh_on_usage=False)
        if auto:
            self.run_swap('config', 'min_dwell', '0')
            self.set_quota(**{U: {'gemini-5h': 0}})
        cmd = ('auto', '--once') if auto else ('use', '1')
        if when == 'verify':
            original = S._run_child
            def late_write(argv, **kwargs):
                result = original(argv, **kwargs)
                if argv[1:] == ['usage', '--json'] and S.ident(self.live_files()) == ('ok', A):
                    # 在目标 usage 返回到事务、读取 post 之前，同代旧会话交回早先的文件。
                    for rel, text in a.items():
                        self.put(rel, text)
                return result
            with mock.patch.object(S, '_run_child', late_write):
                rc, out, err = self.call(*cmd)
            self.assertEqual(rc, 0, (out, err))
            self.assert_saved(A, isolated)
        else:
            self.run_swap(*cmd)
            self.assertEqual(self.live_files(), isolated)
            self.assertFalse(self.journal_exists())
            self.assertIs(self.acct(0).get('isolated_update'), True)
            self.assertEqual(self.backups(), {})
            self.put(LEGACY, a[LEGACY])
            if when != 'main':
                self.put(SCOPE, a[SCOPE])
        self.assertEqual(self.live_files(), a)
        self.assertFalse(self.journal_exists())
        listed = self.run_swap('list', '--json').stdout
        if when != 'main':
            self.assertIn('没收进池', listed)
        self.assertEqual(self.acct(0)['files'], {**a, SCOPE: isolated[SCOPE]})
        self.assertNotIn('isolated_update', self.acct(0))
        self.assertEqual(self.live_files(), a)
        self.assertEqual(self.acct(1)['files'], u)
        self.assert_saved(A, isolated)

    def test_c1_late_write_during_validation(self):
        self.check_switch_late_write('verify')

    def test_c1_late_write_after_commit(self):
        self.check_switch_late_write('after', auto=True)

    def test_c1_late_write_only_main_file(self):
        self.check_switch_late_write('main')

    def test_c1_manual_network_grace_does_not_accept_files(self):
        a, u, isolated = self.isolate_a(scope=False)
        self.behavior(refresh_on_usage=False, per_email={A: {'usage_stderr': 'dial tcp: i/o timeout'}})
        self.run_swap('use', '1')
        self.assertEqual(self.acct(0)['last_kind'], 'other')
        self.assertEqual(self.acct(0)['files'], isolated)
        self.assertIs(self.acct(0).get('isolated_update'), True)
        self.assertEqual(self.backups(), {})
        self.assertFalse(self.journal_exists())
        S.apply_exact(self.home, a)
        self.behavior(refresh_on_usage=False)
        self.run_swap('list')
        self.assertEqual(self.acct(0)['files'], a)
        self.assertEqual(self.acct(1)['files'], u)
        self.assert_saved(A, isolated)

    def test_c2_prior_aux_only_write_and_followups(self):
        a, u = self.seed_pair()
        b = {LEGACY: json.dumps(cred(B)), SCOPE: 'B-scope'}
        emails, initial = [A, U, B], [a, u, b]
        cases = [
            ('A→U: A scope', 0, 1, 1, {**u, SCOPE: a[SCOPE]}, SCOPE, A),
            ('U→A: new scope', 1, 0, 0, {**a, SCOPE: 'never-pooled'}, SCOPE, None),
            ('U→A: empty session', 1, 0, 0, {**a, SESSION: ''}, SESSION, U),
            ('U→A: missing scope', 1, 0, 0, {LEGACY: a[LEGACY]}, SCOPE, None),
            ('A→B: A token only', 0, 2, 0, {**b, LEGACY: json.dumps(cred(A, access='old-A+r'))}, SCOPE, B),
        ]
        commands = [('list', '--json'), ('save',), ('auto', '--once'), ('use', '2')]
        for scenario, source, target, active, scene, rel, owner in cases:
            for command in commands:
                dest = (0 if active == 1 else 1)  # A→U 的 use 切向保留同附件的 A
                cmd = ('use', str(dest + 1)) if command[0] == 'use' else command
                with self.subTest(scenario=scenario, command=cmd):
                    for path in self.d.glob('replaced-*.json'):
                        path.unlink()
                    S.save_pool({'version': 5, 'accounts': [
                        S.new_account(email, files) for email, files in zip(emails, initial)]})
                    S.apply_exact(self.home, initial[source])
                    self.run_swap('use', str(target + 1))
                    S.apply_exact(self.home, scene)
                    self.assertEqual(self.live_files(), scene)
                    self.assertFalse(self.journal_exists())
                    expected = list(initial)
                    out = self.run_swap(*cmd).stdout
                    self.assertTrue(self.acct(active)['check_ok'])
                    if cmd[0] == 'list':
                        self.assertTrue(json.loads(out)['accounts'][active]['fresh'])
                    if cmd[0] == 'save':
                        expected[active] = scene
                        backups = self.backups()
                        self.assertEqual(len(backups), 1)
                        backup = next(iter(backups.items()))
                        self.assertIn(backup[0], out)
                        self.assertNotIn('没收进池', out)
                        self.assertNotIn(backup[0], [self.slot(emails[active]), self.slot(emails[active], 'unadopted')])
                        self.assertEqual(backup[1]['files'], initial[active])
                    else:
                        lines = json.loads(out)['warnings'] if cmd[0] == 'list' else out.splitlines()
                        warnings = [n for n in lines if '没收进池' in n]
                        self.assertEqual(len(warnings), 1, lines)
                        warning = warnings[0]
                        expected[active] = {**initial[active], **{r: scene[r] for r in S.TOKEN_FILES if r in scene}}
                        for text in (rel, emails[active], 'agyswap status', 'agyswap save'):
                            self.assertIn(text, warning)
                        if owner:
                            self.assertIn(owner, warning)
                            self.assertIn('疑似', warning)
                        else:
                            self.assertNotIn('疑似', warning)
                        if cmd[0] == 'use':
                            self.assert_saved(emails[active], scene, 'unadopted')
                            self.assertIn(self.slot(emails[active], 'unadopted'), out)
                        else:
                            self.assertEqual(self.backups(), {})
                    expected_scene = expected[dest] if cmd[0] == 'use' else scene
                    self.assertEqual(self.live_files(), expected_scene)
                    self.assertEqual([x['files'] for x in self.pool()['accounts']], expected)
                    for followup in [('list', '--json'), ('auto', '--once'), ('auto', '--once')]:
                        following = self.run_swap(*followup).stdout
                        self.assertEqual('没收进池' in following, cmd[0] in ('list', 'auto'))
                        self.assertEqual([x['files'] for x in self.pool()['accounts']], expected)
                        self.assertEqual(self.live_files(), expected_scene)
                    if cmd[0] != 'use':
                        self.run_swap('use', str(dest + 1))
                        self.assertEqual(self.live_files(), expected[dest])
                    self.run_swap('use', str(active + 1))
                    self.assertEqual(self.live_files(), expected[active])
                    self.run_swap('use', str(dest + 1))
                    self.assertEqual(self.live_files(), expected[dest])
                    self.assertEqual([x['files'] for x in self.pool()['accounts']], expected)
                    if cmd[0] != 'save':
                        self.assert_saved(emails[active], scene, 'unadopted')
                        self.assertEqual(list(self.backups()), [self.slot(emails[active], 'unadopted')])
                    else:
                        self.assertEqual(list(self.backups().items()), [backup])
                    for path in self.d.glob('replaced-*.json'):
                        path.unlink()

    def test_c2_explicit_save_still_requires_verification(self):
        a, u = self.seed_pair()
        self.run_swap('use', '2')
        self.put(SCOPE, a[SCOPE])
        self.behavior(refresh_on_usage=False, per_email={U: {'usage_stderr': 'dial tcp: i/o timeout'}})
        out = self.run_swap('save', ok=False).stderr
        for text in (SCOPE, A, '没收进池', '没存', 'agyswap save'):
            self.assertIn(text, out)
        self.assertEqual([x['files'] for x in self.pool()['accounts']], [a, u])
        self.assertEqual(self.backups(), {})

    def test_c2_full_old_login_is_still_mixed(self):
        a, u = self.seed_pair()
        self.run_swap('use', '2')
        for old, expected, command in [(a, u, ('use', '1')), (u, a, ('use', '2'))]:
            with self.subTest(command=command):
                for rel, text in old.items():
                    self.put(rel, text)
                out = json.loads(self.run_swap('list', '--json').stdout)
                self.assertEqual((out['state'], out['active']), ('mixed', None))
                self.run_swap('auto', '--once')
                self.assertEqual(self.live_files(), {**old, **expected})
                self.assertEqual([x['files'] for x in self.pool()['accounts']], [a, u])
                S.apply_exact(self.home, expected)
                self.run_swap(*command)

    def test_7d_token_only_refresh_is_collected_without_leaving_a_backup(self):
        a, u = self.seed_pair()
        self.behavior(refresh_on_usage=True)
        out = json.loads(self.run_swap('list', '--json').stdout)
        self.assertEqual(out['warnings'], [])
        now = self.live_files()
        self.assertNotEqual(now[LEGACY], a[LEGACY])
        self.assertEqual(now[SCOPE], a[SCOPE])
        self.assertEqual([x['files'] for x in self.pool()['accounts']], [now, u])
        self.assertEqual(self.backups(), {})

    def test_c2_change_during_our_usage_is_not_adopted(self):
        a, b = self.seed_pair(True)
        self.behavior(refresh_on_usage=False, per_email={A: {'write_scope_on_usage': b[SCOPE]}})
        out = json.loads(self.run_swap('list', '--json').stdout)
        self.assertEqual(len(out['warnings']), 1)
        self.assertIn('没收进池', out['warnings'][0])
        self.assertIn(B, out['warnings'][0])
        self.assertEqual(self.acct(0)['files'], a)
        self.assertEqual(self.live_files(), {**a, SCOPE: b[SCOPE]})
        self.assertEqual(self.acct(1)['files'], b)
        self.assertEqual(self.backups(), {})

    def test_c2_auto_does_not_forget_prior_evidence_after_its_usage_changes_aux(self):
        a, b = self.seed_pair(True)
        self.put(SCOPE, b[SCOPE])
        # 初查让 scope 恢复成池里的字节；两次令牌刷新照常收，查前的差异仍要提示。
        self.behavior(refresh_on_usage=False, per_email={A: {
            'write_scope_on_usage': a[SCOPE], 'refresh_on_usage': True}})
        self.set_quota(**{A: {'gemini-5h': 0}})
        out = self.run_swap('auto', '--once').stdout
        self.assertEqual(out.count('疑似'), 1)
        self.assertEqual(self.live_files(), b)
        kept = self.acct(0)['files']
        self.assertEqual(kept, {**a, LEGACY: kept[LEGACY]})
        self.assertEqual(self.acct(1)['files'], b)
        self.assertEqual(json.loads(kept[LEGACY])['token']['access_token'], 'ok+r+r')
        self.assertEqual(self.backups(), {})

    def test_7d_rotating_unadopted_is_independent_and_replace_failure_stops_switch(self):
        a, _, isolated = self.isolate_a(scope=False)
        self.behavior(refresh_on_usage=False)
        self.run_swap('use', '1')
        self.put(LEGACY, a[LEGACY])
        self.run_swap('list')
        self.assert_saved(A, isolated)
        slots = {name: self.d / self.slot(A, name) for name in ('isolated', 'unadopted')}
        self.put(SCOPE, 'first')
        self.run_swap('use', '2')
        self.run_swap('use', '1')
        self.assert_saved(A, {**a, SCOPE: 'first'}, 'unadopted')
        old = {kind: path.read_bytes() for kind, path in slots.items()}
        self.assertTrue(all(path.stat().st_mode & 0o777 == 0o600 for path in slots.values()))
        pool = Path(self.pool_path).read_bytes()
        second = {**a, SCOPE: 'second'}
        self.put(SCOPE, second[SCOPE])
        real = S.os.replace
        def fail(src, dst, *args, **kwargs):
            if Path(dst) == slots['unadopted']:
                self.assertEqual(Path(src).parent, Path(dst).parent)
                self.assertEqual(json.loads(Path(src).read_bytes())['files'], second)
                raise OSError(errno.EIO, 'replace slot')
            return real(src, dst, *args, **kwargs)
        with mock.patch.object(S.os, 'replace', fail):
            rc, _, err = self.call('use', '2')
        self.assertEqual(rc, 1, err)
        self.assertIn('replace slot', err)
        self.assertEqual({kind: path.read_bytes() for kind, path in slots.items()}, old)
        self.assertEqual(Path(self.pool_path).read_bytes(), pool)
        self.assertEqual(list(self.d.glob('.agyswap-tmp-*')), [])
        self.assertEqual(self.live_files(), second)
        self.assertFalse(self.journal_exists())
        self.run_swap('use', '2')
        self.assert_saved(A, second, 'unadopted')
        self.assertEqual(slots['isolated'].read_bytes(), old['isolated'])
        self.assertEqual(sorted(self.backups()), sorted(p.name for p in slots.values()))
        status = self.run_swap('status').stdout
        self.assertIn('隔离更新的轮替留底：1 份', status)
        self.assertIn('未收录现场的轮替留底：1 份', status)
        self.assertNotIn('被换下来另存的登录：', status)

    def test_7d_switch_to_matching_attachment_keeps_refreshed_outgoing_token(self):
        a, b = self.seed_pair(True)
        self.put(SCOPE, b[SCOPE])
        self.behavior(refresh_on_usage=False, per_email={A: {'refresh_on_usage': True}})
        out = self.run_swap('use', '2').stdout
        backups = self.backups()
        self.assertEqual(list(backups), [self.slot(A, 'unadopted')])
        backup = backups[self.slot(A, 'unadopted')]
        self.assertEqual(backup['email'], A)
        files = backup['files']
        self.assertEqual(files.keys(), a.keys())
        self.assertEqual(files[SCOPE], b[SCOPE])
        refreshed_token = json.loads(files[LEGACY])
        self.assertTrue(refreshed_token['token'].pop('expiry'))
        expected_token = json.loads(a[LEGACY])
        expected_token['token']['access_token'] = 'ok+r'
        self.assertEqual(refreshed_token, expected_token)
        self.assertIn(self.slot(A, 'unadopted'), out)
        self.assertEqual(self.live_files(), b)
        self.behavior(refresh_on_usage=False)
        a_refreshed = {**a, LEGACY: files[LEGACY]}
        self.assertEqual([x['files'] for x in self.pool()['accounts']], [a_refreshed, b])
        self.run_swap('list')
        self.run_swap('auto', '--once')
        self.run_swap('use', '1')
        self.assertEqual(self.live_files(), a_refreshed)
        self.run_swap('use', '2')
        self.assertEqual(self.live_files(), b)
        self.assertEqual([x['files'] for x in self.pool()['accounts']], [a_refreshed, b])
        self.assertEqual(self.backups(), backups)

    def test_7d_warning_is_historical_when_auto_switches_to_the_attachment_owner(self):
        a, u = self.seed_pair()
        self.run_swap('use', '2')
        self.run_swap('config', 'min_dwell', '0')
        self.put(SCOPE, a[SCOPE])
        old_scene = {**u, SCOPE: a[SCOPE]}
        self.set_quota(**{U: {'gemini-5h': 0}})
        before = self.run_swap('status').stdout
        for text in (U, A, SCOPE, '疑似', '没收进池', 'agyswap save'):
            self.assertIn(text, before)
        self.assertEqual(self.live_files(), old_scene)
        self.assertEqual(self.acct(1)['files'], u)
        self.assertEqual(self.backups(), {})
        out = self.run_swap('auto', '--once').stdout
        self.assertIn(f'查验 {U} 时', out)
        self.assertIn('没收进池', out)
        self.assertNotIn('删掉', out)
        self.assertIn(self.slot(U, 'unadopted'), out)
        self.assertEqual(self.live_files(), a)
        for followup in (('status',), ('list', '-r'), ('auto', '--once')):
            self.assertNotIn('没收进池', self.run_swap(*followup).stdout)
            self.assertEqual(self.live_files(), a)
        self.set_quota(**{U: {'gemini-5h': 1}})
        self.run_swap('use', '2')
        self.assertEqual(self.live_files(), u)
        self.run_swap('use', '1')
        self.assertEqual(self.live_files(), a)
        self.assertEqual([acc['files'] for acc in self.pool()['accounts']], [a, u])
        self.assert_saved(U, old_scene, 'unadopted')
        self.assertEqual(list(self.backups()), [self.slot(U, 'unadopted')])

    def test_7d_isolated_refresh_cannot_make_prior_attachment_eligible(self):
        a, u = self.seed_pair()
        self.run_swap('use', '2')
        self.put(SCOPE, a[SCOPE])
        scene = {**u, SCOPE: a[SCOPE]}
        a_new = {**a, SCOPE: 'A-isolated-new'}
        self.behavior(refresh_on_usage=False, per_email={A: {'write_scope_on_usage': a_new[SCOPE]}})
        notes = json.loads(self.run_swap('list', '-r', '--json').stdout)['warnings']
        self.assertTrue(any(SCOPE in n and A in n and '没收进池' in n for n in notes))
        self.assertEqual(self.live_files(), scene)
        self.assertEqual([x['files'] for x in self.pool()['accounts']], [a_new, u])
        self.behavior(refresh_on_usage=False)
        second = json.loads(self.run_swap('list', '--json').stdout)
        self.assertEqual([x['files'] for x in self.pool()['accounts']], [a_new, u])
        self.assertTrue(any(SCOPE in n and '没收进池' in n and A not in n for n in second['warnings']))
        self.run_swap('auto', '--once')
        self.assertEqual(self.live_files(), scene)
        self.assertEqual([x['files'] for x in self.pool()['accounts']], [a_new, u])
        self.run_swap('use', '1')
        self.assertEqual(self.live_files(), a_new)
        self.run_swap('use', '2')
        self.assertEqual(self.live_files(), u)
        self.assertEqual([x['files'] for x in self.pool()['accounts']], [a_new, u])
        self.assert_saved(U, scene, 'unadopted')

    def test_7d_legacy_attachment_allowance_survives_migration_and_failure_once(self):
        a, u = self.seed_pair()
        old = self.pool()
        script = _load_old_020_bytes()
        if script is None:  # 变异工具副本不带 Git 对象
            old['version'] = 2
            old['accounts'][0]['files'] = {LEGACY: a[LEGACY]}
            self.write_pool(old)
        else:
            Path(self.pool_path).unlink()
            path = self.d / 'old-020.py'
            path.write_bytes(script)
            S.apply_exact(self.home, {LEGACY: a[LEGACY]})
            subprocess.run([sys.executable, str(path), 'save'], env=self.env, check=True, capture_output=True)
            S.apply_exact(self.home, u)
            subprocess.run([sys.executable, str(path), 'save'], env=self.env, check=True, capture_output=True)
            old = self.pool()
            self.assertEqual(old['version'], 2)
            old_a, old_u = [x['files'] for x in old['accounts']]
            a, u = {**old_a, SCOPE: a[SCOPE]}, old_u
            S.apply_exact(self.home, a)
        # 第一次有写盘的命令只记失败，迁移已落盘，但不能消费收录机会。
        self.behavior(refresh_on_usage=False, usage_stderr='dial tcp: i/o timeout')
        self.run_swap('list')
        self.assertEqual(self.pool()['version'], 5)
        self.assertEqual(self.acct(0)['files'], {LEGACY: a[LEGACY]})
        self.assertIs(self.acct(0).get('legacy_aux_pending'), True)
        self.behavior(refresh_on_usage=False)
        self.run_swap('use', '2')
        self.assertEqual([x['files'] for x in self.pool()['accounts']], [a, u])
        self.run_swap('use', '1')
        self.put(SESSION, '')  # 原池从没记过 session，但补录资格已经用完
        warnings = json.loads(self.run_swap('list', '--json').stdout)['warnings']
        self.assertEqual([x['files'] for x in self.pool()['accounts']], [a, u])
        self.assertTrue(any(SESSION in w and '没收进池' in w for w in warnings))
        self.assertNotIn('legacy_aux_pending', self.acct(0))
        self.run_swap('use', '2')
        self.assertEqual(self.live_files(), u)
        self.assert_saved(A, {**a, SESSION: ''}, 'unadopted')
        self.run_swap('use', '1')
        self.assertEqual(self.live_files(), a)
        self.assertEqual([x['files'] for x in self.pool()['accounts']], [a, u])

    def test_7d_legacy_backfills_only_preexisting_stable_attachments(self):
        a, u = self.seed_pair()
        old = self.pool()
        old['version'] = 2
        old['accounts'][0]['files'] = {LEGACY: a[LEGACY]}
        self.write_pool(old)
        run = S._run_child

        def late(argv, **kwargs):
            result = run(argv, **kwargs)
            if argv[1:] == ['usage', '--json'] and kwargs['env']['HOME'] == self.home:
                self.put(SESSION, '')
            return result

        with mock.patch.object(S, '_run_child', late):
            rc, out, err = self.call('list', '--json')
        self.assertEqual(rc, 0, err)
        warnings = json.loads(out)['warnings']
        self.assertEqual(len(warnings), 1)
        self.assertIn(SESSION, warnings[0])
        self.assertIn('没收进池', warnings[0])
        self.assertEqual(self.live_files(), {**a, SESSION: ''})
        self.assertEqual(self.acct(0)['files'], a)
        self.assertNotIn('legacy_aux_pending', self.acct(0))
        self.run_swap('list')
        self.run_swap('use', '2')
        self.assertEqual(self.live_files(), u)
        self.run_swap('use', '1')
        self.assertEqual(self.live_files(), a)
        self.assert_saved(A, {**a, SESSION: ''}, 'unadopted')

    def test_7d_target_windows_do_not_adopt_external_attachment(self):
        for auto in (False, True):
            for phase in ('login', 'usage'):
                with self.subTest(auto=auto, phase=phase):
                    a, u = self.seed_pair()
                    self.behavior(refresh_on_usage=False)
                    self.write_pool({'version': 5, 'accounts': [
                        S.new_account(A, a), S.new_account(U, u)]})
                    self.set_quota(**{A: {'gemini-5h': 0}})
                    self.run_swap('config', 'min_dwell', '0')
                    old_child = S._run_child
                    writes = []

                    def late(argv, **kwargs):
                        result = old_child(argv, **kwargs)
                        if (argv[1] == phase and kwargs.get('env', {}).get('HOME') == self.home
                                and S.ident(self.live_files()) == ('ok', U) and S.load_journal() is not None):
                            self.assertTrue(S.load_journal()['verifying'])
                            self.put(SCOPE, a[SCOPE])
                            writes.append(phase)
                        return result

                    command = ('auto', '--once') if auto else ('use', '2')
                    # in-process auto 持有锁文件描述符；为每个子例用独立锁 inode。
                    (self.d / 'auto.lock').unlink(missing_ok=True)
                    with mock.patch.object(S, '_run_child', late):
                        rc, out, err = self.call(*command)
                    self.assertEqual(rc, 0, (out, err))
                    self.assertIn('已切换', out)
                    self.assertEqual(writes, [phase], (out, err))
                    scene = {**u, SCOPE: a[SCOPE]}
                    self.assertEqual(self.live_files(), scene)
                    self.assertEqual([x['files'] for x in self.pool()['accounts']], [a, u])
                    self.assertIn('没收进池', out)
                    self.assertFalse(self.journal_exists())
                    self.set_quota(**{A: {'gemini-5h': 100}})
                    for args in [('list',), ('status',)]:
                        out = self.run_swap(*args).stdout
                        self.assertIn('没收进池', out)
                        self.assertIn(SCOPE, out)
                        self.assertIn(A, out)
                        self.assertEqual(self.live_files(), scene)
                        self.assertEqual([x['files'] for x in self.pool()['accounts']], [a, u])
                    out = self.run_swap('use', '1').stdout
                    self.assertIn(self.slot(U, 'unadopted'), out)
                    self.assert_saved(U, scene, 'unadopted')
                    self.assertEqual(self.live_files(), a)
                    self.assertNotIn('没收进池', self.run_swap('status').stdout)
                    self.run_swap('use', '2')
                    self.assertEqual(self.live_files(), u)
                    self.assertEqual([x['files'] for x in self.pool()['accounts']], [a, u])
                    self.assert_saved(U, scene, 'unadopted')
                    (self.d / self.slot(U, 'unadopted')).unlink()

    def test_7d_current_windows_keep_own_scope_but_take_refreshed_token(self):
        for args in [('list', '--json'), ('auto', '--once')]:
            with self.subTest(args=args):
                a, u = self.seed_pair()
                u = {**u, SCOPE: 'own-u'}
                self.behavior(refresh_on_usage=False)
                S.apply_exact(self.home, u)
                self.run_swap('save')
                self.run_swap('use', '1')
                self.run_swap('use', '2')
                old_child = S._run_child
                writes = []
                self.behavior(refresh_on_usage=True)

                def late(argv, **kwargs):
                    result = old_child(argv, **kwargs)
                    if argv[1:] == ['usage', '--json'] and kwargs.get('env', {}).get('HOME') == self.home:
                        self.assertEqual(S.ident(self.live_files()), ('ok', U))
                        self.put(SCOPE, a[SCOPE])
                        writes.append(SCOPE)
                    return result

                with mock.patch.object(S, '_run_child', late):
                    rc, out, err = self.call(*args)
                if args[0] == 'auto':
                    (self.d / 'auto.lock').unlink()  # 清理 in-process 调用遗留的测试锁 inode
                self.assertEqual(writes, [SCOPE])
                self.assertEqual(rc, 0, (out, err))
                scene = self.live_files()
                self.assertEqual(scene[SCOPE], a[SCOPE])
                self.assertEqual(json.loads(scene[UNIFIED])['token']['access_token'], 'ok+r')
                updated = {**scene, SCOPE: 'own-u'}
                self.assertEqual([x['files'] for x in self.pool()['accounts']], [a, updated])
                self.assertIn('没收进池', out)
                self.behavior(refresh_on_usage=False)
                before = Path(self.pool_path).read_bytes()
                self.assertNotIn('没收进池', self.run_swap('list', '--cached').stdout)
                self.assertEqual(Path(self.pool_path).read_bytes(), before)
                for command in [('list', '-r'), ('auto', '--once'), ('status',)]:
                    self.assertIn('没收进池', self.run_swap(*command).stdout)
                    self.assertEqual(self.live_files(), scene)
                    self.assertEqual([x['files'] for x in self.pool()['accounts']], [a, updated])
                self.run_swap('use', '1')
                self.assertEqual(self.live_files(), a)
                self.run_swap('use', '2')
                self.assertEqual(self.live_files(), updated)
                self.assertEqual([x['files'] for x in self.pool()['accounts']], [a, updated])
                self.assert_saved(U, scene, 'unadopted')

    def test_7d_target_agy_scope_needs_explicit_save(self):
        a, u = self.seed_pair()
        self.behavior(refresh_on_usage=False, per_email={U: {
            'write_scope_on_usage': 'agy-wrote', 'refresh_on_usage': True}})
        switched = self.run_swap('use', '2').stdout
        self.assertIn('已切换', switched)
        token = self.live_files()[UNIFIED]
        self.assertEqual(json.loads(token)['token']['access_token'], 'ok+r')
        kept = {**u, UNIFIED: token}
        scene = {**kept, SCOPE: 'agy-wrote'}
        self.assertEqual(self.live_files(), scene)
        self.assertEqual([x['files'] for x in self.pool()['accounts']], [a, kept])
        self.assertIn('没收进池', switched)
        self.behavior(refresh_on_usage=False)
        self.assertIn('没收进池', self.run_swap('list').stdout)
        saved = self.run_swap('save').stdout
        backups = self.backups()
        self.assertEqual(len(backups), 1)
        path, backup = next(iter(backups.items()))
        self.assertIn(path, saved)
        self.assertFalse(path.startswith(('replaced-isolated-', 'replaced-unadopted-')))
        self.assertEqual(backup['files'], kept)
        self.assertEqual([x['files'] for x in self.pool()['accounts']], [a, scene])
        self.assertNotIn('没收进池', self.run_swap('status').stdout)
        self.run_swap('use', '1')
        self.run_swap('use', '2')
        self.assertEqual(self.live_files(), scene)
        self.assertEqual([x['files'] for x in self.pool()['accounts']], [a, scene])
        self.assertEqual(self.backups(), backups)

    def test_7d_save_backs_up_when_scope_changes_during_its_query(self):
        a, u = self.seed_pair()
        self.behavior(refresh_on_usage=False, per_email={A: {'write_scope_on_usage': 'new-on-save'}})
        out = self.run_swap('save').stdout
        self.assertEqual(len(self.backups()), 1)
        path, = self.backups()
        self.assertFalse(path.startswith(('replaced-unadopted-', 'replaced-isolated-')))
        self.assertIn(path, out)
        self.assertIn(SCOPE, out)
        self.assertEqual(self.backups()[path]['files'], a)
        scene = {**a, SCOPE: 'new-on-save'}
        self.assertEqual(self.live_files(), scene)
        self.assertEqual([x['files'] for x in self.pool()['accounts']], [scene, u])
        self.behavior(refresh_on_usage=False)
        for args in [('list', '-r'), ('status',), ('auto', '--once')]:
            self.assertNotIn('没收进池', self.run_swap(*args).stdout)
        self.run_swap('use', '2')
        self.assertEqual(self.live_files(), u)
        self.run_swap('use', '1')
        self.assertEqual(self.live_files(), scene)
        self.assertEqual([x['files'] for x in self.pool()['accounts']], [scene, u])
        self.assertEqual(list(self.backups()), [path])

    def test_c9_first_incomplete_warning_survives_once(self):
        self.seed_pair()
        real = S._read_known
        hits = []
        def fail(h, rel):
            if not hits and h == self.home and rel == SCOPE:
                hits.append(rel)
                return None, f'{rel}（EIO R7q）'
            return real(h, rel)
        with mock.patch.object(S, '_read_known', fail):
            rc, out, err = self.call('list', '-r', '--json')
        self.assertEqual(rc, 0, err)
        data = json.loads(out)
        self.assertEqual(hits, [SCOPE])
        self.assertEqual([a['fresh'] for a in data['accounts']], [False, True])
        self.assertEqual(len(data['warnings']), 1, data['warnings'])
        self.assertIn('EIO R7q', data['warnings'][0])

    def test_m3_record_check_rejects_all_foreign_observations_without_mutating(self):
        a, u = self.seed_pair()
        account = {**self.acct(0), 'isolated_update': True, 'auto_recheck': True,
                   'broken': True, 'last_error': 'previous', 'other_files': {'old': 'old'}}
        other_generation = {**a, LEGACY: json.dumps(cred(A, rt='different'))}
        for observed in (u, other_generation, {**a, **u}):
            for q in (S.Q({'at': S.now_iso()}, None, 'ok'), S.Q(None, 'invalid_grant', 'auth'),
                      S.Q(None, 'timeout', 'other')):
                for isolated in (False, True):
                    with self.subTest(observed=S.ident(observed), kind=q.kind, isolated=isolated):
                        acc = copy.deepcopy(account)
                        # 不传 files：测失败结果自己的观察守门，不让收文件守门代替它。
                        with self.assertRaisesRegex(S.SwapError, '查询现场不是'):
                            S.record_check(acc, q, observed=observed, isolated=isolated)
                        self.assertEqual(acc, account)

    def test_m9_failed_live_query_keeps_protection_until_replacement_is_saved(self):
        a, u, isolated = self.isolate_a(scope=False)
        S.apply_exact(self.home, a)
        self.behavior(refresh_on_usage=False, usage_stderr='dial tcp: i/o timeout')
        self.run_swap('list')
        self.assertEqual(self.acct(0)['last_kind'], 'other')
        self.assertIs(self.acct(0).get('isolated_update'), True)
        self.assertEqual(self.acct(0)['files'], isolated)
        self.assertEqual(self.backups(), {})
        self.behavior(refresh_on_usage=False)
        self.run_swap('list')
        self.assertEqual(self.acct(0)['files'], a)
        self.assertEqual(self.acct(1)['files'], u)
        self.assertIn(isolated, [b['files'] for b in self.backups().values()])
