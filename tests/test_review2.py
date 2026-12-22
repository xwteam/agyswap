"""第二轮复审 23 条新问题的回归测试（已同步升级为 0.5 规矩）。

测试全部依据 docs/PLAN-0.5.md 与 agyswap.py 顶部六条规矩编写（按「应该怎样」断言）。
所有用例均使用临时目录作为 HOME、tests/fake_agy.py 作为 AGYSWAP_AGY，不触碰真实环境。
"""
from __future__ import annotations

import base64
import contextlib
import datetime
import json
import os
import stat
import subprocess
import sys
import unittest
from unittest import mock

HERE = os.path.dirname(os.path.abspath(__file__))
if HERE not in sys.path:
    sys.path.insert(0, HERE)

from test_agyswap import (  # noqa: E402
    AGYSWAP,
    A,
    B,
    C,
    LEGACY,
    ROOT,
    SCOPE,
    SESSION,
    UNIFIED,
    Base,
    S,
    cred,
)

D = "d@w.com"

# 历史版本的 agyswap.py 作为测试素材随仓库存放（tests/fixtures/agyswap-<版本>.py），不依赖 git 历史：
# 打包下载的副本、tools/mutate.py 复制的临时副本里，都能用真的旧程序造旧池。
_FIXTURES = os.path.join(ROOT, "tests", "fixtures")
_UNSET = object()
_OLD_020_BYTES = _UNSET


def _load_old_020_bytes() -> bytes | None:
    """读取并缓存 0.2.0 的 agyswap.py 字节内容（tests/fixtures/agyswap-0.2.0.py）。

    素材是仓库的一部分：缺了就直接报错，不悄悄降级成「没有旧程序」。
    """
    global _OLD_020_BYTES
    if _OLD_020_BYTES is _UNSET:
        with open(os.path.join(_FIXTURES, "agyswap-0.2.0.py"), "rb") as f:
            _OLD_020_BYTES = f.read()
    return _OLD_020_BYTES


class Review2Base(Base):
    """在 Base 基础上增加行为配置、0.2.0 旧程序提取与通用数据校验辅助方法。"""

    def setUp(self):
        super().setUp()
        self.behavior = os.path.join(self.home, "behavior.json")
        self.env["FAKE_AGY_BEHAVIOR"] = self.behavior
        os.environ["FAKE_AGY_BEHAVIOR"] = self.behavior

    def set_behavior(self, cfg: dict | None):
        if cfg is None:
            if os.path.exists(self.behavior):
                os.unlink(self.behavior)
            return
        with open(self.behavior, "w", encoding="utf-8") as f:
            json.dump(cfg, f)

    def read_bytes(self, path: str) -> bytes:
        with open(path, "rb") as f:
            return f.read()

    def read_journal(self) -> dict:
        with open(S.journal_path(), encoding="utf-8") as f:
            return json.load(f)

    def run_raw(self, *args, stdin: str = "") -> subprocess.CompletedProcess:
        """起真的 agyswap 子进程，不预设它该成功还是失败（退出码由用例自己判断）。"""
        return subprocess.run([sys.executable, AGYSWAP, *args], env=self.env, input=stdin,
                              capture_output=True, text=True, timeout=120)

    def pool_bytes(self) -> bytes:
        return self.read_bytes(self.pool_path)

    def journal_bytes(self) -> bytes:
        return self.read_bytes(S.journal_path())

    def home_calls(self) -> list:
        """假 agy 在现场（测试 HOME）被调用的记录，只留参数。用之前先 clear_calls()。"""
        return [c["args"] for c in self.agy_calls() if c["home"] == self.home]

    def iso_calls(self) -> list:
        """假 agy 在临时目录（隔离查询 / 导入验证）里被调用的记录。"""
        return [c["args"] for c in self.agy_calls() if c["home"] != self.home]

    def rt_of(self, files: dict, rel: str = LEGACY) -> str:
        return json.loads(files[rel])["token"]["refresh_token"]

    def backup(self, name: str) -> dict:
        with open(os.path.join(self.data_dir, name), encoding="utf-8") as f:
            return json.load(f)

    def assert_list_blocked_by_switch(self, live, journal):
        """有疑问的现场不能通过下一条普通 list 被收进池。"""
        pool = self.pool_bytes()
        journal_raw = self.journal_bytes()
        self.assertEqual(self.read_journal(), journal)
        self.clear_calls()
        rc, out, err = self.call("list", "--json")
        self.assertEqual(rc, 1)
        self.assertEqual(out, "")
        self.assertIn("agyswap recover", err)
        self.assertNotIn("Traceback", err)
        self.assertEqual(self.agy_calls(), [])
        self.assertEqual(self.live_files(), live)
        self.assertEqual(self.journal_bytes(), journal_raw)
        self.assertEqual(self.pool_bytes(), pool)

    def restore_blocked_switch(self, before, live):
        """核对人工选择后逐字节恢复、先完整备份现场，且不写池。"""
        pool = self.pool_bytes()
        backups = set(self.leftovers("replaced-"))
        self.clear_calls()
        rc, out, err = self.call("recover", "--restore")
        self.assertEqual(rc, 0, err)
        self.assertIn("已恢复成切换前", out)
        self.assertEqual(self.live_files(), before)
        self.assertFalse(self.journal_exists())
        self.assertEqual(self.pool_bytes(), pool)
        self.assertEqual(self.agy_calls(), [])
        name, = set(self.leftovers("replaced-")) - backups
        self.assertEqual(self.backup(name)["files"], live)

    def make_cleanup_iso(self, files, *, age=7200, keep=False):
        """走本版创建路径，模拟退出清理前留下的隔离目录。"""
        with mock.patch.object(S.shutil, "rmtree") as no_exit_cleanup:
            with S.isolated_home(files) as iso:
                if not keep:
                    os.unlink(os.path.join(iso.path, S.KEEP_MARK))
                t = datetime.datetime.now().timestamp() - age
                os.utime(iso.path, (t, t))
        no_exit_cleanup.assert_called_once_with(iso.path, ignore_errors=True)
        return iso.path

    def write_raw_journal(self, raw: str | bytes):
        os.makedirs(self.data_dir, mode=0o700, exist_ok=True)
        mode = "wb" if isinstance(raw, bytes) else "w"
        kw = {} if isinstance(raw, bytes) else {"encoding": "utf-8"}
        with open(S.journal_path(), mode, **kw) as f:
            f.write(raw)

    def write_raw_pause(self, raw: str | bytes):
        os.makedirs(self.data_dir, mode=0o700, exist_ok=True)
        mode = "wb" if isinstance(raw, bytes) else "w"
        kw = {} if isinstance(raw, bytes) else {"encoding": "utf-8"}
        with open(S.pause_path(), mode, **kw) as f:
            f.write(raw)

    def write_raw_config(self, raw: str | bytes):
        os.makedirs(self.data_dir, mode=0o700, exist_ok=True)
        mode = "wb" if isinstance(raw, bytes) else "w"
        kw = {} if isinstance(raw, bytes) else {"encoding": "utf-8"}
        with open(S.config_path(), mode, **kw) as f:
            f.write(raw)

    def extract_old_020(self) -> str | None:
        """把 0.2.0 的 agyswap.py（tests/fixtures 里的素材）放到临时目录。"""
        raw = _load_old_020_bytes()
        if raw is None:
            return None
        path = os.path.join(self.home, "agyswap_020.py")
        with open(path, "wb") as f:
            f.write(raw)
        return path

    def run_old(self, old_py: str, *args, stdin: str = "") -> subprocess.CompletedProcess:
        r = subprocess.run(
            [sys.executable, old_py, *args],
            env=self.env,
            input=stdin,
            capture_output=True,
            text=True,
            timeout=120,
        )
        self.assertEqual(r.returncode, 0, msg=f"0.2.0 命令失败：stdout={r.stdout}\nstderr={r.stderr}")
        return r

    def make_journal_b_to_a(self, *, live_files: dict | None = None, **over):
        """构造从 B 切到 A 的 0.5 合格切换记录（默认未提交）；默认把现场放成目标 A。"""
        self.seed()
        before = dict(self.acct(1)["files"])
        target = dict(self.acct(0)["files"])
        self.make_journal(before, A, target, **over)
        S.apply_exact(self.home, target if live_files is None else live_files)
        return before, target

    def seed_three(self):
        """池里 #1 a、#2 b、#3 c（都验证过），现场登录着 c。"""
        self.seed()
        self.set_live(cred(C))
        self.run_swap("save")


# ======================================================================== 1. 旧池迁移

class Issue01OldPoolMigrationTest(Review2Base):
    """第 1 条：0.2.0 旧池里带 .old 文件，升级后 list --cached 不改池，首次改写先备份且不丢不放回。"""

    def _build_020_pool_with_old_file(self) -> tuple[str | None, str]:
        old_py = self.extract_old_020()
        old_content = json.dumps(cred(C))
        if old_py is not None:
            self.set_live(cred(A))
            self.put(LEGACY + ".old", old_content)
            self.run_old(old_py, "save")
            src = os.path.join(self.home, "src_b")
            os.makedirs(os.path.join(src, ".gemini", "antigravity-cli"))
            with open(os.path.join(src, LEGACY), "w", encoding="utf-8") as f:
                json.dump(cred(B), f)
            self.run_old(old_py, "add", "--from", src)
            self.run_old(old_py, "use", "2")
        else:
            # 无 .git 副本兜底：构造与 0.2.0 完全等价的 version=2 旧池（.old 仅留在旧池 #1 里，现场为 B 且无 .old）
            os.makedirs(self.data_dir, mode=0o700, exist_ok=True)
            a_tok = json.dumps(cred(A))
            b_tok = json.dumps(cred(B))
            self.set_live(cred(B))
            self.write_pool({
                "version": 2,
                "accounts": [
                    {"email": A, "files": {LEGACY: a_tok, LEGACY + ".old": old_content}, "saved_at": S.now_iso()},
                    {"email": B, "files": {LEGACY: b_tok}, "saved_at": S.now_iso()},
                ],
            })
            os.chmod(self.pool_path, 0o600)
        # 确认 .old 不在现场，仅存于旧池里
        self.assertFalse(self.exists(LEGACY + ".old"))
        self.assertEqual(self.acct(0)["files"][LEGACY + ".old"], old_content)
        return old_py, old_content

    def test_01a_list_cached_leaves_020_pool_bytes_untouched(self):
        """0.2.0 旧池带 .old 时跑 list --cached：池文件一个字节都不变，不落盘迁移也不备份。"""
        _old_py, old_content = self._build_020_pool_with_old_file()
        before_bytes = self.read_bytes(self.pool_path)
        self.clear_calls()

        self.run_swap("list", "--cached")

        self.assertEqual(self.read_bytes(self.pool_path), before_bytes)
        self.assertEqual(self.leftovers("accounts.json.before-"), [])
        self.assertEqual(self.acct(0)["files"][LEGACY + ".old"], old_content)
        self.assertEqual(self.agy_calls(), [])

    def test_01b_list_backs_up_old_pool_preserves_other_files_and_never_restores_old(self):
        """0.2.0 旧池跑 list 改写前须原样另存 accounts.json.before-<版本>-*；.old 留进 other_files 且切号时不放回现场。"""
        _old_py, old_content = self._build_020_pool_with_old_file()
        before_bytes = self.read_bytes(self.pool_path)

        self.run_swap("list")

        baks = self.leftovers("accounts.json.before-")
        self.assertEqual(len(baks), 1, "改写旧池前必须原样另存一份 accounts.json.before-*")
        self.assertTrue(
            baks[0].startswith(f"accounts.json.before-{S.VERSION}-"),
            f"备份文件名应带上当前版本号，实际：{baks[0]}",
        )
        bak_path = os.path.join(self.data_dir, baks[0])
        self.assertEqual(self.read_bytes(bak_path), before_bytes)
        self.assertEqual(stat.S_IMODE(os.stat(bak_path).st_mode), 0o600)

        a0 = self.acct(0)
        self.assertEqual(self.pool()["version"], S.POOL_VERSION)
        self.assertNotIn(LEGACY + ".old", a0["files"])
        self.assertEqual(a0.get("other_files", {}).get(LEGACY + ".old"), old_content)

        # 切到该号时，.old 绝不能被放回现场，且池里 other_files 依然保留它
        self.run_swap("use", "1")
        self.assertEqual(self.live_email(), A)
        self.assertFalse(self.exists(LEGACY + ".old"), "other_files 里的 .old 永不能放回现场")
        self.assertEqual(self.acct(0).get("other_files", {}).get(LEGACY + ".old"), old_content)
        self.assertEqual(self.leftovers("accounts.json.before-"), baks, "旧池只在第一次改写前另存一次，之后的写入不再另存")
        self.assertEqual(self.read_bytes(bak_path), before_bytes, "升级前的备份之后不能再被改动")


# ======================================================================== 2. 恢复时现场读不全

class Issue02RecoveryIncompleteSnapshotTest(Review2Base):
    """第 2 条：存在未了结切换记录且现场读不全时，不动任何文件、保留记录、非 0 退出。"""

    def test_02a_incomplete_aux_file_blocks_recovery_and_keeps_third_login(self):
        """有切换记录，现场换成 C 且附属文件过大：list/use/auto 都不动任何文件、记录留着、非 0 退出。"""
        self.make_journal_b_to_a()
        self.set_live(cred(C))
        big_scope = "x" * (S.MAX_AUTH_FILE + 1)
        self.put(SCOPE, big_scope)
        c_raw = self.read(LEGACY)
        j_raw = self.read_bytes(S.journal_path())
        pool_raw = self.pool_bytes()

        for cmd in (("list",), ("use", "1"), ("auto", "--once")):
            self.clear_calls()
            r = self.run_swap(*cmd, ok=False)
            self.assertEqual(r.returncode, 1, f"{cmd}：{r.stderr}")
            self.assertNotIn("Traceback", r.stderr)
            self.assertIn("读不完整", r.stderr, f"{cmd} 必须命中撤回前的快照读不全保护")
            self.assertIn("大得不正常", r.stderr)
            self.assertNotIn("内容不合格", r.stderr)
            self.assertIn("agyswap recover", r.stderr, f"{cmd} 要告诉人用 recover 处理")
            self.assertEqual(self.read(LEGACY), c_raw, f"{cmd} 不得覆盖 C 的主令牌")
            self.assertEqual(self.read(SCOPE), big_scope, f"{cmd} 不得改动超大附属文件")
            self.assertFalse(self.exists(UNIFIED))
            self.assertFalse(self.exists(SESSION))
            self.assertTrue(self.journal_exists(), f"{cmd} 必须保留切换记录")
            self.assertEqual(self.read_bytes(S.journal_path()), j_raw)
            self.assertEqual(self.leftovers("replaced-"), [])
            self.assertEqual(self.pool_bytes(), pool_raw, f"{cmd} 没了结之前账号池也不能动")
            self.assertEqual(self.agy_calls(), [], f"{cmd} 没了结之前不该去调 agy")

    def test_02b_oversized_or_symlink_or_eio_main_token_blocks_recovery(self):
        """有切换记录，现场主令牌过大、为符号链接或读时报 EIO：不动现场、保留记录、非 0 退出。"""
        self.make_journal_b_to_a()
        j_raw = self.journal_bytes()
        big_tok = json.dumps(cred(C)) + " " * S.MAX_AUTH_FILE
        self.put(LEGACY, big_tok)

        r = self.run_swap("list", ok=False)
        self.assertNotIn("Traceback", r.stderr)
        self.assertIn("读不完整", r.stderr)
        self.assertIn("大得不正常", r.stderr)
        self.assertNotIn("内容不合格", r.stderr)
        self.assertEqual(self.read(LEGACY), big_tok)
        self.assertTrue(self.journal_exists())

        # 符号链接指向外部文件：不能跟随也不能覆盖
        elsewhere = os.path.join(self.home, "outside.json")
        with open(elsewhere, "w", encoding="utf-8") as f:
            json.dump(cred(C), f)
        os.unlink(self.path(LEGACY))
        os.symlink(elsewhere, self.path(LEGACY))
        r = self.run_swap("list", ok=False)
        self.assertNotIn("Traceback", r.stderr)
        self.assertIn("读不完整", r.stderr)
        self.assertIn("不是普通文件", r.stderr)
        self.assertNotIn("内容不合格", r.stderr)
        self.assertTrue(os.path.islink(self.path(LEGACY)))
        self.assertEqual(os.readlink(self.path(LEGACY)), elsewhere, "符号链接本身不能被换掉")
        with open(elsewhere, encoding="utf-8") as f:
            self.assertEqual(json.load(f), cred(C), "不能顺着符号链接去改外面的文件")
        self.assertTrue(self.journal_exists())

        # 模拟主令牌读取持续 EIO
        os.unlink(self.path(LEGACY))
        self.set_live(cred(C))
        c_raw = self.read(LEGACY)
        real_read_known = S._read_known

        def fail_legacy(h, rel):
            if rel == LEGACY:
                return None, f"{rel}（Input/output error）"
            return real_read_known(h, rel)

        with mock.patch.object(S, "_read_known", fail_legacy):
            rc, _out, err = self.call("list")
        self.assertNotEqual(rc, 0)
        self.assertNotIn("Traceback", err)
        self.assertIn("读不完整", err)
        self.assertIn("Input/output error", err)
        self.assertNotIn("内容不合格", err)
        self.assertEqual(self.read(LEGACY), c_raw)
        self.assertTrue(self.journal_exists())
        self.assertEqual(self.journal_bytes(), j_raw, "三种读不全的情况下切换记录都得原样留着")

    def test_02c_list_cached_with_incomplete_live_and_journal_is_readonly(self):
        """有切换记录且现场读不全时，list --cached 只读不恢复，返回 0、不动现场、记录留着。"""
        self.make_journal_b_to_a()
        self.set_live(cred(C))
        big_scope = "x" * (S.MAX_AUTH_FILE + 1)
        self.put(SCOPE, big_scope)
        c_raw = self.read(LEGACY)
        j_raw = self.journal_bytes()
        pool_raw = self.pool_bytes()
        self.clear_calls()
        r = self.run_swap("list", "--cached")
        self.assertEqual(self.read(LEGACY), c_raw)
        self.assertEqual(self.read(SCOPE), big_scope)
        self.assertTrue(self.journal_exists())
        self.assertEqual(self.journal_bytes(), j_raw)
        self.assertEqual(self.pool_bytes(), pool_raw)
        self.assertEqual(self.agy_calls(), [])
        self.assertIn("没做完", r.stdout)
        self.assertIn("读不完整", r.stdout, "只读也要照实说现场读不全")


# ======================================================================== 3. 恢复判定范围与命令先恢复

