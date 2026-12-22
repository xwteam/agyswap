"""真实子进程硬退出（os._exit）与真实 SIGTERM 信号测试（按 0.5 规矩覆盖全量崩溃矩阵）。

所有测试均在独立的临时 HOME 中运行，使用 tests/fake_agy.py 作为假 agy，
绝不触碰真实用户目录或线上环境。

预期行为严格依据 docs/PLAN-0.5.md 与 agyswap.py 顶部六条规矩：
- 先写 v2 切换记录（switch-journal.json：v=2、16 位十六进制 id、before_state、step、撤回进度 undone、无旧版 undo），
  再改动任何现场登录文件；
- switch_plan 按固定顺序操作：先放目标令牌 → 拿走多余令牌 → 放/删附属文件；
  撤回（_rollback）按正好相反的顺序操作：先附属文件 → 放回切换前令牌 → 拿走目标令牌；
- 唯一提交点 = 账号池落盘写入 last_switch_at 与 last_txn = 记录 id（以 os.replace 替换 accounts.json 为界）；
- 提交之前任何时刻硬退出（包括已删旧令牌、已删旧附属文件、甚至已验证完目标），
  下次运行 agyswap list --json 一律判为「不算数」并撤回为切换前完整登录（附属文件逐字节一致）、
  池里无 last_switch_at / last_txn、目标记录绝不混入切换前账号的附属文件、清记录；
- 提交之后任何时刻硬退出（os.replace 之后、目录 fsync 之前、清记录之前或之中），
  下次运行 agyswap list --json 一律保持目标完整登录、池里有 last_switch_at 和 last_txn、清记录，
  且残留记录时的 warnings 明确说明「已经做完」，绝不能说没验证/没记账/不算数；
- 撤回过程自身在每一步 before / after 被硬退出后，留下记录，下次 agyswap list --json 接着撤完；
- agyswap auto 与 agyswap auto --once 在验证目标阶段收到真实 SIGTERM 时，
  自行撤回为切换前完整登录、清记录、池里无 last_switch_at / last_txn、锁全部释放。

复查时补上的（原来的矩阵改坏了也不会红的地方）：
- 「提交了没有」只认池里的 last_txn 是不是「这一次」的编号。原来所有用例都从没有 last_txn 的池出发，
  把判断改成「池里有 last_txn 就算提交」或者把编号写死，全部照样通过 —— 现在有一组「池里已经记着
  上一次切换」的用例（HardCrashAfterEarlierSwitchTest）。
- 下一次运行自己在撤回途中又被硬退出（HardCrashDuringRecoveryTest）：切换记录必须活到撤回彻底做完。
  原来「先清记录再撤回」这种改法没有任何用例会红。
- 没提交且未记入拒绝结果时，除预写的 auto_recheck 外，硬退当时和下一次 list 之后，目标记录都要和切换前
  一模一样（原来 list 之后只看了文件名和刷新令牌，目标刷新过的令牌被偷偷同步进池也看不出来）；
  下一次 list 只许更新当前号那一条，而且收进池的就是现场那一份。
- 提交之后：目标那条记录带着这次验证的结果；下一次 list 不改 last_txn / last_switch_at。
- 目标登录期间 agy 自己改过附属文件、随后硬退出（HardCrashUnsureAuxTest）：下一次运行分不清那个文件
  归谁，按规矩整个不动、记录留着、交给 `agyswap recover`。
"""
from __future__ import annotations

import datetime as dt
import fcntl
import hashlib
import json
import os
import re
import signal
import stat
import subprocess
import sys
import tempfile
import time
import unittest
from unittest import mock

HERE = os.path.dirname(os.path.abspath(__file__))
if HERE not in sys.path:
    sys.path.insert(0, HERE)

from crashkit import run_and_exit_at  # noqa: E402

ROOT = os.path.dirname(HERE)
AGYSWAP = os.path.join(ROOT, "agyswap.py")
FAKE = os.path.join(HERE, "fake_agy.py")

LEGACY = ".gemini/antigravity-cli/antigravity-oauth-token"
UNIFIED = ".gemini/antigravity-cli/antigravity-oauth-token-unified"
SESSION = UNIFIED + "-session"
SCOPE = ".config/antigravity/credential-user-scope"
TOKEN_FILES = (LEGACY, UNIFIED)
AUX_FILES = (SESSION, SCOPE)
KNOWN_FILES = (LEGACY, UNIFIED, SESSION, SCOPE)

A = "a@x.com"
U = "u@new.com"
B = "b@y.com"
RT_A = "rt-a-legacy-001"
RT_U = "rt-u-unified-002"
RT_B = "rt-b-legacy-003"
SCOPE_A = "u-scope-a-1234567890"
SCOPE_B = "u-scope-b-9876543210"
SESSION_U = "session-u-001"
CRASH_CODE = 77

# 独立于被测代码的 A → U 预期顺序。每一步都先写进度，再动这个路径。
PUT_A_TO_U = (UNIFIED, LEGACY, SESSION, SCOPE)
UNDO_A_TO_U = (SESSION, SCOPE, LEGACY, UNIFIED)

TXN_ID_RE = re.compile(r"\A[0-9a-f]{16}\Z")
COMMITTED_FORBIDDEN_WARNINGS = (
    "不算数",
    "中途断了",
    "没验证",
    "没来得及验证",
    "未验证",
    "没记账",
    "未记账",
    "没有去动它",
)


def make_cred(email: str, *, access: str = "ok", unified: bool = False, rt: str) -> dict:
    """构造测试用令牌 JSON。"""
    c = {
        "token": {
            "access_token": access,
            "token_type": "Bearer",
            "refresh_token": rt,
        },
        "auth_method": "consumer",
        "id_token_email": email,
    }
    if unified:
        c["unified"] = True
    return c


