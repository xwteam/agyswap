"""第三轮审查点名的问题的回归测试：切换事务、撤回、提交点、暂停关口、删号。

约定和 test_agyswap.py 一样：每个用例一个临时 HOME，假 agy。
这里的用例都是「按规矩该怎样」写的，不是照着代码现状写的；规矩见 agyswap.py 顶部和 docs/PLAN-0.5.md。
"""
import base64
import contextlib
import datetime
import errno
import fcntl
import io
import json
import os
import stat
import subprocess
import sys
import threading
import time
from pathlib import Path
import unittest
from unittest import mock

from crashkit import run_and_exit_at

from test_agyswap import A, AGYSWAP, B, C, LEGACY, SCOPE, SESSION, UNIFIED, Base, S, cred

U = "u@new.com"


class TxnBase(Base):
    """现场：a 的老登录 + a 的 scope；池：#1 a（老登录）、#2 u（新版登录 + 空 session）。都验证过。"""

    def seed_au(self):
        self.set_live(cred(A))
        self.put(SCOPE, "A-scope")
        self.run_swap("save")
        self.run_swap("add", stdin=U + "\n")
        self.assertEqual(self.emails(), [A, U])
        self.assertEqual(self.acct(0)["files"][SCOPE], "A-scope")
        return dict(self.live_files()), dict(self.acct(1)["files"])

    def stable_usage(self):
        """真跑 fake agy 查额度，但不刷新文件，以便逐字节核对。"""
        self.put("stable-usage.json", '{"refresh_on_usage": false}')
        path = self.path("stable-usage.json")
        self.env["FAKE_AGY_BEHAVIOR"] = path
        os.environ["FAKE_AGY_BEHAVIOR"] = path

    def crashed(self, before, target, **live):
        """留下一份没提交的切换记录（a → u），并把现场摆成 live 指定的样子（None = 没有这个文件）。"""
        j = self.make_journal(before, U, target)
        for rel, content in live.items():
            if content is None:
                with contextlib.suppress(FileNotFoundError):
                    os.unlink(self.path(rel))
            else:
                self.put(rel, content)
        return j

    def empty_pool(self):
        """手写切换记录的用例要配一个合法的账号池（不带这次的 last_txn）：池缺失现在算「不知道提交没有」，不再当成没提交。"""
        os.makedirs(self.data_dir, exist_ok=True)
        with open(self.pool_path, "w", encoding="utf-8") as f:
            json.dump({"version": S.POOL_VERSION, "accounts": []}, f)

    def rt(self, rel=LEGACY):
        return json.loads(self.read(rel))["token"]["refresh_token"]

    def assert_back_to(self, before):
        """现场回到了切换前：文件一个不多一个不少，令牌是同一次登录，附属文件一个字节不差。
        （令牌文件本身不逐字节比：撤回之后 list 还会查一次额度，假 agy 会像真的一样刷新访问令牌。）"""
        now = self.live_files()
        self.assertEqual(sorted(now), sorted(before))
        self.assertTrue(S.same_login(now, before))
        for rel in S.AUX_FILES:
            self.assertEqual(now.get(rel), before.get(rel), rel)


# ======================================================================== 甲1：完整邮箱不能猜成别的号

class ExactEmailTest(Base):
    def test_full_email_never_falls_back_to_substring(self):
        self.set_live(cred("usample@demo.example"))
        self.run_swap("save")
        self.set_live(cred(B))
        self.run_swap("save")
        r = self.run_swap("use", "sample@demo.example", ok=False)
        self.assertIn("没有 sample@demo.example", r.stderr)
        self.assertEqual(self.live_email(), B, "写了一个池里没有的完整邮箱，绝不能切到名字相近的另一个号")
        self.assertFalse(self.journal_exists())

    def test_fragments_still_work(self):
        self.set_live(cred("usample@demo.example"))
        self.run_swap("save")
        self.set_live(cred(B))
        self.run_swap("save")
        self.run_swap("use", "usamp")
        self.assertEqual(self.live_email(), "usample@demo.example")
        self.run_swap("use", "@y.com")  # 不是完整邮箱（@ 前面没东西），仍按片段找
        self.assertEqual(self.live_email(), B)

    def test_rm_interactive_does_not_guess_either(self):
        self.set_live(cred("usample@demo.example"))
        self.run_swap("save")
        r = self.run_swap("rm", "sample@demo.example", stdin="y\n", ok=False)
        self.assertIn("没有 sample@demo.example", r.stderr)
        self.assertEqual(self.emails(), ["usample@demo.example"])

    def test_rm_interactive_accepts_a_unique_fragment_but_yes_does_not(self):
        self.set_live(cred(A))
        self.run_swap("save")
        before = self.live_files()
        self.clear_calls()
        refused = self.run_swap("rm", "a@", "-y", ok=False)
        self.assertEqual(refused.returncode, 1)
        self.assertIn("完整邮箱", refused.stderr)
        self.assertEqual(self.emails(), [A])
        removed = self.run_swap("rm", "a@", stdin="y\n")
        self.assertIn(f"已从池里删掉 {A}", removed.stdout)
        self.assertEqual(self.emails(), [])
        self.assertEqual(self.live_files(), before)
        self.assertEqual(self.agy_calls(), [])
        self.assertFalse(self.journal_exists())


# ======================================================================== 提交点：账号池里的 last_txn

class CommitPointTest(TxnBase):
    def test_success_records_txn_id_and_clears_journal(self):
        self.seed_au()
        self.run_swap("use", "2")
        self.assertEqual(self.live_email(), U)
        self.assertIn("last_txn", self.pool())
        self.assertIn("last_switch_at", self.pool())
        self.assertFalse(self.journal_exists())

    def test_error_after_pool_file_was_replaced_keeps_the_switch(self):
        """丙4：最后一次存池，文件已经换上去了，随后（同步目录时）才报错。
        账号池里已经记着这次切换 → 切换算数，不能再把现场撤回去留下一个对不上的账。"""
        self.seed_au()
        real = S.atomic_write

        def replaced_then_fails(path, data):
            real(path, data)
            if path == S.pool_path() and b"last_txn" in (data if isinstance(data, bytes) else data.encode()):
                raise OSError(28, "No space left on device")

        with mock.patch.object(S, "atomic_write", replaced_then_fails):
            rc, _out, err = self.call("use", "2")
        self.assertEqual(rc, 1, "收尾出了错要照实报")
        self.assertIn("已切换到", err)
        self.assertNotIn("已恢复", err)
        self.assertEqual(self.live_email(), U, "已经提交的切换不能撤")
        self.assertIn("last_switch_at", self.pool())
        self.assertTrue(self.journal_exists(), "记录留给下次运行清")
        r = self.run_swap("list")
        self.assertIn("已经做完", r.stdout)
        self.assertNotIn("不算数", r.stdout)
        self.assertEqual(self.live_email(), U)
        self.assertFalse(self.journal_exists())

    def test_error_before_pool_file_was_replaced_undoes_the_switch(self):
        self.seed_au()
        real = S.atomic_write

        def fails_before_replace(path, data):
            if path == S.pool_path() and b"last_txn" in (data if isinstance(data, bytes) else data.encode()):
                raise OSError(28, "No space left on device")
            real(path, data)

        before_live = self.live_files()
        with mock.patch.object(S, "atomic_write", fails_before_replace):
            rc, _out, err = self.call("use", "2")
        self.assertEqual(rc, 1)
        self.assertIn("已恢复", err)
        self.assertEqual(self.live_email(), A)
        self.assertEqual(self.live_files()[SCOPE], before_live[SCOPE])
        self.assertNotIn("last_switch_at", self.pool(), "没提交的切换不能在池里留下「换过号」的时间")
        self.assertNotIn("last_txn", self.pool())
        self.assertFalse(self.journal_exists())

    def test_crash_after_commit_before_clearing_journal_is_reported_as_done(self):
        """丁6：池已经记好账、只差清记录时进程没了 —— 下次要说「已经做完」，不能说「没验证没记账」。"""
        self.seed_au()
        with mock.patch.object(S, "clear_journal", side_effect=SystemExit(9)):
            with self.assertRaises(SystemExit):
                self.call("use", "2")
        self.assertTrue(self.journal_exists())
        self.assertEqual(self.live_email(), U)
        out = json.loads(self.run_swap("list", "--json").stdout)
        self.assertIn("已经做完", out["warnings"][0])
        self.assertEqual(out["active"], U)
        self.assertFalse(self.journal_exists())

    def test_previous_commit_id_does_not_commit_the_next_switch(self):
        before, target = self.seed_au()
        self.stable_usage()
        self.run_swap("use", U)
        pool = self.pool()
        j = self.make_journal(target, A, before)
        self.assertNotEqual(pool["last_txn"], j["id"])
        S.apply_exact(self.home, before)
        self.clear_calls()
        rc, out, err = self.call("recover")
        self.assertEqual(rc, 0, err)
        self.assertIn("已恢复", out)
        self.assertEqual(self.live_files(), target)
        self.assertEqual(self.pool(), pool)
        self.assertEqual(self.agy_calls(), [])
        self.assertFalse(self.journal_exists())
        self.set_quota(**{U: {"gemini-weekly": 0.61}})
        self.run_swap("list")
        self.assertEqual(self.acct(1)["files"], target)
        self.assertEqual(self.weekly(1), 0.61)
        self.run_swap("use", A)
        self.assertEqual(self.live_files(), before)
        self.assertNotEqual(self.pool()["last_txn"], pool["last_txn"])

    def test_interrupt_after_commit_replace_reports_the_commit_and_never_undoes(self):
        before, target = self.seed_au()
        self.stable_usage()
        replace, sync = os.replace, S._fsync_dir
        commits = []

        def record_replace(src, dst):
            replace(src, dst)
            if dst == self.pool_path and self.pool().get("last_txn"):
                commits.append(self.pool()["last_txn"])

        def interrupt(d):
            if d == self.data_dir and commits:
                raise KeyboardInterrupt
            sync(d)

        self.clear_calls()
        with mock.patch.object(os, "replace", record_replace), mock.patch.object(S, "_fsync_dir", interrupt):
            rc, out, err = self.call("use", U)
        self.assertEqual(rc, 130, out + err)
        self.assertIn(f"已切换到 #2 {U}，账也记好了", out)
        self.assertIn("被打断", out)
        self.assertEqual(commits, [S.load_journal()["id"]])
        self.assertEqual(self.pool()["last_txn"], commits[0])
        self.assertEqual(self.live_files(), target)
        self.assertEqual(self.acct(1)["files"], target)
        self.assertEqual([c["args"] for c in self.agy_calls()],
                         [["usage", "--json"], ["login", "--status"], ["usage", "--json"]])
        r = self.run_swap("list")
        self.assertIn("已经做完", r.stdout)
        self.assertEqual(self.live_files(), target)
        self.assertFalse(self.journal_exists())
        self.run_swap("use", A)
        self.assertEqual(self.live_files(), before)

    def test_failure_to_clear_journal_does_not_fail_a_committed_switch(self):
        self.seed_au()
        with mock.patch.object(S, "clear_journal", side_effect=OSError(5, "Input/output error")):
            rc, out, _err = self.call("use", "2")
        self.assertEqual(rc, 0, "已经提交了，切换算数")
        self.assertIn("已切换到", out)
        self.assertIn("下次运行会清", out)
        self.assertEqual(self.live_email(), U)
        self.run_swap("list")
        self.assertFalse(self.journal_exists())


