"""后台自动换号「等界面里这一轮跑完再换」（turn_wait）。只用临时 HOME 和假 agy。

背景：登录文件一被替换，agy 的共享后台服务就会取消正在跑的回合。所以常驻的自动切换在决定要换、
还没动手时，先问一下 `agy server status`：有回合在跑就先不换，等它跑完（有上限）。
摆法统一为：池里 #1 a、#2 b，现场是 b；b 剩 3%（低于 5% 的阈值、高于 1% 的底线），a 剩 90%。
"""
from __future__ import annotations

import contextlib
import io
import json
import os
import signal
import subprocess
import sys
import time
from unittest import mock

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
from test_agyswap import A, AGYSWAP, B, S, cred  # noqa: E402
from test_selfcheck_auto import ScBase, _StopLoop  # noqa: E402
import serverfollow as sf  # noqa: E402

class _Fuse(BaseException):
    """保险丝：循环失控时用它跳出来。必须是 BaseException——被测代码会把普通异常当成「出了意外」吞掉。"""


def fuse(ok, why):
    if not ok:
        raise _Fuse(why)


SERVER = ["server", "status"]
USAGE = ["usage", "--json"]
WAIT_MARK = "该换号了；界面里有回合在跑，等它跑完再换（最多等到 北京时间 "


class TwBase(ScBase):
    def setUp(self):
        super().setUp()
        self.seed2()
        self.low()
        self.turns(0)

    # ---- 摆法
    def low(self, current=0.03, other=0.9):
        self.set_quota(**{B: {"gemini-5h": current}, A: {"gemini-weekly": other}})

    def turns(self, value, **more):
        """假 agy 的 server status：value 是回合数、"inactive"、None（不设=没起）或序列。"""
        cfg = dict(more)
        if value is not None:
            cfg["server_status"] = value
        self.set_behavior(cfg)

    def server_calls(self) -> int:
        return sum(1 for c in self.agy_calls() if c["args"] == SERVER)

    def round(self, tw=None, **over):
        """像常驻循环那样跑一轮：这一轮里 _turn_wait 指着 tw，出来就收回。返回 (这一轮的那句话, tw)。"""
        tw = tw or S._TurnWait()
        tw.pending = tw.settled = tw.freed = False
        token = S._turn_wait.set(tw)
        try:
            msg, _out = self.auto(**{"min_dwell": 0, **over})
        finally:
            S._turn_wait.reset(token)
        return msg, tw

    def assert_waiting(self, msg, tw):
        self.assertIn(WAIT_MARK, msg)
        self.assertTrue(tw.pending)
        self.assertIsNotNone(tw.since)
        self.assertFalse(tw.settled)
        self.assertEqual(self.live_email(), B, "有回合在跑：这一轮不该换")
        self.assertFalse(os.path.exists(S.journal_path()), "等回合的这一轮不该留下切换记录")
        self.assertIsNot(self.acct(0).get("auto_recheck"), True, "没换成：目标不该被打上重查记号")

    def assert_switched(self, msg):
        self.assertIn(f"已切换到 #1 {A}", msg)
        self.assertEqual(self.live_email(), A)
        self.assertFalse(os.path.exists(S.journal_path()))


class ServerTurnsTest(TwBase):
    """server_turns()：只有「明确在运行、明确报了数字」才返回数字；明确没起是 0；其余一律 None。"""

    def ask(self, value=None, **more):
        self.turns(value, **more)
        return S.server_turns()

    def test_plain_answers(self):
        self.assertEqual(self.ask(None), 0)              # 假 agy 默认：没起
        self.assertEqual(self.ask("inactive"), 0)
        self.assertEqual(self.ask(0), 0)
        self.assertEqual(self.ask(1), 1)
        self.assertEqual(self.ask(37), 37)
        self.assertEqual(self.server_calls(), 5)
        self.assertEqual({c["home"] for c in self.agy_calls()}, {self.home})   # 问的是现场，不是隔离目录

    def test_anything_unclear_is_none(self):
        run = "Status: running\nPID: 1\nAuth: ok\n"
        cases = {
            "退出码非 0": dict(value=3, server_status_exit_code=1),
            "看不懂": dict(server_status_stdout="hello\n", server_status_exit_code=0),
            "空输出": dict(server_status_stdout="", server_status_exit_code=0),
            "在跑但没报回合数": dict(server_status_stdout=run, server_status_exit_code=0),
            "回合数不是数字": dict(server_status_stdout=run + "Active turns: many\n", server_status_exit_code=0),
            "回合数是负的": dict(server_status_stdout=run + "Active turns: -1\n", server_status_exit_code=0),
            "回合数报了两次": dict(server_status_stdout=run + "Active turns: 0\nActive turns: 2\n", server_status_exit_code=0),
            "状态报了两次": dict(server_status_stdout="Status: inactive\n" + run + "Active turns: 2\n", server_status_exit_code=0),
            "没见过的状态": dict(server_status_stdout="Status: starting\nActive turns: 2\n", server_status_exit_code=0),
            "状态不在行首": dict(server_status_stdout="x Status: running\nActive turns: 2\n", server_status_exit_code=0),
            "只在标准错误里": dict(server_status_stderr=run + "Active turns: 2\n", server_status_exit_code=0),
        }
        for name, kw in cases.items():
            with self.subTest(name):
                value = kw.pop("value", None)
                self.assertIsNone(self.ask(value, **kw))

    def test_contradicting_or_malformed_fields_are_not_a_clear_answer(self):
        """同名字段出现不止一次，哪怕其中一次写得不规矩，也不能挑一个当答案。"""
        for text in ("Status: running\nActive turns: 0 (idle)\nActive turns: 2\n",
                     "Status: running\nActive turns: 2\n  Active turns: 0\n",
                     "Status: running (degraded)\nActive turns: 2\n",
                     "Status: running\nStatus:\nActive turns: 2\n",
                     "Status: running\nActive turns: 2 turns\n",
                     "Status: running\nActive turns:\n",
                     "Status: running\nActive turns : 0\nActive turns: 2\n",      # 冒号前有空格的那行也算同名字段
                     "Status : inactive\nStatus: running\nActive turns: 2\n",
                     "Status: running\nActive turns : 2\n",                        # 唯一的一行也得写得规矩
                     "Status: running\n  Active turns: 2\n",
                     " Status: running\nActive turns: 2\n"):
            with self.subTest(text):
                self.assertIsNone(self.ask(None, server_status_stdout=text, server_status_exit_code=0))
        # 回合标题里碰巧带着同样的字样（以「- 」开头的那些行）不算重复
        text = "Status: running\nActive turns: 1\n  - Active turns: 9\n  - Status: inactive\n"
        self.assertEqual(self.ask(None, server_status_stdout=text, server_status_exit_code=0), 1)

    def test_real_shape_with_colors_and_crlf_is_understood(self):
        text = ("\x1b[1mStatus:\x1b[0m running\r\nPID: 2306395\r\nAddress: http://127.0.0.1:41725\r\n"
                "Mode: local\r\nVersion: 1.6.1\r\nAuth: ok\r\nActive turns:   2\r\n  - Example conversation title\r\n")
        self.assertEqual(self.ask(None, server_status_stdout=text, server_status_exit_code=0), 2)

    def test_timeout_is_none_and_leaves_no_process(self):
        with mock.patch.object(S, "TURN_STATUS_TIMEOUT", 0.3):
            t0 = time.monotonic()
            self.assertIsNone(self.ask(2, server_status_sleep=30))
            self.assertLess(time.monotonic() - t0, 10)
        out = subprocess.run(["pgrep", "-f", "fake_agy.py server status"], capture_output=True, text=True).stdout
        mine = []
        for pid in out.split():
            try:                                     # 别的用例的假 agy 可能正好在这时退出
                env = open(f"/proc/{pid}/environ", "rb").read().decode("utf-8", "replace")
            except OSError:
                continue
            if self.home in env:
                mine.append(pid)
        self.assertEqual(mine, [], "超时的子进程要收掉")

    def test_caller_can_shorten_the_timeout(self):
        self.turns(2, server_status_sleep=30)
        t0 = time.monotonic()
        self.assertIsNone(S.server_turns(0.2))
        self.assertLess(time.monotonic() - t0, 8)

    def test_agy_missing_is_none(self):
        self.setenv("AGYSWAP_AGY", self.path("no-such-agy"))
        self.assertIsNone(S.server_turns())

    def test_does_not_hand_the_pool_lock_to_the_child(self):
        """只读的命令不该继承现场锁的描述符（万一它留下常驻的后代，账号池的锁不能跟着一直被占）。"""
        seen = {}
        real = S._run_child

        def spy(argv, **kw):
            seen.update(kw)
            return real(argv, **kw)

        with S.pool_lock(), mock.patch.object(S, "_run_child", spy):
            self.assertEqual(S.server_turns(), 0)
        self.assertNotIn("pass_fds", seen)
        self.assertEqual(seen["stdin"], subprocess.DEVNULL)
        self.assertEqual(seen["timeout"], S.TURN_STATUS_TIMEOUT)
        self.assertGreater(S.TURN_STATUS_TIMEOUT, 0)

    def test_pause_at_the_gate_is_passed_on_not_swallowed(self):
        @contextlib.contextmanager
        def gate():
            raise S._PauseBeforeQuery("暂停了")
            yield

        with S._auto_query_gate(gate), self.assertRaises(S._PauseBeforeQuery):
            S.server_turns()
        self.assertEqual(self.server_calls(), 0, "关口说暂停：不该再起 agy")

    def test_agrees_with_the_follower_on_the_same_output(self):
        """跟班（serverfollow.py）和换号看的是同一条命令：同一份输出，「有没有回合在跑」两边结论要一致。"""
        run = "Status: running\nPID: 4242\nAuth: ok\n"
        samples = [run + "Active turns: 0\n", run + "Active turns: 3\n", "Status: inactive\n", run,
                   "Status: running\nActive turns: 1\n", "garbage\n"]
        for text in samples:
            with self.subTest(text):
                mine = self.ask(None, server_status_stdout=text, server_status_exit_code=0)
                with mock.patch.object(sf, "AGY", self.env["AGYSWAP_AGY"]):
                    theirs = sf.server_status()[1]
                self.assertEqual(bool(mine), bool(theirs))


