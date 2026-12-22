"""复核 7d：包装只减弱失效证据；用假 agy 验证分类及实际命令后果。"""
import json
from pathlib import Path

import pytest

from test_r7_p import A, U, LEGACY, S, STATUS, USAGE, box, pair, cred, assert_preserved
from test_selfcheck_auto import usage_json

MAIN = 'Not signed in to Antigravity.'
FOREIGN = 'Not signed in to github.com.'
SIGNED = f'Signed in as {U} (Google OAuth).'


def wrap(shape, text, *, on_success=False):
    """散文报错放 stderr；专门对照整路 stdout 顶层字段和两路分割。"""
    if shape in ('direct', 'info', 'info-colon', 'timestamp', 'level'):
        prefix = {'direct': '', 'info': '[INFO] ', 'info-colon': '[INFO]: ',
                  'timestamp': '[2030-01-01 08:00 北京时间] ', 'level': 'level=info msg='}[shape]
        return '', prefix + text
    if shape == 'split':
        cut = text.index(' ') if ' ' in text else len(text)
        # 用日志标记隔开两路：不能从其中任一路取得直接文案；反证仍保留整句。
        if on_success:
            return '', '[INFO] ' + text
        return '[INFO] ' + text[:cut], text[cut:].lstrip()
    obj = {'error': text}
    if shape == 'nested':
        obj = {'error': obj}
    elif shape == 'encoded':
        obj = {'error': json.dumps(json.dumps(obj, ensure_ascii=True))}
    elif shape == 'key':
        obj = {'error': {'Antigravity': text}}
    elif shape == 'sibling':
        obj = {'provider': 'Antigravity', 'service': 'Slack', 'error': text}
    elif shape == 'log-json':
        return '', 'log: check\n' + json.dumps(obj, indent=2)
    else:
        assert shape == 'top'
    return json.dumps(obj), ''


SHAPES = ['direct', 'info', 'info-colon', 'timestamp', 'level', 'top', 'nested', 'encoded', 'log-json', 'split',
          'key', 'sibling']


@pytest.mark.parametrize('shape', SHAPES)
@pytest.mark.parametrize('case,text', [('main', MAIN), ('bare-401', 'HTTP 401'), ('foreign', FOREIGN),
                                      ('network', 'network timeout'), ('ok', 'probe complete'),
                                      ('ok-main', MAIN), ('ok-foreign', FOREIGN)])
def test_7d_usage_wrapping_is_monotone(box, shape, case, text):
    # 「成功」有独立的、完整的 stdout JSON；包装的是它附带的诊断，不是额度本身。
    success = case.startswith('ok')
    stdout, stderr = wrap(shape, text, on_success=success)
    if success:
        payload = json.loads(usage_json())
        if stdout:
            payload.update(json.loads(stdout))
        if shape == 'split':
            payload['note'] = 'probe complete'
        stdout = json.dumps(payload)
    box.behavior(usage_stdout=stdout, usage_stderr=stderr, usage_exit_code=0 if success else 1)
    q = S.query_usage()
    expected = ('auth' if shape in {'direct', 'top'} else 'error') if case == 'main' else {
        'bare-401': 'error' if shape in {'split', 'sibling'} else 'other', 'foreign': 'other', 'network': 'other', 'ok': 'ok',
        'ok-main': 'error', 'ok-foreign': 'ok',
    }[case]
    assert q.kind == expected
    assert (q.usage is not None) == (expected == 'ok')


@pytest.mark.parametrize('shape', ['info', 'info-colon', 'timestamp', 'nested', 'encoded', 'log-json', 'key', 'sibling'])
def test_7d_auto_wrapped_main_never_marks_broken(pair, shape):
    lane, before, _ = pair
    pool = lane.pool()
    stdout, stderr = wrap(shape, MAIN)
    lane.behavior(per_email={A: dict(usage_stdout=stdout, usage_stderr=stderr, usage_exit_code=1)})
    r = lane.run_swap('auto', '--once')
    assert '这轮不动' in r.stdout
    assert '已切换' not in r.stdout
    lane.assert_no_switch(before)
    assert lane.calls_in('live') == [USAGE]
    assert lane.calls_in('iso') == []
    assert_preserved(lane, 0, pool['accounts'][0])
    assert lane.acct(0)['last_kind'] == 'other'  # 池以 other 保存 error
    assert lane.acct(0)['check_ok'] is False
    assert lane.acct(1) == pool['accounts'][1]