# ======================================================================== 没提交的切换一律不算数

class UncommittedIsUndoneTest(TxnBase):
    def test_target_left_in_place_by_a_crash_is_taken_out_again(self):
        """丙3：目标已经放好、还没验证完进程就没了。下次运行不能把它当成切成了留着。"""
        before, target = self.seed_au()
        self.crashed(before, target, **{LEGACY: None, SCOPE: None, UNIFIED: target[UNIFIED], SESSION: ""})
        self.assertEqual(self.live_email(), U)
        r = self.run_swap("list")
        self.assertIn("不算数", r.stdout)
        self.assertIn("已恢复", r.stdout)
        self.assert_back_to(before)
        self.assertFalse(self.journal_exists())
        self.assertNotIn("last_switch_at", self.pool())

    def test_auto_does_not_stay_on_a_rejected_target_after_a_crash(self):
        """两个号都是 0%：自动切换放入目标、查到它也是 0%，正要撤回时进程被杀。下一轮必须回到原号。"""
        before, target = self.seed_au()
        self.set_quota(**{A: {"gemini-5h": 0}, U: {"gemini-5h": 0}})
        self.crashed(before, target, **{LEGACY: None, SCOPE: None, UNIFIED: target[UNIFIED], SESSION: ""})
        r = self.run_swap("auto", "--once")
        self.assertEqual(self.live_email(), A)
        self.assertIn("不算数", r.stdout)
        self.assertFalse(self.journal_exists())

    def test_old_aux_file_left_by_a_crash_is_not_credited_to_the_target(self):
        """乙3：切到一半，a 的令牌已拿走、a 的 scope 还没拿走时进程没了。
        下次运行要撤回到 a；u 的池记录里绝不能多出 a 的 scope。"""
        before, target = self.seed_au()
        self.crashed(before, target, **{LEGACY: None, UNIFIED: target[UNIFIED], SESSION: ""})
        self.assertEqual(self.read(SCOPE), "A-scope")
        self.run_swap("list")
        self.assert_back_to(before)
        self.assertNotIn(SCOPE, self.acct(1)["files"], "a 的附属文件不能记到 u 头上")
        self.assertFalse(self.journal_exists())

    def test_every_prefix_of_the_apply_sequence_rolls_back_exactly(self):
        """真实放入路径：每步记账之后、动手之前被硬杀；检查磁盘步数、已完成前缀及下次撤回。"""
        before, target = self.seed_au()
        self.put("beh.json", '{"refresh_on_usage": false}')
        self.env["FAKE_AGY_BEHAVIOR"] = self.path("beh.json")
        for src, dst, email, paths in ((before, target, U, [UNIFIED, LEGACY, SESSION, SCOPE]),
                                       (target, before, A, [LEGACY, UNIFIED, SESSION, SCOPE])):
            for step in range(5):
                with self.subTest(to=email, step=step):
                    S.apply_exact(self.home, src)
                    self.clear_calls()
                    r = run_and_exit_at(["use", email], self.env, "write_journal", nth=step + 1, when="after")
                    self.assertEqual(r.returncode, 77, r.stderr)
                    j = S.load_journal()
                    self.assertEqual(j["step"], step)
                    self.assertNotIn("undone", j)
                    want = dict(src)
                    for rel in paths[:max(0, step - 1)]:
                        if rel in dst:
                            want[rel] = dst[rel]
                        else:
                            want.pop(rel)
                    self.assertEqual(self.live_files(), want)
                    self.assertEqual(self.agy_calls(), [{"home": self.home, "args": ["usage", "--json"]}])
                    self.assertNotIn("last_txn", self.pool())
                    rc, _out, err = self.call("recover")
                    self.assertEqual(rc, 0, err)
                    self.assertEqual(self.live_files(), src)
                    self.assertFalse(self.journal_exists())

    def test_forward_does_not_replace_an_identical_aux_file(self):
        self.seed_au()
        pool = self.pool()
        pool["accounts"][1]["files"][SCOPE] = "A-scope"
        self.write_pool(pool)
        # 持有旧 inode，避免替换后恰好重用编号。相同内容再写一遍也违反「不碰」。
        self.clear_calls()
        with open(self.path(SCOPE), encoding="utf-8") as fd:
            inode = os.fstat(fd.fileno()).st_ino
            rc, out, err = self.call("use", "2")
            self.assertEqual(rc, 0, err)
            self.assertEqual(os.stat(self.path(SCOPE)).st_ino, inode)
            self.assertEqual(fd.read(), "A-scope")
        self.assertIn("已切换到", out)
        self.assertEqual(self.live_files(), self.acct(1)["files"])
        self.assertIn("last_txn", self.pool())
        self.assertFalse(self.journal_exists())
        self.assertEqual(len(self.agy_calls()), 3)

    def test_every_prefix_of_the_rollback_sequence_can_be_resumed(self):
        """每个撤回进度写盘后、动手前硬杀一次；下次运行接着撤。"""
        before, target = self.seed_au()
        paths = [SESSION, SCOPE, LEGACY, UNIFIED]
        for n in range(1, 5):
            with self.subTest(announced=n):
                S.apply_exact(self.home, target)
                j = self.make_journal(before, U, target)
                self.clear_calls()
                r = run_and_exit_at(["recover"], self.env, "write_journal", nth=n, when="after")
                self.assertEqual(r.returncode, 77, r.stderr)
                self.assertEqual(S.load_journal(), dict(j, undone=paths[:n]))
                want = dict(target)
                for rel in paths[:n - 1]:
                    if rel in before:
                        want[rel] = before[rel]
                    else:
                        want.pop(rel)
                self.assertEqual(self.live_files(), want)
                rc, _out, err = self.call("recover")
                self.assertEqual(rc, 0, err)
                self.assertEqual(self.live_files(), before)
                self.assertFalse(self.journal_exists())
                self.assertEqual(self.agy_calls(), [])


# ======================================================================== 撤回只动自己放进去的