class Issue03RecoveryScopeAndCommandsTest(Review2Base):
    """第 3 条（0.5 规矩）：未提交切换记录一律不算数（无 undo）；目标或切一半必须撤回，
    没登录/切换前/完整第三登录不动并清记录，认不准则不动且留记录；rm/add --from 先处理记录。"""

    def test_03a_recovery_leaves_logged_out_state_alone(self):
        """有未提交切换记录，崩溃后用户已退出登录（live_kind == none）：不动现场（保持没登录）、清掉记录。"""
        self.make_journal_b_to_a()
        os.unlink(self.path(LEGACY))
        # 退出登录之后别的程序又写了一个附属文件：切换前、目标里都没有它，不是这次切换放的，不能删（丁2）
        self.put(SCOPE, "written-after-logout")

        r = self.run_swap("list")

        self.assertIn("不算数", r.stdout)
        self.assertIn("没登录", r.stdout)
        self.assertIsNone(self.live())
        self.assertFalse(self.exists(LEGACY))
        self.assertEqual(self.live_files(), {SCOPE: "written-after-logout"}, "没登录的现场一个文件都不能动")
        self.assertFalse(self.journal_exists())
        self.assertNotIn("last_switch_at", self.pool())
        self.assertNotIn("last_txn", self.pool())

    def test_03b_refreshed_before_with_foreign_aux_depends_on_forward_progress(self):
        """同一份较新的 B + 第三种 scope：step=0/1 不碰 scope；step=2 必须停住。"""
        self.seed()
        before = {**self.acct(1)["files"], SCOPE: "b-scope"}
        target = {**self.acct(0)["files"], SCOPE: "a-scope"}
        live = {LEGACY: json.dumps(cred(B, access="refreshed-after-crash")), SCOPE: "new-scope-content"}
        S.apply_exact(self.home, live)
        self.clear_calls()
        pool_raw = self.pool_bytes()
        for step, want_rc in ((0, 0), (1, 0), (2, 1)):
            with self.subTest(step=step):
                self.make_journal(before, A, target, step=step)
                j_raw = self.journal_bytes()
                r = self.run_raw("recover")
                self.assertEqual(r.returncode, want_rc, (r.stdout, r.stderr))
                self.assertEqual(self.live_files(), live)
                if want_rc:
                    self.assertIn(SCOPE, r.stdout)
                    self.assertIn("分不清", r.stdout)
                    self.assert_hold(json.loads(j_raw), SCOPE)
                else:
                    self.assertIn("不算数", r.stdout)
                    self.assertNotIn("已恢复", r.stdout)
                    self.assertFalse(self.journal_exists())
                self.assertEqual(self.pool_bytes(), pool_raw)
                self.assertEqual(self.agy_calls(), [])

    def test_03c_recovery_leaves_before_migrated_to_unified_alone(self):
        """有未提交切换记录，崩溃后切换前的 B 已从老文件迁移到统一登录文件（同刷新令牌）：
        不放回老令牌；两份快照里相同、未列入计划的 session 即使后来变了，也不挡撤回。
        """
        self.seed()
        saved_before = self.acct(1)["files"]
        before = {**saved_before, SESSION: "shared-session"}
        target = {**self.acct(0)["files"], SESSION: "shared-session"}
        self.assertEqual(S.switch_plan(before, target), [(LEGACY, target[LEGACY])])
        self.make_journal(before, A, target, step=1)
        migrated_b = cred(B, access="migrated-access", unified=True, rt="rt-" + B)
        self.set_live(migrated_b, rel=UNIFIED)
        self.put(SESSION, "session-written-by-b")
        self.set_behavior({"refresh_on_usage": False})
        expected_unified = self.read(UNIFIED)
        self.clear_calls()

        r = self.run_swap("list")

        self.assertIn("不算数", r.stdout)
        self.assertIn("没有去动它", r.stdout)
        self.assertTrue(self.exists(UNIFIED), "迁移后的统一登录文件不能被覆盖删掉")
        self.assertFalse(self.exists(LEGACY), "不应把旧老文件写回现场")
        self.assertEqual(self.read(UNIFIED), expected_unified)
        expected = {UNIFIED: expected_unified, SESSION: "session-written-by-b"}
        self.assertEqual(self.live_files(), expected)
        self.assertEqual(self.acct(1)["files"], {UNIFIED: expected_unified})
        self.assertTrue(self.acct(1)["check_ok"])
        self.assertTrue(any(SESSION in line and "没收进池" in line for line in r.stdout.splitlines()))
        self.assertNotIn("last_txn", self.pool())
        self.assertFalse(self.journal_exists())
        self.assertEqual(self.home_calls(), [["usage", "--json"]])
        self.assertEqual(self.iso_calls(), [])

    def test_03d_recovery_rolls_back_complete_target_and_spares_third_login(self):
        """0.5 规矩：未提交记录 + 现场是完整目标（逐字节相同）必须撤回到切换前；
        现场是完整第三登录 C（ident == ok）仍不动并清记录。"""
        # 情况 1：现场是目标 A（且已刷新访问令牌），没核对过的刷新必须由人处置
        before, _target = self.make_journal_b_to_a()
        refreshed_a = cred(A, access="target-refreshed", rt="rt-" + A)
        self.set_live(refreshed_a)
        self.set_behavior({"refresh_on_usage": False})

        live, pending = self.live_files(), self.read_journal()
        self.run_swap("list", ok=False)
        self.assertEqual(self.live_files(), live)
        self.assert_hold(pending, LEGACY)
        self.restore_blocked_switch(before, live)

        # 新事务的逐字节目标仍能自动撤回。
        self.make_journal(before, S.ident(_target)[1], _target)
        S.apply_exact(self.home, _target)
        r = self.run_swap("list")

        self.assertIn("不算数", r.stdout)
        self.assertIn("已恢复", r.stdout)
        self.assertEqual(self.live_email(), B, "没提交的切换留在完整目标上，必须撤回到切换前")
        self.assertEqual(self.read(LEGACY), before[LEGACY])
        self.assertEqual(self.live_files(), before, "撤回后现场要和切换前一个文件不多、一个字节不差")
        self.assertNotIn("last_switch_at", self.pool())
        self.assertNotIn("last_txn", self.pool())
        self.assertFalse(self.journal_exists())

        # 情况 2：现场是完全无关的完整第三登录 C -> 不动 C、清记录
        self.make_journal_b_to_a(live_files={LEGACY: json.dumps(cred(C))})
        expected_c = self.read(LEGACY)

        r2 = self.run_swap("list")

        self.assertIn("不算数", r2.stdout)
        self.assertIn(C, r2.stdout)
        self.assertIn("没有去动它", r2.stdout)
        self.assertEqual(self.read(LEGACY), expected_c)
        self.assertEqual(self.live_email(), C)
        self.assertNotIn("last_switch_at", self.pool())
        self.assertFalse(self.journal_exists())

    def test_03e_recovery_only_fixes_half_mixed_and_refuses_unknown_mix(self):
        """切了一半（before 与 target 令牌混着）才撤回；混入第三方、认不出/混杂的非切号方登录、
        或切换前后同一登录记号均判 unknown，不动现场且留记录。"""
        self.seed()
        self.put(SCOPE, "b-scope")
        before = {LEGACY: self.read(LEGACY), SCOPE: "b-scope"}
        target = {UNIFIED: json.dumps(cred("u@new.com", unified=True)), SESSION: ""}
        self.make_journal(before, "u@new.com", target)
        # 切了一半：老文件 B 还在，新文件 U 已写入，session 没写
        self.put(UNIFIED, target[UNIFIED])
        self.set_behavior({"refresh_on_usage": False})

        r = self.run_swap("list")

        self.assertIn("不算数", r.stdout)
        self.assertIn("已恢复", r.stdout)
        self.assertEqual(self.read(LEGACY), before[LEGACY])
        self.assertEqual(self.read(SCOPE), "b-scope")
        self.assertFalse(self.exists(UNIFIED))
        self.assertFalse(self.exists(SESSION))
        self.assertFalse(self.journal_exists())

        # 混入第三登录 C（unknown）：不能动现场、记录留着、非 0 退出
        self.make_journal(before, "u@new.com", target)
        self.put(UNIFIED, json.dumps(cred(C, unified=True)))
        c_raw = self.read(UNIFIED)
        r = self.run_swap("list", ok=False)
        self.assertNotIn("Traceback", r.stderr)
        self.assertIn("认不准", r.stderr)
        self.assertNotIn("内容不合格", r.stderr)
        self.assertEqual(self.read(UNIFIED), c_raw)
        self.assertEqual(self.read(LEGACY), before[LEGACY])
        self.assertTrue(self.journal_exists())

        # other 要求 ident == ok：两个不相关的登录 C+D 混着，或损坏的令牌文件，都不能算 other，必须判 unknown
        cd_cur = {LEGACY: json.dumps(cred(C)), UNIFIED: json.dumps(cred(D, unified=True))}
        self.assertEqual(S.live_kind(cd_cur, before, target), "unknown")
        self.assertEqual(S.live_kind({LEGACY: "{bad"}, before, target), "unknown")
        S.apply_exact(self.home, cd_cur)
        r_cd = self.run_swap("list", ok=False)
        self.assertIn("认不准", r_cd.stderr)
        self.assertEqual(self.live_files(), cd_cur)
        self.assertTrue(self.journal_exists())

        # 切换前后是同一个登录记号（同刷新令牌）：按「哪一次登录」分不出文件归谁，live_kind 判 unknown。
        # 这时只认逐字节：现场和放进去的那一组不一样（这里是目标的令牌又刷新过一次）→ 不动、记录留着
        same_rt_target = {UNIFIED: json.dumps(cred(B, access="u-ver", unified=True, rt="rt-" + B)), SESSION: ""}
        self.assertEqual(S.live_kind(same_rt_target, before, same_rt_target), "unknown")
        self.make_journal(before, B, same_rt_target)
        drifted = {UNIFIED: json.dumps(cred(B, access="u-ver+again", unified=True, rt="rt-" + B)), SESSION: ""}
        S.apply_exact(self.home, drifted)
        r_same = self.run_swap("list", ok=False)
        self.assertIn("分不清", r_same.stderr)
        self.assertIn("agyswap recover", r_same.stderr)
        self.assertNotIn("内容不合格", r_same.stderr)
        self.assertEqual(self.live_files(), drifted)
        self.assertTrue(self.journal_exists())

        # 已知冲突不能自动消失；独立新事务的精确目标仍可自动撤回
        S.apply_exact(self.home, same_rt_target)
        self.set_behavior({"refresh_on_usage": False})
        self.run_swap("list", ok=False)
        self.assertEqual(self.live_files(), same_rt_target)
        self.restore_blocked_switch(before, same_rt_target)
        self.make_journal(before, B, same_rt_target)
        S.apply_exact(self.home, same_rt_target)
        r_exact = self.run_swap("list")
        self.assertIn("不算数", r_exact.stdout)
        self.assertEqual(self.live_files(), before, "整组换回切换前：老文件名的 B 和它的 scope 回来，新版文件和 session 拿走")
        self.assertFalse(self.journal_exists())

    def test_03f_uncommitted_v2_rolls_back_target_with_aux_and_spares_third_login(self):
        """0.5 取消 undo 标记：未提交 v2 记录遇完整目标（令牌字节相同且含目标附属文件）必须撤回；
        遇完整第三登录 C 仍不动 C；旧 0.4 带 undo 标记的记录会被 load_journal 拒掉。"""
        self.seed()
        self.put(SCOPE, "b-scope")
        before = {LEGACY: self.read(LEGACY), SCOPE: "b-scope"}
        target = {
            UNIFIED: json.dumps(cred("u@new.com", unified=True)),
            SESSION: "",
            SCOPE: "u-scope",
        }
        j = self.make_journal(before, "u@new.com", target)
        self.assertEqual(j["v"], S.JOURNAL_VERSION)
        self.assertNotIn("undo", j)
        # 情况 1：现场已是完整目标 U（令牌刷新过且带目标附属文件 SESSION 与 SCOPE）
        refreshed_u = json.dumps(cred("u@new.com", access="u-refreshed", unified=True, rt="rt-u@new.com"))
        S.apply_exact(self.home, {UNIFIED: refreshed_u, SESSION: "", SCOPE: "u-scope"})
        self.set_behavior({"refresh_on_usage": False})

        live, pending = self.live_files(), self.read_journal()
        self.run_swap("list", ok=False)
        self.assertEqual(self.live_files(), live)
        self.assert_hold(pending, UNIFIED)
        self.restore_blocked_switch(before, live)

        # 新事务的逐字节目标仍能自动撤回。
        self.make_journal(before, S.ident(target)[1], target)
        S.apply_exact(self.home, target)
        r = self.run_swap("list")

        self.assertIn("不算数", r.stdout)
        self.assertIn("已恢复", r.stdout)
        self.assertEqual(self.live_email(), B)
        self.assertEqual(self.read(LEGACY), before[LEGACY])
        self.assertEqual(self.read(SCOPE), "b-scope")
        self.assertFalse(self.exists(UNIFIED))
        self.assertFalse(self.exists(SESSION))
        self.assertNotIn("last_switch_at", self.pool())
        self.assertFalse(self.journal_exists())

        # 情况 2：同样是未提交的 v2 记录，现场已换成完整第三登录 C（带 C 的 SCOPE）-> 不动 C、清记录
        self.make_journal(before, "u@new.com", target)
        c_live = {LEGACY: json.dumps(cred(C)), SCOPE: "c-scope"}
        S.apply_exact(self.home, c_live)
        r2 = self.run_swap("list")
        self.assertIn(C, r2.stdout)
        self.assertEqual(self.live_files(), c_live)
        self.assertEqual(self.live_email(), C)
        self.assertFalse(self.journal_exists())

        # 情况 3：旧 0.4 格式带 undo=True（无 v/id）的记录必须被 load_journal 拒掉，不能指挥恢复
        S.write_journal({
            "started_at": S.now_iso(),
            "before": before,
            "target_email": "u@new.com",
            "target_files": target,
            "undo": True,
        })
        with self.assertRaises(S.Unrecovered):
            S.load_journal()
        self.assertEqual(self.live_files(), c_live)

    def test_03g_rm_and_add_from_process_pending_journal_first(self):
        """rm 和 add --from 遇到未了结切换记录都必须先处理：切一半先恢复，记录坏了就拒绝操作。"""
        # 1. rm 遇到切了一半的合格 v2 记录：先恢复到 B，再删 A
        self.seed()
        before = {LEGACY: self.read(LEGACY)}
        target = {UNIFIED: json.dumps(cred("u@new.com", unified=True)), SESSION: ""}
        self.make_journal(before, "u@new.com", target)
        self.put(UNIFIED, target[UNIFIED])

        self.run_swap("rm", A, "-y")

        self.assertFalse(self.exists(UNIFIED), "rm 前应先恢复切了一半的现场")
        self.assertEqual(self.read(LEGACY), before[LEGACY])
        self.assertFalse(self.journal_exists())
        self.assertEqual(self.emails(), [B])

        # 2. add --from 遇到切了一半的合格 v2 记录：先恢复到 B，再导入 C
        self.make_journal(before, "u@new.com", target)
        self.put(UNIFIED, target[UNIFIED])
        src = os.path.join(self.home, "src_c")
        os.makedirs(os.path.join(src, ".gemini", "antigravity-cli"))
        with open(os.path.join(src, LEGACY), "w", encoding="utf-8") as f:
            json.dump(cred(C), f)

        self.run_swap("add", "--from", src)

        self.assertFalse(self.exists(UNIFIED), "add --from 应先恢复切了一半的现场")
        self.assertEqual(self.read(LEGACY), before[LEGACY])
        self.assertFalse(self.journal_exists())
        self.assertEqual(self.emails(), [B, C])

        # 3. 遇到无法恢复的损坏记录：rm 和 add --from 均拒绝、不动池、不删记录
        self.write_raw_journal("{bad json")
        pool_raw = self.pool_bytes()
        live_raw = dict(self.live_files())
        baks_before = self.leftovers("replaced-")
        r_rm = self.run_swap("rm", C, "-y", ok=False)
        self.assertNotIn("Traceback", r_rm.stderr)
        self.assertIn("agyswap recover", r_rm.stderr)
        self.assertEqual(self.emails(), [B, C])
        self.assertTrue(self.journal_exists())

        src2 = os.path.join(self.home, "src_d")
        os.makedirs(os.path.join(src2, ".gemini", "antigravity-cli"))
        with open(os.path.join(src2, LEGACY), "w", encoding="utf-8") as f:
            json.dump(cred(D), f)
        r_add = self.run_swap("add", "--from", src2, ok=False)
        self.assertNotIn("Traceback", r_add.stderr)
        self.assertIn("agyswap recover", r_add.stderr)
        self.assertEqual(self.emails(), [B, C])
        self.assertTrue(self.journal_exists())
        self.assertEqual(self.journal_bytes(), b"{bad json", "坏记录要原样留着")
        self.assertEqual(self.pool_bytes(), pool_raw, "记录没了结，rm 和 add --from 都不能改账号池")
        self.assertEqual(self.live_files(), live_raw)
        self.assertEqual(self.leftovers("replaced-"), baks_before, "被拒的 rm / add --from 不该另存出新的备份")

    def test_03h_foreign_aux_file_next_to_target_blocks_rollback_until_a_person_decides(self):
        """未提交的记录 + 现场是目标的令牌，但旁边有一个既不是切换前内容、也不是目标内容的附属文件：
        分不清归谁 → 整个不动（stuck）、记录留着、非 0 退出，每个会改动的命令都停在这里；
        人用 `recover --restore` 才恢复（先把现场另存）。"""
        self.seed()
        before = {**self.acct(1)["files"], SCOPE: "b-scope"}
        target = {**self.acct(0)["files"], SCOPE: "a-scope"}
        self.make_journal(before, A, target, step=2)
        S.apply_exact(self.home, target)
        self.put(SCOPE, "someone-elses-scope")
        live_raw = dict(self.live_files())
        j_raw = self.journal_bytes()
        pool_raw = self.pool_bytes()

        for cmd in (("list",), ("use", "2"), ("auto", "--once")):
            self.clear_calls()
            r = self.run_swap(*cmd, ok=False)
            self.assertEqual(r.returncode, 1, f"{cmd}：{r.stderr}")
            self.assertNotIn("Traceback", r.stderr)
            self.assertNotIn("内容不合格", r.stderr)
            self.assertIn("agyswap recover", r.stderr)
            self.assertEqual(self.live_files(), live_raw, f"{cmd}：分不清归谁的时候一个文件都不能动")
            if cmd == ("list",):
                self.assert_hold(json.loads(j_raw), SCOPE)
                j_raw = self.journal_bytes()
            self.assertEqual(self.journal_bytes(), j_raw)
            self.assertEqual(self.pool_bytes(), pool_raw)
            self.assertEqual(self.agy_calls(), [])

        # 不带参数的 recover：自动办法没把握，把情况摆出来，返回 1，仍然不动
        r = self.run_swap("recover", ok=False)
        self.assertEqual(r.returncode, 1)
        self.assertIn("--restore", r.stdout)
        self.assertIn("--discard", r.stdout)
        self.assertIn("自动的办法没能了结", r.stdout)
        self.assertIn(SCOPE, r.stdout)
        self.assertIn("分不清", r.stdout)
        self.assertEqual(self.live_files(), live_raw)
        self.assertEqual(self.journal_bytes(), j_raw)
        self.assertEqual(self.pool_bytes(), pool_raw)
        self.assertEqual(self.agy_calls(), [])

        # 人决定恢复：现场先另存一份（里面有那个来路不明的附属文件），再逐字节恢复成切换前
        self.run_swap("recover", "--restore")
        self.assertEqual(self.live_files(), before)
        self.assertFalse(self.journal_exists())
        self.assertEqual(self.pool_bytes(), pool_raw)
        self.assertEqual(self.agy_calls(), [])
        baks = self.leftovers("replaced-")
        self.assertEqual(len(baks), 1)
        self.assertEqual(self.backup(baks[0])["files"], live_raw, "恢复前的现场要原样另存")
        self.assertNotIn("last_switch_at", self.pool())

    def test_03i_before_login_written_back_next_to_targets_aux_file_must_not_end_up_in_pool(self):
        """目标的 scope 确实已放入且没变：撤回归位，保留 B 写回的较新令牌，再查 B 的额度。"""
        self.seed()
        self.set_behavior({"refresh_on_usage": False})
        before = {**self.acct(1)["files"], SCOPE: "b-scope"}
        target = {**self.acct(0)["files"], SCOPE: "a-scope"}
        pool = self.pool()
        pool["accounts"][1]["files"] = before
        self.write_pool(pool)  # 撤回的是 B 已经收录的 scope，不是一次新认领
        self.make_journal(before, A, target, step=2)
        S.apply_exact(self.home, target)
        written_back = json.dumps(cred(B, access="written-back"))
        self.put(LEGACY, written_back)
        self.clear_calls()

        r = self.run_swap("list")

        self.assertIn("不算数", r.stdout)
        self.assertNotIn("已恢复", r.stdout)  # 有外部写回，非逐字节恢复
        expected = {LEGACY: written_back, SCOPE: "b-scope"}
        self.assertEqual(self.live_files(), expected)
        self.assertEqual(self.acct(1)["files"], expected)
        self.assertTrue(self.acct(1)["check_ok"])
        self.assertFalse(self.journal_exists())
        self.assertNotIn("last_txn", self.pool())
        self.assertEqual(self.home_calls(), [["usage", "--json"]])
        self.assertEqual(self.iso_calls(), [])

    def test_03j_resume_does_not_reclaim_already_undone_aux_with_target_bytes(self):
        """两个撤回步已登记，第二步未做；第一个 scope 被别人改回目标字节，也不能再撤。"""
        self.seed()
        before = {**self.acct(1)["files"], SCOPE: "b-scope"}
        target = {**self.acct(0)["files"], SCOPE: "a-scope"}
        self.make_journal(before, A, target, step=2, undone=[SCOPE, LEGACY])
        S.apply_exact(self.home, target)
        j_raw, pool_raw = self.journal_bytes(), self.pool_bytes()
        self.clear_calls()

        r = self.run_swap("recover", ok=False)

        self.assertEqual(r.returncode, 1)
        self.assertIn(SCOPE, r.stdout)
        self.assertIn("分不清", r.stdout)
        self.assertEqual(self.live_files(), target)
        self.assert_hold(json.loads(j_raw), SCOPE)
        self.assertEqual(self.pool_bytes(), pool_raw)
        self.assertEqual(self.agy_calls(), [])

    def test_03k_before_already_contains_target_login_still_obeys_step(self):
        """起点混有目标，逐字节撤回只看前 step 步；相同的目标令牌也不在计划里。"""
        self.seed()
        target = {**self.acct(0)["files"], SESSION: "a-session", SCOPE: "a-scope"}
        before = {**target, UNIFIED: json.dumps(cred(B, unified=True)), SESSION: "b-session", SCOPE: "b-scope"}
        live = {**target, SCOPE: "foreign-scope"}
        pool_raw = self.pool_bytes()
        self.clear_calls()
        # 单子是拿走 UNIFIED、换 SESSION、换 SCOPE；LEGACY 相同，不算碰过。
        for step, want_rc in ((2, 0), (3, 1)):
            with self.subTest(step=step):
                self.make_journal(before, A, target, step=step)
                j_raw = self.journal_bytes()
                S.apply_exact(self.home, live)
                r = self.run_raw("recover")
                self.assertEqual(r.returncode, want_rc, (r.stdout, r.stderr))
                if want_rc:
                    self.assertIn(SCOPE, r.stdout)
                    self.assertIn("分不清", r.stdout)
                    self.assert_hold(json.loads(j_raw), SCOPE)
                    self.assertEqual(self.live_files(), live)
                else:
                    self.assertFalse(self.journal_exists())
                    self.assertNotIn("已恢复", r.stdout)
                    self.assertEqual(self.live_files(), {**before, SCOPE: "foreign-scope"})
                self.assertEqual(self.pool_bytes(), pool_raw)
                self.assertEqual(self.agy_calls(), [])

    def test_03l_recover_reports_stop_after_partial_rollback(self):
        self.seed()
        before = {**self.acct(1)["files"], SCOPE: "b-scope"}
        target = {**self.acct(0)["files"], SCOPE: "a-scope"}
        original = self.make_journal(before, A, target, step=2)
        S.apply_exact(self.home, target)
        pool_raw = self.pool_bytes()
        c_token = json.dumps(cred(C))
        real_ops = S._run_ops
        injected = []

        def change_before_old_token_restore(h, ops, expect):
            if h == self.home and ops == [(LEGACY, before[LEGACY])]:
                injected.append(self.live_files())
                self.put(LEGACY, c_token)
            return real_ops(h, ops, expect)

        self.clear_calls()
        with mock.patch.object(S, "_run_ops", change_before_old_token_restore):
            rc, out, err = self.call("recover")

        self.assertEqual(injected, [{**target, SCOPE: "b-scope"}])
        self.assertEqual(rc, 1)
        self.assertIn(LEGACY, out)
        self.assertIn("停在半路", out)
        self.assertNotIn("Traceback", err)
        live = {LEGACY: c_token, SCOPE: "b-scope"}
        stopped = {**original, "undone": [SCOPE, LEGACY], "conflict": LEGACY}
        self.assertEqual(self.live_files(), live)
        stopped = self.assert_hold(stopped, LEGACY)
        self.assertEqual(self.pool_bytes(), pool_raw)
        self.assertEqual(self.agy_calls(), [])
        retry, retry_out, retry_err = self.call("recover")
        self.assertEqual(retry, 1, retry_err)
        self.assertIn(LEGACY, retry_out, "撤回途中改写的令牌不能因换成 C 而被遗忘")
        self.assert_list_blocked_by_switch(live, stopped)
        self.restore_blocked_switch(before, live)


    def test_03m_shared_target_distinguishes_third_login_mix_and_skip(self):
        self.seed()
        target = {**self.acct(0)["files"], SCOPE: "a-scope"}
        before = {**target, UNIFIED: json.dumps(cred(B, unified=True)), SCOPE: "b-scope"}
        foreign = json.dumps(cred(C, unified=True))
        pool_raw = self.pool_bytes()
        self.clear_calls()
        for live, skip, kind in (({UNIFIED: foreign, SCOPE: "foreign-scope"}, (), "settled"),
                                 ({**target, UNIFIED: foreign}, (), "stuck"),
                                 ({**target, SCOPE: "foreign-scope"}, (SCOPE,), "stuck")):
            with self.subTest(skip=skip, kind=kind, files=sorted(live)):
                j = self.make_journal(before, A, target, step=2)
                raw = self.journal_bytes()
                S.apply_exact(self.home, live)
                with S.pool_lock():
                    out = S._rollback(j, skip=skip)
                self.assertEqual(out.kind, kind, out.msg)
                if kind == "stuck":
                    self.assert_hold(json.loads(raw), *(skip or S.KNOWN_FILES))
                else:
                    self.assertIn(C, out.msg)
                    self.assertFalse(self.journal_exists())
                self.assertEqual(self.live_files(), live)
                self.assertEqual(self.pool_bytes(), pool_raw)
                self.assertEqual(self.agy_calls(), [])


# ======================================================================== 4. rm 确认期间重新登录

class Issue04RmReloginAndBackupTest(Review2Base):
    """第 4 条：rm 确认期间同邮箱被换成新登录则不删；正常删除把整条记录留成 replaced-*.json 备份；
    确认期间冒出没做完的切换，确认后先了结再删。"""

    def test_04a_rm_refuses_when_account_relogged_during_confirmation(self):
        """rm 等待确认期间池里 A 被重新登录换成新 refresh_token：确认 y 后不删、非 0 退出、新登录仍在池里。"""
        self.seed()
        old_rt = self.pooled(0)["token"]["refresh_token"]

        def relogin_then_confirm(_prompt):
            self.run_swap("add", stdin=A + "\n")
            return "y"

        with mock.patch("builtins.input", relogin_then_confirm):
            rc, _out, err = self.call("rm", "1")

        self.assertEqual(rc, 1)
        self.assertNotIn("Traceback", err)
        self.assertIn("没删", err)
        self.assertEqual(self.emails(), [A, B])
        new_rt = self.pooled(0)["token"]["refresh_token"]
        self.assertNotEqual(new_rt, old_rt, "池里必须保留刚刚重新登录的新版本")
        self.assertTrue(self.acct(0)["check_ok"], "新登录的验证状态也得原样留着")
        # 只有 add 替换旧登录留下的那 1 份备份，没有删新登录的备份
        baks = self.leftovers("replaced-")
        self.assertEqual(len(baks), 1)
        self.assertEqual(self.rt_of(self.backup(baks[0])["files"]), old_rt)
        self.assertEqual(self.live_email(), B, "rm 不动现场")

    def test_04b_rm_saves_replaced_backup_on_normal_delete(self):
        """正常删除（-y 与交互 y）时，被删的那条记录整条（files + other_files）另存为 0600 的 replaced-*.json；
        备份的必须是被删的那一条（删的不是第一条时尤其要对）；删的是正登录着的那一次登录时，
        池里记一个不含令牌的指纹（unmanaged）；rm 从头到尾不动现场。"""
        self.seed()
        pool = self.pool()
        pool["accounts"][0]["other_files"] = {LEGACY + ".old": "a-archive"}
        pool["accounts"][1]["other_files"] = {LEGACY + ".old": "b-archive"}
        self.write_pool(pool)
        a_files = dict(self.acct(0)["files"])
        b_files = dict(self.acct(1)["files"])
        live_raw = dict(self.live_files())

        # 1. 先删排在后面的 #2 B（它正登录着）：备份的是 B 这一条，不是排第一的 A
        self.run_swap("rm", B, "-y")
        self.assertEqual(self.emails(), [A])
        baks1 = self.leftovers("replaced-")
        self.assertEqual(len(baks1), 1)
        p1 = os.path.join(self.data_dir, baks1[0])
        self.assertEqual(stat.S_IMODE(os.stat(p1).st_mode), 0o600)
        bak1 = self.backup(baks1[0])
        self.assertEqual(bak1["files"], b_files)
        self.assertEqual(bak1.get("other_files"), {LEGACY + ".old": "b-archive"}, "旧版本留下的 other_files 要跟着一起备份")
        self.assertEqual(bak1.get("email"), B)
        marks = self.pool().get("unmanaged")
        self.assertTrue(isinstance(marks, list) and len(marks) == 1 and isinstance(marks[0], str) and marks[0],
                        f"删掉正登录着的号要在池里留一个指纹：{marks!r}")
        for secret in (self.rt_of(b_files), json.loads(b_files[LEGACY])["token"]["access_token"]):
            self.assertNotIn(secret, json.dumps(marks), "指纹里不能有令牌")
        self.assertEqual(self.live_files(), live_raw, "rm 不动现场")

        # 2. 再交互删 #1 A（不是现场登录着的）：备份的是 A 这一条，不新增指纹
        self.run_swap("rm", "1", stdin="y\n")
        self.assertEqual(self.emails(), [])
        baks2 = self.leftovers("replaced-")
        self.assertEqual(len(baks2), 2)
        bak2 = self.backup([n for n in baks2 if n not in baks1][0])
        self.assertEqual(bak2["files"], a_files)
        self.assertEqual(bak2.get("other_files"), {LEGACY + ".old": "a-archive"})
        self.assertEqual(bak2.get("email"), A)
        self.assertEqual(self.pool().get("unmanaged"), marks, "删的不是现场那个号，不该多记指纹")
        self.assertEqual(self.backup(baks1[0]), bak1, "先前那份备份不能被后一次覆盖")
        # 现场登录 B 仍在，一个字节没动
        self.assertEqual(self.live_email(), B)
        self.assertEqual(self.live_files(), live_raw)

    def test_04c_switch_left_half_done_during_confirmation_is_settled_before_deleting(self):
        """rm 等人确认的时候不占着锁。这期间要是冒出一份没做完的切换记录：确认之后重新拿锁时要先了结它 ——
        能撤回的先撤回再删；了结不了的（记录坏了）就不删、账号池不动、记录原样留着。"""
        self.seed()
        before = dict(self.live_files())
        target = {UNIFIED: json.dumps(cred("u@new.com", unified=True)), SESSION: ""}

        # 1. 冒出来的是一份切了一半、能撤回的记录
        def half_switch_appears_then_confirm(_prompt):
            self.make_journal(before, "u@new.com", target)
            self.put(UNIFIED, target[UNIFIED])
            return "y"

        with mock.patch("builtins.input", half_switch_appears_then_confirm):
            rc, out, err = self.call("rm", "1")

        self.assertEqual(rc, 0, err)
        self.assertIn("不算数", out)
        self.assertEqual(self.live_files(), before, "删之前要先把切了一半的现场撤回去")
        self.assertFalse(self.journal_exists())
        self.assertEqual(self.emails(), [B])
        self.assertEqual(len(self.leftovers("replaced-")), 1)

        # 2. 冒出来的是一份读不了的记录：拒绝删除
        pool_raw = self.pool_bytes()

        def bad_journal_appears_then_confirm(_prompt):
            self.write_raw_journal("{bad json")
            return "y"

        with mock.patch("builtins.input", bad_journal_appears_then_confirm):
            rc, _out, err = self.call("rm", "1")

        self.assertEqual(rc, 1)
        self.assertNotIn("Traceback", err)
        self.assertIn("agyswap recover", err)
        self.assertEqual(self.emails(), [B])
        self.assertEqual(self.pool_bytes(), pool_raw)
        self.assertEqual(self.journal_bytes(), b"{bad json")
        self.assertEqual(len(self.leftovers("replaced-")), 1, "没删成就不该多留一份「删掉的」备份")
        self.assertEqual(self.live_files(), before)


# ======================================================================== 5. 切换并发窗口

