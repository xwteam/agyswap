"""第七轮复核 C3–C6、C8：只在临时 HOME 内，用假 agy 跑命令并核对最终池和现场。"""
import json
from pathlib import Path

import pytest

from test_r4_w3 import A, U, LEGACY, S, LaneBase, STATUS, USAGE, cred
from test_selfcheck_auto import (REAL_STATUS_EXPIRED, REAL_STATUS_NONE,
                                 REAL_USAGE_EXPIRED, REAL_USAGE_REVOKED, usage_json)

MAIN_OUT = 'Not signed in to Antigravity.'
FOREIGN_OUT = 'Not signed in to github.com.'
REAL_ERRORS = (REAL_USAGE_EXPIRED, REAL_USAGE_REVOKED, REAL_STATUS_EXPIRED, REAL_STATUS_NONE)


@pytest.fixture
def box():
    lane = LaneBase()
    try:
        lane.setUp()
        yield lane
    finally:
        lane.doCleanups()


@pytest.fixture
def pair(box):
    before, target = box.seed_au()
    box.clear_calls()
    return box, before, target


def history(email):
    return dict(status_stdout=json.dumps({'service': 'Slack', 'history': [f'Signed in as {email}.']}),
                status_exit_code=0)


def assert_preserved(box, index, old):
    acc = box.acct(index)
    for key in ('files', 'usage', 'verified_at'):
        assert acc[key] == old[key], key
    assert not acc.get('broken')


def test_c3_status_does_not_confirm_json_history(pair):
    box, before, _ = pair
    raw = Path(box.pool_path).read_bytes()
    box.behavior(**history(A))
    r = box.run_swap('status', ok=False)
    assert r.returncode == 1
    assert 'agy 登录的是' not in r.stdout
    assert box.calls_in('live') == [STATUS]
    assert Path(box.pool_path).read_bytes() == raw
    box.assert_no_switch(before)


def test_c3_import_does_not_admit_json_history(box):
    source = json.dumps(cred(U))
    box.put('source/' + LEGACY, source)
    box.behavior(**history(U))
    r = box.run_swap('add', '--from', box.path('source'), ok=False)
    assert r.returncode == 1
    assert box.calls_in('iso') == [STATUS]
    assert not Path(box.pool_path).exists()
    assert not box.live_files()
    assert box.read('source/' + LEGACY) == source


@pytest.mark.parametrize('automatic', [False, True], ids=['use-network-failure', 'auto'])
def test_c3_json_history_cannot_authorize_switch(pair, automatic):
    box, before, _ = pair
    old = box.acct(1)
    if automatic:
        box.set_quota(**{A: {'gemini-5h': 0}})
        box.behavior(per_email={U: history(U)})
        r = box.run_swap('auto', '--once')
        assert '已切换' not in r.stdout
        assert box.calls_in('live') == [USAGE, USAGE, STATUS]
    else:
        box.behavior(per_email={U: dict(history(U), usage_stderr='network timeout')})
        r = box.run_swap('use', '2', ok=False)
        assert r.returncode == 1
        assert box.calls_in('live') == [USAGE, STATUS]
    box.assert_no_switch(before)
    assert_preserved(box, 1, old)
    assert box.acct(1)['check_ok'] is False


@pytest.mark.parametrize('stdout,stderr', [('', f'Signed in as {A}.'),
                                           (f'Info: Signed in as {A}.', ''),
                                           (f'Signed in as {A}. (cached)', '')],
                         ids=['stderr-only', 'log-label', 'extra-suffix'])
def test_c3_requires_direct_complete_stdout_line(pair, stdout, stderr):
    box, before, _ = pair
    box.behavior(status_stdout=stdout, status_stderr=stderr, status_exit_code=0)
    r = box.run_swap('status', ok=False)
    assert r.returncode == 1
    assert 'agy 登录的是' not in r.stdout
    box.assert_no_switch(before)