class CrashTestBase(unittest.TestCase):
    """真子进程硬退出与信号测试公共基类，提供统一的环境隔离与四样严格核对方法。"""

    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.home = self.tmp.name
        self.calls = os.path.join(self.home, "calls.jsonl")
        self.quota = os.path.join(self.home, "quota.json")
        self.behavior = os.path.join(self.home, "behavior.json")
        self.env = {
            "PATH": os.environ.get("PATH", "/usr/bin:/bin"),
            "HOME": self.home,
            "AGYSWAP_AGY": FAKE,
            "AGYSWAP_ALLOW_NO_TTY": "1",
            "FAKE_AGY_LOG": self.calls,
            "FAKE_AGY_QUOTA": self.quota,
            "FAKE_AGY_BEHAVIOR": self.behavior,
            "LANG": "C.UTF-8",
        }
        penv = mock.patch.dict(os.environ, self.env, clear=True)
        penv.start()
        self.addCleanup(penv.stop)

    # ---- 路径、文件与子进程辅助

    def path(self, rel: str) -> str:
        return os.path.join(self.home, rel)

    def exists(self, rel: str) -> bool:
        return os.path.lexists(self.path(rel))

    def put(self, rel: str, text: str) -> None:
        full = self.path(rel)
        os.makedirs(os.path.dirname(full), exist_ok=True)
        with open(full, "w", encoding="utf-8") as f:
            f.write(text)
        os.chmod(full, 0o600)

    def read(self, rel: str) -> str:
        with open(self.path(rel), encoding="utf-8") as f:
            return f.read()

    def read_bytes(self, rel: str) -> bytes:
        with open(self.path(rel), "rb") as f:
            return f.read()

    def live_files(self) -> dict[str, str]:
        out = {}
        for rel in KNOWN_FILES:
            if self.exists(rel):
                out[rel] = self.read(rel)
        return out

    @property
    def data_dir(self) -> str:
        return os.path.join(self.home, ".local", "share", "agyswap")

    @property
    def pool_path(self) -> str:
        return os.path.join(self.data_dir, "accounts.json")

    @property
    def journal_path(self) -> str:
        return os.path.join(self.data_dir, "switch-journal.json")

    def journal_exists(self) -> bool:
        return os.path.exists(self.journal_path)

    def journal_bytes(self) -> bytes:
        with open(self.journal_path, "rb") as f:
            return f.read()

    def assert_private_file(self, full: str, *, label: str) -> None:
        """里面有令牌的文件：必须是普通文件、权限 0600（只有自己能读写）。"""
        st = os.lstat(full)
        self.assertTrue(stat.S_ISREG(st.st_mode), msg=f"{label} 应是普通文件：{full}")
        self.assertEqual(stat.S_IMODE(st.st_mode), 0o600, msg=f"{label} 的权限应是 0600，实际 {stat.S_IMODE(st.st_mode):o}：{full}")

    def pool_bytes(self) -> bytes:
        with open(self.pool_path, "rb") as f:
            return f.read()

    def read_journal(self) -> dict:
        with open(self.journal_path, encoding="utf-8") as f:
            return json.load(f)

    def read_pool(self) -> dict:
        with open(self.pool_path, encoding="utf-8") as f:
            return json.load(f)

    def set_quota(self, **by_email) -> None:
        with open(self.quota, "w", encoding="utf-8") as f:
            json.dump(by_email, f)

    def set_behavior(self, cfg: dict) -> None:
        with open(self.behavior, "w", encoding="utf-8") as f:
            json.dump(cfg, f)

    def clear_calls(self) -> None:
        with open(self.calls, "w", encoding="utf-8"):
            pass

    def agy_calls(self, *, tolerate_partial: bool = False) -> list[dict]:
        if not os.path.exists(self.calls):
            return []
        entries = []
        with open(self.calls, encoding="utf-8") as f:
            for line in f:
                line = line.strip()
                if not line:
                    continue
                try:
                    entries.append(json.loads(line))
                except json.JSONDecodeError:
                    if not tolerate_partial:
                        raise
        return entries

    def live_call_counts(self) -> tuple[int, int]:
        """返回真实 HOME 下 (usage 调用次数, login --status 调用次数)。"""
        calls = [c for c in self.agy_calls() if c.get("home") == self.home]
        usage_n = sum(1 for c in calls if c.get("args", [])[:2] == ["usage", "--json"])
        status_n = sum(1 for c in calls if c.get("args", [])[:2] == ["login", "--status"])
        return usage_n, status_n

    def run_swap(self, *args: str, stdin: str = "", ok: bool = True) -> subprocess.CompletedProcess:
        r = subprocess.run(
            [sys.executable, AGYSWAP, *args],
            env=self.env,
            input=stdin,
            capture_output=True,
            text=True,
            timeout=60,
        )
        if ok:
            self.assertEqual(r.returncode, 0, msg=f"args={args}\nstdout={r.stdout}\nstderr={r.stderr}")
        else:
            self.assertNotEqual(r.returncode, 0, msg=f"args={args} 本应失败却成功了：\nstdout={r.stdout}")
        return r

    def crash_cmd(
        self,
        argv: list[str],
        *,
        func: str,
        nth: int = 1,
        when: str,
        match: str | None = None,
    ) -> subprocess.CompletedProcess:
        """在真子进程运行 `agyswap <argv>` 并在指定位置 os._exit(77)。
        顺带核对：被硬退出的那次运行，退出前没有报过「已切换到」（没做完就不能先说做完了），也没有调用栈。"""
        proc = run_and_exit_at(
            argv,
            env=self.env,
            func=func,
            nth=nth,
            when=when,
            exit_code=CRASH_CODE,
            agyswap_path=AGYSWAP,
            match_path=match,
        )
        self.assertEqual(
            proc.returncode,
            CRASH_CODE,
            msg=(
                f"子进程未在预期点硬退出（argv={argv}, func={func}, nth={nth}, "
                f"when={when}, match={match!r}）：实际退出码={proc.returncode}\n"
                f"stdout={proc.stdout}\nstderr={proc.stderr}"
            ),
        )
        said = proc.stdout + proc.stderr
        self.assertNotIn("已切换到", said, msg=f"硬退出之前就报了切换成功（argv={argv}, func={func}, when={when}）：{said}")
        self.assertNotIn("Traceback", said, msg=f"硬退出的那次运行不应有调用栈：{said}")
        return proc

    def crash_use_target(
        self,
        target: str,
        *,
        func: str,
        nth: int = 1,
        when: str,
        match: str | None = None,
    ) -> subprocess.CompletedProcess:
        """在真子进程运行 `agyswap use <target>` 并在指定位置 os._exit(77)。"""
        return self.crash_cmd(["use", target], func=func, nth=nth, when=when, match=match)

    def import_account_from_dir(self, dirname: str, files: dict[str, str]) -> None:
        """通过独立隔离目录用 `agyswap add --from` 导入账号，不触碰当前现场，也不写入 last_switch_at。"""
        src = os.path.join(self.home, dirname)
        for rel, content in files.items():
            full = os.path.join(src, rel)
            os.makedirs(os.path.dirname(full), exist_ok=True)
            with open(full, "w", encoding="utf-8") as f:
                f.write(content)
        self.run_swap("add", "--from", src)

    # ---- 标准场景搭建：老登录 A（含 scope）+ 新版登录 U（含 unified-session）

    def setup_a_and_u(self) -> None:
        """搭建标准测试场景：
        - 池里 #1 为老登录 A（LEGACY + SCOPE）；
        - 池里 #2 为新版登录 U（UNIFIED + SESSION，不含 SCOPE）；
        - 当前现场登录是 A（含 SCOPE），无 journal，无 last_switch_at / last_txn。
        """
        self.put(LEGACY, json.dumps(make_cred(A, access="ok", unified=False, rt=RT_A)))
        self.put(SCOPE, SCOPE_A)
        self.run_swap("save")

        self.import_account_from_dir(
            "import-u",
            {
                UNIFIED: json.dumps(make_cred(U, access="ok", unified=True, rt=RT_U)),
                SESSION: SESSION_U,
            },
        )

        self.assert_complete_a(access="ok+r")
        self.assertFalse(self.journal_exists())
        pool = self.assert_pool_commit_state(committed=False, a_access="ok+r", u_access="ok+r")
        # 目标 U 切换前在池里的整条记录。后面逐字段对照，预写也只能多一个重查记号。
        self.initial_u_record = json.loads(json.dumps(pool["accounts"][1]))
        self.clear_calls()

    # ---- 通用四样校验辅助（可供 A→U / U→A / A→B / 撤回 / SIGTERM 复用）

    def assert_txn_id(self, value, *, label: str = "id") -> str:
        """断言 value 是 16 位小写十六进制非空字符串。"""
        self.assertIsInstance(value, str, msg=f"{label} 必须是字符串，实际：{value!r}")
        self.assertRegex(value, TXN_ID_RE, msg=f"{label} 必须是 16 位十六进制字符串，实际：{value!r}")
        return value

    def _assert_file_bundle(
        self,
        bundle: dict,
        *,
        tokens: dict[str, tuple[str, str]],
        aux: dict[str, str],
        token_access: dict[str, str] | None = None,
        label: str,
    ) -> None:
        """核对一组登录文件字典：键集合精确匹配、令牌的邮箱/刷新令牌/访问令牌正确、附属文件逐字节相等。"""
        self.assertIsInstance(bundle, dict, msg=f"{label} 必须是字典")
        expected_keys = set(tokens.keys()) | set(aux.keys())
        self.assertEqual(
            set(bundle.keys()),
            expected_keys,
            msg=f"{label} 文件键不符：预期 {sorted(expected_keys)}，实际 {sorted(bundle.keys())}",
        )
        for rel, (email, rt) in tokens.items():
            raw = bundle[rel]
            self.assertIsInstance(raw, str, msg=f"{label}[{rel}] 必须是 JSON 字符串")
            tok = json.loads(raw)
            self.assertEqual(tok.get("id_token_email"), email, msg=f"{label}[{rel}] 邮箱不符")
            self.assertEqual(tok.get("token", {}).get("refresh_token"), rt, msg=f"{label}[{rel}] 刷新令牌不符")
            access = tok.get("token", {}).get("access_token")
            self.assertIsInstance(access, str, msg=f"{label}[{rel}] 缺少 access_token")
            self.assertTrue(access.strip(), msg=f"{label}[{rel}] access_token 不能为空白")
            if rel == UNIFIED:
                self.assertTrue(tok.get("unified"), msg=f"{label}[{rel}] 缺少 unified=True 标记")
            if token_access and rel in token_access:
                self.assertEqual(access, token_access[rel], msg=f"{label}[{rel}] access_token 不符")
        for rel, expected_content in aux.items():
            self.assertEqual(
                bundle[rel].encode("utf-8"),
                expected_content.encode("utf-8"),
                msg=f"{label}[{rel}] 附属文件内容与预期逐字节不符",
            )

    def assert_live_state(
        self,
        *,
        tokens: dict[str, tuple[str, str]],
        aux: dict[str, str],
        token_access: dict[str, str] | None = None,
    ) -> dict[str, str]:
        """核对现场 4 个已知文件（LEGACY, UNIFIED, SESSION, SCOPE）的存在性、令牌身份与附属文件逐字节内容。"""
        expected_keys = set(tokens.keys()) | set(aux.keys())
        self.assertTrue(expected_keys.issubset(set(KNOWN_FILES)), msg=f"预期键超出 KNOWN_FILES：{expected_keys}")
        for rel in KNOWN_FILES:
            should_exist = rel in expected_keys
            self.assertEqual(
                self.exists(rel),
                should_exist,
                msg=(
                    f"现场文件 {rel} 存在性不符：预期 {'存在' if should_exist else '不存在'}，"
                    f"当前所有文件：{sorted(self.live_files().keys())}"
                ),
            )
        live = self.live_files()
        self._assert_file_bundle(
            live,
            tokens=tokens,
            aux=aux,
            token_access=token_access,
            label="现场登录文件",
        )
        for rel in sorted(expected_keys):
            self.assert_private_file(self.path(rel), label=f"现场登录文件 {rel}")
        for rel, expected_content in aux.items():
            self.assertEqual(
                self.read_bytes(rel),
                expected_content.encode("utf-8"),
                msg=f"现场附属文件 {rel} 磁盘字节与预期不符",
            )
        return live

    def assert_complete_a(self, *, access: str | None = None) -> dict[str, str]:
        """断言现场严格为完整老登录 A（仅 LEGACY 与 SCOPE，且 SCOPE 逐字节等于 SCOPE_A）。"""
        return self.assert_live_state(
            tokens={LEGACY: (A, RT_A)},
            aux={SCOPE: SCOPE_A},
            token_access={LEGACY: access} if access is not None else None,
        )

    def assert_complete_u(self, *, access: str | None = None) -> dict[str, str]:
        """断言现场严格为完整新版登录 U（仅 UNIFIED 与 SESSION，且 SESSION 逐字节等于 SESSION_U）。"""
        return self.assert_live_state(
            tokens={UNIFIED: (U, RT_U)},
            aux={SESSION: SESSION_U},
            token_access={UNIFIED: access} if access is not None else None,
        )

    def assert_journal_valid(
        self,
        *,
        target_email: str,
        step: int,
        undone: tuple[str, ...] = (),
        verifying: bool = False,
        verified_aux: dict[str, str] | None = None,
        before_tokens: dict[str, tuple[str, str]],
        before_aux: dict[str, str],
        target_tokens: dict[str, tuple[str, str]],
        target_aux: dict[str, str],
        before_state: str = "ok",
        before_access: dict[str, str] | None = None,
        target_access: dict[str, str] | None = None,
    ) -> dict:
        """通用 v2 切换记录严格校验（核对 v / id / started_at / before_state / 无 undo / before / target_files）。"""
        self.assertTrue(self.journal_exists(), "预期 switch-journal.json 已存在")
        self.assert_private_file(self.journal_path, label="切换记录（里面有两组登录的令牌）")
        j = self.read_journal()
        self.assertIsInstance(j, dict, "切换记录顶层必须是 JSON 对象")

        v = j.get("v")
        self.assertIs(type(v), int, msg=f"切换记录 v 必须是 int（不能是 bool），实际：{v!r}")
        self.assertEqual(v, 2, msg=f"切换记录 v 必须为 2，实际：{v!r}")

        self.assert_txn_id(j.get("id"), label="journal.id")

        started_at = j.get("started_at")
        self.assertIsInstance(started_at, str, msg=f"journal.started_at 必须是字符串，实际：{started_at!r}")
        self.assertTrue(started_at.strip(), "journal.started_at 不能为空字符串")
        parsed_ts = dt.datetime.fromisoformat(started_at.replace("Z", "+00:00"))
        self.assertIsNotNone(parsed_ts.tzinfo, "journal.started_at 应包含时区信息")

        self.assertEqual(j.get("before_state"), before_state, msg="journal.before_state 不符")
        self.assertNotIn("undo", j, "0.5 v2 切换记录绝不能包含旧版 undo 字段")
        keys = {"v", "id", "started_at", "before", "before_state", "target_email", "target_files", "step"}
        if verifying:
            keys.add("verifying")
            self.assertIs(j.get("verifying"), True, "启动目标验证之前必须先记账")
        if "checked" in j:
            self.assertTrue(verifying)
            keys.add("checked")
            self.assertEqual(set(j["checked"]), set(KNOWN_FILES))
            for rel, digest in j["checked"].items():
                if rel in undone:
                    self.assertEqual(digest, hashlib.sha256(j["target_files"][rel].encode()).hexdigest()
                                     if rel in j["target_files"] else None)
                else:
                    self.assertEqual(digest, hashlib.sha256(self.read_bytes(rel)).hexdigest() if self.exists(rel) else None)
        if verified_aux is not None:
            self.assertTrue(verifying)
            keys.add("verified_aux")
            self.assertEqual(j.get("verified_aux"), verified_aux, "验证后应记录实际的整组附件")
        if undone:
            keys.add("undone")
            self.assertEqual(j.get("undone"), list(undone), "撤回前必须按顺序记下路径，不能多记、漏记或重复")
        self.assertEqual(set(j), keys, msg=f"切换记录键集合不符合 v2 规范：{sorted(j)}")
        self.assertIs(type(j["step"]), int, "step 不能是布尔值")
        self.assertEqual(j["step"], step, "放入每一步之前要先落盘，撤回时 step 不变")
        self.assertEqual(j.get("target_email"), target_email, msg="journal.target_email 不符")

        self._assert_file_bundle(
            j.get("before"),
            tokens=before_tokens,
            aux=before_aux,
            token_access=before_access,
            label="journal.before",
        )
        self._assert_file_bundle(
            j.get("target_files"),
            tokens=target_tokens,
            aux=target_aux,
            token_access=target_access,
            label="journal.target_files",
        )
        return j

    def assert_journal_valid_for_a_to_u(
        self,
        *,
        step: int,
        undone: tuple[str, ...],
        verifying: bool = False,
        verified_aux: dict[str, str] | None = None,
        before_access: str | None = None,
        target_access: str | None = None,
    ) -> dict:
        """断言 switch-journal.json 为严格合规的 v2 记录，完整记录 A → U 切换。"""
        return self.assert_journal_valid(
            target_email=U,
            step=step,
            undone=undone,
            verifying=verifying,
            verified_aux=verified_aux,
            before_state="ok",
            before_tokens={LEGACY: (A, RT_A)},
            before_aux={SCOPE: SCOPE_A},
            target_tokens={UNIFIED: (U, RT_U)},
            target_aux={SESSION: SESSION_U},
            before_access={LEGACY: before_access} if before_access is not None else None,
            target_access={UNIFIED: target_access} if target_access is not None else None,
        )

    def assert_journal_precedes_live_mutation(self, *, allow_cleared_after_commit: bool = False) -> None:
        """核心不变量（规矩 5）：只要现场任何登录文件已被改动（写入了 U 的文件或删掉了 A 的文件），
        在提交并清记录之前，switch-journal.json 必须已经在磁盘上且通过完整 v2 校验。
        """
        live = self.live_files()
        live_mutated = (
            UNIFIED in live
            or SESSION in live
            or LEGACY not in live
            or SCOPE not in live
        )
        if live_mutated and not allow_cleared_after_commit:
            self.assertTrue(
                self.journal_exists(),
                msg=f"现场登录文件已被改动（当前文件 {sorted(live.keys())}），但 switch-journal.json 不在磁盘上！",
            )

    def assert_pool_records(
        self,
        *,
        specs: list[tuple[str, dict[str, tuple[str, str]], dict[str, str], dict[str, str] | None]],
        committed: bool,
        expected_txn_id: str | None = None,
        exact_files_by_idx: dict[int, dict[str, str]] | None = None,
        forbid_error_fields: bool = False,
        prior_commit: tuple[str, str] | None = None,
        broken_emails: tuple[str, ...] = (),
    ) -> dict:
        """通用账号池核对：版本 v5、提交字段（last_switch_at / last_txn）、每条记录的 files 键与内容完好。

        prior_commit =（上一次切换的 last_txn, last_switch_at）：池里本来就记着更早一次做完的切换时用。
        这时「没提交」的意思是这两个字段原封不动还是上一次的；「提交了」的意思是 last_txn 换成了新的编号。
        核对过的池记在 self.pool_seen，下一次运行之后拿它来对照「哪些东西不许变」。
        """
        pool = self.read_pool()
        self.assertIsInstance(pool, dict)
        self.assertEqual(pool.get("version"), 5, msg=f"预期池格式版本为 5，实际：{pool.get('version')!r}")
        self.assert_private_file(self.pool_path, label="账号池")
        self.assertEqual(stat.S_IMODE(os.stat(self.data_dir).st_mode), 0o700, "数据目录的权限应是 0700")

        if committed:
            last_switch_at = pool.get("last_switch_at")
            self.assertIsInstance(last_switch_at, str, "已提交时池里必须有字符串类型的 last_switch_at")
            self.assertTrue(last_switch_at.strip(), "已提交时 last_switch_at 不能为空")
            txn_id = self.assert_txn_id(pool.get("last_txn"), label="pool.last_txn")
            if expected_txn_id is not None:
                self.assertEqual(txn_id, expected_txn_id, msg="池里的 last_txn 必须等于切换记录 id")
            if prior_commit is not None:
                self.assertNotEqual(txn_id, prior_commit[0], "新提交的切换必须有自己的编号，不能还是上一次的")
        elif prior_commit is None:
            self.assertNotIn("last_switch_at", pool, "未提交时池里不能出现 last_switch_at")
            self.assertNotIn("last_txn", pool, "未提交时池里不能出现 last_txn")
        else:
            self.assertEqual(pool.get("last_txn"), prior_commit[0], "这次没提交：池里的 last_txn 必须还是上一次切换的编号")
            self.assertEqual(pool.get("last_switch_at"), prior_commit[1], "这次没提交：池里的 last_switch_at 必须还是上一次切换的时间")

        accounts = pool.get("accounts")
        self.assertIsInstance(accounts, list)
        self.assertEqual([a["email"] for a in accounts], [s[0] for s in specs])

        for acc, (email, tokens, aux, token_access) in zip(accounts, specs):
            self._assert_file_bundle(
                acc.get("files"),
                tokens=tokens,
                aux=aux,
                token_access=token_access,
                label=f"池记录 {email}.files",
            )
            if email in broken_emails:
                self.assertIs(acc.get("broken"), True, f"{email} 这次被明确判了登录失效，池里应该标着")
                continue
            self.assertFalse(acc.get("broken"), f"正常账号 {email} 不应被标为登录失效")
            if forbid_error_fields:
                self.assertNotIn("broken", acc, f"{email} 不应写入 broken 字段")
                self.assertNotIn("last_error", acc, f"{email} 不应写入 last_error 字段")

        if exact_files_by_idx:
            for idx, expected_files in exact_files_by_idx.items():
                self.assertEqual(
                    accounts[idx]["files"],
                    expected_files,
                    msg=f"池里 #{idx + 1} {accounts[idx]['email']} 的 files 应逐字节未被改动或污染",
                )
        self.pool_seen = pool
        return pool

    def assert_pending_target(self, actual: dict, initial: dict) -> None:
        """已预写但没记入切换或拒绝结果：只多一个布尔重查记号。"""
        self.assertNotIn("auto_recheck", initial, "夹具的目标在切换前不应已有重查记号")
        self.assertIs(actual.get("auto_recheck"), True)
        self.assertEqual(actual, {**initial, "auto_recheck": True})

    def assert_record_verified(self, acc: dict, *, label: str) -> None:
        """这条记录带着一次成功的检查结果：查成功、有额度数字、有验证时间，没有失效标记和错误。"""
        self.assertNotIn("auto_recheck", acc, f"{label}：新检查结果落盘应清除重查记号")
        self.assertIs(acc.get("check_ok"), True, f"{label}：应记着最近一次检查成功（check_ok）")
        self.assertEqual(acc.get("last_kind"), "ok", f"{label}：最近一次检查的结果应是成功")
        self.assertIsInstance(acc.get("verified_at"), str, f"{label}：应有验证时间")
        self.assertIsInstance(acc.get("checked_at"), str, f"{label}：应有检查时间")
        usage = acc.get("usage")
        self.assertIsInstance(usage, dict, f"{label}：应有这次查到的额度")
        self.assertTrue(usage.get("buckets"), f"{label}：额度里应有数字")
        self.assertNotIn("broken", acc, f"{label}：不应标登录失效")
        self.assertNotIn("last_error", acc, f"{label}：不应留着错误")

    def assert_pool_commit_state(
        self,
        *,
        committed: bool,
        expected_txn_id: str | None = None,
        a_access: str | None = None,
        u_access: str | None = None,
        forbid_error_fields: bool = False,
        u_untouched: bool | None = None,
        expect_auto_recheck: bool = False,
        broken_emails: tuple[str, ...] = (),
    ) -> dict:
        """A / U 双账号场景的账号池核对。

        u_untouched（默认：没提交时为真）：除预写记号外，目标 U 的整条记录（登录文件、额度、检查时间……）必须和切换前
        一模一样 —— 没提交的切换不算数，现场那份 U（哪怕刷新过）不许同步进池（规矩 2）。
        expect_auto_recheck 表示手动或自动切换已预写、尚未记入明确结果。
        提交了的：U 的记录必须带着这次验证的结果（提交 = 目标的检查结果 + last_switch_at + last_txn 一次落盘）。
        """
        pool = self.assert_pool_records(
            specs=[
                (A, {LEGACY: (A, RT_A)}, {SCOPE: SCOPE_A}, {LEGACY: a_access} if a_access is not None else None),
                (U, {UNIFIED: (U, RT_U)}, {SESSION: SESSION_U}, {UNIFIED: u_access} if u_access is not None else None),
            ],
            committed=committed,
            expected_txn_id=expected_txn_id,
            forbid_error_fields=forbid_error_fields,
            broken_emails=broken_emails,
        )
        u_rec = pool["accounts"][1]
        self.assertNotIn(SCOPE, u_rec["files"], "U 的记录绝不能混入 A 的 credential-user-scope")
        if u_untouched is None:
            u_untouched = not committed and hasattr(self, "initial_u_record")
        if expect_auto_recheck:
            self.assertTrue(u_untouched, "重查记号不允许放宽对目标记录其他字段的核对")
            self.assert_pending_target(u_rec, self.initial_u_record)
        else:
            self.assertNotIn("auto_recheck", u_rec)
            if u_untouched:
                self.assertEqual(u_rec, self.initial_u_record, "预写前目标记录必须原样保留")
        if committed:
            self.assert_record_verified(u_rec, label="已提交的目标 U")
        return pool

    def assert_after_crash_a_to_u(
        self,
        *,
        tokens: dict[str, tuple[str, str]],
        aux: dict[str, str],
        committed: bool,
        journal_present: bool,
        step: int = len(PUT_A_TO_U),
        undone: tuple[str, ...] = (),
        verifying: bool = False,
        verified_aux: dict[str, str] | None = None,
        token_access: dict[str, str] | None = None,
        a_access: str | None = None,
        u_access: str | None = None,
        journal_before_access: str | None = None,
        journal_target_access: str | None = None,
        forbid_error_fields: bool = False,
        expect_auto_recheck: bool = False,
    ) -> tuple[dict[str, str], dict, dict | None]:
        """A → U 崩溃退出后的四样完整核对：现场、记录、池提交状态与两条记录 files。"""
        self.assert_journal_precedes_live_mutation(
            allow_cleared_after_commit=(committed and not journal_present),
        )
        live = self.assert_live_state(tokens=tokens, aux=aux, token_access=token_access)
        if journal_present:
            j = self.assert_journal_valid_for_a_to_u(
                step=step,
                undone=undone,
                verifying=verifying,
                verified_aux=verified_aux,
                before_access=journal_before_access,
                target_access=journal_target_access,
            )
        else:
            self.assertFalse(self.journal_exists(), "此检查点不应存在 switch-journal.json")
            j = None
        expected_txn_id = j["id"] if (committed and j is not None) else None
        pool = self.assert_pool_commit_state(
            committed=committed,
            expected_txn_id=expected_txn_id,
            a_access=a_access,
            u_access=u_access,
            forbid_error_fields=forbid_error_fields,
            expect_auto_recheck=expect_auto_recheck,
        )
        return live, pool, j

    def assert_list_json_output(
        self,
        *,
        expected_emails: list[str],
        expected_active: str,
        outcome: str,
        expect_fresh_active: bool = True,
        broken_emails: tuple[str, ...] = (),
    ) -> dict:
        """另起真子进程跑 `agyswap list --json`，核对 journal 已清、JSON 结构及 warnings 措辞。
        跑之前先把「上一次核对过的池」留底，跑完对照：list 只许更新当前号那一条（收进池的就是现场那一份），
        别的记录、last_txn、last_switch_at 一个字都不许变。

        outcome 取值：
        - 'no_journal'：无记录退出，warnings == []；
        - 'uncommitted_unchanged'：提交前有记录、现场未变，warnings 含「不算数」「登录没有变」，不含「已经做完」「已恢复」；
        - 'uncommitted_mutated'：提交前有记录、现场已改，warnings 含「不算数」「已恢复」，不含「已经做完」「登录没有变」；
        - 'committed_with_journal'：提交后有记录，warnings 含「已经做完」，绝不含禁用词。
        """
        pool_before = getattr(self, "pool_seen", None)
        self.assertIsNotNone(pool_before, "跑 list 之前得先核对过一次池（留底用）")
        self.assertEqual(pool_before, self.read_pool(), "留底的池应该就是磁盘上现在这一份")
        n = len(self.agy_calls())
        r = self.run_swap("list", "--json")
        self.assertEqual([(c["home"], c["args"][:2]) for c in self.agy_calls()[n:]],
                         [(self.home, ["usage", "--json"])], "list 只能查恢复后的当前号一次")
        self.assertFalse(self.journal_exists(), "执行 agyswap list --json 后 switch-journal.json 必须已清除")
        try:
            data = json.loads(r.stdout)
        except ValueError as e:
            self.fail(f"list --json 输出不是合法 JSON（{e}）：\nstdout={r.stdout}\nstderr={r.stderr}")
        self.assert_list_only_touched_active(pool_before, expected_emails, expected_active)

        self.assertEqual(data.get("active"), expected_active, msg=f"list --json active 不符：{data}")
        self.assertEqual(data.get("live_email"), expected_active, msg=f"list --json live_email 不符：{data}")
        self.assertEqual(data.get("state"), "ok", msg=f"list --json state 不符：{data}")
        self.assertFalse(data.get("conflict"), msg=f"list --json 不应出现 conflict：{data}")

        accounts_json = data.get("accounts")
        self.assertIsInstance(accounts_json, list)
        self.assertEqual([a["email"] for a in accounts_json], expected_emails)
        for item in accounts_json:
            is_active = item["email"] == expected_active
            self.assertEqual(item["active"], is_active)
            if expect_fresh_active:
                self.assertEqual(item["fresh"], is_active)
            self.assertEqual(item["broken"], item["email"] in broken_emails, msg=f"失效标记不符：{item}")
            self.assertTrue(item["record_ok"])

        warnings = data.get("warnings")
        self.assertIsInstance(warnings, list, msg=f"warnings 必须是列表：{data}")
        for w in warnings:
            self.assertIsInstance(w, str)
        joined = "\n".join(warnings)

        if outcome == "no_journal":
            self.assertEqual(warnings, [], msg=f"无记录退出后 list --json 的 warnings 应为空，实际：{warnings!r}")
        elif outcome == "uncommitted_unchanged":
            self.assertEqual(len(warnings), 1, msg=f"预期仅有 1 条恢复提示：{warnings!r}")
            self.assertIn("不算数", joined, msg=f"未提交撤回提示缺少「不算数」：{warnings!r}")
            self.assertIn("登录没有变", joined, msg=f"现场未变时提示缺少「登录没有变」：{warnings!r}")
            self.assertNotIn("已恢复", joined, msg=f"现场未变时不应报「已恢复」：{warnings!r}")
            self.assertNotIn("已经做完", joined, msg=f"未提交撤回提示不能出现「已经做完」：{warnings!r}")
        elif outcome == "uncommitted_mutated":
            self.assertEqual(len(warnings), 1, msg=f"预期仅有 1 条恢复提示：{warnings!r}")
            self.assertIn("不算数", joined, msg=f"未提交撤回提示缺少「不算数」：{warnings!r}")
            self.assertIn("已恢复", joined, msg=f"现场已改撤回后提示缺少「已恢复」：{warnings!r}")
            self.assertNotIn("登录没有变", joined, msg=f"现场已改撤回后不应报「登录没有变」：{warnings!r}")
            self.assertNotIn("已经做完", joined, msg=f"未提交撤回提示不能出现「已经做完」：{warnings!r}")
        elif outcome == "committed_with_journal":
            self.assertEqual(len(warnings), 1, msg=f"预期仅有 1 条收尾提示：{warnings!r}")
            self.assertIn("已经做完", joined, msg=f"已提交收尾提示缺少「已经做完」：{warnings!r}")
            for forbidden in COMMITTED_FORBIDDEN_WARNINGS:
                self.assertNotIn(
                    forbidden,
                    joined,
                    msg=f"已提交收尾提示绝不能包含 {forbidden!r}，实际：{warnings!r}",
                )
        else:
            self.fail(f"未知的 outcome={outcome!r}")
        return data

    def assert_list_only_touched_active(self, pool_before: dict, emails: list[str], active: str) -> dict:
        """list（不带 --refresh）之后的池和之前留底的对照：
        - 当前号那一条刚查成功：带着成功的检查结果，收进池的登录文件就是现场这一份（逐字节，规矩 2）；
        - 别的记录一个字都没变（撤回 / 清记录都不许顺手往别的号里写东西）；
        - last_txn / last_switch_at 以及别的顶层字段没变：list 只了结切换记录，不改「提交了没有」这件事。
        """
        pool = self.read_pool()
        self.assertEqual([a["email"] for a in pool["accounts"]], emails)
        ai = emails.index(active)
        act = pool["accounts"][ai]
        self.assertEqual(
            act["files"],
            self.live_files(),
            msg=f"list 刚查成功的当前号 {active}：池里收的必须就是现场这一份登录文件",
        )
        self.assert_record_verified(act, label=f"list 之后的当前号 {active}")
        for i, acc in enumerate(pool["accounts"]):
            if i != ai:
                self.assertEqual(
                    acc,
                    pool_before["accounts"][i],
                    msg=f"list 没查 {acc['email']}，它在池里的整条记录不该有任何变化",
                )
        self.assertEqual(
            {k: v for k, v in pool.items() if k != "accounts"},
            {k: v for k, v in pool_before.items() if k != "accounts"},
            msg="list 不许改 last_txn / last_switch_at 等顶层字段",
        )
        return pool

    def recover_via_list_json_and_assert(
        self,
        *,
        expected_live: str,
        outcome: str,
        committed: bool,
        expected_txn_id: str | None = None,
        expected_live_access: str | None = None,
        a_access: str | None = None,
        u_access: str | None = None,
        forbid_error_fields: bool = False,
        broken_emails: tuple[str, ...] = (),
        expect_auto_recheck: bool = False,
    ) -> dict:
        """A / U 场景下执行 `agyswap list --json` 并核对四样结果。"""
        expected_email = A if expected_live == "A" else U
        data = self.assert_list_json_output(
            expected_emails=[A, U],
            expected_active=expected_email,
            outcome=outcome,
            broken_emails=broken_emails,
        )
        if expected_live == "A":
            self.assert_complete_a(access=expected_live_access)
        elif expected_live == "U":
            self.assert_complete_u(access=expected_live_access)
        else:
            self.fail(f"未知的 expected_live={expected_live!r}")
        self.assert_pool_commit_state(
            committed=committed,
            expected_txn_id=expected_txn_id,
            a_access=a_access,
            u_access=u_access,
            forbid_error_fields=forbid_error_fields,
            broken_emails=broken_emails,
            u_untouched=False if broken_emails else None,
            expect_auto_recheck=expect_auto_recheck,
        )
        return data