class Issue05SwitchConcurrencyWindowsTest(Review2Base):
    """第 5 条：写完切换记录后/放入前现场变 C 不覆盖 C；放入途中发现某个文件被别人改了，撤回时不盖掉它；
    切换成功清记录后变 C 返回非 0 且不说已切换。"""

    def test_05a_third_login_after_write_journal_aborts_without_overwriting_c(self):
        """写完切换记录后、放入目标文件前现场被换成 C：写完再看的那一眼就该发现，根本不开始放入（Aborted）；
        C 一个字节不动、清记录、无 last_switch_at。"""
        self.seed()
        real_wj = S.write_journal
        real_ops = S._run_ops
        seen = {"c_raw": None, "home_ops": []}

        def write_journal_then_c(j):
            real_wj(j)
            self.set_live(cred(C))
            seen["c_raw"] = self.read(LEGACY)

        def spy_ops(h, ops, expect):
            if h == self.home:
                seen["home_ops"].append(ops)
            return real_ops(h, ops, expect)

        with mock.patch.object(S, "write_journal", write_journal_then_c), \
                mock.patch.object(S, "_run_ops", spy_ops):
            rc, out, err = self.call("use", "1")

        self.assertEqual(rc, 1)
        self.assertNotIn("已切换", out)
        self.assertNotIn("Traceback", err)
        self.assertIn("被别的程序改了", err)
        self.assertIn("没切", err)
        self.assertEqual(seen["home_ops"], [],
                         "写完记录后再看一眼就该发现现场变了；不能等到放入时才靠逐个文件的核对兜底")
        self.assertEqual(self.live_email(), C)
        self.assertEqual(self.live_files(), {LEGACY: seen["c_raw"]}, "C 的登录一个字节都不能动")
        self.assertFalse(self.journal_exists())
        self.assertNotIn("last_switch_at", self.pool())
        self.assertNotIn("last_txn", self.pool())
        self.assertEqual(self.leftovers("replaced-"), [])

    def test_05b_third_login_caught_by_first_file_guard_aborts_without_overwriting_c(self):
        """整组预检之后、首个文件动手之前现场变 C：单文件核对拦住，不覆盖 C。"""
        self.seed()
        real_ops = S._run_ops
        injected = {}

        def change_live_right_before_first_op(h, ops, expect):
            if h == self.home and not injected:
                injected["step"] = self.read_journal()["step"]
                injected["ops"] = ops
                injected["before"] = self.live_files()
                self.set_live(cred(C))
                injected["c_raw"] = self.read(LEGACY)
            return real_ops(h, ops, expect)

        self.clear_calls()
        with mock.patch.object(S, "_run_ops", change_live_right_before_first_op):
            rc, out, err = self.call("use", "1")

        self.assertTrue(injected, "必须确实在整组预检之后、首个文件前插手")
        self.assertEqual(injected["step"], 1)
        self.assertEqual(injected["ops"], [(LEGACY, self.acct(0)["files"][LEGACY])])
        self.assertEqual(injected["before"], self.acct(1)["files"])
        self.assertEqual(self.home_calls(), [["usage", "--json"]])
        self.assertEqual(self.iso_calls(), [])
        self.assertEqual(rc, 1)
        self.assertNotIn("已切换", out)
        self.assertNotIn("Traceback", err)
        self.assertIn("被别的程序改了", err)
        self.assertIn("没切", err)
        self.assertEqual(self.live_email(), C)
        self.assertEqual(self.read(LEGACY), injected["c_raw"])
        self.assertEqual(self.live_files(), {LEGACY: injected["c_raw"]}, "除了 C 自己那份，不能留下我们放的任何文件")
        self.assertFalse(self.journal_exists())
        self.assertNotIn("last_switch_at", self.pool())
        self.assertNotIn("last_txn", self.pool())

    def test_05c_third_login_after_clear_journal_exits_nonzero_without_saying_switched(self):
        """切换成功、清完切换记录后现场又被换成 C：命令非 0 退出，绝不说「已切换」，保留 C。"""
        self.seed()
        real_clear = S.clear_journal
        seen = {}

        def clear_then_c():
            real_clear()
            self.set_live(cred(C))
            seen["c_raw"] = self.read(LEGACY)

        with mock.patch.object(S, "clear_journal", clear_then_c):
            rc, out, err = self.call("use", "1")

        self.assertEqual(rc, 1)
        self.assertNotIn("已切换", out)
        self.assertNotIn("Traceback", err)
        self.assertIn("又被别的程序改了", err)
        self.assertEqual(self.live_email(), C)
        self.assertEqual(self.live_files(), {LEGACY: seen["c_raw"]}, "C 的登录不能被动")
        self.assertFalse(self.journal_exists())
        # 这时切换其实已经提交（记了账），提示里说了；池里的账要和提示一致
        self.assertIn("记了账", err)
        self.assertIn("last_switch_at", self.pool())
        self.assertTrue(self.pool().get("last_txn"))

    def test_05d_file_changed_by_outsider_mid_apply_is_left_as_the_outsider_wrote_it(self):
        """放入放到一半（新令牌已写、旧令牌已拿走），轮到某个附属文件时发现它刚被别的程序改了：
        撤回不能把陌生 scope 配给原登录；要求保留现场整组、停止并留记录，不记切换结果。"""
        u = "u@new.com"
        self.set_behavior({"refresh_on_usage": False})
        self.set_live(cred(A))
        self.put(SCOPE, "a-scope")
        self.run_swap("save")
        self.run_swap("add", stdin=u + "\n")
        self.assertEqual(self.emails(), [A, u])
        original, target = self.pool()["accounts"]
        u_files = target["files"]
        self.assertEqual(sorted(u_files), sorted([UNIFIED, SESSION]), "测试前提：目标是新版登录 + session，没有 scope")
        real_aw = S.atomic_write
        injected = []

        def write_then_outsider_rewrites_scope(path, data):
            real_aw(path, data)
            if path == self.path(SESSION):  # 放入顺序里 session 写完，下一个就轮到 scope
                injected.append((self.read_journal(), self.live_files()))
                self.put(SCOPE, "outsider-new-scope")

        self.clear_calls()
        with mock.patch.object(S, "atomic_write", write_then_outsider_rewrites_scope):
            rc, out, err = self.call("use", "2")

        (journal, at_injection), = injected
        self.assertEqual(at_injection, {**u_files, SCOPE: "a-scope"})
        self.assertEqual(journal["step"], 3)
        self.assertEqual(journal["before"], original["files"])
        self.assertEqual(journal["target_files"], u_files)
        self.assertNotIn("verifying", journal)
        self.assertEqual(rc, 1)
        self.assertNotIn("已切换", out)
        self.assertNotIn("Traceback", err)
        self.assertIn("credential-user-scope", err, "要说清是哪个文件被别的程序改了")
        self.assertIn("没切", err)
        self.assertIn("agyswap recover", err)
        live = {**u_files, SCOPE: "outsider-new-scope"}
        self.assertEqual(self.live_files(), live)
        self.assertEqual(self.home_calls(), [["usage", "--json"]])
        self.assertEqual(self.iso_calls(), [])
        self.assertNotIn("last_switch_at", self.pool())
        self.assertNotIn("last_txn", self.pool())
        self.assertEqual(self.emails(), [A, u])
        self.assertEqual(self.acct(0)["files"], original["files"])
        self.assertEqual(self.acct(1), {**target, "auto_recheck": True})
        self.assert_list_blocked_by_switch(live, self.assert_hold({**journal, "step": 4, "skip": SCOPE}, SCOPE))
        self.restore_blocked_switch(original["files"], live)

    def test_05e_third_login_right_before_journal_write_aborts_without_writing_journal(self):
        """切走前查完原号、正要写切换记录的时候现场被换成 C：写记录之前「最后看一眼现场」就该发现 ——
        连切换记录都不写（不能拿一份过时的「切换前」去写记录），不动 C，不记账。"""
        self.seed()
        real_new, real_wj = S.new_journal, S.write_journal
        seen = {"journals": 0}

        def c_appears_then_new_journal(before, temail, tfiles):
            self.set_live(cred(C))  # 这一刻原号已经复查完、存过池，记录还没写
            seen["c_raw"] = self.read(LEGACY)
            return real_new(before, temail, tfiles)

        def count_journal(j):
            seen["journals"] += 1
            return real_wj(j)

        with mock.patch.object(S, "new_journal", c_appears_then_new_journal), \
                mock.patch.object(S, "write_journal", count_journal):
            rc, out, err = self.call("use", "1")

        self.assertEqual(rc, 1)
        self.assertNotIn("已切换", out)
        self.assertNotIn("Traceback", err)
        self.assertIn("被别的程序改了", err)
        self.assertIn("没切", err)
        self.assertEqual(seen["journals"], 0, "现场已经不是刚才看到的样子，就不该写下切换记录")
        self.assertEqual(self.live_files(), {LEGACY: seen["c_raw"]}, "C 的登录一个字节都不能动")
        self.assertFalse(self.journal_exists())
        self.assertNotIn("last_switch_at", self.pool())
        self.assertNotIn("last_txn", self.pool())

    def test_05f_forward_records_each_step_before_touching_that_file(self):
        self.set_behavior({"refresh_on_usage": False})
        self.set_live(cred(A))
        self.put(SCOPE, "a-scope")
        self.run_swap("save")
        self.run_swap("add", stdin="u@new.com\n")
        before, target = self.live_files(), self.acct(1)["files"]
        real_write, real_ops = S.write_journal, S._run_ops
        events = []
        transaction_ids = []

        def write(j):
            real_write(j)
            durable = self.read_journal()
            transaction_ids.append(durable["id"])
            events.append(("journal", durable["step"], self.live_files(), durable.get("verifying")))

        real_status = S.login_status

        def status(h=None):
            durable = self.read_journal()
            events.append(("status", durable["step"], self.live_files(), durable.get("verifying")))
            return real_status(h)

        def apply(h, ops, expect):
            if h == self.home:
                events.append(("file", self.read_journal()["step"], ops))
            real_ops(h, ops, expect)

        self.clear_calls()
        with mock.patch.object(S, "write_journal", write), mock.patch.object(S, "_run_ops", apply), \
                mock.patch.object(S, "login_status", status):
            rc, out, err = self.call("use", "2")

        self.assertEqual(rc, 0, err)
        self.assertIn("已切换到", out)
        self.assertEqual(events, [
            ("journal", 0, before, None),
            ("journal", 1, before, None),
            ("file", 1, [(UNIFIED, target[UNIFIED])]),
            ("journal", 2, {**before, UNIFIED: target[UNIFIED]}, None),
            ("file", 2, [(LEGACY, None)]),
            ("journal", 3, {SCOPE: "a-scope", UNIFIED: target[UNIFIED]}, None),
            ("file", 3, [(SESSION, target[SESSION])]),
            ("journal", 4, {**target, SCOPE: "a-scope"}, None),
            ("file", 4, [(SCOPE, None)]),
            ("journal", 4, target, True),
            ("status", 4, target, True),
        ])
        self.assertEqual(self.live_files(), target)
        self.assertEqual(self.acct(1)["files"], target)
        self.assertEqual(self.acct(0)["files"], before)
        self.assertNotIn("auto_recheck", self.acct(1))
        self.assertRegex(self.pool()["last_txn"], r"^[0-9a-f]{16}$")
        self.assertEqual(transaction_ids, [self.pool()["last_txn"]] * 6)
        self.assertFalse(self.journal_exists())
        self.assertEqual(self.home_calls(), [["usage", "--json"], ["login", "--status"], ["usage", "--json"]])
        self.assertEqual(self.iso_calls(), [])


# ======================================================================== 6. 恢复失败后自动切换必须停下

class Issue06UnrecoveredStopsAutoTest(Review2Base):
    """第 6 条：恢复没成（Unrecovered）之后，自动切换整轮停下，不再开始下一笔切换，原记录不被覆盖。"""

    def test_06a_unrecovered_restore_halts_auto_and_keeps_original_journal(self):
        """切到 B 验证没过（B 的登录其实已失效，假 agy 真的说没登录）、撤回到一半时写盘失败（Unrecovered）：
        这一轮到此为止、不再去碰下一个候选 A，切换记录原样留着（就是 PLAN 里的 v2 格式），之后每轮都停在这里；
        故障排除后人运行 `agyswap recover` 了结，现场逐字节回到切换前，自动切换才恢复正常。"""
        self.seed_three()
        self.put(SCOPE, "c-scope")
        self.run_swap("save")  # 让池里 c 记录包含 SCOPE
        # 池里 B 的登录其实已经失效（BAD 开头的令牌，假 agy 会说没登录），但缓存的额度还是 75%：自动切换会先挑它
        self.set_pooled(1, cred(B, access="BAD"))
        a_before, b_before, _ = self.pool()["accounts"]
        b_files = b_before["files"]
        self.set_quota(**{C: {"gemini-5h": 0}})

        real_run_ops = S._run_ops
        injected = []

        def fail_when_rollback_reaches_old_token(h, ops, expect):
            if h == self.home and self.journal_exists():
                j = self.read_journal()
                if ops == [(LEGACY, j["before"][LEGACY])] and j.get("undone") == [SCOPE, LEGACY]:
                    injected.append((j["id"], self.live_files()))
                    raise OSError(28, "No space left on device")
            return real_run_ops(h, ops, expect)

        self.clear_calls()
        with mock.patch.object(S, "_run_ops", fail_when_rollback_reaches_old_token):
            rc, out, err = self.call("auto", "--once")

        self.assertEqual(len(injected), 1, "必须在 scope 撤完、令牌未撤时触发故障")
        self.assertEqual(rc, 1)
        self.assertNotIn("已切换", out)
        self.assertNotIn("Traceback", err)
        self.assertIn("agyswap recover", err)
        self.assertEqual(self.home_calls(), [["usage", "--json"], ["usage", "--json"], ["login", "--status"]],
                         "撤回没成之后不能再有任何动作：查当前号、切走前复查、验证 B，到此为止，不去验证下一个候选")
        self.assertEqual(self.iso_calls(), [])
        stuck_live = {LEGACY: b_files[LEGACY], SCOPE: "c-scope"}
        self.assertEqual(self.live_files(), stuck_live, "停在半路：附属文件已经改回，令牌还是目标 B 的，之后没再动")
        self.assertTrue(self.journal_exists(), "未恢复的切换记录必须保留，不能被覆盖或清除")
        j = self.read_journal()
        # 真切换写下的记录就是 PLAN-0.5 规定的那几项，不多不少（没有 0.4 的 undo）
        self.assertEqual(sorted(j), sorted(["v", "id", "started_at", "before", "before_state",
                                            "target_email", "target_files", "step", "undone", "verifying"]))
        self.assertIs(j["verifying"], True)
        self.assertEqual(injected, [(j["id"], stuck_live)])
        self.assertEqual(j["step"], 2)
        self.assertEqual(j["undone"], [SCOPE, LEGACY])
        self.assertEqual(j["v"], 2)
        self.assertRegex(j["id"], r"^[0-9a-f]{16}$")
        self.assertIsNotNone(S._parse_time(j["started_at"]))
        self.assertEqual(j["target_email"], B)
        self.assertEqual(j["target_files"], b_files)
        self.assertEqual(j["before_state"], "ok")
        self.assertEqual(sorted(j["before"]), sorted([LEGACY, SCOPE]))
        self.assertEqual(j["before"][SCOPE], "c-scope")
        self.assertEqual(self.rt_of(j["before"]), "rt-" + C)
        self.assertEqual(self.acct(2)["files"], j["before"])
        self.assertEqual(self.acct(0), a_before)
        self.assertEqual(self.acct(1), {**b_before, "auto_recheck": True})
        self.assertNotIn("last_switch_at", self.pool())
        self.assertNotIn("last_txn", self.pool())

        # 阻断后续轮次：故障未消除前再跑自动切换，直接抛 Unrecovered、不覆盖原记录、不切下一个候选 A
        j_bytes, pool_raw = self.journal_bytes(), self.pool_bytes()
        cfg, _ = S.load_config()
        self.clear_calls()
        with mock.patch.object(S, "_run_ops", side_effect=OSError(28, "No space left on device")):
            with self.assertRaises(S.Unrecovered):
                S.auto_cycle(cfg)
        self.assertEqual(self.journal_bytes(), j_bytes)
        self.assertEqual(self.pool_bytes(), pool_raw)
        self.assertEqual(self.live_files(), stuck_live)
        self.assertEqual(self.agy_calls(), [], "卡住的那几轮不查额度、不验证任何号")
        self.assertNotIn("last_switch_at", self.pool())

        # 故障排除后，人运行 `agyswap recover`：自动的办法这回能了结，现场逐字节回到切换前的 C，记录清掉
        r = self.run_swap("recover")
        self.assertIn("已恢复", r.stdout)
        self.assertEqual(self.live_files(), j["before"])
        self.assertFalse(self.journal_exists())
        self.assertNotIn("last_switch_at", self.pool())

        self.assertEqual(self.pool_bytes(), pool_raw)

        # 了结之后自动切换恢复正常：B 被照实拒掉（标成失效），改切到 A
        msg = S.auto_cycle(cfg)
        self.assertIn("已切换", msg)
        self.assertEqual(self.live_email(), A)
        self.assertTrue(self.acct(1).get("broken"), "B 的登录失效这回要记进池")
        self.assertIn("last_switch_at", self.pool())
        self.assertFalse(self.journal_exists())

    def test_06b_do_switch_refuses_to_overwrite_existing_journal(self):
        """已有未了结切换记录时调用 do_switch：直接抛 Unrecovered，不覆盖原记录、不动现场。"""
        self.make_journal_b_to_a()
        j_before = self.read_bytes(S.journal_path())
        live_before = dict(self.live_files())
        pool_raw = self.pool_bytes()
        pool = self.pool()
        self.clear_calls()
        with self.assertRaises(S.Unrecovered):
            S.do_switch(pool, 1, S.snapshot().files, say=lambda _m: None)
        self.assertEqual(self.read_bytes(S.journal_path()), j_before)
        self.assertEqual(self.live_files(), live_before)
        self.assertEqual(self.pool_bytes(), pool_raw)
        self.assertEqual(self.agy_calls(), [], "有没了结的切换时，连切走前的额度复查都不该做")

    def test_06c_interrupt_diagnostics_cover_journal_rollback_and_rejection_save(self):
        """三个提交前中断点各有说明；CLI 保留 Ctrl-C 退出码。"""
        self.seed()
        self.set_behavior({"refresh_on_usage": False, "per_email": {
            A: {"status_stderr": "temporary network error", "status_exit_code": 1}}})
        before = self.live_files()
        target = self.acct(0)
        write_journal, save_pool = S.write_journal, S.save_pool
        for phase, keyword in (("journal", "切换被打断，登录没有变"),
                               ("rollback", "撤回又被打断"),
                               ("reject_save", "正要把这次的结果记进账号池时被打断")):
            with self.subTest(phase=phase):
                hits = []

                def interrupt_journal(j):
                    write_journal(j)
                    if (phase == "journal" and j["step"] == 0) or (phase == "rollback" and j.get("undone")):
                        hits.append((j["step"], j.get("undone")))
                        raise KeyboardInterrupt

                def interrupt_save(pool):
                    a = pool["accounts"][0]
                    if phase == "reject_save" and a.get("last_kind") == "other":
                        hits.append((a.get("live_rejects"), self.journal_exists()))
                        raise KeyboardInterrupt
                    save_pool(pool)

                self.clear_calls()
                with mock.patch.object(S, "write_journal", interrupt_journal), \
                        mock.patch.object(S, "save_pool", interrupt_save):
                    rc, out, err = self.call("use", "1")

                self.assertEqual(hits, {"journal": [(0, None)], "rollback": [(1, [LEGACY])],
                                        "reject_save": [(1, False)]}[phase])
                self.assertEqual(rc, 130)
                self.assertIn(keyword, out)
                self.assertIn("已中断", err)
                self.assertNotIn("Traceback", err)
                self.assertEqual(self.acct(0), {**target, "auto_recheck": True}, "未提交，不记目标的结果")
                self.assertNotIn("last_txn", self.pool())
                wanted_calls = [["usage", "--json"]]
                if phase != "journal":
                    wanted_calls.append(["login", "--status"])
                self.assertEqual(self.home_calls(), wanted_calls)
                self.assertEqual(self.iso_calls(), [])
                if phase == "rollback":
                    self.assertIn("切换记录留在", out)
                    self.assertEqual(self.read_journal()["undone"], [LEGACY])
                    self.assertEqual(self.live_files(), target["files"])
                    self.run_swap("recover")
                self.assertEqual(self.live_files(), before)
                self.assertFalse(self.journal_exists())
                self.assertEqual(self.acct(0), {**target, "auto_recheck": True})
                self.assertEqual(self.acct(1)["files"], before)

    def test_06d_error_after_verified_target_does_not_claim_foreign_scope_as_seen(self):
        self.seed()
        self.set_behavior({"refresh_on_usage": False})
        self.put(SCOPE, "b-scope")
        pool = self.pool()
        pool["accounts"][0]["files"][SCOPE] = "a-scope"
        pool["accounts"][1]["files"][SCOPE] = "b-scope"
        self.write_pool(pool)
        target = self.acct(0)
        before = self.live_files()
        save_pool = S.save_pool
        hits = []

        def fail_commit(pool):
            if pool.get("last_txn"):
                hits.append(self.read_journal()["step"])
                self.put(SCOPE, "outside-after-verification")
                raise OSError(28, "No space left on device")
            save_pool(pool)

        self.clear_calls()
        with mock.patch.object(S, "save_pool", fail_commit):
            rc, out, err = self.call("use", "1")

        self.assertEqual(hits, [2])
        self.assertEqual(rc, 1)
        self.assertIn("分不清", err)
        self.assertIn(SCOPE, err)
        self.assertNotIn("已切换", out)
        self.assertEqual(self.live_files(), {**target["files"], SCOPE: "outside-after-verification"})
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

    def test_06e_interrupted_unchecked_target_usage_can_update_seen(self):
        self.seed()
        self.set_behavior({"refresh_on_usage": False})
        self.put(SCOPE, "b-scope")
        before = self.live_files()
        pool = self.pool()
        pool["accounts"][0]["files"][SCOPE] = "a-scope"
        pool["accounts"][1]["files"][SCOPE] = "b-scope"
        self.write_pool(pool)
        target = self.acct(0)
        query_usage = S.query_usage
        hits = []
        injected = SystemExit(41)

        def interrupt_after_target_usage(h=None):
            if h is None and self.live_email() == A:
                self.set_behavior({"refresh_on_usage": False, "write_scope_on_usage": "agy-target-scope"})
                q = query_usage(h)
                hits.append((bool(q.usage), self.read(SCOPE), self.read_journal()["step"]))
                raise injected
            return query_usage(h)

        self.clear_calls()
        pool = S.load_pool()
        notes = []
        with S.pool_lock(), mock.patch.object(S, "query_usage", interrupt_after_target_usage):
            with self.assertRaises(SystemExit) as stopped:
                S.do_switch(pool, 0, before, say=notes.append)

        self.assertEqual(hits, [(True, "agy-target-scope", 2)])
        self.assertIs(stopped.exception, injected)
        self.assertIn("切换被打断", "；".join(notes))
        self.assertIn("已恢复", "；".join(notes))
        self.assertEqual(self.live_files(), before)
        self.assertEqual(self.acct(0), {**target, "auto_recheck": True})
        self.assertEqual(self.acct(1)["files"], before)
        self.assertFalse(self.journal_exists())
        self.assertNotIn("last_txn", self.pool())
        self.assertEqual(self.home_calls(), [["usage", "--json"], ["login", "--status"], ["usage", "--json"]])
        self.assertEqual(self.iso_calls(), [])


# ======================================================================== 7. 提交原子性与无 Traceback

