"""第七轮事务复核：真实信号打在报告交接处；人工了结不等于修复现场。"""
import contextlib
import inspect
import io
import json
from pathlib import Path
import signal
import sys
from unittest import mock

import pytest

import test_r5_a as r5
from test_r5_a import A, B, K, S, U, a, b, u


@pytest.fixture
def box():
    case = r5.Transactions()
    try:
        case.setUp()
        yield case
    finally:
        case.doCleanups()


def interrupt(cmd, fn, prefix, *, sig=signal.SIGTERM, after=None):
    """只按函数和语句定位，不按行号猜；常驻模式若错过断点，不允许等到下一轮。"""
    lines, first = inspect.getsourcelines(fn)
    start = next(i for i, line in enumerate(lines) if after in line) + 1 if after else 0
    point = first + next(i for i in range(start, len(lines)) if lines[i].strip().startswith(prefix))
    hits = []
    old_trace, sleep = sys.gettrace(), S.time.sleep
    prior_error = sys.exc_info()[1]

    def trace(frame, event, arg):
        if frame.f_code is fn.__code__ and event == 'line' and frame.f_lineno == point:
            hits.append(point)
            sys.settrace(None)
            signal.raise_signal(sig)
        return trace

    def bounded(delay):
        assert delay < 30, '未命中断点，已经准备睡到下一轮'
        sleep(delay)

    buf = io.StringIO()
    with contextlib.redirect_stdout(buf), contextlib.redirect_stderr(buf), mock.patch.object(S.time, 'sleep', bounded):
        try:
            sys.settrace(trace)
            if sig == signal.SIGTERM:
                with pytest.raises(SystemExit) as stop:
                    S.main(cmd.split())
                assert stop.value.code == 0
            else:
                try:
                    assert S.main(cmd.split()) == 130
                except KeyboardInterrupt:
                    pytest.fail('Ctrl-C 逃出了命令入口')
        finally:
            sys.settrace(old_trace)
    assert sys.exc_info()[1] is prior_error, "注入信号后不得把被处理的异常带到下一条命令"
    assert hits == [point], buf.getvalue()
    return buf.getvalue()


def prepare(box, rejected):
    box.set_quota(**{A: {'gemini-5h': 0}, U: {'gemini-5h': .95}})
    box.check('list -r')
    if rejected:
        box.config(U, status_stdout='Not signed in.', status_exit_code=1)


def check_outcome(box, rejected, msg):
    txn = box.pool().get('last_txn')
    for step in ('中断后', '下条 list 后'):
        if step == '下条 list 后':
            box.check('list')
        assert not box.journal_exists(), step
        assert box.live_files() == (a if rejected else u), step
        box.files_ok()
        assert box.pool().get('last_txn') == txn, step
        if rejected:
            assert txn is None and box.acct(1)['broken'] is True, step
            assert box.acct(1)['last_kind'] == 'auth', step
        else:
            box.assertRegex(txn, '^[0-9a-f]{16}$')
            assert not box.acct(1).get('broken'), step
    success, refusal = f'已切换到 #2 {U}', f'切到 #2 {U}'
    assert (msg.count(success), msg.count(refusal)) == ((0, 1) if rejected else (1, 0)), msg
    if rejected:
        assert '已恢复' in msg, msg


# 成功分支没有候选拒绝，分别打在构造、返回成功摘要处。
@pytest.mark.parametrize('cmd', ['auto --once', 'auto'])
@pytest.mark.parametrize('rejected,fn,point', [
    pytest.param(True, S._note_switch, '_switch_notice.set(None)', id='3676-rejected'),
    pytest.param(True, S._auto_cycle, 'return f"{active} 剩 {_pct(rem)}，想换号但都没换成', id='3697-rejected'),
    pytest.param(False, S._auto_cycle, 'real = effective_remaining(res', id='3676-success'),
    pytest.param(False, S._auto_cycle, 'return f"{active} 剩 {_pct(rem)} →', id='3697-success'),
])
def test_cycle_handoff(box, cmd, rejected, fn, point):
    prepare(box, rejected)
    check_outcome(box, rejected, interrupt(cmd, fn, point))


@pytest.mark.parametrize('rejected', [False, True], ids=['success', 'rejected'])
@pytest.mark.parametrize('cmd,point,after', [
    pytest.param('auto --once', 'with _defer_interrupts()', 'msg = check_round(*', id='3725'),
    pytest.param('auto --once', 'print(msg)', 'msg = check_round(*', id='3726'),
    pytest.param('auto --once', 'return 0', 'msg = check_round(*', id='3731'),
    pytest.param('auto', '_switch_notice.set(msg)', 'msg = f"意外错误', id='3744'),
    pytest.param('auto', 'log_now = msg != last_msg', None, id='3745'),
    pytest.param('auto', '_log(msg)', None, id='3746'),
    pytest.param('auto', 'last_msg, last_at = msg', None, id='3747'),
    pytest.param('auto', '_switch_notice.set(None)  # 本轮', None, id='3752'),
    pytest.param('auto', 'with contextlib.suppress', 'last_msg, last_at = msg', id='3753'),
])
def test_auto_output(box, cmd, rejected, point, after):
    prepare(box, rejected)
    check_outcome(box, rejected, interrupt(cmd, S.cmd_auto, point, after=after))