# ======================================================================== 第一部分：A → U 全量硬退出检查点矩阵


class HardCrashUseTest(CrashTestBase):
    """在真实子进程中运行 `agyswap use u@new.com`（老登录 A → 新版登录 U），
    覆盖从查原号、存池、写记录、逐文件放入、验证目标、唯一提交点（含 os.replace 与目录落盘）到清记录的全部 27 个硬退出点；
    另有一条：最要紧的那个窗口之后，下一次运行不是 list 而是再切一次。
    """

    def setUp(self):
        super().setUp()
        self.setup_a_and_u()

    def crash_use(self, *, func: str, nth: int = 1, when: str, match: str | None = None) -> subprocess.CompletedProcess:
        return self.crash_use_target(U, func=func, nth=nth, when=when, match=match)

    # ---- 1. query_usage 第 1 次：切走前查原号 A

    def test_crash_query_usage_outgoing_before(self):
        self.crash_use(func="query_usage", nth=1, when="before")
        self.assert_after_crash_a_to_u(
            tokens={LEGACY: (A, RT_A)},
            aux={SCOPE: SCOPE_A},
            committed=False,
            journal_present=False,
            token_access={LEGACY: "ok+r"},
            a_access="ok+r",
            u_access="ok+r",
        )
        self.assertEqual(self.live_call_counts(), (0, 0))

        self.recover_via_list_json_and_assert(expected_live="A", outcome="no_journal", committed=False)

    def test_crash_query_usage_outgoing_after(self):
        self.crash_use(func="query_usage", nth=1, when="after")
        self.assert_after_crash_a_to_u(
            tokens={LEGACY: (A, RT_A)},
            aux={SCOPE: SCOPE_A},
            committed=False,
            journal_present=False,
            token_access={LEGACY: "ok+r+r"},
            a_access="ok+r",
            u_access="ok+r",
        )
        self.assertEqual(self.live_call_counts(), (1, 0))

        self.recover_via_list_json_and_assert(expected_live="A", outcome="no_journal", committed=False)

    # ---- 2. save_pool 第 1 次：安置原号 A 与预写目标 U 的重查记号一起落盘

    def test_crash_save_pool_outgoing_before(self):
        self.crash_use(func="save_pool", nth=1, when="before")
        self.assertEqual(self.live_call_counts(), (1, 0))
        self.assert_after_crash_a_to_u(
            tokens={LEGACY: (A, RT_A)},
            aux={SCOPE: SCOPE_A},
            committed=False,
            journal_present=False,
            token_access={LEGACY: "ok+r+r"},
            a_access="ok+r",
            u_access="ok+r",
        )

        self.recover_via_list_json_and_assert(expected_live="A", outcome="no_journal", committed=False)

    def test_crash_save_pool_outgoing_after(self):
        self.crash_use(func="save_pool", nth=1, when="after")
        self.assertEqual(self.live_call_counts(), (1, 0))
        self.assert_after_crash_a_to_u(
            tokens={LEGACY: (A, RT_A)},
            aux={SCOPE: SCOPE_A},
            committed=False,
            journal_present=False,
            token_access={LEGACY: "ok+r+r"},
            a_access="ok+r+r",
            u_access="ok+r",
            expect_auto_recheck=True,
        )

        self.recover_via_list_json_and_assert(
            expected_live="A", outcome="no_journal", committed=False, expect_auto_recheck=True,
        )

    # ---- 3. write_journal：写 v2 切换记录

    def test_crash_write_journal_before(self):
        self.crash_use(func="write_journal", nth=1, when="before")
        self.assertEqual(self.live_call_counts(), (1, 0))
        self.assert_after_crash_a_to_u(
            tokens={LEGACY: (A, RT_A)},
            aux={SCOPE: SCOPE_A},
            committed=False,
            journal_present=False,
            token_access={LEGACY: "ok+r+r"},
            a_access="ok+r+r",
            u_access="ok+r",
            expect_auto_recheck=True,
        )

        self.recover_via_list_json_and_assert(
            expected_live="A", outcome="no_journal", committed=False, expect_auto_recheck=True,
        )

    def test_crash_write_journal_after(self):
        self.crash_use(func="write_journal", nth=1, when="after")
        self.assertEqual(self.live_call_counts(), (1, 0))
        self.assert_after_crash_a_to_u(
            tokens={LEGACY: (A, RT_A)},
            aux={SCOPE: SCOPE_A},
            committed=False,
            journal_present=True,
            step=0,
            token_access={LEGACY: "ok+r+r"},
            a_access="ok+r+r",
            u_access="ok+r",
            journal_before_access="ok+r+r",
            journal_target_access="ok+r",
            expect_auto_recheck=True,
        )

        self.recover_via_list_json_and_assert(
            expected_live="A", outcome="uncommitted_unchanged", committed=False, expect_auto_recheck=True,
        )

    # ---- 4. switch_plan 阶段：固定顺序 UNIFIED → 删 LEGACY → SESSION → 删 SCOPE

    def test_crash_atomic_write_unified_before(self):
        self.crash_use(func="atomic_write", nth=1, when="before", match=self.path(UNIFIED))
        self.assertEqual(self.live_call_counts(), (1, 0))
        self.assert_after_crash_a_to_u(
            tokens={LEGACY: (A, RT_A)},
            aux={SCOPE: SCOPE_A},
            committed=False,
            journal_present=True,
            step=1,
            token_access={LEGACY: "ok+r+r"},
            a_access="ok+r+r",
            u_access="ok+r",
            journal_before_access="ok+r+r",
            journal_target_access="ok+r",
            expect_auto_recheck=True,
        )

        self.recover_via_list_json_and_assert(
            expected_live="A", outcome="uncommitted_unchanged", committed=False, expect_auto_recheck=True,
        )

    def test_crash_replace_unified_before_leaves_only_a_private_temp_file(self):
        """放 U 的令牌放到一半硬退：中间文件已经写好（里面是 U 的令牌）、还没换到正式的文件名上。
        现场的登录文件一个没变；那个中间文件权限得是 0600；下次运行说「不算数、登录没有变」，
        而且不把中间文件当成登录、也不为它多报一条提示。"""
        self.crash_use(func="os.replace", nth=1, when="before", match=self.path(UNIFIED))
        self.assertEqual(self.live_call_counts(), (1, 0))
        self.assert_after_crash_a_to_u(
            tokens={LEGACY: (A, RT_A)},
            aux={SCOPE: SCOPE_A},
            committed=False,
            journal_present=True,
            step=1,
            token_access={LEGACY: "ok+r+r"},
            a_access="ok+r+r",
            u_access="ok+r",
            journal_before_access="ok+r+r",
            journal_target_access="ok+r",
            expect_auto_recheck=True,
        )
        auth_dir = os.path.dirname(self.path(UNIFIED))
        self.assertEqual(os.readlink(os.path.join(auth_dir, '.agyswap.owner')), self.path('.agyswap.lock'))
        expected = {os.path.basename(r) for r in KNOWN_FILES} | {'.agyswap.owner'}
        leftovers = sorted(set(os.listdir(auth_dir)) - expected)
        self.assertEqual(len(leftovers), 1, msg=f"登录目录里应正好多出 1 个写了一半的中间文件，实际：{leftovers}")
        self.assertTrue(leftovers[0].startswith('.agyswap-tmp-'))
        tmp = os.path.join(auth_dir, leftovers[0])
        self.assert_private_file(tmp, label="放 U 令牌的中间文件")
        with open(tmp, encoding="utf-8") as f:
            self.assertEqual(json.load(f).get("id_token_email"), U, "中间文件里应是正要放进去的 U 的令牌")

        self.recover_via_list_json_and_assert(
            expected_live="A", outcome="uncommitted_unchanged", committed=False, expect_auto_recheck=True,
        )

    def test_crash_atomic_write_unified_after(self):
        self.crash_use(func="atomic_write", nth=1, when="after", match=self.path(UNIFIED))
        self.assertEqual(self.live_call_counts(), (1, 0))
        # 已放进 UNIFIED，A 的 LEGACY 和 SCOPE 仍在（半截状态）
        self.assert_after_crash_a_to_u(
            tokens={LEGACY: (A, RT_A), UNIFIED: (U, RT_U)},
            aux={SCOPE: SCOPE_A},
            committed=False,
            journal_present=True,
            step=1,
            token_access={LEGACY: "ok+r+r", UNIFIED: "ok+r"},
            a_access="ok+r+r",
            u_access="ok+r",
            journal_before_access="ok+r+r",
            journal_target_access="ok+r",
            expect_auto_recheck=True,
        )

        self.recover_via_list_json_and_assert(
            expected_live="A", outcome="uncommitted_mutated", committed=False, expect_auto_recheck=True,
        )

    def test_crash_unlink_legacy_before(self):
        self.crash_use(func="os.unlink", nth=1, when="before", match=self.path(LEGACY))
        self.assertEqual(self.live_call_counts(), (1, 0))
        self.assert_after_crash_a_to_u(
            tokens={LEGACY: (A, RT_A), UNIFIED: (U, RT_U)},
            aux={SCOPE: SCOPE_A},
            committed=False,
            journal_present=True,
            step=2,
            token_access={LEGACY: "ok+r+r", UNIFIED: "ok+r"},
            a_access="ok+r+r",
            u_access="ok+r",
            journal_before_access="ok+r+r",
            journal_target_access="ok+r",
            expect_auto_recheck=True,
        )

        self.recover_via_list_json_and_assert(
            expected_live="A", outcome="uncommitted_mutated", committed=False, expect_auto_recheck=True,
        )

    def test_crash_unlink_legacy_after(self):
        """第三轮最要紧的窗口：拿走 A 令牌之后退出，现场是 U 的令牌 + A 的 scope。"""
        self.crash_use(func="os.unlink", nth=1, when="after", match=self.path(LEGACY))
        self.assertEqual(self.live_call_counts(), (1, 0))
        self.assert_after_crash_a_to_u(
            tokens={UNIFIED: (U, RT_U)},
            aux={SCOPE: SCOPE_A},
            committed=False,
            journal_present=True,
            step=2,
            token_access={UNIFIED: "ok+r"},
            a_access="ok+r+r",
            u_access="ok+r",
            journal_before_access="ok+r+r",
            journal_target_access="ok+r",
            expect_auto_recheck=True,
        )

        self.recover_via_list_json_and_assert(
            expected_live="A", outcome="uncommitted_mutated", committed=False, expect_auto_recheck=True,
        )

    def test_crash_unlink_legacy_after_then_use_again(self):
        """同一个窗口（现场是 U 的令牌 + A 的 scope），下一次运行不是 list，而是用户又切了一次 `use U`。
        规矩：先把上次那半截撤回（说「不算数」），再从头切一遍。做完之后现场是完整的 U、**没有 A 的 scope 残留**，
        池里 U 的记录里也没有 A 的 scope（第三轮乙3：旧附属文件记到新号头上），A 的记录还带着自己的 scope。"""
        self.crash_use(func="os.unlink", nth=1, when="after", match=self.path(LEGACY))
        self.assertEqual(self.live_call_counts(), (1, 0))
        self.assert_after_crash_a_to_u(
            tokens={UNIFIED: (U, RT_U)},
            aux={SCOPE: SCOPE_A},
            committed=False,
            journal_present=True,
            step=2,
            token_access={UNIFIED: "ok+r"},
            a_access="ok+r+r",
            u_access="ok+r",
            expect_auto_recheck=True,
        )
        self.clear_calls()

        r = self.run_swap("use", U)
        self.assertIn("不算数", r.stdout, msg=f"再切之前应先交代上次那半截不算数：{r.stdout}")
        self.assertIn("已切换到", r.stdout, msg=f"撤回之后应接着把这次切换做完：{r.stdout}")
        self.assertLess(r.stdout.index("不算数"), r.stdout.index("已切换到"), "先了结上一次，再报这一次")
        self.assertFalse(self.journal_exists(), "两次都了结了，不应留着切换记录")
        live = self.assert_complete_u(access="ok+r+r")
        pool = self.assert_pool_commit_state(committed=True, a_access="ok+r+r+r", u_access="ok+r+r")
        self.assertEqual(pool["accounts"][1]["files"], live, "收进池的 U 必须就是验证过的现场这一份")
        # 撤回后的 A 被当作原号重新查了一次、再放入 U 验证：现场一共查了 2 次额度、1 次登录状态
        self.assertEqual(self.live_call_counts(), (2, 1))

        self.recover_via_list_json_and_assert(
            expected_live="U",
            outcome="no_journal",
            committed=True,
            expected_txn_id=pool["last_txn"],
        )

    def test_crash_atomic_write_session_before(self):
        self.crash_use(func="atomic_write", nth=1, when="before", match=self.path(SESSION))
        self.assertEqual(self.live_call_counts(), (1, 0))
        # 0.5 顺序：UNIFIED 已写、LEGACY 已删，尚未写 SESSION -> 现场为 {UNIFIED, SCOPE}
        self.assert_after_crash_a_to_u(
            tokens={UNIFIED: (U, RT_U)},
            aux={SCOPE: SCOPE_A},
            committed=False,
            journal_present=True,
            step=3,
            token_access={UNIFIED: "ok+r"},
            a_access="ok+r+r",
            u_access="ok+r",
            journal_before_access="ok+r+r",
            journal_target_access="ok+r",
            expect_auto_recheck=True,
        )

        self.recover_via_list_json_and_assert(
            expected_live="A", outcome="uncommitted_mutated", committed=False, expect_auto_recheck=True,
        )

    def test_crash_atomic_write_session_after(self):
        self.crash_use(func="atomic_write", nth=1, when="after", match=self.path(SESSION))
        self.assertEqual(self.live_call_counts(), (1, 0))
        # 0.5 顺序：已写 SESSION，A 的 SCOPE 尚未删 -> 现场为 {UNIFIED, SESSION, SCOPE}
        self.assert_after_crash_a_to_u(
            tokens={UNIFIED: (U, RT_U)},
            aux={SESSION: SESSION_U, SCOPE: SCOPE_A},
            committed=False,
            journal_present=True,
            step=3,
            token_access={UNIFIED: "ok+r"},
            a_access="ok+r+r",
            u_access="ok+r",
            journal_before_access="ok+r+r",
            journal_target_access="ok+r",
            expect_auto_recheck=True,
        )

        self.recover_via_list_json_and_assert(
            expected_live="A", outcome="uncommitted_mutated", committed=False, expect_auto_recheck=True,
        )

    def test_crash_unlink_scope_before(self):
        self.crash_use(func="os.unlink", nth=1, when="before", match=self.path(SCOPE))
        self.assertEqual(self.live_call_counts(), (1, 0))
        self.assert_after_crash_a_to_u(
            tokens={UNIFIED: (U, RT_U)},
            aux={SESSION: SESSION_U, SCOPE: SCOPE_A},
            committed=False,
            journal_present=True,
            step=4,
            token_access={UNIFIED: "ok+r"},
            a_access="ok+r+r",
            u_access="ok+r",
            journal_before_access="ok+r+r",
            journal_target_access="ok+r",
            expect_auto_recheck=True,
        )

        self.recover_via_list_json_and_assert(
            expected_live="A", outcome="uncommitted_mutated", committed=False, expect_auto_recheck=True,
        )

    def test_crash_unlink_scope_after(self):
        self.crash_use(func="os.unlink", nth=1, when="after", match=self.path(SCOPE))
        self.assertEqual(self.live_call_counts(), (1, 0))
        # 已删 SCOPE：现场已是完整 U，但尚未验证、未提交 -> 0.5 一律不算数并撤回 A
        self.assert_after_crash_a_to_u(
            tokens={UNIFIED: (U, RT_U)},
            aux={SESSION: SESSION_U},
            committed=False,
            journal_present=True,
            step=4,
            token_access={UNIFIED: "ok+r"},
            a_access="ok+r+r",
            u_access="ok+r",
            journal_before_access="ok+r+r",
            journal_target_access="ok+r",
            expect_auto_recheck=True,
        )

        self.recover_via_list_json_and_assert(
            expected_live="A", outcome="uncommitted_mutated", committed=False, expect_auto_recheck=True,
        )

    # ---- 5. 验证目标 U 阶段（login_status 与 query_usage nth=2）：未提交，下次必须撤回 A

    def test_crash_login_status_before(self):
        self.crash_use(func="login_status", nth=1, when="before")
        self.assert_after_crash_a_to_u(
            tokens={UNIFIED: (U, RT_U)},
            aux={SESSION: SESSION_U},
            committed=False,
            journal_present=True,
            token_access={UNIFIED: "ok+r"},
            a_access="ok+r+r",
            u_access="ok+r",
            journal_before_access="ok+r+r",
            journal_target_access="ok+r",
            expect_auto_recheck=True,
            verifying=True,
        )
        self.assertEqual(self.live_call_counts(), (1, 0))

        self.recover_via_list_json_and_assert(
            expected_live="A", outcome="uncommitted_mutated", committed=False, expect_auto_recheck=True,
        )

    def test_crash_login_status_after(self):
        self.crash_use(func="login_status", nth=1, when="after")
        self.assert_after_crash_a_to_u(
            tokens={UNIFIED: (U, RT_U)},
            aux={SESSION: SESSION_U},
            committed=False,
            journal_present=True,
            token_access={UNIFIED: "ok+r"},
            a_access="ok+r+r",
            u_access="ok+r",
            journal_before_access="ok+r+r",
            journal_target_access="ok+r",
            expect_auto_recheck=True,
            verifying=True,
        )
        self.assertEqual(self.live_call_counts(), (1, 1))

        self.recover_via_list_json_and_assert(
            expected_live="A", outcome="uncommitted_mutated", committed=False, expect_auto_recheck=True,
        )

    def test_crash_query_usage_target_before(self):
        self.crash_use(func="query_usage", nth=2, when="before")
        self.assert_after_crash_a_to_u(
            tokens={UNIFIED: (U, RT_U)},
            aux={SESSION: SESSION_U},
            committed=False,
            journal_present=True,
            token_access={UNIFIED: "ok+r"},
            a_access="ok+r+r",
            u_access="ok+r",
            journal_before_access="ok+r+r",
            journal_target_access="ok+r",
            expect_auto_recheck=True,
            verifying=True,
        )
        self.assertEqual(self.live_call_counts(), (1, 1))

        self.recover_via_list_json_and_assert(
            expected_live="A", outcome="uncommitted_mutated", committed=False, expect_auto_recheck=True,
        )

    def test_crash_query_usage_target_after(self):
        self.crash_use(func="query_usage", nth=2, when="after")
        # 目标 U 的 usage 已查完并刷新为 ok+r+r，但还没记账落盘 -> 仍未提交
        self.assert_after_crash_a_to_u(
            tokens={UNIFIED: (U, RT_U)},
            aux={SESSION: SESSION_U},
            committed=False,
            journal_present=True,
            token_access={UNIFIED: "ok+r+r"},
            a_access="ok+r+r",
            u_access="ok+r",
            journal_before_access="ok+r+r",
            journal_target_access="ok+r",
            expect_auto_recheck=True,
            verifying=True,
        )
        self.assertEqual(self.live_call_counts(), (2, 1))

        # usage 已写新字节，但进程还没核对，重启不能凭同一刷新令牌认领。
        live, pool = self.live_files(), self.pool_bytes()
        self.assertNotIn("checked", self.read_journal())
        for cmd in (("list", "--json"), ("recover",)):
            r = self.run_swap(*cmd, ok=False)
            self.assertEqual(r.returncode, 1)
            self.assertEqual(self.live_files(), live)
            self.assertEqual(self.pool_bytes(), pool)
            self.assertEqual(self.read_journal()["hold"]["files"],
                             {UNIFIED: hashlib.sha256(live[UNIFIED].encode()).hexdigest()})
        self.run_swap("recover", "--restore")
        self.assert_complete_a(access="ok+r+r")
        self.assertFalse(self.journal_exists())

    # ---- 6. 唯一提交点前后：save_pool nth=2 / os.replace(pool_path) nth=2 / 紧接第二次替换池文件的 _fsync_dir

    def test_crash_save_pool_commit_before(self):
        self.crash_use(func="save_pool", nth=2, when="before")
        self.assertEqual(self.live_call_counts(), (2, 1))
        self.assert_after_crash_a_to_u(
            tokens={UNIFIED: (U, RT_U)},
            aux={SESSION: SESSION_U},
            committed=False,
            journal_present=True,
            token_access={UNIFIED: "ok+r+r"},
            a_access="ok+r+r",
            u_access="ok+r",
            journal_before_access="ok+r+r",
            journal_target_access="ok+r",
            expect_auto_recheck=True,
            verifying=True,
        )

        self.recover_via_list_json_and_assert(
            expected_live="A", outcome="uncommitted_mutated", committed=False, expect_auto_recheck=True,
        )

    def test_crash_replace_pool_commit_before(self):
        """存池的 os.replace 之前硬退：临时文件已写好本次 last_txn，但 accounts.json 未替换 -> 未提交。"""
        self.crash_use(func="os.replace", nth=2, when="before", match=self.pool_path)
        self.assertEqual(self.live_call_counts(), (2, 1))
        live, _pool, j = self.assert_after_crash_a_to_u(
            tokens={UNIFIED: (U, RT_U)},
            aux={SESSION: SESSION_U},
            committed=False,
            journal_present=True,
            token_access={UNIFIED: "ok+r+r"},
            a_access="ok+r+r",
            u_access="ok+r",
            journal_before_access="ok+r+r",
            journal_target_access="ok+r",
            expect_auto_recheck=True,
            verifying=True,
        )
        tmp_names = [n for n in os.listdir(self.data_dir) if n.startswith(".agyswap-")]
        self.assertEqual(len(tmp_names), 1, msg=f"预期存在 1 个待替换的 .agyswap-* 临时文件，实际：{tmp_names}")
        self.assert_private_file(os.path.join(self.data_dir, tmp_names[0]), label="写了一半的池（里面有所有号的令牌）")
        with open(os.path.join(self.data_dir, tmp_names[0]), encoding="utf-8") as f:
            staged_pool = json.load(f)
        self.assertEqual(staged_pool.get("last_txn"), j["id"], "临时池文件应已写好本次切换的 last_txn")
        self.assertIn("last_switch_at", staged_pool, "临时池文件应已写好 last_switch_at")
        self.assertNotIn("auto_recheck", staged_pool["accounts"][1])
        self.assertEqual(staged_pool["accounts"][1]["files"], live)

        self.recover_via_list_json_and_assert(
            expected_live="A", outcome="uncommitted_mutated", committed=False, expect_auto_recheck=True,
        )

    def test_crash_replace_pool_commit_after(self):
        """存池的 os.replace 之后硬退：唯一提交点已完成 -> 下次保持完整 U 并说明「已经做完」。"""
        self.crash_use(func="os.replace", nth=2, when="after", match=self.pool_path)
        self.assertEqual(self.live_call_counts(), (2, 1))
        _live, _pool, j = self.assert_after_crash_a_to_u(
            tokens={UNIFIED: (U, RT_U)},
            aux={SESSION: SESSION_U},
            committed=True,
            journal_present=True,
            token_access={UNIFIED: "ok+r+r"},
            a_access="ok+r+r",
            u_access="ok+r+r",
            journal_before_access="ok+r+r",
            journal_target_access="ok+r",
            verifying=True,
        )
        tmp_names = [n for n in os.listdir(self.data_dir) if n.startswith(".agyswap-")]
        self.assertEqual(tmp_names, [], msg=f"os.replace 完成后不应残留 .agyswap-* 临时文件：{tmp_names}")

        self.recover_via_list_json_and_assert(
            expected_live="U",
            outcome="committed_with_journal",
            committed=True,
            expected_txn_id=j["id"],
        )

    def test_crash_fsync_dir_after_pool_commit_before(self):
        """存池 os.replace 已完成、目录 _fsync_dir 之前硬退（不数写切换记录的目录同步）-> 已提交。"""
        self.crash_use(func="_fsync_dir", nth=2, when="before", match=self.pool_path)
        self.assertEqual(self.live_call_counts(), (2, 1))
        _live, _pool, j = self.assert_after_crash_a_to_u(
            tokens={UNIFIED: (U, RT_U)},
            aux={SESSION: SESSION_U},
            committed=True,
            journal_present=True,
            token_access={UNIFIED: "ok+r+r"},
            a_access="ok+r+r",
            u_access="ok+r+r",
            journal_before_access="ok+r+r",
            journal_target_access="ok+r",
            verifying=True,
        )

        self.recover_via_list_json_and_assert(
            expected_live="U",
            outcome="committed_with_journal",
            committed=True,
            expected_txn_id=j["id"],
        )

    def test_crash_save_pool_commit_after(self):
        self.crash_use(func="save_pool", nth=2, when="after")
        self.assertEqual(self.live_call_counts(), (2, 1))
        _live, _pool, j = self.assert_after_crash_a_to_u(
            tokens={UNIFIED: (U, RT_U)},
            aux={SESSION: SESSION_U},
            committed=True,
            journal_present=True,
            token_access={UNIFIED: "ok+r+r"},
            a_access="ok+r+r",
            u_access="ok+r+r",
            journal_before_access="ok+r+r",
            journal_target_access="ok+r",
            verifying=True,
        )

        self.recover_via_list_json_and_assert(
            expected_live="U",
            outcome="committed_with_journal",
            committed=True,
            expected_txn_id=j["id"],
        )

    # ---- 7. 清记录阶段：clear_journal 与 os.unlink(journal_path)

    def test_crash_clear_journal_before(self):
        self.crash_use(func="clear_journal", nth=1, when="before")
        self.assertEqual(self.live_call_counts(), (2, 1))
        _live, _pool, j = self.assert_after_crash_a_to_u(
            tokens={UNIFIED: (U, RT_U)},
            aux={SESSION: SESSION_U},
            committed=True,
            journal_present=True,
            token_access={UNIFIED: "ok+r+r"},
            a_access="ok+r+r",
            u_access="ok+r+r",
            journal_before_access="ok+r+r",
            journal_target_access="ok+r",
            verifying=True,
        )

        self.recover_via_list_json_and_assert(
            expected_live="U",
            outcome="committed_with_journal",
            committed=True,
            expected_txn_id=j["id"],
        )

    def test_crash_unlink_journal_before(self):
        self.crash_use(func="os.unlink", nth=1, when="before", match=self.journal_path)
        self.assertEqual(self.live_call_counts(), (2, 1))
        _live, _pool, j = self.assert_after_crash_a_to_u(
            tokens={UNIFIED: (U, RT_U)},
            aux={SESSION: SESSION_U},
            committed=True,
            journal_present=True,
            token_access={UNIFIED: "ok+r+r"},
            a_access="ok+r+r",
            u_access="ok+r+r",
            journal_before_access="ok+r+r",
            journal_target_access="ok+r",
            verifying=True,
        )

        self.recover_via_list_json_and_assert(
            expected_live="U",
            outcome="committed_with_journal",
            committed=True,
            expected_txn_id=j["id"],
        )

    def test_crash_unlink_journal_after(self):
        self.crash_use(func="os.unlink", nth=1, when="after", match=self.journal_path)
        self.assertEqual(self.live_call_counts(), (2, 1))
        _live, pool, _j = self.assert_after_crash_a_to_u(
            tokens={UNIFIED: (U, RT_U)},
            aux={SESSION: SESSION_U},
            committed=True,
            journal_present=False,
            token_access={UNIFIED: "ok+r+r"},
            a_access="ok+r+r",
            u_access="ok+r+r",
        )

        self.recover_via_list_json_and_assert(
            expected_live="U",
            outcome="no_journal",
            committed=True,
            expected_txn_id=pool["last_txn"],
        )

    def test_crash_clear_journal_after(self):
        self.crash_use(func="clear_journal", nth=1, when="after")
        self.assertEqual(self.live_call_counts(), (2, 1))
        _live, pool, _j = self.assert_after_crash_a_to_u(
            tokens={UNIFIED: (U, RT_U)},
            aux={SESSION: SESSION_U},
            committed=True,
            journal_present=False,
            token_access={UNIFIED: "ok+r+r"},
            a_access="ok+r+r",
            u_access="ok+r+r",
        )

        self.recover_via_list_json_and_assert(
            expected_live="U",
            outcome="no_journal",
            committed=True,
            expected_txn_id=pool["last_txn"],
        )


