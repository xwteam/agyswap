"""40 处变异漏网项的补充测试（已按 0.5 规矩全面改造）。

依据 docs/PLAN-0.5.md 与 agyswap.py 顶部六条规矩编写，对应 tools/mutations.py 中
历史回归测试漏掉的 40 处判断（并补齐 0.5 事务撤回、身份核对与并发改写防护断言）。
所有用例均继承 Review2Base，仅使用临时目录 HOME 与 tests/fake_agy.py，不触碰真实环境。

复查时又做了这些事：
- 每个测试类都在副本里把对应的保护改坏、确认变红；改坏了却不红的（record_ok 的其余几样、写入前的
  并发核对、rm 备份的是哪个号、当场重查后重新挑、被拒的号下一轮不再凭旧数字去试……）补了断言或用例。
- 「撤回只动自己放进去的东西」补了几条直接调 _rollback / live_kind 的用例（06b、07c、07d、10d～10f、10h），
  断言都是现场逐字节、切换记录在不在、账号池有没有 last_txn，必要时再跑下一次运行。
- test_10g、test_10i 当初标过 expectedFailure（代码的提示文字和现场不符）；代码改对之后已去掉，现在是回归测试。
"""
from __future__ import annotations

import base64
import datetime
import json
import os
from pathlib import Path
import stat
import sys
import unittest
from unittest import mock

HERE = os.path.dirname(os.path.abspath(__file__))
if HERE not in sys.path:
    sys.path.insert(0, HERE)

from test_agyswap import (  # noqa: E402
    A,
    B,
    C,
    LEGACY,
    SCOPE,
    SESSION,
    UNIFIED,
    S,
    cred,
)
from test_review2 import D, Review2Base  # noqa: E402


class IdentAndLoginGapTest(Review2Base):
    """覆盖变异 1～5：ident、same_login、record_ok。"""

    def test_01_ident_rejects_json_without_refresh_or_access_token(self):
        """无刷新令牌也无访问令牌的 JSON 必须判为 unknown，不得算作有效登录。"""
        no_tok = json.dumps({"id_token_email": A, "token": {}, "auth_method": "consumer"})
        empty_tok = json.dumps({
            "id_token_email": A,
            "token": {"access_token": "", "refresh_token": ""},
            "auth_method": "consumer",
        })
        blank_tok = json.dumps({
            "id_token_email": A,
            "token": {"access_token": "   ", "refresh_token": "\t\n"},
            "auth_method": "consumer",
        })
        access_only = json.dumps({
            "id_token_email": A,
            "token": {"access_token": "ok-only"},
            "auth_method": "consumer",
        })

        self.assertEqual(S.ident({LEGACY: no_tok}), ("unknown", None))
        self.assertEqual(S.ident({LEGACY: empty_tok}), ("unknown", None))
        self.assertEqual(S.ident({LEGACY: blank_tok}), ("unknown", None))
        self.assertEqual(S.ident({LEGACY: access_only}), ("ok", A))

        # 端到端：现场放无令牌 JSON，list --cached --json 必须报 unknown，save 直接拒绝且不调 agy
        self.put(LEGACY, no_tok)
        data = json.loads(self.run_swap("list", "--cached", "--json").stdout)
        self.assertEqual(data["state"], "unknown")
        self.assertIsNone(data["active"])
        self.assertIsNone(data["live_email"])
        self.assertTrue(any("认不出" in w for w in data["warnings"]), data["warnings"])

        r = self.run_swap("save", ok=False)
        self.assertIn("认不出", r.stderr)
        self.assertFalse(os.path.exists(self.calls))
        self.assertFalse(os.path.exists(self.pool_path))

        # 空字符串令牌同样不得通过 save
        self.put(LEGACY, empty_tok)
        r2 = self.run_swap("save", ok=False)
        self.assertIn("认不出", r2.stderr)
        self.assertFalse(os.path.exists(self.calls))
        self.assertFalse(os.path.exists(self.pool_path))

    def test_02_ident_marks_mixed_when_different_emails_share_refresh_token(self):
        """两个令牌文件邮箱不同但共用同一刷新令牌时，必须判为 mixed，不得放行。"""
        shared_rt = "rt-shared-001"
        f_legacy = json.dumps(cred(A, access="acc-a", rt=shared_rt))
        f_unified = json.dumps(cred(B, access="acc-b", rt=shared_rt, unified=True))

        self.assertEqual(S.ident({LEGACY: f_legacy, UNIFIED: f_unified}), ("mixed", None))

        # 端到端：现场同时放这两个文件，list --cached --json 报 mixed，save 拒绝且不调 agy、不入池
        self.put(LEGACY, f_legacy)
        self.put(UNIFIED, f_unified)
        data = json.loads(self.run_swap("list", "--cached", "--json").stdout)
        self.assertEqual(data["state"], "mixed")
        self.assertIsNone(data["active"])
        self.assertIsNone(data["live_email"])
        self.assertTrue(any("混在一起" in w and A in w and B in w for w in data["warnings"]), data["warnings"])

        r = self.run_swap("save", ok=False)
        self.assertIn("混在一起", r.stderr)
        self.assertFalse(os.path.exists(self.calls))
        self.assertFalse(os.path.exists(self.pool_path))

    def test_03a_list_recognizes_migrated_unified_login_but_save_adopts_new_aux(self):
        """池里存老文件名登录、现场同刷新令牌搬到新版文件名下：list 应认出是池里该号，查成功记账，由 save 收下新增附件及整组。"""
        rt = "rt-a-migrated"
        self.set_live(cred(A, access="legacy-acc", rt=rt), rel=LEGACY)
        self.run_swap("save")
        old_files = self.acct(0)["files"]
        self.assertEqual(list(old_files), [LEGACY])
        self.clear_calls()

        # 现场换成同一次登录（同一刷新令牌），但存放在新版文件名下并附带附属文件
        self.set_live(cred(A, access="unified-acc", rt=rt, unified=True), rel=UNIFIED)
        self.put(SESSION, "")
        self.put(SCOPE, "scope-unified-v2")
        self.assertFalse(self.exists(LEGACY))

        r = self.run_swap("list", "--json")
        data = json.loads(r.stdout)

        self.assertEqual(data["state"], "ok")
        self.assertEqual(data["active"], A)
        self.assertEqual(data["live_email"], A)
        self.assertFalse(data["conflict"], f"同刷新令牌跨文件名不应判冲突：{data}")
        refused = [w for w in data["warnings"] if "没收进池" in w]
        self.assertEqual(len(refused), 2)
        self.assertTrue(all(any(rel in w for w in refused) for rel in (SCOPE, SESSION)))
        kept = self.acct(0)["files"]
        self.assertEqual(kept, {UNIFIED: self.read(UNIFIED)})
        self.assertEqual(json.loads(kept[UNIFIED])["token"]["access_token"], "unified-acc+r")
        self.assertEqual(self.leftovers("replaced-"), [])
        self.assertTrue(data["accounts"][0]["active"])
        self.assertTrue(data["accounts"][0]["fresh"])

        calls = self.agy_calls()
        self.assertEqual(len(calls), 1)
        self.assertEqual(calls[0]["home"], self.home)
        self.assertEqual(calls[0]["args"], ["usage", "--json"])

        saved = self.run_swap("save").stdout
        backup, = self.leftovers("replaced-")
        self.assertFalse(backup.startswith(("replaced-isolated-", "replaced-unadopted-")))
        self.assertIn(backup, saved)
        self.assertEqual(json.loads(Path(self.data_dir, backup).read_bytes())["files"], kept)

        # 查成功后，池里该号的文件应整体更新为现场这组新版文件（含附属文件，不再保留老文件名）
        pooled_files = self.acct(0)["files"]
        live_snap = S.snapshot(self.home)
        self.assertEqual(live_snap.problems, [])
        self.assertNotIn(LEGACY, pooled_files)
        self.assertIn(UNIFIED, pooled_files)
        self.assertIn(SESSION, pooled_files)
        self.assertEqual(pooled_files[SCOPE], "scope-unified-v2")
        self.assertEqual(pooled_files, live_snap.files)
        pooled_tok = json.loads(pooled_files[UNIFIED])
        self.assertEqual(pooled_tok["token"]["refresh_token"], rt)
        self.assertEqual(pooled_tok["token"]["access_token"], "unified-acc+r+r")

    def test_03b_list_absorbs_files_when_usage_migrates_legacy_to_unified(self):
        """同代登录查额度时变更文件集合：首轮只记额度，下一轮集合稳定才收文件。"""
        rt = "rt-a-during-usage"
        self.set_live(cred(A, access="before-mig", rt=rt), rel=LEGACY)
        self.run_swap("save")
        original = self.acct(0)["files"]
        self.assertEqual(set(original), {LEGACY})
        self.set_quota(**{A: {"gemini-weekly": 0.63}})
        self.set_behavior({"migrate_on_usage": True})
        self.clear_calls()

        data = json.loads(self.run_swap("list", "--json").stdout)
        self.assertEqual(data["active"], A)
        self.assertFalse(data["conflict"])
        self.assertEqual(data["warnings"], ["查额度前后登录文件集合不一致，这次只记查询结果，没收文件"])
        self.assertTrue(data["accounts"][0]["fresh"])
        self.assertEqual(self.weekly(0), 0.63)
        self.assertEqual(self.acct(0)["files"], original)
        migrated = self.live_files()
        self.assertEqual(set(migrated), {UNIFIED})
        self.assertEqual(self.rt_of(migrated, UNIFIED), rt)
        self.assertEqual(json.loads(migrated[UNIFIED])["token"]["access_token"], "before-mig+r+r")
        self.assertEqual(self.home_calls(), [["usage", "--json"]])

        stable = json.loads(self.run_swap("list", "--json").stdout)
        self.assertEqual(stable["active"], A)
        self.assertFalse(stable["conflict"])
        self.assertEqual(stable["warnings"], [])
        self.assertTrue(stable["accounts"][0]["fresh"])
        self.assertEqual(self.emails(), [A])
        self.assertEqual(self.weekly(0), 0.63)
        pooled_files = self.acct(0)["files"]
        self.assertEqual(pooled_files, self.live_files())
        self.assertEqual(set(pooled_files), {UNIFIED})
        self.assertEqual(self.rt_of(pooled_files, UNIFIED), rt)
        self.assertEqual(self.pooled(0, UNIFIED)["token"]["access_token"], "before-mig+r+r+r")
        self.assertEqual(self.home_calls(), [["usage", "--json"], ["usage", "--json"]])
        self.assertEqual(self.iso_calls(), [])
        self.assertFalse(self.journal_exists())
        self.assertNotIn("last_txn", self.pool())


    def test_04_same_login_false_when_both_sides_have_no_token_files(self):
        """两边均无令牌文件时（空字典或仅含附属文件），same_login 返回 False，_same_live 返回 None；
        同时校验 _same_live 对邮箱和登录代次的联合核对、无刷新令牌按访问令牌区分、以及集合部分重叠判 False。
        """
        self.assertFalse(S.same_login({}, {}))
        self.assertFalse(S.same_login({SCOPE: "s1"}, {SCOPE: "s1"}))
        self.assertFalse(S.same_login({SCOPE: "s1"}, {SCOPE: "s2"}))
        self.assertFalse(S.same_login({SESSION: ""}, {}))

        # 现场无令牌文件时，_same_live 必须返回 None
        self.assertIsNone(S._same_live({}, A))
        self.put(SCOPE, "only-aux")
        self.assertIsNone(S._same_live({}, A))
        self.assertIsNone(S._same_live({SCOPE: "only-aux"}, A))

        # 现场有有效登录 A，但参考集合无令牌文件或邮箱不符时，_same_live 与 is_login_of 均拒绝
        a_legacy = {LEGACY: json.dumps(cred(A, rt="rt-same"))}
        a_unified = {UNIFIED: json.dumps(cred(A, rt="rt-same", unified=True))}
        self.set_live(cred(A, rt="rt-same"), rel=LEGACY)
        self.assertIsNone(S._same_live({}, A))
        self.assertIsNone(S._same_live({SCOPE: "only-aux"}, A))
        self.assertFalse(S.is_login_of(a_legacy, A, like={}))
        self.assertIsNone(S._same_live(a_legacy, B), "刷新令牌相同但目标邮箱不符时 _same_live 必须返回 None")
        self.assertEqual(S._same_live(a_unified, A.upper()), S.snapshot(self.home).files)

        # 对比正例：同刷新令牌跨文件名应为 True；集合仅部分重叠应为 False
        self.assertTrue(S.same_login(a_legacy, a_unified))
        self.assertFalse(S.same_login(
            {LEGACY: json.dumps(cred(A, rt="rt-1")), UNIFIED: json.dumps(cred(A, rt="rt-2", unified=True))},
            {LEGACY: json.dumps(cred(A, rt="rt-1"))},
        ))

        # 无刷新令牌时靠访问令牌区分身份
        acc1 = json.dumps({"id_token_email": A, "token": {"access_token": "acc-1"}})
        acc2 = json.dumps({"id_token_email": A, "token": {"access_token": "acc-2"}})
        self.assertTrue(S.same_login({LEGACY: acc1}, {UNIFIED: acc1}))
        self.assertFalse(S.same_login({LEGACY: acc1}, {LEGACY: acc2}))

    def test_05_record_ok_checks_token_email_matches_pool_email(self):
        """池记录邮箱与令牌文件里的邮箱不一致时，record_ok 必须为 False，list 标出、use/auto 均拒绝。"""
        self.set_live(cred(A))
        self.run_swap("save")
        self.set_live(cred(C))
        self.run_swap("save")

        # 篡改池里 #1（email=A），使其 files 装的是 B 的有效登录，并写入看似充足的旧额度缓存
        pool = self.pool()
        pool["accounts"][0]["files"] = {LEGACY: json.dumps(cred(B))}
        pool["accounts"][0]["check_ok"] = True
        pool["accounts"][0]["checked_at"] = S.now_iso()
        pool["accounts"][0]["usage"] = {
            "at": S.now_iso(),
            "buckets": {
                "gemini-5h": {"remaining": 1.0, "reset": "2099-01-01T00:00:00Z"},
                "gemini-weekly": {"remaining": 1.0, "reset": "2099-01-01T00:00:00Z"},
            },
        }
        self.write_pool(pool)

        # 函数层：邮箱不符判 False，仅大小写不同仍判 True
        self.assertFalse(S.record_ok(self.acct(0)))
        self.assertTrue(S.record_ok({"email": A.upper(), "files": {LEGACY: json.dumps(cred(A))}}))
        # record_ok 的其余几样（PLAN 二：文件格式对、大小正常、认得出是这个号的一次登录）逐样各错一处
        good_a = json.dumps(cred(A))
        for label, files in (
            ("两次登录混着", {LEGACY: good_a, UNIFIED: json.dumps(cred(A, rt="rt-other-login", unified=True))}),
            ("认不出的令牌文件", {LEGACY: "这不是令牌"}),
            ("只有附属文件、没有令牌", {SCOPE: "only-aux"}),
            ("附属文件大得不正常", {LEGACY: good_a, SCOPE: "x" * (S.MAX_AUTH_FILE + 1)}),
            ("混着不认识的路径", {LEGACY: good_a, LEGACY + ".old": good_a}),
            ("内容格式不对", {LEGACY: good_a, SCOPE: 123}),
        ):
            self.assertFalse(S.record_ok({"email": A, "files": files}), label)

        # list --cached --json 与文本均识别为记录有问题
        data = json.loads(self.run_swap("list", "--cached", "--json").stdout)
        self.assertFalse(data["accounts"][0]["record_ok"])
        self.assertTrue(data["accounts"][1]["record_ok"])
        txt = self.run_swap("list", "--cached").stdout
        self.assertIn(f"{A}（记录有问题）", txt)

        # use 1：直接拒绝，不调 agy，现场 C 的文件一个字节不动，账号池不动，不留切换记录
        live_before = self.live_files()
        pool_before = self.read_bytes(self.pool_path)
        self.clear_calls()
        r_use = self.run_swap("use", "1", ok=False)
        self.assertIn("记录不对劲", r_use.stderr)
        self.assertEqual(self.agy_calls(), [])
        self.assertEqual(self.live_files(), live_before)
        self.assertEqual(self.read_bytes(self.pool_path), pool_before)
        self.assertFalse(self.journal_exists())

        # list -r：不合格的 #1 不拿去隔离查询（它的令牌是谁的都说不清，不能交给 agy 去刷新），照实提示，记录原样
        bad_record = self.acct(0)
        self.clear_calls()
        listed = json.loads(self.run_swap("list", "-r", "--json").stdout)
        self.assertEqual([c for c in self.agy_calls() if c["home"] != self.home], [],
                         "记录不对劲的号不得放进临时目录让 agy 查")
        self.assertFalse(listed["accounts"][0]["fresh"])
        self.assertTrue(any("记录不对劲" in w and A in w for w in listed["warnings"]), listed["warnings"])
        self.assertEqual(self.acct(0), bad_record, "不合格的记录不查也不改")

        # auto --once：C 额度归零也不切向记录不符的 #1，也不对 #1 做隔离查询
        self.set_quota(**{C: {"gemini-5h": 0}})
        self.clear_calls()
        r_auto = self.run_swap("auto", "--once")
        self.assertIn("记录不对劲，跳过", r_auto.stdout)
        self.assertNotIn("已切换", r_auto.stdout)
        self.assertEqual(self.live_email(), C)
        self.assertTrue(S.same_login(self.live_files(), live_before), "现场还是 C 的那一次登录")
        calls = self.agy_calls()
        self.assertEqual(len(calls), 1, f"不应隔离查询不合格记录：{calls}")
        self.assertEqual(calls[0]["home"], self.home)
        self.assertEqual(self.acct(0), bad_record)
        self.assertFalse(self.journal_exists())
        self.assertNotIn("last_txn", self.pool())
        self.assertNotIn("last_switch_at", self.pool())