class RollbackTouchesOnlyOursTest(TxnBase):
    def test_logged_out_afterwards_is_left_alone(self):
        before, target = self.seed_au()
        self.crashed(before, target, **{LEGACY: None, SCOPE: None})
        r = self.run_swap("list")
        self.assertIn("没登录", r.stdout)
        self.assertEqual(self.live_files(), {})
        self.assertFalse(self.journal_exists())

    def test_new_aux_file_is_not_deleted_when_nobody_was_or_is_logged_in(self):
        """丁2：切换前没登录、现在也没登录，后来多出来的附属文件不是我们的，不能删。"""
        _before, target = self.seed_au()
        S.apply_exact(self.home, {})
        self.make_journal({}, U, target)
        self.put(SCOPE, "later")
        self.run_swap("list")
        self.assertEqual(self.live_files(), {SCOPE: "later"})
        self.assertFalse(self.journal_exists())

    def test_a_complete_third_login_is_left_alone(self):
        before, target = self.seed_au()
        self.crashed(before, target, **{LEGACY: json.dumps(cred(C)), SCOPE: "C-scope"})
        r = self.run_swap("list")
        self.assertIn(C, r.stdout)
        self.assertEqual(self.live_email(), C)
        self.assertEqual(self.read(SCOPE), "C-scope")
        self.assertFalse(self.journal_exists())

    def test_unparseable_token_file_is_not_mistaken_for_a_third_login(self):
        """丁1：认不出的主文件不是「另一个完整的登录」。不能动它，更不能把切换记录清掉。"""
        before, target = self.seed_au()
        self.crashed(before, target, **{LEGACY: None, UNIFIED: "{"})
        r = self.run_swap("list", ok=False)
        self.assertIn("agyswap recover", r.stderr)
        self.assertEqual(self.read(UNIFIED), "{")
        self.assertTrue(self.journal_exists())

    def test_two_unrelated_logins_are_not_mistaken_for_a_third_login(self):
        before, target = self.seed_au()
        self.crashed(before, target, **{LEGACY: json.dumps(cred(C)),
                                        UNIFIED: json.dumps(cred("d@w.com", unified=True))})
        self.run_swap("list", ok=False)
        self.assertTrue(self.journal_exists())
        self.assertEqual(json.loads(self.read(LEGACY))["id_token_email"], C)

    def test_refreshed_and_migrated_before_login_with_touched_scope_is_stuck(self):
        before, target = self.seed_au()
        newer = json.dumps(cred(A, access="newer", unified=True))
        j = self.crashed(before, target, **{LEGACY: None, UNIFIED: newer, SCOPE: "new-scope"})
        pool = self.pool()
        self.clear_calls()
        rc, _out, err = self.call("list")
        self.assertEqual(rc, 1)
        self.assertIn(SCOPE, err)
        self.assertIn("分不清", err)
        self.assertEqual(self.live_files(), {UNIFIED: newer, SCOPE: "new-scope"})
        self.assertEqual(j["step"], 4)
        self.assert_hold(j, SCOPE)
        self.assertEqual(self.pool(), pool)
        self.assertEqual(self.agy_calls(), [])

    def test_refreshed_and_migrated_before_login_with_no_steps_is_left_alone(self):
        before, target = self.seed_au()
        newer = json.dumps(cred(A, access="newer", unified=True))
        self.make_journal(before, U, target, step=0)
        os.unlink(self.path(LEGACY))
        self.put(UNIFIED, newer)
        self.put(SCOPE, "new-scope")
        pool = self.pool()
        self.clear_calls()
        rc, out, err = self.call("recover")
        self.assertEqual(rc, 0, err)
        self.assertNotIn("已恢复", out)
        self.assertEqual(self.live_files(), {UNIFIED: newer, SCOPE: "new-scope"})
        self.assertFalse(self.journal_exists())
        self.assertEqual(self.pool(), pool)
        self.assertEqual(self.agy_calls(), [])

    def test_rollback_keeps_a_newer_copy_of_the_before_login(self):
        """切了一半（两边令牌都在），其间切换前那个号自己刷新过：撤回时留着现场这份新的。"""
        before, target = self.seed_au()
        newer = json.dumps(cred(A, access="newer"))
        self.crashed(before, target, **{LEGACY: newer, UNIFIED: target[UNIFIED], SESSION: ""})
        expected = {LEGACY: newer, SCOPE: "A-scope"}
        self.clear_calls()
        self.run_swap("recover")
        self.assertEqual(self.live_files(), expected, "撤回不能拿旧快照盖掉现场更新的那一份")
        self.assertEqual(self.agy_calls(), [])
        self.assertFalse(self.journal_exists())
        self.stable_usage()
        self.set_quota(**{A: {"gemini-weekly": 0.42}})
        self.run_swap("list")
        self.assertEqual(self.agy_calls(), [{"home": self.home, "args": ["usage", "--json"]}])
        self.assertEqual(self.acct(0)["files"], expected)
        self.assertEqual(self.weekly(0), 0.42)
        self.assertTrue(self.acct(0)["check_ok"])
        self.run_swap("use", U)
        self.assertEqual(self.live_files(), target)
        self.run_swap("use", A)
        self.assertEqual(self.live_files(), expected)
        self.assertFalse(self.journal_exists())

    def test_half_switched_with_unknown_scope_preserves_both_tokens_and_record(self):
        before, target = self.seed_au()
        j = self.crashed(before, target, **{UNIFIED: target[UNIFIED], SESSION: "", SCOPE: "external scope"})
        live = {**before, **target, SCOPE: "external scope"}
        pool = self.pool()
        self.clear_calls()
        rc, out, err = self.call("recover")
        self.assertEqual(rc, 1, out + err)
        self.assertIn(SCOPE, out)
        self.assertEqual(self.live_files(), live)
        self.assert_hold(j, SCOPE)
        self.assertEqual(self.pool(), pool)
        self.assertEqual(self.agy_calls(), [])

    def test_foreign_aux_file_next_to_the_target_blocks_automatic_rollback(self):
        """现场是目标的令牌，但附属文件既不是切换前的、也不是我们放的：分不清归谁，不动，留给人。"""
        before, target = self.seed_au()
        self.crashed(before, target, **{LEGACY: None, UNIFIED: target[UNIFIED], SESSION: "", SCOPE: "whose?"})
        was = self.live_files()
        r = self.run_swap("list", ok=False)
        self.assertIn("分不清", r.stderr)
        self.assertEqual(self.live_files(), was)
        self.assertTrue(self.journal_exists())

    def _forward_guard_conflict(self, rel, step, change):
        before, target = self.seed_au()
        self.stable_usage()
        original = self.acct(1)
        self.clear_calls()
        run = S._run_ops
        hits = []
        plan = [(UNIFIED, target[UNIFIED]), (LEGACY, None), (SESSION, ""), (SCOPE, None)]

        def race(h, ops, expect):
            if h == self.home and expect == before and ops == [(rel, None)]:
                hits.append((S.load_journal(), self.live_files()))
                change()
            return run(h, ops, expect)

        with mock.patch.object(S, "_run_ops", side_effect=race) as ops:
            rc, out, err = self.call("use", "2")
        self.assertEqual(len(hits), 1)
        j, live = hits[0]
        self.assertEqual((j["step"], j["before"], j["target_files"]), (step, before, target))
        self.assertNotIn("verifying", j)
        self.assertEqual([c.args[1] for c in ops.call_args_list], [[op] for op in plan[:step]])
        self.assertEqual(rc, 1, out + err)
        self.assertIn(rel, err)
        self.assertIn("agyswap recover", err)
        self.assertNotIn("已恢复", out + err)
        self.assert_hold({**j, "skip": rel}, SCOPE)
        self.assertEqual(self.acct(0)["files"], before)
        self.assert_pending_target(1, original)
        self.assertEqual(self.agy_calls(), [{"home": self.home, "args": ["usage", "--json"]}])
        return before, target, live

    def test_forward_guard_trip_on_aux_file_is_not_overwritten_by_undo(self):
        """陌生 scope 不能覆盖，也不能在撤回后交给原号。"""
        before, target, live = self._forward_guard_conflict(SCOPE, 4, lambda: self.put(SCOPE, "new"))
        self.assertEqual(live, {**target, SCOPE: before[SCOPE]})
        self.assertEqual(self.live_files(), {**target, SCOPE: "new"})

    def test_forward_guard_trip_on_externally_removed_token_is_not_put_back(self):
        """别人拿走原令牌，不替他补回；撤掉新版令牌又会留下原号的 scope，整组停住。"""
        before, target, live = self._forward_guard_conflict(LEGACY, 2, lambda: os.unlink(self.path(LEGACY)))
        self.assertEqual(live, {**before, UNIFIED: target[UNIFIED]})
        self.assertEqual(self.live_files(), {UNIFIED: target[UNIFIED], SCOPE: before[SCOPE]})

    def test_rollback_stops_when_a_file_changes_under_it(self):
        """乙1：撤回前看过现场，真要动手时现场又变了（换成了 c）：停下，c 不能被盖掉，记录留着。"""
        before, target = self.seed_au()
        self.crashed(before, target, **{LEGACY: None, SCOPE: None, UNIFIED: target[UNIFIED], SESSION: ""})
        real = S._run_ops
        c_login = json.dumps(cred(C, unified=True))

        def c_appears_first(h, ops, expect):
            if h == self.home and expect is not None:
                self.put(UNIFIED, c_login)
            return real(h, ops, expect)

        with mock.patch.object(S, "_run_ops", c_appears_first):
            rc, _out, err = self.call("list")
        self.assertEqual(rc, 1)
        self.assertIn("agyswap recover", err)
        self.assertEqual(self.read(UNIFIED), c_login, "后来出现的登录不能被撤回盖掉")
        self.assertTrue(self.journal_exists())

    def test_in_process_undo_also_stops_when_a_third_login_appears(self):
        """乙1 的第三条路径：验证没过、当场撤回，撤回动手前现场换成了 c。"""
        self.seed_au()
        real = S._run_ops
        c_login = json.dumps(cred(C, unified=True))
        injected = []

        def c_appears_before_undo(h, ops, expect):
            j = S.load_journal()
            if j and j.get("undone") == [SESSION] and not injected:
                injected.append((j["step"], ops))
                self.put(UNIFIED, c_login)
            return real(h, ops, expect)

        with mock.patch.object(S, "login_status", return_value=("out", None, "Not signed in.")), \
                mock.patch.object(S, "_run_ops", c_appears_before_undo):
            rc, _out, err = self.call("use", "2")
        self.assertEqual(injected, [(4, [(SESSION, None)])])
        self.assertEqual(rc, 1)
        self.assertEqual(self.live_files(), {LEGACY: self.acct(0)["files"][LEGACY], UNIFIED: c_login, SCOPE: "A-scope"})
        self.assertEqual(S.load_journal()["undone"], [SESSION, SCOPE, LEGACY, UNIFIED])
        self.assertNotIn("last_txn", self.pool())
        self.assertIn("agyswap recover", err)

    def test_aux_file_rewritten_by_agy_during_our_own_verification_is_undone(self):
        """验证目标时 agy（以目标的身份）自己改写了 scope：那是目标登录的一部分，撤回时要恢复成切换前的。"""
        before, _target = self.seed_au()
        self.set_quota(**{U: {"gemini-5h": 0}})
        os.environ["FAKE_AGY_BEHAVIOR"] = self.path("beh.json")
        self.put("beh.json", json.dumps({"per_email": {U: {"write_scope_on_usage": "U-scope"}}}))
        cfg, _ = S.load_config()
        self.set_quota(**{A: {"gemini-5h": 0}, U: {"gemini-5h": 0}})
        pool = self.pool()
        pool["accounts"][1]["checked_at"] = S.now_iso()  # 缓存说 u 还有额度，实际已经是 0
        self.write_pool(pool)
        msg = S.auto_cycle(dict(cfg, min_dwell=0))
        self.assertIn("实际只剩", msg)
        self.assertEqual(self.live_email(), A)
        self.assertEqual(self.read(SCOPE), "A-scope")
        self.assertFalse(self.exists(UNIFIED))
        self.assertFalse(self.journal_exists())
        self.assertEqual(self.rt(), json.loads(before[LEGACY])["token"]["refresh_token"])


    def test_equal_aux_and_later_unattempted_aux_are_never_reverted(self):
        # SESSION 两边原本相同；SCOPE 计划会写，但尚未走到。外部把 SCOPE 写得恰好等于目标，不代表归我们。
        before = {LEGACY: json.dumps(cred(A)), SESSION: "", SCOPE: "before"}
        target = {UNIFIED: json.dumps(cred(U, unified=True)), SESSION: "", SCOPE: "target"}
        self.empty_pool()
        j = self.make_journal(before, U, target, step=2)
        live = {UNIFIED: target[UNIFIED], SESSION: "external", SCOPE: "target"}
        S.apply_exact(self.home, live)
        pool = self.pool()
        self.clear_calls()
        with mock.patch.object(S, "_run_ops", wraps=S._run_ops) as ops:
            rc, out, err = self.call("recover")
        self.assertEqual(rc, 1, out + err)
        self.assertNotIn("已恢复", out + err)
        ops.assert_not_called()
        self.assertEqual(self.live_files(), live)
        self.assert_hold(j, SESSION, SCOPE)
        self.assertEqual(self.pool(), pool)
        self.assertEqual(self.agy_calls(), [])

    def test_shared_login_rollback_only_considers_attempted_paths(self):
        before = {LEGACY: json.dumps(cred(A)), UNIFIED: json.dumps(cred(U, unified=True)), SCOPE: "before"}
        target = {UNIFIED: json.dumps(cred(U, unified=True, access="target")), SESSION: "", SCOPE: "target"}
        self.empty_pool()
        for step in (2, 4):
            with self.subTest(step=step):
                j = self.make_journal(before, U, target, step=step)
                live = {UNIFIED: target[UNIFIED], SCOPE: "external"}
                S.apply_exact(self.home, live)
                self.clear_calls()
                rc, out, err = self.call("recover")
                self.assertEqual(rc, 0 if step == 2 else 1, (out, err))
                if step == 2:
                    self.assertEqual(self.live_files(), {**before, SCOPE: "external"})
                    self.assertFalse(self.journal_exists())
                    self.assertNotIn("已恢复", out)
                else:
                    self.assertEqual(self.live_files(), live)
                    self.assert_hold(j, SCOPE)
                    self.assertIn(SCOPE, out)
                    self.assertIn("分不清", out)
                self.assertEqual(self.agy_calls(), [])

    def test_rollback_eio_after_first_write_resumes_without_wrong_files_in_pool(self):
        before, target = self.seed_au()
        self.stable_usage()
        S.apply_exact(self.home, target)
        j = self.make_journal(before, U, target)
        pool = self.pool()
        self.clear_calls()
        real = os.replace
        failed = []

        def replace(src, dst):
            if dst == self.path(SCOPE):
                failed.append((self.live_files(), S.load_journal()["undone"]))
                raise OSError(errno.EIO, "scope replace failed")
            return real(src, dst)

        with mock.patch.object(os, "replace", replace):
            rc, out, err = self.call("recover")
        partial = {UNIFIED: target[UNIFIED]}
        self.assertEqual(failed, [(partial, [SESSION, SCOPE])])
        self.assertEqual(rc, 1, out + err)
        self.assertIn("scope replace failed", out)
        self.assertEqual(self.live_files(), partial)
        self.assertEqual(S.load_journal(), {**j, "undone": [SESSION, SCOPE]})
        self.assertEqual(self.pool(), pool)
        self.assertEqual(self.agy_calls(), [])

        self.set_quota(**{A: {"gemini-weekly": 0.56}})
        self.run_swap("list")
        self.assertEqual(self.live_files(), before)
        self.assertEqual(self.acct(0)["files"], before)
        self.assertEqual(self.weekly(0), 0.56)
        self.assertEqual(self.acct(1), pool["accounts"][1])
        self.assertFalse(self.journal_exists())
        self.assertEqual(self.agy_calls(), [{"home": self.home, "args": ["usage", "--json"]}])
        self.run_swap("use", U)
        self.assertEqual(self.live_files(), target)
        self.run_swap("use", A)
        self.assertEqual(self.live_files(), before)

    def test_already_undone_scope_changed_back_to_target_is_not_reverted_again(self):
        before, target = self.seed_au()
        self.make_journal(before, U, target)
        S.apply_exact(self.home, target)
        r = run_and_exit_at(["recover"], self.env, "write_journal", nth=3, when="after")
        self.assertEqual(r.returncode, 77, r.stderr)
        j = S.load_journal()
        self.assertEqual(j["undone"], [SESSION, SCOPE, LEGACY])
        self.assertEqual(self.read(SCOPE), "A-scope")
        os.unlink(self.path(SCOPE))  # 已经撤好的文件被外部改成「目标那份不存在」
        live, pool = self.live_files(), self.pool()
        self.clear_calls()
        rc, out, err = self.call("recover")
        self.assertEqual(rc, 1, err)
        self.assertIn(SCOPE, out)
        self.assertIn("分不清", out)
        self.assertEqual(self.live_files(), live)
        self.assert_hold(j, SCOPE)
        self.assertEqual(self.pool(), pool)
        self.assertEqual(self.agy_calls(), [])

    def test_no_pending_verification_does_not_claim_external_aux_write(self):
        self.seed_au()
        target_before = self.acct(1)
        real_save = S.save_pool
        injected = []
        self.clear_calls()

        def fail_commit(pool):
            if "last_txn" in pool:
                j = S.load_journal()
                injected.append((j, self.live_files()))
                self.put(SCOPE, "external-after-verify")
                raise OSError(28, "injected failure")
            real_save(pool)

        with mock.patch.object(S, "save_pool", fail_commit):
            rc, _out, err = self.call("use", "2")
        self.assertEqual(len(injected), 1)
        j, verified = injected[0]
        self.assertEqual((j["step"], j["verifying"]), (4, True))
        self.assertEqual(j["target_files"], target_before["files"])
        self.assertEqual(rc, 1)
        self.assertIn(SCOPE, err)
        self.assertIn("分不清", err)
        self.assertEqual(set(verified), {UNIFIED, SESSION})
        self.assertEqual(self.live_email(), U)
        self.assertEqual(self.live_files(), {**verified, SCOPE: "external-after-verify"})
        self.assertEqual(self.read(SESSION), "")
        self.assertNotIn("undone", j)
        self.assert_hold(j, SCOPE)
        self.assertEqual(self.acct(0)["files"], j["before"])
        self.assert_pending_target(1, target_before)
        self.assertEqual([entry["args"] for entry in self.agy_calls()],
                         [["usage", "--json"], ["login", "--status"], ["usage", "--json"]])