class HardCrashProgressTest(CrashTestBase):
    """在每次写进度和动文件的边界硬退。用 recover 而非 list，避免查额度刷新令牌、更新账号池。"""

    def setUp(self):
        super().setUp()
        self.setup_a_and_u()
        # 切走前仍会查 A 并存池，但令牌不刷新，便于用动作前的独立快照比对。
        self.set_behavior({"refresh_on_usage": False})
        self.before = self.live_bytes()
        self.target = {rel: text.encode() for rel, text in self.initial_u_record["files"].items()}

    def live_bytes(self):
        return {rel: self.read_bytes(rel) for rel in KNOWN_FILES if self.exists(rel)}

    def crash_put(self, step, when):
        self.clear_calls()
        if when == "before":
            # 只数切换记录自身的目录同步：先 step=0，再每步一次；同步返回时文件尚未动。
            self.crash_use_target(U, func="_fsync_dir", match=self.journal_path, nth=step + 1, when="after")
        else:
            # 单步落盘的最后动作：写文件是 replace 后同步父目录，拿走文件是 unlink 后同步父目录。
            self.crash_use_target(U, func="_fsync_dir", match=self.path(PUT_A_TO_U[step - 1]), when="after")
        self.assertEqual([c["args"][:2] for c in self.agy_calls()], [["usage", "--json"]])
        self.assertEqual(self.live_call_counts(), (1, 0))
        j = self.assert_journal_valid_for_a_to_u(step=step, undone=(), before_access="ok+r", target_access="ok+r")
        pool = self.assert_pool_commit_state(
            committed=False, a_access="ok+r", u_access="ok+r", expect_auto_recheck=True,
        )
        self.assertEqual(j["before"], pool["accounts"][0]["files"])
        self.assertEqual({r: c.encode() for r, c in j["before"].items()}, self.before)
        self.assertEqual(j["target_files"], self.initial_u_record["files"])
        done = PUT_A_TO_U[:step if when == "after" else step - 1]
        expected = {r: c for r, c in self.before.items() if r not in done}
        expected.update({r: c for r, c in self.target.items() if r in done})
        self.assertEqual(self.live_bytes(), expected, "现场必须恰好执行完预期的前缀")
        self.clear_calls()
        return j

    def recover_and_check(self, expected, *, stuck_on=None):
        pool, journal = self.pool_bytes(), self.journal_bytes()
        r = self.run_swap("recover", ok=not stuck_on)
        if stuck_on:
            self.assertEqual(r.returncode, 1)
            self.assertIn(stuck_on, r.stdout)
            self.assertIn("分不清", r.stdout)
            disk = self.read_journal()
            hold = disk.pop("hold")
            self.assertEqual(disk, json.loads(journal))
            self.assertIn(stuck_on, hold["files"])
            self.assertEqual(hold["files"][stuck_on], hashlib.sha256(expected[stuck_on]).hexdigest()
                             if stuck_on in expected else None)
        else:
            self.assertIn("不算数", r.stdout)
            self.assertFalse(self.journal_exists())
        self.assertEqual(self.live_bytes(), expected)
        self.assertEqual(self.pool_bytes(), pool, "恢复不许改动已安置原号的池文件")
        self.assertEqual(self.agy_calls(), [])

    def test_step_durable_before_each_file(self):
        for step, rel in enumerate(PUT_A_TO_U, 1):
            with self.subTest(step=step, rel=rel):
                self.crash_put(step, "before")
                self.recover_and_check(self.before)

    def test_file_done_before_next_step(self):
        for step, rel in enumerate(PUT_A_TO_U, 1):
            with self.subTest(step=step, rel=rel):
                self.crash_put(step, "after")
                self.recover_and_check(self.before)

    def assert_invalid_progress_untouched(self, **changes):
        j = self.crash_put(2, "after")
        # 记录损坏时不能借用「没有 step 的旧记录」的兜底规则去删别人刚写的 session。
        self.put(SESSION, SESSION_U)
        live, pool = self.live_bytes(), self.pool_bytes()
        with open(self.journal_path, "w", encoding="utf-8") as f:
            json.dump({**j, **changes}, f)
        journal = self.journal_bytes()
        r = self.run_swap("recover", ok=False)
        self.assertEqual(r.returncode, 1)
        self.assertIn("不合格", r.stderr)
        self.assertEqual(self.live_bytes(), live)
        self.assertEqual(self.pool_bytes(), pool)
        self.assertEqual(self.journal_bytes(), journal)
        self.assertEqual(self.agy_calls(), [])

    # （当初标过 expectedFailurePLAN 一：显式 null 不等于没写 step，目前会误撤未碰过的 session。：代码改对之后去掉了，现在是回归测试。）
    def test_null_step_is_not_missing(self):
        self.assert_invalid_progress_untouched(step=None)

    def test_missing_step_assumes_whole_plan(self):
        j = self.crash_put(4, "after")
        del j["step"]
        with open(self.journal_path, "w", encoding="utf-8") as f:
            json.dump(j, f)
        self.recover_and_check(self.before)

    def test_oversized_step_leaves_half_switch_alone(self):
        self.assert_invalid_progress_untouched(step=5)

    def test_duplicate_undone_leaves_half_switch_alone(self):
        self.assert_invalid_progress_untouched(undone=[LEGACY, LEGACY])

    def check_blocked_aux_then_restore(self, expected, *, stuck_on, target):
        # 先推演整组：不能只撤主令牌，把来源不明的附件交给 A，更不能在下次 list 收进池。
        pool = self.pool_bytes()
        self.recover_and_check(expected, stuck_on=stuck_on)
        journal = self.journal_bytes()
        r = self.run_swap("list", "--json", ok=False)
        self.assertEqual(r.returncode, 1)
        self.assertEqual(r.stdout.strip(), "")
        self.assertIn(stuck_on, r.stderr)
        self.assertIn("分不清", r.stderr)
        self.assertIn("agyswap recover", r.stderr)
        self.assertEqual(self.live_bytes(), expected)
        self.assertEqual(self.journal_bytes(), journal)
        self.assertEqual(self.pool_bytes(), pool)
        self.assertEqual(self.agy_calls(), [])

        self.run_swap("recover", "--restore")
        self.assertFalse(self.journal_exists())
        self.assertEqual(self.live_bytes(), self.before)
        self.assertEqual(self.pool_bytes(), pool)
        self.assertEqual(self.agy_calls(), [])

        # 夹具已关掉刷新；人工恢复后往返，每次都要取到各自原本的整组字节。
        txn = None
        for email, files in ((U, target), (A, self.before)):
            self.clear_calls()
            self.run_swap("use", email)
            self.assertEqual(self.live_call_counts(), (2, 1))
            self.assertFalse(self.journal_exists())
            self.assertEqual(self.live_bytes(), files)
            current = self.read_pool()
            self.assertNotEqual(self.assert_txn_id(current.get("last_txn")), txn)
            txn = current["last_txn"]
            self.assertTrue(current.get("last_switch_at"))
            self.assertEqual([a["email"] for a in current["accounts"]], [A, U])
            for acc, bundle in zip(current["accounts"], (self.before, target)):
                self.assertEqual({k: v.encode() for k, v in acc["files"].items()}, bundle)
                self.assert_record_verified(acc, label=acc["email"])

    def test_untouched_aux_even_if_it_looks_like_target(self):
        self.crash_put(2, "after")
        # 别人恰好造出 U 的 session、删了 A 的 scope；这两步都还没开始。
        self.put(SESSION, SESSION_U)
        os.unlink(self.path(SCOPE))
        self.assertEqual(self.live_bytes(), self.target)
        self.check_blocked_aux_then_restore(self.target, stuck_on=SESSION, target=self.target)

    def test_equal_scope_not_in_plan(self):
        # 两侧 scope 相同，放入只需三步；验证开始后计划外的改写，重启没有证据归属。
        self.import_account_from_dir("import-same-scope", {**self.initial_u_record["files"], SCOPE: SCOPE_A})
        initial_u = self.read_pool()["accounts"][1]
        target = {**self.target, SCOPE: SCOPE_A.encode()}
        self.clear_calls()
        self.crash_use_target(U, func="login_status", when="before")
        j = self.assert_journal_valid(
            step=3, verifying=True, target_email=U, before_tokens={LEGACY: (A, RT_A)}, before_aux={SCOPE: SCOPE_A},
            target_tokens={UNIFIED: (U, RT_U)}, target_aux={SESSION: SESSION_U, SCOPE: SCOPE_A},
        )
        pool = self.assert_pool_records(
            specs=[(A, {LEGACY: (A, RT_A)}, {SCOPE: SCOPE_A}, {LEGACY: "ok+r"}),
                   (U, {UNIFIED: (U, RT_U)}, {SESSION: SESSION_U, SCOPE: SCOPE_A}, {UNIFIED: "ok+r"})],
            committed=False,
        )
        self.assertEqual(j["before"], pool["accounts"][0]["files"])
        self.assertEqual({k: v.encode() for k, v in j["before"].items()}, self.before)
        self.assertEqual(j["target_files"], initial_u["files"])
        self.assert_pending_target(pool["accounts"][1], initial_u)
        self.assertEqual(self.live_bytes(), target)
        self.assertEqual(self.live_call_counts(), (1, 0))
        self.clear_calls()
        self.put(SCOPE, "external")
        self.check_blocked_aux_then_restore({**target, SCOPE: b"external"}, stuck_on=SCOPE, target=target)

    def test_mixed_before_already_has_target_ignore_unstarted_aux(self):
        # U 令牌本来就在，放入第 1 步实际是删 LEGACY；之后的 session 不能当成我们写的。
        self.put(UNIFIED, self.target[UNIFIED].decode())
        mixed = self.live_bytes()
        expected_pool = self.read_pool()
        expected_pool["accounts"][1]["auto_recheck"] = True
        pool = (json.dumps(expected_pool, ensure_ascii=False, indent=2, allow_nan=False) + "\n").encode()
        self.crash_use_target(U, func="_run_ops", match=self.path(LEGACY), when="after")
        j = self.assert_journal_valid(
            step=1, before_state="mixed", target_email=U,
            before_tokens={LEGACY: (A, RT_A), UNIFIED: (U, RT_U)}, before_aux={SCOPE: SCOPE_A},
            target_tokens={UNIFIED: (U, RT_U)}, target_aux={SESSION: SESSION_U},
        )
        self.assertEqual({r: c.encode() for r, c in j["before"].items()}, mixed)
        self.assertEqual(self.live_bytes(), {UNIFIED: mixed[UNIFIED], SCOPE: mixed[SCOPE]})
        self.assertEqual(self.pool_bytes(), pool)
        self.assertEqual(self.agy_calls(), [])
        self.put(SESSION, SESSION_U)
        self.recover_and_check({**mixed, SESSION: self.target[SESSION]})

    def test_touched_scope_unknown_even_with_original_token(self):
        self.crash_put(4, "after")
        os.unlink(self.path(UNIFIED))
        self.put(LEGACY, self.before[LEGACY].decode())
        self.put(SCOPE, "external")
        self.recover_and_check({LEGACY: self.before[LEGACY], SESSION: self.target[SESSION], SCOPE: b"external"},
                               stuck_on=SCOPE)

    def crash_undo(self, step, *, after=False):
        j = self.crash_put(4, "after")
        pool = self.pool_bytes()
        if after:
            self.crash_cmd(["recover"], func="_fsync_dir", match=self.path(UNDO_A_TO_U[step - 1]), when="after")
        else:
            self.crash_cmd(["recover"], func="_fsync_dir", match=self.journal_path, nth=step, when="after")
        self.assertEqual(self.read_journal(), {**j, "undone": list(UNDO_A_TO_U[:step])})
        self.assertEqual(self.pool_bytes(), pool)
        self.assertEqual(self.agy_calls(), [])
        done = UNDO_A_TO_U[:step if after else step - 1]
        expected = {r: c for r, c in self.target.items() if r not in done}
        expected.update({r: c for r, c in self.before.items() if r in done})
        self.assertEqual(self.live_bytes(), expected)

    def test_undone_durable_before_each_restore(self):
        for step, rel in enumerate(UNDO_A_TO_U, 1):
            with self.subTest(step=step, rel=rel):
                self.crash_undo(step)
                self.recover_and_check(self.before)

    def test_restore_done_before_next_undone(self):
        for step, rel in enumerate(UNDO_A_TO_U, 1):
            with self.subTest(step=step, rel=rel):
                self.crash_undo(step, after=True)
                self.recover_and_check(self.before)

    def test_completed_undo_rewritten_to_target_sticks(self):
        self.crash_undo(2)  # session 已撤，scope 还没放回。
        self.put(SESSION, SESSION_U)
        self.recover_and_check(self.target, stuck_on=SESSION)

    def test_completed_undo_refreshed_original_token_survives(self):
        self.crash_undo(4)  # 已放回 A；最后一步拿走 U 还没做。
        refreshed = json.dumps(make_cred(A, access="fresh", rt=RT_A))
        self.put(LEGACY, refreshed)
        self.recover_and_check({**self.before, LEGACY: refreshed.encode()})