@pytest.mark.parametrize('cmd', ['auto --once', 'auto'])
@pytest.mark.parametrize('point', ['_switch_notice.set(msg)', 'return msg'])
def test_round_with_rejection_then_success(box, cmd, point):
    box.start(a, u, b)
    box.set_quota(**{A: {'gemini-5h': 0}, U: {'gemini-5h': .95}, B: {'gemini-5h': .5}})
    box.check('list -r')
    box.config(U, status_stdout='Not signed in.', status_exit_code=1)
    msg = interrupt(cmd, S.auto_cycle, point, sig=signal.SIGINT)
    assert msg.count(f'切到 #2 {U}') == 1 and msg.count(f'已切换到 #3 {B}') == 1, msg
    txn = box.pool()['last_txn']
    for again in (False, True):
        if again:
            box.check('list')
        assert box.live_files() == b and box.pool()['last_txn'] == txn
        assert box.acct(1)['broken'] and box.acct(1)['last_kind'] == 'auth'
        assert not box.journal_exists()
        box.files_ok()


@pytest.mark.parametrize('rejected,fn,point', [
    (False, S.cmd_use, 'with _defer_interrupts()'), (False, S.cmd_use, 'print(res["msg"])'),
    (False, S.cmd_use, 'if res["q"].usage:'),
    (True, S.do_switch, 'raise Rejected(f"切到 #'),
    (True, S.main, 'rejection = f"agyswap：{e}"'),
    (True, S.main, 'print(rejection,'),
    (True, S.main, '_switch_notice.set(None)'),
    (True, S.main, 'return 1'),
])
def test_manual_output(box, rejected, fn, point):
    prepare(box, rejected)
    check_outcome(box, rejected, interrupt('use 2', fn, point, sig=signal.SIGINT))


def assert_discard_warning(text):
    for part in ('只解除保护', '不修复登录文件', '整组文件属于同一个账号', '不要只看邮箱',
                 '下一条普通命令可能把当前现场写入账号池'):
        assert part in text, text


@pytest.mark.parametrize('committed', [False, True])
def test_discard_warning_and_backups(box, committed):
    j = box.make_journal(a, U, u)
    if committed:
        box.write_pool(dict(box.pool(), last_txn=j['id']))
    scene = {**(u if committed else a), K: 'wrong-scope'}
    S.apply_exact(box.home, scene)
    S._hold(j, '附件冲突', scene, [K])
    pool = box.pool()
    hint = box.check('recover', 1)
    assert box.journal_exists()
    out = box.check('recover --discard')
    assert not box.journal_exists()
    assert box.live_files() == scene and box.pool() == pool
    backups = list(Path(box.data_dir).glob('replaced-*.json'))
    if committed:
        assert not backups
        assert '不会另存切换记录里的两组文件' in out
    else:
        kept, = backups
        assert json.loads(kept.read_bytes())['files'] == {'before': a, 'target_files': u}
        assert str(kept) in out
        assert '--restore' in hint and '--discard' in hint
    assert_discard_warning(hint)
    assert_discard_warning(out)


def test_discard_bad_record_warning(box):
    path = Path(S.journal_path())
    path.write_bytes(b'{bad')
    assert_discard_warning(box.check('recover', 1))
    out = box.check('recover --discard')
    assert_discard_warning(out)
    kept, = path.parent.glob('switch-journal.json.bad-*')
    assert str(kept) in out and kept.read_bytes() == b'{bad'
    assert not path.exists() and box.live_files() == a
    box.files_ok()


def test_bad_record_same_size_replacement(box):
    path = Path(S.journal_path())
    old, new = b'{x', b'{X'
    path.write_bytes(old)
    publish = S._publish_backup

    def replace(prefix, raw):
        kept = publish(prefix, raw)
        assert Path(kept).read_bytes() == old
        replacement = path.with_suffix('.new')
        replacement.write_bytes(new)
        replacement.replace(path)
        return kept

    with mock.patch.object(S, '_publish_backup', replace):
        rc, out, err = box.call('recover', '--discard')
    assert path.exists(), '错误清掉了等长替换的新记录'
    assert path.read_bytes() == new
    assert rc == 1 and '又变了' in err, (out, err)
    kept, = path.parent.glob('switch-journal.json.bad-*')
    assert kept.read_bytes() == old
    assert box.live_files() == a
    box.files_ok()