class Issue07AtomicCommitAndNoTracebackTest(Review2Base):
    """第 7 条：last_switch_at 与目标额度同一次存盘；最后一次存盘失败恢复到切换前；OSError 不漏 Traceback。"""

    def test_07a_last_switch_at_and_target_usage_in_same_save_pool(self):
        """切换记账时 last_switch_at 与目标最新额度必须在同一次 save_pool 里一起落盘。"""
        self.seed()
        self.set_quota(**{A: {"gemini-weekly": 0.66}})
        real_save = S.save_pool
        snapshots = []

        def spy_save(pool):
            snapshots.append({
                "has_last_switch_at": "last_switch_at" in pool,
                "has_last_txn": bool(pool.get("last_txn")),
                "last_txn": pool.get("last_txn"),
                # 这一刻磁盘上切换记录的编号（还没写记录就是 None）
                "journal_id": self.read_journal()["id"] if self.journal_exists() else None,
                "live_email": self.live_email(),
                "a_weekly": pool["accounts"][0].get("usage", {}).get("buckets", {}).get("gemini-weekly", {}).get("remaining"),
                "a_access": json.loads(pool["accounts"][0]["files"][LEGACY])["token"]["access_token"],
            })
            return real_save(pool)

        with mock.patch.object(S, "save_pool", spy_save):
            rc, _out, err = self.call("use", "1")

        self.assertEqual(rc, 0, err)
        self.assertEqual(len(snapshots), 2, "切换全程只应存盘两次：安置旧号一次，目标记账+last_switch_at+last_txn 一次")
        self.assertFalse(snapshots[0]["has_last_switch_at"])
        self.assertFalse(snapshots[0]["has_last_txn"])
        self.assertIsNone(snapshots[0]["journal_id"], "安置旧号的那次存池在写切换记录之前")
        self.assertEqual(snapshots[0]["live_email"], B)
        self.assertTrue(snapshots[1]["has_last_switch_at"])
        self.assertTrue(snapshots[1]["has_last_txn"])
        self.assertTrue(snapshots[1]["journal_id"], "记账落盘的那一刻切换记录必须还在")
        self.assertEqual(snapshots[1]["last_txn"], snapshots[1]["journal_id"], "池里记的 last_txn 必须就是这次切换记录的编号")
        self.assertEqual(snapshots[1]["live_email"], A, "记账的时候目标已经放进现场")
        self.assertAlmostEqual(snapshots[1]["a_weekly"], 0.66)
        self.assertEqual(snapshots[1]["a_access"], "ok+r+r")
        self.assertIn("last_switch_at", self.pool())
        self.assertEqual(self.pool().get("last_txn"), snapshots[1]["journal_id"])
        self.assertFalse(self.journal_exists(), "提交之后记录要清掉")
        self.assertEqual(self.live_files(), self.acct(0)["files"], "池里收的就是验证后现场的那一份")

    def test_07b_final_save_pool_failure_rolls_back_in_use_and_auto(self):
        """记账落盘时，新的池文件已经写好临时文件、但换上去（os.replace）那一步失败 —— 磁盘上的池没记上这次切换：
        use 和 auto --once 都要撤回到切换前、照实报错（退出码 1）、无 Traceback、不留 last_switch_at / last_txn。
        （故障打在真的 save_pool 里面，不是把 save_pool 整个换成抛异常。）"""
        self.seed()
        a_record = dict(self.acct(0))
        real_replace = os.replace
        b_record = self.acct(1)
        hits = []

        def replace_fails_for_commit(src, dst):
            if dst == S.pool_path():
                with open(src, "rb") as f:
                    attempted = json.load(f)
                if "last_txn" in attempted:
                    j = self.read_journal()
                    self.assertEqual(attempted["last_txn"], j["id"])
                    self.assertIs(j["verifying"], True)
                    self.assertEqual(attempted["accounts"][0]["files"], self.live_files())
                    self.assertNotIn("auto_recheck", attempted["accounts"][0])
                    hits.append(j)
                    raise OSError(28, "No space left on device")
            return real_replace(src, dst)

        def check_undone(rc, out, err, target_before):
            self.assertEqual(rc, 1)
            self.assertNotIn("已切换", out + err)
            self.assertNotIn("Traceback", err)
            self.assertIn("已恢复到切换前的 " + B, err)
            self.assertEqual(self.live_email(), B)
            self.assertEqual(self.live_files(), self.acct(1)["files"],
                             "撤回后现场就是切换前那一份（切走前刚验证并存进池的），文件一个不多")
            self.assertNotIn("last_switch_at", self.pool())
            self.assertNotIn("last_txn", self.pool())
            self.assertFalse(self.journal_exists())
            self.assertEqual(self.emails(), [A, B])
            self.assertEqual(self.live_files(), hits[-1]["before"])
            self.assertEqual(self.rt_of(self.acct(1)["files"]), self.rt_of(b_record["files"]))
            self.assertEqual(hits[-1]["target_files"], target_before["files"])
            self.assertEqual(self.acct(0), {**target_before, "auto_recheck": True},
                             "没提交：目标保留入场记录，只多重查记号")
            self.assertEqual(self.leftovers(".agyswap-"), [], "没换上去的临时文件要清掉")

        # 1. 手动 use
        self.clear_calls()
        with mock.patch.object(S.os, "replace", replace_fails_for_commit):
            rc, out, err = self.call("use", "1")
        self.assertEqual(len(hits), 1, "必须确实打在提交那一次的 os.replace 上")
        check_undone(rc, out, err, a_record)
        self.assertEqual(self.home_calls(), [["usage", "--json"], ["login", "--status"], ["usage", "--json"]])
        self.assertEqual(self.iso_calls(), [])

        # 2. 自动切换 auto --once
        self.set_quota(**{B: {"gemini-5h": 0}, A: {"gemini-weekly": 0.8}})
        self.clear_calls()
        real_switch = S.do_switch
        incoming = []

        def observe_switch(pool, idx, before, **kw):
            entry_record = self.acct(0)
            self.assertEqual(idx, 0)
            self.assertEqual(pool["accounts"][idx], entry_record)
            incoming.append(entry_record)
            return real_switch(pool, idx, before, **kw)

        with mock.patch.object(S.os, "replace", replace_fails_for_commit), \
                mock.patch.object(S, "do_switch", observe_switch):
            rc, out, err = self.call("auto", "--once")
        self.assertEqual(len(hits), 2)
        refreshed, = incoming
        self.assertNotIn("auto_recheck", refreshed)
        self.assertEqual(refreshed["usage"]["buckets"]["gemini-weekly"]["remaining"], 0.8)
        self.assertEqual(set(refreshed["files"]), {LEGACY})
        token = json.loads(refreshed["files"][LEGACY])["token"]
        old_token = json.loads(a_record["files"][LEGACY])["token"]
        self.assertEqual(token["access_token"], old_token["access_token"] + "+r")
        self.assertEqual(token["refresh_token"], old_token["refresh_token"])
        self.assertEqual(self.iso_calls(), [["usage", "--json"]])
        self.assertEqual(self.home_calls(), [["usage", "--json"], ["usage", "--json"],
                                             ["login", "--status"], ["usage", "--json"]])
        check_undone(rc, out, err, refreshed)

    def test_07c_oserror_in_subprocess_never_leaks_python_traceback(self):
        """真实子进程遇到 OSError（目标写盘路径冲突、父目录只读）无 Traceback；
        清切换记录失败时切换已提交，返回 0、提示下次运行会清，并核对现场/池/记录与下次 list。"""
        self.seed()
        # 1. 把 config.json 和 paused 换成非空目录，让 os.replace 触发真实 IsADirectoryError (OSError)
        for target_path, cmd in (
            (S.config_path(), ("config", "threshold", "10")),
            (S.pause_path(), ("pause", "5")),
        ):
            with self.subTest(cmd=cmd):
                if os.path.exists(target_path):
                    os.unlink(target_path)
                os.mkdir(target_path)
                with open(os.path.join(target_path, "keep"), "w", encoding="utf-8") as f:
                    f.write("x")
                r = self.run_swap(*cmd, ok=False)
                self.assertEqual(r.returncode, 1, r.stderr)
                self.assertNotIn("Traceback", r.stderr, f"{cmd} 的 OSError 不应泄露 Traceback")
                self.assertTrue(r.stderr.startswith("agyswap："), f"{cmd} 应输出可读错误：{r.stderr!r}")
                self.assertEqual(os.listdir(target_path), ["keep"], "失败时不能动原来挡在那里的东西")
                os.unlink(os.path.join(target_path, "keep"))
                os.rmdir(target_path)

        # 2. 把 AGYSWAP_DIR 放到只读父目录下，让 os.makedirs 触发真实 PermissionError (OSError)
        ro_parent = os.path.join(self.home, "ro_parent")
        os.mkdir(ro_parent, 0o500)
        self.addCleanup(os.chmod, ro_parent, 0o700)
        ro_env = dict(self.env, AGYSWAP_DIR=os.path.join(ro_parent, "agyswap"))
        for cmd in (("save",), ("use", "1")):
            with self.subTest(ro_cmd=cmd):
                r = subprocess.run([sys.executable, AGYSWAP, *cmd], env=ro_env,
                                   capture_output=True, text=True, timeout=60)
                self.assertEqual(r.returncode, 1, r.stderr)
                self.assertNotIn("Traceback", r.stderr)
                self.assertTrue(r.stderr.startswith("agyswap："), r.stderr)
                self.assertEqual(self.live_email(), B, "池目录都建不了的时候不能动现场")

        # 3. 清除切换记录时抛 OSError：0.5 规矩下此时已提交，退出码为 0、不撤回、提示下次运行会清
        with mock.patch.object(S, "clear_journal", side_effect=OSError(5, "Input/output error")):
            rc, out, err = self.call("use", "1")
        self.assertEqual(rc, 0, f"已提交后清记录失败不应算切换失败：err={err}")
        self.assertNotIn("Traceback", err)
        self.assertIn("已切换到", out)
        self.assertIn("下次运行会清", out)
        self.assertNotIn("已恢复", out + err)
        # 按 第三轮审查 核对全部四项：现场、池、记录、下一次运行
        self.assertEqual(self.live_email(), A)
        self.assertTrue(self.journal_exists())
        j = self.read_journal()
        pool = self.pool()
        self.assertEqual(j["target_email"], A)
        self.assertEqual(pool.get("last_txn"), j["id"])
        self.assertIn("last_switch_at", pool)
        self.assertEqual(self.live_files(), pool["accounts"][0]["files"], "现场就是目标 A 验证后收进池的那一份，文件一个不多")
        self.assertTrue(S.same_login(self.live_files(), j["target_files"]))
        self.assertTrue(pool["accounts"][0]["check_ok"])
        switched_at = pool["last_switch_at"]

        r_next = self.run_swap("list", "--json")
        data = json.loads(r_next.stdout)
        self.assertTrue(any("已经做完" in w for w in data["warnings"]), data["warnings"])
        self.assertFalse(any("不算数" in w for w in data["warnings"]), data["warnings"])
        self.assertEqual(data["active"], A, "下一次运行看到的当前号就是已经提交的目标")
        self.assertFalse(self.journal_exists())
        self.assertEqual(self.live_email(), A)
        self.assertEqual(self.pool().get("last_txn"), j["id"])
        self.assertEqual(self.pool().get("last_switch_at"), switched_at, "补清记录不能改动已经记好的换号时间")

    def test_07d_failure_or_hard_exit_after_pool_replace_commits_switch(self):
        """第三轮审查：os.replace 已经把记了账的池文件换上去之后，才硬退出 / 同步目录报 OSError / 被 Ctrl-C 打断：
        提交了没有以磁盘上的账号池为准 —— 切换算数不撤回，池里有 last_txn 和 last_switch_at，照实说「已切换到…」
        （出错 → 退出码 1；被打断 → 中断原样往外抛，退出码 130），下次运行只清记录并说「已经做完」。"""
        # 真子进程：只在账号池的 replace 成功，且磁盘 last_txn 等于当前记录编号时硬退出。
        self.seed()
        self.clear_calls()
        child = """
import json, os
import agyswap as swap

replace = os.replace
def exit_after_commit(src, dst):
    replace(src, dst)
    if dst != swap.pool_path() or not os.path.exists(swap.journal_path()):
        return
    with open(dst, encoding="utf-8") as f:
        txn = json.load(f).get("last_txn")
    with open(swap.journal_path(), encoding="utf-8") as f:
        journal_id = json.load(f)["id"]
    if txn == journal_id:
        os._exit(77)
os.replace = exit_after_commit
raise SystemExit(swap.main(["use", "1"]))
"""
        p = subprocess.run([sys.executable, "-c", child], cwd=ROOT, env=self.env,
                           capture_output=True, text=True, timeout=120)
        self.assertEqual(p.returncode, 77, f"子进程应在提交点 os.replace 后硬退出：stderr={p.stderr}")

        self.assertEqual(self.home_calls(), [["usage", "--json"], ["login", "--status"], ["usage", "--json"]])

        def check_committed_then_next_run():
            """现场是目标、池里记着这次切换的编号、记录还在；下一次运行只清记录，不撤回。"""
            self.assertEqual(self.live_email(), A, "已落盘提交的切换绝不能撤回")
            self.assertTrue(self.journal_exists())
            j = self.read_journal()
            pool = self.pool()
            self.assertEqual(j["target_email"], A)
            self.assertEqual(pool.get("last_txn"), j["id"])
            self.assertIn("last_switch_at", pool)
            self.assertEqual(self.live_files(), pool["accounts"][0]["files"], "现场就是目标验证后收进池的那一份")
            self.assertTrue(pool["accounts"][0]["check_ok"])
            self.assertEqual(self.leftovers(".agyswap-"), [])

            r = self.run_swap("list")
            self.assertIn("已经做完", r.stdout)
            self.assertNotIn("不算数", r.stdout)
            self.assertNotIn("已恢复", r.stdout)
            self.assertFalse(self.journal_exists())
            self.assertEqual(self.live_email(), A)
            self.assertEqual(self.pool().get("last_txn"), j["id"])

        check_committed_then_next_run()

        # 2 / 3. os.replace 已成功之后，同步目录时抛 OSError / 被 Ctrl-C 打断
        real_fsync_dir = S._fsync_dir
        for exc, want_rc, said_on in ((OSError(5, "Input/output error"), 1, "err"), (KeyboardInterrupt(), 130, "out")):
            with self.subTest(after_replace=type(exc).__name__):
                self.run_swap("use", "2")
                self.assertEqual(self.live_email(), B)
                prev_txn = self.pool().get("last_txn")
                tripped = {"hit": False}

                def fail_after_commit_replace(d, exc=exc, prev_txn=prev_txn, tripped=tripped):
                    if d == S.data_dir() and not tripped["hit"]:
                        disk_txn = self.pool().get("last_txn")
                        if disk_txn and disk_txn != prev_txn:  # 磁盘上的池已经记上了这次切换
                            tripped["hit"] = True
                            raise exc
                    return real_fsync_dir(d)

                with mock.patch.object(S, "_fsync_dir", fail_after_commit_replace):
                    rc, out, err = self.call("use", "1")

                self.assertTrue(tripped["hit"], "必须确实命中 os.replace 之后的 _fsync_dir 注入点")
                self.assertEqual(rc, want_rc)
                self.assertNotIn("Traceback", err)
                said = err if said_on == "err" else out
                self.assertIn("已切换到", said)
                self.assertIn("下次运行会清", said)
                self.assertIn("出错" if want_rc == 1 else "被打断", said)
                self.assertNotIn("已恢复", out + err)
                check_committed_then_next_run()

    def test_07e_pool_unreadable_after_failed_commit_is_left_for_a_person(self):
        """记账落盘时出了错，回头重读账号池又读不了（文件被写坏了）：没法知道这次切换记上账没有。
        这时既不能当成「没提交」去撤回，也不能当成「提交了」报喜：登录文件不再动、切换记录留着、
        照实报错（退出码 1）并指给人 recover；之后会改动的命令也都停在这里，不动现场。"""
        self.seed()
        real_write = S.atomic_write
        hits = {"n": 0}

        def garble_pool_on_commit(path, data):
            raw = data if isinstance(data, bytes) else data.encode("utf-8")
            if path == S.pool_path() and b'"last_txn"' in raw:
                hits["n"] += 1
                real_write(path, b"{half written")  # 换上去的是半截内容
                raise OSError(5, "Input/output error")
            return real_write(path, data)

        with mock.patch.object(S, "atomic_write", garble_pool_on_commit):
            rc, out, err = self.call("use", "1")

        self.assertEqual(hits["n"], 1)
        self.assertEqual(rc, 1)
        self.assertNotIn("Traceback", err)
        self.assertNotIn("已切换到", out + err, "记没记上账都不知道，不能说已切换")
        self.assertNotIn("已恢复", out + err, "也不能当成没提交去撤回")
        self.assertIn("agyswap recover", err)
        live_raw = dict(self.live_files())
        self.assertEqual(sorted(live_raw), [LEGACY])
        self.assertEqual(self.rt_of(live_raw), "rt-" + A, "登录文件停在出事那一刻的样子（目标 A），没有再动")
        self.assertTrue(self.journal_exists())
        j_raw = self.journal_bytes()
        self.assertEqual(self.read_journal()["target_email"], A)
        self.assertEqual(self.pool_bytes(), b"{half written")

        for cmd in (("list",), ("use", "2"), ("auto", "--once")):
            with self.subTest(next_cmd=cmd):
                r = self.run_swap(*cmd, ok=False)
                self.assertEqual(r.returncode, 1)
                self.assertNotIn("Traceback", r.stderr)
                self.assertEqual(self.live_files(), live_raw, f"{cmd}：池读不了的时候不能去动登录文件")
                self.assertEqual(self.journal_bytes(), j_raw)
                self.assertEqual(self.pool_bytes(), b"{half written")

    def test_07f_unexpected_exception_is_reported_plainly_unless_debug(self):
        """入口兜底（PLAN 五）：没料到的异常（不是 SwapError、也不是 OSError）也说人话、退出码 1、不甩调用栈；
        只有设了 AGYSWAP_DEBUG=1 才把异常原样抛出来。"""
        self.seed()
        pool_raw = self.pool_bytes()
        live_raw = dict(self.live_files())

        with mock.patch.object(S, "load_pool", side_effect=RuntimeError("boom-42")):
            rc, out, err = self.call("list")
        self.assertEqual(rc, 1)
        self.assertNotIn("Traceback", err)
        self.assertTrue(err.startswith("agyswap："), err)
        self.assertIn("boom-42", err, "要把出的是什么错说出来")
        self.assertEqual(out, "")
        self.assertEqual(self.pool_bytes(), pool_raw)
        self.assertEqual(self.live_files(), live_raw)

        with mock.patch.dict(os.environ, {"AGYSWAP_DEBUG": "1"}), \
                mock.patch.object(S, "load_pool", side_effect=RuntimeError("boom-42")):
            with self.assertRaises(RuntimeError):
                self.call("list")


# ======================================================================== 8. 切换记录结构校验

class Issue08CorruptJournalTest(Review2Base):
    """第 8 条：切换记录结构不合格时不动任何文件、保留记录、非 0 退出。"""

    def test_08a_invalid_journal_structures_refuse_and_never_touch_live(self):
        """基于合格 v2 底座逐项破坏各字段（避免被 v!=2 短路）：均拒绝恢复且不改现场、保留原字节。"""
        self.seed()
        valid_a = dict(self.acct(0)["files"])
        valid_b = dict(self.acct(1)["files"])
        live_raw = self.read(LEGACY)
        live_files = dict(self.live_files())
        pool_raw = self.pool_bytes()

        def v2(**over):
            j = S.new_journal(valid_b, A, valid_a)
            for k, v in over.items():
                if v is _UNSET:
                    j.pop(k, None)
                else:
                    j[k] = v
            return json.dumps(j)

        cases = [
            ("top_level_list", json.dumps([])),
            ("top_level_string", json.dumps("oops")),
            ("truncated_json", '{"v": 2, "target_email": "a@x.com"'),
            ("not_utf8_bytes", b"\xff\xfe\x80 not text"),
            ("empty_file", ""),
            ("missing_version", v2(v=_UNSET)),
            ("bool_version", v2(v=True)),
            ("older_version", v2(v=1)),
            ("newer_version", v2(v=3)),
            ("string_version", v2(v="2")),
            ("old_04_with_undo", v2(v=_UNSET, id=_UNSET, before_state=_UNSET, undo=True)),
            ("missing_id", v2(id=_UNSET)),
            ("empty_id", v2(id="")),
            ("id_not_string", v2(id=12345)),
            ("missing_started_at", v2(started_at=_UNSET)),
            ("started_at_not_string", v2(started_at=1766000000)),
            ("missing_target_email", v2(target_email=_UNSET)),
            ("target_email_not_string", v2(target_email=12345)),
            ("missing_before", v2(before=_UNSET)),
            ("missing_target_files", v2(target_files=_UNSET)),
            ("missing_before_state", v2(before_state=_UNSET)),
            ("mismatched_before_state", v2(before_state="none")),
            ("made_up_before_state", v2(before_state="fine")),
            ("before_value_null", v2(before={LEGACY: None})),
            ("target_value_null", v2(target_files={LEGACY: None})),
            ("before_value_int", v2(before={LEGACY: 123})),
            ("before_invalid_b64", v2(before={LEGACY: {"b64": "!!!not-base64!!!"}})),
            ("before_oversized", v2(before={LEGACY: valid_b[LEGACY] + " " * S.MAX_AUTH_FILE})),
            ("target_oversized", v2(target_files={LEGACY: valid_a[LEGACY] + " " * S.MAX_AUTH_FILE})),
            ("before_unknown_path", v2(before={"../../.ssh/authorized_keys": "evil"}, before_state="none")),
            ("target_unknown_path", v2(
                target_files={LEGACY: valid_a[LEGACY], ".gemini/antigravity-cli/settings.json": "{}"},
            )),
            ("target_empty_none", v2(target_files={})),
            ("target_unparseable_unknown", v2(target_files={LEGACY: "{not-a-token"})),
            ("target_mixed_two_accounts", v2(
                target_files={LEGACY: valid_a[LEGACY], UNIFIED: json.dumps(cred(C, unified=True))},
            )),
            ("target_email_mismatch", v2(target_email=C)),
            ("step_bool", v2(step=True)),
            ("step_float", v2(step=1.0)),
            ("step_string", v2(step="1")),
            ("step_negative", v2(step=-1)),
            ("step_past_one_file_plan", v2(step=2)),
            ("undone_not_list", v2(undone=LEGACY)),
            ("undone_duplicate", v2(undone=[LEGACY, LEGACY])),
            ("undone_unknown_path", v2(undone=["not-a-login-file"])),
        ]

        def check_refused(name, raw, r):
            self.assertEqual(r.returncode, 1, f"{name}：{r.stderr}")
            self.assertNotIn("Traceback", r.stderr)
            # 必须是校验把它拒掉、指给人 recover，而不是程序在半路被它绊倒（那样只是碰巧没动文件）
            self.assertIn("agyswap recover", r.stderr, f"{name} 要明确拒绝并提示用 recover 处理")
            self.assertNotIn("意外错误", r.stderr, f"{name} 不能是靠意外崩溃才没往下走")
            self.assertEqual(self.read(LEGACY), live_raw, f"{name} 不得改写现场登录文件")
            self.assertEqual(self.live_files(), live_files, f"{name} 不得增删现场任何登录文件")
            self.assertTrue(self.journal_exists(), f"{name} 必须保留切换记录")
            self.assertEqual(self.read_bytes(S.journal_path()), raw if isinstance(raw, bytes) else raw.encode("utf-8"))
            self.assertEqual(self.pool_bytes(), pool_raw, f"{name} 不得改动账号池")
            self.assertFalse(os.path.exists(os.path.join(self.home, ".ssh")))
            self.assertEqual(self.agy_calls(), [], f"{name}：记录没了结之前不该去调 agy")

        self.clear_calls()
        for name, raw in cases:
            with self.subTest(case=name):
                self.write_raw_journal(raw)
                check_refused(name, raw, self.run_swap("list", ok=False))

        # 代表性损坏记录（基于 v2 只坏 before 内容）在 use 与 auto --once 下同样拒绝且不动现场
        raw = v2(before={LEGACY: None})
        self.write_raw_journal(raw)
        for cmd in (("use", "1"), ("auto", "--once")):
            with self.subTest(cmd=cmd):
                check_refused(" ".join(cmd), raw, self.run_swap(*cmd, ok=False))

    def test_08b_handwritten_v2_journal_in_plan_format_is_accepted_and_settled(self):
        """对照组：照 PLAN-0.5 的格式一个字段一个字段手写的合格 v2 记录（不借 new_journal），必须被认、被了结。
        没有这一条，「不管什么记录一律拒绝」也能让 08a 全过。
        顺带核对：切换前可以是「没登录」（before 为空、before_state=none），这也是合法的起点。"""
        self.seed()
        self.set_behavior({"refresh_on_usage": False})  # 了结之后 list 还会查一次当前号，别让假 agy 刷新令牌，方便逐字节比
        valid_a = dict(self.acct(0)["files"])
        valid_b = dict(self.acct(1)["files"])

        def handwritten(**over):
            j = {"v": 2, "id": "0123456789abcdef", "started_at": "2026-12-19T04:00:00+00:00",
                 "before": valid_b, "before_state": "ok", "target_email": A, "target_files": valid_a}
            j.update(over)
            return json.dumps(j)

        # 1. 现场和切换前一个字节不差：清记录，退出码 0
        self.write_raw_journal(handwritten())
        r = self.run_swap("list")
        self.assertIn("不算数", r.stdout)
        self.assertFalse(self.journal_exists())
        self.assertEqual(self.live_files(), valid_b)

        # 2. 现场是目标：没提交 → 撤回到切换前，一个字节不差
        self.write_raw_journal(handwritten())
        S.apply_exact(self.home, valid_a)
        r = self.run_swap("list")
        self.assertIn("不算数", r.stdout)
        self.assertIn("已恢复", r.stdout)
        self.assertEqual(self.live_files(), valid_b)
        self.assertFalse(self.journal_exists())

        # 3. 切换前是没登录：现场是目标 → 撤回成没登录（目标的令牌拿走）
        self.write_raw_journal(handwritten(before={}, before_state="none"))
        S.apply_exact(self.home, valid_a)
        r = self.run_swap("list")
        self.assertIn("不算数", r.stdout)
        self.assertEqual(self.live_files(), {})
        self.assertFalse(self.journal_exists())
        self.assertNotIn("last_switch_at", self.pool())
        self.assertNotIn("last_txn", self.pool())

        # 4. 池里记着的 last_txn 正好是这份记录的编号：已经提交 → 不撤回，只清记录
        S.apply_exact(self.home, valid_a)
        pool = self.pool()
        pool["last_txn"] = "0123456789abcdef"
        self.write_pool(pool)
        self.write_raw_journal(handwritten())
        r = self.run_swap("list")
        self.assertIn("已经做完", r.stdout)
        self.assertNotIn("不算数", r.stdout)
        self.assertEqual(self.live_files(), valid_a, "已提交的切换不能撤")
        self.assertFalse(self.journal_exists())

    def test_08c_b64_token_is_normalized_before_identity_and_byte_comparison(self):
        self.seed()
        before, target = self.acct(1)["files"], self.acct(0)["files"]

        def to_b64(value):
            return {"b64": base64.b64encode(value.encode("utf-8")).decode("ascii")}

        j = S.new_journal(before, A, target)
        j.update(before={LEGACY: to_b64(before[LEGACY])},
                 target_files={LEGACY: to_b64(target[LEGACY])}, step=1)
        self.write_raw_journal(json.dumps(j))
        S.apply_exact(self.home, target)
        self.clear_calls()
        pool_raw = self.pool_bytes()

        r = self.run_swap("recover")

        self.assertIn("已恢复", r.stdout)
        self.assertEqual(self.live_files(), before)
        self.assertFalse(self.journal_exists())
        self.assertEqual(self.pool_bytes(), pool_raw)
        self.assertEqual(self.agy_calls(), [])

    # （当初标过 expectedFailure：显式 null 被 load_journal 当成缺键，反而触发了撤回。代码改对之后去掉了，现在是回归测试。）
    def test_08d_explicit_null_step_is_not_the_same_as_missing_step(self):
        self.make_journal_b_to_a(step=None)
        live, pool_raw, j_raw = self.live_files(), self.pool_bytes(), self.journal_bytes()
        self.clear_calls()

        r = self.run_raw("recover")

        self.assertEqual(self.live_files(), live)
        self.assertEqual(self.pool_bytes(), pool_raw)
        self.assertEqual(self.agy_calls(), [])
        self.assertEqual(r.returncode, 1, (r.stdout, r.stderr))
        self.assertIn("内容不合格", r.stderr)
        self.assertEqual(self.journal_bytes(), j_raw)

    def test_08e_bad_journal_hint_sanitizes_email_and_labels_unconvertible_time(self):
        self.seed()
        secret = "ya29.synthetic-fixture-only"
        j = {"target_email": "demo\x1b[31m\x00test "+secret,
             "started_at": "9999-12-31T23:59:59+00:00"}
        self.write_raw_journal(json.dumps(j))
        live, pool_raw, j_raw = self.live_files(), self.pool_bytes(), self.journal_bytes()
        self.clear_calls()

        r = self.run_swap("recover", ok=False)

        self.assertEqual(r.returncode, 1)
        self.assertIn("内容不合格", r.stderr)
        self.assertIn("[已隐藏]", r.stderr)
        self.assertNotIn(secret, r.stderr)
        self.assertNotIn("\x1b", r.stderr)
        self.assertNotIn("\x00", r.stderr)
        self.assertIn("9999-12-31T23:59:59+00:00", r.stderr)
        self.assertIn("换算不了北京时间", r.stderr)
        self.assertNotIn("开始于北京时间", r.stderr)
        self.assertEqual(self.live_files(), live)
        self.assertEqual(self.pool_bytes(), pool_raw)
        self.assertEqual(self.journal_bytes(), j_raw)
        self.assertEqual(self.agy_calls(), [])


# ======================================================================== 9. 不写池与 save 同次登录验证

class Issue09ReadonlyAndSaveVerifyTest(Review2Base):
    """第 9 条：use 当前号、list --cached 不写池；save 同次登录先验证，被拒不动池里那份。"""

    def test_09a_list_cached_never_writes_pool_with_newer_bad_live(self):
        """现场同次登录过期时间更晚且已失效（BAD），list --cached 池文件逐字节不变，不调 agy。"""
        self.seed()
        pool_before = self.read_bytes(self.pool_path)
        later = (S.now_utc() + datetime.timedelta(hours=3)).isoformat()
        self.set_live(cred(B, access="BAD", expiry=later))
        self.clear_calls()

        self.run_swap("list", "--cached")

        self.assertEqual(self.read_bytes(self.pool_path), pool_before)
        self.assertTrue(self.acct(1)["check_ok"])
        self.assertNotEqual(self.pooled(1), self.live())
        self.assertEqual(self.agy_calls(), [])

    def test_09b_use_current_never_writes_pool_even_when_live_differs(self):
        """现场就是当前号（同次登录，哪怕访问令牌比池新）：use 当前号不写池、不调 agy、不动现场。"""
        self.seed()
        later = (S.now_utc() + datetime.timedelta(hours=3)).isoformat()
        self.set_live(cred(B, access="newer-live", expiry=later))
        pool_before = self.read_bytes(self.pool_path)
        live_before = self.read(LEGACY)
        self.clear_calls()

        r = self.run_swap("use", "2")

        self.assertIn("已经是", r.stdout)
        self.assertEqual(self.read_bytes(self.pool_path), pool_before)
        self.assertEqual(self.read(LEGACY), live_before)
        self.assertEqual(self.agy_calls(), [])

        # 0.5 规矩：当前号最近一次检查没成功（非 broken）时，use 当前号仍不查不写、返回 0，但须给提醒
        pool = self.pool()
        pool["accounts"][1]["check_ok"] = False
        self.write_pool(pool)
        pool_before2 = self.read_bytes(self.pool_path)
        self.clear_calls()
        r2 = self.run_swap("use", "2")
        self.assertIn("已经是", r2.stdout)
        self.assertIn("最近一次检查没成功", r2.stdout)
        self.assertEqual(self.read_bytes(self.pool_path), pool_before2)
        self.assertEqual(self.read(LEGACY), live_before)
        self.assertEqual(self.agy_calls(), [])

        # 0.5 规矩：池里记着当前号的登录是失效的 → 照实说、退出码 1；仍然不查、不写、不动现场
        pool = self.pool()
        pool["accounts"][1].update({"check_ok": False, "broken": True, "last_error": "invalid_grant: revoked"})
        self.write_pool(pool)
        pool_before3 = self.read_bytes(self.pool_path)
        self.clear_calls()
        r3 = self.run_swap("use", "2", ok=False)
        self.assertEqual(r3.returncode, 1)
        self.assertIn("已经是", r3.stdout)
        self.assertIn("失效", r3.stdout)
        self.assertIn("invalid_grant: revoked", r3.stdout, "要把上次检查记下的原因说出来")
        self.assertNotIn("不用切", r3.stdout, "已知失效的号不能说得像一切正常")
        self.assertEqual(self.read_bytes(self.pool_path), pool_before3)
        self.assertEqual(self.read(LEGACY), live_before)
        self.assertEqual(self.agy_calls(), [])

    def test_09c_save_same_login_verifies_first_and_keeps_pool_on_rejection(self):
        """save 同次登录必须先验证：被拒或网络失败时池里原有文件不动；验证成功才更新池文件。"""
        self.seed()
        good_files = dict(self.acct(1)["files"])
        later = (S.now_utc() + datetime.timedelta(hours=3)).isoformat()

        # 1. 网络失败：不动池文件、不标 broken
        self.set_live(cred(B, access="NET", expiry=later))
        self.clear_calls()
        r = self.run_swap("save", ok=False)
        self.assertNotIn("Traceback", r.stderr)
        self.assertIn("没法确认", r.stderr, "网络不通要照实说没法确认，而不是别的内部错误")
        self.assertEqual(self.agy_calls(), [{"home": self.home, "args": ["usage", "--json"]}], "save 必须实际调 agy 验证")
        self.assertEqual(self.acct(1)["files"], good_files)
        self.assertFalse(self.acct(1).get("broken"))
        self.assertEqual(self.leftovers("replaced-"), [])

        # 2. 认证被拒：不动池文件、标 broken=True / check_ok=False
        self.set_live(cred(B, access="BAD", expiry=later))
        self.clear_calls()
        r = self.run_swap("save", ok=False)
        self.assertNotIn("Traceback", r.stderr)
        self.assertIn("失效", r.stderr)
        self.assertEqual(len(self.agy_calls()), 1)
        self.assertEqual(self.acct(1)["files"], good_files, "验证被拒绝不能覆盖池里原来那份")
        self.assertTrue(self.acct(1).get("broken"))
        self.assertFalse(self.acct(1).get("check_ok"))
        self.assertEqual(self.acct(1).get("last_kind"), "auth")
        self.assertEqual(self.leftovers("replaced-"), [])

        # 3. 恢复可用后再次 save：验证通过后更新池文件并清除 broken
        self.set_live(cred(B, access="recovered", expiry=later))
        self.clear_calls()
        self.run_swap("save")
        self.assertEqual(len(self.agy_calls()), 1)
        self.assertEqual(self.pooled(1)["token"]["access_token"], "recovered+r")
        self.assertEqual(self.acct(1)["files"], self.live_files(), "收进池的就是验证后现场的那一整组")
        self.assertTrue(self.acct(1)["check_ok"])
        self.assertFalse(self.acct(1).get("broken"))
        self.assertNotIn("last_error", self.acct(1))


# ======================================================================== 10. 同邮箱双令牌文件与附属文件

class Issue10DualTokenFilesAndAuxTest(Review2Base):
    """第 10 条：同邮箱两个令牌文件不同刷新令牌算 mixed，save/auto 都不处理；同次登录附属文件更新不丢。"""

    def test_10a_same_email_different_refresh_tokens_is_mixed(self):
        """同邮箱 A 的老文件与统一文件刷新令牌不同：算 mixed，save 拒绝、list 不认作 active、auto 不处理。"""
        self.seed()
        self.set_live(cred(B, rt="rt-old-1"))
        self.put(UNIFIED, json.dumps(cred(B, unified=True, rt="rt-new-2")))
        self.set_quota(**{B: {"gemini-5h": 0}, A: {"gemini-weekly": 0.9}})

        self.assertEqual(S.ident(S.snapshot().files), ("mixed", None))

        pool_before = self.read_bytes(self.pool_path)
        self.run_swap("save", ok=False)
        self.assertEqual(self.read_bytes(self.pool_path), pool_before)

        data = json.loads(self.run_swap("list", "--json").stdout)
        self.assertEqual(data["state"], "mixed")
        self.assertIsNone(data["active"])

        live_legacy = self.read(LEGACY)
        live_unified = self.read(UNIFIED)
        self.clear_calls()
        r = self.run_swap("auto", "--once")
        self.assertIn("不动", r.stdout)
        self.assertNotIn("已切换", r.stdout)
        self.assertEqual(self.read(LEGACY), live_legacy)
        self.assertEqual(self.read(UNIFIED), live_unified)
        self.assertEqual(self.live_files(), {LEGACY: live_legacy, UNIFIED: live_unified})
        self.assertEqual(self.agy_calls(), [], "两次登录混着的现场，自动切换连额度都不该查")
        self.assertEqual(self.read_bytes(self.pool_path), pool_before, "save / list / auto 都不能把混着的现场记进池")
        self.assertFalse(self.journal_exists())

    def test_10b_same_email_same_refresh_token_counts_as_one_login(self):
        """同邮箱两个令牌文件但刷新令牌相同：算同一次登录（ok）。"""
        files = {
            LEGACY: json.dumps(cred(A, access="a1", rt="rt-same")),
            UNIFIED: json.dumps(cred(A, access="a2", unified=True, rt="rt-same")),
        }
        self.assertEqual(S.ident(files), ("ok", A))

    def test_10c_aux_file_change_persisted_when_main_token_unchanged(self):
        """主令牌过期时间不变、仅更新附属文件 SCOPE：save 验证后整组收入池，切走切回不丢失。"""
        self.seed()
        self.set_behavior({"refresh_on_usage": False})
        self.put(SCOPE, "updated-scope-value")
        self.run_swap("save")
        self.assertEqual(self.acct(1)["files"].get(SCOPE), "updated-scope-value")

        self.run_swap("use", "1")
        self.assertFalse(self.exists(SCOPE), "A 没有 scope：切到 A 时 B 的 scope 要拿走")
        self.assertEqual(self.acct(1)["files"].get(SCOPE), "updated-scope-value", "切走之后 B 在池里的 scope 还在")
        self.assertNotIn(SCOPE, self.acct(0)["files"], "B 的 scope 不能记到 A 头上")
        self.run_swap("use", "2")
        self.assertEqual(self.read(SCOPE), "updated-scope-value")
        self.assertEqual(self.live_files(), self.acct(1)["files"])