# ======================================================================== 第二部分：反方向（U → A）硬退出测试


class HardCrashUToATest(CrashTestBase):
    """反方向（U → A）：新版登录 U（UNIFIED + SESSION）切向老登录 A（LEGACY + SCOPE）的硬退出测试。"""

    def setUp(self):
        super().setUp()
        # 现场放 U 并 save，再通过隔离目录导入 A，确保初始池无 last_switch_at / last_txn
        self.put(UNIFIED, json.dumps(make_cred(U, access="ok", unified=True, rt=RT_U)))
        self.put(SESSION, SESSION_U)
        self.run_swap("save")

        self.import_account_from_dir(
            "import-a",
            {
                LEGACY: json.dumps(make_cred(A, access="ok", unified=False, rt=RT_A)),
                SCOPE: SCOPE_A,
            },
        )

        self.assert_complete_u(access="ok+r")
        self.assertFalse(self.journal_exists())
        pool = self.assert_pool_u_and_a()
        self.initial_a_files = dict(pool["accounts"][1]["files"])
        # 目标 A 切换前的整条记录：预写只能多一个重查记号
        self.initial_a_record = json.loads(json.dumps(pool["accounts"][1]))
        self.clear_calls()

    def assert_journal_u_to_a(self, *, step: int = 4, verifying: bool = False) -> dict:
        j = self.assert_journal_valid(
            step=step,
            verifying=verifying,
            target_email=A,
            before_tokens={UNIFIED: (U, RT_U)},
            before_aux={SESSION: SESSION_U},
            target_tokens={LEGACY: (A, RT_A)},
            target_aux={SCOPE: SCOPE_A},
        )
        pool = self.read_pool()
        self.assertEqual(j["before"], pool["accounts"][0]["files"])
        self.assertEqual(j["target_files"], self.initial_a_files)
        return j

    def assert_pool_u_and_a(self, *, committed: bool = False, expected_txn_id: str | None = None) -> dict:
        """没提交：目标 A 只多重查记号；提交了：A 带着这次验证的结果，池里有这次的编号。"""
        exact = {1: self.initial_a_files} if (not committed and hasattr(self, "initial_a_files")) else None
        pool = self.assert_pool_records(
            specs=[
                (U, {UNIFIED: (U, RT_U)}, {SESSION: SESSION_U}, None),
                (A, {LEGACY: (A, RT_A)}, {SCOPE: SCOPE_A}, None),
            ],
            committed=committed,
            expected_txn_id=expected_txn_id,
            exact_files_by_idx=exact,
        )
        a_rec = pool["accounts"][1]
        a_files = a_rec["files"]
        self.assertNotIn(SESSION, a_files, "目标 A 的池记录绝不能混入 U 的 unified-session")
        self.assertNotIn(UNIFIED, a_files)
        if committed:
            self.assert_record_verified(a_rec, label="已提交的目标 A")
        elif hasattr(self, "initial_a_record"):
            self.assert_pending_target(a_rec, self.initial_a_record)
        return pool

    def recover_and_verify_u(self, *, live_mutated: bool) -> dict:
        outcome = "uncommitted_mutated" if live_mutated else "uncommitted_unchanged"
        data = self.assert_list_json_output(expected_emails=[U, A], expected_active=U, outcome=outcome)
        self.assert_complete_u(access="ok+r+r+r")
        self.assert_pool_u_and_a()
        return data

    def test_crash_u_to_a_atomic_write_legacy_before(self):
        self.crash_use_target(A, func="atomic_write", nth=1, when="before", match=self.path(LEGACY))
        self.assert_complete_u(access="ok+r+r")
        self.assertEqual(self.live_call_counts(), (1, 0))
        self.assert_pool_u_and_a()
        self.assert_journal_u_to_a(step=1)

        self.recover_and_verify_u(live_mutated=False)

    def test_crash_u_to_a_atomic_write_legacy_after(self):
        self.crash_use_target(A, func="atomic_write", nth=1, when="after", match=self.path(LEGACY))
        self.assert_live_state(
            tokens={LEGACY: (A, RT_A), UNIFIED: (U, RT_U)},
            aux={SESSION: SESSION_U},
            token_access={LEGACY: "ok+r", UNIFIED: "ok+r+r"},
        )
        self.assertEqual(self.live_call_counts(), (1, 0))
        self.assert_pool_u_and_a()
        self.assert_journal_u_to_a(step=1)

        self.recover_and_verify_u(live_mutated=True)

    def test_crash_u_to_a_unlink_unified_before(self):
        self.crash_use_target(A, func="os.unlink", nth=1, when="before", match=self.path(UNIFIED))
        self.assert_live_state(
            tokens={LEGACY: (A, RT_A), UNIFIED: (U, RT_U)},
            aux={SESSION: SESSION_U},
            token_access={LEGACY: "ok+r", UNIFIED: "ok+r+r"},
        )
        self.assertEqual(self.live_call_counts(), (1, 0))
        self.assert_pool_u_and_a()
        self.assert_journal_u_to_a(step=2)

        self.recover_and_verify_u(live_mutated=True)

    def test_crash_u_to_a_unlink_unified_after(self):
        """核心窗口：拿走 U 令牌之后、拿走 SESSION 之前，现场是 A 的令牌 + U 的残余 session。"""
        self.crash_use_target(A, func="os.unlink", nth=1, when="after", match=self.path(UNIFIED))
        self.assert_live_state(
            tokens={LEGACY: (A, RT_A)},
            aux={SESSION: SESSION_U},
            token_access={LEGACY: "ok+r"},
        )
        self.assertEqual(self.live_call_counts(), (1, 0))
        self.assert_pool_u_and_a()
        self.assert_journal_u_to_a(step=2)

        self.recover_and_verify_u(live_mutated=True)

    def test_crash_u_to_a_unlink_session_before(self):
        self.crash_use_target(A, func="os.unlink", nth=1, when="before", match=self.path(SESSION))
        self.assert_live_state(
            tokens={LEGACY: (A, RT_A)},
            aux={SESSION: SESSION_U},
            token_access={LEGACY: "ok+r"},
        )
        self.assertEqual(self.live_call_counts(), (1, 0))
        self.assert_pool_u_and_a()
        self.assert_journal_u_to_a(step=3)

        self.recover_and_verify_u(live_mutated=True)

    def test_crash_u_to_a_unlink_session_after(self):
        self.crash_use_target(A, func="os.unlink", nth=1, when="after", match=self.path(SESSION))
        self.assert_live_state(
            tokens={LEGACY: (A, RT_A)},
            aux={},
            token_access={LEGACY: "ok+r"},
        )
        self.assertEqual(self.live_call_counts(), (1, 0))
        self.assert_pool_u_and_a()
        self.assert_journal_u_to_a(step=3)

        self.recover_and_verify_u(live_mutated=True)

    def test_crash_u_to_a_atomic_write_scope_before(self):
        self.crash_use_target(A, func="atomic_write", nth=1, when="before", match=self.path(SCOPE))
        self.assert_live_state(
            tokens={LEGACY: (A, RT_A)},
            aux={},
            token_access={LEGACY: "ok+r"},
        )
        self.assertEqual(self.live_call_counts(), (1, 0))
        self.assert_pool_u_and_a()
        self.assert_journal_u_to_a(step=4)

        self.recover_and_verify_u(live_mutated=True)

    def test_crash_u_to_a_atomic_write_scope_after(self):
        self.crash_use_target(A, func="atomic_write", nth=1, when="after", match=self.path(SCOPE))
        self.assert_live_state(
            tokens={LEGACY: (A, RT_A)},
            aux={SCOPE: SCOPE_A},
            token_access={LEGACY: "ok+r"},
        )
        self.assertEqual(self.live_call_counts(), (1, 0))
        self.assert_pool_u_and_a()
        self.assert_journal_u_to_a(step=4)

        self.recover_and_verify_u(live_mutated=True)

    def test_crash_u_to_a_save_pool_commit_before(self):
        self.crash_use_target(A, func="save_pool", nth=2, when="before")
        self.assert_live_state(
            tokens={LEGACY: (A, RT_A)},
            aux={SCOPE: SCOPE_A},
            token_access={LEGACY: "ok+r+r"},
        )
        self.assertEqual(self.live_call_counts(), (2, 1))
        self.assert_pool_u_and_a()
        self.assert_journal_u_to_a(verifying=True)

        self.recover_and_verify_u(live_mutated=True)

    def test_crash_u_to_a_replace_pool_commit_before(self):
        """存池的 os.replace 之前硬退：A 已经验证完、新池只写在临时文件里 -> 没提交，下次撤回到完整的 U。"""
        self.crash_use_target(A, func="os.replace", nth=2, when="before", match=self.pool_path)
        self.assert_live_state(
            tokens={LEGACY: (A, RT_A)},
            aux={SCOPE: SCOPE_A},
            token_access={LEGACY: "ok+r+r"},
        )
        self.assertEqual(self.live_call_counts(), (2, 1))
        self.assert_pool_u_and_a()
        self.assert_journal_u_to_a(verifying=True)

        self.recover_and_verify_u(live_mutated=True)

    def test_crash_u_to_a_replace_pool_commit_after(self):
        """存池的 os.replace 之后硬退：反方向也一样，提交了就算数 ——
        现场是完整的 A（没有 U 的 session 残留），池里有这次的编号和切换时间、A 带着这次验证的结果，
        下次运行只清记录、说「已经做完」，不撤回。"""
        self.crash_use_target(A, func="os.replace", nth=2, when="after", match=self.pool_path)
        live = self.assert_live_state(
            tokens={LEGACY: (A, RT_A)},
            aux={SCOPE: SCOPE_A},
            token_access={LEGACY: "ok+r+r"},
        )
        self.assertEqual(self.live_call_counts(), (2, 1))
        j = self.assert_journal_u_to_a(verifying=True)
        pool = self.assert_pool_u_and_a(committed=True, expected_txn_id=j["id"])
        self.assertEqual(pool["accounts"][1]["files"], live, "提交时收进池的必须就是验证过的现场这一份")

        self.assert_list_json_output(expected_emails=[U, A], expected_active=A, outcome="committed_with_journal")
        self.assert_live_state(
            tokens={LEGACY: (A, RT_A)},
            aux={SCOPE: SCOPE_A},
            token_access={LEGACY: "ok+r+r+r"},
        )
        self.assert_pool_u_and_a(committed=True, expected_txn_id=j["id"])


# ======================================================================== 第三部分：同格式（A → B）硬退出测试


class HardCrashAToBTest(CrashTestBase):
    """同格式（A → B）：两个老登录（各有不同 credential-user-scope）之间切换的硬退出测试。"""

    def setUp(self):
        super().setUp()
        self.put(LEGACY, json.dumps(make_cred(A, access="ok", unified=False, rt=RT_A)))
        self.put(SCOPE, SCOPE_A)
        self.run_swap("save")

        self.import_account_from_dir(
            "import-b",
            {
                LEGACY: json.dumps(make_cred(B, access="ok", unified=False, rt=RT_B)),
                SCOPE: SCOPE_B,
            },
        )

        self.assert_complete_a(access="ok+r")
        self.assertFalse(self.journal_exists())
        pool = self.assert_pool_a_and_b()
        self.initial_b_files = dict(pool["accounts"][1]["files"])
        # 目标 B 切换前的整条记录：预写只能多一个重查记号
        self.initial_b_record = json.loads(json.dumps(pool["accounts"][1]))
        self.clear_calls()

    def assert_journal_a_to_b(self, *, step: int = 2, verifying: bool = False) -> dict:
        j = self.assert_journal_valid(
            step=step,
            verifying=verifying,
            target_email=B,
            before_tokens={LEGACY: (A, RT_A)},
            before_aux={SCOPE: SCOPE_A},
            target_tokens={LEGACY: (B, RT_B)},
            target_aux={SCOPE: SCOPE_B},
        )
        pool = self.read_pool()
        self.assertEqual(j["before"], pool["accounts"][0]["files"])
        self.assertEqual(j["target_files"], self.initial_b_files)
        return j

    def assert_pool_a_and_b(self, *, committed: bool = False, expected_txn_id: str | None = None) -> dict:
        """没提交：目标 B 只多重查记号；提交了：B 带着这次验证的结果，池里有这次的编号。"""
        exact = {1: self.initial_b_files} if (not committed and hasattr(self, "initial_b_files")) else None
        pool = self.assert_pool_records(
            specs=[
                (A, {LEGACY: (A, RT_A)}, {SCOPE: SCOPE_A}, None),
                (B, {LEGACY: (B, RT_B)}, {SCOPE: SCOPE_B}, None),
            ],
            committed=committed,
            expected_txn_id=expected_txn_id,
            exact_files_by_idx=exact,
        )
        b_rec = pool["accounts"][1]
        b_files = b_rec["files"]
        self.assertEqual(b_files[SCOPE], SCOPE_B)
        self.assertNotEqual(b_files[SCOPE], SCOPE_A, "目标 B 的 scope 绝不能被 A 的 scope 污染")
        self.assertEqual(pool["accounts"][0]["files"][SCOPE], SCOPE_A, "原号 A 的 scope 也不能被 B 的盖掉")
        self.assertNotIn(UNIFIED, b_files)
        self.assertNotIn(SESSION, b_files)
        if committed:
            self.assert_record_verified(b_rec, label="已提交的目标 B")
        elif hasattr(self, "initial_b_record"):
            self.assert_pending_target(b_rec, self.initial_b_record)
        return pool

    def recover_and_verify_a(self, *, live_mutated: bool) -> dict:
        outcome = "uncommitted_mutated" if live_mutated else "uncommitted_unchanged"
        data = self.assert_list_json_output(expected_emails=[A, B], expected_active=A, outcome=outcome)
        self.assert_complete_a(access="ok+r+r+r")
        self.assert_pool_a_and_b()
        return data

    def test_crash_a_to_b_atomic_write_legacy_before(self):
        self.crash_use_target(B, func="atomic_write", nth=1, when="before", match=self.path(LEGACY))
        self.assert_complete_a(access="ok+r+r")
        self.assertEqual(self.live_call_counts(), (1, 0))
        self.assert_pool_a_and_b()
        self.assert_journal_a_to_b(step=1)

        self.recover_and_verify_a(live_mutated=False)

    def test_crash_a_to_b_atomic_write_legacy_after(self):
        """核心窗口：令牌已换成 B、scope 还是 A 的 SCOPE_A。"""
        self.crash_use_target(B, func="atomic_write", nth=1, when="after", match=self.path(LEGACY))
        self.assert_live_state(
            tokens={LEGACY: (B, RT_B)},
            aux={SCOPE: SCOPE_A},
            token_access={LEGACY: "ok+r"},
        )
        self.assertEqual(self.live_call_counts(), (1, 0))
        self.assert_pool_a_and_b()
        self.assert_journal_a_to_b(step=1)

        self.recover_and_verify_a(live_mutated=True)

    def test_crash_a_to_b_atomic_write_scope_before(self):
        """核心窗口：刚要覆写 scope 成 B 之前，现场仍是 B 的令牌 + A 的 SCOPE_A。"""
        self.crash_use_target(B, func="atomic_write", nth=1, when="before", match=self.path(SCOPE))
        self.assert_live_state(
            tokens={LEGACY: (B, RT_B)},
            aux={SCOPE: SCOPE_A},
            token_access={LEGACY: "ok+r"},
        )
        self.assertEqual(self.live_call_counts(), (1, 0))
        self.assert_pool_a_and_b()
        self.assert_journal_a_to_b(step=2)

        self.recover_and_verify_a(live_mutated=True)

    def test_crash_a_to_b_atomic_write_scope_after(self):
        self.crash_use_target(B, func="atomic_write", nth=1, when="after", match=self.path(SCOPE))
        self.assert_live_state(
            tokens={LEGACY: (B, RT_B)},
            aux={SCOPE: SCOPE_B},
            token_access={LEGACY: "ok+r"},
        )
        self.assertEqual(self.live_call_counts(), (1, 0))
        self.assert_pool_a_and_b()
        self.assert_journal_a_to_b(step=2)

        self.recover_and_verify_a(live_mutated=True)

    def test_crash_a_to_b_save_pool_commit_before(self):
        self.crash_use_target(B, func="save_pool", nth=2, when="before")
        self.assert_live_state(
            tokens={LEGACY: (B, RT_B)},
            aux={SCOPE: SCOPE_B},
            token_access={LEGACY: "ok+r+r"},
        )
        self.assertEqual(self.live_call_counts(), (2, 1))
        self.assert_pool_a_and_b()
        self.assert_journal_a_to_b(verifying=True)

        self.recover_and_verify_a(live_mutated=True)

    def test_crash_a_to_b_replace_pool_commit_before(self):
        """存池的 os.replace 之前硬退：B 已经验证完、新池只写在临时文件里 -> 没提交，下次撤回到完整的 A。"""
        self.crash_use_target(B, func="os.replace", nth=2, when="before", match=self.pool_path)
        self.assert_live_state(
            tokens={LEGACY: (B, RT_B)},
            aux={SCOPE: SCOPE_B},
            token_access={LEGACY: "ok+r+r"},
        )
        self.assertEqual(self.live_call_counts(), (2, 1))
        self.assert_pool_a_and_b()
        self.assert_journal_a_to_b(verifying=True)

        self.recover_and_verify_a(live_mutated=True)

    def test_crash_a_to_b_replace_pool_commit_after(self):
        """存池的 os.replace 之后硬退：同格式也一样，提交了就算数 ——
        现场是完整的 B（令牌和 scope 都是 B 的），池里有这次的编号和切换时间，下次运行只清记录、说「已经做完」。"""
        self.crash_use_target(B, func="os.replace", nth=2, when="after", match=self.pool_path)
        live = self.assert_live_state(
            tokens={LEGACY: (B, RT_B)},
            aux={SCOPE: SCOPE_B},
            token_access={LEGACY: "ok+r+r"},
        )
        self.assertEqual(self.live_call_counts(), (2, 1))
        j = self.assert_journal_a_to_b(verifying=True)
        pool = self.assert_pool_a_and_b(committed=True, expected_txn_id=j["id"])
        self.assertEqual(pool["accounts"][1]["files"], live, "提交时收进池的必须就是验证过的现场这一份")

        self.assert_list_json_output(expected_emails=[A, B], expected_active=B, outcome="committed_with_journal")
        self.assert_live_state(
            tokens={LEGACY: (B, RT_B)},
            aux={SCOPE: SCOPE_B},
            token_access={LEGACY: "ok+r+r+r"},
        )
        self.assert_pool_a_and_b(committed=True, expected_txn_id=j["id"])


