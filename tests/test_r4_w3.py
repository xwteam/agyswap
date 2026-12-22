"""第四轮 w3：自动决策、身份与假 agy 的输出；不使用真实登录目录。"""
import datetime as dt
import errno
import fcntl
import json
import os
import subprocess
from pathlib import Path
from unittest import mock

from test_agyswap import A, B, LEGACY, SCOPE, SESSION, UNIFIED, S, cred
from test_round3 import TxnBase, U

USAGE = ["usage", "--json"]
STATUS = ["login", "--status"]


class LaneBase(TxnBase):
    def setUp(self):
        super().setUp()
        self.behavior_path = self.path("behavior.json")
        self.env["FAKE_AGY_BEHAVIOR"] = self.behavior_path
        os.environ["FAKE_AGY_BEHAVIOR"] = self.behavior_path
        self.behavior()

    def behavior(self, **settings):
        self.put("behavior.json", json.dumps({"refresh_on_usage": False, **settings}))

    def auto(self, **settings):
        return S.auto_cycle(dict(S.CONFIG_DEFAULTS, **settings))

    def calls_in(self, h):
        return [r["args"] for r in self.agy_calls() if (r["home"] == self.home) == (h == "live")]

    def backdate(self, indices, seconds):
        pool = self.pool()
        when = (S.now_utc() - dt.timedelta(seconds=seconds)).isoformat()
        for i in indices:
            pool["accounts"][i]["checked_at"] = when
        self.write_pool(pool)

    def apply_live(self, files):
        for rel in S.KNOWN_FILES:
            if rel in files:
                self.put(rel, files[rel])
            elif self.exists(rel):
                os.unlink(self.path(rel))

    def assert_no_switch(self, files):
        self.assertEqual(self.live_files(), files)
        self.assertFalse(self.journal_exists())
        self.assertNotIn("last_txn", self.pool())

    def read_backups(self):
        return [json.loads((Path(self.data_dir) / n).read_text()) for n in self.leftovers("replaced-")]


class RemovedLoginTest(LaneBase):
    def test_rm_tracks_removed_login_when_attachment_read_fails(self):
        before, target = self.seed_au()
        pool = self.pool()
        pool["accounts"][0]["other_files"] = {"old-auxiliary": "legacy data"}
        self.write_pool(pool)
        self.clear_calls()

        lstat = os.lstat
        faults = []

        def fail_after_backup(path, *args, **kwargs):
            if path == self.path(SCOPE) and not faults and self.leftovers("replaced-"):
                faults.append(path)
                raise OSError(errno.EIO, "scope read failed")
            return lstat(path, *args, **kwargs)

        with mock.patch("os.lstat", fail_after_backup):
            rc, out, err = self.call("rm", "-y", "1")
        self.assertEqual(faults, [self.path(SCOPE)])
        self.assertEqual((rc, err), (0, ""))
        self.assertEqual(self.emails(), [U])
        self.assertEqual(self.pool().get("unmanaged"), [S._mark(before)])
        self.assertIn("读不全", out)
        self.assertNotIn("它就是", out)
        self.assert_no_switch(before)
        self.assertEqual(self.agy_calls(), [])

        r = self.run_swap("list", "--json")
        self.assertIsNone(json.loads(r.stdout)["active"])
        self.assertIn("从池里删掉", r.stdout)
        self.run_swap("use", "1")
        self.assertEqual(self.live_files(), target)
        self.assertEqual(self.calls_in("live"), [STATUS, USAGE])
        self.assertFalse(self.journal_exists())
        self.assertIn("last_txn", self.pool())
        backups = self.read_backups()
        self.assertEqual(len(backups), 2)
        self.assertEqual([x["files"] for x in backups], [before, before])
        self.assertIn({"old-auxiliary": "legacy data"}, [x.get("other_files") for x in backups])

        self.set_quota(**{U: {"gemini-5h": 0}})
        self.assertIn("一个号", self.auto(min_dwell=0))
        self.assertEqual(self.emails(), [U])
        self.assertEqual(self.live_files(), target)
        self.assertEqual(self.run_swap("use", A, ok=False).returncode, 1)
        self.apply_live(before)
        self.run_swap("save")
        self.assertNotIn("unmanaged", self.pool())
        self.assertEqual(self.emails(), [U, A])
        self.run_swap("use", U)
        self.run_swap("use", A)
        self.assertEqual(self.live_files(), before)