def c4_streams(wrapper, main):
    service = 'Antigravity' if main else 'Slack'
    text = f'Error: {MAIN_OUT}' if main else 'Error: Slack: 401 Unauthorized'
    obj = {'error': text}
    if wrapper == 'plain':
        return '', text
    if wrapper == 'compact':
        return json.dumps(obj), ''
    if wrapper == 'pretty':
        return json.dumps(obj, indent=2), ''
    if wrapper == 'mixed':
        return 'info: log\n' + json.dumps(obj, indent=2) + '\ninfo: done', ''
    if wrapper == 'error-prefix':
        return 'Error: ' + json.dumps(obj), ''
    if wrapper == 'both-streams':
        return '[MCP] credentials check', 'info: log\n' + json.dumps([obj], indent=2)
    if wrapper == 'double':
        return json.dumps({'error': json.dumps(obj)}), ''
    if wrapper == 'key':
        return json.dumps({'status': 'ERROR', 'error': {service: '401 Unauthorized'}}), ''
    if wrapper == 'separate-field':
        return 'info: log\n' + json.dumps({'provider': service, 'message': 'invalid_grant'}, indent=2), ''
    if wrapper == 'label-before-object':
        return service + ': ' + json.dumps({'message': '401 Unauthorized'}, indent=2), ''
    if wrapper == 'sibling-objects':
        return json.dumps([{'provider': 'Slack', 'message': 'noise'},
                           {'provider': service, 'details': {'message': '401 Unauthorized [retired] }'}}], indent=2), ''
    if wrapper == 'root-key':
        return json.dumps({service: '401 Unauthorized'}), ''
    if wrapper == 'log-encoded':
        return 'info: log\nError: ' + json.dumps(json.dumps(obj)), ''
    if wrapper == 'neutral-key':
        return json.dumps({'error': {'diagnostics': [text]}}), ''
    if wrapper == 'after-array-log-label':
        return 'info: log\n' + json.dumps(obj) + ' | info: done', ''
    raise AssertionError(wrapper)


@pytest.mark.parametrize('wrapper', ['plain', 'compact', 'pretty', 'mixed', 'error-prefix', 'both-streams', 'double',
                                     'key', 'separate-field', 'label-before-object', 'sibling-objects', 'root-key',
                                     'log-encoded', 'neutral-key', 'after-array-log-label'])
@pytest.mark.parametrize('main', [True, False], ids=['main', 'foreign'])
def test_c4_only_direct_or_whole_stdout_top_level_proves_failure(pair, wrapper, main):
    box, before, target = pair
    old = box.acct(0)
    stdout, stderr = c4_streams(wrapper, main)
    box.behavior(per_email={A: dict(usage_stdout=stdout, usage_stderr=stderr, usage_exit_code=1)})
    definite = main and wrapper in {'plain', 'compact', 'pretty'}
    assert S.classify_error(stdout, stderr) == ('auth' if definite else 'error')
    r = box.run_swap('auto', '--once')
    acc = box.acct(0)
    assert acc['last_kind'] == ('auth' if definite else 'other'), r.stdout
    assert bool(acc.get('broken')) is definite
    assert acc['check_ok'] is False
    assert acc['usage'] == old['usage']
    assert acc['files'] == old['files']
    if definite:
        assert box.live_files() == target
        assert box.pool().get('last_txn')
    else:
        box.assert_no_switch(before)
        assert box.calls_in('live') == [USAGE]
        assert box.calls_in('iso') == []


@pytest.mark.parametrize('wrapper', ['mixed', 'double'])
def test_c4_wrapped_main_failure_does_not_get_manual_network_allowance(pair, wrapper):
    box, before, target = pair
    stdout, stderr = c4_streams(wrapper, True)
    box.behavior(per_email={U: dict(usage_stdout=stdout, usage_stderr=stderr, usage_exit_code=1)})
    r = box.run_swap('use', '2', ok=False)
    assert r.returncode == 1
    box.assert_no_switch(before)
    assert box.calls_in('live') == [USAGE, STATUS, USAGE]
    assert box.acct(1)['last_kind'] == 'other'
    assert not box.acct(1).get('broken')
    assert box.acct(1)['files'] == target


@pytest.mark.parametrize('raw', [
    'info: log\n{"service": "Slack",\n"message": "401 Unauthorized"',
    'info: log\n{"provider": "Slack",\n"message": "invalid_grant",}',
    '[' * 80 + '"invalid_grant"' + ']' * 80,
    '[]\n' * 300 + '401 Unauthorized',
], ids=['truncated', 'malformed', 'too-deep', 'too-many-fragments'])
def test_c4_unreliable_unpacking_does_not_mark_main_broken(pair, raw):
    box, before, _ = pair
    old = box.acct(0)
    box.behavior(per_email={A: dict(usage_stdout=raw, usage_exit_code=1)})
    r = box.run_swap('auto', '--once')
    assert box.acct(0)['last_kind'] == 'other', r.stdout
    assert_preserved(box, 0, old)
    box.assert_no_switch(before)
    assert box.calls_in('live') == [USAGE]