class RecoveryAndApplyGapTest(Review2Base):
    """覆盖变异 6～10：live_kind、_rollback 恢复后核对、apply_exact 白名单与删前并发核对；
    以及 0.5 的「撤回只动这次切换自己放进去的东西」（动手前逐个文件核对、skip、分不清就不动）。"""

    def test_06_live_kind_returns_none_and_keeps_aux_files_untouched(self):
        """无主令牌仍分类为 none，不动现场；疑似目标残留的附件会阻止清记录。"""
        before_b = {LEGACY: json.dumps(cred(B))}
        target_a = {LEGACY: json.dumps(cred(A)), SCOPE: "scope-a"}

        self.assertEqual(S.live_kind({}, before_b, target_a), "none")
        self.assertEqual(S.live_kind({SCOPE: "scope-a"}, before_b, target_a), "none")

        # 场景 A：存在未提交的 v2 记录且现场完全没登录，recover 自动按 none 了结（返回 0、清记录、不恢复 B）
        self.make_journal_b_to_a(live_files={})
        pool_before = self.read_bytes(self.pool_path)
        r_rec = self.run_swap("recover")
        self.assertIn("没登录", r_rec.stdout)
        self.assertIn("没有去动它", r_rec.stdout)
        self.assertIn("不算数", r_rec.stdout)
        self.assertNotIn("换成了", r_rec.stdout)
        self.assertNotIn("已恢复", r_rec.stdout)
        self.assertFalse(self.journal_exists())
        self.assertEqual(self.live_files(), {})
        self.assertEqual(self.read_bytes(self.pool_path), pool_before, "没提交的切换了结时不碰账号池")

        # 场景 B：前后都没有主令牌，但剩下目标 scope，需保留整组和记录。
        leftover = {SCOPE: "scope-a", SESSION: ""}
        S.apply_exact(self.home, leftover)
        j = self.make_journal({}, A, target_a)
        with mock.patch.object(S, "_run_ops", wraps=S._run_ops) as writes, S.pool_lock():
            out = S._rollback(j)
        self.assertEqual(out.kind, "stuck")
        self.assertIn(SCOPE, out.msg)
        writes.assert_not_called()
        self.assertEqual(self.live_files(), leftover)
        self.assertEqual(self.pool_bytes(), pool_before)
        self.assert_list_blocked_by_switch(leftover, j)
        self.restore_blocked_switch({}, leftover)

        # 对照：和原号、目标都无关，也未开始验证的附件可原样留下并了结。
        leftover = {SCOPE: "后来别的程序写的 scope", SESSION: ""}
        S.apply_exact(self.home, leftover)
        j = self.make_journal({}, A, target_a)
        with mock.patch.object(S, "_run_ops", wraps=S._run_ops) as writes, S.pool_lock():
            out = S._rollback(j)
        self.assertEqual(out.kind, "settled")
        self.assertIn("没登录", out.msg)
        self.assertNotIn("换成了", out.msg)
        writes.assert_not_called()
        self.assertFalse(self.journal_exists())
        self.assertEqual(self.live_files(), leftover)

        # 端到端 list 同样按 none 了结，但不删附件。
        self.make_journal({}, A, target_a)
        r_list = self.run_swap("list")
        self.assertFalse(self.journal_exists())
        self.assertEqual(self.live_files(), leftover, "list 触发自动恢复时同样不得删掉无登录现场的附属文件")
        self.assertIn("没登录", r_list.stdout)
        self.assertIn("没有去动它", r_list.stdout)
        self.assertNotIn("已恢复", r_list.stdout)
        self.assertNotIn("换成了", r_list.stdout)
        self.assertEqual(self.read_bytes(self.pool_path), pool_before)
        self.assertEqual(self.agy_calls(), [])

    def test_06b_live_kind_table_follows_plan(self):
        """live_kind 逐行对照 PLAN-0.5「撤回」那张表：只看令牌文件「是哪一次登录」，不看放在哪个文件名下，
        也不看附属文件；认不准的一律 unknown；skip 里的文件不拿来分类。
        """
        b_tok = json.dumps(cred(B))                        # 切换前：B，放在老文件名下
        a_tok = json.dumps(cred(A, unified=True))          # 目标：A，放在新版文件名下
        before = {LEGACY: b_tok, SCOPE: "scope-b"}
        target = {UNIFIED: a_tok, SESSION: ""}
        b_newer = json.dumps(cred(B, access="ok+r"))       # B 自己刷新过：访问令牌变了，刷新令牌没变
        c_tok = json.dumps(cred(C))
        d_tok = json.dumps(cred(D, unified=True))

        def kind(cur, skip=()):
            return S.live_kind(cur, before, target, skip)

        # before：令牌全是切换前那次登录 —— 刷新过、换了文件名都算；附属文件是什么样不看
        self.assertEqual(kind({LEGACY: b_tok, SCOPE: "scope-b"}), "before")
        self.assertEqual(kind({LEGACY: b_newer}), "before")
        self.assertEqual(kind({UNIFIED: b_newer, SESSION: "", SCOPE: "别人后来写的"}), "before")
        # target：令牌全是目标那次登录
        self.assertEqual(kind({UNIFIED: a_tok, SESSION: ""}), "target")
        self.assertEqual(kind({LEGACY: a_tok, SCOPE: "scope-b"}), "target")
        # half：两边的令牌混着（切了一半）
        self.assertEqual(kind({LEGACY: b_tok, UNIFIED: a_tok}), "half")
        self.assertEqual(kind({LEGACY: a_tok, UNIFIED: b_newer}), "half")
        # none：没有令牌文件（只剩附属文件也算）
        self.assertEqual(kind({}), "none")
        self.assertEqual(kind({SESSION: "", SCOPE: "scope-b"}), "none")
        # other：一个完整的、认得出的别的登录（同一次登录放在两个文件名下也还是一次）
        self.assertEqual(kind({LEGACY: c_tok}), "other")
        self.assertEqual(kind({LEGACY: c_tok, UNIFIED: json.dumps(cred(C, unified=True))}), "other")
        # unknown（丁1）：认不出的令牌文件，不能当成「别的登录」
        self.assertEqual(kind({LEGACY: "这不是令牌"}), "unknown")
        self.assertEqual(kind({UNIFIED: json.dumps({"token": {"refresh_token": "rt-没有邮箱"}})}), "unknown")
        # unknown：两个不相干的登录混着
        self.assertEqual(kind({LEGACY: c_tok, UNIFIED: d_tok}), "unknown")
        # unknown：别的登录和这两边混着
        self.assertEqual(kind({LEGACY: b_tok, UNIFIED: d_tok}), "unknown")
        self.assertEqual(kind({LEGACY: c_tok, UNIFIED: a_tok}), "unknown")
        # unknown：切换前后是同一个登录记号，分不清哪个文件算哪边的
        same_b = {UNIFIED: json.dumps(cred(B, unified=True))}
        self.assertEqual(S.live_kind({LEGACY: b_tok}, before, same_b), "unknown")
        self.assertEqual(S.live_kind(same_b, before, same_b), "unknown")
        # skip：放入时已经确认被别的程序改了的那个文件不拿来分类
        self.assertEqual(kind({LEGACY: c_tok, UNIFIED: a_tok}, skip=(LEGACY,)), "target")
        self.assertEqual(kind({LEGACY: b_tok, UNIFIED: d_tok}, skip=(UNIFIED,)), "before")

    def test_07_rollback_verify_requires_exact_file_equality_not_just_same_login(self):
        """撤完所有文件后，附属文件变化或同一次登录刷新，都不能蒙混过最后的逐字节核对。"""
        self.seed()
        before = {LEGACY: self.acct(1)["files"][LEGACY], SCOPE: "scope-b"}
        target = {UNIFIED: json.dumps(cred(A, unified=True))}
        # 放入已做到第 3 步：旧令牌和 scope 都已拿走，撤回会做三个操作。
        refreshed = json.loads(before[LEGACY])
        refreshed["token"]["access_token"] = "concurrent-refreshed-access"
        pool_before = self.pool_bytes()
        real_run_ops = S._run_ops

        for entry, rel, content in (
            ("直接撤回：并发写 scope", SCOPE, "scope-concurrent-other"),
            ("list：并发写 scope", SCOPE, "scope-concurrent-other"),
            ("list：并发刷新访问令牌", LEGACY, json.dumps(refreshed)),
        ):
            with self.subTest(entry=entry):
                j = self.make_journal(before, A, target, step=3)
                S.apply_exact(self.home, target)
                self.clear_calls()
                injections = []

                def tamper_after_last_op(h, ops, expect):
                    real_run_ops(h, ops, expect)
                    if h == self.home and (UNIFIED, None) in ops:
                        injections.append(self.live_files())
                        self.put(rel, content)

                with mock.patch.object(S, "_run_ops", tamper_after_last_op):
                    if entry.startswith("list"):
                        rc, out, msg = self.call("list")
                        self.assertEqual(rc, 1)
                        self.assertEqual(out, "")
                        self.assertIn("agyswap recover", msg)
                    else:
                        with S.pool_lock():
                            result = S._rollback(j)
                        self.assertEqual(result.kind, "stuck")
                        msg = result.msg
                self.assertEqual(injections, [before], "在最后一次撤回成功之后才插手，且只插手一次")
                self.assertIn("恢复后核对不上", msg)
                self.assertEqual(S.snapshot(self.home).problems, [])
                self.assertEqual(self.live_files(), {**before, rel: content})
                self.assert_hold({**j, "undone": [SCOPE, LEGACY, UNIFIED]}, rel)
                self.assertEqual(self.pool_bytes(), pool_before)
                self.assertEqual(self.agy_calls(), [])

    def test_07c_rollback_rechecks_each_file_right_before_touching_it(self):
        """PLAN-0.5 撤回：动每个文件前都要核对它还是刚才快照里的样子，变了就停在半路（stuck）。
        这里在 _rollback 拍完快照、分完类、正要动手的那一刻，让别的程序登录了 C：
        C 那份一个字节都不能被盖掉，切换记录留着；下一次运行即使是完整的别的登录也必须保留冲突。
        """
        self.seed()
        before = dict(self.acct(1)["files"])
        target = dict(self.acct(0)["files"])
        j = self.make_journal(before, A, target)
        S.apply_exact(self.home, target)  # 现场是目标 A：放进去了，但没提交
        pool_before = self.read_bytes(self.pool_path)
        c_text = json.dumps(cred(C))
        real_kind = S.live_kind
        hit = {"n": 0}

        def classify_then_c_logs_in(cur, b, t, skip=()):
            kind = real_kind(cur, b, t, skip)
            if not hit["n"]:
                hit["n"] += 1
                self.put(LEGACY, c_text)
            return kind

        with mock.patch.object(S, "live_kind", classify_then_c_logs_in), S.pool_lock():
            out = S._rollback(j)
        self.assertEqual(hit["n"], 1)
        self.assertEqual(out.kind, "stuck")
        self.assertIn(LEGACY, out.msg)
        self.assertIn("又被别的程序改了", out.msg)
        self.assertEqual(self.live_files(), {LEGACY: c_text}, "快照之后才出现的 C 不能被旧快照盖掉")
        self.assertTrue(self.journal_exists())

        # 下次看到 C 也不能清除已确认的冲突，只有人能确认保留 C。
        pending = self.assert_hold(j, LEGACY)
        r = self.run_swap("recover", ok=False)
        self.assertIn(LEGACY, r.stdout)
        self.assertEqual(self.read_journal(), pending)
        self.run_swap("recover", "--discard")
        self.assertNotIn("已恢复", r.stdout)
        self.assertEqual(self.live_files(), {LEGACY: c_text})
        self.assertFalse(self.journal_exists())
        self.assertEqual(self.read_bytes(self.pool_path), pool_before)

    def test_07d_half_switched_rollback_keeps_newer_token_of_previous_login(self):
        """PLAN-0.5 撤回的逐个文件规矩：现场这个令牌是切换前那次登录的 → 留着现场这份（可能比快照新）；
        切换前没有而现在放着目标的 → 拿走。
        这里是切了一半：目标的新版令牌已经放进去，切换前的老令牌还没拿走，而且它自己刚刷新过。
        撤回只能拿走我们放的那个新版令牌，不能拿记录里的旧快照把刷新过的 B 盖回去。
        """
        self.set_live(cred(B))
        self.put(SCOPE, "scope-b")
        self.run_swap("save")                      # #1 B：老文件名 + scope
        self.run_swap("add", stdin="u@new.com\n")  # #2 u@new.com：新版文件名 + session
        before = dict(self.acct(0)["files"])
        target = dict(self.acct(1)["files"])
        newer = json.loads(before[LEGACY])
        newer["token"]["access_token"] = "切换开始之后 B 自己又刷新了一次"
        b_newer = json.dumps(newer)
        pool_before = self.read_bytes(self.pool_path)

        j = self.make_journal(before, "u@new.com", target)
        S.apply_exact(self.home, {LEGACY: b_newer, UNIFIED: target[UNIFIED], SCOPE: "scope-b"})
        with S.pool_lock():
            out = S._rollback(j)
        # restored 只给「做完之后和切换前逐字节一样」；这里留着的是 B 自己更新的那一份，所以是 settled
        self.assertEqual(out.kind, "settled")
        self.assertIn(B, out.msg)
        self.assertIn("比切换时新", out.msg)
        self.assertEqual(self.live_files(), {LEGACY: b_newer, SCOPE: "scope-b"},
                         "新版令牌拿走；刷新过的 B 和它的 scope 原样留着")
        self.assertFalse(self.journal_exists())

        # 端到端：同样的半截现场交给下一次运行（list）去了结，结果一样；了结之后才照常查当前号
        self.make_journal(before, "u@new.com", target)
        S.apply_exact(self.home, {LEGACY: b_newer, UNIFIED: target[UNIFIED], SCOPE: "scope-b"})
        self.set_behavior({"refresh_on_usage": False})  # 让 list 查额度时不改令牌，方便逐字节核对
        data = json.loads(self.run_swap("list", "--json").stdout)
        self.assertTrue(any("不算数" in w and "已把这次放进去的撤掉" in w and B in w for w in data["warnings"]),
                        data["warnings"])
        self.assertFalse(any("已恢复到切换前" in w for w in data["warnings"]),
                         "现场留着的是 B 自己更新的那份，不是逐字节的切换前，不能说「已恢复到」")
        self.assertEqual(data["active"], B)
        self.assertEqual(self.live_files(), {LEGACY: b_newer, SCOPE: "scope-b"})
        self.assertFalse(self.journal_exists())
        self.assertEqual(self.acct(0)["files"], {LEGACY: b_newer, SCOPE: "scope-b"}, "了结之后查成功，池里收的是现场这份更新的")
        self.assertEqual(self.acct(1)["files"], target, "没提交的目标记录原样")
        self.assertNotIn("last_txn", self.pool())
        self.assertNotEqual(self.read_bytes(self.pool_path), pool_before, "前置条件：list 确实查了当前号并写了池")

    def test_08_rollback_verify_rejects_after_problems_even_when_files_equal_expected(self):
        """最后一次撤回后，after.files 正好是预期值，但 after.problems 非空时不能清记录。"""
        self.seed()
        before = dict(self.acct(1)["files"])
        target = {UNIFIED: json.dumps(cred(A, unified=True))}
        half = {**before, **target}
        symlink_target = self.path("dummy-target")
        self.put("dummy-target", "x")
        os.makedirs(os.path.dirname(self.path(SCOPE)), exist_ok=True)
        pool_before = self.pool_bytes()
        real_run_ops = S._run_ops

        for via_list in (False, True):
            with self.subTest(via_list=via_list):
                j = self.make_journal(before, A, target, step=1)
                S.apply_exact(self.home, half)
                self.clear_calls()
                injections = []

                def plant_broken_aux_after_last_op(h, ops, expect):
                    real_run_ops(h, ops, expect)
                    if h == self.home and (UNIFIED, None) in ops:
                        injections.append(self.live_files())
                        os.symlink(symlink_target, self.path(SCOPE))

                with mock.patch.object(S, "_run_ops", plant_broken_aux_after_last_op):
                    if via_list:
                        rc, out, msg = self.call("list")
                        self.assertEqual(rc, 1)
                        self.assertEqual(out, "")
                        self.assertIn("agyswap recover", msg)
                    else:
                        with S.pool_lock():
                            result = S._rollback(j)
                        self.assertEqual(result.kind, "stuck")
                        msg = result.msg
                self.assertEqual(injections, [before])
                self.assertIn("恢复后核对不上", msg)
                snap = S.snapshot(self.home)
                self.assertEqual(snap.files, before)
                self.assertEqual(len(snap.problems), 1)
                self.assertIn(SCOPE, snap.problems[0])
                self.assertEqual(os.readlink(self.path(SCOPE)), symlink_target)
                self.assert_hold({**j, "undone": [UNIFIED]}, *S.KNOWN_FILES)
                self.assertEqual(self.pool_bytes(), pool_before)
                self.assertEqual(self.agy_calls(), [])
                os.unlink(self.path(SCOPE))

    def test_09_apply_exact_rejects_unknown_file_paths(self):
        """apply_exact 必须拦截不在 KNOWN_FILES 白名单里的路径，且不得写入任何文件或删掉既有登录。"""
        subhome = os.path.join(self.home, "subhome")
        os.makedirs(os.path.join(subhome, ".gemini", "antigravity-cli"), exist_ok=True)
        orig_path = os.path.join(subhome, LEGACY)
        orig_text = json.dumps(cred(B))
        with open(orig_path, "w", encoding="utf-8") as f:
            f.write(orig_text)

        # 1. 同目录下的未知后缀文件（.old）
        bad_old = LEGACY + ".old"
        with self.assertRaises(S.SwapError) as cm:
            S.apply_exact(subhome, {LEGACY: json.dumps(cred(A)), bad_old: "evil"})
        self.assertIn("不认识的登录文件路径", str(cm.exception))
        self.assertFalse(os.path.exists(os.path.join(subhome, bad_old)))
        with open(orig_path, encoding="utf-8") as f:
            self.assertEqual(f.read(), orig_text, "拦截非法路径前不得改写合法文件")

        # 2. 相对路径穿越（落点仍在 self.home 临时目录内，安全可控）
        escaped = os.path.join(self.home, "escaped.txt")
        with self.assertRaises(S.SwapError) as cm2:
            S.apply_exact(subhome, {"../escaped.txt": "evil"})
        self.assertIn("不认识的登录文件路径", str(cm2.exception))
        self.assertFalse(os.path.exists(escaped))
        with open(orig_path, encoding="utf-8") as f:
            self.assertEqual(f.read(), orig_text, "拦截非法路径前不得删除既有登录文件")

    def test_10_apply_exact_checks_expect_before_deleting_extra_files(self):
        """apply_exact 删除不在目标里的旧文件前必须做 expect 并发核对，避免静默删掉并发写入的登录或附属文件。"""
        a_tok = json.dumps(cred(A))
        b_tok = json.dumps(cred(B, unified=True))
        c_tok = json.dumps(cred(C, unified=True))

        # 10a-i：原本 UNIFIED 是 B，删之前已被并发改成 C，必须抛 _Changed 且保留 C
        self.put(UNIFIED, c_tok)
        with self.assertRaises(S._Changed) as cm:
            S.apply_exact(self.home, {LEGACY: a_tok}, expect={UNIFIED: b_tok})
        self.assertEqual(cm.exception.rel, UNIFIED)
        self.assertTrue(self.exists(UNIFIED))
        self.assertEqual(self.read(UNIFIED), c_tok)

        # 10a-ii：原本没有 UNIFIED（expect 中不含 UNIFIED），并发冒出了新的 UNIFIED=C，同样不得静默删除
        self.set_live(cred(B), rel=LEGACY)
        b_legacy = self.read(LEGACY)
        self.put(UNIFIED, c_tok)
        with self.assertRaises(S._Changed) as cm2:
            S.apply_exact(self.home, {LEGACY: a_tok}, expect={LEGACY: b_legacy})
        self.assertEqual(cm2.exception.rel, UNIFIED)
        self.assertTrue(self.exists(UNIFIED))
        self.assertEqual(self.read(UNIFIED), c_tok)

        # 10a-iii：写入那一半也一样 —— 要往 LEGACY 写目标，但现场的 LEGACY 已经不是 expect 里那份
        # （被并发换成了 C 的登录）：必须抛 _Changed，C 那份不能被目标盖掉
        self.set_live(cred(C), rel=LEGACY)
        c_legacy = self.read(LEGACY)
        with self.assertRaises(S._Changed) as cm_w:
            S.apply_exact(self.home, {LEGACY: a_tok}, expect={LEGACY: b_legacy})
        self.assertEqual(cm_w.exception.rel, LEGACY)
        self.assertEqual(self.live_files(), {LEGACY: c_legacy})

        # 10b：放入 A 后、删除 B 的 scope 前，外部改了 scope。不能把这个附件交给 B。
        self.set_behavior({"refresh_on_usage": False})
        self.set_live(cred(A), rel=LEGACY)
        self.run_swap("save")
        self.set_live(cred(B), rel=LEGACY)
        self.put(SCOPE, "scope-b-old")
        self.run_swap("save")
        before, target = self.live_files(), self.acct(0)
        orig_atomic = S.atomic_write
        injected = []

        def mutate_scope_during_apply(path, data):
            orig_atomic(path, data)
            if path == self.path(LEGACY):
                injected.append((self.read_journal(), self.live_files()))
                self.put(SCOPE, "scope-concurrent-new")

        self.clear_calls()
        with mock.patch.object(S, "atomic_write", mutate_scope_during_apply):
            rc, out, err = self.call("use", "1")

        (j, at_injection), = injected
        self.assertEqual(at_injection, {**target["files"], SCOPE: "scope-b-old"})
        self.assertEqual(j["step"], 1)
        self.assertEqual(j["before"], before)
        self.assertEqual(j["target_files"], target["files"])
        self.assertNotIn("verifying", j)
        self.assertEqual(rc, 1)
        self.assertNotIn("已切换", out)
        self.assertNotIn("Traceback", err)
        self.assertIn(SCOPE, err)
        self.assertIn("刚被别的程序改了", err)
        self.assertIn("没动", err)
        self.assertIn("agyswap recover", err)
        live = {**target["files"], SCOPE: "scope-concurrent-new"}
        self.assertEqual(self.live_files(), live)
        self.assertEqual(self.home_calls(), [["usage", "--json"]])
        self.assertEqual(self.iso_calls(), [])
        self.assertEqual(self.emails(), [A, B])
        self.assertEqual(self.acct(0), {**target, "auto_recheck": True})
        self.assertEqual(self.acct(1)["files"], before)
        self.assertNotIn("last_switch_at", self.pool())
        self.assertNotIn("last_txn", self.pool())
        self.assert_list_blocked_by_switch(live, self.assert_hold({**j, "step": 2, "skip": SCOPE}, SCOPE))
        self.restore_blocked_switch(before, live)

        # 10c 从干净事务起点重建：两侧均无 scope；外部在放入目标后、启动验证前新建 scope。
        os.unlink(self.path(SCOPE))
        self.run_swap("save")  # 明确认领没有 scope 的 B 整组
        self.run_swap("list", "-r")  # 正常刷新 A，清掉上一场的重查记号
        self.clear_calls()
        before, target = self.live_files(), self.acct(0)
        self.assertNotIn(SCOPE, before)
        self.assertNotIn(SCOPE, target["files"])
        self.assertNotIn("auto_recheck", target)
        injected.clear()

        def create_scope_during_apply(path, data):
            orig_atomic(path, data)
            if path == self.path(LEGACY):
                injected.append((self.read_journal(), self.live_files()))
                self.put(SCOPE, "scope-external-created")

        with mock.patch.object(S, "atomic_write", create_scope_during_apply), S.pool_lock():
            with self.assertRaises(S.Unrecovered) as cm3:
                S.do_switch(S.load_pool(), 0, before, say=lambda _m: None)
        (j, at_injection), = injected
        self.assertEqual(at_injection, target["files"])
        self.assertEqual(j["step"], 1)
        self.assertNotIn("verifying", j)
        self.assertEqual(j["before"], before)
        self.assertEqual(j["target_files"], target["files"])
        self.assertIn("验证前登录文件刚被别的程序改了", str(cm3.exception))
        self.assertIn(SCOPE, str(cm3.exception))
        live = {**target["files"], SCOPE: "scope-external-created"}
        self.assertEqual(self.live_files(), live)
        self.assertEqual(self.home_calls(), [["usage", "--json"]])
        self.assertEqual(self.iso_calls(), [])
        self.assertEqual(self.emails(), [A, B])
        self.assertEqual(self.acct(0), {**target, "auto_recheck": True})
        self.assertEqual(self.acct(1)["files"], before)
        self.assertNotIn("last_switch_at", self.pool())
        self.assertNotIn("last_txn", self.pool())
        self.assert_list_blocked_by_switch(live, self.assert_hold({**j, "verifying": True, "conflict": SCOPE}, SCOPE))
        self.restore_blocked_switch(before, live)

    def test_10d_token_replaced_by_other_login_mid_apply_is_left_alone(self):
        """放入新版目标令牌后、删除旧令牌前，外部把旧令牌换成 C。
        C 不可撤；仅撤新版令牌会把 B 的 scope 留给 C，故整组保留并阻断，直到人工了结。
        """
        self.set_behavior({"refresh_on_usage": False})
        self.set_live(cred(B))
        self.put(SCOPE, "scope-b")
        self.run_swap("save")
        self.run_swap("add", stdin="u@new.com\n")
        before, target = self.live_files(), self.acct(1)
        self.assertEqual(set(target["files"]), {UNIFIED, SESSION})
        c_text = json.dumps(cred(C))
        orig_atomic = S.atomic_write
        injected = []

        def c_logs_in_after_our_first_write(path, data):
            orig_atomic(path, data)
            if path == self.path(UNIFIED):
                injected.append((self.read_journal(), self.live_files()))
                self.put(LEGACY, c_text)

        self.clear_calls()
        with mock.patch.object(S, "atomic_write", c_logs_in_after_our_first_write):
            rc, out, err = self.call("use", "2")

        (j, at_injection), = injected
        self.assertEqual(at_injection, {**before, UNIFIED: target["files"][UNIFIED]})
        self.assertEqual(j["before"], before)
        self.assertEqual(j["target_files"], target["files"])
        self.assertEqual(j["step"], 1)
        self.assertNotIn("verifying", j)
        self.assertEqual(rc, 1)
        self.assertNotIn("已切换", out)
        self.assertNotIn("Traceback", err)
        self.assertIn(LEGACY, err)
        self.assertIn("刚被别的程序改了", err)
        self.assertIn("没动", err)
        self.assertIn("agyswap recover", err)
        self.assertIn(SCOPE, err)
        live = {**at_injection, LEGACY: c_text}
        self.assertEqual(self.live_files(), live)
        self.assertEqual(self.home_calls(), [["usage", "--json"]])
        self.assertEqual(self.iso_calls(), [])
        self.assertNotIn("last_switch_at", self.pool())
        self.assertNotIn("last_txn", self.pool())
        self.assertEqual(self.emails(), [B, target["email"]])
        self.assertEqual(self.acct(0)["files"], before)
        self.assertEqual(self.acct(1), {**target, "auto_recheck": True})
        self.assert_list_blocked_by_switch(live, self.assert_hold({**j, "step": 2, "skip": LEGACY}, SCOPE))
        self.restore_blocked_switch(before, live)

    def test_10e_rollback_with_skip_settles_and_without_it_never_overwrites_unsure_aux(self):
        """直接调 _rollback(j, skip=…)，对照 PLAN-0.5：
        - skip 不授予撤回权限，也不证明附件归属；如果它与原组不符，不能自动了结。
        - 不带 skip 时，附属文件既不是切换前的、也不是目标的 → 分不清归谁，整个不动、stuck、记录留着，
          之后每次运行都停在这里，直到人处理。
        - 即使令牌全是切换前那次登录，碰过的 scope 分不清归属也要 stuck；没碰过的 scope 才不动并了结。
        """
        self.seed()
        before = dict(self.acct(1)["files"], **{SCOPE: "scope-b-old"})  # 切换前：B + scope
        target = dict(self.acct(0)["files"])                            # 目标：A，没有 scope
        self.assertNotIn(SCOPE, target)
        pool_before = self.read_bytes(self.pool_path)
        target_put_scope_changed = {LEGACY: target[LEGACY], SCOPE: "scope-external"}

        # 1. 目标令牌已经放进去，scope 被别的程序改了，而且 skip 点了它的名
        j = self.make_journal(before, A, target, skip=SCOPE)
        S.apply_exact(self.home, target_put_scope_changed)
        with mock.patch.object(S, "_run_ops", wraps=S._run_ops) as writes, S.pool_lock():
            out = S._rollback(j)
        self.assertEqual(out.kind, "stuck")
        self.assertIn(SCOPE, out.msg)
        writes.assert_not_called()
        self.assertEqual(self.live_files(), target_put_scope_changed)
        self.assertEqual(self.pool_bytes(), pool_before)
        self.assert_list_blocked_by_switch(target_put_scope_changed, j)

        # 2. 现场一模一样，但没有 skip：scope 既不是切换前的也不是目标的 → 不动、stuck、记录留着
        j = self.make_journal(before, A, target)
        S.apply_exact(self.home, target_put_scope_changed)
        with S.pool_lock():
            out = S._rollback(j)
        self.assertEqual(out.kind, "stuck")
        self.assertIn(SCOPE, out.msg)
        self.assertEqual(self.live_files(), target_put_scope_changed, "分不清归谁就整个不动，令牌也不换回去")
        self.assertEqual(self.read_journal(), j)
        journal_raw = self.journal_bytes()

        #    之后每一轮自动切换、每一次手动切换都停在这里：非 0 退出、指向 recover、不调 agy、什么都不动
        self.clear_calls()
        for argv in (("auto", "--once"), ("auto", "--once"), ("use", "2"), ("list",)):
            r = self.run_swap(*argv, ok=False)
            self.assertEqual(r.returncode, 1, argv)
            self.assertIn("agyswap recover", r.stderr, argv)
            self.assertNotIn("Traceback", r.stderr, argv)
            self.assertEqual(r.stdout, "", argv)
            self.assertEqual(self.live_files(), target_put_scope_changed, argv)
            self.assertEqual(self.journal_bytes(), journal_raw, argv)
        self.assertEqual(self.agy_calls(), [])
        self.assertEqual(self.read_bytes(self.pool_path), pool_before)

        # 3. 主令牌回到了原号，也不证明 skip 附件归原号。
        b_back_scope_changed = {LEGACY: before[LEGACY], SCOPE: "scope-external"}
        S.apply_exact(self.home, b_back_scope_changed)
        j = self.make_journal(before, A, target, skip=SCOPE)
        with mock.patch.object(S, "_run_ops", wraps=S._run_ops) as writes, S.pool_lock():
            out = S._rollback(j)
        self.assertEqual(out.kind, "stuck")
        self.assertIn(SCOPE, out.msg)
        writes.assert_not_called()
        self.assertEqual(self.live_files(), b_back_scope_changed)
        self.assertEqual(self.pool_bytes(), pool_before)
        self.assert_list_blocked_by_switch(b_back_scope_changed, j)
        self.restore_blocked_switch(before, b_back_scope_changed)
        S.apply_exact(self.home, b_back_scope_changed)

        # 4. 同样的现场、不带 skip，且已记第 2 步（scope）→ 不能根据 B 的令牌推断 scope 的归属。
        j = self.make_journal(before, A, target, step=2)
        with S.pool_lock():
            out = S._rollback(j)
        self.assertEqual(out.kind, "stuck")
        self.assertIn(SCOPE, out.msg)
        self.assertEqual(self.live_files(), b_back_scope_changed)
        self.assertEqual(self.read_journal(), j)

        # 5. 同样的现场，但只记了第 1 步（令牌），没碰过 scope → 不动并了结，不冒称 restored。
        j = self.make_journal(before, A, target, step=1)
        with S.pool_lock():
            out = S._rollback(j)
        self.assertEqual(out.kind, "settled")
        self.assertEqual(self.live_files(), b_back_scope_changed)
        self.assertFalse(self.journal_exists())
        self.assertEqual(self.read_bytes(self.pool_path), pool_before)

    def test_10h_rollback_direct_seen_unknown_and_identical(self):
        """直接调 _rollback，把 PLAN-0.5「撤回」那张表里剩下的几行对上：
        - seen：验证期间核对过的现场（目标登录期间 agy 自己把附属文件改成的样子）算这次切换带来的，改回切换前的；
        - 现场是认不出的令牌文件（unknown）：不是「别的登录」，不动、stuck、记录留着；
        - 现场和切换前一个字节不差：清记录，restored。
        """
        self.seed()
        before = dict(self.acct(1)["files"], **{SCOPE: "scope-b-old"})  # 切换前：B + scope
        target = dict(self.acct(0)["files"])                            # 目标：A，没有 scope

        # seen：令牌是目标的，scope 是 agy 以目标的身份写的（和 seen 里记的一样）→ 整个改回切换前的
        j = self.make_journal(before, A, target)
        agy_wrote = {LEGACY: target[LEGACY], SCOPE: "agy 以目标的身份写的 scope"}
        S.apply_exact(self.home, agy_wrote)
        with S.pool_lock():
            out = S._rollback(j, seen=agy_wrote)
        self.assertEqual(out.kind, "restored")
        self.assertEqual(self.live_files(), before, "目标登录期间 agy 自己改的 scope 不能留在切换前那个号头上")
        self.assertFalse(self.journal_exists())

        # 同一份现场，但 seen 里记的不是这个内容（说明是验证之后别的程序才写的）→ 分不清，不动
        j = self.make_journal(before, A, target)
        S.apply_exact(self.home, agy_wrote)
        with S.pool_lock():
            out = S._rollback(j, seen={LEGACY: target[LEGACY], SCOPE: "验证时看到的是另一个内容"})
        self.assertEqual(out.kind, "stuck")
        self.assertEqual(self.live_files(), agy_wrote)
        self.assertTrue(self.journal_exists())

        j = self.make_journal(before, A, target)
        # unknown：令牌文件认不出（丁1：不能当成「别的登录」把记录清掉，更不能拿切换前的盖上去）
        unknown_live = {LEGACY: "{", SCOPE: "scope-b-old"}
        S.apply_exact(self.home, unknown_live)
        with S.pool_lock():
            out = S._rollback(j)
        self.assertEqual(out.kind, "stuck")
        self.assertEqual(self.live_files(), unknown_live)
        self.assertTrue(self.journal_exists())

        # 已确认的冲突不能自动解除；独立新事务与切换前相同才只清记录。
        S.apply_exact(self.home, before)
        with S.pool_lock():
            self.assertEqual(S._rollback(S.load_journal()).kind, "stuck")
        j = self.make_journal(before, A, target)
        with S.pool_lock():
            out = S._rollback(j)
        self.assertEqual(out.kind, "restored")
        self.assertEqual(self.live_files(), before)
        self.assertFalse(self.journal_exists())

    def _use_with_other_program_at_first_write(self, target_number, rel, other_token):
        """在放入步骤已落盘、而首个文件还没核对/改写时，让外部写入它。"""
        real_run_ops = S._run_ops
        target = self.acct(target_number - 1)
        self.clear_calls()
        at_injection = []

        def c_logs_in_before_op(h, ops, expect):
            if h == self.home and (rel, target["files"][rel]) in ops:
                at_injection.append((self.read_journal()["step"], self.live_files()))
                self.put(rel, other_token)
            return real_run_ops(h, ops, expect)

        with mock.patch.object(S, "_run_ops", c_logs_in_before_op):
            rc, out, err = self.call("use", str(target_number))
        outgoing = self.acct(1 if target_number == 1 else 0)["files"]
        self.assertEqual(at_injection, [(1, outgoing)])
        self.assertEqual(self.agy_calls(), [{"home": self.home, "args": ["usage", "--json"]}])
        self.assertEqual(self.acct(target_number - 1), {**target, "auto_recheck": True})
        self.assertEqual(len(self.pool()["accounts"]), 2)
        self.assertFalse(self.journal_exists())
        self.assertNotIn("last_switch_at", self.pool())
        self.assertNotIn("last_txn", self.pool())
        return rc, out, err

    def test_10f_token_replaced_before_first_write_nothing_is_touched(self):
        """我们一个文件都还没动，令牌文件就被别的程序换成了 C：Aborted，C 原样，记录清掉，账号池没提交。"""
        self.seed()
        c_text = json.dumps(cred(C))
        rc, out, err = self._use_with_other_program_at_first_write(1, LEGACY, c_text)
        self.assertEqual(rc, 1)
        self.assertNotIn("已切换", out)
        self.assertNotIn("Traceback", err)
        self.assertIn(LEGACY, err)
        self.assertIn("刚被别的程序改了", err)
        self.assertEqual(self.live_files(), {LEGACY: c_text})
        self.assertFalse(self.journal_exists())
        self.assertNotIn("last_switch_at", self.pool())
        self.assertNotIn("last_txn", self.pool())
        self.assertTrue(self.acct(0)["check_ok"], "目标 A 没被验证过，不能给它记失败")

    # 代码问题（不是测试问题）：这种情况下 do_switch 报的是
    # 「……刚被别的程序改了，这次没切；现在是没登录的状态，没有去动它。」可现场明明登录着 C。
    # 原因：_rollback 分类时不看 skip 点名的文件，剩下没有令牌文件就归成 none，照搬了 none 的那句话。
    # PLAN-0.5 说 Aborted 时「现场是什么样以提示为准」，提示不能把登录着的现场说成没登录。
    # 文件本身处理得对（见 test_10f），错的只是这句话。（当初标过 expectedFailure，代码改对后去掉了。）
    def test_10g_aborted_hint_must_not_claim_not_logged_in_while_other_login_is_live(self):
        self.seed()
        c_text = json.dumps(cred(C))
        rc, _out, err = self._use_with_other_program_at_first_write(1, LEGACY, c_text)
        self.assertEqual(rc, 1)
        self.assertEqual(self.live_files(), {LEGACY: c_text})
        self.assertNotIn("没登录", err, "现场登录着 C，提示却说现在是没登录的状态")
        self.assertIn(f"现在登录的是 {C}", err)

    # 同一个代码问题的另一种样子：切到新版文件名的号，动第一个文件之前别的程序用新版文件名登录了 C
    # （老文件名下的 B 还在）。现场是 B、C 两次登录混着，提示却说「现在登录的就是切换前的 b@y.com」。
    # 文件处理得对（谁的都没动、记录清了），错的还是那句话。（当初标过 expectedFailure，代码改对后去掉了。）
    def test_10i_aborted_hint_must_not_claim_previous_login_while_live_is_mixed(self):
        self.set_live(cred(B))
        self.run_swap("save")                      # #1 B：老文件名
        self.run_swap("add", stdin="u@new.com\n")  # #2 u@new.com：新版文件名
        c_text = json.dumps(cred(C, unified=True))
        rc, out, err = self._use_with_other_program_at_first_write(2, UNIFIED, c_text)
        self.assertEqual(rc, 1)
        self.assertNotIn("已切换", out)
        self.assertIn(UNIFIED, err)
        self.assertEqual(self.live_files(), {**self.acct(0)["files"], UNIFIED: c_text})
        self.assertEqual(S.ident(self.live_files())[0], "mixed")
        self.assertFalse(self.journal_exists())
        self.assertNotIn("last_txn", self.pool())
        self.assertNotIn("现在登录的就是切换前的", err, "现场是 B、C 两次登录混着，提示却说登录的就是切换前的 B")
        self.assertIn("两次登录的文件混在一起", err)