class OutputTest(LaneBase):
    def test_foreign_multiline_auth_is_not_a_reason_to_change_accounts(self):
        before, target = self.seed_au()
        baseline = self.pool()
        old_usage = self.acct(0)["usage"]
        for stdout, stderr in (
            (None, "\x1b[31mMCP server foo:\x1b[0m\n401 Unauthorized"),
            (None, "the remote rejected the stored HTTPS credentials;\nthey may be expired or revoked."),
            (None, "GitHub OAuth:\ninvalid_grant"),
            (None, "Slack: 401 Unauthorized"),
            ("Slack:", "401 Unauthorized"),
        ):
            with self.subTest(stdout=stdout, stderr=stderr):
                self.write_pool(baseline)
                for rel in S.KNOWN_FILES:
                    if rel in before:
                        self.put(rel, before[rel])
                    elif self.exists(rel):
                        os.unlink(self.path(rel))
                self.behavior(per_email={A: {"usage_stdout": stdout, "usage_stderr": stderr}})
                self.clear_calls()
                msg = self.auto(min_dwell=0)
                self.assertIn("这轮不动", msg)
                self.assert_no_switch(before)
                self.assertEqual(self.calls_in("live"), [USAGE])
                self.assertEqual(self.calls_in("iso"), [])
                rec = self.acct(0)
                self.assertNotIn("broken", rec)
                self.assertIs(rec["check_ok"], False)
                self.assertEqual(rec["last_kind"], "other")
                self.assertEqual(rec["usage"], old_usage)
                self.assertEqual(rec["files"], before)
                self.assertEqual(self.acct(1)["files"], target)
        self.behavior(per_email={A: {"usage_stderr": "MCP server foo:\n401 Unauthorized\n"
                      "Error: Please sign in to view account usage. Launch the CLI without arguments to sign in."}})
        self.write_pool(baseline)
        self.apply_live(before)
        self.assertIn("已切换", self.auto(min_dwell=0))
        self.assertTrue(self.acct(0)["broken"])
        self.assertEqual(self.live_files(), target)
        self.behavior()
        self.run_swap("list")
        self.run_swap("use", A)
        self.assertEqual(self.live_files(), before)
        self.assertNotIn("broken", self.acct(0))

    def test_contradictory_status_cannot_authorize_manual_switch(self):
        before, target = self.seed_au()
        self.clear_calls()
        self.behavior(per_email={U: {"status_stdout": f"Signed in as {U}.",
                                    "status_stderr": "You are not logged into Antigravity.",
                                    "status_exit_code": 0,
                                    "usage_stderr": "timeout"}})
        r = self.run_swap("use", U, ok=False)
        self.assertEqual(r.returncode, 1)
        self.assertIn("状态互相矛盾", r.stderr)
        self.assertIn("已恢复", r.stderr)
        self.assert_no_switch(before)
        self.assertEqual(self.calls_in("live"), [USAGE, STATUS])
        self.assertEqual(self.acct(1)["files"], target)
        self.assertNotIn("broken", self.acct(1))
        self.assertEqual(self.acct(1)["last_kind"], "other")

        # 明确是第三方的未登录消息不否定主账号的成功。
        self.behavior(per_email={U: {"status_stdout": f"Signed in as {U}.",
                                    "status_stderr": "Not signed in to MCP server foo.",
                                    "status_exit_code": 0}})
        self.run_swap("list")
        self.run_swap("use", U)
        self.assertEqual(self.live_files(), target)
        self.run_swap("use", A)
        self.assertEqual(self.live_files(), before)