# ======================================================================== 第四部分：撤回过程自身被硬退出


class HardCrashRollbackTest(CrashTestBase):
    """目标验证失败（U 的 login --status 报未登录）进入 _rollback 后，
    在撤回的每一步 before / after 硬退出，确认下次 `agyswap list --json` 接着撤完。
    """

    def setUp(self):
        super().setUp()
        self.setup_a_and_u()
        # 基线搭建完成后再配置假 agy：对目标 U 的 login --status 报未登录，触发 _rollback
        self.set_behavior({
            "per_email": {
                U: {
                    "status_stdout": "Not signed in.\n",
                    "status_exit_code": 1,
                }
            }
        })

    def _crash_rollback_and_verify(
        self,
        *,
        func: str,
        when: str,
        match: str | None = None,
        nth: int = 1,
        crash_tokens: dict[str, tuple[str, str]],
        crash_aux: dict[str, str],
        crash_access: dict[str, str],
        undo_step: int = 0,
        recovery_outcome: str,
        journal_present: bool = True,
    ) -> None:
        self.crash_use_target(U, func=func, nth=nth, when=when, match=match)

        # 1. 当次硬退后：四样核对 + 确认确实走到了对 U 的 login --status 验证阶段
        #    （这时被拒的结果还没记进池：U 只多一个重查记号，没有失效标记）
        self.assert_after_crash_a_to_u(
            tokens=crash_tokens,
            aux=crash_aux,
            committed=False,
            journal_present=journal_present,
            undone=UNDO_A_TO_U[:undo_step],
            token_access=crash_access,
            a_access="ok+r+r",
            u_access="ok+r",
            journal_before_access="ok+r+r" if journal_present else None,
            journal_target_access="ok+r" if journal_present else None,
            forbid_error_fields=True,
            expect_auto_recheck=True,
            verifying=journal_present,
        )
        live_calls = [c["args"][:2] for c in self.agy_calls() if c.get("home") == self.home]
        self.assertEqual(
            live_calls,
            [["usage", "--json"], ["login", "--status"]],
            msg=f"预期真 HOME 先查原号 A 的 usage，再对 U 调 login --status 被拒进入撤回；实际：{live_calls}",
        )

        # 2. 下一次真子进程 `agyswap list --json`：自动接着撤完并核对四样
        self.clear_calls()
        self.recover_via_list_json_and_assert(
            expected_live="A",
            outcome=recovery_outcome,
            committed=False,
            expected_live_access="ok+r+r+r",
            a_access="ok+r+r+r",
            u_access="ok+r",
            forbid_error_fields=True,
            expect_auto_recheck=True,
        )
        list_calls = [c["args"][:2] for c in self.agy_calls() if c.get("home") == self.home]
        self.assertEqual(list_calls, [["usage", "--json"]], msg=f"list 阶段应仅对恢复后的 A 查一次 usage：{list_calls}")

    def test_crash_rollback_entry_before(self):
        """进入 _rollback 之前硬退：刚确认目标 U 被拒，现场仍是完整 U。"""
        self._crash_rollback_and_verify(
            func="_rollback",
            nth=1,
            when="before",
            crash_tokens={UNIFIED: (U, RT_U)},
            crash_aux={SESSION: SESSION_U},
            crash_access={UNIFIED: "ok+r"},
            recovery_outcome="uncommitted_mutated",
        )

    def test_crash_rollback_unlink_session_before(self):
        """撤回步 1（删 SESSION）before 硬退：现场为完整 U（UNIFIED + SESSION）。"""
        self._crash_rollback_and_verify(
            func="os.unlink",
            match=self.path(SESSION),
            nth=1,
            when="before",
            undo_step=1,
            crash_tokens={UNIFIED: (U, RT_U)},
            crash_aux={SESSION: SESSION_U},
            crash_access={UNIFIED: "ok+r"},
            recovery_outcome="uncommitted_mutated",
        )

    def test_crash_rollback_unlink_session_after(self):
        """撤回步 1（删 SESSION）after 硬退：SESSION 已删，现场仅剩 UNIFIED。"""
        self._crash_rollback_and_verify(
            func="os.unlink",
            match=self.path(SESSION),
            nth=1,
            when="after",
            undo_step=1,
            crash_tokens={UNIFIED: (U, RT_U)},
            crash_aux={},
            crash_access={UNIFIED: "ok+r"},
            recovery_outcome="uncommitted_mutated",
        )

    def test_crash_rollback_write_scope_before(self):
        """撤回步 2（写回 SCOPE）before 硬退：SESSION 已删、SCOPE 尚未写回，现场仅剩 UNIFIED。"""
        self._crash_rollback_and_verify(
            func="atomic_write",
            match=self.path(SCOPE),
            nth=1,
            when="before",
            undo_step=2,
            crash_tokens={UNIFIED: (U, RT_U)},
            crash_aux={},
            crash_access={UNIFIED: "ok+r"},
            recovery_outcome="uncommitted_mutated",
        )

    def test_crash_rollback_write_scope_after(self):
        """撤回步 2（写回 SCOPE）after 硬退：SCOPE 已写回，现场为 UNIFIED + SCOPE_A。"""
        self._crash_rollback_and_verify(
            func="atomic_write",
            match=self.path(SCOPE),
            nth=1,
            when="after",
            undo_step=2,
            crash_tokens={UNIFIED: (U, RT_U)},
            crash_aux={SCOPE: SCOPE_A},
            crash_access={UNIFIED: "ok+r"},
            recovery_outcome="uncommitted_mutated",
        )

    def test_crash_rollback_write_legacy_before(self):
        """撤回步 3（写回 LEGACY）before 硬退：现场为 UNIFIED + SCOPE_A。"""
        self._crash_rollback_and_verify(
            func="atomic_write",
            match=self.path(LEGACY),
            when="before",
            undo_step=3,
            crash_tokens={UNIFIED: (U, RT_U)},
            crash_aux={SCOPE: SCOPE_A},
            crash_access={UNIFIED: "ok+r"},
            recovery_outcome="uncommitted_mutated",
        )

    def test_crash_rollback_write_legacy_after(self):
        """撤回步 3（写回 LEGACY）after 硬退：现场为 LEGACY + UNIFIED + SCOPE_A（半截态）。"""
        self._crash_rollback_and_verify(
            func="atomic_write",
            match=self.path(LEGACY),
            when="after",
            undo_step=3,
            crash_tokens={LEGACY: (A, RT_A), UNIFIED: (U, RT_U)},
            crash_aux={SCOPE: SCOPE_A},
            crash_access={LEGACY: "ok+r+r", UNIFIED: "ok+r"},
            recovery_outcome="uncommitted_mutated",
        )

    def test_crash_rollback_unlink_unified_before(self):
        """撤回步 4（删 UNIFIED）before 硬退：现场为 LEGACY + UNIFIED + SCOPE_A。"""
        self._crash_rollback_and_verify(
            func="os.unlink",
            match=self.path(UNIFIED),
            when="before",
            undo_step=4,
            crash_tokens={LEGACY: (A, RT_A), UNIFIED: (U, RT_U)},
            crash_aux={SCOPE: SCOPE_A},
            crash_access={LEGACY: "ok+r+r", UNIFIED: "ok+r"},
            recovery_outcome="uncommitted_mutated",
        )

    def test_crash_rollback_unlink_unified_after(self):
        """撤回步 4（删 UNIFIED）after 硬退：现场已回到完整 A（LEGACY + SCOPE_A），但 journal 仍在。"""
        self._crash_rollback_and_verify(
            func="os.unlink",
            match=self.path(UNIFIED),
            when="after",
            undo_step=4,
            crash_tokens={LEGACY: (A, RT_A)},
            crash_aux={SCOPE: SCOPE_A},
            crash_access={LEGACY: "ok+r+r"},
            recovery_outcome="uncommitted_unchanged",
        )

    def test_crash_rollback_clear_journal_before(self):
        """撤回核对通过、clear_journal 之前硬退：现场已回到完整 A，journal 仍在，下次清记录。"""
        self._crash_rollback_and_verify(
            func="clear_journal",
            nth=1,
            when="before",
            undo_step=4,
            crash_tokens={LEGACY: (A, RT_A)},
            crash_aux={SCOPE: SCOPE_A},
            crash_access={LEGACY: "ok+r+r"},
            recovery_outcome="uncommitted_unchanged",
        )

    def test_crash_rollback_unlink_journal_before(self):
        """撤回的最后一步（删切换记录的 unlink）之前硬退：现场已是完整 A，记录还在，下次只清记录。"""
        self._crash_rollback_and_verify(
            func="os.unlink",
            match=self.journal_path,
            nth=1,
            when="before",
            undo_step=4,
            crash_tokens={LEGACY: (A, RT_A)},
            crash_aux={SCOPE: SCOPE_A},
            crash_access={LEGACY: "ok+r+r"},
            recovery_outcome="uncommitted_unchanged",
        )

    def test_crash_rollback_unlink_journal_after(self):
        """撤回的最后一步（删切换记录的 unlink）之后硬退：撤回已彻底做完，只是「U 被拒」这个结果还没来得及记。
        现场是完整 A、没有记录、池里没有切换时间和编号、U 没被标失效；下次运行没什么可提示的。"""
        self._crash_rollback_and_verify(
            func="os.unlink",
            match=self.journal_path,
            nth=1,
            when="after",
            crash_tokens={LEGACY: (A, RT_A)},
            crash_aux={SCOPE: SCOPE_A},
            crash_access={LEGACY: "ok+r+r"},
            recovery_outcome="no_journal",
            journal_present=False,
        )

    def test_crash_rollback_save_rejected_result_before(self):
        """撤回做完、要把「U 被拒」记进池（第 2 次 save_pool）之前硬退：和上一条一样，结果没记上，别的都干净。"""
        self._crash_rollback_and_verify(
            func="save_pool",
            nth=2,
            when="before",
            crash_tokens={LEGACY: (A, RT_A)},
            crash_aux={SCOPE: SCOPE_A},
            crash_access={LEGACY: "ok+r+r"},
            recovery_outcome="no_journal",
            journal_present=False,
        )

    # （当初标过 expectedFailurePLAN 四：目前认证失败也被计入 live_rejects。：代码改对之后去掉了，现在是回归测试。）
    def test_auth_rejection_after_save_does_not_start_cooldown(self):
        """认证失败由 broken 处理，不算一次非认证拒绝（PLAN 四）。"""
        self.crash_use_target(U, func="os.replace", nth=2, match=self.pool_path, when="after")
        self.assertEqual(self.live_call_counts(), (1, 1))
        self.assert_complete_a(access="ok+r+r")
        self.assertFalse(self.journal_exists())
        pool = self.assert_pool_commit_state(committed=False, u_untouched=False, broken_emails=(U,))
        u = pool["accounts"][1]
        self.assertEqual(u["last_kind"], "auth")
        self.assertEqual(u["files"], self.initial_u_record["files"])
        self.assertEqual((u.get("live_rejects", 0), u.get("live_rejected_at")), (0, None))

    def test_crash_rollback_save_rejected_result_after(self):
        """「U 被拒」已经记进池之后硬退：这次存池记的是失败，不是提交 ——
        池里 U 标了登录失效、带着原因，但**没有** last_switch_at / last_txn，U 的登录文件一个字没变；
        现场是完整 A、没有记录。下次 list 照旧显示 A 在用、U 失效，没有恢复提示。"""
        self.crash_use_target(U, func="save_pool", nth=2, when="after")

        def check_pool() -> dict:
            pool = self.assert_pool_commit_state(
                committed=False,
                u_untouched=False,
                broken_emails=(U,),
            )
            u_rec = pool["accounts"][1]
            self.assertEqual(u_rec["files"], self.initial_u_record["files"], "被拒的目标：池里的登录文件不许动")
            self.assertIs(u_rec.get("check_ok"), False)
            self.assertEqual(u_rec.get("last_kind"), "auth")
            self.assertTrue(u_rec.get("last_error"), "应记下被拒的原因")
            self.assertNotEqual(u_rec.get("checked_at"), None)
            return pool

        self.assert_complete_a(access="ok+r+r")
        self.assertFalse(self.journal_exists(), "撤回做完，切换记录应已清掉")
        check_pool()
        live_calls = [c["args"][:2] for c in self.agy_calls() if c.get("home") == self.home]
        self.assertEqual(live_calls, [["usage", "--json"], ["login", "--status"]])

        self.recover_via_list_json_and_assert(
            expected_live="A",
            outcome="no_journal",
            committed=False,
            expected_live_access="ok+r+r+r",
            a_access="ok+r+r+r",
            broken_emails=(U,),
        )
        check_pool()


# ======================================================================== 第五部分：池里已经记着上一次切换


class HardCrashAfterEarlierSwitchTest(CrashTestBase):
    """池里已经记着上一次做完的切换（last_txn / last_switch_at）时，再切一次（U → A）被硬退出。

    规矩（PLAN 一「提交了没有，以磁盘上的账号池为准」）：池里的 last_txn **等于这一次切换记录的 id** 才算提交。
    上一次留下的编号不能让这一次没提交的切换蒙混过关：没提交照样撤回，池里的编号和时间原封不动还是上一次的；
    提交了的，编号换成这一次的。
    （前面几部分都从「池里没有 last_txn」出发，把判断改成「池里有 last_txn 就算提交」、或者把编号写死，都看不出来。）
    """

    def setUp(self):
        super().setUp()
        self.setup_a_and_u()
        self.run_swap("use", U)  # 第一次切换 A → U，完整做完、提交
        self.assert_complete_u(access="ok+r+r")
        self.assertFalse(self.journal_exists())
        pool = self.assert_pool_commit_state(committed=True, a_access="ok+r+r", u_access="ok+r+r")
        self.prior = (pool["last_txn"], pool["last_switch_at"])
        # 第二次切换的目标 A：切换前在池里的整条记录
        self.a_record_before = json.loads(json.dumps(pool["accounts"][0]))
        self.clear_calls()

    def assert_second_journal(self, *, step: int = 4, verifying: bool = False) -> dict:
        j = self.assert_journal_valid(
            step=step,
            verifying=verifying,
            target_email=A,
            before_tokens={UNIFIED: (U, RT_U)},
            before_aux={SESSION: SESSION_U},
            target_tokens={LEGACY: (A, RT_A)},
            target_aux={SCOPE: SCOPE_A},
            before_access={UNIFIED: "ok+r+r+r"},
            target_access={LEGACY: "ok+r+r"},
        )
        self.assertNotEqual(j["id"], self.prior[0], "每一次切换都得有自己的编号，不能和上一次的一样")
        return j

    def assert_second_pool(self, *, committed: bool, expected_txn_id: str | None = None) -> dict:
        pool = self.assert_pool_records(
            specs=[
                (A, {LEGACY: (A, RT_A)}, {SCOPE: SCOPE_A}, None),
                (U, {UNIFIED: (U, RT_U)}, {SESSION: SESSION_U}, None),
            ],
            committed=committed,
            expected_txn_id=expected_txn_id,
            prior_commit=self.prior,
        )
        a_rec = pool["accounts"][0]
        if committed:
            self.assert_record_verified(a_rec, label="第二次切换已提交的目标 A")
        else:
            self.assert_pending_target(a_rec, self.a_record_before)
        return pool

    def _crash_uncommitted_and_recover(
        self,
        *,
        func: str,
        when: str,
        nth: int = 1,
        match: str | None = None,
        crash_tokens: dict[str, tuple[str, str]],
        crash_aux: dict[str, str],
        crash_access: dict[str, str],
        step: int,
        crash_calls: tuple[int, int],
        verifying: bool = False,
        outcome: str,
    ) -> None:
        self.crash_use_target(A, func=func, nth=nth, when=when, match=match)
        # 当次硬退后：现场、记录、池（编号和时间还是上一次的）
        self.assert_live_state(tokens=crash_tokens, aux=crash_aux, token_access=crash_access)
        self.assertEqual(self.live_call_counts(), crash_calls)
        self.assert_second_journal(step=step, verifying=verifying)
        self.assert_second_pool(committed=False)

        # 下一次 list：不算数，撤回到完整的 U；池里的编号和时间仍是上一次的
        self.assert_list_json_output(expected_emails=[A, U], expected_active=U, outcome=outcome)
        self.assert_complete_u(access="ok+r+r+r+r")
        self.assert_second_pool(committed=False)

    def test_crash_second_switch_write_journal_after(self):
        """刚写下第二次切换的记录、现场还没动就硬退：下次说「不算数、登录没有变」，不能因为池里有旧编号就当成做完了。"""
        self._crash_uncommitted_and_recover(
            func="write_journal",
            when="after",
            crash_tokens={UNIFIED: (U, RT_U)},
            crash_aux={SESSION: SESSION_U},
            crash_access={UNIFIED: "ok+r+r+r"},
            step=0,
            crash_calls=(1, 0),
            outcome="uncommitted_unchanged",
        )

    def test_crash_second_switch_unlink_unified_after(self):
        """第二次切换拿走 U 的令牌之后硬退（现场是 A 的令牌 + U 的 session）：下次撤回到完整的 U。"""
        self._crash_uncommitted_and_recover(
            func="os.unlink",
            when="after",
            match=self.path(UNIFIED),
            crash_tokens={LEGACY: (A, RT_A)},
            crash_aux={SESSION: SESSION_U},
            crash_access={LEGACY: "ok+r+r"},
            step=2,
            crash_calls=(1, 0),
            outcome="uncommitted_mutated",
        )

    def test_crash_second_switch_save_pool_commit_before(self):
        """第二次切换验证完 A、正要记账时硬退：现场是完整的 A，但池里的编号还是上一次的 -> 没提交，撤回到 U。"""
        self._crash_uncommitted_and_recover(
            func="save_pool",
            when="before",
            nth=2,
            crash_tokens={LEGACY: (A, RT_A)},
            crash_aux={SCOPE: SCOPE_A},
            crash_access={LEGACY: "ok+r+r+r"},
            step=4,
            crash_calls=(2, 1),
            verifying=True,
            outcome="uncommitted_mutated",
        )

    def test_crash_second_switch_replace_pool_commit_before(self):
        """第二次切换存池的 os.replace 之前硬退：带新编号的池只在临时文件里，磁盘上的池还是上一次的编号 -> 没提交。"""
        self._crash_uncommitted_and_recover(
            func="os.replace",
            when="before",
            nth=2,
            match=self.pool_path,
            crash_tokens={LEGACY: (A, RT_A)},
            crash_aux={SCOPE: SCOPE_A},
            crash_access={LEGACY: "ok+r+r+r"},
            step=4,
            crash_calls=(2, 1),
            verifying=True,
            outcome="uncommitted_mutated",
        )

    def test_crash_second_switch_replace_pool_commit_after(self):
        """第二次切换存池的 os.replace 之后硬退：池里的编号换成了这一次的 -> 提交了，下次只清记录、说「已经做完」。"""
        self.crash_use_target(A, func="os.replace", nth=2, when="after", match=self.pool_path)
        live = self.assert_live_state(
            tokens={LEGACY: (A, RT_A)},
            aux={SCOPE: SCOPE_A},
            token_access={LEGACY: "ok+r+r+r"},
        )
        self.assertEqual(self.live_call_counts(), (2, 1))
        j = self.assert_second_journal(verifying=True)
        pool = self.assert_second_pool(committed=True, expected_txn_id=j["id"])
        self.assertEqual(pool["accounts"][0]["files"], live, "提交时收进池的必须就是验证过的现场这一份")

        self.assert_list_json_output(expected_emails=[A, U], expected_active=A, outcome="committed_with_journal")
        self.assert_complete_a(access="ok+r+r+r+r")
        self.assert_second_pool(committed=True, expected_txn_id=j["id"])