# ======================================================================== 人工恢复

class ManualRecoverTest(TxnBase):
    def stuck(self):
        before, target = self.seed_au()
        self.crashed(before, target, **{LEGACY: json.dumps(cred(C)), UNIFIED: target[UNIFIED], SESSION: ""})
        return before, target

    def test_restore_stops_if_live_changes_after_the_backup(self):
        """乙1：--restore 先另存现场再恢复；另存之后现场又变了，就不能照着旧快照盖。"""
        self.stuck()
        real = S.backup_files
        d_login = json.dumps(cred("d@w.com"))

        def someone_logs_in_during_backup(files, why, **extra):
            path = real(files, why, **extra)
            self.put(LEGACY, d_login)
            return path

        with mock.patch.object(S, "backup_files", someone_logs_in_during_backup):
            rc, _out, err = self.call("recover", "--restore")
        self.assertEqual(rc, 1)
        self.assertIn("又被别的程序改了", err)
        self.assertEqual(self.read(LEGACY), d_login)
        self.assertTrue(self.journal_exists())

    def test_restore_checks_the_result_byte_for_byte(self):
        before, _target = self.stuck()
        with mock.patch.object(S, "apply_exact", lambda *a, **k: None):
            rc, _out, err = self.call("recover", "--restore")
        self.assertEqual(rc, 1)
        self.assertIn("核对不上", err)
        self.assertTrue(self.journal_exists())
        self.run_swap("recover", "--restore")
        self.assertEqual(self.live_files(), before)

    def test_two_bad_records_kept_in_the_same_second_do_not_overwrite_each_other(self):
        """乙9：同一秒里连着了结两份读不了的记录，两份都得原样留着。"""
        self.seed_au()
        jpath = os.path.join(self.data_dir, "switch-journal.json")
        for text in ("first", "second"):
            with open(jpath, "w", encoding="utf-8") as f:
                f.write(text)
            self.run_swap("recover", "--discard")
        kept = self.leftovers("switch-journal.json.bad-")
        self.assertEqual(len(kept), 2)
        texts = sorted(open(os.path.join(self.data_dir, n), encoding="utf-8").read() for n in kept)
        self.assertEqual(texts, ["first", "second"], "留下来的必须是原样的内容，不是空文件")

    def test_committed_record_is_just_cleared_even_with_restore(self):
        """这次切换其实已经提交了：recover 不管带什么参数，都只清记录，不去把现场改回切换前。"""
        before, target = self.seed_au()
        self.run_swap("use", "2")
        pool = self.pool()
        self.make_journal(before, U, target, id=pool["last_txn"])
        r = self.run_swap("recover", "--restore")
        self.assertIn("已经做完", r.stdout)
        self.assertEqual(self.live_email(), U)
        self.assertFalse(self.journal_exists())


    def test_recover_explains_partial_rollback_instead_of_claiming_no_change(self):
        before, target = self.seed_au()
        self.make_journal(before, U, target)
        S.apply_exact(self.home, target)
        real = S._run_ops
        self.clear_calls()

        def fail_on_scope(h, ops, expect):
            if ops == [(SCOPE, "A-scope")]:
                raise OSError(5, "injected scope write failure")
            return real(h, ops, expect)

        with mock.patch.object(S, "_run_ops", fail_on_scope):
            rc, out, err = self.call("recover")
        self.assertEqual(rc, 1, err)
        self.assertIn("自动的办法没能了结", out)
        self.assertIn("injected scope write failure", out)
        self.assertNotIn("没有动它", out)
        self.assertEqual(self.live_files(), {UNIFIED: target[UNIFIED]})
        self.assertEqual(S.load_journal()["undone"], [SESSION, SCOPE])
        self.assertEqual(self.agy_calls(), [])


# ======================================================================== 切换记录的校验（乙6）

class JournalValidationTest(TxnBase):
    def bad(self, mutate):
        before, target = self.seed_au()
        S.apply_exact(self.home, target)  # 现场是完整的 u
        j = S.new_journal(before, U, target)
        mutate(j)
        with open(os.path.join(self.data_dir, "switch-journal.json"), "w", encoding="utf-8") as f:
            json.dump(j, f)
        was = self.live_files()
        self.clear_calls()
        r = self.run_swap("list", ok=False)
        self.assertEqual(r.returncode, 1)
        self.assertIn("内容不合格", r.stderr)
        self.assertIn("agyswap recover", r.stderr)
        self.assertNotIn("Traceback", r.stderr)
        self.assertEqual(self.agy_calls(), [])
        self.assertEqual(self.live_files(), was, "不合格的记录没有资格指挥恢复，现场一个字节都不能动")
        self.assertTrue(self.journal_exists())
        with open(S.journal_path(), encoding="utf-8") as f:
            self.assertEqual(json.load(f), j)
        os.unlink(S.journal_path())  # 下一条子用例从干净现场开始

    def test_target_email_must_match_target_files(self):
        self.bad(lambda j: j.update(target_email=C))

    def test_version_must_be_this_one(self):
        self.bad(lambda j: j.pop("v"))

    def test_old_format_with_undo_flag_is_refused(self):
        def old(j):
            j.pop("v")
            j.pop("id")
            j["undo"] = True
        self.bad(old)

    def test_id_must_be_a_nonempty_string(self):
        self.bad(lambda j: j.update(id=""))

    def test_oversized_before_content_is_refused_before_touching_anything(self):
        self.bad(lambda j: j["before"].update({LEGACY: " " * (S.MAX_AUTH_FILE + 1)}))

    def test_before_state_must_match_before_files(self):
        self.bad(lambda j: j["before"].update({LEGACY: "garbage"}))  # 记的是 ok，内容却认不出

    def test_unknown_path_is_refused(self):
        self.bad(lambda j: j["before"].update({".ssh/authorized_keys": "x"}))

    def test_invalid_step_type_or_plan_bounds_is_refused(self):
        for step in (-1, 5, True, 1.0, "1", []):
            with self.subTest(step=step):
                self.bad(lambda j: j.update(step=step))

    # （当初标过 expectedFailure：代码改对之后去掉了，现在是回归测试。）
    def test_explicit_null_step_is_not_a_missing_step(self):
        self.bad(lambda j: j.update(step=None))

    def test_invalid_undone_is_refused(self):
        for undone in (None, "scope", [SCOPE, SCOPE], ["not/a/known/file"]):
            with self.subTest(undone=undone):
                self.bad(lambda j: j.update(undone=undone))

    def test_handwritten_record_without_step_and_with_b64_tokens_rolls_back(self):
        before = {LEGACY: json.dumps(cred(A)), SCOPE: "original"}
        target = {UNIFIED: json.dumps(cred(U, unified=True)), SESSION: ""}
        S.apply_exact(self.home, target)

        def b64(files):
            return {rel: {"b64": base64.b64encode(c.encode()).decode()} for rel, c in files.items()}

        self.empty_pool()
        j = self.make_journal(before, U, target)
        del j["step"]
        j["before"], j["target_files"] = b64(before), b64(target)
        self.put(os.path.relpath(S.journal_path(), self.home), json.dumps(j))
        self.clear_calls()
        rc, out, err = self.call("recover")
        self.assertEqual(rc, 0, err)
        self.assertIn("已恢复", out)
        self.assertEqual(self.live_files(), before)
        self.assertFalse(self.journal_exists())
        self.assertEqual(self.agy_calls(), [])

    def test_pool_record_with_oversized_file_is_never_put_into_live(self):
        """池里某条记录的文件大得我们自己都读不回来：不能往现场放。"""
        self.seed_au()
        pool = self.pool()
        pool["accounts"][1]["files"][SCOPE] = " " * (S.MAX_AUTH_FILE + 1)
        self.write_pool(pool)
        was = self.live_files()
        r = self.run_swap("use", "2", ok=False)
        self.assertIn("不对劲", r.stderr)
        self.assertEqual(self.live_files(), was)
        self.assertFalse(self.journal_exists())