class RollbackProgressGapTest(Review2Base):
    """步数是外部文件的归属边界，不能从内容反推。"""

    def _cross_format_files(self):
        before = {LEGACY: json.dumps(cred(B)), SCOPE: "scope-b"}
        target = {UNIFIED: json.dumps(cred(A, unified=True)), SESSION: "", SCOPE: "scope-a"}
        return before, target

    def test_rollback_step_zero_leaves_target_like_external_files_alone(self):
        before, target = self._cross_format_files()
        j = self.make_journal(before, A, target, step=0)
        # 别的程序先一步写出了和目标一模一样的内容；不能推断是本次切换动的。
        external = dict(target)
        S.apply_exact(self.home, external)
        self.clear_calls()
        with mock.patch.object(S, "_run_ops", wraps=S._run_ops) as writes, S.pool_lock():
            result = S._rollback(j)
        self.assertEqual(result.kind, "settled")
        writes.assert_not_called()
        self.assertEqual(self.live_files(), external)
        self.assertFalse(self.journal_exists())
        self.assertFalse(os.path.exists(self.pool_path))
        self.assertEqual(self.agy_calls(), [])

    def test_rollback_partial_step_only_reverses_touched_prefix(self):
        before, target = self._cross_format_files()
        self.seed()
        pool_before = self.pool_bytes()
        j = self.make_journal(before, A, target, step=2)
        # 第 1 步放新版令牌、第 2 步拿走老令牌。后两项是外部的：像目标的空 session、完全不同的 scope。
        live = {UNIFIED: target[UNIFIED], SESSION: "", SCOPE: "external-scope"}
        S.apply_exact(self.home, live)
        self.clear_calls()
        with mock.patch.object(S, "_run_ops", wraps=S._run_ops) as writes, S.pool_lock():
            result = S._rollback(j)
        self.assertEqual(result.kind, "stuck")
        self.assertIn(SESSION, result.msg)
        self.assertIn(SCOPE, result.msg)
        writes.assert_not_called()
        self.assertEqual(self.live_files(), live)
        self.assertEqual(self.pool_bytes(), pool_before)
        self.assertEqual(self.agy_calls(), [])
        self.assert_list_blocked_by_switch(live, j)
        self.restore_blocked_switch(before, live)

        # 对照：第 2 步后若未轮到的附件没有外部变化，只撤这两步，scope 不重写。
        j = self.make_journal(before, A, target, step=2)
        S.apply_exact(self.home, {UNIFIED: target[UNIFIED], SCOPE: before[SCOPE]})
        with mock.patch.object(S, "_run_ops", wraps=S._run_ops) as writes, S.pool_lock():
            result = S._rollback(j)
        self.assertEqual(result.kind, "restored")
        self.assertEqual([call.args[1] for call in writes.call_args_list],
                         [[(LEGACY, before[LEGACY])], [(UNIFIED, None)]])
        self.assertEqual(self.live_files(), before)
        self.assertFalse(self.journal_exists())
        self.assertEqual(self.pool_bytes(), pool_before)
        self.assertEqual(self.agy_calls(), [])

    def test_rollback_handwritten_journal_without_step_treats_full_plan_as_touched(self):
        before, target = self._cross_format_files()
        j = self.make_journal(before, A, target)
        del j["step"]
        S.write_journal(j)
        S.apply_exact(self.home, target)
        self.clear_calls()
        with S.pool_lock():
            loaded = S.load_journal()
            self.assertEqual(loaded, j)
            result = S._rollback(loaded)
        self.assertEqual(result.kind, "restored")
        self.assertEqual(self.live_files(), before)
        self.assertFalse(self.journal_exists())
        self.assertFalse(os.path.exists(self.pool_path))
        self.assertEqual(self.agy_calls(), [])

    def test_rollback_before_already_contains_target_still_uses_step(self):
        target = {UNIFIED: json.dumps(cred(A, unified=True)), SCOPE: "scope-a"}
        before = {LEGACY: json.dumps(cred(B)), UNIFIED: target[UNIFIED], SCOPE: "scope-b"}
        live = {UNIFIED: target[UNIFIED], SCOPE: "external-scope"}
        self.clear_calls()
        for step in (1, 2):
            with self.subTest(step=step):
                j = self.make_journal(before, A, target, step=step)
                S.apply_exact(self.home, live)
                with S.pool_lock():
                    result = S._rollback(j)
                if step == 1:  # 只拿走过 LEGACY；不重写同字节的 UNIFIED，也不受 scope 干扰。
                    self.assertEqual(result.kind, "settled")
                    self.assertEqual(self.live_files(), {**live, LEGACY: before[LEGACY]})
                    self.assertFalse(self.journal_exists())
                else:
                    self.assertEqual(result.kind, "stuck")
                    self.assertIn(SCOPE, result.msg)
                    self.assertEqual(self.live_files(), live)
                    self.assertEqual(self.read_journal(), j)
        self.assertFalse(os.path.exists(self.pool_path))
        self.assertEqual(self.agy_calls(), [])

    def test_rollback_undone_is_durable_before_write_and_resume_respects_ownership(self):
        before = {LEGACY: json.dumps(cred(B)), SCOPE: "scope-b"}
        target = {UNIFIED: json.dumps(cred(A, unified=True)), SCOPE: "scope-a"}
        real_run_ops = S._run_ops
        self.clear_calls()
        for external_change in (False, True):
            with self.subTest(external_change=external_change):
                j = self.make_journal(before, A, target, step=3)
                S.apply_exact(self.home, target)
                cut = KeyboardInterrupt()
                at_cut = []

                def cut_before_restoring_old_token(h, ops, expect):
                    if h == self.home and (LEGACY, before[LEGACY]) in ops:
                        at_cut.append((self.read_journal(), self.live_files()))
                        raise cut
                    real_run_ops(h, ops, expect)

                with mock.patch.object(S, "_run_ops", cut_before_restoring_old_token), S.pool_lock():
                    with self.assertRaises(KeyboardInterrupt) as raised:
                        S._rollback(j)
                self.assertIs(raised.exception, cut)
                partial = {**target, SCOPE: before[SCOPE]}
                pending = {**j, "undone": [SCOPE, LEGACY]}
                self.assertEqual(at_cut, [(pending, partial)])
                self.assertEqual(self.read_journal(), pending)
                self.assertEqual(self.live_files(), partial)

                if external_change:
                    # 之前确定撤回的 scope 又被外部写成目标值；绝不能再次按目标值撤回。
                    self.put(SCOPE, target[SCOPE])
                with S.pool_lock():
                    result = S._rollback(S.load_journal())
                if external_change:
                    self.assertEqual(result.kind, "stuck")
                    self.assertIn(SCOPE, result.msg)
                    self.assertEqual(self.live_files(), target)
                    self.assert_hold(pending, SCOPE)
                else:
                    self.assertEqual(result.kind, "restored")
                    self.assertEqual(self.live_files(), before)
                    self.assertFalse(self.journal_exists())
        self.assertFalse(os.path.exists(self.pool_path))
        self.assertEqual(self.agy_calls(), [])

    def test_journal_step_rejects_boolean_noninteger_and_out_of_range(self):
        before, target = self._cross_format_files()
        S.apply_exact(self.home, target)
        self.clear_calls()
        for step in (True, 1.5, "2", -1, 5):  # 明定单子为：放新版、拿老版、放 session、改 scope。
            with self.subTest(step=step):
                j = self.make_journal(before, A, target, step=step)
                with S.pool_lock(), self.assertRaises(S.Unrecovered) as raised:
                    S.load_journal()
                self.assertIn("内容不合格", str(raised.exception))
                self.assertEqual(self.read_journal(), j)
                self.assertEqual(self.live_files(), target)
        self.assertFalse(os.path.exists(self.pool_path))
        self.assertEqual(self.agy_calls(), [])

    # 显式的 null 不是整数；兼容规则只适用于缺键的手写记录。
    # （当初标过 expectedFailure：代码改对之后去掉了，现在是回归测试。）
    def test_journal_step_null_is_invalid_not_a_handwritten_omission(self):
        before, target = self._cross_format_files()
        j = self.make_journal(before, A, target, step=None)
        S.apply_exact(self.home, target)
        self.clear_calls()

        rc, out, err = self.call("list")

        self.assertEqual(rc, 1)
        self.assertEqual(out, "")
        self.assertIn("内容不合格", err)
        self.assertEqual(self.read_journal(), j)
        self.assertEqual(self.live_files(), target)
        self.assertFalse(os.path.exists(self.pool_path))
        self.assertEqual(self.agy_calls(), [])