@pytest.mark.parametrize('text', REAL_ERRORS, ids=['usage-expired', 'eligibility-revoked', 'status-expired', 'status-none'])
def test_c5_success_with_real_main_failure_rolls_back_without_marking_broken(pair, text):
    box, before, _ = pair
    old = box.acct(1)
    box.behavior(per_email={U: dict(usage_stdout=usage_json(), usage_stderr=text, usage_exit_code=0)})
    r = box.run_swap('use', '2', ok=False)
    assert r.returncode == 1
    assert '矛盾' in r.stderr
    assert box.calls_in('live') == [USAGE, STATUS, USAGE]
    box.assert_no_switch(before)
    assert_preserved(box, 1, old)
    assert box.acct(1)['check_ok'] is False


@pytest.mark.parametrize('stderr, allowed', [
    ('Not signed in to github.com.', True),
    ('[2026-12-20 08:30 北京时间] Not signed in to github.com.', True),
    (json.dumps({'service': 'Slack', 'message': 'Not signed in.', 'detail': '401 Unauthorized'}), False),
    ('Warning: 401 Unauthorized | Not signed in to github.com.', False),
])
def test_c5_only_clearly_qualified_warning_allows_success(pair, stderr, allowed):
    box, before, target = pair
    old = box.acct(1)
    box.behavior(per_email={U: dict(usage_stdout=usage_json(), usage_stderr=stderr, usage_exit_code=0)})
    r = box.run_swap('use', '2', ok=allowed)
    assert box.calls_in('live') == [USAGE, STATUS, USAGE]
    if allowed:
        assert box.live_files() == target
        assert box.pool().get('last_txn')
        assert box.acct(1)['check_ok'] is True
    else:
        assert r.returncode == 1
        box.assert_no_switch(before)
        assert_preserved(box, 1, old)
        assert box.acct(1)['last_kind'] == 'other'
        assert box.acct(1)['check_ok'] is False


@pytest.mark.parametrize('source', ['payload', 'stderr'])
@pytest.mark.parametrize('main', [True, False], ids=['main', 'foreign'])
def test_c5_auto_only_accepts_success_without_main_contradiction(pair, source, main):
    box, before, target = pair
    box.set_quota(**{A: {'gemini-5h': 0}})
    old = box.acct(1)
    payload = json.loads(usage_json())
    message = 'info: probe complete | Warning: ' + (MAIN_OUT if main else FOREIGN_OUT)
    stderr = ''
    if source == 'payload':
        payload['warnings'] = [json.dumps({'message': message})]
    else:
        stderr = 'info: log\n' + json.dumps({'message': message}, indent=2)
    box.behavior(per_email={U: dict(usage_stdout=json.dumps(payload), usage_stderr=stderr, usage_exit_code=0)})
    r = box.run_swap('auto', '--once')
    assert box.calls_in('live') == [USAGE, USAGE, STATUS, USAGE]
    if main:
        assert '矛盾' in r.stdout
        box.assert_no_switch(before)
        assert_preserved(box, 1, old)
        assert box.acct(1)['check_ok'] is False
    else:
        assert box.live_files() == target
        assert box.pool().get('last_txn')
        assert box.acct(1)['check_ok'] is True
        assert box.acct(1)['usage']['buckets']['gemini-weekly']['remaining'] == .9


@pytest.mark.parametrize('command, fresh', [('save', True), ('save', False), ('auto', False), ('add', True)])
def test_c5_conflicting_success_never_records_new_quota_or_verification(box, command, fresh):
    if fresh:
        box.set_live(cred(A))
    else:
        box.seed_au()
    before = box.live_files()
    old = None if fresh else box.acct(0)
    box.clear_calls()
    box.behavior(usage_stdout=usage_json(gemini_weekly=.87), usage_stderr=REAL_USAGE_EXPIRED, usage_exit_code=0)
    argv = (('auto', '--once') if command == 'auto' else
            ('add', '--from', box.home) if command == 'add' else ('save',))
    r = box.run_swap(*argv, ok=command == 'auto')
    assert r.returncode == (0 if command == 'auto' else 1)
    assert '矛盾' in r.stdout + r.stderr
    assert box.calls_in('iso' if command == 'add' else 'live') == ([STATUS, USAGE] if command == 'add' else [USAGE])
    if fresh:
        assert not Path(box.pool_path).exists()
        assert box.live_files() == before
    else:
        box.assert_no_switch(before)
        assert_preserved(box, 0, old)
        if command == 'auto':
            assert box.acct(0)['check_ok'] is False