# ======================================================================== 11. 换新登录不继承状态

class Issue11ReplaceLoginResetsStateTest(Review2Base):
    """第 11 条：换成另一次登录后，全部状态字段（含 last_kind）与旧 other_files 全部清零不继承。"""

    def test_11a_replace_login_resets_all_six_state_fields(self):
        """replace_login 必须清除全部状态字段（STATE_FIELDS，含 last_kind）与旧登录的 other_files。"""
        acc = {
            "email": A,
            "files": {LEGACY: json.dumps(cred(A, rt="rt-1"))},
            "other_files": {LEGACY + ".old": "old-login-extra"},
            "saved_at": "2026-01-01T00:00:00+00:00",
            "usage": {"at": "2026-01-01T00:00:00+00:00", "buckets": {}},
            "checked_at": "2026-01-01T00:00:00+00:00",
            "check_ok": True,
            "verified_at": "2026-01-01T00:00:00+00:00",
            "broken": True,
            "last_error": "old error",
            "last_kind": "auth",
        }
        new_files = {LEGACY: json.dumps(cred(A, rt="rt-2"))}
        S.replace_login(acc, new_files)
        self.assertEqual(acc["files"], new_files)
        self.assertNotIn("other_files", acc, "更换登录后旧登录的 other_files 不能留在新记录下")
        for field in ("usage", "checked_at", "check_ok", "verified_at", "broken", "last_error", "last_kind"):
            self.assertNotIn(field, acc, f"更换登录后不能继承 {field}")

    def test_11b_relogin_via_save_and_add_from_has_only_new_state(self):
        """broken 旧号换新登录（save 和 add --from 两条路径）：不继承旧状态与 other_files，旧 other_files 进备份。"""
        self.seed()
        # 制造旧状态：旧时间 + broken + last_error + last_kind + other_files + 旧额度 0.11
        pool = self.pool()
        pool["accounts"][1].update({
            "usage": {"at": "2025-01-01T00:00:00+00:00",
                      "buckets": {"gemini-5h": {"remaining": 0.11, "reset": "2099-01-01T00:00:00Z"},
                                  "gemini-weekly": {"remaining": 0.11, "reset": "2099-01-01T00:00:00Z"}}},
            "checked_at": "2025-01-01T00:00:00+00:00",
            "verified_at": "2025-01-01T00:00:00+00:00",
            "check_ok": False,
            "broken": True,
            "last_error": "old-revoked-error",
            "last_kind": "auth",
            "other_files": {LEGACY + ".old": "old-b-archive"},
        })
        self.write_pool(pool)

        # 路径 1：save 换新登录
        self.set_quota(**{B: {"gemini-weekly": 0.88}})
        self.set_live(cred(B, rt="rt-new-b-1"))
        self.run_swap("save")
        b1 = self.acct(1)
        self.assertNotIn("broken", b1)
        self.assertNotIn("last_error", b1)
        self.assertNotIn("other_files", b1)
        self.assertEqual(b1.get("last_kind"), "ok")
        self.assertTrue(b1["check_ok"])
        self.assertAlmostEqual(b1["usage"]["buckets"]["gemini-weekly"]["remaining"], 0.88)
        self.assertNotEqual(b1["checked_at"], "2025-01-01T00:00:00+00:00")
        self.assertNotEqual(b1["verified_at"], "2025-01-01T00:00:00+00:00")
        baks1 = self.leftovers("replaced-")
        self.assertEqual(len(baks1), 1)
        with open(os.path.join(self.data_dir, baks1[0]), encoding="utf-8") as f:
            self.assertEqual(json.load(f).get("other_files"), {LEGACY + ".old": "old-b-archive"})

        # 路径 2：add --from 换新登录（再次人为写入旧 broken / 旧时间 / other_files）
        pool = self.pool()
        pool["accounts"][1].update({
            "broken": True,
            "last_error": "stale-err",
            "last_kind": "auth",
            "other_files": {LEGACY + ".old": "old-b-archive-2"},
            "checked_at": "2025-02-02T00:00:00+00:00",
            "verified_at": "2025-02-02T00:00:00+00:00",
        })
        self.write_pool(pool)
        src = os.path.join(self.home, "src_b2")
        os.makedirs(os.path.join(src, ".gemini", "antigravity-cli"))
        with open(os.path.join(src, LEGACY), "w", encoding="utf-8") as f:
            json.dump(cred(B, rt="rt-new-b-2"), f)
        self.set_quota(**{B: {"gemini-weekly": 0.77}})
        self.run_swap("add", "--from", src)
        b2 = self.acct(1)
        self.assertNotIn("broken", b2)
        self.assertNotIn("last_error", b2)
        self.assertNotIn("other_files", b2)
        self.assertEqual(b2.get("last_kind"), "ok")
        self.assertTrue(b2["check_ok"])
        self.assertAlmostEqual(b2["usage"]["buckets"]["gemini-weekly"]["remaining"], 0.77)
        self.assertNotEqual(b2["checked_at"], "2025-02-02T00:00:00+00:00")
        self.assertNotEqual(b2["verified_at"], "2025-02-02T00:00:00+00:00")
        baks2 = self.leftovers("replaced-")
        self.assertEqual(len(baks2), 2)
        bak2 = [n for n in baks2 if n not in baks1][0]
        with open(os.path.join(self.data_dir, bak2), encoding="utf-8") as f:
            self.assertEqual(json.load(f).get("other_files"), {LEGACY + ".old": "old-b-archive-2"})

    def test_11c_force_and_no_usage_flags_are_removed(self):
        """已移除 --force 和 --no-usage，且无法验证的新登录不能替换池里的号。"""
        self.seed()
        pool_raw = self.pool_bytes()
        self.set_live(cred(B, access="NET", rt="rt-unverified"))
        self.assertEqual(self.run_swap("save", "--force", ok=False).returncode, 2, "--force 已经不是合法参数")
        self.assertEqual(self.run_swap("save", "--no-usage", ok=False).returncode, 2, "--no-usage 已经不是合法参数")
        r = self.run_swap("save", ok=False)
        self.assertEqual(r.returncode, 1)
        self.assertIn("没法确认", r.stderr)
        self.assertEqual(self.pooled(1)["token"]["refresh_token"], "rt-" + B)
        self.assertEqual(self.pool_bytes(), pool_raw, "没验证成，池里一个字节都不该变")
        self.assertEqual(self.leftovers("replaced-"), [], "什么都没替换，就不该留下「被替换下来」的备份")


# ======================================================================== 12. 验证后现场变化不错记

class Issue12VerifyIdentityBeforeErrorTest(Review2Base):
    """第 12 条：login --status 或 usage 返回后现场已不是目标登录（换成别的号、被写回切换前那个号、
    或同邮箱的另一次登录），不给目标标 broken、不记额度；record_check 自己也再核对一遍。"""

    def _use_a_with_login_changed_at_spawn(self, args, change):
        self.set_behavior({"refresh_on_usage": False})
        outgoing = self.live_files()
        real_init = S.subprocess.Popen.__init__
        hits = []
        target = self.acct(0)["files"]

        def change_at_spawn(proc, argv, *popen_args, **kw):
            if kw["env"]["HOME"] == self.home and argv[1:] == args and self.live_email() == A:
                hits.append(self.live_files())
                change()
            return real_init(proc, argv, *popen_args, **kw)

        self.clear_calls()
        with mock.patch.object(S.subprocess.Popen, "__init__", change_at_spawn):
            result = self.call("use", "1")
        self.assertEqual(hits, [target])
        self.assertEqual(self.emails(), [A, B])
        self.assertEqual(self.acct(1)["files"], outgoing)
        self.assertEqual(self.home_calls(), [["usage", "--json"], ["login", "--status"]]
                         + ([["usage", "--json"]] if args[0] == "usage" else []))
        self.assertEqual(self.iso_calls(), [])
        return result

    def test_12a_live_changed_during_login_status_out_does_not_mark_target_broken(self):
        """过启动核对、尚未执行目标 login --status 时现场变成失效的 C：不标 A broken、不动 C、清记录。"""
        self.seed()
        a_before = dict(self.acct(0))
        c_token = json.dumps(cred(C, access="BAD"))
        rc, out, err = self._use_a_with_login_changed_at_spawn(
            ["login", "--status"], lambda: self.put(LEGACY, c_token))

        self.assertEqual(rc, 1)
        self.assertNotIn("已切换", out)
        self.assertNotIn("Traceback", err)
        self.assertEqual(self.live_email(), C)
        self.assertEqual(self.live_files(), {LEGACY: c_token}, "C 的登录不能被撤回盖掉")
        self.assertFalse(self.acct(0).get("broken"), "C 的未登录绝不能记到正常目标 A 头上")
        self.assertTrue(self.acct(0)["check_ok"])
        self.assertEqual(self.acct(0)["usage"], a_before["usage"])
        self.assertEqual(self.acct(0), {**a_before, "auto_recheck": True}, "A 只多预写的重查记号，不记录验证结果")
        self.assertFalse(self.journal_exists())
        self.assertNotIn("last_switch_at", self.pool())
        self.assertNotIn("last_txn", self.pool())

    def test_12b_live_changed_during_usage_revoked_does_not_mark_target_broken(self):
        """切到 A 时 login --status 通过后、usage 期间现场变成 REVOKED 的 C：不标 A broken、不动 C。"""
        self.seed()
        a_before = dict(self.acct(0))
        c_token = json.dumps(cred(C, access="REVOKED"))
        rc, out, err = self._use_a_with_login_changed_at_spawn(
            ["usage", "--json"], lambda: self.put(LEGACY, c_token))

        self.assertEqual(rc, 1)
        self.assertNotIn("已切换", out)
        self.assertNotIn("Traceback", err)
        self.assertEqual(self.live_email(), C)
        self.assertEqual(self.live_files(), {LEGACY: c_token}, "C 的登录不能被撤回盖掉")
        self.assertFalse(self.acct(0).get("broken"), "C 的 invalid_grant 绝不能记到正常目标 A 头上")
        self.assertTrue(self.acct(0)["check_ok"])
        self.assertEqual(self.acct(0)["usage"], a_before["usage"])
        self.assertEqual(self.acct(0), {**a_before, "auto_recheck": True}, "A 只多预写的重查记号，不记录验证结果")
        self.assertFalse(self.journal_exists())
        self.assertNotIn("last_switch_at", self.pool())
        self.assertNotIn("last_txn", self.pool())

    def test_12c_live_changed_during_usage_ok_does_not_record_c_quota_to_target(self):
        """切到 A 时 usage 期间现场变成额度 0.99 的 C：不把 0.99 记到 A、不收 C 的文件、不动 C。"""
        self.seed()
        a_before = dict(self.acct(0))
        self.set_quota(**{C: {"gemini-weekly": 0.99}})
        c_token = json.dumps(cred(C))
        rc, out, err = self._use_a_with_login_changed_at_spawn(
            ["usage", "--json"], lambda: self.put(LEGACY, c_token))

        self.assertEqual(rc, 1)
        self.assertNotIn("已切换", out)
        self.assertNotIn("Traceback", err)
        # 是「验证时发现现场被别人换了」这一关拦下的，不是靠后面记账时的内部核对兜底
        self.assertIn("被别的程序改了", err)
        self.assertNotIn("内部核对", err)
        self.assertEqual(self.live_email(), C)
        self.assertEqual(self.live_files(), {LEGACY: c_token}, "C 的登录不能被撤回盖掉")
        self.assertAlmostEqual(self.weekly(0), 0.25)
        self.assertEqual(self.pooled(0)["token"]["refresh_token"], "rt-" + A)
        self.assertEqual(self.acct(0), {**a_before, "auto_recheck": True}, "A 只多预写的重查记号，不记录验证结果")
        self.assertFalse(self.journal_exists())
        self.assertNotIn("last_switch_at", self.pool())
        self.assertNotIn("last_txn", self.pool())

    def test_12d_live_changed_during_auto_current_query_does_not_mark_broken(self):
        """auto 查当前号 B 额度期间现场变成 REVOKED 的 C：不标 B broken、不动 C。"""
        self.seed()
        pool_raw = self.pool_bytes()
        real_usage = S.query_usage
        seen = {}

        def swap_to_revoked_c(h=None):
            if h is None:
                self.set_live(cred(C, access="REVOKED"))
                seen["c_raw"] = self.read(LEGACY)
            return real_usage(h)

        with mock.patch.object(S, "query_usage", swap_to_revoked_c):
            rc, out, _err = self.call("auto", "--once")

        self.assertEqual(rc, 0)
        self.assertIn("这轮不动", out)
        self.assertNotIn("已切换", out)
        self.assertEqual(self.live_email(), C)
        self.assertEqual(self.live_files(), {LEGACY: seen["c_raw"]})
        self.assertFalse(self.acct(1).get("broken"))
        self.assertEqual(self.pool_bytes(), pool_raw, "这次查到的是别人的结果：账号池一个字节都不该变")
        self.assertFalse(self.journal_exists())

    def _use_a_while_old_session_writes_b_back(self, access: str):
        """在目标 usage 的启动核对前模拟旧会话写回 B。"""
        self.set_behavior({"refresh_on_usage": False})
        outgoing = self.live_files()
        real_usage = S.query_usage
        written = json.dumps(cred(B, access=access))
        hits = []
        target = self.acct(0)["files"]

        def usage(h=None):
            if h is None and self.live_email() == A:
                hits.append(self.live_files())
                self.put(LEGACY, written)
            return real_usage(h)

        self.clear_calls()
        with mock.patch.object(S, "query_usage", usage):
            rc, out, err = self.call("use", "1")
        self.assertEqual(hits, [target])
        self.assertEqual(self.emails(), [A, B])
        self.assertEqual(self.acct(1)["files"], outgoing)
        self.assertEqual(self.home_calls(), [["usage", "--json"], ["login", "--status"]])
        self.assertEqual(self.iso_calls(), [])
        return rc, out, err, written

    def test_12e_old_login_written_back_during_verification_is_never_blamed_on_target(self):
        """验证目标的那几秒里，现场被写回成切换前那个号（同一次登录、令牌已失效）：agy 说的「没登录 / 被吊销」是旧号的事。
        这时撤回会发现「现场就是切换前那次登录」，看上去像一次干净的拒绝 —— 正因为这样，
        必须靠「每次调 agy 之后先核对现场还是目标」这一步拦住：不给 A 标失效、不动 A 的记录、
        不覆盖旧号这份更新的副本、清记录，并照实说是被别的程序改了。"""
        for during, access in (("status", "BAD-written-back"), ("usage", "REVOKED-written-back")):
            with self.subTest(during=during):
                self.seed()  # 每个子测试都从「现场是一份好的 B、池里 A 和 B 都刚验证过」开始
                self.assertNotIn("last_switch_at", self.pool())
                a_before = dict(self.acct(0))

                written = json.dumps(cred(B, access=access))
                args = ["login", "--status"] if during == "status" else ["usage", "--json"]
                rc, out, err = self._use_a_with_login_changed_at_spawn(args, lambda: self.put(LEGACY, written))

                self.assertEqual(rc, 1)
                self.assertNotIn("已切换", out)
                self.assertNotIn("Traceback", err)
                self.assertIn("被别的程序改了", err)
                self.assertEqual(self.live_files(), {LEGACY: written}, "旧号自己写回来的那份不能被快照里的旧内容盖掉")
                self.assertFalse(self.acct(0).get("broken"), "旧号的登录失效绝不能记到目标 A 头上")
                self.assertEqual(self.acct(0), {**a_before, "auto_recheck": True}, "A 只多预写的重查记号，不记录验证结果")
                self.assertFalse(self.journal_exists())
                self.assertNotIn("last_switch_at", self.pool())
                self.assertNotIn("last_txn", self.pool())

    def test_12f_old_login_written_back_during_usage_never_gives_its_quota_to_target(self):
        """在目标查额度启动核对前，旧会话写回能用的 B（同代、额度 99%）：不启动目标查询、
        不能把 B 的额度记给 A，不改写刚写回的 B，也不算切换成功。"""
        self.seed()
        self.set_quota(**{B: {"gemini-weekly": 0.99}})
        a_before = dict(self.acct(0))

        rc, out, err, written = self._use_a_while_old_session_writes_b_back("ok-written-back")

        self.assertEqual(rc, 1)
        self.assertNotIn("已切换", out)
        self.assertNotIn("Traceback", err)
        self.assertIn("被别的程序改了", err)
        self.assertNotIn("内部核对", err, "要在验证那一步就发现，不能拖到记账时才被内部核对兜住")
        now = self.live_files()
        self.assertEqual(now, {LEGACY: written}, "未启动查询的现场必须原样保留")
        self.assertEqual(self.rt_of(now), "rt-" + B)
        self.assertAlmostEqual(self.weekly(0), 0.25, msg="B 的 99% 不能记到 A 名下")
        self.assertEqual(self.acct(0), {**a_before, "auto_recheck": True}, "A 只多预写的重查记号，不记录验证结果")
        self.assertFalse(self.journal_exists())
        self.assertNotIn("last_switch_at", self.pool())
        self.assertNotIn("last_txn", self.pool())

    def test_12g_record_check_itself_refuses_files_that_are_not_this_login(self):
        """record_check 是记账前的最后一道关（PLAN 二）：给它的文件不是这个号的这一次登录
        （别的号 / 同邮箱的另一次登录 / 两次登录混着），或者没查成功却要收文件，都抛错，而且这条记录一个字段都不改。"""
        self.seed()
        ok_q = S.Q({"at": S.now_iso(), "buckets": {"gemini-5h": {"remaining": 0.5, "reset": None},
                                                    "gemini-weekly": {"remaining": 0.5, "reset": None}}}, None, "ok")
        own = dict(self.acct(0)["files"])
        wrong = {
            "别的号": {LEGACY: json.dumps(cred(C))},
            "同邮箱的另一次登录": {LEGACY: json.dumps(cred(A, rt="rt-another-login"))},
            "和别的号混着": {LEGACY: own[LEGACY], UNIFIED: json.dumps(cred(C, unified=True))},
            "没有令牌文件": {SCOPE: "only-aux"},
        }
        for what, files in wrong.items():
            with self.subTest(files=what):
                acc = self.acct(0)
                kept = json.loads(json.dumps(acc))
                with self.assertRaises(S.SwapError):
                    S.record_check(acc, ok_q, files=files)
                self.assertEqual(acc, kept, "核对没过，这条记录一个字段都不能改")
        with self.subTest(files="没查成功却要收文件"):
            acc = self.acct(0)
            kept = json.loads(json.dumps(acc))
            with self.assertRaises(S.SwapError):
                S.record_check(acc, S.Q(None, "dial tcp: timeout", "other"), files=own)
            self.assertEqual(acc, kept)
        # 对照：确实是这个号这一次登录的、刚查成功的文件，收进去
        acc = self.acct(0)
        newer = {LEGACY: json.dumps(cred(A, access="newer"))}
        S.record_check(acc, ok_q, files=newer)
        self.assertEqual(acc["files"], newer)
        self.assertTrue(acc["check_ok"])
        self.assertEqual(acc["usage"], ok_q.usage)

    def test_12h_relogin_of_same_email_during_usage_is_not_taken_for_the_target(self):
        """验证目标查额度的那几秒里，现场被换成「同一个邮箱 A 的另一次登录」（刷新令牌不同，比如用户刚好重新登录了 A）：
        邮箱对得上也不是目标那一次登录 —— 查到的额度不记、它的文件不收进池、不覆盖它，并照实说被别的程序改了。"""
        self.seed()
        self.set_quota(**{A: {"gemini-weekly": 0.99}})
        a_before = dict(self.acct(0))
        relogin = json.dumps(cred(A, access="relogin", rt="rt-a-relogin"))
        rc, out, err = self._use_a_with_login_changed_at_spawn(
            ["usage", "--json"], lambda: self.put(LEGACY, relogin))
        self.assertEqual(rc, 1)
        self.assertNotIn("已切换", out)
        self.assertNotIn("Traceback", err)
        self.assertIn("被别的程序改了", err)
        self.assertNotIn("内部核对", err, "要在验证那一步就发现，不能拖到记账时才被内部核对兜住")
        now = self.live_files()
        self.assertEqual(now, {LEGACY: relogin})
        self.assertEqual(self.rt_of(now), "rt-a-relogin", "用户新登录的那一份不能被撤回盖掉")
        self.assertEqual(self.acct(0), {**a_before, "auto_recheck": True}, "池里 A 的旧代文件和额度不变，只多重查记号")
        self.assertEqual(self.pooled(0)["token"]["refresh_token"], "rt-" + A)
        self.assertFalse(self.journal_exists())
        self.assertNotIn("last_switch_at", self.pool())
        self.assertNotIn("last_txn", self.pool())


# ======================================================================== 13. 隔离查询与导入的身份核对

class Issue13IsolatedIdentityVerificationTest(Review2Base):
    """第 13 条：隔离查询（query_account、add --from）临时目录登录变了样或读不全时，结果作废。"""

    def test_13a_query_account_discards_result_when_iso_changes_to_c(self):
        """list -r 隔离查 A 时临时目录被换成 C（0.93）：A 不记 0.93、check_ok=False、fresh=False。"""
        self.seed()
        self.set_quota(**{C: {"gemini-weekly": 0.93}})
        real_usage = S.query_usage

        def tamper_iso_to_c(h=None):
            if h is not None:
                S.apply_exact(h, {LEGACY: json.dumps(cred(C))})
            return real_usage(h)

        with mock.patch.object(S, "query_usage", tamper_iso_to_c):
            rc, out, _err = self.call("list", "-r", "--json")

        self.assertEqual(rc, 0)
        data = json.loads(out)
        self.assertAlmostEqual(self.weekly(0), 0.25, msg="C 的 93% 绝不能记到 A 名下")
        self.assertFalse(self.acct(0)["check_ok"])
        self.assertEqual(self.pooled(0)["token"]["refresh_token"], "rt-" + A)
        self.assertFalse(data["accounts"][0]["fresh"])

    def test_13b_query_account_discards_result_when_iso_becomes_unreadable(self):
        """list -r 隔离查 A 时临时目录文件变得读不全（过大）：结果作废，不记新额度、check_ok=False。"""
        self.seed()
        self.set_quota(**{A: {"gemini-weekly": 0.91}})
        real_usage = S.query_usage

        def bloat_iso_after_usage(h=None):
            res = real_usage(h)
            if h is not None:
                with open(os.path.join(h, LEGACY), "w", encoding="utf-8") as f:
                    f.write(json.dumps(cred(A)) + " " * S.MAX_AUTH_FILE)
            return res

        a_files = dict(self.acct(0)["files"])
        with mock.patch.object(S, "query_usage", bloat_iso_after_usage):
            rc, out, _err = self.call("list", "-r", "--json")

        self.assertEqual(rc, 0)
        data = json.loads(out)
        self.assertAlmostEqual(self.weekly(0), 0.25)
        self.assertFalse(self.acct(0)["check_ok"])
        self.assertFalse(data["accounts"][0]["fresh"])
        self.assertEqual(self.acct(0)["files"], a_files)

        # 令牌文件完好、只是一个附属文件读不全：「读得全」这一条照样不满足，结果同样作废、文件不收
        pool = self.pool()
        pool["accounts"][0]["check_ok"] = True  # 恢复成「上次查成功」，好看出这次有没有被标成没查成
        self.write_pool(pool)

        def bloat_iso_scope_after_usage(h=None):
            res = real_usage(h)
            if h is not None:
                p = os.path.join(h, SCOPE)
                os.makedirs(os.path.dirname(p), exist_ok=True)
                with open(p, "w", encoding="utf-8") as f:
                    f.write("x" * (S.MAX_AUTH_FILE + 1))
            return res

        with mock.patch.object(S, "query_usage", bloat_iso_scope_after_usage):
            rc, out, _err = self.call("list", "-r", "--json")

        self.assertEqual(rc, 0)
        data = json.loads(out)
        self.assertAlmostEqual(self.weekly(0), 0.25, msg="临时目录读不全时查到的 91% 不能记")
        self.assertFalse(self.acct(0)["check_ok"])
        self.assertFalse(data["accounts"][0]["fresh"])
        self.assertEqual(self.acct(0)["files"], a_files, "读不全的临时目录里的文件不能收进池")

    def test_13c_add_from_rejects_when_iso_changes_or_becomes_incomplete(self):
        """add --from 验证期间临时目录变成 C 或文件读不全：导入失败、不记额度、不标验证成功、不改池。"""
        self.seed()
        a_before = dict(self.acct(0))
        src = os.path.join(self.home, "src_a")
        os.makedirs(os.path.join(src, ".gemini", "antigravity-cli"))
        with open(os.path.join(src, LEGACY), "w", encoding="utf-8") as f:
            json.dump(cred(A, rt="rt-a-relogin"), f)
        self.set_quota(**{C: {"gemini-weekly": 0.93}, A: {"gemini-weekly": 0.88}})
        real_usage = S.query_usage

        # 1. 验证期间临时目录被换成 C
        def swap_iso_to_c(h=None):
            if h is not None:
                S.apply_exact(h, {LEGACY: json.dumps(cred(C))})
            return real_usage(h)

        pool_raw = self.pool_bytes()
        with mock.patch.object(S, "query_usage", swap_iso_to_c):
            rc, _out, err = self.call("add", "--from", src)
        self.assertEqual(rc, 1)
        self.assertNotIn("Traceback", err)
        self.assertIn("变了样", err, "要在验证那一步就发现临时目录被换了，不能拖到记账时才被内部核对兜住")
        self.assertEqual(self.acct(0), a_before)
        self.assertEqual(self.pool_bytes(), pool_raw)
        self.assertEqual(self.leftovers("replaced-"), [], "没导入成，池里原来那份不该被当成「被替换下来的」另存")

        # 2. 验证期间临时目录文件读不全
        def bloat_iso(h=None):
            res = real_usage(h)
            if h is not None:
                with open(os.path.join(h, LEGACY), "w", encoding="utf-8") as f:
                    f.write(json.dumps(cred(A)) + " " * S.MAX_AUTH_FILE)
            return res

        with mock.patch.object(S, "query_usage", bloat_iso):
            rc, _out, err = self.call("add", "--from", src)
        self.assertEqual(rc, 1)
        self.assertNotIn("Traceback", err)
        self.assertIn("变了样", err)
        self.assertEqual(self.acct(0), a_before)
        self.assertEqual(self.pool_bytes(), pool_raw)
        self.assertEqual(self.leftovers("replaced-"), [])

        # 3. 0.5 乙5：login_status 之后也先核对临时目录，变样则立即拒绝且不继续调 query_usage
        real_ls = S.login_status
        usage_called = {"n": 0}

        def swap_iso_during_login_status(h=None):
            res = real_ls(h)
            if h is not None:
                S.apply_exact(h, {LEGACY: json.dumps(cred(C))})
            return res

        def spy_usage(h=None):
            usage_called["n"] += 1
            return real_usage(h)

        with mock.patch.object(S, "login_status", swap_iso_during_login_status), \
                mock.patch.object(S, "query_usage", spy_usage):
            rc, _out, err = self.call("add", "--from", src)
        self.assertNotEqual(rc, 0)
        self.assertNotIn("Traceback", err)
        self.assertIn("变了样", err)
        self.assertEqual(usage_called["n"], 0, "login_status 后临时目录变样应立刻拦截，不应再调 query_usage")
        self.assertEqual(self.acct(0), a_before)
        self.assertEqual(self.pool_bytes(), pool_raw)
        self.assertEqual(self.leftovers("replaced-"), [])
        with open(os.path.join(src, LEGACY), encoding="utf-8") as f:
            self.assertEqual(json.load(f), cred(A, rt="rt-a-relogin"), "来源目录从头到尾不能被改")