class ApplyExactGuardGapTest(Review2Base):
    """变异 11：apply_exact 的 expect 并发核对不能忽略 _read_known 返回的 problem。"""

    def test_11_apply_exact_guard_rejects_symlink_when_expect_omits_path(self):
        """expect 里不含某路径（expect.get(rel) 为 None），但现场该路径变成了符号链接：
        写入前和删除前的 guard 都必须识别 problem 并抛 _Changed，绝不覆盖或删除符号链接。
        """
        # 场景 1：写入分支（expect 只有 LEGACY，目标写入 UNIFIED，而现场 UNIFIED 是符号链接）
        old_a = json.dumps(cred(A))
        self.set_live(cred(A))
        outside = os.path.join(self.home, "outside-token.json")
        with open(outside, "w", encoding="utf-8") as f:
            f.write("external-secret")
        os.symlink(outside, self.path(UNIFIED))

        with self.assertRaises(S._Changed) as cm:
            S.apply_exact(
                self.home,
                {UNIFIED: json.dumps(cred(B, unified=True))},
                expect={LEGACY: old_a},
            )
        self.assertEqual(cm.exception.args[0], UNIFIED)
        self.assertTrue(os.path.islink(self.path(UNIFIED)), "符号链接不得被 atomic_write 替换")
        self.assertEqual(os.readlink(self.path(UNIFIED)), outside)
        with open(outside, encoding="utf-8") as f:
            self.assertEqual(f.read(), "external-secret")
        self.assertEqual(self.read(LEGACY), old_a, "原登录文件不得被删除或改写")

        # 场景 2：删除分支（expect 只有 LEGACY，目标只写 LEGACY，而现场多余路径 SCOPE 是符号链接）
        os.unlink(self.path(UNIFIED))
        os.makedirs(os.path.dirname(self.path(SCOPE)), exist_ok=True)
        outside_scope = os.path.join(self.home, "outside-scope")
        with open(outside_scope, "w", encoding="utf-8") as f:
            f.write("external-scope")
        os.symlink(outside_scope, self.path(SCOPE))

        with self.assertRaises(S._Changed) as cm2:
            S.apply_exact(
                self.home,
                {LEGACY: json.dumps(cred(B))},
                expect={LEGACY: old_a},
            )
        self.assertEqual(cm2.exception.rel, SCOPE)
        self.assertTrue(os.path.islink(self.path(SCOPE)), "多余路径上的符号链接不得被 unlink 删掉")
        self.assertEqual(os.readlink(self.path(SCOPE)), outside_scope)
        with open(outside_scope, encoding="utf-8") as f:
            self.assertEqual(f.read(), "external-scope", "符号链接指向的外部文件内容不得被改动")

        # 场景 3（端到端 use）：写入目标 LEGACY 后、删多余 SCOPE 前外部放入符号链接 SCOPE ->
        # _Changed 触发撤回时因快照读不全（规矩第 4 条），必须停住抛 Unrecovered、保留记录且不动符号链接
        os.unlink(self.path(SCOPE))
        self.set_live(cred(A), rel=LEGACY)
        self.run_swap("save")
        self.set_live(cred(B), rel=LEGACY)
        self.run_swap("save")
        a_pooled = self.acct(0)["files"][LEGACY]
        orig_atomic = S.atomic_write
        planted = {"done": False}

        def plant_symlink_scope(path, data):
            orig_atomic(path, data)
            if not planted["done"] and path == self.path(LEGACY):
                planted["done"] = True
                os.makedirs(os.path.dirname(self.path(SCOPE)), exist_ok=True)
                os.symlink(outside_scope, self.path(SCOPE))

        with mock.patch.object(S, "atomic_write", side_effect=plant_symlink_scope):
            rc, out3, err = self.call("use", "1")
        self.assertTrue(planted["done"])
        self.assertEqual(rc, 1)
        self.assertNotIn("已切换", out3)
        self.assertNotIn("Traceback", err)
        self.assertIn("读不完整", err)
        self.assertIn("agyswap recover", err)
        self.assertTrue(self.journal_exists())
        self.assertTrue(os.path.islink(self.path(SCOPE)), "撤回不得删除或覆盖外部符号链接")
        self.assertEqual(os.readlink(self.path(SCOPE)), outside_scope)
        with open(outside_scope, encoding="utf-8") as f:
            self.assertEqual(f.read(), "external-scope")
        # 读不全时一个登录文件都不动：已经放进去的目标令牌原样留在现场（没换回 B），等人处理
        self.assertEqual(self.read(LEGACY), a_pooled, "现场读不全时不能动任何登录文件，包括把令牌换回去")
        self.assertFalse(self.exists(UNIFIED))
        self.assertNotIn("last_switch_at", self.pool())
        self.assertNotIn("last_txn", self.pool(), "没提交的切换不能在账号池里留下编号")
        j = self.read_journal()
        self.assertEqual(j["target_email"], A)
        self.assertEqual(S.ident(j["before"]), ("ok", B))

        # 下一次运行（读不全的文件还在）：照样停住、不调 agy、什么都不动
        self.clear_calls()
        r_next = self.run_swap("auto", "--once", ok=False)
        self.assertIn("读不完整", r_next.stderr)
        self.assertIn("agyswap recover", r_next.stderr)
        self.assertEqual(self.agy_calls(), [])
        self.assertEqual(self.read(LEGACY), a_pooled)
        self.assertTrue(os.path.islink(self.path(SCOPE)))
        self.assertTrue(self.journal_exists())


