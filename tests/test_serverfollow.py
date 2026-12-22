"""共享后台服务的跟班（serverfollow.py）和 agy 启动函数（shell/agy.bash）。
除了 WithRealAgyswap 那一组拿真的 agyswap.py（配假 agy、临时 HOME），其余全用假的 agy / agyswap / systemctl。"""
import fcntl
import io
import json
import os
import stat
import subprocess
import sys
import tempfile
import unittest
from contextlib import redirect_stdout
from pathlib import Path
from unittest import mock

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT))
import serverfollow as sf  # noqa: E402
from test_agyswap import AGYSWAP, LEGACY, S, A as POOL_A  # noqa: E402
from test_r4_w2 import Lane  # noqa: E402

A, B, C = "one@example.com", "two@example.com", "three@example.com"

FAKE_AGYSWAP = """#!/bin/sh
echo "agyswap $*" >> "$FAKE/calls"
n=$(cat "$FAKE/agyswap.n" 2>/dev/null || echo 0); n=$((n + 1)); echo "$n" > "$FAKE/agyswap.n"
if [ -f "$FAKE/agyswap.out.$n" ]; then cat "$FAKE/agyswap.out.$n"; else cat "$FAKE/agyswap.out" 2>/dev/null; fi
exit "$(cat "$FAKE/agyswap.rc" 2>/dev/null || echo 0)"
"""
FAKE_AGY = """#!/bin/sh
echo "agy $*" >> "$FAKE/calls"
cat "$FAKE/status.out" 2>/dev/null
exit "$(cat "$FAKE/status.rc" 2>/dev/null || echo 0)"
"""
# 假 systemctl：unit = 当前状态，inv = 这次启动的编号。try-restart 只在 active 时动：
# 成功 → 换一个新编号，并（如果 restart.record 存在）像 ExecStartPre 那样记下账号；失败 → 状态变成 restart.fail_state。
FAKE_SYSTEMCTL = """#!/bin/sh
echo "systemctl $*" >> "$FAKE/calls"
state() { cat "$FAKE/unit" 2>/dev/null || echo inactive; }
case "$2" in
  show) echo "ActiveState=$(state)"; echo "InvocationID=$(cat "$FAKE/inv" 2>/dev/null)"
        exit "$(cat "$FAKE/show.rc" 2>/dev/null || echo 0)" ;;
  try-restart)
        [ "$(state)" = active ] || exit 0
        rc=$(cat "$FAKE/restart.rc" 2>/dev/null || echo 0)
        if [ "$rc" = 0 ]; then
          n=$(cat "$FAKE/inv.n" 2>/dev/null || echo 1); n=$((n + 1)); echo "$n" > "$FAKE/inv.n"; echo "inv$n" > "$FAKE/inv"
          if [ -f "$FAKE/restart.record" ]; then
            printf '{"invocation": "inv%s", "email": "%s"}' "$n" "$(cat "$FAKE/restart.record")" > "$FAKE/state"
          fi
        else
          cat "$FAKE/restart.fail_state" > "$FAKE/unit" 2>/dev/null
        fi
        exit "$rc" ;;
  stop) rc=$(cat "$FAKE/stop.rc" 2>/dev/null || echo 0); [ "$rc" = 0 ] && echo inactive > "$FAKE/unit"; exit "$rc" ;;
esac
exit 0
"""


def pool_json(active, state="ok", conflict=False, warnings=()):
    return json.dumps({"active": active, "state": state, "conflict": conflict, "live_email": active,
                       "warnings": list(warnings), "accounts": []}, ensure_ascii=False)