# ======================================================================== 14. 自动切换目标验收

class Issue14AutoTargetRejectionTest(Review2Base):
    """第 14 条：自动切换目标换过去后实际 ≤ 阈值、数字不全、查额度失败时，撤回并试下一个，不记 last_switch_at。"""

    def test_14a_depleted_target_rolled_back_and_next_candidate_used(self):
        """目标 B 缓存 75% 但换过去实际 ≤ 阈值：撤回、记下 B 真实额度并试下一个 A，最终切到 A。"""
        self.seed_three()  # #1 a (25%), #2 b (75%), #3 c (当前)
        # 保留默认 others_ttl=900，缓存新鲜（<60s）使自动切换直接切向 B 后当场验收
        self.set_quota(**{C: {"gemini-5h": 0}, B: {"gemini-5h": 0.02}, A: {"gemini-weekly": 0.25}})

        r = self.run_swap("auto", "--once")
        self.assertEqual(self.live_email(), A, "B 实际 ≤ 阈值时应撤回并改切到可用的 A")
        self.assertAlmostEqual(self.acct(1)["usage"]["buckets"]["gemini-5h"]["remaining"], 0.02)
        self.assertIn("last_switch_at", self.pool())
        self.assertTrue(self.pool().get("last_txn"))
        self.assertIn(A, r.stdout)
        self.assertIn("已切换到 #1 " + A, r.stdout)
        self.assertEqual(self.live_files(), self.acct(0)["files"], "最后现场只有 A 的文件，B 的没有残留")
        self.assertFalse(self.journal_exists())

    def test_14b_all_candidates_depleted_rolls_back_to_original_without_last_switch_at(self):
        """所有候选换过去实际都 ≤ 阈值：逐一撤回并停回原号 C，不记 last_switch_at；下一轮不再试切被拒候选。"""
        self.seed_three()
        self.set_quota(**{C: {"gemini-5h": 0}, B: {"gemini-5h": 0.0}, A: {"gemini-5h": 0.05}})

        r = self.run_swap("auto", "--once")
        self.assertEqual(self.live_email(), C)
        self.assertNotIn("已切换", r.stdout)
        self.assertNotIn("last_switch_at", self.pool())
        self.assertNotIn("last_txn", self.pool())
        self.assertAlmostEqual(self.acct(1)["usage"]["buckets"]["gemini-5h"]["remaining"], 0.0)
        self.assertAlmostEqual(self.acct(0)["usage"]["buckets"]["gemini-5h"]["remaining"], 0.05)
        self.assertFalse(self.journal_exists())
        self.assertEqual(self.live_files(), self.acct(2)["files"], "两次撤回之后现场就是原号 C 那一份，文件一个不多")

        # 第三轮审查：真的再跑第二轮自动切换，核对不会再去验证或尝试切换被拒的 B 和 A
        self.clear_calls()
        r2 = self.run_swap("auto", "--once")
        self.assertEqual(self.live_email(), C)
        self.assertIn("等恢复", r2.stdout)
        self.assertNotIn("已切换", r2.stdout)
        self.assertNotIn("last_switch_at", self.pool())
        calls2 = self.agy_calls()
        self.assertEqual(calls2, [{"home": self.home, "args": ["usage", "--json"]}],
                         f"第二轮只应查一次当前号 C，不应再去查或验证被拒候选：{calls2}")

    def test_14c_incomplete_target_rolled_back_and_tries_next_candidate(self):
        """目标 B 换过去后数字不全（gemini-5h 为 None）：撤回并继续尝试下一个候选 A。"""
        self.seed_three()
        self.set_quota(**{C: {"gemini-5h": 0}, B: {"gemini-5h": None}, A: {"gemini-weekly": 0.25}})

        r = self.run_swap("auto", "--once")
        self.assertEqual(self.live_email(), A)
        self.assertIn("已切换到 #1 " + A, r.stdout)
        self.assertIsNone(self.acct(1)["usage"]["buckets"]["gemini-5h"]["remaining"])
        self.assertEqual(self.live_files(), self.acct(0)["files"])
        self.assertIn("last_switch_at", self.pool())
        self.assertFalse(self.journal_exists())

    def test_14d_only_candidate_incomplete_rolls_back_without_last_switch_at(self):
        """唯一候选 B 换过去后数字不全：撤回停在原号 C，不记 last_switch_at，下一轮真的不再选它。"""
        self.seed_three()
        self.run_swap("rm", A, "-y")  # 现在 #1 b (75%), #2 c (当前)
        self.set_quota(**{C: {"gemini-5h": 0}, B: {"gemini-5h": None}})

        r = self.run_swap("auto", "--once")
        self.assertEqual(self.live_email(), C)
        self.assertNotIn("已切换", r.stdout)
        self.assertNotIn("last_switch_at", self.pool())
        self.assertIsNone(self.acct(0)["usage"]["buckets"]["gemini-5h"]["remaining"])
        self.assertFalse(self.journal_exists())

        # 第三轮审查：真的再跑一轮自动切换，核对第二轮的 agy_calls 与最终现场
        self.clear_calls()
        r2 = self.run_swap("auto", "--once")
        self.assertEqual(self.live_email(), C)
        self.assertIn("等恢复", r2.stdout)
        self.assertNotIn("已切换", r2.stdout)
        self.assertNotIn("last_switch_at", self.pool())
        calls2 = self.agy_calls()
        self.assertEqual(calls2, [{"home": self.home, "args": ["usage", "--json"]}],
                         f"第二轮不应再去隔离查询或验证切换被拒的 B：{calls2}")

    def test_14e_target_usage_net_error_rolled_back_and_clears_check_ok(self):
        """自动切换目标换过去后查额度网络失败：撤回、清 check_ok、不标 broken、无 last_switch_at；下一轮在 retry_failed 内不再试它。"""
        # 1. 无其他候选：两轮均用真实子进程，目标 A 换过去查额度返回网络超时 -> 撤回停在 B，清 check_ok，无 last_switch_at
        self.seed()  # #1 a (25%), #2 b (当前)
        self.set_quota(**{B: {"gemini-5h": 0}})
        self.set_behavior({
            "per_email": {
                A: {
                    "usage_stderr": "dial tcp 127.0.0.1:40123: i/o timeout\n",
                    "usage_exit_code": 1,
                },
            },
        })

        r = self.run_swap("auto", "--once")

        self.assertNotIn("已切换", r.stdout)
        self.assertEqual(self.live_email(), B)
        self.assertNotIn("last_switch_at", self.pool())
        self.assertFalse(self.acct(0)["check_ok"], "目标换过去查失败后，不能还保留旧的 check_ok=True")
        self.assertFalse(self.acct(0).get("broken"), "普通网络错误不能标 broken")
        self.assertFalse(self.journal_exists())

        # 第三轮审查：真的再跑一轮（retry_failed=120s 内），核对不会再去验证/切换 A
        self.clear_calls()
        r2 = self.run_swap("auto", "--once")
        self.assertEqual(self.live_email(), B)
        self.assertIn("等恢复", r2.stdout)
        self.assertNotIn("已切换", r2.stdout)
        self.assertNotIn("last_switch_at", self.pool())
        calls2 = self.agy_calls()
        self.assertEqual(calls2, [{"home": self.home, "args": ["usage", "--json"]}],
                         f"第二轮在 retry_failed 内不应再去验证或切换 A：{calls2}")

    def test_14f_target_usage_net_error_tries_next_candidate(self):
        """三账号下最佳候选 B 换过去后查额度网络失败：撤回、清 B 的 check_ok，并成功切到下一候选 A。"""
        self.seed_three()
        self.set_quota(**{C: {"gemini-5h": 0}, A: {"gemini-weekly": 0.25}})
        # 不替换 query_usage：让假 agy 在登录着 B 的时候真的报网络错误（login --status 照常说已登录）
        self.set_behavior({"per_email": {B: {"usage_stderr": "dial tcp 127.0.0.1:40123: i/o timeout\n",
                                             "usage_exit_code": 1}}})
        self.clear_calls()

        r = self.run_swap("auto", "--once")

        self.assertEqual(self.live_email(), A)
        self.assertIn("已切换到 #1 " + A, r.stdout)
        self.assertFalse(self.acct(1)["check_ok"])
        self.assertFalse(self.acct(1).get("broken"))
        self.assertEqual(self.acct(1).get("last_kind"), "other")
        self.assertEqual(self.live_files(), self.acct(0)["files"], "B 撤干净了，现场只有 A 的文件")
        self.assertIn("last_switch_at", self.pool())
        self.assertFalse(self.journal_exists())
        # 先放的是缓存最高的 B（验证过它的 login --status），没成才轮到 A
        self.assertEqual(self.home_calls().count(["login", "--status"]), 2)
        self.assertEqual(self.iso_calls(), [], "两个候选的缓存都还新，不需要隔离重查")

    def test_14g_second_live_rejection_cools_down_even_if_isolated_query_succeeds(self):
        self.low()
        self.set_behavior({"refresh_on_usage": False})
        self.write_raw_config(json.dumps({"retry_failed": 1, "broken_retry": 600}))
        fixed = S.now_utc().replace(microsecond=0)
        before = self.live_files()
        real_usage = S.query_usage
        rejected = []
        check_target = [["usage", "--json"], ["usage", "--json"], ["login", "--status"], ["usage", "--json"]]

        def network_only_in_live(h=None):
            if h is None and self.live_email() == A:
                rejected.append(A)
                self.set_behavior({"usage_stderr": "network timeout", "usage_exit_code": 1})
                try:
                    return real_usage(h)
                finally:
                    self.set_behavior({"refresh_on_usage": False})
            return real_usage(h)

        for elapsed, n, home_calls, iso_count in ((0, 1, check_target, 0), (2, 2, check_target, 1),
                                                   (599, 2, [["usage", "--json"]], 0), (602, 3, check_target, 1)):
            with self.subTest(elapsed=elapsed):
                now = fixed + datetime.timedelta(seconds=elapsed)
                cfg, _ = S.load_config()
                if elapsed == 599:
                    # 例如 `list --refresh` 已在隔离目录成功重查：check_ok 恢复也不能解冻。
                    checked = fixed + datetime.timedelta(seconds=500)
                    self.clear_calls()
                    with mock.patch.object(S, "now_utc", return_value=checked), S.pool_lock():
                        q = S.query_account(S.load_pool(), 0)
                    self.assertTrue(q.usage)
                    self.assertTrue(self.acct(0)["check_ok"])
                    self.assertEqual(self.acct(0).get("live_rejects"), 2)
                    self.assertEqual(self.home_calls(), [])
                    self.assertEqual(self.iso_calls(), [["usage", "--json"]])
                self.clear_calls()
                with mock.patch.object(S, "now_utc", return_value=now), \
                        mock.patch.object(S, "query_usage", network_only_in_live):
                    msg = S.auto_cycle(cfg)
                self.assertEqual(len(rejected), n)
                if elapsed == 599:
                    self.assertIn("连着 2 次换过去都没验证过，先不试它", msg)
                else:
                    self.assertNotIn("先不试它", msg)
                a = self.acct(0)
                self.assertEqual(a.get("live_rejects"), n)
                rejected_at = fixed + datetime.timedelta(seconds=2 if elapsed == 599 else elapsed)
                self.assertEqual(S._parse_time(a.get("live_rejected_at")), rejected_at)
                self.assertEqual(a["check_ok"], elapsed == 599)
                self.assertFalse(a.get("broken"))
                self.assertEqual(a["last_kind"], "ok" if elapsed == 599 else "other")
                self.assertEqual(self.live_files(), before)
                self.assertNotIn("last_txn", self.pool())
                self.assertFalse(self.journal_exists())
                self.assertEqual(self.home_calls(), home_calls)
                self.assertEqual(self.iso_calls(), [["usage", "--json"]] * iso_count)

    def test_14h_successful_use_save_and_add_each_clear_cooldown(self):
        self.seed()
        self.set_behavior({"refresh_on_usage": False})
        a_files = self.acct(0)["files"]
        b_files = self.acct(1)["files"]
        source = self.path("import-source")
        S.apply_exact(source, a_files)
        for cmd, initial, wanted_live, home, isolated in (
                (("use", "1"), b_files, a_files, [["usage", "--json"], ["login", "--status"], ["usage", "--json"]], []),
                (("save",), a_files, a_files, [["usage", "--json"]], []),
                (("add", "--from", source), b_files, b_files, [], [["login", "--status"], ["usage", "--json"]])):
            with self.subTest(command=cmd[0]):
                S.apply_exact(self.home, initial)
                pool = self.pool()
                pool.pop("last_txn", None)
                pool.pop("last_switch_at", None)
                pool["accounts"][0].update(live_rejects=2, live_rejected_at=S.now_iso())
                self.write_pool(pool)
                self.clear_calls()
                self.run_swap(*cmd)
                a = self.acct(0)
                self.assertEqual(a.get("live_rejects", 0), 0)
                self.assertNotIn("live_rejected_at", a)
                self.assertTrue(a["check_ok"])
                self.assertEqual(a["files"], a_files)
                self.assertEqual(self.live_files(), wanted_live)
                self.assertEqual("last_txn" in self.pool(), cmd[0] == "use")
                self.assertFalse(self.journal_exists())
                self.assertEqual(self.home_calls(), home)
                self.assertEqual(self.iso_calls(), isolated)

    # （当初标过 expectedFailure：认证失败被错误地计入非认证的连续拒绝计数。代码改对之后去掉了，现在是回归测试。）
    def test_14i_auth_rejection_does_not_create_live_cooldown_counter(self):
        self.seed()
        self.set_behavior({"refresh_on_usage": False})
        self.set_pooled(0, cred(A, access="BAD"))
        before = self.live_files()
        self.clear_calls()

        r = self.run_swap("use", "1", ok=False)

        self.assertEqual(r.returncode, 1)
        self.assertNotIn("已切换", r.stdout)
        self.assertEqual(self.live_files(), before)
        self.assertFalse(self.journal_exists())
        self.assertNotIn("last_txn", self.pool())
        self.assertEqual(self.home_calls(), [["usage", "--json"], ["login", "--status"]])
        self.assertEqual(self.iso_calls(), [])
        a = self.acct(0)
        self.assertEqual(a["last_kind"], "auth")
        self.assertTrue(a["broken"])
        self.assertEqual(a.get("live_rejects", 0), 0)
        self.assertNotIn("live_rejected_at", a)


# ======================================================================== 15. 原号切前复查与旧 broken

class Issue15AutoOutgoingRecheckAndStaleBrokenTest(Review2Base):
    """第 15 条：原号首次认证失败但切前复查恢复不换；复查失败/数字不全不换；旧 broken 不把网络错变失效。"""

    def test_15a_outgoing_auth_fail_then_recovers_on_recheck_cancels_switch(self):
        """原号首次查是认证失败，切前复查恢复成 75%：必须取消切换，留在 B，清除 broken，无 last_switch_at。"""
        self.seed()
        self.set_quota(**{B: {"gemini-5h": 1.0, "gemini-weekly": 0.75}, A: {"gemini-weekly": 0.25}})
        real_usage = S.query_usage
        live_calls = {"n": 0}

        def auth_fail_first_then_ok(h=None):
            if h is None:
                live_calls["n"] += 1
                if live_calls["n"] == 1:
                    return S.Q(None, 'oauth2: "invalid_grant"', "auth")
            return real_usage(h)

        with mock.patch.object(S, "query_usage", auth_fail_first_then_ok):
            rc, out, err = self.call("auto", "--once")

        self.assertEqual(rc, 0, err)
        self.assertEqual(live_calls["n"], 2, "原号首次认证失败后，切前仍须做复查")
        self.assertIn("已经恢复", out)
        self.assertNotIn("已切换", out)
        self.assertEqual(self.live_email(), B)
        self.assertEqual(self.live_files(), self.acct(1)["files"], "复查成功：现场刷新后的那份收进了池")
        self.assertFalse(self.acct(1).get("broken"))
        self.assertTrue(self.acct(1)["check_ok"])
        self.assertAlmostEqual(self.weekly(1), 0.75)
        self.assertNotIn("last_switch_at", self.pool())
        self.assertFalse(self.journal_exists())

    def test_15b_outgoing_recheck_net_fail_cancels_switch(self):
        """原号首次 0%，切前复查遇到网络失败：保守不换，留在原号，不标 broken，无 last_switch_at。"""
        self.seed()
        self.set_quota(**{B: {"gemini-5h": 0}, A: {"gemini-weekly": 0.8}})
        real_usage = S.query_usage
        live_calls = {"n": 0}

        def second_call_net_err(h=None):
            if h is None:
                live_calls["n"] += 1
                if live_calls["n"] == 2:
                    return S.Q(None, "dial tcp: i/o timeout", "other")
            return real_usage(h)

        with mock.patch.object(S, "query_usage", second_call_net_err):
            rc, out, err = self.call("auto", "--once")

        self.assertEqual(rc, 0, err)
        self.assertEqual(live_calls["n"], 2)
        self.assertNotIn("已切换", out)
        self.assertIn("这轮不换", out)
        self.assertEqual(self.live_email(), B)
        self.assertEqual(self.live_files(), self.acct(1)["files"])
        self.assertFalse(self.acct(1).get("broken"))
        self.assertNotIn("last_switch_at", self.pool())
        self.assertFalse(self.journal_exists())

    def test_15c_outgoing_recheck_incomplete_cancels_switch(self):
        """原号首次 0%，切前复查返回额度数字不全：保守不换，留在原号，无 last_switch_at。"""
        self.seed()
        self.set_quota(**{B: {"gemini-5h": 0}, A: {"gemini-weekly": 0.8}})
        real_usage = S.query_usage
        live_calls = {"n": 0}

        def second_call_incomplete(h=None):
            if h is None:
                live_calls["n"] += 1
                if live_calls["n"] == 2:
                    return S.Q({
                        "at": S.now_iso(),
                        "buckets": {
                            "gemini-5h": {"remaining": None, "reset": "2099-01-01T00:00:00Z"},
                            "gemini-weekly": {"remaining": 0.8, "reset": "2099-01-01T00:00:00Z"},
                        },
                    }, None, "ok")
            return real_usage(h)

        with mock.patch.object(S, "query_usage", second_call_incomplete):
            rc, out, err = self.call("auto", "--once")

        self.assertEqual(rc, 0, err)
        self.assertEqual(live_calls["n"], 2)
        self.assertNotIn("已切换", out)
        self.assertIn("这轮不换", out)
        self.assertEqual(self.live_email(), B)
        self.assertFalse(self.acct(1).get("broken"))
        self.assertNotIn("last_switch_at", self.pool())
        self.assertFalse(self.journal_exists())

    def test_15d_stale_broken_flag_does_not_turn_network_error_into_auth_failure(self):
        """原号池里留有旧 broken=True，本轮查额度只是网络错误（NET）：不能当成登录失效去换号。"""
        self.seed()
        # 先通过真实 list 给 B 标上 broken=True
        self.set_live(cred(B, access="REVOKED"))
        self.run_swap("list")
        self.assertTrue(self.acct(1).get("broken"))

        # 同一次登录（同 refresh_token）改为遇到网络错误
        self.set_live(cred(B, access="NET"))
        self.set_quota(**{A: {"gemini-weekly": 0.9}})
        r = self.run_swap("auto", "--once")

        self.assertEqual(self.live_email(), B, "旧 broken 不能把这次网络错误变成登录失效")
        self.assertIn("这轮不动", r.stdout)
        self.assertNotIn("登录失效", r.stdout)
        self.assertNotIn("last_switch_at", self.pool())
        self.assertFalse(self.journal_exists())
        self.assertEqual(self.acct(1).get("last_kind"), "other", "这一次是网络错误，要照这一次的结果记")


# ======================================================================== 16. 缺桶、异常数字与严格 JSON

class Issue16MissingBucketAndBadNumbersTest(Review2Base):
    """第 16 条：缺整个额度桶或 NaN/Infinity/-1/2 均算未知不参与决策；list --json 严格合法。"""

    def test_16a_omitted_bucket_is_unknown_for_active_and_candidate(self):
        """gemini-5h 或 gemini-weekly 整个缺失时算未知：当前号不动，候选不被选；scope=all 时 3p 缺失亦然。"""
        for missing in ("gemini-5h", "gemini-weekly"):
            with self.subTest(missing=missing):
                self.seed()
                self.run_swap("config", "others_ttl", "0")
                # 当前号 B 缺一个 Gemini 桶：不能靠另一个桶决定切换
                self.set_quota(**{B: {"gemini-5h": 0, "gemini-weekly": 0}, A: {"gemini-weekly": 0.9}})
                self.set_behavior({"per_email": {B: {"omit_buckets": [missing]}}})
                r = self.run_swap("auto", "--once")
                self.assertEqual(self.live_email(), B)
                self.assertIn("数字不全", r.stdout)

                # 候选 A 缺一个 Gemini 桶：B 为 0% 也不能选 A
                self.set_behavior({"per_email": {A: {"omit_buckets": [missing]}}})
                r = self.run_swap("auto", "--once")
                self.assertEqual(self.live_email(), B)
                self.assertIn("等恢复", r.stdout)

        # scope=all 时 3p 桶缺失同样算未知
        self.seed()
        self.run_swap("config", "others_ttl", "0")
        self.run_swap("config", "scope", "all")
        self.set_quota(**{B: {"gemini-5h": 0}, A: {"gemini-weekly": 0.9}})
        self.set_behavior({"per_email": {A: {"omit_buckets": ["3p-5h"]}}})
        self.run_swap("auto", "--once")
        self.assertEqual(self.live_email(), B)

    def test_16b_nan_inf_out_of_range_and_bool_fractions_are_unknown(self):
        """remaining_fraction 为 NaN/Infinity/-Infinity/-1/2/true 时均算未知，不参与自动切换决策。"""
        for raw in ("NaN", "Infinity", "-Infinity", "-1", "2", "true"):
            with self.subTest(raw=raw):
                self.seed()
                self.run_swap("config", "others_ttl", "0")
                self.set_quota(**{B: {"gemini-5h": 0}, A: {"gemini-weekly": 0.9}})

                # 候选 A 返回异常数字：不能被选中
                self.set_behavior({"per_email": {A: {"raw_fractions": {"gemini-5h": raw}}}})
                r = self.run_swap("auto", "--once")
                self.assertEqual(self.live_email(), B, f"候选返回 {raw} 时不能切换到它")
                self.assertIsNone(self.acct(0)["usage"]["buckets"]["gemini-5h"]["remaining"])

                # 当前号 B 返回异常数字：不动
                self.set_behavior({"per_email": {B: {"raw_fractions": {"gemini-5h": raw}}}})
                r = self.run_swap("auto", "--once")
                self.assertEqual(self.live_email(), B, f"当前号返回 {raw} 时应算未知不动")
                self.assertIn("数字不全", r.stdout)

    def test_16c_list_json_is_strict_valid_json_even_when_agy_returns_nan_or_inf(self):
        """即使 agy 返回 NaN/Infinity，list --json 输出仍必须是严格合法 JSON（禁止 NaN/Infinity 常量）。"""
        self.seed()
        self.set_behavior({
            "per_email": {
                B: {"raw_fractions": {"gemini-5h": "NaN", "gemini-weekly": "Infinity"}},
                A: {"raw_fractions": {"gemini-5h": "-1", "gemini-weekly": "2"}},
            }
        })
        r = self.run_swap("list", "-r", "--json")

        def reject_constant(token):
            raise ValueError(f"非标准 JSON 常量：{token}")

        data = json.loads(r.stdout, parse_constant=reject_constant)
        b_bk = data["accounts"][1]["usage"]["buckets"]
        a_bk = data["accounts"][0]["usage"]["buckets"]
        self.assertIsNone(b_bk["gemini-5h"]["remaining"])
        self.assertIsNone(b_bk["gemini-weekly"]["remaining"])
        self.assertIsNone(a_bk["gemini-5h"]["remaining"])
        self.assertIsNone(a_bk["gemini-weekly"]["remaining"])


# ======================================================================== 17. 池里 mixed 记录

class Issue17MixedPoolRecordTest(Review2Base):
    """第 17 条：池里 mixed 记录不能被查、不能被标为验证成功、不能挡住后面正常候选。"""

    def test_17a_020_mixed_record_not_queried_not_verified_and_does_not_block_d(self):
        """0.2.0 造出的混合池记录：list -r 不查它、不标验证成功；auto --once 跳过它直接切到正常候选 D。"""
        old_py = self.extract_old_020()
        if old_py is not None:
            self.set_live(cred(A))
            self.run_old(old_py, "save")
            # 现场混着 B 的老文件和 C 的统一文件，用 0.2.0 save 造出混合池记录
            self.set_live(cred(B))
            self.put(UNIFIED, json.dumps(cred(C, unified=True)))
            self.run_old(old_py, "save")
            self.run_old(old_py, "use", "1")
        else:
            # 无 .git 副本兜底：构造与 0.2.0 完全等价的 version=2 混合旧池（#2 C 混着 B 的老文件和 C 的统一文件）
            os.makedirs(self.data_dir, mode=0o700, exist_ok=True)
            a_tok = json.dumps(cred(A))
            self.set_live(cred(A))
            self.write_pool({
                "version": 2,
                "accounts": [
                    {"email": A, "files": {LEGACY: a_tok}, "saved_at": S.now_iso()},
                    {"email": C, "files": {LEGACY: json.dumps(cred(B)), UNIFIED: json.dumps(cred(C, unified=True))},
                     "saved_at": S.now_iso()},
                ],
            })
            os.chmod(self.pool_path, 0o600)
        # 再用新程序加入正常候选 D
        self.run_swap("add", stdin=D + "\n")
        self.assertEqual(self.emails(), [A, C, D])

        # list -r 不能在隔离目录查混合记录 #2 C，也不能标 fresh/check_ok
        self.clear_calls()
        r_list = self.run_swap("list", "-r", "--json")
        data = json.loads(r_list.stdout)
        self.assertFalse(data["accounts"][1]["record_ok"])
        self.assertFalse(data["accounts"][1]["fresh"])
        self.assertFalse(self.acct(1).get("check_ok"))
        iso_calls = [c for c in self.agy_calls() if c["home"] != self.home]
        self.assertEqual(len(iso_calls), 1, "只应隔离查询正常的 D，不得查混合记录 #2")

        # auto --once：A 为 0%，跳过混合记录 #2，直接切到 #3 D
        self.set_quota(**{A: {"gemini-5h": 0}, C: {"gemini-weekly": 1.0}, D: {"gemini-weekly": 0.75}})
        self.run_swap("config", "others_ttl", "0")
        self.run_swap("config", "min_dwell", "0")
        self.clear_calls()
        r_auto = self.run_swap("auto", "--once")
        self.assertEqual(self.live_email(), D, "混合记录不能挡住后面的正常候选 D")
        self.assertFalse(self.acct(1).get("check_ok"))
        self.assertIn("已切换", r_auto.stdout)

    def test_17b_same_email_dual_rt_mixed_record_with_stale_100_skipped_and_use_refused(self):
        """池里记录是同邮箱双刷新令牌（且带历史 100% 和 check_ok=True）：auto 跳过它切 D，手动 use 也拒绝。"""
        self.seed()
        self.run_swap("add", stdin=D + "\n")
        self.run_swap("use", "1")  # 现场 A，池里 #1 A, #2 B, #3 D
        pool = self.pool()
        pool["accounts"][1]["files"][UNIFIED] = json.dumps(cred(B, unified=True, rt="rt-another-b"))
        pool["accounts"][1]["check_ok"] = True
        pool["accounts"][1]["usage"] = {
            "at": S.now_iso(),
            "buckets": {
                "gemini-5h": {"remaining": 1.0, "reset": "2099-01-01T00:00:00Z"},
                "gemini-weekly": {"remaining": 1.0, "reset": "2099-01-01T00:00:00Z"},
            },
        }
        self.write_pool(pool)

        # 手动 use 2 必须拒绝，而且是「没把它放进现场」的拒绝（不是放进去验证没过再撤回来）
        live_raw = dict(self.live_files())
        self.clear_calls()
        r_use = self.run_swap("use", "2", ok=False)
        self.assertEqual(r_use.returncode, 1)
        self.assertNotIn("Traceback", r_use.stderr)
        self.assertEqual(self.live_email(), A)
        self.assertNotIn(["login", "--status"], self.home_calls(), "记录有问题的号根本不该被放进现场去验证")
        self.assertFalse(self.exists(UNIFIED))
        self.assertEqual(self.rt_of(self.live_files()), self.rt_of(live_raw))
        self.assertFalse(self.journal_exists())
        self.assertEqual(json.loads(self.run_swap("list", "--cached", "--json").stdout)["active"], A)

        # 自动切换必须跳过 #2 B，直接切到 #3 D
        self.set_quota(**{A: {"gemini-5h": 0}, D: {"gemini-weekly": 0.75}})
        self.run_swap("config", "min_dwell", "0")
        self.run_swap("auto", "--once")
        self.assertEqual(self.live_email(), D)