class RoundTest(TwBase):
    """一轮自动检查里的两次「看回合」。"""

    def test_control_no_turns_switches_and_looks_twice(self):
        msg, tw = self.round()
        self.assert_switched(msg)
        self.assertEqual(self.server_calls(), 2, "决定要换时看一次，替换登录文件前再看一次")
        self.assertTrue(tw.settled)
        self.assertFalse(tw.pending)
        self.assertIsNone(tw.since)

    def test_running_turn_holds_the_switch_and_changes_nothing(self):
        self.turns(2)
        before = self.read_bytes(S.pool_path()) if hasattr(S, "pool_path") else None
        msg, tw = self.round()
        self.assert_waiting(msg, tw)
        self.assertEqual(self.server_calls(), 1)
        self.assertEqual(self.iso_calls(), [], "等回合的这一轮不该去查候选")
        self.assertEqual(tw.email, B)
        self.assertEqual(tw.cap, 600)
        del before

    def test_without_the_resident_marker_nothing_is_asked(self):
        """auto --once、直接调 auto_cycle()：完全不走新逻辑，哪怕后台服务说有回合在跑。"""
        self.turns(5)
        msg, _ = self.auto(min_dwell=0)
        self.assert_switched(msg)
        self.assertEqual(self.server_calls(), 0)

    def test_once_from_the_command_line_does_not_wait(self):
        self.turns(5)
        self.write_config(min_dwell=0)
        rc, out, err = self.call("auto", "--once")
        self.assertEqual(rc, 0, err)
        self.assertIn(f"已切换到 #1 {A}", out)
        self.assertEqual(self.server_calls(), 0)

    def test_turn_wait_zero_turns_it_off(self):
        self.turns(5)
        msg, tw = self.round(turn_wait=0)
        self.assert_switched(msg)
        self.assertEqual(self.server_calls(), 0)

    def test_at_or_below_the_floor_it_does_not_wait(self):
        for current in (S.TURN_FLOOR, 0.005, 0.0):
            with self.subTest(current):
                self.setUp()
                self.low(current=current)
                self.turns(5)
                msg, _ = self.round()
                self.assert_switched(msg)
                self.assertEqual(self.server_calls(), 0, "见底了：不问、不等")
        self.setUp()
        self.low(current=0.0101)                     # 刚好高过底线：要等
        self.turns(5)
        self.assert_waiting(*self.round())

    def test_expired_login_does_not_wait(self):
        self.set_live(cred(B, access="BAD-x"))
        self.turns(5, real_auth_wording=True)
        msg, _ = self.round()
        self.assertIn("登录失效", msg)
        self.assert_switched(msg)
        self.assertEqual(self.server_calls(), 0)

    def test_unclear_answers_never_hold_the_switch(self):
        cases = {"退出码非 0": dict(value=3, server_status_exit_code=1),
                 "看不懂": dict(server_status_stdout="hello\n", server_status_exit_code=0),
                 "没起": dict(value="inactive")}
        for name, kw in cases.items():
            with self.subTest(name):
                self.setUp()
                self.turns(kw.pop("value", None), **kw)
                msg, _ = self.round()
                self.assert_switched(msg)
                self.assertGreaterEqual(self.server_calls(), 1)

    def test_a_hanging_status_command_does_not_hold_the_switch(self):
        self.turns(5, server_status_sleep=30)
        with mock.patch.object(S, "TURN_STATUS_TIMEOUT", 0.3):
            msg, _ = self.round()
        self.assert_switched(msg)

    def recheck_sees(self, fraction):
        """原号第一次查是 3%，换号前那次复查变成 fraction。"""
        real = S.query_usage
        n = []

        def query(h=None):
            if h is None:
                n.append(1)
                if len(n) == 2:
                    self.low(current=fraction)
            return real(h)

        return mock.patch.object(S, "query_usage", query)

    def test_second_look_catches_a_turn_that_started_meanwhile(self):
        self.turns([0, 2])                           # 第一眼没有回合；原号复查完、动手前那一眼有了
        with self.recheck_sees(0.042):
            msg, tw = self.round()
        self.assert_waiting(msg, tw)
        self.assertEqual(self.server_calls(), 2)
        self.assertEqual(self.acct(1)["usage"]["buckets"]["gemini-5h"]["remaining"], 0.042, "原号复查的结果要存上")
        live = json.loads(self.read_bytes(self.path(".gemini/antigravity-cli/antigravity-oauth-token")))
        self.assertEqual(json.loads(self.acct(1)["files"][".gemini/antigravity-cli/antigravity-oauth-token"])["token"],
                         live["token"], "复查时刷新过的令牌也要收进池")
        self.turns(0)
        msg, tw = self.round(tw)
        self.assert_switched(msg)
        self.assertTrue(tw.settled)

    def test_unexpected_error_while_asking_counts_as_no_answer(self):
        """看回合这一步自己出了意外：不能因此不换，也不能丢掉原号复查的结果。"""
        for at in (1, 2):                            # 第一眼出错 / 第二眼出错
            with self.subTest(at):
                self.setUp()
                self.turns(0)
                calls = []
                real = S.server_turns

                def boom(*a, **kw):
                    calls.append(1)
                    if len(calls) == at:
                        raise RuntimeError("boom")
                    return real(*a, **kw)

                with mock.patch.object(S, "server_turns", boom), self.recheck_sees(0.042):
                    msg, tw = self.round()
                self.assert_switched(msg)
                self.assertEqual(len(calls), 2)
                self.assertEqual(self.acct(1)["usage"]["buckets"]["gemini-5h"]["remaining"], 0.042)
                self.assertFalse(tw.off)

    def test_waiting_message_is_identical_round_after_round(self):
        self.turns(2)
        now = [1000.0]
        with mock.patch.object(S, "_tick", lambda: now[0]):
            m1, tw = self.round()
            now[0] += 137
            m2, _ = self.round(tw)
            now[0] += 200
            m3, _ = self.round(tw)
        self.assertEqual(m1, m2)
        self.assertEqual(m2, m3)
        self.assertEqual(tw.since, 1000.0, "同一回等待：起点不动")
        self.assertNotIn("%", m1, "等待的那句话里不放会变的数字（额度）")

    def test_deadline_text_is_start_plus_turn_wait_and_follows_a_config_change(self):
        self.turns(2)
        now = [1000.0]
        start = S.now_utc()
        with mock.patch.object(S, "_tick", lambda: now[0]), mock.patch.object(S, "now_utc", lambda: start):
            m1, tw = self.round(turn_wait=600)
            self.assertIn(S._bj(start + S.dt.timedelta(seconds=600), "%H:%M:%S"), m1)
            now[0] += 100
            later = start + S.dt.timedelta(seconds=100)
            with mock.patch.object(S, "now_utc", lambda: later):
                m2, _ = self.round(tw, turn_wait=300)     # 中途把上限改成 300：按「起点 + 300」重算
            self.assertIn(S._bj(start + S.dt.timedelta(seconds=300), "%H:%M:%S"), m2)
            self.assertEqual(tw.cap, 300)
            self.assertEqual(tw.since, 1000.0)

    CAP_NOTE = "等界面里的回合已到上限（600 秒），不再等"

    def test_after_the_cap_it_switches_without_asking_again(self):
        self.turns(2)
        now = [1000.0]
        with mock.patch.object(S, "_tick", lambda: now[0]):
            _, tw = self.round()
            now[0] += 599.9
            self.assert_waiting(*self.round(tw))
            now[0] += 0.1                            # 正好等满 600 秒
            self.clear_calls()
            msg, _ = self.round(tw)
        self.assert_switched(msg)
        self.assertEqual(msg.count(self.CAP_NOTE), 1)
        self.assertEqual(self.server_calls(), 0, "到上限了就直接换：不能因为再问一次又多拖")
        self.assertTrue(tw.settled)

    def test_after_the_cap_there_is_a_stretch_without_waiting_then_a_fresh_wait(self):
        """等满一回之后的一段时间（不短于 turn_wait，也不短于 interval）不再等；过了才允许重新等。全按时间算。"""
        self.turns(2)
        now = [1000.0]
        real = S.do_switch
        with mock.patch.object(S, "_tick", lambda: now[0]):
            _, tw = self.round()
            with mock.patch.object(S, "do_switch", side_effect=S.Aborted("换号前复查没查成（模拟），这轮不换")):
                now[0] = 1600.0
                m1, _ = self.round(tw)               # 等满放行，但这一轮没换成
                self.assertIn(self.CAP_NOTE, m1)
                now[0] = 2199.9
                self.clear_calls()
                m2, _ = self.round(tw)               # 还在「不等」的那段时间里：不问、直接去换
                self.assertNotIn(WAIT_MARK, m2)
                self.assertNotIn(self.CAP_NOTE, m2, "那句话一回只说一次")
                self.assertEqual(self.server_calls(), 0)
            self.assertEqual((tw.since, tw.released_at), (1000.0, 1600.0))
            now[0] = 2200.0                          # 第一次放行 + max(600, interval=300)：可以重新等了
            msg, _ = self.round(tw)
        self.assert_waiting(msg, tw)
        self.assertEqual(tw.since, 2200.0)
        self.assertFalse(tw.noted)
        self.assertIsNone(tw.released_at)
        del real

    def test_no_fresh_wait_before_a_real_release_however_much_time_passed(self):
        """等满以后一直没有哪一轮走到「放行」（比如那段时间根本没有候选）：时间过去再久，下一次也是先放行，不是重新等。"""
        self.turns(2)
        now = [1000.0]
        with mock.patch.object(S, "_tick", lambda: now[0]):
            _, tw = self.round()
            self.assertIsNone(tw.released_at)
            now[0] = 1000.0 + 10 ** 6                # 远远超过「上限 + 不等的那段时间」
            self.clear_calls()
            with mock.patch.object(S, "do_switch", side_effect=S.Aborted("没成（模拟）")):
                msg, _ = self.round(tw)
            self.assertNotIn(WAIT_MARK, msg)
            self.assertEqual(self.server_calls(), 0)
            self.assertEqual(tw.released_at, now[0])
            self.assertEqual(tw.since, 1000.0)
            now[0] += 599.9                          # 放行之后的这段时间里照样不等
            msg, _ = self.round(tw)
            self.assert_switched(msg)

    def test_release_only_counts_once_a_candidate_really_reaches_the_switch(self):
        """等满放行的那一轮，候选当场补查发现不全、根本没走到动手：这不算放行过。之后时间过去再久，
        候选好了的那一轮也必须先动手换，不能重新等。"""
        self.turns(2)
        now = [1000.0]
        with mock.patch.object(S, "_tick", lambda: now[0]):
            _, tw = self.round(others_ttl=10 ** 6)
            now[0] = 1600.0
            self.turns(2, per_email={A: {"omit_buckets": ["gemini-weekly"]}})
            self.backdate(0, at=self.ago(S.RECHECK_AGE + 60))    # 缓存说够，但要当场补查；补查出来不全
            msg, _ = self.round(tw, others_ttl=10 ** 6)
            self.assertIn(self.CAP_NOTE, msg)
            self.assertIn("想换号但都没换成", msg)
            self.assertIsNone(tw.released_at, "没有候选走到动手那一步：不算放行过")
            now[0] = 1600.0 + 10 ** 6
            self.turns(2)
            self.backdate(0)                                     # 候选恢复了
            self.clear_calls()
            msg, _ = self.round(tw, others_ttl=10 ** 6)
        self.assert_switched(msg)
        self.assertEqual(self.server_calls(), 0)

    def test_a_switch_attempt_before_the_cap_is_not_a_release(self):
        """还没等满时就动过一次手（回合刚停、去换但没换成），不能拿来当「等满后已经放行过」。"""
        self.turns(0)
        now = [1000.0]
        with mock.patch.object(S, "_tick", lambda: now[0]), \
                mock.patch.object(S, "do_switch", side_effect=S.Aborted("没成（模拟）")):
            self.turns(2)
            _, tw = self.round()                     # 1000：开始等
            now[0] = 1100.0
            self.turns(0)
            m, _ = self.round(tw)                    # 1100：回合停了，去换，没换成（这时还没等满）
            self.assertIn("没成（模拟）", m)
            self.assertIsNone(tw.released_at)
            self.turns(2)
            now[0] = 1600.0
            m, _ = self.round(tw)                    # 1600：等满，放行（又没换成）
            self.assertIn(self.CAP_NOTE, m)
            self.assertEqual(tw.released_at, 1600.0)
            now[0] = 1700.0
            m, _ = self.round(tw)                    # 1700：放行才过去 100 秒，不能重新等
            self.assertNotIn(WAIT_MARK, m)

    def test_release_is_not_taken_back_later_in_the_same_round(self):
        """第一眼因为等满放行了；候选补查、原号复查很慢，到动手前那一眼时又过去了很久——不能在同一轮里改口去等。"""
        self.turns(2)
        now = [1000.0]
        real = S.query_usage
        n = []

        def slow(h=None):
            if h is None:
                n.append(1)
                if len(n) == 2:                      # 换号前那次原号复查：假装它花了一千秒
                    now[0] += 1000
            return real(h)

        with mock.patch.object(S, "_tick", lambda: now[0]):
            _, tw = self.round()
            now[0] = 1600.0
            n.clear()
            self.clear_calls()
            with mock.patch.object(S, "query_usage", slow):
                msg, _ = self.round(tw)
        self.assertGreaterEqual(len(n), 2)
        self.assertNotIn(WAIT_MARK, msg)
        self.assert_switched(msg)
        self.assertEqual(self.server_calls(), 0)
        self.assertEqual(msg.count(self.CAP_NOTE), 1)

    def test_stretch_without_waiting_is_at_least_one_interval(self):
        """turn_wait 很短（30 秒）时，放行以后不等的那段时间按 interval（300 秒）算，保证里面至少有一轮正常的检查。"""
        self.turns(2)
        now = [1000.0]
        with mock.patch.object(S, "_tick", lambda: now[0]), \
                mock.patch.object(S, "do_switch", side_effect=S.Aborted("没成（模拟）")):
            _, tw = self.round(turn_wait=30, interval=300)
            now[0] = 1030.0                          # 等满：放行（这里让它没换成）
            m, _ = self.round(tw, turn_wait=30, interval=300)
            self.assertNotIn(WAIT_MARK, m)
            self.assertEqual(tw.released_at, 1030.0)
            now[0] = 1329.9                          # 放行 + max(30, 300) 之前：不等
            m, _ = self.round(tw, turn_wait=30, interval=300)
            self.assertNotIn(WAIT_MARK, m)
            now[0] = 1330.0
            m, _ = self.round(tw, turn_wait=30, interval=300)
            self.assertIn(WAIT_MARK, m)

    def test_probe_timeout_never_exceeds_what_is_left_of_the_wait(self):
        self.turns(2)
        now = [1000.0]
        seen = []
        real = S.server_turns

        def spy(timeout=None):
            seen.append(timeout)
            return real(timeout)

        with mock.patch.object(S, "_tick", lambda: now[0]), mock.patch.object(S, "server_turns", spy):
            _, tw = self.round()
            now[0] = 1597.0                          # 离上限还有 3 秒
            self.assert_waiting(*self.round(tw))
        self.assertEqual(seen, [S.TURN_STATUS_TIMEOUT, 3.0])

    def test_a_different_active_account_starts_a_fresh_wait(self):
        self.turns(2)
        tw = S._TurnWait()
        tw.email, tw.since, tw.cap, tw.until = "someone@else.com", S._tick() - 10 ** 6, 600, "北京时间 00:00:00"
        msg, tw = self.round(tw)
        self.assert_waiting(msg, tw)                 # 那是别的号留下的起点：不能拿来当「已经等满了」
        self.assertEqual(tw.email, B)
        self.assertLess(S._tick() - tw.since, 60)
        self.assertNotIn("00:00:00", msg)

    def test_pause_arriving_right_before_the_look(self):
        self.turns(2)
        fired = []
        real = S.server_turns

        def ask(*a, **kw):                           # 正要去问回合的那一刻，暂停先到
            if not fired:
                fired.append(1)
                self.assertEqual(self.call("pause")[0], 0)
            return real(*a, **kw)

        with mock.patch.object(S, "server_turns", ask):
            msg, tw = self.round()
        self.assertTrue(fired, "没走到看回合那一步")
        self.assertIn("暂停", msg)
        self.assertEqual(self.server_calls(), 0, "已经暂停了：不该再起 agy")
        self.assertEqual(self.live_email(), B)
        self.assertFalse(tw.pending)

    def test_if_the_question_itself_changes_the_login_files_it_stops_asking(self):
        self.turns(0, server_status_touch_login=True)
        msg, tw = self.round()
        self.assertIn("登录文件变了，这轮不换", msg)
        self.assertTrue(tw.off)
        self.assertEqual(self.live_email(), B)
        self.assertFalse(os.path.exists(S.journal_path()))
        self.clear_calls()
        msg, _ = self.round(tw)                      # 下一轮：不再问，照常换
        self.assert_switched(msg)
        self.assertEqual(self.server_calls(), 0)

    def test_one_time_clock_exception_for_a_candidate_is_not_spent_on_waiting(self):
        """候选的「被拒时间」在未来（系统时间回调过）时，本轮查成功只破例放行一次；这一轮不能拿去等回合。"""
        def fn(pool):
            a = pool["accounts"][0]
            a["live_rejects"] = S.LIVE_REJECT_LIMIT
            a["live_rejected_at"] = (S.now_utc() + S.dt.timedelta(days=1)).isoformat()
        self.edit_pool(fn)
        self.turns(5)
        msg, _ = self.round()
        self.assert_switched(msg)
        self.assertEqual(self.server_calls(), 0)

    def test_only_enough_quota_or_a_done_switch_settles_a_wait(self):
        """明确了结只有两种：当前号查出来够用（包括换号前复查发现它恢复了），或者换成了。"""
        self.low(current=0.5)
        msg, tw = self.round()
        self.assertIn("够用", msg)
        self.assertTrue(tw.settled)

        self.setUp()
        with self.recheck_sees(0.75):                # 换号前复查：原号自己恢复了
            msg, tw = self.round()
        self.assertIn("已经恢复到 75%，不换了", msg)
        self.assertTrue(tw.settled)

        self.setUp()
        msg, tw = self.round()
        self.assert_switched(msg)
        self.assertTrue(tw.settled)

    def test_every_other_outcome_leaves_the_clock_alone(self):
        """没处可换、没查成、换了又被拒、池里只剩一个号……都不在这里分辨：起点留着，全按时间算。"""
        def unsettled(msg, tw, *words):
            for w in words:
                self.assertIn(w, msg)
            self.assertFalse(tw.settled, msg)
            self.assertFalse(tw.pending, msg)

        self.low(other=0.02)                         # 没处可换（重查候选，确认不够）
        self.backdate(0)
        unsettled(*self.round(), "等恢复")

        self.setUp()                                 # 候选这次隔离查询失败
        self.backdate(0)
        self.turns(0, per_email={A: {"usage_stdout": "boom", "usage_exit_code": 1}})
        unsettled(*self.round(), "等恢复", f"查 {A} 失败")

        self.setUp()                                 # 候选的额度数字不全（查询本身成功）
        self.backdate(0)
        self.turns(0, per_email={A: {"omit_buckets": ["gemini-weekly"]}})
        unsettled(*self.round(), "等恢复")

        self.setUp()                                 # 缓存说够，当场重查确认不够换了
        self.low(other=0.02)
        self.backdate(0, at=self.ago(S.RECHECK_AGE + 60))
        unsettled(*self.round(others_ttl=10 ** 6), "当场再查，已经不够换了", "想换号但都没换成")

        self.setUp()                                 # 缓存说够（刚查过），换过去才发现只剩 2%：被拒、撤回
        self.low(other=0.02)
        msg, tw = self.round()
        unsettled(msg, tw, "想换号但都没换成")
        self.assertEqual(self.live_email(), B)

        self.setUp()                                 # 池里只剩当前号
        self.assertEqual(self.call("rm", "-y", A)[0], 0)
        unsettled(*self.round(), "没处可换")

        self.setUp()                                 # 当前号查不成
        self.turns(0, usage_stdout="boom", usage_exit_code=1)
        unsettled(*self.round(), "这轮不动")

        self.setUp()                                 # 换号前复查原号没查成
        real = S.query_usage
        n = []

        def flaky(h=None):
            if h is None:
                n.append(1)
                if len(n) == 2:
                    return S.Q(None, "超时（模拟）", "other")
            return real(h)

        with mock.patch.object(S, "query_usage", flaky):
            unsettled(*self.round(), "没查成")

        self.setUp()                                 # 在等：当然也没了结
        self.turns(2)
        msg, tw = self.round()
        self.assert_waiting(msg, tw)