class DoSwitchGapTest(Review2Base):
    """变异 12～16：do_switch 的切前安置、双次现场检查、恢复失败异常与最终登录代次核对。"""

    def test_12_unpooled_outgoing_unverifiable_is_backed_up_not_pooled(self):
        """切走前现场是不在池里的账号，且无法验证（网络失败 / 认证失败）：
        绝不能直接收进账号池，必须另存为 replaced-*.json 备份后再切换。
        """
        self.set_live(cred(A))
        self.run_swap("save")
        self.assertEqual(self.emails(), [A])

        # 1. 网络失败（NET）无法验证：另存备份，不入池
        self.set_live(cred(C, access="NET"))
        c_raw = self.read(LEGACY)
        r_net = self.run_swap("use", "1")
        self.assertEqual(self.live_email(), A)
        self.assertEqual(self.live_files(), self.acct(0)["files"], "切过去之后，现场就是池里刚验证过的 A 那组文件")
        self.assertEqual(self.emails(), [A], "未验证通过的未入池原号绝不能收进账号池")
        self.assertIn("另存到", r_net.stdout)
        self.assertIn("已切换到 #1", r_net.stdout)
        self.assertFalse(self.journal_exists())
        txn_net = self.pool().get("last_txn")
        self.assertTrue(txn_net, "切成了就要在账号池里记下这次切换的编号")
        self.assertIn("last_switch_at", self.pool())

        baks1 = self.leftovers("replaced-")
        self.assertEqual(len(baks1), 1)
        p1 = os.path.join(self.data_dir, baks1[0])
        self.assertEqual(stat.S_IMODE(os.stat(p1).st_mode), 0o600)
        with open(p1, encoding="utf-8") as f:
            bak1 = json.load(f)
        self.assertEqual(bak1["files"], {LEGACY: c_raw})
        self.assertIn(C, bak1["why"])

        # 2. 认证失败（REVOKED）无法验证：同样另存备份，不入池
        self.set_live(cred(D, access="REVOKED"))
        d_raw = self.read(LEGACY)
        r_rev = self.run_swap("use", "1")
        self.assertEqual(self.live_email(), A)
        self.assertEqual(self.live_files(), self.acct(0)["files"])
        self.assertEqual(self.emails(), [A], "认证失效的未入池原号绝不能收进账号池")
        self.assertIn("另存到", r_rev.stdout)
        self.assertFalse(self.journal_exists())
        self.assertNotEqual(self.pool().get("last_txn"), txn_net, "每次切换的编号都不一样")
        self.assertTrue(self.pool().get("last_txn"))

        baks2 = self.leftovers("replaced-")
        self.assertEqual(len(baks2), 2)
        new_bak = [n for n in baks2 if n not in baks1][0]
        with open(os.path.join(self.data_dir, new_bak), encoding="utf-8") as f:
            bak2 = json.load(f)
        self.assertEqual(bak2["files"], {LEGACY: d_raw})
        self.assertIn(D, bak2["why"])

    def test_13_first_unchanged_check_aborts_before_writing_journal(self):
        """安置旧号后、写切换记录前现场已变为 C：第一次 unchanged() 必须立即抛 Aborted，
        绝不调用 write_journal 把过时 before 写入磁盘（哪怕写记录会失败或在写后进程中断）。
        """
        # 场景 1：写切换记录落盘后模拟中断——正常路径根本不写记录，干净 Aborted；
        # 若跳过第一次检查，则会先写出过时 switch-journal.json 并在中断后残留在磁盘上。
        self.seed()
        real_save = S.save_pool
        real_wj = S.write_journal
        save_count = {"n": 0}
        journal_writes = []

        def save_then_third_login_c(pool):
            real_save(pool)
            save_count["n"] += 1
            if save_count["n"] == 1:
                self.set_live(cred(C))

        def write_journal_then_crash(j):
            journal_writes.append(j)
            real_wj(j)
            raise KeyboardInterrupt

        with mock.patch.object(S, "save_pool", save_then_third_login_c), \
                mock.patch.object(S, "write_journal", write_journal_then_crash):
            rc, out, err = self.call("use", "1")

        self.assertEqual(save_count["n"], 1, "前置校验：安置原号的 save_pool 必须执行过")
        self.assertEqual(rc, 1, f"应在写记录前直接 Aborted 退出(rc=1)，实际 rc={rc}, err={err}")
        self.assertNotIn("已切换", out)
        self.assertIn("刚被别的程序改了", err)
        self.assertEqual(journal_writes, [], "现场在写记录前已变化，绝不能把过时切换记录落盘")
        self.assertFalse(self.journal_exists(), "磁盘上不得残留过时的 switch-journal.json")
        self.assertEqual(self.live_files(), {LEGACY: json.dumps(cred(C))}, "别的程序刚登录的 C 一个字节不动")
        self.assertNotIn("last_switch_at", self.pool())
        self.assertNotIn("last_txn", self.pool())

        # 场景 2：直接测 do_switch（切换前 before={} 没登录，跳过第 1 步直达第 2 步），
        # 现场刚被别的程序登录为 C，且此时写盘会遇 OSError（磁盘满）：
        # 正常路径在第 1 次 unchanged() 直接抛 Aborted，不触碰 write_journal，也不报 OSError。
        pool = self.pool()
        self.set_live(cred(C))
        with mock.patch.object(S, "write_journal", side_effect=OSError(28, "No space left on device")):
            with self.assertRaises(S.Aborted):
                S.do_switch(pool, 0, {}, say=lambda _m: None)
        self.assertFalse(self.journal_exists())
        self.assertEqual(self.live_files(), {LEGACY: json.dumps(cred(C))})
        self.assertNotIn("last_txn", self.pool())

    def test_14_second_unchanged_check_prevents_partial_cross_format_write(self):
        """从老格式 B 切到新版格式 u@new.com：写完切换记录后、动文件前现场变为老格式 C。
        第二次 unchanged() 必须在 apply_exact 之前拦住并清记录，一次都不调用 apply_exact；
        若跳过，apply_exact 会先把目标 UNIFIED 写进现场，给外部程序暴露 C+u 共存的脏中间态。
        """
        self.set_live(cred(B))
        self.run_swap("save")  # #1 B（老格式 LEGACY）
        self.run_swap("add", stdin="u@new.com\n")  # #2 u@new.com（新版 UNIFIED + SESSION）
        self.assertEqual(self.emails(), [B, "u@new.com"])
        self.assertTrue(self.exists(LEGACY))
        self.assertFalse(self.exists(UNIFIED))
        self.assertFalse(self.exists(SESSION))

        real_wj = S.write_journal
        real_apply = S.apply_exact
        c_cred = cred(C)
        injected = {"done": False}
        apply_calls = []

        def write_journal_then_c(j):
            real_wj(j)
            if not injected["done"]:
                injected["done"] = True
                self.set_live(c_cred)

        def spy_apply(h, files, expect=None):
            if h == self.home:
                apply_calls.append((files, expect))
            return real_apply(h, files, expect=expect)

        with mock.patch.object(S, "write_journal", write_journal_then_c), \
                mock.patch.object(S, "apply_exact", spy_apply):
            rc, out, err = self.call("use", "2")

        self.assertTrue(injected["done"])
        self.assertEqual(apply_calls, [], "第二次 unchanged() 必须在 apply_exact 之前拦住，绝不能往现场写任何目标文件")
        self.assertEqual(rc, 1)
        self.assertNotIn("已切换", out)
        self.assertNotIn("Traceback", err)
        self.assertIn("刚被别的程序改了", err)
        self.assertNotIn(LEGACY, err, "应在进入 apply_exact 前由第二次 unchanged() 直接中止，而非撞 _Changed")
        self.assertEqual(self.live_email(), C)
        self.assertEqual(self.read(LEGACY), json.dumps(c_cred))
        self.assertFalse(self.exists(UNIFIED), "写记录后现场已变，不得先把目标 UNIFIED 写进现场")
        self.assertFalse(self.exists(SESSION), "写记录后现场已变，不得先把目标 SESSION 写进现场")
        self.assertFalse(self.journal_exists(), "未动现场即放弃，切换记录必须已清除")
        self.assertNotIn("last_switch_at", self.pool())
        self.assertNotIn("last_txn", self.pool())
        self.assertEqual(self.live_files(), {LEGACY: json.dumps(c_cred)})
        # 确认没有残留记录锁死后续命令：下一次运行不提没做完的切换，现场还是 C 的那一次登录，池里两个号原样
        pool_accounts = self.pool()["accounts"]
        nxt = json.loads(self.run_swap("list", "--json").stdout)
        self.assertEqual(nxt["live_email"], C)
        self.assertIsNone(nxt["active"])
        self.assertFalse(any("没做完" in w or "不算数" in w for w in nxt["warnings"]), nxt["warnings"])
        self.assertTrue(S.same_login(self.live_files(), {LEGACY: json.dumps(c_cred)}))
        self.assertEqual(list(self.live_files()), [LEGACY])
        self.assertEqual(self.pool()["accounts"], pool_accounts)

    def test_15a_do_switch_failed_rollback_raises_unrecovered(self):
        """切号验证失败且撤回阶段 _run_ops 失败时，do_switch 必须抛 Unrecovered（而非 Rejected/Aborted），
        保留 0.5 v2 切换记录（含 v=2、id，无 undo 字段），且不继续改写目标的失败记账。
        """
        self.seed()
        a_before = dict(self.acct(0))
        real_run_ops = S._run_ops
        calls = {"n": 0}

        def fail_on_rollback(h, ops, expect):
            if h == self.home:
                calls["n"] += 1
                if calls["n"] == 2:  # 第 1 次正向放入目标 A，第 2 次撤回恢复 B 失败
                    raise OSError(5, "Input/output error")
            return real_run_ops(h, ops, expect)

        # 目标 A 放进去之后 agy 明确说没登录（用假 agy 的真实输出，不 mock login_status）
        self.set_behavior({"per_email": {A: {"status_stderr": "Not signed in.\n", "status_exit_code": 1}}})
        self.clear_calls()
        pool = self.pool()
        before = S.snapshot().files
        with mock.patch.object(S, "_run_ops", fail_on_rollback), S.pool_lock():
            with self.assertRaises(S.Unrecovered) as cm:
                S.do_switch(pool, 0, before, say=lambda _m: None)

        self.assertEqual(calls["n"], 2, "正向放入和撤回阶段都应调用真实 HOME 的 _run_ops")
        self.assertIn("也没成", str(cm.exception))
        self.assertIn("agyswap recover", str(cm.exception))
        self.assertEqual(self.home_calls(), [["usage", "--json"], ["login", "--status"]])
        self.assertEqual(self.iso_calls(), [])
        self.assertTrue(self.journal_exists(), "恢复失败必须保留切换记录")
        j = self.read_journal()
        self.assertEqual(j.get("v"), S.JOURNAL_VERSION)
        self.assertIsInstance(j.get("id"), str)
        self.assertTrue(j["id"])
        self.assertNotIn("undo", j, "0.5 切换记录不再有 undo 字段")
        self.assertEqual(j["before_state"], "ok")
        self.assertEqual(j["step"], 1)
        self.assertIs(j["verifying"], True)
        self.assertEqual(j["undone"], [LEGACY])
        self.assertEqual(j["target_email"], A)
        self.assertEqual(j["target_files"], a_before["files"])
        self.assertEqual(j["before"], self.acct(1)["files"], "记录里的切换前登录就是刚复查过、存进池的 B 那一份")
        self.assertEqual(self.live_files(), a_before["files"], "撤回没做成：现场还是放进去的目标那组文件，没被改成别的")
        self.assertEqual(self.acct(0), {**a_before, "auto_recheck": True}, "只保留预写记号，不记拒绝结果")
        self.assertNotIn("last_switch_at", self.pool())
        self.assertNotIn("last_txn", self.pool())

        # 下一次运行（磁盘不再出错）：没提交的切换不算数，撤回成切换前的 B，逐字节等于记录里那一份
        r = self.run_swap("recover")
        self.assertIn("不算数", r.stdout)
        self.assertIn(f"已恢复到切换前的 {B}", r.stdout)
        self.assertEqual(self.live_files(), j["before"])
        self.assertFalse(self.journal_exists())
        self.assertEqual(self.acct(0), {**a_before, "auto_recheck": True})
        self.assertEqual(self.acct(1)["files"], j["before"])
        self.assertNotIn("last_txn", self.pool())
        self.assertEqual(self.home_calls(), [["usage", "--json"], ["login", "--status"]])
        self.assertEqual(self.iso_calls(), [])

    def test_15b_auto_once_failed_rollback_exits_nonzero_as_unrecovered(self):
        """两账号 auto --once（唯一候选 A）验证失败且撤回阶段 _run_ops 失败：
        必须因 Unrecovered 非 0 退出并报 stderr，保留 v2 切换记录，绝不能被 auto_cycle 吞掉后以 0 退出。
        """
        self.low()  # #1 A 正常，#2 B（当前）额度为 0
        self.run_swap("config", "others_ttl", "0")
        self.run_swap("config", "min_dwell", "0")
        real_run_ops = S._run_ops
        calls = {"n": 0}

        def fail_on_rollback(h, ops, expect):
            if h == self.home:
                calls["n"] += 1
                if calls["n"] == 2:  # 第 1 次正向放入目标 A，第 2 次撤回恢复 B 失败
                    raise OSError(5, "Input/output error")
            return real_run_ops(h, ops, expect)

        # 目标 A 放进去之后 agy 明确说没登录（用假 agy 的真实输出，不 mock login_status）
        self.set_behavior({"per_email": {A: {"status_stderr": "Not signed in.\n", "status_exit_code": 1}}})
        with mock.patch.object(S, "_run_ops", fail_on_rollback):
            rc, out, err = self.call("auto", "--once")

        self.assertEqual(calls["n"], 2, "正向放入和撤回阶段都应调用真实 HOME 的 _run_ops")
        self.assertEqual(rc, 1, f"恢复失败必须触发 Unrecovered 非 0 退出，实际 rc={rc}, out={out!r}, err={err!r}")
        self.assertEqual(out.strip(), "", "抛 Unrecovered 后不应按正常轮次打印总结")
        self.assertIn("也没成", err)
        self.assertIn("agyswap recover", err)
        self.assertNotIn("Traceback", err)
        self.assertTrue(self.journal_exists())
        j = self.read_journal()
        self.assertEqual(j.get("v"), S.JOURNAL_VERSION)
        self.assertIsInstance(j.get("id"), str)
        self.assertTrue(j["id"])
        self.assertNotIn("undo", j, "0.5 切换记录不再有 undo 字段")
        self.assertEqual(j["target_email"], A)
        self.assertEqual(j["before"], self.acct(1)["files"])
        self.assertEqual(self.live_files(), j["target_files"], "撤回没做成：现场还是放进去的目标那组文件")
        self.assertEqual(self.live_files(), self.acct(0)["files"])
        self.assertFalse(self.acct(0).get("broken"), "没了结的切换不能把目标标成登录失效")
        self.assertTrue(self.acct(0)["check_ok"], "池里 A 还是切换前隔离查询成功的那次结果")
        self.assertNotIn("last_switch_at", self.pool())
        self.assertNotIn("last_txn", self.pool())

        # 下一次运行（磁盘不再出错）：没提交的切换不算数，先撤回成切换前的 B，再照常列出
        self.clear_calls()
        data = json.loads(self.run_swap("list", "--json").stdout)
        self.assertTrue(any("不算数" in w and f"已恢复到切换前的 {B}" in w for w in data["warnings"]), data["warnings"])
        self.assertEqual(data["active"], B)
        self.assertFalse(self.journal_exists())
        self.assertTrue(S.same_login(self.live_files(), j["before"]), "回到的是切换前 B 的那一次登录")
        self.assertEqual(self.live_files(), self.acct(1)["files"])
        self.assertEqual([c for c in self.agy_calls() if c["args"] != ["usage", "--json"] or c["home"] != self.home], [],
                         "撤回之后只是照常查当前号，没有再对目标做任何放入验证")
        self.assertNotIn("last_switch_at", self.pool())
        self.assertNotIn("last_txn", self.pool())

    def test_16_final_check_rejects_same_email_different_login_generation(self):
        """清完切换记录后的最终核对必须按登录代次（刷新令牌）核对，不能只看邮箱：
        现场被换成同邮箱 A 但不同 refresh_token 的另一次登录时，必须报 Aborted、非 0 退出、不说已切换。
        """
        self.seed()
        target_rt = self.pooled(0)["token"]["refresh_token"]
        real_clear = S.clear_journal
        called = {"n": 0}

        def clear_then_swap_same_email_other_rt():
            called["n"] += 1
            real_clear()
            self.set_live(cred(A, access="other-gen", rt="rt-other-generation-a"))

        with mock.patch.object(S, "clear_journal", clear_then_swap_same_email_other_rt):
            rc, out, err = self.call("use", "1")

        self.assertEqual(called["n"], 1)
        self.assertEqual(rc, 1)
        self.assertNotIn("已切换", out)
        self.assertNotIn("Traceback", err)
        self.assertIn("又被别的程序改了", err)
        self.assertIn("已经记了账", err, "提交之后才被改的，要照实说账已经记了")
        self.assertEqual(self.live_email(), A)
        self.assertEqual(self.live_files(),
                         {LEGACY: json.dumps(cred(A, access="other-gen", rt="rt-other-generation-a"))},
                         "别的程序换上去的那一次登录原样留着")
        self.assertEqual(self.pooled(0)["token"]["refresh_token"], target_rt, "池里的 A 仍是验证过的那一次登录")
        self.assertTrue(self.acct(0)["check_ok"])
        self.assertTrue(self.pool().get("last_txn"), "提交点在清记录之前，账号池已落盘记账")
        self.assertIn("last_switch_at", self.pool())
        self.assertFalse(self.journal_exists())

        # 下一次运行：切换已经提交、记录也清了，没有东西要撤；现场那份和池里的 A 不是同一次登录，
        # 照实说有冲突，不把它当成池里的 A 去记账、收文件
        a_rec = self.acct(0)
        nxt = json.loads(self.run_swap("list", "--json").stdout)
        self.assertTrue(nxt["conflict"])
        self.assertIsNone(nxt["active"])
        self.assertFalse(any("没做完" in w or "不算数" in w for w in nxt["warnings"]), nxt["warnings"])
        self.assertEqual(self.live()["token"]["refresh_token"], "rt-other-generation-a")
        self.assertEqual(self.acct(0), a_rec, "另一次登录的东西一样都不能记到池里这条 A 头上")

    def test_forward_step_on_disk_precedes_each_planned_file_and_skips_equal_scope(self):
        self.set_live(cred(B))
        self.put(SCOPE, "same-scope")
        self.run_swap("save")
        self.run_swap("add", stdin="u@new.com\n")
        pool = self.pool()
        pool["accounts"][1]["files"][SCOPE] = "same-scope"
        self.write_pool(pool)
        before = self.live_files()
        target = self.acct(1)["files"]
        self.set_behavior({"refresh_on_usage": False})
        self.clear_calls()
        real_run_ops = S._run_ops
        checkpoints = []

        def observe_before_file(h, ops, expect):
            if h == self.home:
                j = self.read_journal()
                checkpoints.append((j["id"], j["step"], ops, self.live_files()))
            return real_run_ops(h, ops, expect)

        with mock.patch.object(S, "_run_ops", observe_before_file):
            rc, out, err = self.call("use", "2")
        self.assertEqual(rc, 0, err)
        self.assertIn("已切换", out)
        committed = self.pool()["last_txn"]
        self.assertEqual(checkpoints, [
            (committed, 1, [(UNIFIED, target[UNIFIED])], before),
            (committed, 2, [(LEGACY, None)], {**before, UNIFIED: target[UNIFIED]}),
            (committed, 3, [(SESSION, "")], {SCOPE: "same-scope", UNIFIED: target[UNIFIED]}),
        ])
        self.assertEqual(self.live_files(), target)
        self.assertEqual(self.acct(1)["files"], target)
        self.assertFalse(self.journal_exists())
        self.assertEqual(self.home_calls(), [["usage", "--json"], ["login", "--status"], ["usage", "--json"]])
        self.assertEqual(self.iso_calls(), [])

    def test_interrupt_after_writing_initial_journal_reports_login_unchanged(self):
        self.seed()
        self.set_behavior({"refresh_on_usage": False})
        before = self.live_files()
        self.clear_calls()
        real_write_journal = S.write_journal
        interruption = SystemExit(143)
        checkpoints, notes = [], []

        def cut_after_journal(j):
            real_write_journal(j)
            checkpoints.append((self.read_journal()["step"], self.live_files()))
            raise interruption

        with mock.patch.object(S, "write_journal", cut_after_journal), S.pool_lock():
            with self.assertRaises(SystemExit) as raised:
                S.do_switch(S.load_pool(), 0, before, say=notes.append)
        self.assertIs(raised.exception, interruption)
        self.assertEqual(checkpoints, [(0, before)])
        self.assertTrue(any("切换被打断" in msg and "登录没有变" in msg for msg in notes), notes)
        self.assertEqual(self.live_files(), before)
        self.assertFalse(self.journal_exists())
        self.assertNotIn("last_txn", self.pool())
        self.assertEqual(self.agy_calls(), [{"home": self.home, "args": ["usage", "--json"]}])

    def test_rejection_interrupt_reports_rollback_or_result_recording_phase(self):
        self.seed()
        self.set_behavior({"refresh_on_usage": False, "per_email": {A: {
            "usage_stderr": "network timeout\n", "usage_exit_code": 1,
        }}})
        before = self.live_files()
        target = self.acct(0)
        real_run_ops, real_save_pool = S._run_ops, S.save_pool
        for phase in ("rollback", "record"):
            with self.subTest(phase=phase):
                self.clear_calls()
                notes, checkpoints = [], []
                interruption = KeyboardInterrupt()

                def cut_during_undo(h, ops, expect):
                    if phase == "rollback" and h == self.home and (LEGACY, before[LEGACY]) in ops:
                        checkpoints.append((self.read_journal()["step"], self.live_files()))
                        raise interruption
                    return real_run_ops(h, ops, expect)

                def cut_before_recording(pool):
                    if phase == "record" and pool["accounts"][0].get("last_kind") == "other":
                        checkpoints.append((self.journal_exists(), self.live_files()))
                        raise interruption
                    return real_save_pool(pool)

                with mock.patch.object(S, "_run_ops", cut_during_undo), \
                        mock.patch.object(S, "save_pool", cut_before_recording), S.pool_lock():
                    with self.assertRaises(KeyboardInterrupt) as raised:
                        S.do_switch(S.load_pool(), 0, before, say=notes.append,
                                    accept=lambda q: "目标本轮不合要求")
                self.assertIs(raised.exception, interruption)
                self.assertEqual(self.acct(0), {**target, "auto_recheck": True})
                self.assertNotIn("last_txn", self.pool())
                self.assertEqual(self.home_calls(), [["usage", "--json"], ["login", "--status"], ["usage", "--json"]])
                self.assertEqual(self.iso_calls(), [])
                if phase == "rollback":
                    self.assertEqual(checkpoints, [(1, target["files"])])
                    self.assertTrue(any("撤回又被打断" in msg and "切换记录留在" in msg for msg in notes), notes)
                    self.assertEqual(self.live_files(), target["files"])
                    self.assertEqual(self.read_journal()["undone"], [LEGACY])
                    rr, _out, err = self.call("recover")
                    self.assertEqual(rr, 0, err)
                else:
                    self.assertEqual(checkpoints, [(False, before)])
                    self.assertTrue(any("记进账号池时被打断" in msg for msg in notes), notes)
                self.assertEqual(self.live_files(), before)
                self.assertFalse(self.journal_exists())
                self.assertEqual(self.acct(0), {**target, "auto_recheck": True})
                self.assertEqual(self.acct(1)["files"], before)


class VerifyTargetGapTest(Review2Base):
    """变异 17：_verify_target 必须核对 login_status 返回的邮箱与目标邮箱一致。"""

    def test_17_verify_target_rejects_mismatched_status_email_and_rolls_back(self):
        """放入目标 A 的登录文件后，现场文件未变，但 agy login --status 认成了别的邮箱 C：
        必须拒绝切换、恢复到切换前的 B、清记录且不写 last_switch_at。
        """
        self.seed()
        b_rt = self.live()["token"]["refresh_token"]
        a_files_before = dict(self.acct(0)["files"])
        self.set_behavior({
            "per_email": {
                A: {
                    "status_stdout": f"Signed in as {C} (Google OAuth).\n",
                    "status_exit_code": 0,
                }
            }
        })

        r = self.run_swap("use", "1", ok=False)

        self.assertNotIn("已切换", r.stdout)
        self.assertNotIn("Traceback", r.stderr)
        self.assertIn("认成了", r.stderr)
        self.assertIn(C, r.stderr)
        self.assertIn("已恢复", r.stderr)
        self.assertEqual(self.live_email(), B)
        self.assertEqual(self.live()["token"]["refresh_token"], b_rt)
        self.assertEqual(self.live_files(), self.acct(1)["files"], "撤回后现场逐字节就是切走前刚复查过、存进池的 B 那组文件")
        self.assertFalse(self.journal_exists())
        self.assertNotIn("last_switch_at", self.pool())
        self.assertNotIn("last_txn", self.pool())
        self.assertFalse(self.acct(0)["check_ok"])
        self.assertFalse(self.acct(0).get("broken"))
        self.assertEqual(self.acct(0).get("last_kind"), "other", "agy 认成别的号不是明确的登录失效")
        self.assertIn(C, self.acct(0).get("last_error") or "")
        self.assertEqual(self.acct(0)["files"], a_files_before, "没验证过的目标文件不能改写池里那份")

    def test_undo_after_verified_call_does_not_adopt_later_external_scope(self):
        self.seed()
        pool = self.pool()
        pool["accounts"][0]["files"][SCOPE] = "scope-a"
        self.write_pool(pool)
        self.set_behavior({"refresh_on_usage": False})
        target = self.acct(0)
        before = self.live_files()
        self.clear_calls()
        injected = []

        def refuse_after_external_write(q):
            injected.append((self.live_files(), self.read_journal()["step"], bool(q.usage)))
            self.put(SCOPE, "external-scope-after-verification")
            return "拒绝此次切换"

        with S.pool_lock(), self.assertRaises(S.Unrecovered) as raised:
            S.do_switch(S.load_pool(), 0, before, say=lambda _: None, accept=refuse_after_external_write)
        self.assertEqual(injected, [(target["files"], 2, True)])
        self.assertIn(SCOPE, str(raised.exception))
        self.assertEqual(self.live_files(), {**target["files"], SCOPE: "external-scope-after-verification"})
        j = self.read_journal()
        self.assertEqual(j["step"], 2)
        self.assertNotIn("undone", j)
        self.assertIs(j["verifying"], True)
        self.assertEqual(j["before"], before)
        self.assertEqual(j["target_files"], target["files"])
        self.assertEqual(self.acct(1)["files"], before)
        self.assertNotIn("last_txn", self.pool())
        self.assertEqual(self.acct(0), {**target, "auto_recheck": True})
        self.assertEqual(self.home_calls(), [["usage", "--json"], ["login", "--status"], ["usage", "--json"]])
        self.assertEqual(self.iso_calls(), [])

    def test_undo_after_interrupted_unchecked_call_adopts_target_agy_scope(self):
        self.seed()
        self.set_behavior({"refresh_on_usage": False, "per_email": {A: {
            "write_scope_on_usage": "agy-updated-scope",
        }}})
        pool = self.pool()
        pool["accounts"][0]["files"][SCOPE] = "scope-a"
        self.write_pool(pool)
        target = self.acct(0)
        before = self.live_files()
        self.clear_calls()
        real_usage = S.query_usage
        cut = KeyboardInterrupt()
        checkpoints, notes = [], []

        def cut_after_target_agy_exits():
            q = real_usage()
            if self.live_email() == A:
                checkpoints.append((self.read_journal()["step"], self.live_files(), bool(q.usage)))
                raise cut
            return q

        with mock.patch.object(S, "query_usage", cut_after_target_agy_exits), S.pool_lock():
            with self.assertRaises(KeyboardInterrupt) as raised:
                S.do_switch(S.load_pool(), 0, before, say=notes.append)
        self.assertIs(raised.exception, cut)
        self.assertEqual(checkpoints, [(2, {**target["files"], SCOPE: "agy-updated-scope"}, True)])
        self.assertTrue(any("切换被打断" in msg and "已恢复" in msg for msg in notes), notes)
        self.assertEqual(self.live_files(), before)
        self.assertEqual(self.acct(1)["files"], before)
        self.assertFalse(self.journal_exists())
        self.assertNotIn("last_txn", self.pool())
        self.assertEqual(self.acct(0), {**target, "auto_recheck": True})
        self.assertEqual(self.home_calls(), [["usage", "--json"], ["login", "--status"], ["usage", "--json"]])
        self.assertEqual(self.iso_calls(), [])

    # 认证拒绝标 broken，但不能混进非认证失败的现场冷却计数。
    # （当初标过 expectedFailure：代码改对之后去掉了，现在是回归测试。）
    def test_auth_rejection_marks_broken_without_incrementing_live_rejects(self):
        self.seed()
        self.set_behavior({"refresh_on_usage": False, "per_email": {A: {
            "status_stderr": "Error: not signed in; run 'agy login' to sign in\n", "status_exit_code": 1,
        }}})
        before = self.live_files()
        target_files = self.acct(0)["files"]
        self.clear_calls()

        rc, out, err = self.call("use", "1")

        self.assertEqual(rc, 1)
        self.assertNotIn("已切换", out)
        self.assertIn("已恢复", err)
        self.assertEqual(self.live_files(), before)
        self.assertFalse(self.journal_exists())
        self.assertNotIn("last_txn", self.pool())
        self.assertEqual(self.home_calls(), [["usage", "--json"], ["login", "--status"]])
        self.assertEqual(self.iso_calls(), [])
        acc = self.acct(0)
        self.assertEqual(acc["files"], target_files)
        self.assertEqual(acc["last_kind"], "auth")
        self.assertTrue(acc["broken"])
        self.assertNotIn("live_rejects", acc)
        self.assertNotIn("live_rejected_at", acc)