@pytest.mark.parametrize('main', [True, False], ids=['main', 'foreign'])
def test_c5_numeric_401_and_endpoint_do_not_create_a_diagnostic_phrase(pair, main):
    box, _, target = pair
    payload = json.loads(usage_json())
    payload['errors'] = [{'url': ('https://daily-cloudcode-pa.googleapis.com/v1internal:loadCodeAssist'
                                 if main else 'https://api.github.com/v1internal:loadCodeAssist'), 'code': 401}]
    box.behavior(per_email={U: dict(usage_stdout=json.dumps(payload), usage_exit_code=0)})
    box.run_swap('use', '2')
    assert box.live_files() == target
    assert box.pool().get('last_txn')
    assert box.acct(1)['check_ok'] is True


@pytest.mark.parametrize('stderr', [REAL_USAGE_EXPIRED, '[2026-12-20 08:30 北京时间] ' + REAL_USAGE_EXPIRED],
                         ids=['plain', 'timestamp-label'])
def test_c5_malformed_quota_does_not_hide_explicit_main_failure(pair, stderr):
    box, before, _ = pair
    box.behavior(per_email={U: dict(usage_stdout='{"status":"SUCCESS","command":null}',
                                  usage_stderr=stderr, usage_exit_code=0)})
    r = box.run_swap('use', '2', ok=False)
    assert r.returncode == 1
    assert '矛盾' in r.stderr
    assert not box.acct(1).get('broken')
    box.assert_no_switch(before)


def test_c5_same_line_login_conflict_is_not_accepted(pair):
    box, before, _ = pair
    old = box.acct(1)
    box.behavior(per_email={U: dict(status_stdout=f'Signed in as {U}. Warning: {MAIN_OUT}', status_exit_code=0)})
    r = box.run_swap('use', '2', ok=False)
    assert r.returncode == 1
    assert '矛盾' in r.stderr
    assert box.calls_in('live') == [USAGE, STATUS]
    box.assert_no_switch(before)
    assert_preserved(box, 1, old)


@pytest.mark.parametrize('stdout,stderr,allowed', [
    (f'Signed in as {U} (Google OAuth).', f'Signed in as {U.upper()}.', True),
    (f'Signed in as {U}.\nSigned in as {U.upper()}.', '', True),
    (f'Signed in as {U}.', json.dumps({'service': 'Slack', 'message': 'Not signed in.'}), False),
], ids=['case-both-streams', 'case-stdout', 'structured-foreign'])
def test_c6_email_case_is_not_a_conflict_but_unqualified_warning_is(pair, stdout, stderr, allowed):
    box, before, target = pair
    old = box.acct(1)
    box.behavior(per_email={U: dict(status_stdout=stdout, status_stderr=stderr, status_exit_code=0)})
    r = box.run_swap('use', '2', ok=allowed)
    if allowed:
        assert box.calls_in('live') == [USAGE, STATUS, USAGE]
        assert box.live_files() == target
        assert box.pool().get('last_txn')
        assert box.acct(1)['check_ok'] is True
        assert not box.acct(1).get('broken')
    else:
        assert r.returncode == 1
        assert box.calls_in('live') == [USAGE, STATUS]
        box.assert_no_switch(before)
        assert_preserved(box, 1, old)
        assert box.acct(1)['last_kind'] == 'other'