class Base(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.d = Path(self.tmp.name)
        for name, body in (("agyswap", FAKE_AGYSWAP), ("agy", FAKE_AGY), ("systemctl", FAKE_SYSTEMCTL)):
            p = self.d / name
            p.write_text(body)
            p.chmod(0o755)
        self.n_clients = 1
        self.t = 0.0
        patches = [mock.patch.dict(os.environ, {"FAKE": str(self.d), "AGY_FOLLOW_STATE": str(self.d / "state"),
                                                "AGY_FOLLOW_LOCK": str(self.d / "lock")}),
                   mock.patch.multiple(sf, AGY=str(self.d / "agy"), AGYSWAP=[str(self.d / "agyswap")],
                                       SYSTEMCTL=str(self.d / "systemctl"), UNIT="agy-server.service",
                                       POLL=5.0, SETTLE=10.0, MAX_WAIT=120.0, IDLE_STOP=600.0, MIN_GAP=30.0,
                                       READY_WAIT=1.0, RECORD_WAIT=0.0),
                   mock.patch.object(sf, "clients", lambda: self.n_clients)]
        for p in patches:
            p.start()
            self.addCleanup(p.stop)
        self.f = sf.Follower(clock=lambda: self.t)
        self.put("inv", "inv1\n")
        self.set(unit="active", active=A, recorded=A, turns=0)

    def put(self, name, text):
        (self.d / name).write_text(text)

    def set(self, unit=None, active=..., recorded=..., turns=...):
        if unit is not None:
            self.put("unit", unit + "\n")
        if active is not ...:
            self.put("agyswap.out", pool_json(active))
        if recorded is not ...:
            if recorded is None:
                (self.d / "state").unlink(missing_ok=True)
            else:
                self.put("state", json.dumps({"invocation": (self.d / "inv").read_text().strip(), "email": recorded}))
        if turns is not ...:
            self.put("status.out", "Status: running\nPID: 4242\nAuth: ok\n"
                     + ("" if turns is None else f"Active turns: {turns}\n"))

    def calls(self, word=None):
        try:
            lines = (self.d / "calls").read_text().splitlines()
        except FileNotFoundError:
            lines = []
        return [x for x in lines if word is None or f" {word} " in x + " "]

    def step(self, now):
        self.t = float(now)
        buf = io.StringIO()
        with redirect_stdout(buf):
            r = self.f.step()
        self.out = buf.getvalue()
        return r

    def inv(self):
        return (self.d / "inv").read_text().strip()

    def recorded(self):
        return sf.read_record(self.inv())


class Step(Base):
    def test_unit_not_active_does_nothing(self):
        self.set(active=B)
        for state in ("inactive", "failed", "activating", "deactivating"):
            with self.subTest(state):
                self.set(unit=state)
                self.assertEqual(self.step(0), state)
        self.assertEqual({c.split()[2] for c in self.calls()}, {"show"})   # 只问了状态，别的什么都没做

    def test_unit_state_unavailable_does_nothing(self):
        self.put("show.rc", "1")
        self.set(active=B)
        self.assertEqual(self.step(0), "no-unit-state")
        self.assertEqual(self.calls("try-restart") + self.calls("stop"), [])

    def test_same_account_no_restart(self):
        for t in (0, 100, 1000):
            self.assertEqual(self.step(t), "same")
        self.assertEqual(self.calls("try-restart") + self.calls("stop"), [])
        self.assertEqual(self.calls("status"), [])  # 没换号就不去问 agy

    def test_changed_waits_to_settle_then_restarts_once(self):
        self.put("restart.record", B)              # 假 systemctl 重启时模拟「启动前记下账号」
        self.set(active=B)
        self.assertEqual(self.step(0), "settling")
        self.assertIn(f"这次启动时是 {A}，现在是 {B}", self.out)
        self.assertEqual(self.step(9.9), "settling")
        self.assertEqual(self.out, "")              # 同一个新账号只说一次
        self.assertEqual(self.calls("try-restart"), [])
        self.assertEqual(self.step(10), "restarted")
        self.assertIn(f"改用 {B}", self.out)
        self.assertNotIn("打断", self.out)
        self.assertEqual(self.calls("try-restart"), ["systemctl --user try-restart agy-server.service"])
        self.assertEqual((self.inv(), self.recorded()), ("inv2", B))
        self.assertEqual(self.step(15), "same")
        self.assertEqual(len(self.calls("try-restart")), 1)

    def test_flip_back_before_settle_cancels(self):
        self.set(active=B)
        self.assertEqual(self.step(0), "settling")
        self.set(active=A)                          # 换号核对没过、撤回了
        self.assertEqual(self.step(5), "same")
        self.assertIsNone(self.f.cand)
        self.set(active=B)
        self.assertEqual(self.step(8), "settling")  # 重新计时，不是接着上一次
        self.assertEqual(self.step(17.9), "settling")
        self.assertEqual(self.step(18), "restarted-unrecorded")

    def test_candidate_change_restarts_the_clock(self):
        self.set(active=B)
        self.assertEqual(self.step(0), "settling")
        self.set(active=C)
        self.assertEqual(self.step(9), "settling")
        self.assertIn(C, self.out)
        self.assertEqual(self.step(18.9), "settling")   # 按第一次看到 C 的时刻算，不是 B 的
        self.assertEqual(self.calls("try-restart"), [])
        self.assertEqual(self.step(19), "restarted-unrecorded")

    def test_unknown_in_between_restarts_the_wait(self):
        self.set(active=B, turns=2)
        self.assertEqual(self.step(0), "settling")
        self.assertEqual(self.step(100), "waiting")
        self.put("agyswap.out", pool_json(None, state="mixed"))
        self.assertEqual(self.step(105), "unknown")
        self.set(active=B)
        self.assertEqual(self.step(125), "settling")    # 看清以后重新等：不能一上来就打断回合
        self.assertEqual(self.step(135), "waiting")
        self.assertEqual(self.step(244.9), "waiting")
        self.assertEqual(self.step(245), "restarted-unrecorded")

    def test_pending_switch_blocks_everything(self):
        notes = ["有一次切换没做完，下次运行会改动的命令（或自动切换）时会先处理；处理不了的话……",
                 "没法确认有没有没做完的切换（[Errno 5] x），请用 `agyswap recover` 检查。"]
        for note in notes:
            with self.subTest(note[:8]):
                self.put("agyswap.out", pool_json(B, warnings=["现场附件和池里不一样", note]))
                for t in (0, 60, 600):
                    self.assertEqual(self.step(t), "pending")
                self.assertEqual(self.calls("try-restart"), [])
        self.put("agyswap.out", pool_json(B, warnings=["现场附件和池里不一样（这类提示不该拦着）"]))
        self.assertEqual(self.step(700), "settling")
        self.assertEqual(self.step(710), "restarted-unrecorded")

    def test_pending_showing_up_right_before_restart_aborts_it(self):
        self.set(active=B)
        self.step(0)
        # 这一轮第一次问还是 B，动手前再问时发现有换号没做完
        n = int((self.d / "agyswap.n").read_text())
        self.put(f"agyswap.out.{n + 2}", pool_json(B, warnings=["有一次切换没做完，……"]))
        self.assertEqual(self.step(10), "changed-again")
        self.assertEqual(self.calls("try-restart"), [])
        self.assertEqual(self.step(15), "settling")     # 重新等
        self.assertEqual(self.step(25), "restarted-unrecorded")

    def test_active_turn_is_waited_for(self):
        self.put("restart.record", B)
        self.set(active=B, turns=2)
        self.assertEqual(self.step(0), "settling")
        self.assertEqual(self.step(10), "waiting")
        self.assertEqual(self.step(60), "waiting")
        self.assertEqual(self.calls("try-restart"), [])
        self.set(turns=0)
        self.assertEqual(self.step(65), "restarted")
        self.assertNotIn("打断", self.out)

    def test_max_wait_forces_restart_and_says_turn_may_be_cut(self):
        self.put("restart.record", B)
        self.set(active=B, turns=1)
        self.step(0)
        self.assertEqual(self.step(119.9), "waiting")
        self.assertEqual(self.step(120), "restarted")
        self.assertIn("打断", self.out)

    def test_unreadable_turn_count_waits_until_the_deadline(self):
        for name, out, rc in (("没有回合数", "Status: running\nAuth: ok\n", "0"),
                              ("命令失败", "Status: running\nAuth: ok\nActive turns: 0\n", "1"),
                              ("没在运行", "Status: inactive\nActive turns: 0\n", "0")):
            with self.subTest(name):
                self.setUp()
                self.set(active=B)
                self.put("status.out", out)
                self.put("status.rc", rc)
                self.step(0)
                self.assertEqual(self.step(10), "waiting")
                self.assertEqual(self.step(119.9), "waiting")
                self.assertEqual(self.step(120), "restarted-unrecorded")
                self.assertIn("打断", self.out)

    def test_slow_status_query_cannot_shorten_the_wait(self):
        self.set(active=B, turns=1)
        self.step(0)
        ticks = iter([119.0, 121.0, 121.0, 121.0])   # 一轮开始时 119 秒，问完回合数已经 121 秒
        self.f.clock = lambda: next(ticks)
        buf = io.StringIO()
        with redirect_stdout(buf):
            self.assertEqual(self.f.step(), "restarted-unrecorded")

    def test_unknown_account_never_acts(self):
        cases = {"命令失败": None, "不是 JSON": "not json", "列表": "[1]",
                 "没有当前账号": pool_json(None, state="none"), "现场混着": pool_json(B, state="mixed"),
                 "认不出": pool_json(B, state="unknown"), "有冲突": pool_json(B, conflict=True),
                 "冲突字段缺失": json.dumps({"active": B, "state": "ok", "warnings": []}),
                 "提示字段缺失": json.dumps({"active": B, "state": "ok", "conflict": False}),
                 "不是字符串": pool_json(7), "不像邮箱": pool_json("nobody"), "带空白": pool_json(" " + B),
                 "带换行": pool_json(B + "\nx@y.z")}
        for name, out in cases.items():
            with self.subTest(name):
                self.put("agyswap.rc", "1" if out is None else "0")
                self.put("agyswap.out", out or pool_json(B))
                for t in (0, 50, 500):
                    self.assertEqual(self.step(t), "unknown")
                self.assertEqual(self.calls("try-restart") + self.calls("stop"), [])

    def test_agyswap_unreachable_is_reported_once(self):
        self.put("agyswap.rc", "1")
        outs = []
        for i in range(30):
            self.step(i * 5)
            outs.append(self.out)
        self.assertEqual([i for i, o in enumerate(outs) if o], [11])
        self.assertIn("问不到 agyswap", outs[11])

    def test_unclear_state_is_not_reported_as_agyswap_unreachable(self):
        self.put("agyswap.out", pool_json(None, state="mixed"))
        for i in range(30):
            self.assertEqual(self.step(i * 5), "unknown")
            self.assertEqual(self.out, "")

    def test_account_compare_ignores_case(self):
        self.set(active="One@Example.com", recorded=A)
        self.assertEqual(self.step(0), "same")

    def test_record_from_another_start_is_not_trusted(self):
        self.put("state", json.dumps({"invocation": "inv0", "email": A}))   # 上一次启动留下的
        self.assertEqual(self.step(0), "settling")
        self.assertIn("没记录", self.out)
        self.put("restart.record", A)
        self.assertEqual(self.step(10), "restarted")
        self.assertEqual(self.step(15), "same")
        self.assertEqual(len(self.calls("try-restart")), 1)

    def test_record_that_cannot_be_written_does_not_cause_a_restart_loop(self):
        self.set(active=B)                         # 假 systemctl 重启时不记账号 = 记录文件一直写不上
        self.step(0)
        self.assertEqual(self.step(10), "restarted-unrecorded")
        self.assertIn("没记上账号", self.out)
        self.assertIn(f"重启前后都是 {B}，先记在内存里", self.out)
        self.assertIsNone(self.recorded())
        for t in (15, 100, 1000, 10000):
            self.assertEqual(self.step(t), "same")
        self.assertEqual(len(self.calls("try-restart")), 1)
        self.set(active=A)                         # 之后真的又换号了：照常再重启一次，然后稳定
        self.assertEqual(self.step(10010), "settling")
        self.assertEqual(self.step(10020), "restarted-unrecorded")
        self.assertEqual(self.step(10025), "same")
        self.assertEqual(len(self.calls("try-restart")), 2)

    def test_account_flipping_during_the_restart_is_not_papered_over(self):
        self.set(active=B)
        self.step(0)
        n = int((self.d / "agyswap.n").read_text())
        self.put(f"agyswap.out.{n + 3}", pool_json(A))   # 重启完再看，现场已经换回 A：说不清服务读到的是哪个
        self.assertEqual(self.step(10), "restarted-unrecorded")
        self.assertIn("对不上", self.out)
        self.assertIsNone(self.f.assumed)
        self.set(active=A)
        self.assertEqual(self.step(15), "settling")     # 不能当成「已经是 A 了」：按没记录重新来
        self.assertIn("没记录", self.out)
        self.assertEqual(self.step(69.9), "cooldown")
        self.assertEqual(self.step(70), "restarted-unrecorded")   # 这回前后都是 A，才在内存里记下
        self.assertEqual(self.f.assumed, ("inv3", A))
        self.assertEqual(self.step(75), "same")

    def test_in_memory_note_only_counts_for_the_start_it_was_made_for(self):
        self.set(active=B)
        self.step(0)
        self.assertEqual(self.step(10), "restarted-unrecorded")
        self.assertEqual(self.step(15), "same")
        self.put("inv", "inv7\n")                   # 别人又把服务重启了一次：内存里那笔是上一次启动的，不作数
        self.assertEqual(self.step(20), "settling")
        self.assertIn("没记录", self.out)

    def test_unrecorded_and_unclear_after_restart_backs_off(self):
        self.set(active=B)
        self.step(0)
        n = int((self.d / "agyswap.n").read_text())
        self.put(f"agyswap.out.{n + 3}", pool_json(None, state="mixed"))   # 重启后那一眼看不清
        self.assertEqual(self.step(10), "restarted-unrecorded")
        self.assertIn("看不清", self.out)
        self.assertEqual(self.step(15), "settling")
        self.assertEqual(self.step(25), "cooldown")     # 不顺过一次：间隔翻倍到 60 秒
        self.assertEqual(self.step(69.9), "cooldown")
        self.assertEqual(self.step(70), "restarted-unrecorded")
        self.assertEqual(self.step(75), "same")

    def test_failed_restart_is_retried_with_growing_gaps(self):
        self.set(active=B)
        self.put("restart.rc", "1")
        self.put("restart.fail_state", "active\n")   # 命令报失败，但服务其实还在
        self.step(0)
        self.assertEqual(self.step(10), "restart-failed")
        self.assertIn("60 秒后再试", self.out)
        self.assertEqual(self.recorded(), A)        # 没成功就不能记成新账号
        self.assertEqual(self.step(69.9), "cooldown")
        self.assertEqual(self.step(70), "restart-failed")
        self.assertIn("120 秒后再试", self.out)
        self.assertEqual(self.step(189.9), "cooldown")
        self.put("restart.rc", "0")
        self.put("restart.record", B)
        self.assertEqual(self.step(190), "restarted")
        self.assertEqual(self.f.trouble, 0)
        self.assertEqual(len(self.calls("try-restart")), 3)

    def test_trouble_is_forgotten_once_things_match_again(self):
        self.set(active=B)
        self.put("restart.rc", "1")
        self.put("restart.fail_state", "active\n")
        self.step(0)
        self.assertEqual(self.step(10), "restart-failed")
        self.assertEqual(self.f.trouble, 1)
        self.set(active=A)                          # 账号又换回来了：不用重启了，之前的不顺也翻篇
        self.assertEqual(self.step(15), "same")
        self.assertEqual(self.f.trouble, 0)

    def test_restart_that_leaves_the_unit_down_is_left_to_systemd(self):
        self.set(active=B)
        self.put("restart.rc", "1")
        self.put("restart.fail_state", "failed\n")
        self.step(0)
        self.assertEqual(self.step(10), "restart-failed")
        self.assertEqual(self.step(15), "failed")       # 不是 active：跟班不动，等 systemd 自己按 Restart= 重试
        self.set(unit="active")
        self.put("inv", "inv9\n")
        self.set(recorded=B)                            # systemd 重新起来时 ExecStartPre 记了账号
        self.assertEqual(self.step(40), "same")
        self.assertEqual(len(self.calls("try-restart")), 1)

    def test_command_ok_but_unit_not_active_counts_as_failure(self):
        self.set(active=B)
        self.step(0)
        (self.d / "systemctl").write_text(FAKE_SYSTEMCTL.replace(
            '[ "$(state)" = active ] || exit 0', 'echo activating > "$FAKE/unit"; exit 0'))
        self.assertEqual(self.step(10), "restart-failed")

    def test_two_changes_in_a_row_respect_the_gap(self):
        self.put("restart.record", B)
        self.set(active=B)
        self.step(0)
        self.assertEqual(self.step(10), "restarted")
        self.set(active=A)
        self.put("restart.record", A)
        self.assertEqual(self.step(12), "settling")
        self.assertEqual(self.step(22), "cooldown")   # 稳定够了，但离上次重启不到 30 秒
        self.assertEqual(self.step(39.9), "cooldown")
        self.assertEqual(self.step(40), "restarted")

    def test_gap_counts_from_when_the_restart_was_requested(self):
        self.put("restart.record", B)
        self.set(active=B, turns=1)
        self.step(0)
        ticks = iter([150.0, 152.0, 158.0])   # 这一轮 150 秒开始，问回合数用到 152，发出重启请求时已是 158
        self.f.clock = lambda: next(ticks)
        with redirect_stdout(io.StringIO()):
            self.assertEqual(self.f.step(), "restarted")
        self.assertEqual(self.f.last_try, 158.0)

    def test_user_stopped_unit_is_not_brought_back(self):
        self.set(active=B)
        self.step(0)
        self.set(unit="inactive")                   # 用户自己把服务停了
        self.assertEqual(self.step(10), "inactive")
        self.assertIsNone(self.f.cand)
        self.assertEqual(self.calls("try-restart") + self.calls("start"), [])


class Idle(Base):
    def test_no_clients_for_long_enough_stops_the_server(self):
        self.n_clients = 0
        self.assertEqual(self.step(0), "same")
        self.assertEqual(self.step(599.9), "same")
        self.assertEqual(self.calls("stop"), [])
        self.assertEqual(self.step(600), "stopped")
        self.assertEqual(self.calls("stop"), ["systemctl --user stop agy-server.service"])
        self.assertEqual(self.step(605), "inactive")

    def test_a_client_showing_up_resets_the_idle_clock(self):
        self.n_clients = 0
        self.step(0)
        self.n_clients = 2
        self.assertEqual(self.step(500), "same")
        self.n_clients = 0
        self.assertEqual(self.step(700), "same")
        self.assertEqual(self.step(1299.9), "same")
        self.assertEqual(self.step(1300), "stopped")

    def test_unknown_client_count_never_stops(self):
        self.n_clients = None
        for t in (0, 1000, 100000):
            self.assertEqual(self.step(t), "same")
        self.assertEqual(self.calls("stop"), [])

    def test_a_held_attach_lock_means_not_idle(self):
        self.n_clients = 0                          # 进程表里没看到界面，但有人拿着锁（正在挂上来）
        fd = os.open(self.d / "lock", os.O_RDWR | os.O_CREAT, 0o600)
        self.addCleanup(os.close, fd)
        fcntl.flock(fd, fcntl.LOCK_SH)
        for t in (0, 1000, 100000):
            self.assertEqual(self.step(t), "same")
        self.assertEqual(self.calls("stop"), [])
        fcntl.flock(fd, fcntl.LOCK_UN)
        self.assertEqual(self.step(100005), "same")   # 放开以后从这时起算
        self.assertEqual(self.step(100604.9), "same")
        self.assertEqual(self.step(100605), "stopped")

    def test_lock_taken_midway_restarts_the_idle_clock(self):
        self.n_clients = 0
        self.assertEqual(self.step(0), "same")       # 开始算空闲
        fd = os.open(self.d / "lock", os.O_RDWR | os.O_CREAT, 0o600)
        self.addCleanup(os.close, fd)
        fcntl.flock(fd, fcntl.LOCK_SH)               # 300 秒时有界面拿了锁
        self.assertEqual(self.step(300), "same")
        fcntl.flock(fd, fcntl.LOCK_UN)
        self.assertEqual(self.step(400), "same")     # 400 秒放开：从这时重新算
        self.assertEqual(self.step(999.9), "same")
        self.assertEqual(self.calls("stop"), [])
        self.assertEqual(self.step(1000), "stopped")

    def test_lock_file_that_cannot_be_opened_means_not_idle(self):
        self.n_clients = 0
        with mock.patch.dict(os.environ, {"AGY_FOLLOW_LOCK": str(self.d / "no-such-dir" / "lock")}):
            for t in (0, 1000, 100000):
                self.assertEqual(self.step(t), "same")
        self.assertEqual(self.calls("stop"), [])

    def test_stop_happens_while_holding_the_lock_and_recounts_clients(self):
        self.n_clients = 0
        self.step(0)
        seen = []
        real = sf.run

        def spy(cmd, timeout):
            if cmd[2:3] == ["stop"]:
                probe = os.open(self.d / "lock", os.O_RDWR)
                try:
                    fcntl.flock(probe, fcntl.LOCK_SH | fcntl.LOCK_NB)
                    seen.append("没锁住")
                except OSError:
                    seen.append("锁着")
                finally:
                    os.close(probe)
            return real(cmd, timeout)

        with mock.patch.object(sf, "run", spy):
            self.assertEqual(self.step(600), "stopped")
        self.assertEqual(seen, ["锁着"])             # 停的那一刻新界面挂不进来
        probe = os.open(self.d / "lock", os.O_RDWR)
        fcntl.flock(probe, fcntl.LOCK_SH | fcntl.LOCK_NB)   # 停完锁已放开
        os.close(probe)

        self.setUp()
        self.n_clients = 0
        self.step(0)
        counts = iter([0, 1])                        # 拿到锁以后再数一遍，发现已经有界面了
        with mock.patch.object(sf, "clients", lambda: next(counts)):
            self.assertEqual(self.step(600), "same")
        self.assertEqual(self.calls("stop"), [])
        self.assertIsNone(self.f.idle_since)

    def test_a_unit_that_keeps_failing_to_start_is_stopped_when_nobody_is_attached(self):
        self.n_clients = 0
        self.set(unit="activating")                 # 起不来，systemd 在一遍遍自动重试
        self.assertEqual(self.step(0), "activating")
        self.set(unit="active")                     # 中间短暂起来过也不打断计时
        self.assertEqual(self.step(300), "same")
        self.set(unit="activating")
        self.assertEqual(self.step(599.9), "activating")
        self.assertEqual(self.calls("stop"), [])
        self.assertEqual(self.step(600), "stopped")   # 停掉 = 取消后面的自动重试
        self.assertEqual(self.calls("stop"), ["systemctl --user stop agy-server.service"])

    def test_stopped_or_failed_unit_resets_the_idle_clock_and_is_left_alone(self):
        self.n_clients = 0
        self.step(0)
        for state in ("inactive", "failed"):
            with self.subTest(state):
                self.set(unit=state)
                self.assertEqual(self.step(500), state)
                self.assertIsNone(self.f.idle_since)
                self.assertEqual(self.step(5000), state)
        self.assertEqual(self.calls("stop"), [])

    def test_idle_stop_can_be_turned_off(self):
        self.n_clients = 0
        with mock.patch.object(sf, "IDLE_STOP", 0.0):
            for t in (0, 1000, 100000):
                self.assertEqual(self.step(t), "same")
        self.assertEqual(self.calls("stop"), [])

    def test_failed_stop_is_reported_and_retried(self):
        self.n_clients = 0
        self.put("stop.rc", "1")
        self.step(0)
        self.assertEqual(self.step(600), "stop-failed")
        self.assertIn("没停成", self.out)
        self.assertEqual(self.step(601), "same")     # 没停成：重新计时，等同样久再试
        self.put("stop.rc", "0")
        self.assertEqual(self.step(1200.9), "same")
        self.assertEqual(self.step(1201), "stopped")
        self.assertEqual(len(self.calls("stop")), 2)

    def test_idle_stop_does_not_depend_on_knowing_the_account(self):
        self.n_clients = 0
        self.put("agyswap.out", pool_json(None, state="mixed"))
        self.assertEqual(self.step(0), "unknown")
        self.assertEqual(self.step(600), "stopped")

    def test_change_with_no_clients_still_restarts_not_stops(self):
        self.n_clients = 0
        self.set(active=B)
        self.step(0)
        self.assertEqual(self.step(10), "restarted-unrecorded")
        self.assertEqual(self.calls("stop"), [])


class Commands(Base):
    def record_env(self, **kw):
        return mock.patch.dict(os.environ, {"INVOCATION_ID": "inv1", **kw})

    def test_record_writes_private_file_bound_to_this_start(self):
        self.set(active=B, recorded=None)
        with self.record_env():
            self.assertEqual(sf.cmd_record(), 0)
        self.assertEqual(json.loads((self.d / "state").read_text()), {"invocation": "inv1", "email": B})
        self.assertEqual(sf.read_record("inv1"), B)
        self.assertIsNone(sf.read_record("inv2"))
        self.assertIsNone(sf.read_record(""))
        self.assertEqual(stat.S_IMODE((self.d / "state").stat().st_mode), 0o600)
        self.assertEqual([p.name for p in self.d.iterdir() if p.name.endswith(".tmp")], [])

    def test_record_leaves_nothing_when_it_cannot_tell(self):
        for name, out, env, rc in (("现场混着", pool_json(B, state="mixed"), {}, 0),
                                   ("问不到", "not json", {}, 0),
                                   ("换号没做完", pool_json(B, warnings=["有一次切换没做完，……"]), {}, 75),
                                   ("不知道是哪次启动", pool_json(B), {"INVOCATION_ID": ""}, 0)):
            with self.subTest(name), mock.patch("sys.stderr", io.StringIO()) as err:
                self.set(recorded=A)
                self.put("agyswap.out", out)
                with self.record_env(**env):
                    self.assertEqual(sf.cmd_record(), rc)   # 只有「换号没做完」才不让这次启动
                self.assertFalse((self.d / "state").exists())
                self.assertEqual("换号还没做完" in err.getvalue(), rc == 75)

    def test_record_clears_when_file_cannot_be_written(self):
        self.set(active=B)
        with self.record_env(), mock.patch.object(sf, "write_record", lambda i, e: False):
            self.assertEqual(sf.cmd_record(), 0)
        self.assertFalse((self.d / "state").exists())

    def test_record_waits_for_a_pending_switch_only(self):
        slept = []
        self.put("agyswap.out.1", pool_json(A, warnings=["有一次切换没做完，……"]))
        self.put("agyswap.out.2", pool_json(A, warnings=["有一次切换没做完，……"]))
        self.set(active=B, recorded=None)           # 第三次问：换完了，是 B
        with self.record_env(), mock.patch.object(sf, "RECORD_WAIT", 30.0), \
                mock.patch.object(sf, "_sleep", slept.append):
            self.assertEqual(sf.cmd_record(), 0)
        self.assertEqual(slept, [1, 1])
        self.assertEqual(sf.read_record("inv1"), B)

        self.setUp()
        slept.clear()
        self.put("agyswap.out", pool_json(None, state="none"))   # 没登录不是「换号没做完」：不等
        with self.record_env(), mock.patch.object(sf, "RECORD_WAIT", 30.0), \
                mock.patch.object(sf, "_sleep", slept.append):
            self.assertEqual(sf.cmd_record(), 0)
        self.assertEqual(slept, [])

    def test_record_gives_up_waiting_at_the_deadline(self):
        self.put("agyswap.out", pool_json(A, warnings=["有一次切换没做完，……"]))
        now = [0.0]

        def sleep(s):
            now[0] += s
            self.assertLess(now[0], 50, "到期限了还在等")

        with self.record_env(), mock.patch.object(sf, "RECORD_WAIT", 3.0), mock.patch("sys.stderr", io.StringIO()), \
                mock.patch.object(sf, "_sleep", sleep), mock.patch.object(sf, "_now", lambda: now[0]):
            self.assertEqual(sf.cmd_record(), 75)        # 到点还没做完：这次不启动
        self.assertEqual(now[0], 3.0)
        self.assertFalse((self.d / "state").exists())

    def test_record_bounds_queries_and_sleeps_by_the_time_left(self):
        now = [0.0]
        asked, slept = [], []
        answers = iter([(None, "pending"), (None, "pending"), (None, "error"), (None, "pending")])

        def fake_sample(timeout=30):
            asked.append(timeout)
            now[0] += 0.4                            # 每次查询花 0.4 秒
            return next(answers)

        def sleep(s):
            slept.append(s)
            now[0] += s

        with self.record_env(), mock.patch.object(sf, "RECORD_WAIT", 3.3), mock.patch("sys.stderr", io.StringIO()), \
                mock.patch.object(sf, "sample", fake_sample), mock.patch.object(sf, "_sleep", sleep), \
                mock.patch.object(sf, "_now", lambda: now[0]):
            self.assertEqual(sf.cmd_record(), 75)
        # 第一次还没见过「没做完」：按平常的 30 秒；之后每次都不超过剩下的时间（至少 1 秒）
        self.assertEqual(asked[0], 30)
        self.assertEqual([round(x, 1) for x in asked[1:]], [1.9, 1.0, 1.0])
        self.assertEqual([round(x, 1) for x in slept], [1.0, 1.0, 0.1])   # 最后一觉只睡到期限为止
        self.assertEqual(round(now[0], 1), 3.7)                           # 超出期限的只有最后那次查询的 0.4 秒

    def test_record_accepts_a_clear_answer_that_arrives_just_past_the_deadline(self):
        now = [0.0]
        answers = iter([(None, "pending"), (B, "ok")])

        def fake_sample(timeout=30):
            now[0] += 2.6                            # 第二次问到结果时已经过点了，但换号确实做完了
            return next(answers)

        def sleep(s):
            now[0] += s

        self.set(recorded=None)
        with self.record_env(), mock.patch.object(sf, "RECORD_WAIT", 5.0), mock.patch.object(sf, "sample", fake_sample), \
                mock.patch.object(sf, "_sleep", sleep), mock.patch.object(sf, "_now", lambda: now[0]):
            self.assertEqual(sf.cmd_record(), 0)
        self.assertGreater(now[0], 5.0)
        self.assertEqual(sf.read_record("inv1"), B)

    def test_record_keeps_waiting_when_the_query_fails_after_pending_was_seen(self):
        slept = []
        self.put("agyswap.out.1", pool_json(A, warnings=["有一次切换没做完，……"]))
        self.put("agyswap.out.2", "not json")       # 已经看到过没做完，这时问不到不能当成做完了
        self.put("agyswap.out.3", "not json")
        self.set(active=B, recorded=None)
        with self.record_env(), mock.patch.object(sf, "RECORD_WAIT", 30.0), mock.patch.object(sf, "_sleep", slept.append):
            self.assertEqual(sf.cmd_record(), 0)
        self.assertEqual(slept, [1, 1, 1])
        self.assertEqual(sf.read_record("inv1"), B)

    def test_garbage_record_reads_as_missing(self):
        for text in ("", "nobody", '{"invocation": "inv1", "email": "nobody"}', '{"invocation": "inv1"}',
                     '{"invocation": "inv1", "email": "a@b.c\\nx"}', '{"invocation": "inv1", "email": " a@b.c"}',
                     '["inv1", "a@b.c"]', '{"invocation": "inv1", "email": 5}'):
            with self.subTest(text):
                self.put("state", text)
                self.assertIsNone(sf.read_record("inv1"))
        (self.d / "state").write_bytes(b"\xff\xfe@")
        self.assertIsNone(sf.read_record("inv1"))
        self.put("state", '{"invocation": "", "email": "a@b.c"}')
        self.assertIsNone(sf.read_record(""))        # 不知道是哪次启动的记录，对谁都不作数

    def test_wait_ready(self):
        self.assertEqual(sf.cmd_wait_ready(), 0)
        for name, text in (("没起来", "Status: inactive\n"), ("认证有问题", "Status: running\nAuth: not signed in\n")):
            with self.subTest(name):
                self.put("status.out", text)
                self.assertEqual(sf.cmd_wait_ready(), 1)
        self.put("status.out", "Status: running\n")   # 没有 Auth 这一行：算就绪
        self.assertEqual(sf.cmd_wait_ready(), 0)
        self.put("status.rc", "1")
        self.assertEqual(sf.cmd_wait_ready(), 1)

    def test_wait_ready_wants_this_start_not_the_old_process(self):
        with mock.patch.dict(os.environ, {"MAINPID": "4242"}):
            self.assertEqual(sf.cmd_wait_ready(), 0)
        with mock.patch.dict(os.environ, {"MAINPID": "777"}):   # status 说在跑的还是别的进程
            self.assertEqual(sf.cmd_wait_ready(), 1)
        with mock.patch.dict(os.environ, {"MAINPID": "不是数"}):
            self.assertEqual(sf.cmd_wait_ready(), 0)

    def test_wait_ready_limits_each_query_to_the_time_left(self):
        seen = []

        def status(timeout=30):
            seen.append(timeout)
            return False, None, None

        with mock.patch.object(sf, "server_status", status), mock.patch.object(sf, "READY_WAIT", 2.0):
            self.assertEqual(sf.cmd_wait_ready(), 1)
        self.assertTrue(seen)
        self.assertTrue(all(1.0 <= t <= 2.0 for t in seen), seen)

    def test_wait_ready_picks_up_a_late_start(self):
        self.put("status.out", "Status: inactive\n")
        real = sf.server_status
        seen = []

        def late(timeout=30):
            seen.append(1)
            if len(seen) == 2:
                self.set(turns=0)
            return real(timeout)

        with mock.patch.object(sf, "server_status", late), mock.patch.object(sf, "READY_WAIT", 5.0):
            self.assertEqual(sf.cmd_wait_ready(), 0)
        self.assertGreaterEqual(len(seen), 2)

    def test_wait_ready_voids_a_record_that_no_longer_matches(self):
        cases = (("还是同一个号", pool_json(A), True), ("启动前后换了号", pool_json(B), False),
                 ("现在看不清", pool_json(None, state="mixed"), False))
        for name, out, kept in cases:
            with self.subTest(name), mock.patch.dict(os.environ, {"INVOCATION_ID": "inv1"}):
                self.set(recorded=A)
                self.put("agyswap.out", out)
                self.assertEqual(sf.cmd_wait_ready(), 0)
                self.assertEqual((self.d / "state").exists(), kept)

    def test_main_usage(self):
        for argv in (["x"], ["x", "nope"], ["x", "watch", "extra"]):
            with self.subTest(argv), mock.patch("sys.stderr", io.StringIO()), \
                    mock.patch.object(sf, "cmd_watch", side_effect=AssertionError("不该真的跑起来")):
                self.assertEqual(sf.main(argv), 2)

    def test_run_survives_a_missing_program(self):
        self.assertEqual(sf.run([str(self.d / "nope")], 5), (None, ""))

    def test_watch_keeps_going_after_an_error_and_warns_when_agyswap_is_unreachable(self):
        seen = []

        def boom(follower):
            seen.append(1)
            if len(seen) == 1:
                raise RuntimeError("x")
            raise KeyboardInterrupt

        self.put("agyswap.rc", "1")
        buf = io.StringIO()
        with mock.patch.object(sf.Follower, "step", boom), mock.patch.object(sf, "_sleep", lambda s: None), \
                redirect_stdout(buf), self.assertRaises(KeyboardInterrupt):
            sf.cmd_watch()
        self.assertEqual(len(seen), 2)
        self.assertIn("这一轮出错了", buf.getvalue())
        self.assertIn("现在问不到 agyswap", buf.getvalue())


class Defaults(unittest.TestCase):
    def test_bad_numbers_fall_back(self):
        for raw, want in (("", 7.0), ("abc", 7.0), ("nan", 7.0), ("inf", 7.0), ("-1", 7.0), ("0.5", 7.0),
                          ("1", 1.0), ("42.5", 42.5)):
            with self.subTest(raw), mock.patch.dict(os.environ, {"X_NUM": raw}):
                self.assertEqual(sf._num("X_NUM", 7, 1), want)
        with mock.patch.dict(os.environ, clear=False) as env:
            env.pop("X_NUM", None)
            self.assertEqual(sf._num("X_NUM", 7, 1), 7.0)

    def test_default_agyswap_is_the_script_next_to_this_one(self):
        code = "import serverfollow as s, json; print(json.dumps(s.AGYSWAP))"
        env = {k: v for k, v in os.environ.items() if k != "AGY_FOLLOW_AGYSWAP"}
        out = subprocess.run([sys.executable, "-c", code], cwd=ROOT, env=env, capture_output=True, text=True, check=True)
        self.assertEqual(json.loads(out.stdout), [sys.executable, str(ROOT / "agyswap.py")])
        env["AGY_FOLLOW_AGYSWAP"] = "/x/agyswap"
        out = subprocess.run([sys.executable, "-c", code], cwd=ROOT, env=env, capture_output=True, text=True, check=True)
        self.assertEqual(json.loads(out.stdout), ["/x/agyswap"])

    def test_lock_and_state_live_in_the_runtime_dir(self):
        env = {k: v for k, v in os.environ.items() if not k.startswith("AGY_FOLLOW_")}
        env["XDG_RUNTIME_DIR"] = "/run/user/4242"
        with mock.patch.dict(os.environ, env, clear=True):
            self.assertEqual(str(sf.lock_file()), "/run/user/4242/agy-server.attach.lock")
            self.assertEqual(str(sf.state_file()), "/run/user/4242/agy-server.account")


class Clients(unittest.TestCase):
    def tree(self, tmp):
        proc = Path(tmp) / "proc"

        def add(pid, argv, exe):
            d = proc / str(pid)
            d.mkdir(parents=True)
            (d / "cmdline").write_bytes(b"\0".join(a.encode() for a in argv) + b"\0")
            if exe is not None:
                os.symlink(exe, d / "exe")
            return d

        return proc, add

    def count(self, proc, others=()):
        real_stat = os.stat

        def fake_stat(path, *a, **kw):
            st = real_stat(path, *a, **kw)
            if str(path) in others:
                return os.stat_result(st[:4] + (st.st_uid + 1,) + st[5:])
            return st

        with mock.patch.object(sf, "PROC", str(proc)), mock.patch.object(sf.os, "stat", fake_stat):
            return sf.clients()

    def test_counts_only_my_agy_processes_attached_with_server_flag(self):
        with tempfile.TemporaryDirectory() as tmp:
            proc, add = self.tree(tmp)
            add(11, ["agy", "--server", "--dangerously-skip-permissions"], "/home/u/.local/bin/agy")   # 界面
            add(12, ["/home/u/.local/bin/agy", "--model", "m", "--server"], "/home/u/.local/bin/agy")  # 界面
            add(13, ["agy", "--log-file=x", "server", "run"], "/home/u/.local/bin/agy")   # 后台服务自己：不算
            add(14, ["agy", "-p", "hi"], "/home/u/.local/bin/agy")                        # 单独运行：不算
            add(15, ["vim", "--server"], "/usr/bin/vim")                                  # 别的程序：不算
            add(17, ["x", "--server"], "/home/u/.local/bin/agy.1796981529854031183.old")  # 升级后旧程序被改名：算
            add(19, ["x", "--server"], "/home/u/.local/bin/agy (deleted)")                # 程序被换掉：算
            add(20, ["agy", "--server"], None)                                            # 名字就是 agy：算
            other = add(21, ["agy", "--server"], "/home/u/.local/bin/agy")                # 别人的进程：不算
            (proc / "self").mkdir()
            (proc / "18").mkdir()                                                         # 进程刚退出：跳过
            self.assertEqual(self.count(proc, others={str(other)}), 5)
            with mock.patch.object(sf, "PROC", str(Path(tmp) / "nope")):
                self.assertIsNone(sf.clients())

    def test_cannot_rule_out_means_unknown(self):
        with tempfile.TemporaryDirectory() as tmp:
            proc, add = self.tree(tmp)
            d = add(31, ["wrapper", "--server"], "/x/agy")
            real = os.readlink

            def denied(path, *a, **kw):
                if str(path) == str(d / "exe"):
                    raise PermissionError(13, "x")
                return real(path, *a, **kw)

            with mock.patch.object(sf.os, "readlink", denied):
                self.assertIsNone(self.count(proc))      # 带 --server 又看不了是什么程序：不能当成没有界面
            self.assertEqual(self.count(proc), 1)

    def test_vanished_exe_is_just_skipped(self):
        with tempfile.TemporaryDirectory() as tmp:
            proc, add = self.tree(tmp)
            add(41, ["wrapper", "--server"], None)       # exe 链接不在了 = 进程正在退出
            self.assertEqual(self.count(proc), 0)


class WithRealAgyswap(Lane):
    """拿真的 agyswap.py 核对：跟班认的那两句「换号没做完」提示、以及各种现场，确实是 agyswap 给出来的样子。"""

    def sample(self):
        with mock.patch.dict(os.environ, self.env), \
                mock.patch.object(sf, "AGYSWAP", [sys.executable, AGYSWAP]):
            return sf.sample()

    def test_clear_pending_and_unclear_states(self):
        before, target = self.seed_pair()
        self.assertEqual(self.sample(), (POOL_A, "ok"))
        journal = Path(S.journal_path())
        journal.write_text("{}")
        self.assertEqual(self.sample(), (None, "pending"))
        journal.unlink()
        self.assertEqual(self.sample(), (POOL_A, "ok"))
        S.apply_exact(self.home, {**before, **target})       # 两次登录的文件混在一起
        self.assertEqual(self.sample(), (None, "unknown"))
        S.apply_exact(self.home, {})                         # 没登录
        self.assertEqual(self.sample(), (None, "unknown"))

    def test_attachment_notes_do_not_block(self):
        before, _ = self.seed_pair()
        S.apply_exact(self.home, {LEGACY: before[LEGACY]})   # 现场少了附件：会有提示，但不是「换号没做完」
        self.assertEqual(self.sample(), (POOL_A, "ok"))

    def test_the_two_marks_are_what_agyswap_really_says(self):
        self.seed_pair()
        Path(S.journal_path()).write_text("{}")
        with mock.patch.dict(os.environ, self.env):
            self.assertTrue(S.pending_journal_note().startswith(sf.PENDING_MARKS[0]))
            with mock.patch.object(S, "_confirmed_absent", side_effect=OSError(5, "x")):
                self.assertTrue(S.pending_journal_note().startswith(sf.PENDING_MARKS[1]))
        self.assertEqual(S.JOURNAL_UNKNOWN, sf.PENDING_MARKS[1])


FAKE_SHELL_AGY = r"""#!/bin/sh
for a in "$@"; do printf "[%s]" "$a"; done; echo
case " $* " in
  *" --server "*)
    echo "attach" >> "$FAKE/attached"
    # 自己在跑的时候，别人应该拿不到独占锁
    if flock -xn "$AGY_FOLLOW_LOCK" true 2>/dev/null; then echo "lock=free"; else echo "lock=held"; fi
    [ -n "${FAKE_ATTACH_SLEEP:-}" ] && sleep "$FAKE_ATTACH_SLEEP"
    exit "${FAKE_ATTACH_RC:-0}" ;;
esac
exit "${FAKE_RC:-0}"
"""


class ShellFunction(unittest.TestCase):
    """shell/agy.bash：哪些启动方式挂后台服务、哪些照旧单独运行；挂不上要自己退回单独运行。"""

    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        d = Path(self.tmp.name)
        (d / "agy").write_text(FAKE_SHELL_AGY)
        (d / "systemctl").write_text('#!/bin/sh\necho "$*" >> "$FAKE/sysctl"\nexit "${FAKE_START_RC:-0}"\n')
        for n in ("agy", "systemctl"):
            (d / n).chmod(0o755)
        self.d = d

    def run_agy(self, *args, rc=0, **env):
        script = f'. "{ROOT}/shell/agy.bash"; agy "$@"'
        e = {"PATH": f"{self.d}:/usr/bin:/bin", "FAKE": str(self.d), "HOME": str(self.d),
             "AGY_FOLLOW_LOCK": str(self.d / "lock"), **env}
        r = subprocess.run(["bash", "-c", script, "bash", *args], env=e, capture_output=True, text=True, timeout=40)
        self.assertEqual(r.returncode, rc, r.stderr)
        return r.stdout.strip().splitlines()

    def lines(self, name):
        p = self.d / name
        return p.read_text().splitlines() if p.exists() else []

    def test_plain_and_whitelisted_starts_attach(self):
        skip = "[--server][--dangerously-skip-permissions]"
        cases = [[], ["-c"], ["--continue"], ["--model", "m x"], ["--model=m"], ["-r", "abc"], ["--resume", "abc"],
                 ["--conversation", "abc"], ["-i", "hello world"], ["--prompt-interactive", "p"], ["--effort", "high"],
                 ["--mode", "plan"], ["--model", "m", "-c", "--effort=low"]]
        for args in cases:
            with self.subTest(args):
                self.assertEqual(self.run_agy(*args), [skip + "".join(f"[{a}]" for a in args), "lock=held"])
        self.assertEqual(set(self.lines("sysctl")), {"--user start agy-server.service"})
        self.assertEqual(len(self.lines("sysctl")), len(cases))

    def test_everything_else_runs_standalone_as_before(self):
        skip = "[--dangerously-skip-permissions]"
        cases = [["-p", "hi"], ["--print", "hi"], ["--prompt", "hi"], ["hello"], ["--add-dir", "/x"], ["--hub"],
                 ["--sandbox"], ["--server"], ["--no-server"], ["--settings", "{}"], ["--remote-control"],
                 ["--model"], ["-r"], ["--model", "m", "-p", "x"], ["login"], ["usage"], ["server", "status"],
                 ["--version"], ["--output-format", "json"], ["-c", "extra"],
                 ["--resume", "-p"], ["--model", "--no-server"], ["-i", "-c"]]
        for args in cases:
            with self.subTest(args):
                out = self.run_agy(*args)
                self.assertEqual(out[0], skip + "".join(f"[{a}]" for a in args))
        self.assertEqual(self.lines("sysctl"), [])

    def test_subcommands_pass_through_untouched(self):
        for sub in ("agent", "agents", "changelog", "help", "install", "mcp", "mic-serve", "models", "plugin",
                    "plugins", "remote-control", "update"):
            with self.subTest(sub):
                self.assertEqual(self.run_agy(sub, "x y"), [f"[{sub}][x y]"])
        self.assertEqual(self.lines("sysctl"), [])

    def test_opt_out_and_failed_start_fall_back(self):
        self.assertEqual(self.run_agy(AGY_NO_SERVER="1"), ["[--dangerously-skip-permissions]"])
        self.assertEqual(self.lines("sysctl"), [])
        self.assertEqual(self.run_agy("-c", FAKE_START_RC="1"), ["[--dangerously-skip-permissions][-c]"])
        self.assertEqual(self.lines("sysctl"), ["--user start agy-server.service"])
        self.assertEqual(self.lines("attached"), [])

    def test_attach_that_fails_at_once_falls_back_to_standalone(self):
        out = self.run_agy("-c", FAKE_ATTACH_RC="1")
        self.assertEqual(out, ["[--server][--dangerously-skip-permissions][-c]", "lock=held",
                               "[--dangerously-skip-permissions][-c]"])

    def test_exit_codes_of_a_real_session_are_passed_through(self):
        # 用过一阵（≥5 秒）才失败退出：是界面自己的事，不能再开一个
        self.assertEqual(len(self.run_agy(rc=3, FAKE_ATTACH_RC="3", FAKE_ATTACH_SLEEP="5")), 2)
        # 被 Ctrl-C / 信号结束：也不再开
        self.assertEqual(len(self.run_agy(rc=130, FAKE_ATTACH_RC="130")), 2)
        self.assertEqual(len(self.run_agy(rc=143, FAKE_ATTACH_RC="143")), 2)
        # 单独运行时的退出码照旧
        self.assertEqual(self.run_agy("-p", "x", rc=4, FAKE_RC="4"), ["[--dangerously-skip-permissions][-p][x]"])
        # 没挂上、退回单独运行后的退出码是单独运行那一次的
        self.assertEqual(len(self.run_agy(rc=4, FAKE_ATTACH_RC="1", FAKE_RC="4")), 3)

    def test_unusable_lock_path_falls_back(self):
        out = self.run_agy(AGY_FOLLOW_LOCK=str(self.d / "no-such-dir" / "lock"))
        self.assertEqual(out, ["[--dangerously-skip-permissions]"])
        self.assertEqual(self.lines("sysctl"), [])

    def test_waits_while_the_follower_holds_the_lock_exclusively(self):
        lock = self.d / "lock"
        holder = subprocess.Popen(["flock", "-x", str(lock), "sh", "-c", f'echo held > "{self.d}/h"; sleep 2'])
        self.addCleanup(holder.wait)
        while not (self.d / "h").exists():
            pass
        out = self.run_agy()
        self.assertEqual(out, ["[--server][--dangerously-skip-permissions]", "lock=held"])
        self.assertEqual(holder.poll(), 0)           # 等到对方放开了才往下走

    def test_two_sessions_can_be_attached_at_the_same_time(self):
        script = f'. "{ROOT}/shell/agy.bash"; agy'
        env = {"PATH": f"{self.d}:/usr/bin:/bin", "FAKE": str(self.d), "HOME": str(self.d),
               "AGY_FOLLOW_LOCK": str(self.d / "lock"), "FAKE_ATTACH_SLEEP": "3"}
        first = subprocess.Popen(["bash", "-c", script], env=env, stdout=subprocess.DEVNULL)
        self.addCleanup(first.wait)
        while not self.lines("attached"):
            pass
        del env["FAKE_ATTACH_SLEEP"]
        r = subprocess.run(["bash", "-c", script], env=env, capture_output=True, text=True, timeout=2.5)
        self.assertEqual(r.stdout.split()[0], "[--server][--dangerously-skip-permissions]")
        self.assertIsNone(first.poll())              # 第一个还开着，第二个没有被它挡住

    def test_lock_is_released_after_the_session(self):
        self.run_agy()
        fd = os.open(self.d / "lock", os.O_RDWR)
        try:
            fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
        finally:
            os.close(fd)


if __name__ == "__main__":
    unittest.main()