class RejectionPersistenceTest(LaneBase):
    def seed_three(self):
        before, target = self.seed_au()
        self.run_swap("add", stdin=B + "\n")
        quota = {A: {"gemini-5h": 0}, U: {"gemini-5h": 0, "gemini-weekly": .95}, B: {"gemini-weekly": .8}}
        self.set_quota(**quota)
        pool = self.pool()
        for i, cached in ((1, .95), (2, .8)):
            rec = pool["accounts"][i]
            rec["checked_at"] = S.now_iso()
            rec["usage"]["buckets"]["gemini-weekly"]["remaining"] = cached
        self.write_pool(pool)
        self.clear_calls()
        return before, target

    def fail_rejection(self, *, after_replace):
        # 自动切换只有三次存池：本轮查询 A、切前复查 A、写 U 的拒绝结果。
        replace = os.replace
        count = 0

        def inject(src, dst, *args, **kwargs):
            nonlocal count
            if dst == self.pool_path:
                count += 1
                if count == 3:
                    if after_replace:
                        replace(src, dst, *args, **kwargs)
                    raise OSError(errno.EIO, "rejection persistence fault")
            return replace(src, dst, *args, **kwargs)

        with mock.patch("os.replace", inject):
            msg = self.auto(min_dwell=0)
        self.assertEqual(count, 3)
        return msg

    def test_unwritten_rejection_forces_fresh_isolated_query_after_restart(self):
        before, target = self.seed_three()
        msg = self.fail_rejection(after_replace=False)
        self.assertIn("没能把这次的结果记进账号池", msg)
        self.assert_no_switch(before)
        self.assertEqual(self.calls_in("live"), [USAGE, USAGE, STATUS, USAGE])
        self.assertEqual(self.acct(1)["files"], target)
        self.assertEqual(S.effective_remaining(self.acct(1)["usage"], "gemini"), .95)

        self.clear_calls()
        # 新 CLI 进程，不能依赖内存；旧缓存的时间故意仍然很新。
        r = self.run_swap("auto", "--once")
        self.assertIn(f"已切换到 #3 {B}", r.stdout)
        self.assertNotIn(f"切到 #2 {U} 没成", r.stdout)
        self.assertEqual(self.calls_in("iso"), [USAGE])
        self.assertEqual(self.calls_in("live"), [USAGE, USAGE, STATUS, USAGE])
        self.assertEqual(self.live_files(), self.acct(2)["files"])
        self.assertEqual(S.effective_remaining(self.acct(1)["usage"], "gemini"), 0)
        self.assertNotIn("live_rejects", self.acct(1))
        self.assertIn("last_txn", self.pool())
        self.assertFalse(self.journal_exists())
        self.run_swap("list")
        self.run_swap("use", A)
        self.assertEqual(self.live_files(), before)

    def test_published_rejection_is_not_reported_as_unwritten(self):
        before, target = self.seed_three()
        msg = self.fail_rejection(after_replace=True)
        self.assertIn("读回账号池", msg)
        self.assertIn("结果已经在池里", msg)
        self.assertNotIn("没能把这次的结果记进账号池", msg)
        self.assert_no_switch(before)
        self.assertEqual(self.calls_in("live"), [USAGE, USAGE, STATUS, USAGE])
        self.assertEqual(self.acct(1)["files"], target)
        self.assertEqual(self.acct(1)["live_rejects"], 1)
        self.assertEqual(S.effective_remaining(self.acct(1)["usage"], "gemini"), 0)
        self.clear_calls()
        self.assertIn(f"已切换到 #3 {B}", self.run_swap("auto", "--once").stdout)
        self.assertEqual(self.calls_in("iso"), [])
        self.assertEqual(self.calls_in("live"), [USAGE, USAGE, STATUS, USAGE])
        self.run_swap("list")
        self.run_swap("use", A)
        self.assertEqual(self.live_files(), before)