# ======================================================================== 18. 暂停语义与健壮性

class Issue18PauseBehaviorTest(Review2Base):
    """第 18 条：候选查询期间 pause 不切换；paused_until 不删文件；乱码按永久暂停；暂停时不处理切换记录。
    暂停来得更晚的三个时机（等池锁时、复查原号时、切换记录已经写下之后）分别由 18f / 18g / 18h 守着。"""

    def test_18a_pause_during_candidate_scan_prevents_switch(self):
        """候选列表查询期间执行了 pause：这一轮不再切换，现场保留原号、无 last_switch_at。"""
        self.low()
        self.run_swap("config", "others_ttl", "0")
        real_qa = S.query_account

        def query_then_pause(pool, i):
            res = real_qa(pool, i)
            self.run_swap("pause")
            return res

        with mock.patch.object(S, "query_account", query_then_pause):
            rc, out, err = self.call("auto", "--once")

        self.assertEqual(rc, 0, err)
        self.assertIn("已暂停", out)
        self.assertNotIn("已切换", out)
        self.assertEqual(self.live_email(), B)
        self.assertNotIn("last_switch_at", self.pool())
        self.assertEqual(S.paused_until(), "forever")

    def test_18b_pause_during_pre_switch_recheck_prevents_switch(self):
        """候选缓存介于 RECHECK_AGE(60s) 与 others_ttl(900s) 之间，在动手前当场再查期间执行了 pause：
        按规矩（PLAN-0.5：真正动手前在关口锁内再看暂停；候选重查期间执行了 pause，这一轮不再切换）不应切换。
        """
        self.low()
        # 把 A 的 checked_at 设为 120 秒前（大于 RECHECK_AGE=60，小于默认 others_ttl=900）
        pool = self.pool()
        pool["accounts"][0]["checked_at"] = (S.now_utc() - datetime.timedelta(seconds=120)).isoformat(timespec="seconds")
        self.write_pool(pool)

        real_qa = S.query_account
        called = {"n": 0}

        def recheck_then_pause(p, i):
            called["n"] += 1
            res = real_qa(p, i)
            self.run_swap("pause")
            return res

        with mock.patch.object(S, "query_account", recheck_then_pause):
            rc, out, err = self.call("auto", "--once")

        self.assertEqual(rc, 0, err)
        self.assertEqual(called["n"], 1)
        self.assertIn("已暂停", out)
        self.assertNotIn("已切换", out)
        self.assertEqual(self.live_email(), B, "当场再查期间已暂停，这一轮绝不能切换")
        self.assertNotIn("last_switch_at", self.pool())

    def test_18c_paused_until_does_not_delete_expired_pause_file(self):
        """暂停文件已过期时 paused_until() 返回 None，但不能顺手删除暂停文件。"""
        self.seed()
        expired = (S.now_utc() - datetime.timedelta(days=1)).isoformat(timespec="seconds")
        self.write_raw_pause(expired)

        self.assertIsNone(S.paused_until())
        self.assertTrue(os.path.exists(S.pause_path()), "paused_until() 必须只读，不能删除过期暂停文件")
        self.assertEqual(self.read_bytes(S.pause_path()), expired.encode("utf-8"))

    def test_18d_garbled_pause_file_treated_as_forever_without_traceback(self):
        """暂停文件是乱码字节时按一直暂停算，auto --once 与 status 都不出 traceback。"""
        self.low()
        self.write_raw_pause(b"\xff\xfe\x80\x81\x00")

        self.assertEqual(S.paused_until(), "forever")
        r_auto = self.run_swap("auto", "--once")
        self.assertIn("已暂停", r_auto.stdout)
        self.assertNotIn("Traceback", r_auto.stderr)
        self.assertEqual(self.live_email(), B)

        r_st = self.run_swap("status")
        self.assertIn("已暂停", r_st.stdout)
        self.assertNotIn("Traceback", r_st.stderr)

        # 读得出来、但既不是 forever 也不是一个时间：同样按一直暂停算（宁可多停，不能当成没暂停）
        self.write_raw_pause("下周二再说")
        self.assertEqual(S.paused_until(), "forever")
        self.clear_calls()
        r_auto2 = self.run_swap("auto", "--once")
        self.assertIn("已暂停", r_auto2.stdout)
        self.assertEqual(self.live_email(), B)
        self.assertEqual(self.agy_calls(), [], "暂停时不查额度")
        self.assertNotIn("last_switch_at", self.pool())

    def test_18e_paused_auto_does_not_process_pending_journal(self):
        """暂停时自动循环什么都不做，连未了结的（切了一半的合格 v2）切换记录也不处理。"""
        self.seed()
        before = {LEGACY: self.read(LEGACY)}
        target = {UNIFIED: json.dumps(cred("u@new.com", unified=True)), SESSION: ""}
        self.make_journal(before, "u@new.com", target)
        self.assertIsNotNone(S.load_journal(), "测试前提必须是合格的 0.5 v2 切换记录")
        self.put(UNIFIED, target[UNIFIED])
        j_raw = self.read_bytes(S.journal_path())

        live_raw = dict(self.live_files())
        pool_raw = self.pool_bytes()

        self.run_swap("pause")
        self.clear_calls()
        r = self.run_swap("auto", "--once")
        self.assertIn("已暂停", r.stdout)
        self.assertTrue(self.exists(UNIFIED), "暂停时不能动现场")
        self.assertTrue(self.exists(LEGACY))
        self.assertEqual(self.live_files(), live_raw)
        self.assertTrue(self.journal_exists(), "暂停时连切换记录也不能处理")
        self.assertEqual(self.read_bytes(S.journal_path()), j_raw)
        self.assertEqual(self.pool_bytes(), pool_raw, "暂停时不动账号池")
        self.assertEqual(self.agy_calls(), [], "暂停时不查额度")

        # 对照：resume 之后同一条命令就会去处理那份记录（切了一半的撤回到 B）
        self.set_behavior({"refresh_on_usage": False})  # 撤回后这一轮还会查一次 B 的额度，别让假 agy 刷新令牌，方便逐字节比
        self.run_swap("resume")
        self.run_swap("auto", "--once")
        self.assertFalse(self.journal_exists())
        self.assertEqual(self.live_files(), before)

    def _half_switched_journal(self):
        """seed 之后留一份没提交的合格 v2 记录（B → u），现场切了一半：B 的老令牌还在，u 的新版令牌已写入。"""
        self.seed()
        before = {LEGACY: self.read(LEGACY)}
        target = {UNIFIED: json.dumps(cred("u@new.com", unified=True)), SESSION: ""}
        self.make_journal(before, "u@new.com", target)
        self.put(UNIFIED, target[UNIFIED])
        return before, target

    def test_18f_pause_while_waiting_for_pool_lock_still_skips_pending_journal(self):
        """自动切换开头看暂停的时候还没暂停，等账号池锁的这段时间里才 pause：
        拿到池锁之后、处理上次没做完的切换之前，要在关口锁里再看一次暂停 —— 看到了就什么都不做
        （不撤回那份切了一半的记录、不查额度、不动账号池）。"""
        self._half_switched_journal()
        j_raw = self.journal_bytes()
        live_raw = dict(self.live_files())
        pool_raw = self.pool_bytes()
        real_lock = S.pool_lock
        entered = {"n": 0}

        @contextlib.contextmanager
        def lock_granted_after_someone_paused(wait=None):
            with real_lock(wait):
                entered["n"] += 1
                if entered["n"] == 1:
                    self.run_swap("pause")  # pause 只排关口锁，不等账号池锁，所以这时能完成
                yield

        self.clear_calls()
        with mock.patch.object(S, "pool_lock", lock_granted_after_someone_paused):
            rc, out, err = self.call("auto", "--once")

        self.assertEqual(entered["n"], 1)
        self.assertEqual(rc, 0, err)
        self.assertIn("已暂停", out)
        self.assertEqual(self.live_files(), live_raw, "暂停之后不能再去撤回那份切了一半的记录")
        self.assertEqual(self.journal_bytes(), j_raw)
        self.assertEqual(self.pool_bytes(), pool_raw)
        self.assertEqual(self.agy_calls(), [])

    def test_18g_pause_during_outgoing_recheck_is_caught_at_the_gate(self):
        """暂停来得更晚：候选已经挑好、循环里那次「先看一眼暂停」也过了，正在复查原号的那几秒里才 pause。
        只有关口（拿关口锁 → 看暂停 → 写切换记录）能拦住：pause 返回之后，不能再有新的自动切换开始 ——
        不写切换记录、不动现场。"""
        self.low()
        real_usage, real_wj = S.query_usage, S.write_journal
        seen = {"live_queries": 0, "journals": 0}

        def pause_during_outgoing_recheck(h=None):
            if h is None:
                seen["live_queries"] += 1
                if seen["live_queries"] == 2:  # 第 1 次是这一轮开头查当前号，第 2 次是切走前复查原号
                    self.run_swap("pause")
            return real_usage(h)

        def count_journal(j):
            seen["journals"] += 1
            return real_wj(j)

        with mock.patch.object(S, "query_usage", pause_during_outgoing_recheck), \
                mock.patch.object(S, "write_journal", count_journal):
            rc, out, err = self.call("auto", "--once")

        self.assertEqual(rc, 0, err)
        self.assertEqual(seen["live_queries"], 2, "必须确实是在切走前复查原号时才暂停的")
        self.assertIn("已暂停", out)
        self.assertNotIn("已切换", out)
        self.assertEqual(seen["journals"], 0, "pause 返回之后不能再写下新的切换记录")
        self.assertEqual(self.live_email(), B)
        self.assertEqual(self.live_files(), self.acct(1)["files"])
        self.assertFalse(self.journal_exists())
        self.assertNotIn("last_switch_at", self.pool())
        self.assertEqual(S.paused_until(), "forever")

    def test_18h_switch_already_journaled_when_pause_returns_is_completed(self):
        """另一半保证：pause 返回时切换记录已经写下的那一次要做完，即使还没动现场；
        之后的轮次才不再换号。"""
        self.low()
        self.set_behavior({"refresh_on_usage": False})
        real_write = S.write_journal
        seen = {}

        def pause_after_first_step_is_recorded(j):
            real_write(j)
            # step=0 的初始记录还在关口锁里，不能同步等待另一个进程 pause。
            if j["step"] == 1 and not j.get("undone") and not seen:
                disk = self.read_journal()
                seen.update(step=disk["step"], txn=disk["id"], live=self.live_files(), before=disk["before"])
                self.run_swap("pause")
                seen["pause"] = S.paused_until()

        self.clear_calls()
        with mock.patch.object(S, "write_journal", pause_after_first_step_is_recorded):
            rc, out, err = self.call("auto", "--once")

        self.assertTrue(seen, "必须在切换记录落盘后、首个文件写入前运行 pause")
        self.assertEqual(seen["step"], 1)
        self.assertEqual(seen["live"], seen["before"])
        self.assertEqual(seen["pause"], "forever")
        self.assertEqual(rc, 0, err)
        self.assertIn("已切换到 #1 " + A, out)
        self.assertEqual(self.live_email(), A)
        self.assertEqual(self.live_files(), self.acct(0)["files"])
        self.assertIn("last_switch_at", self.pool())
        self.assertEqual(self.pool().get("last_txn"), seen["txn"])
        self.assertFalse(self.journal_exists())
        self.assertEqual(self.home_calls(), [["usage", "--json"], ["usage", "--json"],
                                             ["login", "--status"], ["usage", "--json"]])
        self.assertEqual(self.iso_calls(), [])
        pool_raw, live = self.pool_bytes(), self.live_files()
        # 这里直接跑一轮；同进程调用 cmd_auto 后，全局 auto.lock 要到进程退出才释放。
        self.clear_calls()
        cfg, _ = S.load_config()
        self.assertIn("暂停", S.auto_cycle(cfg))
        self.assertEqual(self.agy_calls(), [])
        self.assertEqual(self.pool_bytes(), pool_raw)
        self.assertEqual(self.live_files(), live)
        self.assertFalse(self.journal_exists())


# ======================================================================== 19. 临时目录与中断保留

class Issue19KeepIsoAndAddInterruptAndStaleTest(Review2Base):
    """第 19 条：隔离查询成功但存池失败留 kept-iso-*；add Ctrl-C 读不全留目录；add --from 旧 iso-* 不先删；
    cleanup_stale 只清过期又没记号的 iso-*。"""

    def test_19a_query_account_save_failure_keeps_refreshed_iso_dir(self):
        """query_account 查成功但 save_pool 失败（OSError/Ctrl-C）：临时目录改名 kept-iso-* 保留且不被 cleanup_stale 删。"""
        self.seed()
        pool_before = self.read_bytes(self.pool_path)

        with mock.patch.object(S, "save_pool", side_effect=OSError(28, "No space left on device")):
            with self.assertRaises(OSError):
                S.query_account(self.pool(), 0)

        self.assertEqual(self.read_bytes(self.pool_path), pool_before)
        self.assertEqual(self.leftovers("iso-"), [])
        kept = self.leftovers("kept-iso-")
        self.assertEqual(len(kept), 1, "查成功但存池失败，必须把隔离目录改名成 kept-iso-* 留下来")
        kept_dir = os.path.join(self.data_dir, kept[0])
        self.assertTrue(os.path.exists(os.path.join(kept_dir, S.KEEP_MARK)), "留存目录必须带 KEEP_MARK 记号")
        with open(os.path.join(kept_dir, LEGACY), encoding="utf-8") as f:
            saved_tok = json.load(f)
        self.assertEqual(saved_tok["token"]["access_token"], "ok+r+r", "kept-iso-* 里必须保留刷新后的最新令牌")

        # 即使 kept-iso-* 很旧，cleanup_stale 也不能删它
        os.utime(kept_dir, (1, 1))
        S.cleanup_stale()
        self.assertTrue(os.path.isdir(kept_dir))

        # 0.5 乙8：调 agy 期间就被中断（存池前）同样留存 kept-iso-*
        with mock.patch.object(S, "query_usage", side_effect=KeyboardInterrupt):
            with self.assertRaises(KeyboardInterrupt):
                S.query_account(self.pool(), 0)
        self.assertEqual(len(self.leftovers("kept-iso-")), 2)

        # KeyboardInterrupt 发生在 save_pool 同样留下 kept-iso-*；_import_login 存池失败也留 kept-iso-*
        with mock.patch.object(S, "save_pool", side_effect=KeyboardInterrupt):
            with self.assertRaises(KeyboardInterrupt):
                S.query_account(self.pool(), 0)
        self.assertEqual(len(self.leftovers("kept-iso-")), 3)

        src = os.path.join(self.home, "src_imp_fail")
        os.makedirs(os.path.join(src, ".gemini", "antigravity-cli"))
        with open(os.path.join(src, LEGACY), "w", encoding="utf-8") as f:
            json.dump(cred(C), f)
        with mock.patch.object(S, "save_pool", side_effect=OSError(28, "No space left on device")):
            rc, _out, err = self.call("add", "--from", src)
        self.assertNotEqual(rc, 0)
        self.assertNotIn("Traceback", err)
        self.assertEqual(len(self.leftovers("kept-iso-")), 4)

        # 改名留存失败时：stderr 必须说出来，且带 KEEP_MARK 的原 iso-* 不会被 cleanup_stale 清理
        with mock.patch.object(S, "save_pool", side_effect=OSError(28, "No space left on device")), \
                mock.patch.object(S.os, "rename", side_effect=OSError(13, "Permission denied")):
            rc, _out, err = self.call("add", "--from", src)
        self.assertNotEqual(rc, 0)
        self.assertIn("改名留存没成", err)
        marked_isos = self.leftovers("iso-")
        self.assertEqual(len(marked_isos), 1)
        marked_dir = os.path.join(self.data_dir, marked_isos[0])
        self.assertTrue(os.path.exists(os.path.join(marked_dir, S.KEEP_MARK)))
        os.utime(marked_dir, (1, 1))
        S.cleanup_stale()
        self.assertTrue(os.path.isdir(marked_dir), "带 KEEP_MARK 的 iso-* 绝不能被 cleanup_stale 删掉")

    def test_19b_add_ctrl_c_with_unreadable_login_file_keeps_login_dir(self):
        """add 登录后 Ctrl-C 且临时登录目录里的文件读不全：必须保留 login-* 目录，不能删掉。"""
        self.set_live(cred(A))

        before = self.live_files()
        hits = []
        big_token = (json.dumps(cred(B)) + " " * S.MAX_AUTH_FILE).encode("utf-8")

        def login_writes_oversized_then_ctrl_c(cmd, *, env, cwd):
            self.assertEqual(cmd, [self.env["AGYSWAP_AGY"], "login", "--no-browser"])
            self.assertEqual(env["HOME"], cwd)
            self.assertEqual(os.path.dirname(cwd), self.data_dir)
            hits.append(cwd)
            big_path = os.path.join(cwd, LEGACY)
            os.makedirs(os.path.dirname(big_path), exist_ok=True)
            with open(big_path, "wb") as f:
                f.write(big_token)
            raise KeyboardInterrupt

        self.clear_calls()
        with mock.patch.object(S, "_run_child", login_writes_oversized_then_ctrl_c):
            rc, _out, err = self.call("add")

        self.assertEqual(rc, 130)
        kept = self.leftovers("login-")
        self.assertEqual(len(kept), 1, "Ctrl-C 时登录文件读不全，login-* 目录必须留着")
        kept_dir = os.path.join(self.data_dir, kept[0])
        self.assertEqual(hits, [kept_dir])
        self.assertEqual(self.read_bytes(os.path.join(kept_dir, LEGACY)), big_token)
        self.assertEqual(self.live_files(), before)
        self.assertIn("已中断", err)
        self.assertNotIn("Traceback", err)
        self.assertEqual(self.agy_calls(), [])
        self.assertFalse(self.journal_exists())
        self.assertFalse(os.path.exists(self.pool_path))

    def test_19c_add_from_old_iso_dir_not_cleaned_before_import(self):
        """add --from 指向 data_dir 下一个很旧的 iso-* 目录：不能先被 cleanup_stale 删掉，且原样保留。"""
        self.seed()
        old_iso = os.path.join(self.data_dir, "iso-stale-backup")
        S.apply_exact(old_iso, {LEGACY: json.dumps(cred(C))})
        os.utime(old_iso, (1, 1))
        src_tok_before = self.read_bytes(os.path.join(old_iso, LEGACY))

        r = self.run_swap("add", "--from", old_iso)

        self.assertIn(C, r.stdout)
        self.assertIn(C, self.emails())
        self.assertTrue(os.path.isdir(old_iso), "来源 iso-* 目录不能被清理掉")
        self.assertEqual(self.read_bytes(os.path.join(old_iso, LEGACY)), src_tok_before)

    def test_19d_cleanup_stale_only_removes_expired_unmarked_iso_dirs(self):
        """过期隔离目录只有能证实是本版创建且无留存记号才删；旧目录、显式留存、
        未过期目录、备份、切换记录以及账号池不得动。"""
        self.seed()
        tok = json.dumps(cred(C))

        def old_dir(name):
            d = os.path.join(self.data_dir, name)
            os.makedirs(os.path.join(d, ".gemini", "antigravity-cli"))
            with open(os.path.join(d, LEGACY), "w", encoding="utf-8") as f:
                f.write(tok)
            os.utime(d, (1, 1))
            return d

        files = {LEGACY: tok}
        expired = self.make_cleanup_iso(files)
        marked = self.make_cleanup_iso(files, keep=True)
        fresh = self.make_cleanup_iso(files, age=60)
        kept = [old_dir("login-unfinished"), old_dir("kept-iso-from-04-without-mark"),
                old_dir("iso-crashed-without-proof"), old_dir("probe-from-old-version"), marked, fresh]
        bak = os.path.join(self.data_dir, "replaced-20260101-000000-abc.json")
        with open(bak, "w", encoding="utf-8") as f:
            f.write("{}")
        os.utime(bak, (1, 1))
        pool_raw = self.pool_bytes()
        live = self.live_files()
        self.make_journal(live, A, self.acct(0)["files"], step=0)
        journal_raw = self.journal_bytes()
        self.clear_calls()

        S.cleanup_stale()

        self.assertFalse(os.path.exists(expired), "有创建证明、过期且无留存记号的目录该清掉")
        for d in kept:
            self.assertTrue(os.path.isdir(d), f"不该被清理：{d}")
            self.assertEqual(self.read_bytes(os.path.join(d, LEGACY)), tok.encode("utf-8"))
        self.assertEqual(self.read_bytes(bak), b"{}")
        self.assertEqual(self.pool_bytes(), pool_raw)
        self.assertEqual(self.journal_bytes(), journal_raw)
        self.assertEqual(self.live_files(), live)
        self.assertEqual(self.agy_calls(), [])

    def test_19e_add_start_failure_leaves_no_login_dir(self):
        self.seed()
        raw, live = self.pool_bytes(), self.live_files()
        not_executable = self.path("not-executable-fake-agy")
        self.put("not-executable-fake-agy", "dummy test file\n")  # 0600：不会执行
        self.clear_calls()
        for override, message in ((None, "找不到 agy 程序"), (not_executable, "运行 agy 失败")):
            with self.subTest(has_override=override is not None):
                env = {**self.env, "PATH": self.path("empty-path")}
                env.pop("AGYSWAP_AGY")
                if override is not None:
                    env["AGYSWAP_AGY"] = override
                p = subprocess.run([sys.executable, AGYSWAP, "add"], env=env, input="",
                                   capture_output=True, text=True, timeout=120)
                self.assertEqual(p.returncode, 1)
                self.assertIn(message, p.stderr)
                self.assertEqual(self.leftovers("login-"), [])
                self.assertEqual(self.pool_bytes(), raw)
                self.assertEqual(self.live_files(), live)
                self.assertFalse(self.journal_exists())
                self.assertEqual(self.agy_calls(), [])


# ======================================================================== 20. 错误分类与 usage 解析

class Issue20ErrorClassifyAndUsageParsingTest(Review2Base):
    """第 20 条：长输出保留认证分类；第三方未登录不算主账号；usage 非 0 + SUCCESS 不算成功；畸形 groups 不崩溃。"""

    def test_20a_long_error_output_keeps_auth_classification(self):
        """认证原因后（或前）跟着几百字诊断信息：仍在完整输出上判成 auth，list 标 broken、add 拒绝。"""
        self.seed()
        tail_noise = "x" * 500
        main_error = ('Error: Eligibility check failed: Post "https://daily-cloudcode-pa.googleapis.com/v1internal:'
                      'loadCodeAssist": oauth2: "invalid_grant" "Bad Request"')
        for stdout_s, stderr_s, expected in (
            ('{"status":"ERROR"}\n', 'oauth2: "invalid_grant" ' + tail_noise, "error"),
            ('{"status":"ERROR","detail":"' + tail_noise + '"}\n', 'UNAUTHENTICATED: please sign in', "error"),
            # 原因落在显示截短的中段：泛用诊断是反证，明确主账号文案仍是失效证据。
            ("debug: " + "a" * 400, "trace: " + "b" * 400 + '\ninvalid_grant\n' + "c" * 400, "error"),
            ("debug: " + "a" * 400, "trace: " + "b" * 400 + "\n" + main_error + "\n" + "c" * 400, "auth"),
        ):
            with self.subTest(stderr_prefix=stderr_s[:20]):
                self.set_behavior({"usage_stdout": stdout_s, "usage_stderr": stderr_s, "usage_exit_code": 1})
                q = S.query_usage()
                self.assertIsNone(q.usage)
                self.assertEqual(q.kind, expected)
                self.assertLess(len(q.err), 400, "显示用的错误文字要截短")
        self.assertNotIn("invalid_grant", q.err, "测试前提：最后这个例子里，认证原因确实落在显示时被截掉的那一段")

        # 对照：同样长的输出里没有认证原因，就只是 other，不能因为输出长就当成登录失效
        self.set_behavior({"usage_stdout": "debug: " + "a" * 400 + "\n",
                           "usage_stderr": "trace: " + "b" * 400 + "\ndial tcp: i/o timeout\n" + "c" * 400,
                           "usage_exit_code": 1})
        self.assertEqual(S.query_usage().kind, "other")

        # 端到端：长错误输出通过 list 正确标成 broken，且 add --from 拒绝导入
        self.set_behavior({
            "usage_stdout": '{"status":"ERROR"}\n',
            "usage_stderr": main_error + "\n" + "z" * 600,
            "usage_exit_code": 1,
        })
        self.run_swap("list")
        self.assertTrue(self.acct(1).get("broken"))

        a_before = dict(self.acct(0)["files"])
        src = os.path.join(self.home, "src_long_err")
        os.makedirs(os.path.join(src, ".gemini", "antigravity-cli"))
        with open(os.path.join(src, LEGACY), "w", encoding="utf-8") as f:
            json.dump(cred(A, rt="rt-long-err-new"), f)
        r_add = self.run_swap("add", "--from", src, ok=False)
        self.assertIn("被拒", r_add.stderr)
        self.assertEqual(self.acct(0)["files"], a_before)

    def test_20b_third_party_not_signed_in_not_main_account_auth_failure(self):
        """Not signed in to github.com. 与 not signed in to MCP server x 不算主账号未登录。"""
        not_main = [
            ("Not signed in to github.com.", "other"),
            ("not signed in to MCP server sentry", "other"),
            ("Error: not signed in to Google Cloud.", "other"),
            ("the remote rejected the stored HTTPS credentials; they may be expired or revoked.", "error"),
            ("git repository: 401 unauthorized", "error"),
            ("MCP server sentry: not signed in.", "error"),
            ("github extension is not signed in", "error"),
        ]
        for msg, kind in not_main:
            with self.subTest(msg=msg):
                self.assertEqual(S.classify_error(msg), kind)
                self.set_behavior({"status_stdout": msg + "\n", "status_exit_code": 1})
                st, email, _out = S.login_status()
                self.assertEqual(st, "error", f"{msg!r} 不能被判成主账号未登录(out)")
                self.assertIsNone(email)

        # 对照：真正的主账号未登录仍须判为 auth / out
        real_out = [
            "Not signed in.",
            "not signed in; run 'agy login' to sign in",
            "You are not logged into Antigravity.",
        ]
        for msg in real_out:
            with self.subTest(real_msg=msg):
                self.assertEqual(S.classify_error(msg), "auth")
                self.set_behavior({"status_stdout": msg + "\n", "status_exit_code": 1})
                st, _email, _out = S.login_status()
                self.assertEqual(st, "out")
                # 直接的未登录文案只有和非零退出码一起才成立。
                for code, want in ((0, "error"), (2, "out")):
                    self.set_behavior({"status_stdout": msg + "\n", "status_exit_code": code})
                    self.assertEqual(S.login_status()[0], want, f"退出码 {code} + {msg!r}")

        # 混合输出里的通用认证错误可能是第三方消息的续行；只有明确的主账号行可以独立成立。
        self.assertEqual(S.classify_error("MCP server sentry: 401 unauthorized\ndial tcp: i/o timeout"), "error")
        self.assertEqual(S.classify_error("plugin foo: token expired or revoked\nUNAUTHENTICATED: please sign in"), "error")
        for msg, kind, status in (
            ("Not signed in.", "error", "error"),
            ("You are not logged into Antigravity.", "auth", "out"),
            ("Error: not signed in (saved credentials are expired or revoked); run 'agy login' to sign in", "auth", "out"),
        ):
            with self.subTest(mixed_status=msg):
                output = "MCP server sentry: not signed in.\n" + msg
                self.assertEqual(S.classify_error(output), kind)
                self.set_behavior({"status_stdout": output, "status_exit_code": 1})
                self.assertEqual(S.login_status()[:2], (status, None))

    def test_20c_usage_nonzero_exit_with_success_payload_is_failure(self):
        """agy usage 退出码非 0 但 stdout 写了 SUCCESS：不算成功，save 必须拒绝入池。"""
        self.set_live(cred(A))
        self.set_behavior({"usage_exit_code": 1})

        q = S.query_usage()
        self.assertIsNone(q.usage)
        self.assertEqual(q.kind, "other")

        self.run_swap("save", ok=False)
        self.assertFalse(os.path.exists(self.pool_path))

    def test_20d_malformed_groups_structure_fails_without_crashing(self):
        """usage 返回的 groups 结构不对（null、非列表、元素非对象、buckets 非列表等）：不崩溃，算失败。"""
        self.seed()
        bad_payloads = [
            {"status": "SUCCESS", "command": {"data": {"groups": None}}},
            {"status": "SUCCESS", "command": {"data": {"groups": "oops"}}},
            {"status": "SUCCESS", "command": {"data": {"groups": [123]}}},
            {"status": "SUCCESS", "command": {"data": {"groups": [{"buckets": "not-a-list"}]}}},
            {"status": "SUCCESS", "command": {"data": {"groups": [{"buckets": [None]}]}}},
            {"status": "SUCCESS", "command": {"data": {"groups": []}}},
            {"status": "SUCCESS", "command": None},
        ]
        for idx, payload in enumerate(bad_payloads):
            with self.subTest(case=idx):
                self.set_behavior({"usage_stdout": json.dumps(payload), "usage_exit_code": 0})
                q = S.query_usage()
                self.assertIsNone(q.usage)
                self.assertEqual(q.kind, "other")

        # 端到端 list --json 不崩溃、无 Traceback、记录查询失败
        self.set_behavior({
            "usage_stdout": json.dumps({"status": "SUCCESS", "command": {"data": {"groups": [123]}}}),
            "usage_exit_code": 0,
        })
        r = self.run_swap("list", "--json")
        self.assertNotIn("Traceback", r.stderr)
        data = json.loads(r.stdout)
        self.assertFalse(data["accounts"][1]["fresh"])
        self.assertFalse(self.acct(1)["check_ok"])

    def test_20e_colored_and_compound_service_errors_do_not_mark_main_login_broken(self):
        self.seed()
        before = self.live_files()
        cases = (("plugins invalid_grant", "error"), ("remotes invalid_grant", "error"),
                 ("repositories invalid_grant", "error"), ("mcp_server invalid_grant", "error"),
                 ("github_token invalid_grant", "error"), ("m\x1b[31mcp invalid_grant", "error"),
                 ("invalid_\x1b[31mgrant", "auth"), ("plugins invalid_grant\n401 Unauthorized", "error"))
        for text, kind in cases:
            with self.subTest(text=text, expected=kind):
                self.assertEqual(S.classify_error(text), kind)
        self.set_behavior({"usage_stderr": "m\x1b[31mcp_server invalid_grant", "usage_exit_code": 1})
        self.clear_calls()

        r = self.run_swap("auto", "--once")

        self.assertIn("这轮不动", r.stdout)
        self.assertNotIn("登录失效", r.stdout)
        self.assertEqual(self.acct(1)["last_kind"], "other")
        self.assertFalse(self.acct(1).get("broken"))
        self.assertEqual(self.live_files(), before)
        self.assertNotIn("last_txn", self.pool())
        self.assertFalse(self.journal_exists())
        self.assertEqual(self.home_calls(), [["usage", "--json"]])
        self.assertEqual(self.iso_calls(), [])