# ======================================================================== 丙1：删掉的当前号不会被顺手收回来

class RemovedLiveLoginTest(TxnBase):
    def test_removed_live_login_is_not_readded_when_switching_away(self):
        self.seed_au()
        r = self.run_swap("rm", "1", "-y")
        self.assertIn("不会把它再收进池", r.stdout)
        r = self.run_swap("use", "1")  # 现在池里只有 u，它成了 #1
        self.assertEqual(self.live_email(), U)
        self.assertEqual(self.emails(), [U], "用户明确删掉的号，切走时不能顺手又收回池里")
        self.assertIn("另存到", r.stdout)
        self.assertEqual(len(self.leftovers("replaced-")), 2, "rm 留一份、切走时留一份，都没丢")

    def test_auto_ignores_a_removed_live_login(self):
        self.seed_au()
        self.run_swap("rm", "1", "-y")
        self.run_swap("add", stdin="b@y.com\n")
        self.set_quota(**{A: {"gemini-5h": 0}})
        r = self.run_swap("auto", "--once")
        self.assertIn("自动切换不管它", r.stdout)
        self.assertEqual(self.live_email(), A)

    def test_save_brings_it_back_under_management(self):
        self.seed_au()
        self.run_swap("rm", "1", "-y")
        self.run_swap("save")
        self.assertEqual(self.emails(), [U, A])
        self.assertNotIn("unmanaged", self.pool())
        self.run_swap("use", "1")
        self.assertEqual(self.emails(), [U, A])
        self.assertEqual(self.live_email(), U)

    def test_two_removed_live_logins_stay_out_after_successful_switches(self):
        before, target = self.seed_au()
        self.stable_usage()
        self.run_swap("add", stdin=B + "\n")
        third = self.acct(2)["files"]
        self.run_swap("rm", A, "-y")
        self.run_swap("use", U)
        self.assertEqual(self.live_files(), target)
        self.run_swap("rm", U, "-y")
        self.run_swap("use", B)
        self.assertEqual(len(set(self.pool()["unmanaged"])), 2)
        self.assertEqual(self.emails(), [B])
        self.assertEqual(self.live_files(), third)
        self.assertFalse(self.journal_exists())

        # 旧会话把最早删掉的登录写回现场，auto 和后来手动切走都不能收回它。
        S.apply_exact(self.home, before)
        self.clear_calls()
        r = self.run_swap("auto", "--once")
        self.assertIn("自动切换不管它", r.stdout)
        self.assertEqual(self.agy_calls(), [])
        self.run_swap("use", B)
        self.assertEqual(self.emails(), [B])
        self.assertEqual(self.live_files(), third)
        self.assertFalse(self.journal_exists())

    def test_rm_same_email_different_login_does_not_mark_the_pooled_generation(self):
        _, target = self.seed_au()
        self.stable_usage()
        self.set_live(cred(A, rt="different-login"))
        live = self.live_files()
        self.clear_calls()
        removed = self.run_swap("rm", A, "-y")
        self.assertNotIn("它就是 agy 现在登录的号", removed.stdout)
        self.assertNotIn("unmanaged", self.pool())
        self.assertEqual(self.live_files(), live)
        self.assertEqual(self.agy_calls(), [])
        self.run_swap("use", U)
        self.assertEqual(self.emails(), [U, A], "被删的是池里旧代际，不是现场刚登录的这一份")
        self.assertEqual(self.acct(1)["files"], {LEGACY: live[LEGACY]})
        backup, = self.leftovers("replaced-unadopted-")
        self.assertEqual(json.loads(Path(self.data_dir, backup).read_bytes())["files"], live)
        self.assertEqual(self.live_files(), target)

    def test_removing_a_non_live_account_leaves_no_mark(self):
        self.seed_au()
        self.run_swap("rm", "2", "-y")
        self.assertNotIn("unmanaged", self.pool())


# ======================================================================== 丙2：暂停和「开始动手」的先后

class PauseGateTest(TxnBase):
    def low_au(self):
        self.seed_au()
        self.set_quota(**{A: {"gemini-5h": 0}})

    def test_pause_during_outgoing_recheck_stops_the_switch(self):
        """自动切换正在复查原号（还没写切换记录）时按了暂停：pause 返回之后不能再开始切换。"""
        self.low_au()
        cfg, _ = S.load_config()
        real = S.query_usage
        n = {"live": 0}

        def pause_on_second_live_query(h=None):
            q = real(h)
            if h is None:
                n["live"] += 1
                if n["live"] == 2:  # 第一次是本轮查当前号，第二次是 do_switch 里切走前的复查
                    self.run_swap("pause")
            return q

        with mock.patch.object(S, "query_usage", pause_on_second_live_query):
            msg = S.auto_cycle(dict(cfg, min_dwell=0))
        self.assertEqual(n["live"], 2)
        self.assertIn("暂停", msg)
        self.assertEqual(self.live_email(), A)
        self.assertFalse(self.journal_exists())
        self.assertNotIn("last_switch_at", self.pool())

    def test_pause_after_recovery_gate_stops_first_live_query(self):
        before, _ = self.seed_au()
        pool = self.pool()
        self.clear_calls()
        real = S.switch_gate
        hits = []

        @contextlib.contextmanager
        def pause_after_releasing_gate():
            with real():
                yield
            self.run_swap("pause")
            hits.append(True)

        with mock.patch.object(S, "switch_gate", pause_after_releasing_gate):
            rc, out, err = self.call("auto", "--once")
        self.assertEqual(rc, 0, err)
        self.assertEqual(hits, [True])
        self.assertIn("暂停", out)
        self.assertEqual(self.agy_calls(), [])
        self.assertEqual(self.live_files(), before)
        self.assertEqual(self.pool(), pool)
        self.assertFalse(self.journal_exists())

    def test_pause_after_current_usage_stops_stale_candidate_query(self):
        before, _ = self.seed_au()
        self.stable_usage()
        self.set_quota(**{A: {"gemini-5h": 0}})
        pool = self.pool()
        pool["accounts"][1].pop("checked_at")
        self.write_pool(pool)
        self.clear_calls()
        real = S.query_usage

        def pause(h=None):
            result = real(h)
            if h is None:
                self.run_swap("pause")
            return result

        with mock.patch.object(S, "query_usage", pause):
            rc, out, err = self.call("auto", "--once")
        self.assertEqual(rc, 0, err)
        self.assertIn("暂停", out)
        self.assertEqual(self.agy_calls(), [{"home": self.home, "args": ["usage", "--json"]}])
        self.assertEqual(self.acct(0)["usage"]["buckets"]["gemini-5h"]["remaining"], 0)
        self.assertEqual(self.acct(1), pool["accounts"][1])
        self.assertEqual(self.live_files(), before)
        self.assertFalse(self.journal_exists())

    def test_pause_while_waiting_for_the_pool_lock_skips_recovery_too(self):
        """自动切换在等账号池的锁时按了暂停：拿到锁之后连上次没做完的切换也不处理。"""
        before, target = self.seed_au()
        self.crashed(before, target, **{UNIFIED: target[UNIFIED]})  # 切了一半
        was = self.live_files()
        cfg, _ = S.load_config()
        real = S.pool_lock

        @contextlib.contextmanager
        def pause_while_waiting(wait=None):
            self.run_swap("pause")
            with real(wait):
                yield

        with mock.patch.object(S, "pool_lock", pause_while_waiting):
            msg = S.auto_cycle(cfg)
        self.assertIn("暂停", msg)
        self.assertEqual(self.live_files(), was)
        self.assertTrue(self.journal_exists())
        self.assertEqual([c for c in self.agy_calls() if c["args"][0] == "usage"][2:], [],
                         "暂停后不该再查额度（前两次是 seed 时 save 和 add 查的）")

    def test_pause_waits_for_a_switch_that_is_about_to_write_its_journal(self):
        """pause 和自动切换「看暂停 + 写切换记录」用同一把小锁：对方拿着锁时 pause 要等。"""
        self.seed_au()
        entered, release = threading.Event(), threading.Event()

        def hold():
            with S.switch_gate():
                entered.set()
                release.wait(10)

        t = threading.Thread(target=hold)
        t.start()
        self.assertTrue(entered.wait(5))
        p = subprocess.Popen([sys.executable, AGYSWAP, "pause"], env=self.env,
                             stdout=subprocess.PIPE, stderr=subprocess.PIPE, text=True)
        time.sleep(0.8)
        self.assertIsNone(p.poll(), "关口被占着的时候 pause 不能先返回")
        self.assertIsNone(S.paused_until())
        release.set()
        t.join()
        self.assertEqual(p.wait(10), 0)
        p.stdout.close()
        p.stderr.close()
        self.assertEqual(S.paused_until(), "forever")

    def test_switch_already_journaled_when_pause_returns_is_completed(self):
        """切换记录已经写下之后才按的暂停：这一次做完。"""
        self.low_au()
        cfg, _ = S.load_config()
        real = S._run_ops
        paused = []
        self.clear_calls()

        def pause_before_first_write(h, ops, expect):
            if h == self.home and expect is not None and not paused:
                j = S.load_journal()
                self.assertEqual(j["step"], 1)
                self.assertEqual(self.live_files(), j["before"])
                self.run_swap("pause")
                self.assertEqual(S.paused_until(), "forever")
                paused.append(j["id"])
            return real(h, ops, expect)

        with mock.patch.object(S, "_run_ops", pause_before_first_write):
            msg = S.auto_cycle(dict(cfg, min_dwell=0))
        self.assertEqual(len(paused), 1)
        self.assertIn("已切换到", msg)
        self.assertEqual(self.live_files(), self.acct(1)["files"])
        self.assertEqual(self.pool()["last_txn"], paused[0])
        self.assertFalse(self.journal_exists())
        self.assertEqual(S.paused_until(), "forever")
        self.assertEqual(self.agy_calls(), [{"home": self.home, "args": args} for args in
                                          (["usage", "--json"], ["usage", "--json"],
                                           ["login", "--status"], ["usage", "--json"])])