# ======================================================================== 第六部分：下一次运行在撤回途中又被硬退出


class HardCrashDuringRecoveryTest(CrashTestBase):
    """连着两次硬退出：第一次留下没提交的切换；下一次运行（list --json）处理它的途中自己又被硬退出；
    第三次运行接着做完。

    规矩（PLAN 一「撤回」）：逐个文件撤完、整体核对一遍，对得上才清记录。所以第二次硬退出之后，
    只要还没撤完，切换记录就必须还在、而且除了追加 undone 以外不变 —— 记录要是先清了，半截的现场就再也没人知道该怎么撤。
    处理完之前也不许拿半截的现场去调 agy。
    （第四部分的硬退出都发生在「切换那次运行自己撤回」的途中；这里是「下一次运行替它撤回」的途中。）
    """

    def setUp(self):
        super().setUp()
        self.setup_a_and_u()

    def _first_crash_uncommitted(self) -> bytes:
        """第一次硬退：目标 U 已整组放进现场、还没验证（没提交）。返回当时切换记录的原始字节。"""
        self.crash_use_target(U, func="login_status", nth=1, when="before")
        self.assert_after_crash_a_to_u(
            tokens={UNIFIED: (U, RT_U)},
            aux={SESSION: SESSION_U},
            committed=False,
            journal_present=True,
            token_access={UNIFIED: "ok+r"},
            a_access="ok+r+r",
            u_access="ok+r",
            journal_before_access="ok+r+r",
            journal_target_access="ok+r",
            expect_auto_recheck=True,
            verifying=True,
        )
        self.assertEqual(self.live_call_counts(), (1, 0))
        self.clear_calls()
        return self.journal_bytes()

    def _crash_list_then_finish(
        self,
        *,
        func: str,
        when: str,
        nth: int = 1,
        match: str | None = None,
        crash_tokens: dict[str, tuple[str, str]],
        crash_aux: dict[str, str],
        crash_access: dict[str, str],
        journal_present: bool = True,
        undo_step: int = 0,
        final_outcome: str,
    ) -> None:
        journal_before = self._first_crash_uncommitted()

        # 第二次硬退：下一次运行（list --json）撤回到一半
        proc = self.crash_cmd(["list", "--json"], func=func, nth=nth, when=when, match=match)
        self.assertEqual(proc.stdout.strip(), "", "被硬退出的 list 不应该已经输出了结果")
        self.assert_after_crash_a_to_u(
            tokens=crash_tokens,
            aux=crash_aux,
            committed=False,
            journal_present=journal_present,
            undone=UNDO_A_TO_U[:undo_step],
            token_access=crash_access,
            a_access="ok+r+r",
            u_access="ok+r",
            journal_before_access="ok+r+r" if journal_present else None,
            journal_target_access="ok+r" if journal_present else None,
            forbid_error_fields=True,
            expect_auto_recheck=True,
            verifying=journal_present,
        )
        if journal_present:
            if undo_step:
                expected = json.loads(journal_before)
                expected["undone"] = list(UNDO_A_TO_U[:undo_step])
                self.assertEqual(self.read_journal(), expected, "撤回只许追加 undone，不得换编号或改快照")
            else:
                self.assertEqual(self.journal_bytes(), journal_before, "撤回还没开始，记录应原样留着")
        self.assertEqual(self.agy_calls(), [], "切换记录处理完之前，不许拿半截的现场去调 agy")

        # 第三次运行：接着做完
        self.recover_via_list_json_and_assert(
            expected_live="A",
            outcome=final_outcome,
            committed=False,
            expected_live_access="ok+r+r+r",
            a_access="ok+r+r+r",
            u_access="ok+r",
            forbid_error_fields=True,
            expect_auto_recheck=True,
        )
        list_calls = [c["args"][:2] for c in self.agy_calls() if c.get("home") == self.home]
        self.assertEqual(list_calls, [["usage", "--json"]], msg=f"第三次运行应只对恢复后的 A 查一次 usage：{list_calls}")

    def test_recovery_run_crash_before_rollback(self):
        """下一次运行读完记录、正要撤回时硬退：现场和记录都还没动。"""
        self._crash_list_then_finish(
            func="_rollback",
            when="before",
            crash_tokens={UNIFIED: (U, RT_U)},
            crash_aux={SESSION: SESSION_U},
            crash_access={UNIFIED: "ok+r"},
            final_outcome="uncommitted_mutated",
        )

    def test_recovery_run_crash_after_unlink_session(self):
        """撤回第 1 步（拿走 U 的 session）之后硬退：现场只剩 U 的令牌，记录必须还在。"""
        self._crash_list_then_finish(
            func="os.unlink",
            when="after",
            match=self.path(SESSION),
            undo_step=1,
            crash_tokens={UNIFIED: (U, RT_U)},
            crash_aux={},
            crash_access={UNIFIED: "ok+r"},
            final_outcome="uncommitted_mutated",
        )

    def test_recovery_run_crash_after_write_scope(self):
        """撤回第 2 步（放回 A 的 scope）之后硬退：现场是 U 的令牌 + A 的 scope，记录必须还在。"""
        self._crash_list_then_finish(
            func="atomic_write",
            when="after",
            match=self.path(SCOPE),
            undo_step=2,
            crash_tokens={UNIFIED: (U, RT_U)},
            crash_aux={SCOPE: SCOPE_A},
            crash_access={UNIFIED: "ok+r"},
            final_outcome="uncommitted_mutated",
        )

    def test_recovery_run_crash_after_write_legacy(self):
        """撤回第 3 步（放回 A 的令牌）之后硬退：两边令牌都在的半截状态，记录必须还在。"""
        self._crash_list_then_finish(
            func="atomic_write",
            when="after",
            match=self.path(LEGACY),
            undo_step=3,
            crash_tokens={LEGACY: (A, RT_A), UNIFIED: (U, RT_U)},
            crash_aux={SCOPE: SCOPE_A},
            crash_access={LEGACY: "ok+r+r", UNIFIED: "ok+r"},
            final_outcome="uncommitted_mutated",
        )

    def test_recovery_run_crash_after_unlink_unified(self):
        """撤回第 4 步（拿走 U 的令牌）之后硬退：现场已是完整 A，但还没整体核对、没清记录 -> 记录必须还在。"""
        self._crash_list_then_finish(
            func="os.unlink",
            when="after",
            match=self.path(UNIFIED),
            undo_step=4,
            crash_tokens={LEGACY: (A, RT_A)},
            crash_aux={SCOPE: SCOPE_A},
            crash_access={LEGACY: "ok+r+r"},
            final_outcome="uncommitted_unchanged",
        )

    def test_recovery_run_crash_before_unlink_journal(self):
        """撤回核对通过、删记录的 unlink 之前硬退：现场是完整 A，记录还在，第三次运行只清记录。"""
        self._crash_list_then_finish(
            func="os.unlink",
            when="before",
            match=self.journal_path,
            undo_step=4,
            crash_tokens={LEGACY: (A, RT_A)},
            crash_aux={SCOPE: SCOPE_A},
            crash_access={LEGACY: "ok+r+r"},
            final_outcome="uncommitted_unchanged",
        )

    def test_recovery_run_crash_after_unlink_journal(self):
        """删记录的 unlink 之后硬退：撤回已彻底做完（现场完整 A、没有记录），第三次运行没什么可提示的。"""
        self._crash_list_then_finish(
            func="os.unlink",
            when="after",
            match=self.journal_path,
            crash_tokens={LEGACY: (A, RT_A)},
            crash_aux={SCOPE: SCOPE_A},
            crash_access={LEGACY: "ok+r+r"},
            journal_present=False,
            final_outcome="no_journal",
        )

    def test_recovery_run_crash_while_clearing_committed_journal(self):
        """已提交的切换：第一次硬退在清记录之前；下一次运行认出「已提交」、正要清记录时又硬退。
        两次之后现场都还是完整的 U、池里的编号和时间没变、记录原样还在；第三次运行清掉记录并说「已经做完」。"""
        self.crash_use_target(U, func="clear_journal", nth=1, when="before")
        self.assertEqual(self.live_call_counts(), (2, 1))
        _live, pool, j = self.assert_after_crash_a_to_u(
            tokens={UNIFIED: (U, RT_U)},
            aux={SESSION: SESSION_U},
            committed=True,
            journal_present=True,
            token_access={UNIFIED: "ok+r+r"},
            a_access="ok+r+r",
            u_access="ok+r+r",
            verifying=True,
        )
        journal_before, pool_before = self.journal_bytes(), self.pool_bytes()
        self.clear_calls()

        proc = self.crash_cmd(["list", "--json"], func="os.unlink", nth=1, when="before", match=self.journal_path)
        self.assertEqual(proc.stdout.strip(), "", "被硬退出的 list 不应该已经输出了结果")
        self.assert_after_crash_a_to_u(
            tokens={UNIFIED: (U, RT_U)},
            aux={SESSION: SESSION_U},
            committed=True,
            journal_present=True,
            token_access={UNIFIED: "ok+r+r"},
            a_access="ok+r+r",
            u_access="ok+r+r",
            verifying=True,
        )
        self.assertEqual(self.journal_bytes(), journal_before, "记录还没清掉就得原样留着")
        self.assertEqual(self.pool_bytes(), pool_before, "已提交的切换只差清记录：池一个字节都不该动")
        self.assertEqual(self.agy_calls(), [], "切换记录处理完之前不许调 agy")

        self.recover_via_list_json_and_assert(
            expected_live="U",
            outcome="committed_with_journal",
            committed=True,
            expected_txn_id=j["id"],
            expected_live_access="ok+r+r+r",
            a_access="ok+r+r",
            u_access="ok+r+r+r",
        )
        self.assertEqual(self.read_pool()["last_switch_at"], pool["last_switch_at"])


# ======================================================================== 第七部分：目标登录期间 agy 自己改了附属文件，随后硬退出


class HardCrashUnsureAuxTest(CrashTestBase):
    """验证目标 U 的时候，agy（以 U 的身份）自己改写了附属文件（这里是 scope），随后在提交前硬退出。

    规矩（PLAN 一「逐个文件撤」）：附属文件等于切换前的内容 -> 不管；等于我们放进去的目标内容、或等于
    「本进程验证期间核对过的现场」-> 改回切换前的；**两样都不是 -> 分不清归谁，整个不动，stuck**。
    进程被硬退出以后，「本进程见过的现场」跟着没了，所以下一次运行只能认「分不清」：
    不撤、不清记录、不记账，退出码非 0 并指路 `agyswap recover`；之后每次运行都停在这里，直到人来了结
    （Unrecovered：没了结，切换记录留着）。人用 `agyswap recover --restore` 才回到切换前的完整登录。
    """

    AGY_SCOPE = "u-scope-written-by-agy-during-verify"

    def setUp(self):
        super().setUp()
        self.setup_a_and_u()
        self.set_behavior({"per_email": {U: {"write_scope_on_usage": self.AGY_SCOPE}}})

    def test_crash_after_agy_rewrote_scope_is_left_for_human(self):
        self.crash_use_target(U, func="save_pool", nth=2, when="before")
        crash_live, _pool, j = self.assert_after_crash_a_to_u(
            tokens={UNIFIED: (U, RT_U)},
            aux={SESSION: SESSION_U, SCOPE: self.AGY_SCOPE},
            committed=False,
            journal_present=True,
            token_access={UNIFIED: "ok+r+r"},
            a_access="ok+r+r",
            u_access="ok+r",
            journal_before_access="ok+r+r",
            journal_target_access="ok+r",
            expect_auto_recheck=True,
            verifying=True,
            verified_aux={SESSION: SESSION_U, SCOPE: self.AGY_SCOPE},
        )
        self.assertEqual(self.live_call_counts(), (2, 1))
        self.assertEqual(PUT_A_TO_U[j["step"] - 1], SCOPE)
        self.assertEqual(j["before"][SCOPE], SCOPE_A)
        self.assertNotIn(SCOPE, j["target_files"])
        self.assertNotEqual(crash_live[SCOPE], SCOPE_A)
        journal_before, pool_before = self.journal_bytes(), self.pool_bytes()
        self.clear_calls()

        # 下一次、再下一次运行：都停在这里，什么都不动
        for round_no in (1, 2):
            r = self.run_swap("list", "--json", ok=False)
            where = f"第 {round_no} 次 list：stdout={r.stdout}\nstderr={r.stderr}"
            self.assertEqual(r.returncode, 1, msg=where)
            self.assertEqual(r.stdout.strip(), "", msg=f"没了结就不该输出账号列表。{where}")
            self.assertNotIn("Traceback", r.stderr, msg=where)
            self.assertIn("不算数", r.stderr, msg=where)
            self.assertIn("agyswap recover", r.stderr, msg=where)
            self.assertIn(SCOPE, r.stderr, msg=where)
            self.assertIn("分不清", r.stderr, msg=where)
            self.assertNotIn("已恢复", r.stderr, msg=where)
            self.assertNotIn("已经做完", r.stderr, msg=where)
            self.assertEqual(self.live_files(), crash_live, msg=f"分不清归谁：现场一个字节都不许动。{where}")
            if round_no == 1:
                disk = self.read_journal()
                self.assertEqual(disk.pop("hold")["files"], {SCOPE: hashlib.sha256(self.AGY_SCOPE.encode()).hexdigest()})
                self.assertEqual(disk, json.loads(journal_before))
                journal_before = self.journal_bytes()
            self.assertEqual(self.journal_bytes(), journal_before, msg=f"切换记录必须原样留着。{where}")
            self.assertEqual(self.pool_bytes(), pool_before, msg=f"没了结：账号池一个字节都不许动。{where}")
            self.assertEqual(self.agy_calls(), [], msg=f"没了结之前不许调 agy。{where}")

        r = self.run_swap("recover", ok=False)
        self.assertEqual(r.returncode, 1)
        self.assertIn(SCOPE, r.stdout)
        self.assertIn("分不清", r.stdout)
        self.assertEqual(self.live_files(), crash_live)
        self.assertEqual(self.journal_bytes(), journal_before)
        self.assertEqual(self.pool_bytes(), pool_before)
        self.assertEqual(self.agy_calls(), [])

        # 人来了结：恢复成切换前的完整登录；agy 写的那份现场另存了一份，没丢
        r = self.run_swap("recover", "--restore")
        self.assertFalse(self.journal_exists(), f"recover --restore 之后记录应已清掉：{r.stdout}{r.stderr}")
        self.assert_complete_a(access="ok+r+r")
        self.assert_pool_commit_state(committed=False, a_access="ok+r+r", u_access="ok+r", expect_auto_recheck=True)
        kept = []
        for name in sorted(os.listdir(self.data_dir)):
            if name in ("accounts.json", ".lock", "gate.lock", "auto.lock"):
                continue
            try:
                with open(os.path.join(self.data_dir, name), encoding="utf-8") as f:
                    kept.append(json.load(f).get("files"))
            except (ValueError, OSError, AttributeError):
                continue
        self.assertIn(crash_live, kept, "恢复前的现场（含 agy 写的那份 scope）应该另存了一份")

        self.recover_via_list_json_and_assert(
            expected_live="A", outcome="no_journal", committed=False, expect_auto_recheck=True,
        )


# ======================================================================== 第八部分：切换前没登录


class HardCrashFromNoLoginTest(CrashTestBase):
    """切换前 agy 没登录（现场只有一个孤零零的 scope，没有令牌文件）时 `use U` 被硬退出。

    规矩（PLAN 一「切换记录」）：切换前可以是没登录 —— 这是合法的起点，记录里写 before_state = "none"。
    没提交就撤回到切换前：令牌文件一个不剩（「切换前没有而现在放着目标的 -> 拿走」），
    那个 scope 逐字节还是原来的；提交了就算数。
    （前面几部分切换前都是一个认得出的登录；记录校验要是只认 before_state == "ok"，那些用例看不出来。）
    """

    STRAY_SCOPE = "stray-scope-left-by-someone"

    def setUp(self):
        super().setUp()
        self.import_account_from_dir(
            "import-u",
            {
                UNIFIED: json.dumps(make_cred(U, access="ok", unified=True, rt=RT_U)),
                SESSION: SESSION_U,
            },
        )
        self.put(SCOPE, self.STRAY_SCOPE)
        self.assert_live_state(tokens={}, aux={SCOPE: self.STRAY_SCOPE})
        self.assertFalse(self.journal_exists())
        pool = self.assert_only_u_pool(committed=False)
        self.initial_u_record = json.loads(json.dumps(pool["accounts"][0]))
        self.clear_calls()

    def assert_only_u_pool(self, *, committed: bool, expected_txn_id: str | None = None) -> dict:
        pool = self.assert_pool_records(
            specs=[(U, {UNIFIED: (U, RT_U)}, {SESSION: SESSION_U}, None)],
            committed=committed,
            expected_txn_id=expected_txn_id,
        )
        u_rec = pool["accounts"][0]
        self.assertNotIn(SCOPE, u_rec["files"], "U 的记录不能把切换前现场那个 scope 收进来")
        if committed:
            self.assert_record_verified(u_rec, label="已提交的目标 U")
        elif hasattr(self, "initial_u_record"):
            self.assert_pending_target(u_rec, self.initial_u_record)
        return pool

    def assert_journal_from_none(self, *, step: int = 3, verifying: bool = False) -> dict:
        j = self.assert_journal_valid(
            step=step,
            verifying=verifying,
            target_email=U,
            before_state="none",
            before_tokens={},
            before_aux={SCOPE: self.STRAY_SCOPE},
            target_tokens={UNIFIED: (U, RT_U)},
            target_aux={SESSION: SESSION_U},
            target_access={UNIFIED: "ok+r"},
        )
        return j

    def _list_after_uncommitted(self) -> None:
        """下一次 list：撤回到「没登录 + 原来那个 scope」，说「不算数」；没有当前号，所以不查额度、池一个字节不变。"""
        pool_before = self.pool_bytes()
        self.clear_calls()
        r = self.run_swap("list", "--json")
        data = json.loads(r.stdout)
        self.assertFalse(self.journal_exists(), "list 之后切换记录应已清掉")
        self.assert_live_state(tokens={}, aux={SCOPE: self.STRAY_SCOPE})
        self.assertEqual(data.get("state"), "none", msg=f"撤回后应是没登录：{data}")
        self.assertIsNone(data.get("active"), msg=f"{data}")
        self.assertIsNone(data.get("live_email"), msg=f"{data}")
        self.assertEqual([a["email"] for a in data["accounts"]], [U])
        self.assertFalse(data["accounts"][0]["active"])
        self.assertFalse(data["accounts"][0]["broken"])
        warnings = data.get("warnings")
        joined = "\n".join(warnings)
        self.assertEqual(sum("不算数" in w for w in warnings), 1, msg=f"应有且只有一条「不算数」的恢复提示：{warnings!r}")
        self.assertIn("已恢复", joined, msg=f"现场动过又撤回了，应说已恢复：{warnings!r}")
        self.assertNotIn("已经做完", joined, msg=f"没提交不能说已经做完：{warnings!r}")
        self.assertNotIn(A, joined)
        self.assertEqual(self.pool_bytes(), pool_before, "没有当前号可查：账号池一个字节都不该变")
        self.assert_only_u_pool(committed=False)
        self.assertEqual(self.agy_calls(), [], "没登录就没什么可查的，不该调 agy")

    def test_crash_from_none_atomic_write_unified_after(self):
        """刚放进 U 的令牌就硬退：现场是 U 的令牌 + 原来那个 scope。"""
        self.crash_use_target(U, func="atomic_write", nth=1, when="after", match=self.path(UNIFIED))
        self.assert_live_state(
            tokens={UNIFIED: (U, RT_U)},
            aux={SCOPE: self.STRAY_SCOPE},
            token_access={UNIFIED: "ok+r"},
        )
        self.assertEqual(self.live_call_counts(), (0, 0))
        self.assert_journal_from_none(step=1)
        self.assert_only_u_pool(committed=False)

        self._list_after_uncommitted()

    def test_crash_from_none_save_pool_commit_before(self):
        """U 整组放好、验证完、正要记账时硬退（没有原号也要先预写重查记号，第 2 次 save_pool 才是提交）。"""
        self.crash_use_target(U, func="save_pool", nth=2, when="before")
        self.assert_live_state(
            tokens={UNIFIED: (U, RT_U)},
            aux={SESSION: SESSION_U},
            token_access={UNIFIED: "ok+r+r"},
        )
        self.assertEqual(self.live_call_counts(), (1, 1))
        self.assert_journal_from_none(verifying=True)
        self.assert_only_u_pool(committed=False)

        self._list_after_uncommitted()

    def test_crash_from_none_replace_pool_commit_after(self):
        """存池的 os.replace 之后硬退：提交了就算数 —— 现场是完整的 U（原来那个 scope 已按目标的样子拿走），
        下次只清记录、说「已经做完」。"""
        self.crash_use_target(U, func="os.replace", nth=2, when="after", match=self.pool_path)
        live = self.assert_live_state(
            tokens={UNIFIED: (U, RT_U)},
            aux={SESSION: SESSION_U},
            token_access={UNIFIED: "ok+r+r"},
        )
        self.assertEqual(self.live_call_counts(), (1, 1))
        j = self.assert_journal_from_none(verifying=True)
        pool = self.assert_only_u_pool(committed=True, expected_txn_id=j["id"])
        self.assertEqual(pool["accounts"][0]["files"], live, "提交时收进池的必须就是验证过的现场这一份")

        self.assert_list_json_output(expected_emails=[U], expected_active=U, outcome="committed_with_journal")
        self.assert_live_state(
            tokens={UNIFIED: (U, RT_U)},
            aux={SESSION: SESSION_U},
            token_access={UNIFIED: "ok+r+r+r"},
        )
        self.assert_only_u_pool(committed=True, expected_txn_id=j["id"])