@pytest.mark.parametrize('command,shape', [('use', 'info-colon'), ('use', 'encoded'), ('save', 'nested'),
                                            ('add', 'log-json')])
def test_7d_wrapped_main_vetoes_manual_or_recording(pair, command, shape):
    lane, before, _ = pair
    pool = lane.pool()
    raw = Path(lane.pool_path).read_bytes()
    stdout, stderr = wrap(shape, MAIN)
    lane.behavior(per_email={(A if command == 'save' else U):
                             dict(usage_stdout=stdout, usage_stderr=stderr, usage_exit_code=1)})
    if command == 'add':
        lane.put('source/' + LEGACY, json.dumps(cred(U)))
    argv = {'use': ('use', '2'), 'save': ('save',), 'add': ('add', '--from', lane.path('source'))}[command]
    r = lane.run_swap(*argv, ok=False)
    assert r.returncode == 1
    assert '查成' in r.stderr or '核实' in r.stderr or '矛盾' in r.stderr
    lane.assert_no_switch(before)
    assert lane.calls_in('live') == {'use': [USAGE, STATUS, USAGE], 'save': [USAGE], 'add': []}[command]
    assert lane.calls_in('iso') == ([STATUS, USAGE] if command == 'add' else [])
    if command == 'use':
        assert_preserved(lane, 1, pool['accounts'][1])
        assert lane.acct(1)['last_kind'] == 'other'
        assert lane.acct(1)['check_ok'] is False
    else:
        assert Path(lane.pool_path).read_bytes() == raw


@pytest.mark.parametrize('stderr,kind', [(r'[INFO]: not signed in', 'error'),
                                         (r'[INFO]: not\\u0020signed\\u0020in', 'error'),
                                         (r'[INFO]: not signed in to github.com.', 'other'),
                                         ('Please sign in to Slack. | Not signed in.', 'error'),
                                         ('Please sign in to continue.', 'error'),
                                         ('Not signed in to antigravity.google.', 'error'),
                                         ('Sign in to complete verification.', 'error'),
                                         ('Please sign in to Slack.example.', 'error'),
                                         ('Not signed in to api.github.com.', 'other'),
                                         ('Not signed in to https://github.com/login.', 'other'),
                                         (r'"Not signed in to github.com."\n\"Not signed in.\"', 'error'),
                                         ('[INFO]: OAuth2: "invalid_grant"', 'error')])
def test_7d_counterevidence_decodes_without_promoting(stderr, kind):
    assert S.classify_error('', stderr) == kind


@pytest.mark.parametrize('stdout,stderr,rc,want', [
    (SIGNED, '[INFO]: ' + MAIN, 0, 'error'),
    (SIGNED, '[INFO]: ' + FOREIGN, 0, 'in'),
    ('[INFO]: ' + SIGNED, '', 0, 'error'),
    ('log: history {\n' + SIGNED + '\n}', '', 0, 'error'),
    (SIGNED, '[INFO] ' + MAIN, 0, 'error'),
    ('', '[INFO] ' + MAIN, 1, 'error'),
    ('', MAIN, 2, 'out'),
    ('', 'invalid_grant', 1, 'error'),
    (SIGNED, MAIN, 1, 'error'),
    ('', json.dumps({'error': MAIN}), 1, 'error'),
    (json.dumps({'error': MAIN}), '', 1, 'error'),
])
def test_7d_login_status_uses_only_direct_status_evidence(box, stdout, stderr, rc, want):
    box.behavior(status_stdout=stdout, status_stderr=stderr, status_exit_code=rc)
    assert S.login_status()[:2] == (want, U if want == 'in' else None)