class IsolatedProblemsAndImportGapTest(Review2Base):
    """变异 18～20：隔离查询与导入的附属文件 problem 校验及 login_status 邮箱核对。"""

    def test_18_query_account_discards_result_when_aux_file_has_problem(self):
        """隔离查询 A 期间，主令牌正常刷新（same_login 仍为 True），但附属文件 SCOPE 超大导致 snap.problems 非空：
        本次查询结果必须作废，不能更新 A 的额度、不能把残缺快照写回池、check_ok=False、fresh=False。
        """
        self.seed()
        a_files_before = dict(self.acct(0)["files"])
        self.set_quota(**{A: {"gemini-weekly": 0.91}})
        self.set_behavior({
            "per_email": {
                A: {
                    "write_scope_on_usage": "x" * (S.MAX_AUTH_FILE + 1),
                }
            }
        })

        r = self.run_swap("list", "-r", "--json")
        data = json.loads(r.stdout)

        self.assertFalse(data["accounts"][0]["fresh"], "临时目录有 snap.problems 时结果不算 fresh")
        self.assertTrue(any("变了样" in w and A in w for w in data["warnings"]), data["warnings"])
        self.assertFalse(self.acct(0)["check_ok"])
        self.assertFalse(self.acct(0).get("broken"), "临时目录读不全不是登录失效")
        self.assertEqual(self.acct(0).get("last_kind"), "other")
        self.assertAlmostEqual(self.weekly(0), 0.25, msg="不得采纳 snap.problems 非空那次查到的 91%")
        self.assertEqual(self.acct(0)["files"], a_files_before, "不得把残缺快照写回池")
        self.assertEqual(self.leftovers("iso-"), [])

    def test_19_import_login_rejects_mismatched_status_email(self):
        """add --from 导入登录文件（邮箱为 C），但隔离目录里 agy login --status 认成了 D：
        必须拒绝入池，不改账号池，不改来源目录，无临时目录残留。
        """
        self.seed()
        pool_before = self.read_bytes(self.pool_path)
        src = os.path.join(self.home, "src_c_mismatch")
        os.makedirs(os.path.join(src, ".gemini", "antigravity-cli"))
        src_tok = os.path.join(src, LEGACY)
        with open(src_tok, "w", encoding="utf-8") as f:
            json.dump(cred(C), f)
        src_before = self.read_bytes(src_tok)

        self.set_behavior({
            "per_email": {
                C: {
                    "status_stdout": f"Signed in as {D} (Google OAuth).\n",
                    "status_exit_code": 0,
                }
            }
        })

        self.clear_calls()
        r = self.run_swap("add", "--from", src, ok=False)

        self.assertNotIn("Traceback", r.stderr)
        self.assertIn("没存进池里", r.stderr)
        self.assertIn(D, r.stderr, "要说出 agy 把它认成了谁")
        self.assertEqual(self.emails(), [A, B])
        self.assertEqual(self.read_bytes(self.pool_path), pool_before)
        self.assertEqual(self.read_bytes(src_tok), src_before)
        self.assertEqual(self.leftovers("iso-"), [])
        self.assertEqual(self.leftovers("kept-iso-"), [])
        calls = self.agy_calls()
        self.assertIn(["login", "--status"], [c["args"] for c in calls], "前置条件：确实拿去让 agy 认过")
        self.assertTrue(all(c["home"] not in (self.home, src) for c in calls), "验证只在另一个临时目录里做，不碰现场和来源目录")

    def test_20_import_login_rejects_when_iso_aux_file_has_problem(self):
        """add --from 验证期间，临时目录主令牌正常刷新（same_login 仍为 True），
        但附属文件 SCOPE 超大导致 got.problems 非空：必须拒绝入池，不改账号池，不改来源目录。
        """
        self.seed()
        pool_before = self.read_bytes(self.pool_path)
        src = os.path.join(self.home, "src_c_aux_problem")
        os.makedirs(os.path.join(src, ".gemini", "antigravity-cli"))
        src_tok = os.path.join(src, LEGACY)
        with open(src_tok, "w", encoding="utf-8") as f:
            json.dump(cred(C), f)
        src_before = self.read_bytes(src_tok)

        oversized_scope = "x" * (S.MAX_AUTH_FILE + 1)
        self.set_behavior({
            "per_email": {
                C: {
                    "write_scope_on_usage": oversized_scope,
                }
            }
        })

        self.clear_calls()
        r = self.run_swap("add", "--from", src, ok=False)

        self.assertNotIn("Traceback", r.stderr)
        self.assertIn("没存进池里", r.stderr)
        self.assertIn("变了样", r.stderr)
        self.assertEqual(self.emails(), [A, B])
        self.assertEqual(self.read_bytes(self.pool_path), pool_before)
        self.assertEqual(self.read_bytes(src_tok), src_before)
        self.assertFalse(os.path.exists(os.path.join(src, SCOPE)), "来源目录里不能多出 agy 验证时写的文件")
        self.assertEqual(self.leftovers("iso-"), [])
        (kept,) = self.leftovers("kept-iso-")
        kept_dir = os.path.join(self.data_dir, kept)
        self.assertTrue(os.path.isfile(os.path.join(kept_dir, S.KEEP_MARK)))
        with open(os.path.join(kept_dir, LEGACY), encoding="utf-8") as f:
            kept_token = json.load(f)
        self.assertIsNotNone(S._parse_time(kept_token["token"].pop("expiry")))
        self.assertEqual(kept_token, cred(C, access="ok+r"))
        self.assertEqual(self.read_bytes(os.path.join(kept_dir, SCOPE)), oversized_scope.encode("utf-8"))
        calls = self.agy_calls()
        self.assertIn(["usage", "--json"], [c["args"] for c in calls], "前置条件：确实查过额度（scope 就是那时被写坏的）")
        self.assertTrue(all(c["home"] not in (self.home, src) for c in calls), "验证只在另一个临时目录里做，不碰现场和来源目录")


class CmdAddGapTest(Review2Base):
    """变异 21：cmd_add --from 导入来源目录时不得跳过 got.problems 检查。"""

    def test_21_add_from_dir_rejects_incomplete_snapshot(self):
        # 场景 1：来源目录主令牌有效，但附属文件过大（读不全）
        src1 = os.path.join(self.home, "src_oversized_scope")
        os.makedirs(os.path.join(src1, ".gemini", "antigravity-cli"), exist_ok=True)
        os.makedirs(os.path.join(src1, ".config", "antigravity"), exist_ok=True)
        tok1 = os.path.join(src1, LEGACY)
        scope1 = os.path.join(src1, SCOPE)
        with open(tok1, "w", encoding="utf-8") as f:
            json.dump(cred(A), f)
        big_scope = "x" * (S.MAX_AUTH_FILE + 1)
        with open(scope1, "w", encoding="utf-8") as f:
            f.write(big_scope)
        tok1_before = self.read_bytes(tok1)

        self.clear_calls()
        r1 = self.run_swap("add", "--from", src1, ok=False)
        self.assertIn("读不完整", r1.stderr)
        self.assertNotIn("Traceback", r1.stderr)
        self.assertFalse(os.path.exists(self.pool_path), "来源目录读不全时不得写入账号池")
        self.assertEqual(self.agy_calls(), [], "来源目录读不全时不应调用 agy 验证")
        self.assertEqual(self.read_bytes(tok1), tok1_before)
        self.assertEqual(self.read_bytes(scope1), big_scope.encode("utf-8"))

        # 场景 2：来源目录老令牌有效，但新版令牌文件是符号链接（不是普通文件）
        src2 = os.path.join(self.home, "src_symlink_unified")
        os.makedirs(os.path.join(src2, ".gemini", "antigravity-cli"), exist_ok=True)
        with open(os.path.join(src2, LEGACY), "w", encoding="utf-8") as f:
            json.dump(cred(A), f)
        outside = os.path.join(self.home, "outside_unified.json")
        with open(outside, "w", encoding="utf-8") as f:
            json.dump(cred(B, unified=True), f)
        link_path = os.path.join(src2, UNIFIED)
        os.symlink(outside, link_path)

        self.clear_calls()
        r2 = self.run_swap("add", "--from", src2, ok=False)
        self.assertIn("读不完整", r2.stderr)
        self.assertNotIn("Traceback", r2.stderr)
        self.assertFalse(os.path.exists(self.pool_path), "来源目录含符号链接令牌文件时不得导入")
        self.assertEqual(self.agy_calls(), [])
        self.assertTrue(os.path.islink(link_path))


class CmdSaveGapTest(Review2Base):
    """变异 22～24：cmd_save 对读不全附属文件、并发改登录、冲突失效登录的保护。"""

    def test_22_save_rejects_incomplete_aux_file_without_calling_agy(self):
        self.set_live(cred(A))
        big_scope = "s" * (S.MAX_AUTH_FILE + 1)
        self.put(SCOPE, big_scope)
        before_legacy = self.read(LEGACY)

        # 普通场景：读不全时绝不能调 agy，也不能让 agy 刷新现场令牌
        self.clear_calls()
        r1 = self.run_swap("save", ok=False)
        self.assertIn("读不完整", r1.stderr)
        self.assertNotIn("Traceback", r1.stderr)
        self.assertEqual(self.agy_calls(), [], "附属文件读不全时绝不能调用 agy")
        self.assertEqual(self.read(LEGACY), before_legacy, "读不全时不得改动现场令牌文件")
        self.assertEqual(self.read(SCOPE), big_scope)
        self.assertFalse(os.path.exists(self.pool_path))

        # 更严格场景：即便 agy usage 会覆写 SCOPE，save 也在调 agy 前拦截，绝不能写池或覆写 SCOPE
        self.set_behavior({"write_scope_on_usage": "u0123456789abcdef"})
        self.clear_calls()
        r2 = self.run_swap("save", ok=False)
        self.assertIn("读不完整", r2.stderr)
        self.assertEqual(self.agy_calls(), [])
        self.assertEqual(self.read(LEGACY), before_legacy)
        self.assertEqual(self.read(SCOPE), big_scope)
        self.assertFalse(os.path.exists(self.pool_path))

    def test_23_save_aborts_when_live_login_changes_during_usage_query(self):
        self.set_live(cred(B))
        self.run_swap("save")
        pool_before = self.read_bytes(self.pool_path)

        # 现场换成未入池的 A；在 query_usage 查完后、返回前，别的程序把现场改成了 C
        self.set_live(cred(A))
        real_query_usage = S.query_usage
        injected = {"n": 0}

        def query_then_live_becomes_c(h=None):
            q = real_query_usage(h)
            if h is None:
                injected["n"] += 1
                self.set_live(cred(C))
            return q

        with mock.patch.object(S, "query_usage", query_then_live_becomes_c):
            rc, out, err = self.call("save")

        self.assertEqual(injected["n"], 1)
        self.assertEqual(rc, 1)
        self.assertEqual(out, "")
        self.assertIn("别的程序改了", err)
        self.assertIn("没存", err)
        self.assertEqual(self.emails(), [B], "查额度期间现场变了，不能把 A 写进账号池")
        self.assertEqual(self.read_bytes(self.pool_path), pool_before, "池文件不得被改写")
        self.assertEqual(self.live_files(), {LEGACY: json.dumps(cred(C))}, "现场刚换上去的 C 不得被改动")

    def test_24_save_conflicting_dead_login_does_not_mark_pooled_good_login_broken(self):
        self.seed()
        pool_before = self.read_bytes(self.pool_path)
        b_before = dict(self.acct(1))

        # 现场换成同邮箱 B 的另一次（已失效）登录，与池里验证过的 B 冲突
        self.set_live(cred(B, access="REVOKED", rt="rt-conflict-dead-b"))
        r = self.run_swap("save", ok=False)

        self.assertIn("已经失效", r.stderr)
        self.assertEqual(self.acct(1), b_before, "冲突失效登录不得改动池里原来的好登录记录")
        self.assertFalse(self.acct(1).get("broken"), "池里原来的好登录绝不能被标为 broken")
        self.assertTrue(self.acct(1).get("check_ok"))
        self.assertNotIn("last_error", self.acct(1))
        self.assertEqual(self.read_bytes(self.pool_path), pool_before, "池文件一个字节都不应被改写")
        self.assertEqual(self.live()["token"]["refresh_token"], "rt-conflict-dead-b")


class CmdRmGapTest(Review2Base):
    """变异 25：cmd_rm 等待确认后必须按邮箱重新查找下标，不能沿用确认前的旧下标。"""

    def test_25a_rm_rechecks_by_email_when_earlier_account_removed_during_prompt(self):
        """等确认的时候前面的号被别的进程删了、下标整体前移：必须按邮箱重新找到要删的那个号。
        用四个号、删中间的 C，这样「沿用旧下标」（会碰到 D）、「总是备份第一个」（会备份 B）和正确做法
        三者的结果都不一样；C 还带着旧版本留下的 other_files，备份里要有整条记录。
        """
        self.seed_three()  # #1 A, #2 B, #3 C
        self.set_live(cred(D))
        self.run_swap("save")  # #4 D（现场登录着 D）
        p = self.pool()
        p["accounts"][2]["other_files"] = {LEGACY + ".old": "旧版本收进来的东西"}
        self.write_pool(p)
        b_rec, c_rec, d_rec = self.acct(1), self.acct(2), self.acct(3)
        live_before = self.live_files()
        prompts = []

        def confirm_after_a_removed(prompt):
            # 等待确认期间另一个进程删掉了 #1 A，池变为 [B, C, D]，C 的下标从 2 变成 1（旧下标 2 现在是 D）
            prompts.append(prompt)
            p = self.pool()
            del p["accounts"][0]
            self.write_pool(p)
            return "y"

        with mock.patch("builtins.input", confirm_after_a_removed):
            rc, out, err = self.call("rm", "3")

        self.assertEqual(rc, 0, msg=f"按邮箱复核应准确删掉 C：out={out}\nerr={err}")
        self.assertEqual(len(prompts), 1)
        self.assertIn(C, prompts[0], "确认的时候问的就是 C")
        self.assertIn(C, out)
        self.assertEqual(self.emails(), [B, D], "应删掉 C，B 和旧下标位置上的 D 都要留着")
        self.assertEqual(self.acct(0), b_rec)
        self.assertEqual(self.acct(1), d_rec)
        self.assertNotIn("unmanaged", self.pool(), "删的不是正登录着的号，不记「删掉的当前登录」")
        baks = self.leftovers("replaced-")
        self.assertEqual(len(baks), 1)
        self.assertIn(baks[0], out, "要告诉用户删掉的那份另存在哪")
        with open(os.path.join(self.data_dir, baks[0]), encoding="utf-8") as f:
            bak = json.load(f)
        self.assertEqual(bak["files"], c_rec["files"], "备份的必须是被删掉的 C，不是第一个号、也不是旧下标上的号")
        self.assertEqual(bak["email"], C)
        self.assertEqual(bak["other_files"], c_rec["other_files"], "旧版本留下的 other_files 跟着整条记录一起备份")
        self.assertEqual(self.live_files(), live_before, "rm 不动 agy 当前登录")

    def test_25b_rm_reports_missing_when_target_removed_and_pool_shrinks_during_prompt(self):
        self.seed()  # #1 A, #2 B
        a_rec = self.acct(0)

        def confirm_after_b_removed(_prompt):
            # 等待确认期间 B 已经被别的进程删掉，池缩短为 [A]（原下标 1 已越界）
            p = self.pool()
            del p["accounts"][1]
            self.write_pool(p)
            return "y"

        with mock.patch("builtins.input", confirm_after_b_removed):
            rc, _out, err = self.call("rm", "2")

        self.assertEqual(rc, 1)
        self.assertIn("已经不在池里了", err)
        self.assertIn(B, err)
        self.assertNotIn("Traceback", err)
        self.assertEqual(self.emails(), [A], "池里剩下的 A 不得受损")
        self.assertEqual(self.acct(0), a_rec)
        self.assertEqual(self.leftovers("replaced-"), [])


class CmdListGapTest(Review2Base):
    """变异 26～27：list 查额度期间现场变化不得落盘；默认命令支持 -r / --refresh。"""

    def test_26_list_does_not_write_usage_when_live_changes_mid_query(self):
        self.seed()  # #1 A (25%), #2 B (75%, 当前)
        p = self.pool()
        p["accounts"][1]["checked_at"] = "2020-01-01T00:00:00+00:00"
        self.write_pool(p)
        pool_before = self.read_bytes(self.pool_path)
        b_before = dict(self.acct(1))

        # 把 B 的实时额度改成与缓存明显不同的值，验证绝不会写入池
        self.set_quota(**{B: {"gemini-5h": 0.11, "gemini-weekly": 0.12}})
        real_query_usage = S.query_usage
        injected = {"n": 0}

        def query_then_live_becomes_c(h=None):
            q = real_query_usage(h)
            if h is None:
                injected["n"] += 1
                self.set_live(cred(C))
            return q

        with mock.patch.object(S, "query_usage", query_then_live_becomes_c):
            rc, out, err = self.call("list", "--json")

        self.assertEqual(injected["n"], 1)
        self.assertEqual(rc, 0, msg=err)
        data = json.loads(out)
        self.assertTrue(any("没记" in w for w in data["warnings"]), msg=data["warnings"])
        self.assertEqual(data["live_email"], C)
        self.assertIsNone(data["active"])
        self.assertFalse(data["accounts"][1]["fresh"])
        self.assertEqual(self.read_bytes(self.pool_path), pool_before, "提示没记时池文件一个字节都不应改写")
        self.assertEqual(self.acct(1), b_before, "池里 B 的 usage 和 checked_at 都不应被更新")
        self.assertAlmostEqual(self.weekly(1), 0.75)
        self.assertEqual(self.live_files(), {LEGACY: json.dumps(cred(C))}, "现场刚换上去的 C 不得被改动")

    def test_27_default_command_supports_short_and_long_refresh_flags(self):
        self.seed()  # #1 A (25%), #2 B (当前)

        # 默认命令 + -r
        self.set_quota(**{A: {"gemini-weekly": 0.66}})
        self.clear_calls()
        r1 = self.run_swap("-r", "--json")
        d1 = json.loads(r1.stdout)
        self.assertTrue(d1["accounts"][0]["fresh"])
        self.assertAlmostEqual(d1["accounts"][0]["usage"]["buckets"]["gemini-weekly"]["remaining"], 0.66)
        self.assertAlmostEqual(self.weekly(0), 0.66)
        self.assertTrue(
            any(c["home"] != self.home and c["args"] == ["usage", "--json"] for c in self.agy_calls()),
            "默认命令 -r 应在隔离目录重查非当前号",
        )

        # 默认命令 + --refresh
        self.set_quota(**{A: {"gemini-weekly": 0.88}})
        self.clear_calls()
        r2 = self.run_swap("--refresh", "--json")
        d2 = json.loads(r2.stdout)
        self.assertTrue(d2["accounts"][0]["fresh"])
        self.assertAlmostEqual(d2["accounts"][0]["usage"]["buckets"]["gemini-weekly"]["remaining"], 0.88)
        self.assertAlmostEqual(self.weekly(0), 0.88)
        self.assertTrue(
            any(c["home"] != self.home and c["args"] == ["usage", "--json"] for c in self.agy_calls()),
            "默认命令 --refresh 应在隔离目录重查非当前号",
        )