# ======================================================================== 第九部分：自动切换的目标被拒、撤回之前硬退出


class HardCrashAutoRejectedTargetTest(CrashTestBase):
    """`agyswap auto --once`：当前号 A 用完了，池里缓存说 U 还是满的，换过去一查实际是 0 —— 目标被拒；
    正要撤回时进程被硬退出，现场留着已经判了不合格的 U。

    规矩（PLAN 一、四，第三轮丙3）：没提交就不算数。下一轮自动切换先把 U 撤掉回到 A，不能就这么留在被拒的目标上；
    先隔离重查 U，把真实额度和验证过的隔离副本记进池（不计现场拒绝、不带切换时间和编号）；**再下一轮**就不该再去试它。
    （「下一轮不会再选它」必须真的再跑一轮才算数，所以这里连跑三轮。）
    """

    def setUp(self):
        super().setUp()
        self.setup_a_and_u()
        # 入池时查到的 U 是满的（留在池里的缓存）；之后两个号的实际额度都是 0
        self.set_quota(**{A: {"gemini-5h": 0.0}, U: {"gemini-5h": 0.0}})

    def _live_calls(self) -> list[list[str]]:
        return [c["args"][:2] for c in self.agy_calls() if c.get("home") == self.home]

    def signal_auto(self, func, when, *, path=None, nth=1):
        # 命中时由运行 auto 的那个子进程给自己发 SIGTERM，不靠时间猜窗口。
        r = run_and_exit_at(["auto", "--once"], self.env, func, nth=nth, when=when,
                            match_path=path, sigterm=True, agyswap_path=AGYSWAP)
        self.assertEqual(r.returncode, 0, r.stdout + r.stderr)
        self.assertNotIn("Traceback", r.stderr)
        self.assertNotIn("已切换到", r.stdout)
        self.assert_pool_commit_state(committed=False, a_access="ok+r+r+r", u_access="ok+r",
                                      expect_auto_recheck=True)
        return r.stdout

    def test_sigterm_just_after_initial_journal(self):
        out = self.signal_auto("write_journal", "after")
        self.assertIn("切换被打断", out)
        self.assertIn("登录没有变", out)
        self.assertEqual(self._live_calls(), [["usage", "--json"]] * 2)
        self.assertFalse(self.journal_exists())
        self.assert_complete_a(access="ok+r+r+r")

    def test_sigterm_during_rejected_rollback(self):
        out = self.signal_auto("_run_ops", "before", path=self.path(SCOPE), nth=2)
        self.assertIn("撤回又被打断", out)
        self.assertIn(self.journal_path, out)
        self.assertEqual(self._live_calls(), [["usage", "--json"]] * 2 + [["login", "--status"], ["usage", "--json"]])
        j = self.assert_journal_valid_for_a_to_u(
            step=4, undone=(SESSION, SCOPE), verifying=True, before_access="ok+r+r+r", target_access="ok+r",
        )
        self.assert_live_state(tokens={UNIFIED: (U, RT_U)}, aux={}, token_access={UNIFIED: "ok+r+r"})
        self.clear_calls()
        pool = self.pool_bytes()
        self.run_swap("recover")
        self.assertEqual(self.live_files(), j["before"])
        self.assertEqual(self.pool_bytes(), pool)
        self.assertFalse(self.journal_exists())
        self.assertEqual(self.agy_calls(), [])

    def test_sigterm_before_saving_rejection(self):
        # 自动轮次三次替换池文件：原号查询、原号复查、被拒结果。
        out = self.signal_auto("os.replace", "before", path=self.pool_path, nth=3)
        self.assertIn("正要把这次的结果记进账号池时被打断", out)
        self.assertEqual(self._live_calls(), [["usage", "--json"]] * 2 + [["login", "--status"], ["usage", "--json"]])
        self.assertFalse(self.journal_exists())
        self.assert_complete_a(access="ok+r+r+r")

    def test_crash_before_rollback_of_rejected_target_then_two_more_rounds(self):
        # 第 1 轮：查 A（0）-> 复查 A（0）-> 放入 U -> login --status 通过 -> usage 查到 0 -> 被拒 -> 撤回之前硬退出
        proc = self.crash_cmd(["auto", "--once"], func="_rollback", nth=1, when="before")
        self.assertEqual(proc.stdout.strip(), "", "被硬退出的这一轮不应该已经报了结果")
        self.assert_after_crash_a_to_u(
            tokens={UNIFIED: (U, RT_U)},
            aux={SESSION: SESSION_U},
            committed=False,
            journal_present=True,
            token_access={UNIFIED: "ok+r+r"},
            a_access="ok+r+r+r",
            u_access="ok+r",
            journal_before_access="ok+r+r+r",
            journal_target_access="ok+r",
            forbid_error_fields=True,
            expect_auto_recheck=True,
            verifying=True,
        )
        self.assertEqual(
            self._live_calls(),
            [["usage", "--json"], ["usage", "--json"], ["login", "--status"], ["usage", "--json"]],
        )

        # 第 2 轮：先撤回到 A（不算数），按记号隔离重查 U，不拿旧缓存再试切
        self.clear_calls()
        r2 = self.run_swap("auto", "--once")
        self.assertIn("不算数", r2.stdout, msg=f"第 2 轮应先交代上次那半截不算数：{r2.stdout}")
        self.assertIn("已恢复", r2.stdout, msg=r2.stdout)
        self.assertIn("别的号也没有更多的", r2.stdout, msg=r2.stdout)
        self.assertNotIn("已切换到", r2.stdout, msg=f"目标实际额度是 0，不能报切换成功：{r2.stdout}")
        self.assertNotIn("已经做完", r2.stdout, msg=r2.stdout)
        self.assertFalse(self.journal_exists(), "第 2 轮之后不应留着切换记录")
        live2 = self.assert_complete_a(access="ok+r+r+r+r")
        pool2 = self.assert_pool_commit_state(committed=False, a_access="ok+r+r+r+r", u_access="ok+r+r",
                                              u_untouched=False)
        self.assertEqual(pool2["accounts"][0]["files"], live2, "刚查过的当前号 A：池里收的就是现场这一份")
        u2 = pool2["accounts"][1]
        self.assert_record_verified(u2, label="隔离重查后的 U")
        self.assertNotIn("auto_recheck", u2, "一次新查询就清掉记号")
        self.assertNotIn("live_rejects", u2, "没有再切入 U，不应记现场拒绝次数")
        self.assertNotIn("live_rejected_at", u2)
        self.assertNotEqual(u2["files"], self.initial_u_record["files"], "成功验证的隔离副本应收进池")
        self.assertEqual(u2["usage"]["buckets"]["gemini-5h"]["remaining"], 0.0, "真实额度（0）要照实记进池")
        self.assertNotEqual(u2["usage"], self.initial_u_record["usage"], "池里不能还留着「U 是满的」那份旧缓存")
        calls = self.agy_calls()
        self.assertEqual([c["args"] for c in calls], [["usage", "--json"]] * 2,
                         "第 2 轮只查现场 A 和隔离 U，不复查 A，也不把 U 切进现场")
        self.assertEqual(calls[0]["home"], self.home)
        self.assertEqual(os.path.dirname(calls[1]["home"]), self.data_dir)
        self.assertTrue(os.path.basename(calls[1]["home"]).startswith("iso-"))

        # 第 3 轮：池里已经记着 U 实际是 0，不该再去试它 —— 现场只查一次 A（允许 A 自己刷新），不切换
        self.clear_calls()
        r3 = self.run_swap("auto", "--once")
        self.assertNotIn("已切换到", r3.stdout, msg=r3.stdout)
        self.assertNotIn("不算数", r3.stdout, msg=f"上次那半截第 2 轮已经了结，不该再提：{r3.stdout}")
        self.assertEqual(self._live_calls(), [["usage", "--json"]], msg=f"第 3 轮不该再把 U 放进现场去验证：{r3.stdout}")
        self.assertEqual(
            [c for c in self.agy_calls() if c.get("home") != self.home],
            [],
            msg="U 刚查过（还在缓存有效期内），第 3 轮也不该在临时目录里重查它",
        )
        self.assertFalse(self.journal_exists())
        self.assert_complete_a(access="ok+r+r+r+r+r")
        pool3 = self.assert_pool_commit_state(committed=False, a_access="ok+r+r+r+r+r", u_untouched=False)
        self.assertEqual(pool3["accounts"][1], u2, "第 3 轮没碰 U：它在池里的整条记录不该变")


# ======================================================================== 第十部分：真实 SIGTERM 信号测试


class SigtermAutoTest(CrashTestBase):
    """向真实运行中的 `agyswap auto` 和 `agyswap auto --once` 在验证目标阶段发真实 SIGTERM。

    规矩（README「没提交的切换不算数」、PLAN 一第 6 步）：自动切换收到 SIGTERM 时还没提交 -> 这次切换不算数，
    自己把放进去的东西撤掉再退出；退出以后现场不能再被这次切换留下的任何东西改动。
    """

    SLEEP = 3.0  # 假 agy 以 U 的身份被调用时先睡这么久，好让信号准准地落在「验证目标」的某一步里

    def setUp(self):
        super().setUp()
        self.setup_a_and_u()
        # 当前号 A 额度为 0 需要切换；目标号 U 额度充足，并在验证时延时以便精准发送 SIGTERM
        self.set_quota(**{A: {"gemini-5h": 0.0, "gemini-weekly": 0.5}, U: {"gemini-5h": 1.0, "gemini-weekly": 0.9}})
        self.set_behavior({"per_email": {U: {"sleep_before": self.SLEEP}}})

    def _assert_locks_released(self) -> None:
        """确认 auto.lock、.lock 与 gate.lock 均已释放，没有残留持锁进程。"""
        for lock_name in ("auto.lock", ".lock", "gate.lock"):
            lock_file = os.path.join(self.data_dir, lock_name)
            if not os.path.exists(lock_file):
                continue
            fd = os.open(lock_file, os.O_RDWR)
            try:
                fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
            finally:
                os.close(fd)

    def _run_auto_and_sigterm_during_verify(self, auto_args: list[str], *, phase: str = "status") -> tuple[str, str]:
        """phase="status"：信号落在对 U 的 `login --status` 上（真 HOME 里已有 2 次 usage + 1 次 status）。
        phase="usage"：信号落在随后对 U 的 `usage` 上（3 次 usage + 1 次 status）。假 agy 的 usage 是
        「先读令牌、睡完、再把刷新后的令牌写回原处」—— agyswap 退出时要是没把它调的 agy 一起结束，
        那个 agy 睡醒后会把 U 的令牌写回现场，等于把撤回又推翻了。所以这种情况退出后还要等到它本该睡醒的时刻再看一眼。
        """
        want = {"status": (2, 1), "usage": (3, 1)}[phase]
        proc = subprocess.Popen(
            [sys.executable, AGYSWAP, *auto_args],
            env=self.env,
            stdin=subprocess.DEVNULL,
            stdout=subprocess.PIPE,
            stderr=subprocess.PIPE,
            text=True,
        )
        stdout = ""
        stderr = ""
        elapsed = None
        seen_at = None
        try:
            # 轮询 FAKE_AGY_LOG（硬超时 20 秒），等待进程进入真 HOME 的目标验证步骤
            deadline = time.monotonic() + 20.0
            while time.monotonic() < deadline:
                if proc.poll() is not None:
                    stdout, stderr = proc.communicate(timeout=5)
                    self.fail(
                        f"agyswap {' '.join(auto_args)} 在进入目标验证前就提前退出（rc={proc.returncode}）：\n"
                        f"stdout={stdout}\nstderr={stderr}\ncalls={self.agy_calls(tolerate_partial=True)}"
                    )
                calls = [c for c in self.agy_calls(tolerate_partial=True) if c.get("home") == self.home]
                counts = (
                    sum(1 for c in calls if c.get("args", [])[:2] == ["usage", "--json"]),
                    sum(1 for c in calls if c.get("args", [])[:2] == ["login", "--status"]),
                )
                if counts == want:
                    seen_at = time.monotonic()
                    break
                time.sleep(0.02)

            self.assertIsNotNone(
                seen_at,
                msg=f"20 秒内未观察到真 HOME 下的目标验证（{phase}），已有调用：{self.agy_calls(tolerate_partial=True)}",
            )
            # 发信号前核对：v2 切换记录已在磁盘上，现场已放入完整 U，且池尚未提交、U 的记录只有重查记号
            self.assert_after_crash_a_to_u(
                tokens={UNIFIED: (U, RT_U)},
                aux={SESSION: SESSION_U},
                committed=False,
                journal_present=True,
                token_access={UNIFIED: "ok+r"},
                u_access="ok+r",
                expect_auto_recheck=True,
                verifying=True,
            )

            # 向 agyswap 子进程本身发真实 SIGTERM
            t0 = time.monotonic()
            os.kill(proc.pid, signal.SIGTERM)
            stdout, stderr = proc.communicate(timeout=15)
            elapsed = time.monotonic() - t0
        finally:
            # 无论是否出错，按明确 PID 清理子进程，绝不留残留进程
            if proc.poll() is None:
                try:
                    os.kill(proc.pid, signal.SIGTERM)
                except ProcessLookupError:
                    pass
                try:
                    proc.wait(timeout=3)
                except subprocess.TimeoutExpired:
                    try:
                        os.kill(proc.pid, signal.SIGKILL)
                    except ProcessLookupError:
                        pass
                    proc.wait(timeout=5)
            for stream in (proc.stdout, proc.stderr):
                if stream is not None and not stream.closed:
                    stream.close()

        # 退出码是多少规矩里没定（现在是 0），这里只要求：是自己走正常的异常路径退出的，不是被信号直接打死的
        self.assertGreaterEqual(
            proc.returncode,
            0,
            msg=f"收到 SIGTERM 后应自己收拾完再退出，而不是被信号直接打死（rc={proc.returncode}）\nstdout={stdout}\nstderr={stderr}",
        )
        self.assertNotIn("Traceback", stderr, msg=f"被停掉不应甩调用栈：{stderr}")
        self.assertIn("切换被打断", stdout)
        self.assertIn("已恢复", stdout)
        self.assertIsNotNone(elapsed)
        self.assertLess(
            elapsed,
            self.SLEEP - 0.5,
            msg=f"发 SIGTERM 后等待退出耗时 {elapsed:.2f}s，疑似未及时中断目标验证中的 {self.SLEEP}s 睡眠",
        )
        # 退出后四样核对：已自行恢复到完整 A、journal 已清、池无 last_switch_at / last_txn、A/U 记录完好（U 只有重查记号）
        self.assert_after_crash_a_to_u(
            tokens={LEGACY: (A, RT_A)},
            aux={SCOPE: SCOPE_A},
            committed=False,
            journal_present=False,
            token_access={LEGACY: "ok+r+r+r"},
            a_access="ok+r+r+r",
            u_access="ok+r",
            expect_auto_recheck=True,
        )
        # 确认确实停在预期的那一步，没有再往下调 agy
        self.assertEqual(self.live_call_counts(), want, f"退出后真 HOME 的调用次数应停在 {want}，实际：{self.agy_calls()}")
        self._assert_locks_released()

        if phase == "usage":
            # 等到那次 `agy usage` 本该睡醒的时刻之后：它要是还活着，这时已经把 U 的令牌写回现场了
            time.sleep(max(0.0, seen_at + self.SLEEP + 0.8 - time.monotonic()))
            self.assert_after_crash_a_to_u(
                tokens={LEGACY: (A, RT_A)},
                aux={SCOPE: SCOPE_A},
                committed=False,
                journal_present=False,
                token_access={LEGACY: "ok+r+r+r"},
                a_access="ok+r+r+r",
                u_access="ok+r",
                expect_auto_recheck=True,
            )

        # 下一次 `agyswap list --json` 核对：现场仍为完整 A、无提交字段、warnings 为空
        self.recover_via_list_json_and_assert(
            expected_live="A",
            outcome="no_journal",
            committed=False,
            expected_live_access="ok+r+r+r+r",
            a_access="ok+r+r+r+r",
            u_access="ok+r",
            expect_auto_recheck=True,
        )
        return stdout, stderr

    def test_sigterm_auto_daemon_during_target_verify_restores_previous(self):
        """常驻 `agyswap auto` 在验证目标时收到真实 SIGTERM，应自行恢复到切换前的完整登录。"""
        stdout, _stderr = self._run_auto_and_sigterm_during_verify(["auto"])
        self.assertIn("auto 启动", stdout, "应确认运行的是常驻 auto 模式")

    def test_sigterm_auto_once_during_target_verify_restores_previous(self):
        """`agyswap auto --once` 在验证目标时收到真实 SIGTERM，应自行恢复到切换前的完整登录。"""
        stdout, _stderr = self._run_auto_and_sigterm_during_verify(["auto", "--once"])
        self.assertNotIn("auto 启动", stdout, "--once 模式不应进入常驻启动日志")

    def test_sigterm_auto_once_during_target_usage_leaves_no_late_writer(self):
        """SIGTERM 落在对目标 U 查额度的那次 agy 调用上：撤回到完整的 A 之后，
        那次 agy 调用不能还活着、睡醒了再把 U 的令牌写回现场。"""
        stdout, _stderr = self._run_auto_and_sigterm_during_verify(["auto", "--once"], phase="usage")
        self.assertNotIn("auto 启动", stdout)


if __name__ == "__main__":
    unittest.main()