@pytest.mark.parametrize('text', REAL_ERRORS, ids=['usage-expired', 'eligibility-revoked', 'status-expired', 'status-none'])
@pytest.mark.parametrize('direct', [True, False], ids=['ansi-direct', 'wrapped'])
def test_c6_only_direct_real_main_wording_on_failed_status_marks_broken(pair, text, direct):
    box, before, _ = pair
    ansi = f'\x1b[31m{text}\x1b[0m'
    stdout = ansi if direct else json.dumps({'errors': [ansi]})
    box.behavior(per_email={U: dict(status_stdout=stdout, status_stderr='[MCP] checking', status_exit_code=1)})
    r = box.run_swap('use', '2', ok=False)
    assert r.returncode == 1
    assert box.calls_in('live') == [USAGE, STATUS]
    box.assert_no_switch(before)
    assert bool(box.acct(1).get('broken')) is direct
    assert box.acct(1)['last_kind'] == ('auth' if direct else 'other')


@pytest.mark.parametrize('raw', ['{"scope":"all","scope":"gemini"}',
                                 '{"scope":"gemini","extra":{"x":1,"x":2}}'],
                         ids=['decision-key', 'nested-key'])
def test_c8_duplicate_keys_skip_auto_without_querying(pair, raw):
    box, before, _ = pair
    box.set_quota(**{A: {'gemini-5h': 0}, U: {'3p-weekly': 0}})
    Path(S.config_path()).write_text(raw)
    pool_before = Path(box.pool_path).read_bytes()
    r = box.run_swap('auto', '--once')
    assert '重复' in r.stdout
    assert box.agy_calls() == []
    box.assert_no_switch(before)
    assert Path(box.pool_path).read_bytes() == pool_before
    r = box.run_swap('config', 'threshold', '10', ok=False)
    assert r.returncode == 1
    assert '重复' in r.stderr
    assert Path(S.config_path()).read_text() == raw


NON_LF = ["\u2028", "\u2029", "\x85", "\x0b", "\x0c", "\x1c", "\x1d", "\x1e", "\r"]
SIGNED_U = f"Signed in as {U} (Google OAuth)."


@pytest.mark.parametrize('sep', NON_LF, ids=lambda sep: f'U+{ord(sep):04X}')
@pytest.mark.parametrize('shape', ['object', 'string', 'plain'])
def test_d3_only_terminal_lf_can_supply_direct_evidence(box, sep, shape):
    def wrap(text):
        body = f'cached{sep}{text}{sep}old'
        if shape == 'object':
            return json.dumps({'service': 'Slack', 'history': [body]}, ensure_ascii=False)
        return json.dumps(body, ensure_ascii=False) if shape == 'string' else body

    identity = wrap(SIGNED_U)
    assert '\n' not in identity
    if shape != 'plain':
        assert SIGNED_U in str(json.loads(identity))
    # 直接提取也必须返回空集，不能只靠 login_status 的另一重结构守门挡下。
    assert S._signed_in_emails(identity) == set()
    box.behavior(status_stdout=identity, status_exit_code=0)
    assert S.login_status()[:2] == ('error', None)
    failure = wrap(REAL_STATUS_NONE)
    box.behavior(status_stdout=failure, status_exit_code=1, usage_stderr=failure, usage_exit_code=1)
    assert S.login_status()[:2] == ('error', None)
    assert S.query_usage().kind == 'error'


def test_d3_real_crlf_is_a_terminal_separator(box):
    box.behavior(status_stdout=f'probe complete\r\n{SIGNED_U}\r\n', status_exit_code=0,
                 usage_stderr=f'probe complete\r\n{REAL_USAGE_EXPIRED}\r\n', usage_exit_code=1)
    assert S.login_status()[:2] == ('in', U)
    assert S.query_usage().kind == 'auth'


@pytest.mark.parametrize('sep', NON_LF, ids=lambda sep: f'U+{ord(sep):04X}')
def test_d3_non_lf_whitespace_is_not_a_direct_line_boundary(box, sep):
    box.behavior(status_stdout=sep + SIGNED_U, status_exit_code=0,
                 usage_stdout=sep + REAL_USAGE_EXPIRED, usage_exit_code=1)
    assert S.login_status()[:2] == ('error', None)
    assert S.query_usage().kind == 'error'