class PauseHelperTest(TwBase):
    """_turn_pause()：常驻循环一轮之后的「短睡、早醒」。用假钟。"""

    def setUp(self):
        super().setUp()
        self.now = 1000.0
        self.naps = []
        self.answers = []                            # 每次问回合数依次给什么；用完一直给最后一个
        self.asked = []
        self.timeouts = []
        self.hook = lambda: None
        for name, fn in (("_tick", lambda: self.now), ("_nap", self.nap), ("server_turns", self.answer)):
            p = mock.patch.object(S, name, fn)
            p.start()
            self.addCleanup(p.stop)

    def nap(self, sec):
        fuse(0 < sec <= S.TURN_POLL, f"一拍睡了 {sec} 秒")
        self.naps.append(sec)
        fuse(len(self.naps) < 500, "等待循环停不下来")
        self.now += sec
        self.hook()

    def answer(self, timeout=None):
        gate = S._before_auto_spawn.get()            # 真的 server_turns 起子进程前会过这个关口
        with gate() if gate else contextlib.nullcontext():
            pass
        self.asked.append(self.now)
        self.timeouts.append(timeout)
        v = self.answers[min(len(self.asked) - 1, len(self.answers) - 1)]
        if isinstance(v, BaseException):
            raise v
        return v

    def waiting(self, since=None, cap=600):
        tw = S._TurnWait()
        tw.email, tw.since, tw.cap, tw.pending = B, self.now if since is None else since, cap, True
        return tw

    def test_not_pending_returns_false_without_sleeping(self):
        tw = S._TurnWait()
        self.assertFalse(S._turn_pause(tw, 600, 300))
        self.assertEqual((self.naps, self.asked), ([], []))

    def test_turn_ends_wakes_within_one_beat(self):
        self.answers = [2, 2, 0]
        tw = self.waiting()
        self.assertTrue(S._turn_pause(tw, 600, 300))
        self.assertEqual(self.naps, [5, 5, 5])
        self.assertEqual(self.asked, [1005.0, 1010.0, 1015.0])   # 先睡再问
        self.assertTrue(tw.early)

    def test_none_also_wakes(self):
        self.answers = [None]
        self.assertTrue(S._turn_pause(self.waiting(), 600, 300))
        self.assertEqual(self.naps, [5])

    def test_never_ending_turn_is_capped_at_one_round(self):
        self.answers = [3]
        tw = self.waiting()
        self.assertTrue(S._turn_pause(tw, 600, 300))
        self.assertEqual(sum(self.naps), S.TURN_ROUND)           # 最多 60 秒就回去照常跑一轮
        self.assertFalse(tw.early)
        self.assertEqual(len(self.asked), S.TURN_ROUND // S.TURN_POLL - 1)   # 最后一拍到点，不再问

    def test_round_cap_follows_a_shorter_interval(self):
        self.answers = [3]
        self.assertTrue(S._turn_pause(self.waiting(), 600, 20))
        self.assertEqual(sum(self.naps), 20)

    def test_deadline_cuts_the_wait_short(self):
        self.answers = [3]
        tw = self.waiting(since=self.now - 588)      # 离上限只剩 12 秒
        self.assertTrue(S._turn_pause(tw, 600, 300))
        self.assertEqual(self.naps, [5, 5, 2])
        self.assertEqual(self.now, 1012.0)

    def test_already_past_the_deadline_returns_at_once(self):
        tw = self.waiting(since=self.now - 600)
        self.assertTrue(S._turn_pause(tw, 600, 300))   # 立刻跑下一轮，由那一轮去换
        self.assertEqual((self.naps, self.asked), ([], []))

    def test_pause_stops_asking(self):
        self.answers = [3]
        self.hook = lambda: self.now >= 1010 and not os.path.exists(S.pause_path()) and self.call("pause")
        tw = self.waiting()
        self.assertTrue(S._turn_pause(tw, 600, 300))
        self.assertEqual(self.naps, [5, 5])
        self.assertEqual(self.asked, [1005.0], "暂停以后不该再起 agy")

    def test_error_while_asking_stops_waiting_for_good_and_redecides_at_once(self):
        self.answers = [3, RuntimeError("x")]
        tw = self.waiting()
        out = io.StringIO()
        with contextlib.redirect_stdout(out):
            self.assertTrue(S._turn_pause(tw, 600, 300))   # 马上回去重新决定，不拖到下一个 interval
        self.assertTrue(tw.off, "出过意外：这次运行不再等回合")
        self.assertIn("这次运行不再等回合", out.getvalue())
        self.assertEqual(self.now, 1010.0)

    def test_status_query_never_outlasts_the_wait(self):
        self.answers = [3]
        tw = self.waiting(since=self.now - 588)      # 离上限只剩 12 秒
        self.assertTrue(S._turn_pause(tw, 600, 300))
        self.assertEqual(self.timeouts, [7.0, 2.0])  # 第 5 秒问时还剩 7 秒，第 10 秒问时还剩 2 秒
        self.asked.clear()
        self.timeouts.clear()
        self.assertTrue(S._turn_pause(self.waiting(), 600, 300))
        self.assertEqual(self.timeouts[0], S.TURN_STATUS_TIMEOUT)       # 时间宽裕时用平常的上限
        self.assertEqual(self.timeouts[-1], 5.0)                        # 这一段快结束时，只给剩下的时间

    def test_pause_squeezing_in_right_before_the_query_is_still_honoured(self):
        """暂停正好落在「看过暂停」和「起 agy」之间：关口要拦住，不能再起一次 agy。"""
        self.answers = [3]
        real_gate = S._poll_gate

        @contextlib.contextmanager
        def gate():
            if self.now >= 1010 and not os.path.exists(S.pause_path()):
                self.call("pause")                   # 就在过关口之前的那一刻暂停
            with real_gate():
                yield

        tw = self.waiting()
        with mock.patch.object(S, "_poll_gate", gate):
            self.assertTrue(S._turn_pause(tw, 600, 300))
        self.assertEqual(self.asked, [1005.0])

    def test_being_stopped_is_not_swallowed(self):
        self.answers = [SystemExit(0)]
        with self.assertRaises(SystemExit):
            S._turn_pause(self.waiting(), 600, 300)

    def test_rearm_after_an_early_wake_that_led_nowhere(self):
        self.answers = [0]
        tw = self.waiting()
        self.assertTrue(S._turn_pause(tw, 600, 300))    # 回合停了 → 提前醒
        self.assertEqual(self.now, 1005.0)
        tw.pending = True                               # 结果那一轮又看到回合在跑
        self.asked.clear()
        self.naps.clear()
        self.assertTrue(S._turn_pause(tw, 600, 300))
        self.assertEqual(self.asked, [1035.0], "至少隔 TURN_REARM 秒才再提前醒")
        self.assertEqual(sum(self.naps), S.TURN_REARM)
        tw.pending = True
        tw.early = False                                # 这次不是提前醒的（比如到了一轮的上限）：不用再防抖
        self.asked.clear()
        self.assertTrue(S._turn_pause(tw, 600, 300))
        self.assertEqual(self.asked[0], self.now)
        self.assertIsNone(None if tw.early else tw.rearm_at)

    def test_what_ends_a_wait_and_what_keeps_it(self):
        def after(settled=False, pending=False, cap=600, paused=False):
            tw = self.waiting()
            tw.pending, tw.settled = pending, settled
            if paused:
                self.call("pause")
            try:
                self.assertFalse(S._turn_pause(tw, cap, 300))
            finally:
                if paused:
                    self.call("resume")
            return tw.since

        self.assertIsNone(after(settled=True))                 # 够用 / 没处可换 / 换成了
        self.assertIsNone(after(cap=0))                        # turn_wait 明确改成了 0
        self.assertIsNotNone(after(cap=None))                  # 这一轮配置没读成：不知道，不等于关掉
        self.assertIsNone(after(paused=True))                  # 暂停了
        self.assertIsNotNone(after())                          # 这一轮没判断成（查不到、现场变了…）：起点留着
        self.assertEqual((self.naps, self.asked), ([], []))

    def test_pending_with_the_feature_off_does_not_wait(self):
        tw = self.waiting()                                    # 防御：按理不会出现「关了还在等」
        self.assertFalse(S._turn_pause(tw, 0, 300))
        self.assertIsNone(tw.since)
        self.assertEqual((self.naps, self.asked), ([], []))


class ResidentLoopTest(TwBase):
    """整个常驻循环（S.main(['auto'])），假钟 + 假睡；真的起假 agy。"""

    def setUp(self):
        super().setUp()
        self.write_config(min_dwell=0)
        old = signal.getsignal(signal.SIGTERM)
        self.addCleanup(signal.signal, signal.SIGTERM, old)   # cmd_auto 会换掉 SIGTERM 的处理
        self.now = 1000.0
        self.naps = 0
        self.rounds = []                                      # 每一轮开始时的假钟读数
        self.hook = lambda: None
        self.stop_after = 1                                   # 第几次「睡 interval」时打断循环
        self.sleeps = 0
        self.tw = None
        real_cycle, real_tw = S.auto_cycle, S._TurnWait

        def cycle(cfg):
            self.rounds.append(self.now)
            fuse(len(self.rounds) < 60, "轮数失控")
            return real_cycle(cfg)

        def make():
            self.tw = real_tw()
            return self.tw

        def nap(sec):
            fuse(sec > 0, f"一拍睡了 {sec} 秒")
            self.naps += 1
            fuse(self.naps < 400, "等待循环停不下来")
            self.now += sec
            fuse(self.now < 1000 + 600 + 2 * S.TURN_ROUND + 2 * 300, "早该换了")
            self.hook()

        real_sleep = time.sleep

        def sleep(sec):                                       # 「睡 interval」= 这一回合结束；别处零点几秒的照常
            if sec >= 60:
                self.sleeps += 1
                self.now += sec
                self.hook()
                if self.sleeps >= self.stop_after:
                    raise _StopLoop
                return
            real_sleep(sec)

        for target, name, fn in ((S, "auto_cycle", cycle), (S, "_TurnWait", make), (S, "_nap", nap),
                                 (S, "_tick", lambda: self.now), (S.time, "sleep", sleep)):
            p = mock.patch.object(target, name, fn)
            p.start()
            self.addCleanup(p.stop)

    def run_loop(self):
        out = io.StringIO()
        with contextlib.redirect_stdout(out), self.assertRaises(_StopLoop):
            S.main(["auto"])
        self.assertIsNone(S._turn_wait.get(), "常驻循环的记号不能漏到外面")
        return [ln.split("] ", 1)[1] for ln in out.getvalue().splitlines() if "] " in ln]

    def test_waits_for_the_turn_then_switches(self):
        self.turns(2)
        self.hook = lambda: self.now >= 1012 and self.turns(0)
        lines = self.run_loop()
        self.assertEqual(self.live_email(), A)
        self.assertEqual(self.rounds, [1000.0, 1015.0])       # 回合在第 12 秒结束，下一拍（第 15 秒）就换
        waits = [ln for ln in lines if WAIT_MARK in ln]
        self.assertEqual(len(waits), 1)
        self.assertEqual(sum(f"已切换到 #1 {A}" in ln for ln in lines), 1)
        self.assertIsNone(self.tw.since)
        self.assertEqual(self.sleeps, 1, "换成以后照旧睡 interval")

    def test_endless_turn_is_interrupted_only_after_the_cap(self):
        self.turns(2)
        lines = self.run_loop()
        self.assertEqual(self.live_email(), A)
        self.assertEqual(self.rounds, [1000.0 + 60 * k for k in range(11)])   # 每分钟照常跑一轮，第 600 秒那轮换
        self.assertEqual(sum(WAIT_MARK in ln for ln in lines), 1, "同一回等待只记一行日志")
        last = [ln for ln in lines if f"已切换到 #1 {A}" in ln]
        self.assertEqual(len(last), 1)
        self.assertIn("等界面里的回合已到上限（600 秒），不再等", last[0])

    def test_shorter_cap_from_config(self):
        self.write_config(min_dwell=0, turn_wait=90)
        self.turns(2)
        self.run_loop()
        self.assertEqual(self.live_email(), A)
        self.assertEqual(self.rounds, [1000.0, 1060.0, 1090.0])

    def test_turn_wait_zero_in_config_never_asks(self):
        self.write_config(min_dwell=0, turn_wait=0)
        self.turns(5)
        self.run_loop()
        self.assertEqual(self.live_email(), A)
        self.assertEqual(self.rounds, [1000.0])
        self.assertEqual(self.server_calls(), 0)

    def test_config_change_takes_effect_within_a_round(self):
        self.turns(2)
        self.hook = lambda: self.now >= 1020 and self.write_config(min_dwell=0, turn_wait=0)
        self.run_loop()
        self.assertEqual(self.live_email(), A)
        self.assertEqual(self.rounds, [1000.0, 1060.0], "改成不等以后，下一轮（最多一分钟后）就换")

    def test_pause_during_the_wait(self):
        self.turns(2)
        self.hook = lambda: self.now >= 1010 and not os.path.exists(S.pause_path()) and self.call("pause")
        self.clear_calls()
        lines = self.run_loop()
        self.assertEqual(self.live_email(), B)
        self.assertEqual(self.rounds, [1000.0, 1010.0])
        self.assertIn("暂停", lines[-1])
        self.assertEqual(self.server_calls(), 2, "第一轮看一次、暂停前轮询问一次；暂停之后不再起 agy")
        self.assertIsNone(self.tw.since, "暂停 = 这一回等待结束；恢复以后重新给足时间")

    def test_quota_recovering_during_the_wait_ends_it_without_switching(self):
        self.turns(2)
        self.hook = lambda: self.now >= 1030 and self.low(current=0.8)
        lines = self.run_loop()
        self.assertEqual(self.live_email(), B)
        self.assertEqual(self.rounds, [1000.0, 1060.0])
        self.assertIn("够用", lines[-1])
        self.assertIsNone(self.tw.since)

    def test_hitting_the_floor_during_the_wait_switches_at_the_next_round(self):
        self.turns(2)
        self.hook = lambda: self.now >= 1030 and self.low(current=0.005)
        self.run_loop()
        self.assertEqual(self.live_email(), A)
        self.assertEqual(self.rounds, [1000.0, 1060.0], "见底了：回合也跑不下去，不再等")

    def test_turn_that_stops_and_starts_again_does_not_cause_a_query_storm(self):
        """轮里看到有回合、轮询里看到没有（两个回合之间的空隙）：提前跑的轮次至少隔 30 秒，到上限照常换。"""
        state = {"in_round": False}
        real_cycle = S.auto_cycle

        def cycle(cfg):
            state["in_round"] = True
            try:
                return real_cycle(cfg)
            finally:
                state["in_round"] = False

        with mock.patch.object(S, "auto_cycle", cycle), \
                mock.patch.object(S, "server_turns", lambda *a: 2 if state["in_round"] and self.now < 1600 else 0):
            self.run_loop()
        self.assertEqual(self.live_email(), A)
        gaps = [b - a for a, b in zip(self.rounds, self.rounds[1:])]
        self.assertEqual(gaps[0], 5)                          # 第一次提前醒不受限
        self.assertTrue(all(g >= S.TURN_REARM for g in gaps[1:-1]), gaps)
        self.assertLessEqual(len(self.rounds), 600 // S.TURN_REARM + 3)
        self.assertEqual(self.rounds[-1], 1600.0)

    def test_failed_round_after_the_cap_does_not_get_a_fresh_wait(self):
        """等满上限后放行的那一轮没换成（这里让换号前的复查失败一次）：下一轮不再从头等。"""
        self.turns(2)
        self.stop_after = 2
        real = S.do_switch
        failed = []

        def flaky(*a, **kw):
            if not failed:
                failed.append(self.now)
                raise S.Aborted("换号前复查没查成（模拟），这轮不换")
            return real(*a, **kw)

        with mock.patch.object(S, "do_switch", flaky):
            lines = self.run_loop()
        self.assertEqual(failed, [1600.0])
        self.assertEqual(self.live_email(), A)
        self.assertEqual(self.rounds[-2:], [1600.0, 1900.0])  # 失败那轮之后照旧睡 interval，下一轮直接换
        self.assertEqual(sum(WAIT_MARK in ln for ln in lines), 1)

    def test_candidate_that_keeps_flickering_cannot_restart_the_clock(self):
        """回合一直在跑，候选的查询时好时坏（某一轮缺了一项额度，下一轮又好了）：上限照样从第一次等起算，
        不会因为中间有一轮「没处可换」就重新给足时间。"""
        self.write_config(min_dwell=0, turn_wait=90, interval=60)
        self.turns(2)
        self.stop_after = 2                                   # 第 60 秒那轮之后睡一次，换成之后再睡一次
        phase = []

        def hook():
            want = "bad" if 1030 <= self.now < 1090 else "good"
            if phase[-1:] != [want]:
                phase.append(want)
                self.turns(2, **({"per_email": {A: {"omit_buckets": ["gemini-weekly"]}}} if want == "bad" else {}))
                self.backdate(0)                              # 候选的缓存算过期：下一轮会重查它

        self.hook = hook
        lines = self.run_loop()
        self.assertEqual(self.live_email(), A, lines)
        self.assertEqual(self.rounds, [1000.0, 1060.0, 1120.0], "等满 90 秒以后的第一轮就该换，不能重新等")
        self.assertTrue(any("等恢复" in ln for ln in lines), "第 60 秒那一轮应该查到候选不全")
        self.assertIn("等界面里的回合已到上限（90 秒），不再等", lines[-1])
        self.assertIn(f"已切换到 #1 {A}", lines[-1])
        self.assertEqual(sum(WAIT_MARK in ln for ln in lines), 1)

    def test_slow_queries_cannot_turn_one_wait_into_waiting_forever(self):
        """每次查额度都很慢（假钟里一次 31 秒），界面一直忙：等满一回之后必须真的去换，不能因为
        「一轮查下来时间又过去了」就一再重新等。"""
        self.write_config(min_dwell=0, turn_wait=60, interval=60, others_ttl=30)
        self.turns(2)
        self.stop_after = 4
        real = S.query_usage
        switches = []
        real_switch = S.do_switch

        def slow(h=None):
            self.now += 31
            return real(h)

        def spy(*a, **kw):
            switches.append(self.now)
            return real_switch(*a, **kw)

        with mock.patch.object(S, "query_usage", slow), mock.patch.object(S, "do_switch", spy):
            lines = self.run_loop()
        self.assertEqual(self.live_email(), A, lines)
        self.assertEqual(len(switches), 1, "等满以后的第一轮就该动手，而且一次换成")
        self.assertLess(switches[0], 1000 + 60 + 2 * 60 + 4 * 31)
        self.assertFalse(any(WAIT_MARK in ln and "已到上限" in ln for ln in lines), "同一行里不能又说不等又说等")

    def test_wait_release_quiet_stretch_then_it_may_wait_again(self):
        """换号一直换不成（这里让它每次都在动手前中止）、界面一直忙：等满 → 放行 → 一段时间不等 → 才又等。
        每等满一回，中间一定有不等就动手的轮次。"""
        self.write_config(min_dwell=0, turn_wait=60, interval=60)
        self.turns(2)
        self.stop_after = 4
        tries = []

        def never(*a, **kw):
            tries.append(self.now)
            raise S.Aborted("换号前复查没查成（模拟），这轮不换")

        with mock.patch.object(S, "do_switch", never):
            lines = self.run_loop()
        self.assertEqual(self.live_email(), B)
        waits = [i for i, ln in enumerate(lines) if WAIT_MARK in ln]
        self.assertGreaterEqual(len(waits), 2, lines)
        between = lines[waits[0] + 1:waits[1]]
        self.assertTrue(any("没查成（模拟）" in ln for ln in between), "两回等待之间必须有不等就动手的轮次")
        self.assertEqual(tries[:2], [1060.0, 1180.0])         # 每一回等满的那一刻都真的去换了一次
        self.assertEqual(self.rounds[:4], [1000.0, 1060.0, 1120.0, 1180.0])   # 等 → 放行 → 静默期满才又等 → 放行

    def test_error_in_the_wait_does_not_kill_the_loop_or_delay_the_switch(self):
        self.turns(2)
        real = S.server_turns
        calls = []

        def broken(*a, **kw):
            calls.append(self.now)
            if len(calls) == 2:                               # 第一轮里那一眼正常；轮询里第一次问就出错
                raise RuntimeError("boom")
            return real(*a, **kw)

        with mock.patch.object(S, "server_turns", broken):
            lines = self.run_loop()
        self.assertEqual(self.rounds, [1000.0, 1005.0])       # 出错 = 不等了，马上重新决定并换；进程没退出
        self.assertEqual(self.live_email(), A)
        self.assertEqual(sum("这次运行不再等回合" in ln for ln in lines), 1)
        self.assertEqual(len(calls), 2, "停用以后不再问")

    def test_config_that_cannot_be_read_for_a_while_keeps_the_same_wait(self):
        self.turns(2)
        self.hook = lambda: self.now >= 1020 and self.write_config(min_dwell=0, threshold="坏的")
        lines = self.run_loop()
        self.assertIn("配置有问题", lines[-1])
        self.assertEqual(self.live_email(), B)
        self.assertEqual(self.tw.since, 1000.0, "配置一时读不成，不等于把等待关掉：起点留着")

    def marker_after(self, exc):
        seen = []

        def cycle(cfg):
            seen.append(S._turn_wait.get())
            raise exc

        with mock.patch.object(S, "auto_cycle", cycle), contextlib.redirect_stdout(io.StringIO()), \
                contextlib.redirect_stderr(io.StringIO()), self.assertRaises(type(exc)):
            S.cmd_auto(mock.Mock(once=False))
        self.assertEqual(len(seen), 1, "这一轮根本没跑起来")
        self.assertIsNotNone(seen[0], "常驻循环的这一轮里应该看得到记号")
        self.assertIsNone(S._turn_wait.get(), "出了这一轮就要收回")

    def test_marker_is_withdrawn_when_the_loop_is_stopped(self):
        self.marker_after(SystemExit(0))

    def test_marker_is_withdrawn_when_the_loop_is_interrupted(self):
        self.marker_after(KeyboardInterrupt())


class RealProcessTest(TwBase):
    """起一个真的常驻进程（假 agy）：等回合的时候被停掉，要马上干净退出。"""

    def test_sigterm_while_waiting(self):
        self.turns(2)
        self.write_config(min_dwell=0)
        log = self.path("auto.out")
        with open(log, "wb") as f:
            proc = subprocess.Popen([sys.executable, AGYSWAP, "auto"], env=self.env, stdout=f, stderr=subprocess.STDOUT)
        try:
            deadline = time.monotonic() + 30
            while WAIT_MARK not in open(log, encoding="utf-8").read():
                self.assertLess(time.monotonic(), deadline, open(log, encoding="utf-8").read())
                self.assertIsNone(proc.poll())
                time.sleep(0.05)
            time.sleep(0.3)                                    # 这时它在等回合的短睡里
            t0 = time.monotonic()
            proc.send_signal(signal.SIGTERM)
            self.assertEqual(proc.wait(timeout=10), 0)
            self.assertLess(time.monotonic() - t0, 5)
        finally:
            if proc.poll() is None:
                proc.kill()
                proc.wait()
        self.assertEqual(self.live_email(), B)
        self.assertFalse(os.path.exists(S.journal_path()))
        self.assertNotIn("Traceback", open(log, encoding="utf-8").read())


class ConfigTest(TwBase):
    def test_default_range_and_help(self):
        self.assertEqual(S.CONFIG_DEFAULTS["turn_wait"], 600)
        self.assertEqual(S.CONFIG_RANGES["turn_wait"], (0, 3600))
        self.assertIn("turn_wait", S.CONFIG_HELP)
        rc, out, err = self.call("config")
        self.assertEqual(rc, 0, err)
        self.assertIn("turn_wait = 600", out)
        self.assertEqual(self.call("config", "turn_wait", "0")[0], 0)
        self.assertEqual(self.cfg()["turn_wait"], 0)
        self.assertEqual(self.call("config", "turn_wait", "3600")[0], 0)
        self.assertNotEqual(self.call("config", "turn_wait", "3601")[0], 0)
        self.assertNotEqual(self.call("config", "turn_wait", "-1")[0], 0)

    def test_old_config_file_without_the_key_gets_the_default(self):
        self.write_config(threshold=7)
        cfg, problems = S.load_config()
        self.assertEqual((problems, cfg["turn_wait"], cfg["threshold"]), ([], 600, 7))

    def test_status_mentions_it_only_when_on(self):
        rc, out, _ = self.call("status")
        self.assertIn("界面里有回合在跑时最多等 600 秒再换", out)
        self.write_config(turn_wait=0)
        rc, out, _ = self.call("status")
        self.assertNotIn("界面里有回合在跑", out)
        self.assertEqual(self.server_calls(), 0, "status 自己不去问后台服务")


if __name__ == "__main__":
    import unittest
    unittest.main()