# ======================================================================== 丙5 / 丁3：被拒之后

class RejectedAftermathTest(TxnBase):
    def test_failure_to_record_a_rejection_is_reported_and_ends_the_round(self):
        """在拒绝结果的 replace 两边打断写盘：本轮现场相同、磁盘缓存和下一轮决策却不同。"""
        for after in (False, True):
            with self.subTest(after_replace=after):
                self._check_rejected_save_boundary(after)

    def _check_rejected_save_boundary(self, after):
        # 每个子场景用独立池，避免上一轮真实换号影响另一个场景。
        if os.path.exists(self.pool_path):
            os.unlink(self.pool_path)
        self.set_quota()
        self.stable_usage()
        before, _ = self.seed_au()
        self.run_swap("add", stdin=B + "\n")
        self.set_quota(**{A: {"gemini-5h": 0}, U: {"gemini-5h": 0, "gemini-weekly": 0.9}})
        pool = self.pool()
        t0 = S.now_utc()
        for acc in pool["accounts"]:
            acc["checked_at"] = t0.isoformat()
        pool["accounts"][1]["usage"]["buckets"]["gemini-weekly"]["remaining"] = 0.9
        self.write_pool(pool)
        self.clear_calls()
        real_replace, real_fsync = os.replace, S._fsync_dir
        injected = []
        need_dir_failure = False

        def replace(src, dst):
            nonlocal need_dir_failure
            if dst == self.pool_path and not injected:
                pending = json.loads(Path(src).read_text(encoding="utf-8"))
                if pending["accounts"][1].get("live_rejects") == 1:
                    injected.append(pending["accounts"][1])
                    if not after:
                        raise OSError(errno.EIO, "reject replace failed")
                    need_dir_failure = True
            return real_replace(src, dst)

        def fsync_dir(path):
            nonlocal need_dir_failure
            if path == self.data_dir and need_dir_failure:
                need_dir_failure = False
                raise OSError(errno.EIO, "reject dir fsync failed")
            return real_fsync(path)

        with mock.patch.object(os, "replace", replace), mock.patch.object(S, "_fsync_dir", fsync_dir), \
                mock.patch.object(S, "now_utc", return_value=t0):
            msg = S.auto_cycle(dict(S.CONFIG_DEFAULTS, min_dwell=0))
        self.assertEqual(len(injected), 1)
        self.assertTrue(injected[0]["check_ok"])
        self.assertEqual(injected[0]["last_kind"], "ok")
        self.assertEqual(injected[0]["usage"]["buckets"]["gemini-5h"]["remaining"], 0)
        self.assertEqual(injected[0]["files"], pool["accounts"][1]["files"])
        self.assertIn("这次到此为止", msg)
        if not after:
            self.assertIn("没能把这次的结果记进账号池", msg)
        self.assertEqual(self.live_files(), before)
        self.assertFalse(self.journal_exists())
        self.assertNotIn("last_txn", self.pool())
        self.assertEqual(self.acct(2), pool["accounts"][2])
        # 存被拒结果没成时（after=False），自动切换在切走前已经给目标记了 auto_recheck（下一轮必须先在隔离目录重查，
        # 不能再凭旧的高额度直接切过去）；这个标记是第 1 步存进池的，不是被拒结果
        expected = injected[0] if after else dict(pool["accounts"][1], auto_recheck=True)
        self.assertEqual(self.acct(1), expected)
        calls = [["usage", "--json"], ["usage", "--json"], ["login", "--status"], ["usage", "--json"]]
        self.assertEqual(self.agy_calls(), [{"home": self.home, "args": a} for a in calls])
        self.clear_calls()
        # 下轮到缓存应现场复查的时间：未落盘的拒绝结果必须重新查 U，不能拿旧高额度直接切；
        # 已落盘的分支直接略过 U。此处不把紧接着再试同一个低额度 U 的已知缺口写成正向契约。
        with mock.patch.object(S, "now_utc", return_value=t0 + datetime.timedelta(seconds=61)):
            second = S.auto_cycle(dict(S.CONFIG_DEFAULTS, min_dwell=0))
        self.assertIn(f"已切换到 #3 {B}", second)
        self.assertEqual(self.live_files(), self.acct(2)["files"])
        self.assertFalse(self.journal_exists())
        self.assertIn("last_txn", self.pool())
        isolated = [c for c in self.agy_calls() if c["home"] != self.home]
        self.assertEqual(len(isolated), 1 if after else 2)
        self.assertTrue(all(c["args"] == ["usage", "--json"] for c in isolated))
        self.assertEqual([c["args"] for c in self.agy_calls() if c["home"] == self.home], calls)

    def test_low_verified_target_keeps_real_quota_after_rollback(self):
        before, target = self.seed_au()
        self.stable_usage()
        self.set_quota(**{A: {"gemini-5h": 0}, U: {"gemini-5h": 0.03, "gemini-weekly": 0.42}})
        self.clear_calls()
        r = self.run_swap("auto", "--once")
        self.assertIn("实际只剩 3%", r.stdout)
        rec = self.acct(1)
        self.assertEqual(rec["files"], target)
        self.assertTrue(rec["check_ok"])
        self.assertEqual(rec["last_kind"], "ok")
        self.assertEqual(rec["usage"]["buckets"]["gemini-5h"]["remaining"], 0.03)
        self.assertEqual(self.weekly(1), 0.42)
        self.assertEqual(rec["live_rejects"], 1)
        self.assertEqual(self.live_files(), before)
        self.assertNotIn("last_txn", self.pool())
        self.assertFalse(self.journal_exists())
        self.assertEqual([c["args"] for c in self.agy_calls()],
                         [["usage", "--json"], ["usage", "--json"], ["login", "--status"], ["usage", "--json"]])
        self.clear_calls()
        self.run_swap("auto", "--once")
        self.assertEqual(self.agy_calls(), [{"home": self.home, "args": ["usage", "--json"]}])
        self.assertEqual(self.acct(1), rec)
        self.assertEqual(self.live_files(), before)

    def test_rejected_is_only_raised_when_live_is_cleanly_back(self):
        """丁3：验证没过、撤回时发现现场已经是别的登录 —— 那不是「已恢复」，不能抛 Rejected 让人接着试下一个。"""
        self.seed_au()
        real = S._rollback

        def c_logs_in_then_rollback(j, skip=(), seen=None):
            self.set_live(cred(C))
            return real(j, skip=skip, seen=seen)

        pool = S.load_pool()
        with mock.patch.object(S, "login_status", return_value=("out", None, "Not signed in.")), \
                mock.patch.object(S, "_rollback", c_logs_in_then_rollback), S.pool_lock():
            with self.assertRaises(S.SwapError) as cm:
                S.do_switch(pool, 1, self.live_files(), say=lambda _m: None)
        self.assertIs(type(cm.exception), S.Aborted)
        self.assertEqual(self.live_email(), C)
        self.assertFalse(self.journal_exists())

    def test_use_on_current_account_reports_its_last_known_state(self):
        """丁4：`use 当前号` 不查也不写，但不能让人以为「返回 0 = 这个号验证过能用」。"""
        self.seed_au()
        pool = self.pool()
        pool["accounts"][0].update(broken=True, check_ok=False, last_error="invalid_grant")
        self.write_pool(pool)
        raw = open(self.pool_path, "rb").read()
        self.clear_calls()
        r = self.run_swap("use", "1", ok=False)
        self.assertIn("失效", r.stdout)
        self.assertEqual(self.agy_calls(), [])
        self.assertEqual(open(self.pool_path, "rb").read(), raw)