class AutoCycleGapTest(Review2Base):
    """变异 28～30：auto_cycle 的候选阈值过滤、换后查额度失败验收、当场再查跳过逻辑。"""

    def test_28_candidate_not_above_threshold_is_not_attempted_even_if_higher_than_current(self):
        self.seed()  # #1 A, #2 B (当前)
        self.run_swap("config", "others_ttl", "0")
        self.run_swap("config", "min_dwell", "0")

        # 默认 threshold=5%：A 为 3%（低于阈值）或 5%（刚好等于阈值），都高于当前 B 的 1%，但都不得尝试切过去
        for cand_rem in (0.03, 0.05):
            self.set_quota(**{B: {"gemini-5h": 0.01}, A: {"gemini-5h": cand_rem, "gemini-weekly": 0.9}})
            b_token_before = self.live()["token"]["access_token"]
            self.clear_calls()

            r = self.run_swap("auto", "--once")

            self.assertEqual(self.live_email(), B, msg=f"cand_rem={cand_rem}")
            self.assertIn("等恢复", r.stdout, msg=f"cand_rem={cand_rem}")
            self.assertNotIn("没成", r.stdout, msg=f"cand_rem={cand_rem}")
            self.assertFalse(self.journal_exists(), msg=f"cand_rem={cand_rem}")
            self.assertNotIn("last_switch_at", self.pool(), msg=f"cand_rem={cand_rem}")
            calls = self.agy_calls()
            self.assertEqual(
                [c for c in calls if c["args"] == ["login", "--status"]],
                [],
                f"cand_rem={cand_rem}: 候选不高于阈值时绝不能进入切换流程调用 login --status",
            )
            home_usages = [c for c in calls if c["home"] == self.home and c["args"] == ["usage", "--json"]]
            self.assertEqual(
                len(home_usages),
                1,
                f"cand_rem={cand_rem}: 真实 HOME 只应查入口那 1 次，不得切前复查或试切",
            )
            self.assertEqual(self.live()["token"]["access_token"], b_token_before + "+r")

    def test_29_accept_rejects_target_when_post_switch_usage_query_fails(self):
        self.seed()  # #1 A, #2 B (当前)
        self.run_swap("config", "others_ttl", "900")
        self.run_swap("config", "min_dwell", "0")
        # 先把 A 刷出新鲜缓存（age <= RECHECK_AGE，本轮直接尝试切向 A）
        self.run_swap("list", "-r")

        self.set_quota(**{B: {"gemini-5h": 0.0}})
        # 切到 A 之后，login --status 正常，但查额度遭遇网络超时（kind="other", usage=None）
        self.set_behavior({
            "per_email": {
                A: {
                    "usage_stderr": "dial tcp 127.0.0.1:40123: i/o timeout\n",
                    "usage_exit_code": 1,
                }
            }
        })

        r = self.run_swap("auto", "--once")

        self.assertEqual(self.live_email(), B, "换过去后查目标额度失败，必须撤回恢复到原号 B")
        self.assertNotIn("已切换", r.stdout)
        self.assertIn("i/o timeout", r.stdout)
        self.assertFalse(self.journal_exists())
        self.assertNotIn("last_switch_at", self.pool())

        a0 = self.acct(0)
        self.assertFalse(a0["check_ok"])
        self.assertFalse(a0.get("broken"), "网络超时不是认证失效，不能标 broken")
        self.assertIn("i/o timeout", a0.get("last_error", ""), "池里 last_error 应保留真实查询失败原因")
        self.assertIn("查额度没成", a0.get("last_error", ""))
        self.assertNotIn("数字不全", a0.get("last_error", ""), "查额度失败不能被误记为额度数字不全")

        self.assertEqual(a0.get("last_kind"), "other")
        self.assertAlmostEqual(self.weekly(0), 0.25, msg="没查到新数字，池里留着的还是以前那份旧缓存（看着够换）")
        self.assertEqual(self.live_files(), self.acct(1)["files"], "撤回后现场逐字节就是切走前刚复查过的 B 那组文件")
        self.assertNotIn("last_txn", self.pool())

        # 通过 list --json 确认对外暴露的 last_error 也准确记录失败原因
        listed = json.loads(self.run_swap("list", "--cached", "--json").stdout)
        self.assertIn("i/o timeout", listed["accounts"][0]["last_error"])

        # 真的再跑一轮：A 的旧缓存看着还有 25%，但最近一次检查没成功 —— 不能再凭旧数字去切它，
        # 失败重试的间隔（默认 120 秒）没到也不重查；这一轮只查当前号，不放入、不验证
        a_after_round1 = self.acct(0)
        self.clear_calls()
        r2 = self.run_swap("auto", "--once")
        self.assertIn("等恢复", r2.stdout)
        self.assertNotIn("已切换", r2.stdout)
        calls2 = self.agy_calls()
        self.assertEqual([(c["home"] == self.home, c["args"]) for c in calls2], [(True, ["usage", "--json"])],
                         f"第二轮只应查一次当前号：{calls2}")
        self.assertEqual(self.acct(0), a_after_round1)
        self.assertEqual(self.live_files(), self.acct(1)["files"])
        self.assertFalse(self.journal_exists())
        self.assertNotIn("last_switch_at", self.pool())
        self.assertNotIn("last_txn", self.pool())

    def test_30a_candidate_failing_live_recheck_is_skipped_without_switching(self):
        self.seed()  # #1 A, #2 B (当前)
        self.run_swap("config", "others_ttl", "900")
        self.run_swap("config", "min_dwell", "0")
        self.run_swap("list", "-r")  # A 缓存 25%

        # 把 A 的 checked_at 调到 120 秒前：<= others_ttl(900) 所以初筛进候选，> RECHECK_AGE(60) 所以动手前当场再查
        p = self.pool()
        p["accounts"][0]["checked_at"] = (
            S.now_utc() - datetime.timedelta(seconds=120)
        ).isoformat(timespec="seconds")
        self.write_pool(p)

        # 当场再查时 A 实际已经降到 2%（<= 阈值 5%），不合格
        self.set_quota(**{B: {"gemini-5h": 0.0}, A: {"gemini-5h": 0.02, "gemini-weekly": 0.9}})
        b_token_before = self.live()["token"]["access_token"]
        self.clear_calls()

        r = self.run_swap("auto", "--once")

        self.assertEqual(self.live_email(), B)
        self.assertIn("当场再查，已经不够换了", r.stdout)
        self.assertNotIn("已切换", r.stdout)
        self.assertNotIn("没成", r.stdout)
        self.assertFalse(self.journal_exists())
        self.assertNotIn("last_switch_at", self.pool())
        calls = self.agy_calls()
        self.assertEqual(
            [c for c in calls if c["args"] == ["login", "--status"]],
            [],
            "当场再查已不合格时必须跳过，绝不能切向该候选",
        )
        home_usages = [c for c in calls if c["home"] == self.home and c["args"] == ["usage", "--json"]]
        iso_usages = [c for c in calls if c["home"] != self.home and c["args"] == ["usage", "--json"]]
        self.assertEqual(len(home_usages), 1, "真实 HOME 只应有入口 1 次查询，不能进入 do_switch")
        self.assertEqual(len(iso_usages), 1, "应恰好执行 1 次隔离当场再查")
        self.assertEqual(self.live()["token"]["access_token"], b_token_before + "+r")
        self.assertAlmostEqual(self.acct(0)["usage"]["buckets"]["gemini-5h"]["remaining"], 0.02)

    def test_30b_candidate_failing_live_recheck_skips_straight_to_next_candidate(self):
        self.seed_three()  # #1 A, #2 B, #3 C (当前)
        self.run_swap("config", "others_ttl", "900")
        self.run_swap("config", "min_dwell", "0")
        # 初次刷新：A 剩 90%（排第一），B 剩 50%（排第二）
        self.set_quota(**{A: {"gemini-weekly": 0.9}, B: {"gemini-weekly": 0.5}})
        self.run_swap("list", "-r")

        # 把 A 的 checked_at 调到 120 秒前触发当场再查；B 保持新鲜缓存
        p = self.pool()
        p["accounts"][0]["checked_at"] = (
            S.now_utc() - datetime.timedelta(seconds=120)
        ).isoformat(timespec="seconds")
        self.write_pool(p)

        # 本轮 C 耗尽，A 实际已经降到 0%，B 仍有 50%
        self.set_quota(**{C: {"gemini-5h": 0.0}, A: {"gemini-5h": 0.0}, B: {"gemini-weekly": 0.5}})
        self.clear_calls()

        r = self.run_swap("auto", "--once")

        self.assertEqual(self.live_email(), B, "A 当场再查不合格后应直接跳过并切向 B")
        self.assertIn("当场再查，已经不够换了", r.stdout)
        self.assertIn(B, r.stdout)
        self.assertNotIn("切到 #1", r.stdout)
        self.assertNotIn("没成", r.stdout)
        calls = self.agy_calls()
        status_calls = [c for c in calls if c["args"] == ["login", "--status"]]
        self.assertEqual(len(status_calls), 1, "全程只应对最终目标 B 发起 1 次切换验证，不能先切 A 再回滚")
        self.assertAlmostEqual(self.acct(0)["usage"]["buckets"]["gemini-5h"]["remaining"], 0.0)
        self.assertEqual(self.live_files(), self.acct(1)["files"])
        self.assertTrue(self.pool().get("last_txn"))
        self.assertFalse(self.journal_exists())

    def test_30c_candidate_still_good_but_lower_after_recheck_is_reranked(self):
        """PLAN-0.5 四（丙7）：选中的候选当场再查后要「重新挑」。A 的旧缓存是 90%（排第一），当场再查
        实际只剩 20% —— 仍高于阈值、也比当前号多，但已经不如 B 的 50%：必须改切 B，而不是沿用旧排序切 A。
        """
        self.seed_three()  # #1 A, #2 B, #3 C (当前)
        self.run_swap("config", "others_ttl", "900")
        self.run_swap("config", "min_dwell", "0")
        self.set_quota(**{A: {"gemini-weekly": 0.9}, B: {"gemini-weekly": 0.5}})
        self.run_swap("list", "-r")

        # A 的检查结果放到 120 秒前（超过 RECHECK_AGE，动手前要当场再查）；B 的是刚查的
        p = self.pool()
        p["accounts"][0]["checked_at"] = (
            S.now_utc() - datetime.timedelta(seconds=120)
        ).isoformat(timespec="seconds")
        self.write_pool(p)

        self.set_quota(**{C: {"gemini-5h": 0.0}, A: {"gemini-weekly": 0.2}, B: {"gemini-weekly": 0.5}})
        self.clear_calls()

        r = self.run_swap("auto", "--once")

        self.assertIn("已切换到 #2", r.stdout)
        self.assertNotIn("切到 #1", r.stdout)
        self.assertNotIn("已经不够换了", r.stdout, "A 还够换，只是排到后面了，不该说它不够")
        self.assertEqual(self.live_email(), B, "当场再查后 A 只剩 20%，应重新挑到 50% 的 B")
        self.assertEqual(self.live_files(), self.acct(1)["files"])
        self.assertAlmostEqual(self.weekly(0), 0.2, msg="A 当场再查到的真实数字要记进池")
        calls = self.agy_calls()
        iso_usages = [c for c in calls if c["home"] != self.home and c["args"] == ["usage", "--json"]]
        self.assertEqual(len(iso_usages), 1, "只当场再查了 A 一次（B 是刚查的，不用再查）")
        self.assertEqual(len([c for c in calls if c["args"] == ["login", "--status"]]), 1,
                         "只对最终目标 B 做了一次放入验证")
        self.assertTrue(self.pool().get("last_txn"))
        self.assertFalse(self.journal_exists())


class NeedsQueryAndRejectedLiveGapTest(Review2Base):
    """变异 31～33：auto_cycle Rejected 后刷新现场、_needs_query 缺失 checked_at 与无历史额度 broken。"""

    def test_31_auto_cycle_stops_when_live_changes_after_candidate_rejected(self):
        """[31] 候选 1 Rejected 后，若现场已换成别的登录，必须立刻停下，不得继续试候选 2 或碰新现场。"""
        self.seed_three()  # 池里 #1 A、#2 B、#3 C，当前登录 C
        self.set_quota(**{
            A: {"gemini-5h": 1.0, "gemini-weekly": 0.4},
            B: {"gemini-5h": 1.0, "gemini-weekly": 0.8},
            C: {"gemini-5h": 0.0},
        })
        self.run_swap("list", "-r")

        # 让 A 的 checked_at 超过 RECHECK_AGE(60s) 但小于 others_ttl(900s)，
        # B 的 checked_at 保持新鲜：本轮先试 B；若不拦住，下一轮试 A 会触发当场再查和 do_switch
        a_checked_before = (S.now_utc() - datetime.timedelta(seconds=120)).isoformat(timespec="seconds")
        pool = self.pool()
        pool["accounts"][0]["checked_at"] = a_checked_before
        pool["accounts"][1]["checked_at"] = S.now_iso()
        self.write_pool(pool)

        # B 实际额度已掉到 0%，切过去后 accept 会拒收并触发 undo -> _rollback(restored) -> save_pool -> Rejected
        self.set_quota(**{
            A: {"gemini-5h": 1.0, "gemini-weekly": 0.4},
            B: {"gemini-5h": 0.0},
            C: {"gemini-5h": 0.0},
        })

        real_rollback = S._rollback
        real_do_switch = S.do_switch
        state: dict = {
            "rollback_calls": 0,
            "rollback_kind": None,
            "rejected_raised": False,
            "d_raw": None,
            "calls_at_d": None,
        }

        def external_login_d_after_rollback(j, skip=(), seen=None):
            state["rollback_calls"] += 1
            out = real_rollback(j, skip=skip, seen=seen)
            state["rollback_kind"] = out.kind
            # 必须等 _rollback 正常返回 restored 之后现场才变成 D：
            # 这样 do_switch 会完成记账并真正抛出 Rejected，考验 auto_cycle 里 except Rejected 后的防线
            self.set_live(cred(D))
            state["d_raw"] = self.read(LEGACY)
            state["calls_at_d"] = len(self.agy_calls())
            return out

        def spy_do_switch(*args, **kwargs):
            try:
                return real_do_switch(*args, **kwargs)
            except S.Rejected as e:
                state["pending"] = e.journal
                state["rejected_raised"] = True
                raise

        cfg, problems = S.load_config()
        self.assertEqual(problems, [])
        with mock.patch.object(S, "_rollback", external_login_d_after_rollback), \
                mock.patch.object(S, "do_switch", spy_do_switch):
            msg = S.auto_cycle(cfg)

        self.assertEqual(state["rollback_calls"], 1)
        self.assertEqual(state["rollback_kind"], "restored")
        self.assertTrue(state["rejected_raised"], "前置条件：do_switch 必须真的抛出 Rejected 而非 Aborted")
        self.assertEqual(self.live_email(), D)
        self.assertEqual(self.read(LEGACY), state["d_raw"], "现场已变成 D，不得再对 D 调 agy 或刷新其令牌")
        self.assertEqual(len(self.agy_calls()), state["calls_at_d"], "Rejected 后发现现场变了，不得再调 agy")
        self.assertEqual(self.acct(0)["checked_at"], a_checked_before, "不得继续尝试或重查下一个候选 A")
        self.assertEqual(self.acct(1)["usage"]["buckets"]["gemini-5h"]["remaining"], 0.0)
        self.assertNotIn("last_switch_at", self.pool())
        self.assertNotIn("last_txn", self.pool())
        self.assert_hold(state["pending"], LEGACY)
        self.run_swap("list", ok=False)
        self.assertEqual(self.live_files(), {LEGACY: state["d_raw"]})
        self.assertEqual(len(self.agy_calls()), state["calls_at_d"])
        self.run_swap("recover", "--discard")
        self.assertFalse(self.journal_exists())
        self.assertIn("现场变了", msg)
        self.assertNotIn("已切换", msg)

    def test_32_needs_query_true_for_never_checked_candidate_and_auto_switches(self):
        """[32] 从未查过的候选（checked_at 缺失或非法）必须返回需要查，auto --once 能查到并切过去。"""
        self.low()  # 池里 #1 A、#2 B（当前），B 的 gemini-5h 为 0
        self.set_quota(**{B: {"gemini-5h": 0.0}, A: {"gemini-5h": 1.0, "gemini-weekly": 0.7}})

        # 去掉 A 的 checked_at / usage / check_ok，模拟从未查过的候选（如旧池迁移记录）
        pool = self.pool()
        for k in ("checked_at", "usage", "check_ok", "verified_at"):
            pool["accounts"][0].pop(k, None)
        self.write_pool(pool)

        cfg, _ = S.load_config()
        now = S.now_utc()
        self.assertTrue(S._needs_query(self.acct(0), cfg, now), "checked_at 缺失时 _needs_query 必须返回 True")
        self.assertTrue(
            S._needs_query({"email": A, "checked_at": "not-a-time", "check_ok": True}, cfg, now),
            "checked_at 解析不出时间时 _needs_query 必须返回 True",
        )

        # 端到端默认配置跑 auto --once：必须隔离查 A 并成功切换到 A
        self.clear_calls()
        r = self.run_swap("auto", "--once")
        self.assertIn("已切换", r.stdout)
        self.assertEqual(self.live_email(), A)
        self.assertTrue(self.acct(0)["check_ok"])
        self.assertIsNotNone(self.acct(0).get("checked_at"))
        self.assertEqual(self.acct(0)["usage"]["buckets"]["gemini-weekly"]["remaining"], 0.7)
        iso_calls = [c for c in self.agy_calls() if c["home"] != self.home]
        self.assertEqual([c["args"] for c in iso_calls], [["usage", "--json"]], "从未查过的候选必须先隔离查一次（也只查一次）")
        self.assertEqual(self.live_files(), self.acct(0)["files"], "切过去之后现场就是池里刚验证过的 A 那组文件")
        self.assertTrue(self.pool().get("last_txn"))
        self.assertIn("last_switch_at", self.pool())
        self.assertFalse(self.journal_exists())

    def test_33_broken_account_without_usage_respects_broken_retry(self):
        """[33] 没有历史成功额度的 broken 账号在 broken_retry 内（即便已超过 others_ttl）不得每轮重查；
        同时校验兼容无 last_kind 的旧池记录，以及以前 broken 但最近一次只是网络错时按 retry_failed 再试。
        """
        self.low()  # 当前 B 额度为 0
        cfg, _ = S.load_config()
        # 故意把 checked_at 放到 others_ttl(900) 与 broken_retry(21600) 之间，确保走的是 broken_retry 而非 others_ttl
        mid_age = (S.now_utc() - datetime.timedelta(seconds=cfg["others_ttl"] + 60)).isoformat(timespec="seconds")
        pool = self.pool()
        a0 = pool["accounts"][0]
        a0["files"] = {LEGACY: json.dumps(cred(A, access="BAD"))}
        a0.pop("usage", None)
        a0.pop("verified_at", None)
        a0["broken"] = True
        a0["check_ok"] = False
        a0["last_kind"] = "auth"
        a0["checked_at"] = mid_age
        a0["last_error"] = "UNAUTHENTICATED"
        self.write_pool(pool)

        now = S.now_utc()
        self.assertNotIn("usage", self.acct(0))
        self.assertFalse(
            S._needs_query(self.acct(0), cfg, now),
            "无历史 usage 的 auth 失效账号超过 others_ttl 但在 broken_retry 内时不得返回需要重查",
        )

        # 兼容旧池记录（没有 last_kind 字段，仅凭 broken=True & check_ok=False 推断为 auth）
        legacy_broken = dict(self.acct(0))
        legacy_broken.pop("last_kind", None)
        self.assertFalse(S._needs_query(legacy_broken, cfg, now))

        # 0.5 丙8：以前标过 broken，但最近一次检查只是网络错误（last_kind="other"），超过 retry_failed 就应再试
        net_after_broken = dict(
            self.acct(0),
            last_kind="other",
            checked_at=(now - datetime.timedelta(seconds=cfg["retry_failed"] + 60)).isoformat(timespec="seconds"),
        )
        self.assertTrue(S._needs_query(net_after_broken, cfg, now))

        # 对照：超过 broken_retry 后应该允许重试
        expired = dict(self.acct(0), checked_at=(now - datetime.timedelta(seconds=cfg["broken_retry"] + 60)).isoformat(timespec="seconds"))
        self.assertTrue(S._needs_query(expired, cfg, now))

        # 端到端默认配置连跑两轮 auto --once：每一轮都只查当前号 B，不得对 A 发起隔离查询
        a_rec = self.acct(0)
        for round_no in (1, 2):
            self.clear_calls()
            r = self.run_swap("auto", "--once")
            self.assertEqual(self.live_email(), B, round_no)
            self.assertIn("别的号也没有更多的", r.stdout, round_no)
            calls = self.agy_calls()
            self.assertEqual(len(calls), 1, f"第 {round_no} 轮只应查一次当前号 B，实际调用：{calls}")
            self.assertEqual(calls[0]["home"], self.home)
            self.assertEqual(calls[0]["args"], ["usage", "--json"])
            self.assertEqual(self.acct(0)["checked_at"], mid_age, "不得重查并改写 broken 账号的 checked_at")
            self.assertEqual(self.acct(0), a_rec, f"第 {round_no} 轮不得改动失效号的记录")
            self.assertFalse(self.journal_exists())
        self.assertNotIn("last_txn", self.pool())

    def test_two_live_rejections_cool_automatic_candidate_until_retry_boundary(self):
        self.seed()
        self.set_quota(**{B: {"gemini-5h": 0.0}})
        self.set_behavior({"refresh_on_usage": False, "per_email": {A: {
            "status_stderr": "network timeout\n", "status_exit_code": 1,
        }}})
        self.run_swap("config", "retry_failed", "0")
        self.run_swap("config", "broken_retry", "60")
        before = self.live_files()
        t0 = S.now_utc().replace(microsecond=0)
        pool = self.pool()
        pool["accounts"][0]["checked_at"] = t0.isoformat()
        self.write_pool(pool)
        usage, status = ["usage", "--json"], ["login", "--status"]
        cfg, problems = S.load_config()
        self.assertEqual(problems, [])

        # 第二轮仍能在临时目录把检查刷成成功，但成功不能清掉现场拒绝的计数。
        for n, elapsed in ((1, 0), (2, 1)):
            with self.subTest(reject_number=n):
                self.clear_calls()
                now = t0 + datetime.timedelta(seconds=elapsed)
                with mock.patch.object(S, "now_utc", return_value=now):
                    out = S.auto_cycle(cfg)
                self.assertIn("network timeout", out)
                self.assertNotIn("已切换", out)
                self.assertEqual(self.home_calls(), [usage, usage, status])
                self.assertEqual(self.iso_calls(), [] if n == 1 else [usage])
                acc = self.acct(0)
                self.assertEqual(acc["last_kind"], "other")
                self.assertEqual(acc["live_rejects"], n)
                self.assertEqual(acc["live_rejected_at"], now.isoformat())
                self.assertFalse(acc.get("broken"))
                self.assertEqual(self.live_files(), before)
                self.assertFalse(self.journal_exists())
                self.assertNotIn("last_txn", self.pool())

        # 最后一拒之后第 59 秒还是冷却；到第 60 秒才再试，不靠实际等待。
        self.set_behavior({"refresh_on_usage": False})
        cooled = self.acct(0)
        self.clear_calls()
        with mock.patch.object(S, "now_utc", return_value=t0 + datetime.timedelta(seconds=60)):
            out = S.auto_cycle(cfg)
        self.assertIn("连着 2 次换过去都没验证过，先不试它", out)
        self.assertEqual(self.home_calls(), [usage])
        self.assertEqual(self.iso_calls(), [])
        self.assertEqual(self.live_files(), before)
        self.assertEqual(self.acct(0), cooled)
        self.assertFalse(self.journal_exists())
        self.assertNotIn("last_txn", self.pool())

        self.clear_calls()
        with mock.patch.object(S, "now_utc", return_value=t0 + datetime.timedelta(seconds=61)):
            out = S.auto_cycle(cfg)
        self.assertIn("已切换", out)
        self.assertEqual(self.home_calls(), [usage, usage, status, usage])
        self.assertEqual(self.iso_calls(), [usage])
        self.assertEqual(self.live_files(), self.acct(0)["files"])
        self.assertEqual(self.live_email(), A)
        self.assertNotIn("live_rejects", self.acct(0))
        self.assertNotIn("live_rejected_at", self.acct(0))
        self.assertTrue(self.pool()["last_txn"])
        self.assertFalse(self.journal_exists())

    def test_manual_use_can_switch_to_candidate_while_it_is_cooling(self):
        self.seed()
        self.set_behavior({"refresh_on_usage": False})
        pool = self.pool()
        pool["accounts"][0].update(live_rejects=2, live_rejected_at=S.now_iso())
        self.write_pool(pool)
        target_files = self.acct(0)["files"]
        self.clear_calls()

        rc, out, err = self.call("use", "1")

        self.assertEqual(rc, 0, err)
        self.assertIn("已切换", out)
        self.assertEqual(self.live_files(), target_files)
        self.assertEqual(self.acct(0)["files"], target_files)
        self.assertNotIn("live_rejects", self.acct(0))
        self.assertNotIn("live_rejected_at", self.acct(0))
        self.assertTrue(self.pool()["last_txn"])
        self.assertFalse(self.journal_exists())
        self.assertEqual(self.home_calls(), [["usage", "--json"], ["login", "--status"], ["usage", "--json"]])
        self.assertEqual(self.iso_calls(), [])

    def test_verified_save_and_add_clear_live_rejection_history(self):
        self.seed()
        self.set_behavior({"refresh_on_usage": False})
        for mode in ("save", "add"):
            with self.subTest(mode=mode):
                pool = self.pool()
                pool["accounts"][1].update(live_rejects=2, live_rejected_at=S.now_iso())
                self.write_pool(pool)
                before = self.live_files()
                self.clear_calls()
                if mode == "save":
                    self.run_swap("save")
                    self.assertEqual(self.home_calls(), [["usage", "--json"]])
                    self.assertEqual(self.iso_calls(), [])
                else:
                    # 导入相同代次的凭证，只在隔离目录验证；不是靠替换登录代次顺带清字段。
                    src = self.path("import-source")
                    S.apply_exact(src, before)
                    self.run_swap("add", "--from", src)
                    self.assertEqual(self.home_calls(), [])
                    self.assertEqual(self.iso_calls(), [["login", "--status"], ["usage", "--json"]])
                self.assertEqual(self.live_files(), before)
                self.assertEqual(self.acct(1)["files"], before)
                self.assertTrue(self.acct(1)["check_ok"])
                self.assertNotIn("live_rejects", self.acct(1))
                self.assertNotIn("live_rejected_at", self.acct(1))
                self.assertNotIn("last_txn", self.pool())
                self.assertFalse(self.journal_exists())