@pytest.mark.parametrize('command', ['use', 'auto', 'add'])
@pytest.mark.parametrize('shape', ['object-u2028', 'bare-cr'])
def test_d3_history_never_authorizes_transaction(pair, command, shape):
    box, before, _ = pair
    raw = Path(box.pool_path).read_bytes()
    old = box.acct(1)
    history = (json.dumps({'service': 'Slack', 'history': [f'cached\u2028{SIGNED_U}\u2028old']},
                          ensure_ascii=False) if shape == 'object-u2028' else f'cached\r{SIGNED_U}\rold')
    if command == 'auto':
        box.set_quota(**{A: {'gemini-5h': 0}})
    elif command == 'add':
        box.put('source/' + LEGACY, json.dumps(cred(U)))
    cfg = dict(status_stdout=history, status_exit_code=0)
    if command == 'use':
        cfg['usage_stderr'] = 'network timeout'
    box.behavior(per_email={U: cfg})
    argv = {'use': ('use', '2'), 'auto': ('auto', '--once'), 'add': ('add', '--from', box.path('source'))}[command]
    r = box.run_swap(*argv, ok=command == 'auto')
    assert r.returncode == (0 if command == 'auto' else 1)
    assert box.calls_in('live') == {'use': [USAGE, STATUS], 'auto': [USAGE, USAGE, STATUS], 'add': []}[command]
    assert box.calls_in('iso') == ([STATUS] if command == 'add' else [])
    box.assert_no_switch(before)
    if command == 'add':
        assert Path(box.pool_path).read_bytes() == raw
    else:
        assert_preserved(box, 1, old)
        assert box.acct(1)['check_ok'] is False
        assert box.acct(1)['last_kind'] == 'other'


D4_MARKERS = ['401', '401 Unauthorized', 'Unauthorized', 'invalid_grant', 'UNAUTHENTICATED']


@pytest.mark.parametrize('marker', D4_MARKERS)
@pytest.mark.parametrize('metadata', [
    '{"service":"Slack","code":401}', '{"provider":"Slack","code":401,"message":""}',
    '{"component":"usage","code":401}', '{"meta":{"where":"upstream"},"code":401}',
    '{"detail":{"other":""}}', '[{"code":401}]', 'unknown upstream', '[INFO]: probe start',
    '{"message":"Slack"}', '{"status":"ERROR","status":"ERROR"}',
])
def test_d4_generic_marker_cannot_claim_output_with_unknown_context(box, marker, metadata):
    for stdout, stderr in ((metadata, marker), (marker, metadata), ('', metadata + '\n' + marker)):
        box.behavior(usage_stdout=stdout, usage_stderr=stderr, usage_exit_code=1)
        q = S.query_usage()
        assert (q.usage, q.kind) == (None, 'error')


@pytest.mark.parametrize('marker', ['401 Unauthorized', 'Unauthorized', 'invalid_grant', 'UNAUTHENTICATED',
                                    'Not signed in.'])
@pytest.mark.parametrize('context', ['', '{"status":"ERROR","code":401,"message":""}'])
def test_d4_clean_generic_and_fake_defaults_still_auth(box, marker, context):
    box.behavior(usage_stdout=context, usage_stderr=marker, usage_exit_code=1)
    assert S.query_usage().kind == 'auth'
    box.behavior(usage_stdout=json.dumps({'status': 'ERROR', 'error': marker}), usage_exit_code=1)
    assert S.query_usage().kind == 'auth'


@pytest.mark.parametrize('text', ['invalid_grant: unrelated upstream', '401 Unauthorized from unknown upstream',
                                 'UNAUTHENTICATED; extra diagnostic'])
def test_d4_generic_prefix_is_not_enough(box, text):
    box.behavior(usage_stderr=text, usage_exit_code=1)
    assert S.query_usage().kind == 'error'


@pytest.mark.parametrize('stdout,stderr,expected', [
    ('{"service":"Slack","error":"401"}', '', 'error'),
    ('{"error":"401"}', '[INFO]: diagnostic', 'error'),
    ('{"status":"ERROR","code":401}', '', 'other'),
])
def test_d4_top_level_401_is_only_a_warning_with_unclear_context(box, stdout, stderr, expected):
    box.behavior(usage_stdout=stdout, usage_stderr=stderr, usage_exit_code=1)
    assert S.query_usage().kind == expected