class PauseLaunchTest(LaneBase):
    def test_pause_gate_covers_actual_spawn_but_not_wait(self):
        self.seed_au()
        self.clear_calls()
        popen = subprocess.Popen
        states = []

        def gate_is_held():
            with open(S.gate_path(), "rb") as f:
                try:
                    fcntl.flock(f, fcntl.LOCK_EX | fcntl.LOCK_NB)
                except BlockingIOError:
                    return True
                return False

        class Probe(popen):
            def __init__(proc, *args, **kwargs):
                states.append(("spawn", gate_is_held()))
                super().__init__(*args, **kwargs)

            def communicate(proc, *args, **kwargs):
                states.append(("wait", gate_is_held()))
                return super().communicate(*args, **kwargs)

        with mock.patch.object(subprocess, "Popen", Probe):
            self.assertIn("够用", self.auto())
        self.assertEqual(states, [("spawn", True), ("wait", False)])
        self.assertEqual(self.calls_in("live"), [USAGE])
        self.assertEqual(self.acct(0)["last_kind"], "ok")
        self.assertFalse(self.journal_exists())

    def test_pause_returning_between_decision_and_spawn_prevents_that_spawn(self):
        before, _ = self.seed_au()
        pool = self.pool()
        for where in ("current", "initial", "rerank", "outgoing"):
            with self.subTest(where=where):
                self.write_pool(pool)
                self.put(LEGACY, before[LEGACY])
                if self.exists(os.path.relpath(S.pause_path(), self.home)):
                    self.run_swap("resume")
                self.set_quota(**{A: {"gemini-5h": 0}})
                self.behavior(refresh_on_usage=where == "current")
                self.backdate([1], {"current": 0, "initial": 1000, "rerank": 70, "outgoing": 0}[where])
                self.clear_calls()
                real = S._run_agy
                fired = []

                def pause_before_launch(args, h=None, **kwargs):
                    if self.calls_in("live") == ([] if where == "current" else [USAGE]) and not fired:
                        self.assertEqual(args, USAGE)
                        self.assertEqual(h is not None, where in ("initial", "rerank"))
                        self.run_swap("pause")
                        fired.append((self.live_files(), self.pool(), self.agy_calls()))
                    return real(args, h, **kwargs)

                with mock.patch.object(S, "_run_agy", pause_before_launch):
                    msg = self.auto(min_dwell=0)
                self.assertEqual(len(fired), 1)
                self.assertIn("已暂停", msg)
                self.assert_no_switch(before)
                self.assertEqual(self.pool(), fired[0][1])
                self.assertEqual(self.agy_calls(), fired[0][2])
                self.assertEqual(self.leftovers("iso-"), [])
                self.assertEqual(self.leftovers("kept-iso-"), [])
                self.run_swap("resume")
        self.behavior()
        self.assertIn(f"已切换到 #2 {U}", self.run_swap("auto", "--once").stdout)
        self.run_swap("list")
        self.run_swap("use", A)
        self.assertEqual(self.live_files(), before)