# ======================================================================== 21. 输出与最终磁盘状态一致

class Issue21OutputConsistencyTest(Review2Base):
    """第 21 条：list --json 反映最终现场；save 存盘失败不先打印已加入；add --from 期间删前号不崩溃。"""

    def test_21a_list_json_active_updates_when_live_changes_mid_query(self):
        """list --json 查询当前号期间现场变成 C（或 A）：active 不能还指着原来的 B，且不篡改 B 的数据。"""
        self.seed()
        b_before = dict(self.acct(1))
        # 把 B 的真实额度改成和池里缓存不一样的数：这次的结果要是被偷偷记了账，一定看得出来
        self.set_quota(**{B: {"gemini-weekly": 0.33}})
        real_usage = S.query_usage

        # 1. 变成不在池里的 C
        def change_to_c(h=None):
            res = real_usage(h)
            if h is None:
                self.set_live(cred(C))
            return res

        with mock.patch.object(S, "query_usage", change_to_c):
            rc, out, err = self.call("list", "--json")
        self.assertEqual(rc, 0, err)
        data = json.loads(out)
        self.assertIsNone(data["active"])
        self.assertEqual(data["live_email"], C)
        self.assertFalse(any(a["active"] for a in data["accounts"]))
        # 严格校验 B 的真实池数据没有被篡改
        for k in ("usage", "checked_at", "verified_at", "check_ok"):
            self.assertEqual(self.acct(1).get(k), b_before.get(k))
        self.assertEqual(self.acct(1), b_before, "查的那几秒现场变了：B 的记录（文件、额度、时间）一个字段都不能动")
        self.assertAlmostEqual(self.weekly(1), 0.75)
        self.assertTrue(any("被别的程序改了" in w for w in data["warnings"]), data["warnings"])

        # 2. 变成池里的 A
        self.set_live(cred(B))

        def change_to_a(h=None):
            res = real_usage(h)
            if h is None:
                S.apply_exact(self.home, self.acct(0)["files"])
            return res

        with mock.patch.object(S, "query_usage", change_to_a):
            rc, out, err = self.call("list", "--json")
        self.assertEqual(rc, 0, err)
        data = json.loads(out)
        self.assertEqual(data["active"], A)
        self.assertTrue(data["accounts"][0]["active"])
        self.assertFalse(data["accounts"][1]["active"])

        # 3. 同邮箱不同登录冲突：JSON 中 active=None、conflict=True，文本表格不给池记录标 *
        self.set_live(cred(B, rt="rt-conflict-b"))
        r_json = self.run_swap("list", "--json")
        cdata = json.loads(r_json.stdout)
        self.assertIsNone(cdata["active"])
        self.assertTrue(cdata["conflict"])
        self.assertEqual(cdata["live_email"], B)
        self.assertFalse(any(a["active"] for a in cdata["accounts"]))
        r_txt = self.run_swap("list")
        b_lines = [ln for ln in r_txt.stdout.splitlines() if B in ln and "不是同一次登录" not in ln]
        self.assertTrue(b_lines and not b_lines[0].lstrip().startswith("*"))

    def test_21b_save_failure_never_prints_added_or_replaced(self):
        """save 存盘失败时：返回非 0、stdout 不得打印「已加入」或「已用现在这份登录替换」、无 Traceback。"""
        # 1. 新增时存盘失败
        self.set_live(cred(A))
        with mock.patch.object(S, "save_pool", side_effect=OSError(28, "No space left on device")):
            rc, out, err = self.call("save")
        self.assertNotEqual(rc, 0)
        self.assertNotIn("已加入", out)
        self.assertNotIn("Traceback", err)
        self.assertFalse(os.path.exists(self.pool_path))

        # 2. 替换已有账号时存盘失败
        self.seed()
        old_pool = self.read_bytes(self.pool_path)
        self.set_live(cred(B, rt="rt-new-b"))
        with mock.patch.object(S, "save_pool", side_effect=OSError(28, "No space left on device")):
            rc, out, err = self.call("save")
        self.assertNotEqual(rc, 0)
        self.assertNotIn("已用现在这份登录替换", out)
        self.assertNotIn("Traceback", err)
        self.assertEqual(self.read_bytes(self.pool_path), old_pool)

    def test_21c_add_from_does_not_crash_when_earlier_account_removed_concurrently(self):
        """add --from 存盘释放锁后、打印提示前别的命令删了 #1 A：不崩溃，池里保留更新后的 B。"""
        self.seed()
        src = os.path.join(self.home, "src_b_new")
        os.makedirs(os.path.join(src, ".gemini", "antigravity-cli"))
        with open(os.path.join(src, LEGACY), "w", encoding="utf-8") as f:
            json.dump(cred(B, rt="rt-b-updated"), f)

        real_import = S._import_login

        def import_then_rm_first(files):
            res = real_import(files)
            self.run_swap("rm", "1", "-y")
            return res

        with mock.patch.object(S, "_import_login", import_then_rm_first):
            rc, out, err = self.call("add", "--from", src)

        self.assertEqual(rc, 0, err)
        self.assertNotIn("Traceback", err)
        self.assertEqual(self.emails(), [B])
        self.assertEqual(self.pooled(0)["token"]["refresh_token"], "rt-b-updated")
        self.assertIn("agyswap use 1", out)
        self.assertNotIn("agyswap use 2", out)
        self.assertIn("#1", out, "编号按存完之后当时的池给")
        self.assertNotIn("#2", out, "存的时候它排第 2，但那个编号这时已经不对了，不能出现在提示里")

    def test_21d_list_flushes_recovery_notice_before_error_or_interrupt(self):
        self.seed()
        before, target = self.acct(1)["files"], self.acct(0)["files"]
        pool_raw = self.pool_bytes()
        for exception, expected_rc in ((KeyboardInterrupt(), 130), (S.SwapError("测试：查询没成"), 1)):
            with self.subTest(exception=type(exception).__name__):
                self.make_journal(before, A, target, step=1)
                S.apply_exact(self.home, target)
                hits = []

                def fail_query():
                    hits.append((self.journal_exists(), self.live_files()))
                    raise exception

                self.clear_calls()
                with mock.patch.object(S, "query_usage", fail_query):
                    rc, out, err = self.call("list", "--json")

                self.assertEqual(hits, [(False, before)])
                self.assertEqual(rc, expected_rc)
                self.assertEqual(out, "")
                self.assertIn("不算数", err)
                self.assertIn("已恢复", err)
                error_text = "已中断" if expected_rc == 130 else "查询没成"
                self.assertLess(err.index("已恢复"), err.index(error_text))
                self.assertEqual(self.live_files(), before)
                self.assertFalse(self.journal_exists())
                self.assertEqual(self.pool_bytes(), pool_raw)
                self.assertEqual(self.agy_calls(), [])


# ======================================================================== 22. 严格配置校验与无 Traceback

class Issue22StrictConfigValidationAndNoTracebackTest(Review2Base):
    """第 22 条：5.99、-0.9、true、1e309、超长数字串全部拒绝；auto --once 不因配置或暂停文件出 traceback。"""

    def test_22a_config_rejects_floats_bools_inf_and_huge_digit_strings(self):
        """配置文件含小数、布尔、1e309、超长数字串时全部回退默认值并给出问题说明；CLI 设置也全部拒绝。"""
        self.seed()
        raw_cfg = (
            '{"threshold": 5.99, "min_dwell": -0.9, "others_ttl": true, '
            '"broken_retry": false, "interval": 1e309, '
            '"retry_failed": "9999999999999999999999999"}'
        )
        self.write_raw_config(raw_cfg)

        cfg, problems = S.load_config()
        self.assertEqual(cfg, S.CONFIG_DEFAULTS)
        self.assertEqual(len(problems), 6, f"6 个非法配置项都应给出问题说明，实际：{problems}")
        for key in ("threshold", "min_dwell", "others_ttl", "broken_retry", "interval", "retry_failed"):
            self.assertTrue(any(key in p for p in problems), f"缺少 {key} 的问题说明")

        # 命令行 config 设置这些非法值全部非 0 退出
        cfg_raw = self.read_bytes(S.config_path())
        for key, bad_val in (
            ("threshold", "5.99"),
            ("min_dwell", "0.5"),
            ("others_ttl", "true"),
            ("interval", "1e309"),
            ("retry_failed", "9" * 5000),
            # 是整数，但超出说明里写的范围（threshold 0-99，interval 至少 60）
            ("threshold", "100"),
            ("threshold", "-1"),
            ("interval", "59"),
            ("interval", "86401"),
            ("scope", "everything"),
            ("no_such_key", "1"),
        ):
            with self.subTest(key=key, val=bad_val[:12]):
                r = self.run_swap("config", key, bad_val, ok=False)
                self.assertEqual(r.returncode, 1)
                self.assertNotIn("Traceback", r.stderr)
                self.assertNotIn("意外错误", r.stderr, "要是明确的拒绝，不能是程序被这个值绊倒")
                self.assertEqual(self.read_bytes(S.config_path()), cfg_raw, "被拒的值不能写进配置文件")
        # 负数小数直接测 validate_config
        with self.assertRaises(S.SwapError):
            S.validate_config("min_dwell", -0.9)
        # 配置文件里超出范围的整数同样用默认值顶上
        self.write_raw_config('{"threshold": 100, "interval": 59, "min_dwell": -1}')
        cfg, problems = S.load_config()
        self.assertEqual(cfg, S.CONFIG_DEFAULTS)
        self.assertEqual(len(problems), 3, problems)

        # 对照：范围边界上的合法整数要收，而且真的生效（否则「什么都拒」也能通过上面全部断言）
        os.unlink(S.config_path())
        for key, good_val in (("threshold", "0"), ("threshold", "99"), ("interval", "60"),
                              ("interval", "86400"), ("min_dwell", "0"), ("scope", "all")):
            with self.subTest(key=key, good=good_val):
                self.run_swap("config", key, good_val)
                cfg, problems = S.load_config()
                self.assertEqual(problems, [])
                self.assertEqual(cfg[key], good_val if key == "scope" else int(good_val))

    def test_22b_auto_once_never_tracebacks_on_bad_config_or_pause(self):
        """真子进程跑 auto --once，面对 1e309/小数/布尔/超长串/坏 JSON 配置及乱码暂停文件均不出 traceback。"""
        self.seed()
        bad_configs = [
            '{"interval": 1e309, "threshold": 5.99, "min_dwell": -0.9, "others_ttl": true, '
            '"retry_failed": "99999999999999999999999"}',
            '{"interval": ' + "9" * 5000 + "}",
            '{"interval": "' + "9" * 5000 + '"}',  # 写成字符串的超长数字串：不能拿去硬转整数
            "{not valid json",
            "[1, 2, 3]",
        ]
        before = self.pool_bytes()
        self.clear_calls()
        for idx, raw in enumerate(bad_configs):
            with self.subTest(cfg_case=idx):
                self.write_raw_config(raw)
                r = self.run_swap("auto", "--once")
                self.assertNotIn("Traceback", r.stderr)
                self.assertNotIn("OverflowError", r.stderr)
                self.assertNotIn("意外错误", r.stderr)
                self.assertTrue(any(w in r.stdout for w in ("不合法", "读不了", "格式不对")))
                self.assertIn("本轮跳过", r.stdout)
                self.assertEqual(self.agy_calls(), [])
                self.assertEqual(self.pool_bytes(), before)
                self.assertEqual(self.read_bytes(S.config_path()), raw.encode())
                self.assertEqual(self.live_email(), B)

        # 乱码暂停文件也不出 traceback
        os.unlink(S.config_path())
        self.write_raw_pause(b"\xff\xfe\x80\x81")
        r = self.run_swap("auto", "--once")
        self.assertNotIn("Traceback", r.stderr)
        self.assertNotIn("UnicodeDecodeError", r.stderr)
        self.assertIn("已暂停", r.stdout)

    def test_22c_relative_xdg_config_is_refused_even_if_it_resolves_to_default(self):
        self.seed()
        raw, live = self.pool_bytes(), self.live_files()
        self.clear_calls()
        relative = os.path.relpath(self.path(".config"), ROOT)
        p = subprocess.run([sys.executable, AGYSWAP, "list"], cwd=ROOT,
                           env={**self.env, "XDG_CONFIG_HOME": relative}, input="",
                           capture_output=True, text=True, timeout=120)
        self.assertEqual(p.returncode, 1)
        self.assertIn("XDG_CONFIG_HOME", p.stderr)
        self.assertIn("不敢动", p.stderr)
        self.assertEqual(self.pool_bytes(), raw)
        self.assertEqual(self.live_files(), live)
        self.assertFalse(self.journal_exists())
        self.assertEqual(self.agy_calls(), [])

    def test_22d_status_distinguishes_lock_timeout_from_missing_agy(self):
        self.seed()
        raw, live = self.pool_bytes(), self.live_files()
        self.clear_calls()
        # 真锁，单调时钟推进到截止点；不等待真实的五秒，也不问 systemd。
        with mock.patch.object(S, "_service_state", return_value="测试"), \
                mock.patch.object(S, "running_agy_pids", return_value=([], False)), S.pool_lock(), \
                mock.patch.object(S.time, "monotonic", side_effect=[100, 105]):
            rc, out, err = self.call("status")
        self.assertEqual(rc, 0, err)
        self.assertIn("占着账号池", out)
        self.assertIn("没去问 agy", out)
        self.assertEqual(self.agy_calls(), [])

        # 空 PATH + 临时 HOME：没有可启动的 agy，不可能碰到真 agy。
        env = {**self.env, "PATH": self.path("empty-path")}
        env.pop("AGYSWAP_AGY")
        p = subprocess.run([sys.executable, AGYSWAP, "status"], env=env, input="",
                           capture_output=True, text=True, timeout=120)
        self.assertEqual(p.returncode, 1)
        self.assertIn("找不到 agy 程序", p.stderr)
        self.assertNotIn("占着账号池", p.stdout + p.stderr)
        self.assertEqual(self.agy_calls(), [])
        self.assertEqual(self.pool_bytes(), raw)
        self.assertEqual(self.live_files(), live)
        self.assertFalse(self.journal_exists())

    def test_22e_json_write_recursion_keeps_pool_and_config_bytes(self):
        self.seed()
        self.set_behavior({"refresh_on_usage": False})
        self.write_raw_config('{"threshold": 7}')
        raw_pool, raw_cfg = self.pool_bytes(), self.read_bytes(S.config_path())
        live = self.live_files()
        real_dumps = S.json.dumps
        for cmd, key, n in ((('save',), "accounts", 1), (('config', 'threshold', '9'), "threshold", 0)):
            with self.subTest(command=cmd[0]):
                hits = []

                def fail_dump(obj, *args, **kw):
                    if isinstance(obj, dict) and key in obj:
                        hits.append(obj[key])
                        raise RecursionError("测试：序列化嵌套太深")
                    return real_dumps(obj, *args, **kw)

                self.clear_calls()
                with mock.patch.object(S.json, "dumps", fail_dump):
                    rc, out, err = self.call(*cmd)
                self.assertEqual(len(hits), 1)
                if key == "threshold":
                    self.assertEqual(hits, [9])
                self.assertEqual(rc, 1)
                self.assertIn("存不了的内容", err)
                self.assertIn("没保存", err)
                self.assertNotIn("意外错误", err)
                self.assertEqual(out, "")
                self.assertEqual(self.pool_bytes(), raw_pool)
                self.assertEqual(self.read_bytes(S.config_path()), raw_cfg)
                self.assertEqual(self.live_files(), live)
                self.assertFalse(self.journal_exists())
                self.assertEqual(self.home_calls(), [["usage", "--json"]] * n)
                self.assertEqual(self.iso_calls(), [])


# ======================================================================== 23. 过恢复时间重查与 retry_failed

class Issue23ResetPassedAndRetryFailedTest(Review2Base):
    """第 23 条（0.5 规矩）：查到之后才过恢复时间才触发提前重查；查的时候恢复时间已在过去则不重查也不标 ≈100%；
    失败候选按 retry_failed 重试不用等 others_ttl。"""

    def test_23a_default_config_requeries_candidate_whose_reset_time_passed(self):
        """默认配置（others_ttl=900）下，候选缓存为 0% 且恢复时间落在查到时间（at）之后、now 之前：下一轮立即重查并切换。"""
        self.seed()  # 默认配置，不改 others_ttl 和 min_dwell
        now = S.now_utc()
        taken = (now - datetime.timedelta(seconds=60)).isoformat(timespec="seconds")
        reset_after_taken = (now - datetime.timedelta(seconds=10)).isoformat(timespec="seconds")
        future = "2099-01-01T00:00:00Z"
        pool = self.pool()
        pool["accounts"][0]["checked_at"] = taken
        pool["accounts"][0]["check_ok"] = True
        pool["accounts"][0]["last_kind"] = "ok"
        pool["accounts"][0]["usage"] = {
            "at": taken,
            "buckets": {
                "gemini-5h": {"remaining": 0.0, "reset": reset_after_taken},
                "gemini-weekly": {"remaining": 0.75, "reset": future},
                "3p-5h": {"remaining": 1.0, "reset": None},
                "3p-weekly": {"remaining": 1.0, "reset": None},
            },
        }
        self.write_pool(pool)
        self.assertEqual(self.acct(0)["usage"]["buckets"]["gemini-5h"]["remaining"], 0.0)

        # A 实际已恢复，在默认配置下运行 auto --once，必须重查 A 并切到 A
        self.set_quota(**{B: {"gemini-5h": 0}, A: {"gemini-5h": 1.0, "gemini-weekly": 0.6}})
        self.clear_calls()
        r = self.run_swap("auto", "--once")

        self.assertEqual(self.live_email(), A, "相关额度在查到之后过了恢复时间，默认配置下一轮必须重查并切过去")
        self.assertIn("已切换", r.stdout)
        iso_calls = [c for c in self.agy_calls() if c["home"] != self.home]
        self.assertGreaterEqual(len(iso_calls), 1)

    def test_23b_reset_passed_only_triggers_for_buckets_in_scope(self):
        """默认 scope=gemini 时仅 3p 桶在查到之后过恢复时间不触发重查；改为 scope=all 后才触发重查。"""
        self.seed()
        now = S.now_utc()
        taken = (now - datetime.timedelta(seconds=60)).isoformat(timespec="seconds")
        reset_after_taken = (now - datetime.timedelta(seconds=10)).isoformat(timespec="seconds")
        future = "2099-01-01T00:00:00Z"
        pool = self.pool()
        pool["accounts"][0]["checked_at"] = taken
        pool["accounts"][0]["check_ok"] = True
        pool["accounts"][0]["last_kind"] = "ok"
        pool["accounts"][0]["usage"] = {
            "at": taken,
            "buckets": {
                "gemini-5h": {"remaining": 0.0, "reset": future},
                "gemini-weekly": {"remaining": 0.25, "reset": future},
                "3p-5h": {"remaining": 0.0, "reset": reset_after_taken},
                "3p-weekly": {"remaining": 1.0, "reset": future},
            },
        }
        self.write_pool(pool)
        self.set_quota(**{B: {"gemini-5h": 0}, A: {"gemini-5h": 1.0, "gemini-weekly": 0.8}})

        # scope=gemini：3p-5h 过了恢复时间，但 gemini 未过且在 others_ttl 内 -> 不重查、不切换
        self.clear_calls()
        self.run_swap("auto", "--once")
        self.assertEqual(self.live_email(), B)
        self.assertEqual([c for c in self.agy_calls() if c["home"] != self.home], [])

        # scope=all：3p-5h 在范围内且在查到之后过了恢复时间 -> 立即重查并切换
        self.run_swap("config", "scope", "all")
        self.run_swap("auto", "--once")
        self.assertEqual(self.live_email(), A)

    def test_23c_failed_candidate_uses_retry_failed_instead_of_others_ttl(self):
        """查失败的候选（check_ok=False、非 broken）按 retry_failed(120s) 重试，不用等 others_ttl(900s)。"""
        self.seed()  # 默认配置：others_ttl=900, retry_failed=120
        self.set_quota(**{B: {"gemini-5h": 0}, A: {"gemini-weekly": 0.8}})

        # 先让 A 出现一次普通网络失败
        self.set_pooled(0, cred(A, access="NET"))
        pool = self.pool()
        pool["accounts"][0]["checked_at"] = (S.now_utc() - datetime.timedelta(seconds=2000)).isoformat(timespec="seconds")
        self.write_pool(pool)
        self.run_swap("auto", "--once")
        self.assertEqual(self.live_email(), B)
        self.assertFalse(self.acct(0)["check_ok"])
        self.assertFalse(self.acct(0).get("broken"))

        # 现在 A 恢复正常；checked_at 仅 30 秒前（< retry_failed=120）-> 暂不重查
        self.set_pooled(0, cred(A, access="ok"))
        pool = self.pool()
        pool["accounts"][0]["checked_at"] = (S.now_utc() - datetime.timedelta(seconds=30)).isoformat(timespec="seconds")
        self.write_pool(pool)
        self.clear_calls()
        self.run_swap("auto", "--once")
        self.assertEqual(self.live_email(), B)
        self.assertEqual([c for c in self.agy_calls() if c["home"] != self.home], [])

        # checked_at 设为 180 秒前（> retry_failed=120，但远 < others_ttl=900）-> 立即重查并切换
        pool = self.pool()
        pool["accounts"][0]["checked_at"] = (S.now_utc() - datetime.timedelta(seconds=180)).isoformat(timespec="seconds")
        self.write_pool(pool)
        self.clear_calls()
        self.run_swap("auto", "--once")
        self.assertEqual(self.live_email(), A, "超过 retry_failed 就应重试失败候选，不能等到 others_ttl")
        self.assertGreaterEqual(len([c for c in self.agy_calls() if c["home"] != self.home]), 1)

    def test_23d_reset_already_in_past_when_checked_does_not_requery_or_show_approx(self):
        """0.5 规矩（丁10）：查的那一刻恢复时间就已经过去（reset <= at）不算过恢复时间，
        reset_passed 为 False、不触发提前重查，且显示时照实显示查到的数字，不标 ≈100%。"""
        # 1. 单元级核对 reset < at 与 reset == at 两个边界
        now = S.now_utc()
        taken = (now - datetime.timedelta(seconds=10)).isoformat(timespec="seconds")
        earlier = (now - datetime.timedelta(seconds=30)).isoformat(timespec="seconds")
        future = "2099-01-01T00:00:00Z"
        for reset_ts in (earlier, taken):
            with self.subTest(reset_ts=reset_ts):
                bucket = {"remaining": 0.0, "reset": reset_ts}
                usage = {
                    "at": taken,
                    "buckets": {
                        "gemini-5h": bucket,
                        "gemini-weekly": {"remaining": 0.75, "reset": future},
                    },
                }
                self.assertFalse(S.reset_passed(usage, "gemini", now),
                                 "查的时候恢复时间已经在过去（或等于查询时刻）不算过恢复时间")
                self.assertEqual(S.fmt_bucket(bucket, now, taken), "0%",
                                 "查到时已过恢复时间的 0% 必须照实显示 0%，不得标成 ≈100%")

        # 2. 端到端：list -r 查到 A 为 0% 且服务器给的 reset 已在 30 秒前 -> list --cached 不标 ≈100%，auto 不提前重查
        self.seed()
        past = (S.now_utc() - datetime.timedelta(seconds=30)).isoformat().replace("+00:00", "Z")
        self.set_quota(**{B: {"gemini-5h": 0}, A: {"gemini-5h": 0, "_reset": past}})
        self.run_swap("list", "-r")
        self.assertEqual(self.acct(0)["usage"]["buckets"]["gemini-5h"]["remaining"], 0.0)

        r_cached = self.run_swap("list", "--cached")
        a_lines = [ln for ln in r_cached.stdout.splitlines() if A in ln]
        self.assertEqual(len(a_lines), 1)
        self.assertIn("0%", a_lines[0])
        self.assertNotIn("≈100%", a_lines[0], "查到时恢复时间已在过去，列表显示不得标 ≈100%")

        # 即使 A 实际已恢复，在默认 others_ttl=900 内也不应因为这个过期 reset 触发提前重查
        self.set_quota(**{B: {"gemini-5h": 0}, A: {"gemini-5h": 1.0, "gemini-weekly": 0.6}})
        self.clear_calls()
        r_auto = self.run_swap("auto", "--once")
        self.assertEqual(self.live_email(), B, "查到时 reset 已在过去不应触发提前重查并切换")
        self.assertIn("等恢复", r_auto.stdout)
        self.assertEqual([c for c in self.agy_calls() if c["home"] != self.home], [])


if __name__ == "__main__":
    unittest.main()
