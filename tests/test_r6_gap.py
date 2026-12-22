"""第六轮补漏：只用临时 HOME 和仓库的 fake_agy。"""
from datetime import timedelta
import json
import os
from pathlib import Path
import signal
import unittest
from unittest import mock

from test_agyswap import A, B, C, LEGACY, UNIFIED, SESSION, SCOPE, Base, S, cred

A_FILES = {LEGACY: json.dumps(cred(A)), SCOPE: "A-scope"}
B_FILES = {UNIFIED: json.dumps(cred(B, unified=True)), SESSION: "B-session"}
C_FILES = {LEGACY: json.dumps(cred(C)), SCOPE: "C-scope"}
USAGE = ["usage", "--json"]
STATUS = ["login", "--status"]


class Round6Gaps(Base):
    def setUp(self):
        super().setUp()
        self.addCleanup(signal.signal, signal.SIGTERM, signal.getsignal(signal.SIGTERM))
        self.behavior = self.path("behavior.json")
        env = mock.patch.dict(os.environ, {"FAKE_AGY_BEHAVIOR": self.behavior})
        env.start()
        self.addCleanup(env.stop)
        self.configure_fake()
        self.clear_calls()

    def configure_fake(self, **per_email):
        Path(self.behavior).write_text(json.dumps({"refresh_on_usage": False, "per_email": per_email}))

    def seed_accounts(self, *accounts):
        S.save_pool({"version": S.POOL_VERSION, "accounts": [S.new_account(e, f) for e, f in accounts]})
        S.apply_exact(self.home, A_FILES)

    def check_cli(self, *argv, code=0):
        rc, out, err = self.call(*argv)
        self.assertEqual(rc, code, (out, err))
        self.assertNotIn("意外错误", err)
        return out + err

    def assert_call_log(self, home, *commands):
        self.assertEqual(self.agy_calls(), [{"home": home, "args": args} for args in commands])

    def assert_imported(self, i, files):
        account = self.acct(i)
        self.assertEqual(account["files"], files)
        self.assertIs(account["check_ok"], True)
        self.assertEqual(account["last_kind"], "ok")
        # 验证时间取查询那一刻，检查时间取记账那一刻：是同一次检查，但中间可能刚好跨秒
        import datetime as _dt
        gap = (_dt.datetime.fromisoformat(account["checked_at"])
               - _dt.datetime.fromisoformat(account["verified_at"])).total_seconds()
        self.assertTrue(0 <= gap <= 5, (account["verified_at"], account["checked_at"]))

    def assert_isolated_import_calls(self):
        calls = self.agy_calls()
        self.assertEqual([call["args"] for call in calls], [STATUS, USAGE])
        iso = Path(calls[0]["home"])
        self.assertEqual(calls[1]["home"], str(iso))
        self.assertEqual(iso.parent, Path(self.data_dir))
        self.assertFalse(iso.exists())

    def test_switch_backs_up_conflicting_or_invalid_outgoing_login_without_query(self):
        for kept in ({**A_FILES, LEGACY: json.dumps(cred(A, rt="older-A"))}, C_FILES):
            with self.subTest(kept=kept):
                self.seed_accounts((A, kept), (B, B_FILES))
                original = self.acct(0)
                existing_backups = set(self.leftovers("replaced-"))
                self.clear_calls()
                self.check_cli("use", B)

                self.assertEqual(self.live_files(), B_FILES)
                self.assertFalse(self.journal_exists())
                self.assertEqual(self.emails(), [A, B])
                self.assertEqual(self.acct(0), original)
                self.assert_imported(1, B_FILES)
                self.assertTrue(self.pool()["last_txn"])
                self.assert_call_log(self.home, STATUS, USAGE)
                new_backups = set(self.leftovers("replaced-")) - existing_backups
                self.assertEqual(len(new_backups), 1)
                backup = Path(self.data_dir, next(iter(new_backups)))
                self.assertEqual(json.loads(backup.read_text())["files"], A_FILES)

    def test_import_recovers_switch_left_during_isolated_verification(self):
        self.seed_accounts((A, A_FILES), (B, B_FILES))
        original = self.pool()["accounts"]
        src = self.path("source")
        S.apply_exact(src, C_FILES)
        real_query = S.query_usage

        def leave_half_switch(h=None):
            q = real_query(h)
            if h is not None:
                # 验证不持池锁：另一条命令这时可以放入 B 后中止，未交账。
                with S.pool_lock():
                    self.make_journal(A_FILES, B, B_FILES)
                    S.apply_exact(self.home, B_FILES)
            return q

        with mock.patch.object(S, "query_usage", leave_half_switch):
            self.check_cli("add", "--from", src)

        self.assertEqual(self.live_files(), A_FILES)
        self.assertEqual(S.snapshot(src).files, C_FILES)
        self.assertFalse(self.journal_exists())
        self.assertNotIn("last_txn", self.pool())
        self.assertEqual(self.emails(), [A, B, C])
        self.assertEqual(self.pool()["accounts"][:2], original)
        self.assert_imported(2, C_FILES)
        self.assert_isolated_import_calls()

    def test_import_unmarks_only_the_explicitly_readded_login(self):
        self.seed_accounts((A, A_FILES), (B, B_FILES))
        self.check_cli("rm", A, "-y")
        (a_mark,) = self.pool()["unmanaged"]
        S.apply_exact(self.home, B_FILES)
        self.check_cli("rm", B, "-y")
        first, b_mark = self.pool()["unmanaged"]
        self.assertEqual(first, a_mark)
        self.assertNotEqual(a_mark, b_mark)
        src = self.path("source")
        S.apply_exact(src, A_FILES)

        self.check_cli("add", "--from", src)

        self.assertEqual(self.pool()["unmanaged"], [b_mark])
        self.assertEqual(self.emails(), [A])
        self.assert_imported(0, A_FILES)
        self.assertEqual(self.live_files(), B_FILES)
        self.assertEqual(S.snapshot(src).files, A_FILES)
        self.assertFalse(self.journal_exists())
        self.assert_isolated_import_calls()

    # （当初标过 expectedFailure；后来按「形状变了就再读一次确认」改了 query_account，现在是回归测试。）
    def test_isolated_query_does_not_drop_session_on_one_false_enoent(self):
        # 5c 乙1 A：隔离 HOME 的 session 实际存在，只有查完额度后的那一次 lstat 报不存在。
        # 修正前返回 0，却用缺少 session 的快照覆盖了池记录。
        self.seed_accounts((A, A_FILES), (B, B_FILES))
        real_lstat = os.lstat
        missed = []

        def lstat_one_false_absence(path, *args, **kw):
            st = real_lstat(path, *args, **kw)
            if not missed and Path(path).is_absolute():
                iso = os.fspath(path).removesuffix("/" + SESSION)
                if iso != os.fspath(path) and Path(iso).name.startswith("iso-"):
                    missed.append(Path(iso))
                    raise FileNotFoundError(path)
            return st

        with mock.patch.object(S.os, "lstat", lstat_one_false_absence):
            self.check_cli("list", "-r")

        self.assertEqual(len(missed), 1)
        self.assertEqual(self.agy_calls(), [{"home": self.home, "args": USAGE},
                                           {"home": str(missed[0]), "args": USAGE}])
        self.assertEqual(self.live_files(), A_FILES)
        self.assertFalse(self.journal_exists())
        self.assertEqual(self.acct(1)["files"], B_FILES, "一次假缺失不能从池里抹掉 session")

    def test_interrupt_second_target_call_after_first_updated_a_file(self):
        self.seed_accounts((A, A_FILES), (B, B_FILES))
        original_target = self.acct(1)
        self.configure_fake(**{B: {"write_scope_on_usage": "B-usage-scope"}})
        real_run = S._run_agy

        def interrupt_after_target_usage(args, *rest, **kw):
            if args == USAGE and self.live_files().get(UNIFIED) == B_FILES[UNIFIED]:
                # status 已收进 seen，第二次查询实际启动并又改了同一文件。
                self.assertEqual(self.live_files(), {**B_FILES, SCOPE: "B-status-scope"})
                result = real_run(args, *rest, **kw)
                self.assertEqual(result.returncode, 0)
                self.assertEqual(self.live_files(), {**B_FILES, SCOPE: "B-usage-scope"})
                raise KeyboardInterrupt
            result = real_run(args, *rest, **kw)
            if args == STATUS:
                # fake_agy 的 status 不刷新附件，在已启动的调用边界模拟此效果。
                self.put(SCOPE, "B-status-scope")
            return result

        with mock.patch.object(S, "_run_agy", interrupt_after_target_usage):
            self.check_cli("use", B, code=130)

        self.assertEqual(self.live_files(), A_FILES)
        self.assertFalse(self.journal_exists())
        self.assert_imported(0, A_FILES)
        self.assert_pending_target(1, original_target)
        self.assert_call_log(self.home, USAGE, STATUS, USAGE)

    def test_pause_after_active_query_prevents_preparing_stale_candidate_copy(self):
        self.seed_accounts((A, A_FILES), (B, B_FILES))
        self.set_quota(**{A: {"gemini-5h": 0}, B: {"gemini-5h": .80}})
        self.check_cli("list", "-r")
        pool = self.pool()
        # 2 分钟：常规扫描用缓存，挑中后原本必须当场重查。
        pool["accounts"][1]["checked_at"] = (S.now_utc() - timedelta(minutes=2)).isoformat()
        self.write_pool(pool)
        self.clear_calls()
        real_query = S.query_usage

        def pause_after_active(h=None):
            q = real_query(h)
            if h is None:
                self.check_cli("pause")
            return q

        msg, prepared = self.run_pausing_auto(pause_after_active)

        self.assertEqual(self.agy_calls(), [{"home": self.home, "args": USAGE}])
        self.assert_pause_only(msg, pool["accounts"][1:])
        self.assertEqual(prepared, [], "暂停已成功返回，不能再为 B 当场重查准备登录副本")

    def test_pause_after_first_isolated_query_prevents_preparing_next_copy(self):
        self.seed_accounts((A, A_FILES), (B, B_FILES), (C, C_FILES))
        self.set_quota(**{A: {"gemini-5h": 0}, B: {"gemini-5h": .80}})
        unchecked_c = self.acct(2)
        real_query = S.query_usage

        def pause_after_first_other(h=None):
            q = real_query(h)
            if h is not None:
                self.check_cli("pause")
            return q

        msg, prepared = self.run_pausing_auto(pause_after_first_other)

        calls = self.agy_calls()
        self.assertEqual([call["args"] for call in calls], [USAGE, USAGE])
        self.assertEqual(calls[0]["home"], self.home)
        self.assertNotEqual(calls[1]["home"], self.home)
        self.assert_imported(1, B_FILES)  # 已启动的 B 查询仍照实记账
        self.assert_pause_only(msg, [unchecked_c])
        self.assertEqual(prepared, [calls[1]["home"]], "只准备了 B 的副本，不能再为 C 建目录")

    def test_pause_between_outgoing_preflight_and_spawn_blocks_recheck(self):
        self.seed_accounts((A, A_FILES), (B, B_FILES))
        self.set_quota(**{A: {"gemini-5h": 0}, B: {"gemini-5h": .80}})
        self.check_cli("list", "-r")
        cached_b = self.acct(1)
        self.clear_calls()
        real_run = S._run_agy
        paused = []

        def pause_before_second_live_spawn(args, h=None, **kw):
            if args == USAGE and h is None and self.agy_calls():
                # 两道预检都过去了，但复查的子进程还没创建。
                self.check_cli("pause")
                paused.append(True)
            return real_run(args, h, **kw)

        with mock.patch.object(S, "_run_agy", pause_before_second_live_spawn):
            msg = self.check_cli("auto", "--once")

        self.assertEqual(paused, [True], "测试必须在切前复查的启动边界暂停")
        self.assert_call_log(self.home, USAGE)
        self.assert_pause_only(msg, [cached_b])

    def run_pausing_auto(self, query):
        prepared = []
        real_mkdtemp = S.tempfile.mkdtemp

        def record_directory(*args, **kw):
            path = real_mkdtemp(*args, **kw)
            if Path(path).parent == Path(self.data_dir) and Path(path).name.startswith("iso-"):
                prepared.append(path)
            return path

        with (mock.patch.object(S, "query_usage", query),
              mock.patch.object(S.tempfile, "mkdtemp", record_directory)):
            msg = self.check_cli("auto", "--once")
        self.assertTrue(all(not Path(p).exists() for p in prepared))
        return msg, prepared

    def assert_pause_only(self, msg, tail_accounts):
        self.assertIn("已暂停", msg)
        self.assertEqual(Path(S.pause_path()).read_text(), "forever")
        self.assertEqual(self.live_files(), A_FILES)
        self.assertFalse(self.journal_exists())
        pool = self.pool()
        self.assertNotIn("last_txn", pool)
        self.assertNotIn("last_switch_at", pool)
        self.assertEqual(pool["accounts"][-len(tail_accounts):], tail_accounts)
        self.assert_imported(0, A_FILES)
        self.assertEqual(self.acct(0)["usage"]["buckets"]["gemini-5h"]["remaining"], 0)