class SwitchInterruptProgressTest(TxnBase):
    def test_interrupt_after_initial_journal_before_any_live_write(self):
        before, _ = self.seed_au()
        self.clear_calls()
        real = S.write_journal
        injected = []

        def interrupted(j):
            real(j)
            injected.append(S.load_journal()["step"])
            raise KeyboardInterrupt

        with mock.patch.object(S, "write_journal", interrupted):
            rc, out, err = self.call("use", "2")
        self.assertEqual(injected, [0])
        self.assertEqual(rc, 130)
        self.assertIn("切换被打断，登录没有变", out + err)
        self.assertEqual(self.live_files(), {**before, LEGACY: self.acct(0)["files"][LEGACY]})
        self.assertFalse(self.journal_exists())
        self.assertNotIn("last_txn", self.pool())
        self.assertEqual(self.agy_calls(), [{"home": self.home, "args": ["usage", "--json"]}])

    def test_system_exit_during_rejected_rollback_is_reported_and_propagates(self):
        self.seed_au()
        self.put("beh.json", json.dumps({"per_email": {U: {"status_exit_code": 2, "status_stdout": "probe failed"}}}))
        os.environ["FAKE_AGY_BEHAVIOR"] = self.path("beh.json")
        self.clear_calls()
        real = S.write_journal
        signal = SystemExit(143)
        output = io.StringIO()

        def interrupt_second_undo(j):
            real(j)
            if j.get("undone") == [SESSION, SCOPE]:
                raise signal

        with mock.patch.object(S, "write_journal", interrupt_second_undo), contextlib.redirect_stdout(output), \
                contextlib.redirect_stderr(output), self.assertRaises(SystemExit) as cm:
            S.main(["use", "2"])
        self.assertIs(cm.exception, signal)
        self.assertIn("撤回又被打断", output.getvalue())
        self.assertIn(S.journal_path(), output.getvalue())
        j = S.load_journal()
        self.assertEqual(j["step"], 4)
        self.assertEqual(j["undone"], [SESSION, SCOPE])
        self.assertEqual(self.live_files(), {UNIFIED: j["target_files"][UNIFIED]})
        self.assertNotIn("last_txn", self.pool())
        self.assertEqual([c["args"] for c in self.agy_calls()], [["usage", "--json"], ["login", "--status"]])
        self.run_swap("recover")
        self.assertEqual(self.live_files(), j["before"])
        self.assertFalse(self.journal_exists())

    def test_interrupt_during_target_usage_keeps_current_call_aux_as_seen(self):
        before, target = self.seed_au()
        self.put("usage.json", json.dumps({"refresh_on_usage": False,
                                           "per_email": {U: {"write_scope_on_usage": "target-during-usage"}}}))
        os.environ["FAKE_AGY_BEHAVIOR"] = self.path("usage.json")
        real = S.query_usage
        target_before = self.acct(1)
        injected = []
        self.clear_calls()

        def interrupt_usage(h=None):
            # 必须真启动假 agy，让它写 scope；在调用已启动、返回现场尚未核对时中断。
            result = real(h)
            if h is None and self.live_email() == U:
                j = S.load_journal()
                injected.append((j["step"], j["verifying"], self.live_files()))
                raise KeyboardInterrupt
            return result

        with mock.patch.object(S, "query_usage", interrupt_usage):
            rc, out, err = self.call("use", "2")
        self.assertEqual(injected, [(4, True, {**target, SCOPE: "target-during-usage"})])
        self.assertEqual(rc, 130)
        self.assertIn("已恢复", out + err)
        self.assertEqual(self.live_files(), before)
        self.assertEqual(self.acct(0)["files"], before)
        self.assert_pending_target(1, target_before)
        self.assertFalse(self.journal_exists())
        self.assertEqual([c["args"] for c in self.agy_calls()],
                         [["usage", "--json"], ["login", "--status"], ["usage", "--json"]])

    def test_interrupt_recording_rejected_result_is_reported_after_exact_rollback(self):
        self.seed_au()
        target_before = self.acct(1)
        self.clear_calls()
        real = S.save_pool
        injected = []

        def interrupt_rejection(pool):
            if pool["accounts"][1].get("live_rejects") == 1:
                injected.append(self.live_files())
                raise KeyboardInterrupt
            real(pool)

        with mock.patch.object(S, "save_pool", interrupt_rejection), \
                mock.patch.object(S, "login_status", return_value=("error", None, "probe failed")) as status:
            rc, out, err = self.call("use", "2")
        status.assert_called_once_with()
        self.assertEqual(rc, 130)
        self.assertIn("正要把这次的结果记进账号池时被打断", out + err)
        self.assertEqual(injected, [self.acct(0)["files"]])
        self.assertEqual(self.live_files(), injected[0])
        self.assert_pending_target(1, target_before)
        self.assertFalse(self.journal_exists())
        self.assertEqual(self.agy_calls(), [{"home": self.home, "args": ["usage", "--json"]}])

    def test_list_preserves_auto_recovery_notice_on_interrupt_or_error(self):
        before, target = self.seed_au()
        for exc, code in ((KeyboardInterrupt(), 130), (OSError(5, "query failed"), 1)):
            with self.subTest(code=code):
                self.make_journal(before, U, target)
                S.apply_exact(self.home, target)
                pool = self.pool()
                self.clear_calls()
                with mock.patch.object(S, "query_usage", side_effect=exc) as query:
                    rc, _out, err = self.call("list")
                query.assert_called_once_with()
                self.assertEqual(rc, code)
                self.assertIn("不算数", err)
                self.assertIn("已恢复", err)
                self.assertEqual(self.live_files(), before)
                self.assertEqual(self.pool(), pool)
                self.assertFalse(self.journal_exists())
                self.assertEqual(self.agy_calls(), [])


class LiveRejectCooldownTest(TxnBase):
    def test_two_live_rejections_cool_until_broken_retry_then_success_clears(self):
        self.seed_au()
        self.put("beh.json", json.dumps({"per_email": {U: {"status_exit_code": 2, "status_stdout": "probe failed"}}}))
        os.environ["FAKE_AGY_BEHAVIOR"] = self.path("beh.json")
        self.set_quota(**{A: {"gemini-5h": 0}})
        cfg, _ = S.load_config()
        cfg.update(min_dwell=0, broken_retry=600, retry_failed=0)
        clock = S.now_utc().replace(microsecond=0)
        for n in (1, 2):
            with self.subTest(rejection=n):
                now = clock + datetime.timedelta(seconds=n)
                self.clear_calls()
                with mock.patch.object(S, "now_utc", return_value=now):
                    msg = S.auto_cycle(cfg)
                self.assertIn("已恢复", msg)
                a = self.acct(1)
                self.assertEqual(a["live_rejects"], n)
                self.assertEqual(a["live_rejected_at"], now.isoformat())
                self.assertFalse(a.get("broken"))
                self.assertEqual(self.live_files(), self.acct(0)["files"])
                self.assertNotIn("last_txn", self.pool())
                self.assertFalse(self.journal_exists())
                self.assertEqual([c["args"] for c in self.agy_calls() if c["home"] == self.home],
                                 [["usage", "--json"], ["usage", "--json"], ["login", "--status"]])
                self.assertEqual(sum(c["home"] != self.home for c in self.agy_calls()), 0 if n == 1 else 1)
        rejected = self.acct(1)
        os.unlink(self.path("beh.json"))
        self.clear_calls()
        with mock.patch.object(S, "now_utc", return_value=now + datetime.timedelta(seconds=599)):
            msg = S.auto_cycle(cfg)
        self.assertIn("连着 2 次换过去都没验证过，先不试它", msg)
        self.assertEqual(self.agy_calls(), [{"home": self.home, "args": ["usage", "--json"]}])
        self.assertEqual(self.acct(1), rejected)
        self.assertEqual(self.live_files(), self.acct(0)["files"])
        self.assertNotIn("last_txn", self.pool())
        self.assertFalse(self.journal_exists())
        self.clear_calls()
        with mock.patch.object(S, "now_utc", return_value=now + datetime.timedelta(seconds=600)):
            msg = S.auto_cycle(cfg)
        self.assertIn("已切换到", msg)
        self.assertEqual(self.live_files(), self.acct(1)["files"])
        self.assertIn("last_txn", self.pool())
        self.assertFalse(self.journal_exists())
        self.assertNotIn("live_rejects", self.acct(1))
        self.assertNotIn("live_rejected_at", self.acct(1))
        self.assertEqual(len(self.agy_calls()), 5)

    def test_manual_use_can_switch_to_cooling_target(self):
        self.seed_au()
        pool = self.pool()
        pool["accounts"][1].update(live_rejects=2, live_rejected_at=S.now_iso())
        self.write_pool(pool)
        self.clear_calls()
        rc, out, err = self.call("use", "2")
        self.assertEqual(rc, 0, err)
        self.assertIn("已切换到", out)
        self.assertEqual(self.live_files(), self.acct(1)["files"])
        self.assertNotIn("live_rejects", self.acct(1))
        self.assertNotIn("live_rejected_at", self.acct(1))
        self.assertIn("last_txn", self.pool())
        self.assertFalse(self.journal_exists())
        self.assertEqual(len(self.agy_calls()), 3)

    def test_verified_save_and_import_of_same_login_clear_cooldown(self):
        before, target = self.seed_au()
        src = self.path("import-source")
        S.apply_exact(src, target)
        for args, idx, paths in ((("save",), 0, [["usage", "--json"]]),
                                 (("add", "--from", src), 1, [["login", "--status"], ["usage", "--json"]])):
            with self.subTest(command=args[0]):
                pool = self.pool()
                pool["accounts"][idx].update(live_rejects=2, live_rejected_at=S.now_iso())
                self.write_pool(pool)
                self.clear_calls()
                rc, _out, err = self.call(*args)
                self.assertEqual(rc, 0, err)
                a = self.acct(idx)
                self.assertNotIn("live_rejects", a)
                self.assertNotIn("live_rejected_at", a)
                self.assertTrue(a["check_ok"])
                self.assertTrue(S.same_login(a["files"], before if idx == 0 else target))
                self.assertEqual(S.snapshot(src).files, target)
                self.assertEqual(self.live_files(), self.acct(0)["files"])
                self.assertFalse(self.journal_exists())
                self.assertNotIn("last_txn", self.pool())
                self.assertEqual([c["args"] for c in self.agy_calls()], paths)

    # （当初标过 expectedFailure：代码改对之后去掉了，现在是回归测试。）
    def test_explicit_auth_failure_does_not_increment_live_rejects(self):
        self.seed_au()
        self.put("beh.json", json.dumps({"per_email": {U: {"status_exit_code": 1, "status_stdout": "Not signed in."}}}))
        os.environ["FAKE_AGY_BEHAVIOR"] = self.path("beh.json")
        self.clear_calls()
        rc, _out, err = self.call("use", "2")
        self.assertEqual(rc, 1)
        self.assertIn("已恢复", err)
        self.assertTrue(self.acct(1)["broken"])
        self.assertEqual(self.acct(1)["last_kind"], "auth")
        self.assertEqual(self.live_files(), self.acct(0)["files"])
        self.assertFalse(self.journal_exists())
        self.assertNotIn("last_txn", self.pool())
        self.assertEqual(len(self.agy_calls()), 2)
        self.assertEqual(self.acct(1).get("live_rejects", 0), 0)
        self.assertNotIn("live_rejected_at", self.acct(1))