@pytest.mark.parametrize('command', ['auto', 'list', 'save', 'use'])
def test_d4_slack_metadata_and_generic_401_end_to_end(pair, command):
    box, before, _ = pair
    idx = 1 if command == 'use' else 0
    old = box.acct(idx)
    box.behavior(per_email={(U if idx else A): dict(usage_stdout='{"service":"Slack","code":401}',
                                                 usage_stderr='401 Unauthorized', usage_exit_code=1)})
    r = box.run_swap(*{'auto': ('auto', '--once'), 'list': ('list',), 'save': ('save',), 'use': ('use', '2')}[command],
                     ok=command in ('auto', 'list'))
    assert r.returncode == (0 if command in ('auto', 'list') else 1)
    box.assert_no_switch(before)
    assert_preserved(box, idx, old)
    assert box.acct(idx)['last_kind'] == ('ok' if command == 'save' else 'other')
    assert box.acct(idx)['check_ok'] is (command == 'save')
    assert box.calls_in('live') == ([USAGE, STATUS, USAGE] if command == 'use' else [USAGE])
    assert box.calls_in('iso') == []


def d5_warning(text, shape):
    obj = {'service': 'Antigravity', 'component': 'usage', 'message': text}
    if shape == 'reversed':
        obj = dict(reversed(tuple(obj.items())))
    elif shape == 'nested':
        obj = {'service': 'Antigravity', 'provider': 'Google', 'detail': {'component': 'auth', 'message': text}}
    return json.dumps(obj)


@pytest.mark.parametrize('text', (*REAL_ERRORS, MAIN_OUT),
                         ids=['usage-expired', 'eligibility', 'status-expired', 'status-none', 'main-name'])
@pytest.mark.parametrize('shape', ['default', 'reversed', 'nested'])
def test_d5_fields_never_exempt_main_failure(box, text, shape):
    raw = d5_warning(text, shape)
    assert S.classify_error('', text) == 'auth'
    for stdout, stderr in [('', raw), (raw, '')]:
        box.behavior(usage_stdout=stdout, usage_stderr=stderr, usage_exit_code=1)
        assert S.query_usage().kind == 'error'
    box.behavior(usage_stdout=usage_json(gemini_weekly=.87), usage_stderr=raw, usage_exit_code=0)
    q = S.query_usage()
    assert (q.usage, q.kind) == (None, 'error')
    box.behavior(status_stdout=SIGNED_U, status_stderr=raw, status_exit_code=0)
    assert S.login_status()[:2] == ('error', None)


def check_conflicting_success(pair, command, diagnostic):
    box, before, _ = pair
    on_current = command in ('list', 'save', 'auto-current')
    idx = 0 if on_current else 1
    old = box.acct(idx)
    raw_pool = Path(box.pool_path).read_bytes()
    if command in ('auto-target', 'auto-status'):
        box.set_quota(**{A: {'gemini-5h': 0}})
    if command in ('add', 'add-status'):
        box.put('source/' + LEGACY, json.dumps(cred(U)))
    status_case = command.endswith('-status')
    cfg = (dict(status_stdout=SIGNED_U, status_stderr=diagnostic, status_exit_code=0) if status_case else
           dict(usage_stdout=usage_json(gemini_weekly=.8731), usage_stderr=diagnostic, usage_exit_code=0))
    box.behavior(per_email={(A if on_current else U): cfg})
    verb = command.split('-')[0]
    argv = {'use': ('use', '2'), 'list': ('list',), 'save': ('save',), 'auto': ('auto', '--once'),
            'add': ('add', '--from', box.path('source'))}[verb]
    r = box.run_swap(*argv, ok=verb in ('auto', 'list'))
    assert r.returncode == (0 if verb in ('auto', 'list') else 1)
    assert '矛盾' in r.stdout + r.stderr
    box.assert_no_switch(before)
    assert_preserved(box, idx, old)
    if verb in ('save', 'add'):
        assert Path(box.pool_path).read_bytes() == raw_pool
    else:
        assert box.acct(idx)['check_ok'] is False
        assert box.acct(idx)['last_kind'] == 'other'
    expect_live = {'use': [USAGE, STATUS, USAGE], 'use-status': [USAGE, STATUS],
                   'list': [USAGE], 'save': [USAGE], 'auto-current': [USAGE],
                   'auto-target': [USAGE, USAGE, STATUS, USAGE], 'auto-status': [USAGE, USAGE, STATUS],
                   'add': [], 'add-status': []}
    assert box.calls_in('live') == expect_live[command]
    assert box.calls_in('iso') == ([STATUS] if command == 'add-status' else [STATUS, USAGE] if verb == 'add' else [])