class AgyParsingAndFailClassifyGapTest(Review2Base):
    """变异 34～36：login_status 非 0 退出码、query_usage 非 SUCCESS + 0 退出码、长输出中段认证错误分类。"""

    def test_34_login_status_ignores_signed_in_text_when_exit_code_nonzero(self):
        """[34] agy login --status 输出 Signed in as 但退出码非 0：必须判 error 而非 in，use 必须拒切并回滚。"""
        self.seed()  # #1 A、#2 B，现场 B
        self.set_behavior({
            "per_email": {
                A: {
                    "status_stdout": f"Signed in as {A} (Google OAuth).\n",
                    "status_exit_code": 1,
                }
            }
        })

        # 1. 直接测 login_status：在 A 的隔离目录中返回 error，而非 in
        with S.isolated_home(self.acct(0)["files"]) as iso:
            st, email, out = S.login_status(iso.path)
        self.assertEqual(st, "error")
        self.assertIsNone(email)
        self.assertIn(A, out)

        # PLAN 五：退出码 0 + 唯一的 Signed in as → in；非 0 + 直接未登录文案 → out。
        signed_in = f"Signed in as {A} (Google OAuth).\n"
        for label, status_cfg, want in (
            ("退出码 0、说已登录", {"status_stdout": signed_in, "status_exit_code": 0}, ("in", A)),
            ("退出码 2、说已登录", {"status_stdout": signed_in, "status_exit_code": 2}, ("error", None)),
            ("退出码 1、说没登录", {"status_stderr": "Not signed in.\n", "status_exit_code": 1}, ("out", None)),
            ("退出码 2、直接说没登录", {"status_stderr": "Not signed in.\n", "status_exit_code": 2}, ("out", None)),
            ("退出码 2、日志说没登录", {"status_stderr": "[INFO]: Not signed in.\n", "status_exit_code": 2}, ("error", None)),
            ("退出码 0、说没登录", {"status_stderr": "Not signed in.\n", "status_exit_code": 0}, ("error", None)),
        ):
            self.set_behavior({"per_email": {A: status_cfg}})
            with S.isolated_home(self.acct(0)["files"]) as iso:
                st2, email2, _txt = S.login_status(iso.path)
            self.assertEqual((st2, email2), want, label)
        self.set_behavior({"per_email": {A: {"status_stdout": signed_in, "status_exit_code": 1}}})

        # 2. 端到端 agyswap use 1：验证必须失败并回滚到 B，不标 broken，也不对 A 调 usage
        self.clear_calls()
        r = self.run_swap("use", "1", ok=False)
        self.assertIn("没法确认", r.stderr)
        self.assertIn("已恢复", r.stderr)
        self.assertEqual(self.live_email(), B)
        self.assertEqual(self.live_files(), self.acct(1)["files"], "撤回后现场逐字节就是切走前刚复查过的 B 那组文件")
        self.assertFalse(self.journal_exists())
        self.assertNotIn("last_switch_at", self.pool())
        self.assertNotIn("last_txn", self.pool())
        self.assertFalse(self.acct(0).get("broken"), "error 状态不能标成登录失效")
        self.assertEqual(self.acct(0).get("last_kind"), "other")
        self.assertFalse(self.acct(0)["check_ok"])
        usage_calls = [c for c in self.agy_calls() if c["args"][:2] == ["usage", "--json"]]
        self.assertEqual(len(usage_calls), 1, "只应在切走前查过一次原号 B 的 usage，不能放过 A 去查 usage")

    def test_35_query_usage_rejects_non_success_status_even_with_exit_code_zero(self):
        """[35] agy usage 退出码为 0 但 JSON status 不是 SUCCESS：必须判失败，save 不得入池，auth 错误不丢失。"""
        self.set_live(cred(A))

        # 情形 1：status != SUCCESS 但退出码 0 且仍带有合法 groups/buckets 结构
        payload_with_buckets = {
            "status": "ERROR",
            "command": {
                "name": "usage",
                "data": {
                    "groups": [
                        {
                            "name": "Gemini Models",
                            "buckets": [
                                {"id": "gemini-5h", "remaining_fraction": 1.0, "reset_time": "2099-01-01T00:00:00Z"},
                                {"id": "gemini-weekly", "remaining_fraction": 0.9, "reset_time": "2099-01-01T00:00:00Z"},
                            ],
                        }
                    ]
                },
            },
        }
        self.set_behavior({
            "usage_stdout": json.dumps(payload_with_buckets) + "\n",
            "usage_exit_code": 0,
        })
        q1 = S.query_usage()
        self.assertIsNone(q1.usage)
        self.assertEqual(q1.kind, "other")

        r = self.run_swap("save", ok=False)
        self.assertIn("没法确认", r.stderr)
        self.assertFalse(os.path.exists(self.pool_path), "status 非 SUCCESS 时 save 绝不能入池")

        # 情形 2：status == ERROR 且退出码 0 且包含认证错误：必须保留 auth 分类而不是掉进 KeyError 变 other
        self.set_behavior({
            "usage_stdout": json.dumps({"status": "ERROR", "error": "UNAUTHENTICATED: please sign in"}) + "\n",
            "usage_exit_code": 0,
        })
        q2 = S.query_usage()
        self.assertIsNone(q2.usage)
        self.assertEqual(q2.kind, "auth")

        # 情形 3：反过来 —— JSON 写着 SUCCESS、数字也齐，但退出码不是 0：同样不算查成功，save 不入池
        self.set_behavior({"usage_exit_code": 3, "refresh_on_usage": False})
        q3 = S.query_usage()
        self.assertIsNone(q3.usage)
        self.assertEqual(q3.kind, "other")
        r3 = self.run_swap("save", ok=False)
        self.assertIn("没法确认", r3.stderr)
        self.assertFalse(os.path.exists(self.pool_path), "退出码非 0 时 save 绝不能入池")

        # 情形 4：SUCCESS、退出码 0，但一个额度都没返回：也不算查成功
        self.set_behavior({"omit_groups": True, "refresh_on_usage": False})
        q4 = S.query_usage()
        self.assertIsNone(q4.usage)
        self.assertEqual(q4.kind, "other")
        self.assertIn("没返回额度", q4.err)
        self.assertFalse(os.path.exists(self.pool_path))

        # 对照：去掉这些干扰，同一份登录是能查成功、能存进池的（上面几种失败不是因为登录本身有问题）
        self.set_behavior(None)
        self.run_swap("save")
        self.assertEqual(self.emails(), [A])
        self.assertTrue(self.acct(0)["check_ok"])

    def test_36_fail_classifies_auth_error_hidden_in_middle_of_long_output(self):
        """[36] 长输出中段的认证错误被截短省略时，仍必须在完整输出上判为 auth，并把账号标为 broken。"""
        self.seed()  # #1 A、#2 B，现场 B
        prefix = "P" * 200
        middle = ('Error: Eligibility check failed: Post "https://daily-cloudcode-pa.googleapis.com/v1internal:'
                  'loadCodeAssist": oauth2: "invalid_grant" "Bad Request"')
        suffix = "S" * 200
        long_stderr = f"{prefix}\n{middle}\n{suffix}\n"

        self.set_behavior({
            "usage_stdout": '{"status":"ERROR"}\n',
            "usage_stderr": long_stderr,
            "usage_exit_code": 1,
        })

        # 1. query_usage 返回的展示文本已截短（中段 invalid_grant 不在 q.err 里），但 kind 仍必须是 auth
        q = S.query_usage()
        self.assertIsNone(q.usage)
        self.assertEqual(q.kind, "auth", "错误分类必须在截短前的完整输出上执行")
        self.assertIn(" … ", q.err)
        self.assertNotIn("invalid_grant", q.err, "前置校验：invalid_grant 确实落在了被截掉的中段")
        self.assertNotIn("Eligibility check failed", q.err)

        # 2. 直接测 _fail 对另一种中段认证模式同样生效
        q_direct = S._fail(("X" * 200) + " HTTP 401 Unauthorized " + ("Y" * 200), "fallback")
        self.assertEqual(q_direct.kind, "error")
        self.assertNotIn("401", q_direct.err)

        # 3. 端到端 list：当前号 B 必须被标为 broken=True 且 check_ok=False
        self.run_swap("list")
        self.assertTrue(self.acct(1).get("broken"), "中段认证错误必须让账号被标为登录失效")
        self.assertFalse(self.acct(1)["check_ok"])


class ConfigPauseAndPoolIntegrityGapTest(Review2Base):
    """变异 37～40：validate_config 未知项、paused_until 不可解析文本、load_pool _raw_bytes 格式校验、save_pool 剔除内部字段。"""

    def test_37_validate_config_rejects_unknown_key_with_swap_error(self):
        """[37] validate_config 对未知配置项必须直接抛 SwapError（不能漏下去抛 KeyError 或报「要填整数」）。"""
        for bad_val in (1, "not_int", True, "gemini"):
            with self.assertRaises(S.SwapError, msg=f"value={bad_val!r}") as cm:
                S.validate_config("unknown_option", bad_val)
            self.assertIn("没有 unknown_option 这个配置项", str(cm.exception), msg=f"value={bad_val!r}")

    def test_38_paused_until_unparseable_utf8_treated_as_forever_and_blocks_auto(self):
        """[38] 暂停文件是合法 UTF-8 但解析不出时间（含空串、0001 年、普通文本）时按一直暂停算，且不改文件。"""
        self.low()  # 当前 B 额度 0，A 有余额

        for raw_text in ("not-a-timestamp\n", "", "   \n", "0001-01-01T00:00:00Z\n", b"\xff\xfe\x00garbage"):
            with self.subTest(raw_text=raw_text):
                self.write_raw_pause(raw_text)
                raw_bytes = self.read_bytes(S.pause_path())
                self.assertEqual(S.paused_until(), "forever")
                self.assertEqual(self.read_bytes(S.pause_path()), raw_bytes, "paused_until 必须只读不改文件")

        # 端到端 auto --once 与 status：必须按暂停处理，不调 agy、不切换、不改暂停文件
        self.write_raw_pause("tomorrow maybe\n")
        pause_bytes = self.read_bytes(S.pause_path())
        # 把池文件换成另一种排版（内容不变）：这样暂停期间哪怕「原样重存一遍」也会被逐字节比较抓到
        self.write_pool(self.pool())
        pool_before = self.read_bytes(self.pool_path)
        live_before = self.live_files()
        self.clear_calls()

        r_auto = self.run_swap("auto", "--once")
        self.assertIn("已暂停", r_auto.stdout)
        self.assertNotIn("已切换", r_auto.stdout)
        self.assertNotIn("Traceback", r_auto.stderr)
        self.assertEqual(self.live_email(), B)
        self.assertEqual(self.agy_calls(), [], "暂停时一概不调 agy")
        self.assertEqual(self.read_bytes(S.pause_path()), pause_bytes)
        self.assertEqual(self.read_bytes(self.pool_path), pool_before, "暂停期间不动账号池")
        self.assertEqual(self.live_files(), live_before, "暂停期间不动登录文件")
        self.assertFalse(self.journal_exists())

        r_st = self.run_swap("status")
        self.assertIn("已暂停", r_st.stdout)
        self.assertNotIn("Traceback", r_st.stderr)

    def test_39_load_pool_validates_file_content_format(self):
        """[39] load_pool 必须用 _raw_bytes 校验 files 值格式；非法内容拒绝加载，合法 b64 正常通过。"""
        os.makedirs(self.data_dir, mode=0o700, exist_ok=True)
        good_a = json.dumps(cred(A))
        self.set_live(cred(A))

        bad_cases = [
            ("int_in_aux", {LEGACY: good_a, SCOPE: 12345}),
            ("none_in_token", {LEGACY: None}),
            ("invalid_b64", {LEGACY: good_a, SCOPE: {"b64": "!!!not-valid-base64!!!"}}),
            ("extra_key_in_b64_dict", {LEGACY: good_a, SCOPE: {"b64": "YWJj", "extra": 1}}),
            ("list_value", {LEGACY: good_a, SCOPE: ["a", "b"]}),
        ]
        for label, bad_files in bad_cases:
            with self.subTest(case=label):
                self.write_pool({
                    "version": S.POOL_VERSION,
                    "accounts": [{"email": A, "files": bad_files, "saved_at": S.now_iso()}],
                })
                raw_before = self.read_bytes(self.pool_path)
                with self.assertRaises(S.SwapError) as cm:
                    S.load_pool()
                self.assertIn("登录文件记录不对", str(cm.exception))
                self.assertEqual(self.read_bytes(self.pool_path), raw_before)

        # 端到端 list --cached：即便主令牌合法、仅附属文件是坏 b64，也必须报错退出且不动池文件
        self.write_pool({
            "version": S.POOL_VERSION,
            "accounts": [{"email": A, "files": {LEGACY: good_a, SCOPE: {"b64": "!!!bad!!!"}}, "saved_at": S.now_iso()}],
        })
        raw_before = self.read_bytes(self.pool_path)
        r = self.run_swap("list", "--cached", ok=False)
        self.assertIn("登录文件记录不对", r.stderr)
        self.assertNotIn("Traceback", r.stderr)
        self.assertEqual(self.read_bytes(self.pool_path), raw_before)

        # 正向对照：合法的 {"b64": ...} 必须允许加载
        valid_b64 = base64.b64encode(b"\x80\x81\xfe\xff").decode("ascii")
        self.write_pool({
            "version": S.POOL_VERSION,
            "accounts": [{"email": A, "files": {LEGACY: good_a, SCOPE: {"b64": valid_b64}}, "saved_at": S.now_iso()}],
        })
        loaded = S.load_pool()
        self.assertEqual(loaded["accounts"][0]["files"][SCOPE], {"b64": valid_b64})

    def test_40_save_pool_strips_internal_underscore_fields_on_disk(self):
        """[40] save_pool 存盘必须剔除 _migrated 等下划线内部字段，避免写进磁盘并导致后续反复备份。"""
        os.makedirs(self.data_dir, mode=0o700, exist_ok=True)
        self.set_live(cred(B))
        self.write_pool({
            "version": 2,
            "accounts": [
                {"email": A, "files": {LEGACY: json.dumps(cred(A))}, "saved_at": S.now_iso()},
                {"email": B, "files": {LEGACY: json.dumps(cred(B))}, "saved_at": S.now_iso()},
            ],
        })
        os.chmod(self.pool_path, 0o600)
        old_pool_bytes = self.read_bytes(self.pool_path)

        # 第一次 list 触发旧池迁移与落盘：产生 1 份备份，且磁盘 JSON 中不得出现任何下划线顶层字段
        self.run_swap("list")
        disk_pool = self.pool()
        self.assertEqual(disk_pool["version"], S.POOL_VERSION)
        self.assertNotIn("_migrated", disk_pool, "_migrated 绝不能写进磁盘")
        self.assertEqual([k for k in disk_pool if k.startswith("_")], [])
        baks = self.leftovers("accounts.json.before-")
        self.assertEqual(len(baks), 1)
        self.assertTrue(baks[0].startswith(f"accounts.json.before-{S.VERSION}-"), baks)
        self.assertEqual(self.read_bytes(os.path.join(self.data_dir, baks[0])), old_pool_bytes)

        # 第二次 list 再写盘：因为 _migrated 没落盘，绝不能再次生成新的 accounts.json.before-* 备份
        self.run_swap("list")
        self.assertNotIn("_migrated", self.pool())
        self.assertEqual(len(self.leftovers("accounts.json.before-")), 1, "不得重复生成升级前备份")

        # 直接测 save_pool：任意 _ 开头的内部字段都不落盘，且内存中弹出 _migrated
        mem_pool = {"version": S.POOL_VERSION, "accounts": [], "_migrated": True, "_internal_flag": "keep-in-mem-only"}
        S.save_pool(mem_pool)
        self.assertNotIn("_migrated", mem_pool)
        on_disk = self.pool()
        self.assertNotIn("_migrated", on_disk)
        self.assertNotIn("_internal_flag", on_disk)
        self.assertEqual([k for k in on_disk if k.startswith("_")], [])


if __name__ == "__main__":
    unittest.main()