class PersistenceAndInputTest(TxnBase):
    @contextlib.contextmanager
    def _trace_backup(self, prefix):
        events, synced = [], {}
        real_sync, real_link, real_replace = os.fsync, os.link, os.replace

        def sync(fd):
            path = os.readlink(f"/proc/self/fd/{fd}")
            if path.startswith(os.path.join(self.data_dir, ".agyswap-")):
                # 备份与池都先写临时文件，等发布时按源路径、设备号和 inode 认领这次同步。
                info = os.fstat(fd)
                self.assertTrue(stat.S_ISREG(info.st_mode))
                synced[path] = (info, Path(path).read_bytes())
            elif path == self.data_dir:
                events.append(("dir", None))
            return real_sync(fd)

        def publish(src, dst):
            self.assertTrue(dst.startswith(os.path.join(self.data_dir, prefix)))
            self.assertIn(src, synced)
            info, data = synced[src]
            self.assertTrue(os.path.samestat(info, os.stat(src)))
            self.assertEqual(Path(src).read_bytes(), data)
            real_link(src, dst)
            self.assertTrue(os.path.samestat(info, os.stat(dst)))
            events.append(("backup", data))

        def replace(src, dst):
            if dst == self.pool_path:
                events.append(("pool", None))
            return real_replace(src, dst)

        with mock.patch.object(os, "fsync", sync), mock.patch.object(os, "link", publish), \
                mock.patch.object(os, "replace", replace):
            yield events

    def test_upgrade_syncs_exact_old_pool_before_replacing_it(self):
        self.seed_au()
        self.stable_usage()
        pool = self.pool()
        pool["version"] = 2
        self.write_pool(pool)
        old_bytes = Path(self.pool_path).read_bytes()
        self.clear_calls()
        with self._trace_backup("accounts.json.before-") as events:
            rc, _out, err = self.call("save")
        self.assertEqual(rc, 0, err)
        self.assertEqual(events, [("backup", old_bytes), ("dir", None), ("pool", None), ("dir", None)])
        files = self.leftovers("accounts.json.before-")
        self.assertEqual(len(files), 1)
        self.assertEqual(Path(self.data_dir, files[0]).read_bytes(), old_bytes)
        self.assertEqual(self.pool()["version"], 5)
        self.assertEqual([acc["files"] for acc in self.pool()["accounts"]],
                         [acc["files"] for acc in pool["accounts"]])
        self.assertEqual(self.live_files(), self.acct(0)["files"])
        self.assertFalse(self.journal_exists())
        self.assertEqual(self.agy_calls(), [{"home": self.home, "args": ["usage", "--json"]}])

    def test_rm_syncs_backup_before_replacing_pool(self):
        before, target = self.seed_au()
        self.clear_calls()
        with self._trace_backup("replaced-") as events:
            rc, _out, err = self.call("rm", "2", "-y")
        self.assertEqual(rc, 0, err)
        self.assertEqual([event for event, _ in events], ["backup", "dir", "pool", "dir"])
        self.assertEqual(json.loads(events[0][1])["files"], target)
        self.assertEqual(json.loads(events[0][1])["email"], U)
        files = self.leftovers("replaced-")
        self.assertEqual(len(files), 1)
        self.assertEqual(Path(self.data_dir, files[0]).read_bytes(), events[0][1])
        self.assertEqual(self.emails(), [A])
        self.assertEqual(self.acct(0)["files"], before)
        self.assertFalse(self.journal_exists())
        self.assertEqual(self.live_files(), before)
        self.assertEqual(self.agy_calls(), [])

    def test_run_ops_rejects_invalid_later_operation_before_touching_first(self):
        old = json.dumps(cred(A))
        self.put(LEGACY, old)
        for invalid in (("not-a-known-path", "text"), (SCOPE, {"b64": "?"}),
                        (SCOPE, "x" * (S.MAX_AUTH_FILE + 1))):
            with self.subTest(rel=invalid[0], length=len(invalid[1])):
                # 上游已有校验；这里直接检查底层全量预检，不期待 CLI 接受非法参数。
                failure = None
                try:
                    S._run_ops(self.home, [(LEGACY, None), invalid], expect={LEGACY: old})
                except S.SwapError as exc:
                    failure = exc
                self.assertEqual(self.live_files(), {LEGACY: old})
                self.assertFalse(self.exists("not-a-known-path"))
                self.assertIsNotNone(failure, "后一个操作不合法，首项删除也不得开始")

    def test_status_holds_pool_lock_at_the_real_agy_boundary(self):
        self.seed_au()
        self.clear_calls()
        lock_path = os.path.join(self.data_dir, ".lock")
        real = S._run_agy
        observed = []

        def probe(args, *a, **kw):
            with open(lock_path, "rb") as other:
                try:
                    fcntl.flock(other, fcntl.LOCK_EX | fcntl.LOCK_NB)
                except BlockingIOError:
                    observed.append("held")
                else:
                    observed.append("free")
            return real(args, *a, **kw)

        # 不问 systemd；锁的检查用真实 flock，agy 调用仍进真实子进程（fake）。
        with mock.patch.object(S, "_run_agy", probe), mock.patch.object(S, "_service_state", return_value=""):
            rc, out, err = self.call("status")
        self.assertEqual(rc, 0, err)
        self.assertEqual(observed, ["held"])
        self.assertIn("agy login --status", out)
        self.assertEqual(self.agy_calls(), [{"home": self.home, "args": ["login", "--status"]}])
        with S.pool_lock(wait=0):
            self.assertFalse(self.journal_exists())

    def test_add_from_checks_unfinished_switch_before_running_its_own_agy(self):
        before, target = self.seed_au()
        j = self.crashed(before, target, **{LEGACY: "{", UNIFIED: target[UNIFIED], SESSION: ""})
        self.put("source/" + LEGACY, json.dumps(cred(C)))
        pool, live = self.pool(), self.live_files()
        self.clear_calls()
        real_snapshot = S.snapshot
        source_reads = []

        def snapshot(h=None):
            if h == self.path("source"):
                source_reads.append(h)
            return real_snapshot(h)

        with mock.patch.object(S, "snapshot", snapshot):
            rc, _out, err = self.call("add", "--from", self.path("source"))
        self.assertEqual(rc, 1)
        self.assertIn("recover", err)
        self.assertEqual(source_reads, [])
        self.assertEqual(self.agy_calls(), [])
        self.assertEqual(self.pool(), pool)
        self.assertEqual(self.live_files(), live)
        self.assert_hold(j, *S.KNOWN_FILES)

    def test_alternate_absolute_xdg_path_is_refused_before_any_io_to_agy(self):
        self.set_live(cred(A))
        live = self.live_files()
        self.clear_calls()
        with mock.patch.dict(os.environ, {"XDG_CONFIG_HOME": self.path("elsewhere-config")}):
            rc, _out, err = self.call("save")
        self.assertEqual(rc, 1)
        self.assertIn("XDG_CONFIG_HOME", err)
        self.assertEqual(self.live_files(), live)
        self.assertEqual(self.agy_calls(), [])
        self.assertFalse(os.path.lexists(self.pool_path))
        self.assertFalse(self.journal_exists())

    def test_403_without_auth_evidence_does_not_switch_or_mark_broken(self):
        self.seed_au()
        self.set_quota(**{A: {"gemini-5h": 0}})
        self.put("error-403.json", json.dumps({"per_email": {A: {
            "usage_stderr": "Request failed: HTTP 403 Forbidden (quota policy)", "usage_exit_code": 1,
        }}}))
        os.environ["FAKE_AGY_BEHAVIOR"] = self.path("error-403.json")
        self.clear_calls()
        before, other = self.live_files(), self.acct(1)
        rc, out, err = self.call("auto", "--once")
        self.assertEqual(rc, 0, err)
        self.assertIn("查 a@x.com 额度失败", out)
        self.assertIn("HTTP 403", self.acct(0)["last_error"])
        self.assertEqual(self.acct(0)["last_kind"], "other")
        self.assertFalse(self.acct(0).get("broken"))
        self.assertEqual(self.acct(1), other)
        self.assertEqual(self.live_files(), before)
        self.assertEqual(self.agy_calls(), [{"home": self.home, "args": ["usage", "--json"]}])
        self.assertNotIn("last_txn", self.pool())
        self.assertFalse(self.journal_exists())


class AutoExactBoundariesTest(TxnBase):
    def test_candidate_cache_exactly_sixty_seconds_does_not_requery(self):
        self.seed_au()
        t = S.now_utc()
        pool = self.pool()
        pool["accounts"][1]["checked_at"] = (t - datetime.timedelta(seconds=60)).isoformat()
        self.write_pool(pool)
        self.set_quota(**{A: {"gemini-5h": 0}})
        self.clear_calls()
        with mock.patch.object(S, "now_utc", return_value=t):
            rc, out, err = self.call("auto", "--once")
        self.assertEqual(rc, 0, err)
        self.assertIn("已切换到", out)
        self.assertTrue(all(call["home"] == self.home for call in self.agy_calls()), self.agy_calls())
        self.assertEqual(len(self.agy_calls()), 4)
        self.assertEqual(self.live_files(), self.acct(1)["files"])

    def test_outgoing_recheck_at_exact_threshold_does_not_prevent_switch(self):
        self.seed_au()
        self.set_quota(**{A: {"gemini-5h": 0.05}})
        self.clear_calls()
        rc, out, err = self.call("auto", "--once")
        self.assertEqual(rc, 0, err)
        self.assertIn("已切换到", out)
        self.assertEqual(self.acct(0)["usage"]["buckets"]["gemini-5h"]["remaining"], 0.05)
        self.assertEqual(self.live_files(), self.acct(1)["files"])
        self.assertEqual([c["args"] for c in self.agy_calls()],
                         [["usage", "--json"], ["usage", "--json"], ["login", "--status"], ["usage", "--json"]])
        self.assertFalse(self.journal_exists())

    def test_broken_cache_at_retry_boundary_is_not_queried_or_selected(self):
        # 刻意载入矛盾的旧记录：如果只看 check_ok 和旧高额度，会真的切进 U。
        before, _ = self.seed_au()
        self.stable_usage()
        self.set_quota(**{A: {"gemini-5h": 0}})
        t = S.now_utc()
        pool = self.pool()
        pool["accounts"][1].update(checked_at=(t - datetime.timedelta(seconds=21600)).isoformat(),
                                   last_kind="auth", broken=True, check_ok=True)
        self.write_pool(pool)
        self.clear_calls()
        with mock.patch.object(S, "now_utc", return_value=t):
            rc, out, err = self.call("auto", "--once")
        self.assertEqual(rc, 0, err)
        self.assertIn("别的号也没有更多的", out)
        self.assertEqual(self.live_files(), before)
        self.assertEqual(self.acct(1), pool["accounts"][1])
        self.assertEqual(self.agy_calls(), [{"home": self.home, "args": ["usage", "--json"]}])
        self.assertFalse(self.journal_exists())
        self.assertNotIn("last_txn", self.pool())