class DecisionReplayTest(LaneBase):
    def test_five_round_unavailable_and_recovered_scenarios(self):
        before, target = self.seed_au()
        baseline = self.pool()
        now = S.now_utc().replace(microsecond=0)
        baseline["accounts"][1]["checked_at"] = (now - dt.timedelta(seconds=901)).isoformat()
        low_a = {"gemini-5h": 0}
        low_u = {"gemini-5h": 0}
        net = {"usage_stderr": "dial tcp: timeout"}
        auth = {"usage_stderr": 'oauth2: "invalid_grant"'}
        missing = {"omit_buckets": ["gemini-5h"]}
        # v = 现场 usage，i = 隔离 usage，s = 切入验证 status（括号里是同一轮）。
        for name, quota, behavior, expected, switch in (
            ("both low", {A: low_a, U: low_u}, {}, ["vi", "v", "v", "v", "vi"], False),
            ("both auth", {}, {A: auth, U: auth}, ["vi", "v", "v", "v", "v"], False),
            ("current network", {}, {A: net}, ["v"] * 5, False),
            ("current unknown", {}, {A: missing}, ["v"] * 5, False),
            ("candidate network", {A: low_a}, {U: net}, ["vi"] * 5, False),
            ("candidate unknown", {A: low_a}, {U: missing}, ["vi", "v", "v", "v", "vi"], False),
            ("current auth", {}, {A: auth}, ["vivsv", "v", "v", "v", "v"], True),
            ("invalid record", {A: low_a}, {}, ["v"] * 5, False),
        ):
            with self.subTest(name=name):
                self.apply_live(before)
                self.write_pool(baseline)
                if name == "invalid record":
                    self.set_pooled(1, cred(B), rel=UNIFIED)
                self.set_quota(**quota)
                self.behavior(per_email=behavior)
                observed = []
                for second in (0, 300, 600, 900, 1200):
                    self.clear_calls()
                    with mock.patch.object(S, "now_utc", return_value=now + dt.timedelta(seconds=second)):
                        self.auto()
                    observed.append("".join("i" if c["home"] != self.home else "s" if c["args"] == STATUS else "v"
                                            for c in self.agy_calls()))
                self.assertEqual(observed, expected)
                self.assertEqual(self.live_files(), target if switch else before)
                self.assertFalse(self.journal_exists())
                self.assertEqual("last_txn" in self.pool(), switch)

    def test_initial_query_can_age_into_one_on_the_spot_recheck(self):
        before, target = self.seed_au()
        self.run_swap("add", stdin=B + "\n")
        self.backdate([1, 2], 1000)
        self.set_quota(**{A: {"gemini-5h": 0}, U: {"gemini-weekly": .95}, B: {"gemini-weekly": .8}})
        self.clear_calls()
        real = S.query_account
        order = []

        def age_first_while_checking_second(pool, i):
            order.append(i)
            q = real(pool, i)
            if i == 2:
                pool["accounts"][1]["checked_at"] = (S.now_utc() - dt.timedelta(seconds=70)).isoformat()
            return q

        with mock.patch.object(S, "query_account", age_first_while_checking_second):
            msg = self.auto(min_dwell=0)
        self.assertEqual(order, [1, 2, 1])  # 常规初查不是「当场再查」
        self.assertIn(f"已切换到 #2 {U}", msg)
        self.assertEqual(self.calls_in("iso"), [USAGE, USAGE, USAGE])
        self.assertEqual(self.calls_in("live"), [USAGE, USAGE, STATUS, USAGE])
        self.assertEqual(self.live_files(), target)
        self.assertFalse(self.journal_exists())
        self.run_swap("use", A)
        self.assertEqual(self.live_files(), before)

    def test_recheck_does_not_record_unreadable_rejection_as_unwritten(self):
        before, _ = self.seed_au()
        self.set_quota(**{A: {"gemini-5h": 0}, U: {"gemini-5h": 0}})
        self.backdate([1], 0)
        self.clear_calls()
        real_save = S.save_pool
        real_load = S.load_pool
        rejected = False

        def save(pool):
            nonlocal rejected
            if pool["accounts"][1].get("live_rejects"):
                rejected = True
                raise OSError(errno.EIO, "reject write failed")
            real_save(pool)

        def load():
            if rejected:
                raise OSError(errno.EIO, "reject readback failed")
            return real_load()

        with mock.patch.object(S, "load_pool", load), mock.patch.object(S, "save_pool", save):
            msg = self.auto(min_dwell=0)
        self.assertIn("不能确认", msg)
        self.assertNotIn("没能把这次的结果记进账号池", msg)
        self.assert_no_switch(before)
        self.assertEqual(self.calls_in("live"), [USAGE, USAGE, STATUS, USAGE])
        self.assertIs(self.acct(1)["auto_recheck"], True)


class BackupTest(LaneBase):
    def test_switch_saves_orphan_attachments_without_calling_them_a_login(self):
        self.set_live(cred(U))
        self.run_swap("save")
        target = self.acct(0)["files"]
        os.unlink(self.path(LEGACY))
        self.put(SESSION, "old session only")
        self.put(SCOPE, "old scope only")
        before = self.live_files()
        self.clear_calls()
        r = self.run_swap("use", U)
        self.assertIn("没有主登录", r.stdout)
        self.assertIn("已另存", r.stdout)
        self.assertEqual(self.live_files(), target)
        self.assertEqual([x["files"] for x in self.read_backups()], [before])
        self.assertEqual(self.emails(), [U])
        self.assertEqual(self.calls_in("live"), [STATUS, USAGE])
        self.assertFalse(self.journal_exists())
        self.run_swap("list")
        self.assertEqual(self.live_files(), target)
        self.assertEqual(self.acct(0)["files"], target)