@pytest.mark.parametrize('text', REAL_ERRORS, ids=['usage-expired', 'eligibility', 'status-expired', 'status-none'])
@pytest.mark.parametrize('shape', ['default', 'reversed', 'nested'])
def test_d5_failed_usage_does_not_give_manual_grace(pair, text, shape):
    box, before, _ = pair
    old = box.acct(1)
    box.behavior(per_email={U: dict(usage_stderr=d5_warning(text, shape), usage_exit_code=1)})
    r = box.run_swap('use', '2', ok=False)
    assert r.returncode == 1 and '矛盾' in r.stderr
    box.assert_no_switch(before)
    assert_preserved(box, 1, old)
    assert box.acct(1)['last_kind'] == 'other'
    assert box.acct(1)['check_ok'] is False
    assert box.calls_in('live') == [USAGE, STATUS, USAGE]
    assert box.calls_in('iso') == []


@pytest.mark.parametrize('command,shape', [
    ('use', 'default'), ('auto-target', 'reversed'), ('auto-current', 'nested'), ('save', 'default'),
    ('list', 'nested'), ('add', 'reversed'), ('use-status', 'default'), ('auto-status', 'reversed'),
    ('add-status', 'nested'),
])
def test_d5_component_fields_cannot_approve_success(pair, command, shape):
    text = MAIN_OUT if command.endswith('-status') else REAL_USAGE_EXPIRED
    check_conflicting_success(pair, command, d5_warning(text, shape))


N3_LABELS = ['[INFO] ', '[INFO]: ', '[WARN] ', '[WARN]: ']


@pytest.mark.parametrize('label', N3_LABELS)
@pytest.mark.parametrize('wrapped', [False, True], ids=['line', 'json'])
def test_n3_slack_401_never_breaks_current(pair, label, wrapped):
    box, before, _ = pair
    old = box.acct(0)
    text = label + 'Error: Slack: 401 Unauthorized'
    text = json.dumps({'error': text}) if wrapped else text
    box.behavior(per_email={A: dict(usage_stderr=text, usage_exit_code=1)})
    assert S.classify_error('', text) == 'error'
    r = box.run_swap('auto', '--once')
    assert '这轮不动' in r.stdout
    box.assert_no_switch(before)
    assert_preserved(box, 0, old)
    assert box.acct(0)['check_ok'] is False
    assert box.acct(0)['last_kind'] == 'other'
    assert box.calls_in('live') == [USAGE]
    assert box.calls_in('iso') == []


@pytest.mark.parametrize('label', N3_LABELS)
@pytest.mark.parametrize('command', ['use', 'auto'])
def test_n3_logged_main_failure_is_neither_grace_nor_broken(pair, label, command):
    box, before, _ = pair
    idx = 0 if command == 'auto' else 1
    old = box.acct(idx)
    warning = label + 'Error: ' + MAIN_OUT
    assert S.classify_error('', warning) == 'error'
    box.behavior(per_email={(A if idx == 0 else U): dict(usage_stderr=warning, usage_exit_code=1)})
    argv = ('auto', '--once') if command == 'auto' else ('use', '2')
    r = box.run_swap(*argv, ok=command == 'auto')
    assert r.returncode == (0 if command == 'auto' else 1)
    box.assert_no_switch(before)
    assert_preserved(box, idx, old)
    assert box.acct(idx)['check_ok'] is False
    assert box.acct(idx)['last_kind'] == 'other'
    assert box.calls_in('live') == ([USAGE] if command == 'auto' else [USAGE, STATUS, USAGE])
    assert box.calls_in('iso') == []


@pytest.mark.parametrize('label', N3_LABELS)
def test_n3_label_cannot_hide_login_contradiction(pair, label):
    check_conflicting_success(pair, 'auto-status', label + 'Error: ' + MAIN_OUT)


@pytest.mark.parametrize('command', ['use', 'auto-target', 'save', 'list', 'add'])
@pytest.mark.parametrize('shape', ['direct', 'error-label', 'json'])
def test_n3_real_wording_always_vetoes_success(pair, command, shape):
    text = REAL_USAGE_EXPIRED if shape == 'direct' else '[ERROR]: ' + REAL_USAGE_EXPIRED
    check_conflicting_success(pair, command, json.dumps({'message': text}) if shape == 'json' else text)
