"""第三轮审查其余问题的完整回归测试。

全部测试依据 docs/PLAN-0.5.md 与 agyswap.py 顶部六条规矩编写（不迁就代码现状），
覆盖 tests/test_round3.py 之外的全部审查项与独立变异缺口：
- 身份和记账：甲2、乙4、乙5、乙7、乙8、丁5、丁7、丁8、same_login 边界
- 自动切换和别的：丙6、丙7、丙8、默认时间边界、丙2真双进程版、丁9、丁10、丁11、丁12、rm、add --from

所有用例均使用独立临时 HOME 与 tests/fake_agy.py，不触碰真实登录文件与账号池。

每个测试类都做过「改坏验证」：把它要守的那行代码改坏（一次一处），确认对应的用例会变红。
断言尽量同时核对现场（每个文件、是哪一次登录）、账号池（记录内容和状态字段）、切换记录、提示和退出码；
说「下一轮不会…」的，就真的再跑一轮。
"""
from __future__ import annotations

import builtins
import contextlib
import copy
import datetime as dt
import fcntl
import io
import json
import os
import shutil
import stat
import subprocess
import sys
import time
import unittest
from unittest import mock

HERE = os.path.dirname(os.path.abspath(__file__))
if HERE not in sys.path:
    sys.path.insert(0, HERE)

from test_agyswap import (  # noqa: E402
    A,
    AGYSWAP,
    B,
    C,
    LEGACY,
    ROOT,
    SCOPE,
    SESSION,
    UNIFIED,
    S,
    cred,
)
from test_review2 import Review2Base  # noqa: E402

U = "u@new.com"
REV_020 = "0.2.0"
REV_030 = "0.3.0"
_ANOMALY_MODES = ("missing_email", "changed_email", "mixed_dual")

# 历史版本的 agyswap.py 作为测试素材随仓库存放（tests/fixtures/agyswap-<版本>.py），不依赖 git 历史
_FIXTURES = os.path.join(ROOT, "tests", "fixtures")
_OLD_AGYSWAP_CACHE: dict[str, bytes] = {}


def _load_old_agyswap_bytes(rev: str) -> bytes | None:
    """读取并缓存历史版本的 agyswap.py 字节内容（tests/fixtures/agyswap-<版本>.py，现有 0.2.0 和 0.3.0）。

    素材是仓库的一部分：缺了就直接报错，不悄悄降级。
    """
    if rev not in _OLD_AGYSWAP_CACHE:
        with open(os.path.join(_FIXTURES, f"agyswap-{rev}.py"), "rb") as f:
            _OLD_AGYSWAP_CACHE[rev] = f.read()
    return _OLD_AGYSWAP_CACHE[rev]


def _strict_json_loads(text: str):
    """严格按标准 JSON 解析，遇到 NaN / Infinity / -Infinity 立即报错。"""
    def _reject(token: str):
        raise ValueError(f"非标准 JSON 常量：{token}")

    return json.loads(text, parse_constant=_reject)


def _extract_old_version(home_dir: str, rev: str, label: str) -> str | None:
    """把历史版本的 agyswap.py（tests/fixtures 里的素材）放到当前测试临时目录。"""
    raw = _load_old_agyswap_bytes(rev)
    if raw is None:
        return None
    path = os.path.join(home_dir, f"agyswap_{label}.py")
    with open(path, "wb") as f:
        f.write(raw)
    return path


def _run_old_version(
    test: unittest.TestCase, old_py: str, label: str, *args, stdin: str = ""
) -> subprocess.CompletedProcess:
    r = subprocess.run(
        [sys.executable, old_py, *args],
        env=test.env,
        input=stdin,
        capture_output=True,
        text=True,
        timeout=120,
    )
    test.assertEqual(r.returncode, 0, msg=f"{label} 命令 {args} 失败：stdout={r.stdout}\nstderr={r.stderr}")
    return r


def _make_source_dir(home_dir: str, name: str, rel: str, payload: dict) -> tuple[str, str]:
    """在临时 HOME 下创建一个用于 add --from 的来源目录，返回 (目录路径, 令牌文件路径)。"""
    src = os.path.join(home_dir, name)
    target = os.path.join(src, rel)
    os.makedirs(os.path.dirname(target), exist_ok=True)
    with open(target, "w", encoding="utf-8") as f:
        json.dump(payload, f)
    os.chmod(target, 0o600)
    return src, target


def _write_auth_file(root: str, rel: str, text: str) -> None:
    """在指定 HOME 下写入一个 0600 权限的登录文件。"""
    p = os.path.join(root, rel)
    os.makedirs(os.path.dirname(p), mode=0o700, exist_ok=True)
    with open(p, "w", encoding="utf-8") as f:
        f.write(text)
    os.chmod(p, 0o600)


def _tamper_same_rt(
    root: str,
    mode: str,
    *,
    orig_email: str,
    rt: str,
    alt_email: str = C,
    access: str = "tampered",
    rel: str = LEGACY,
) -> None:
    """在保持 refresh_token（登录记号）不变的前提下，在 root 目录里制造乙4 三种异常身份：
    - missing_email：删掉 id_token_email 且无 id_token（ident -> unknown）；
    - changed_email：把邮箱改成 alt_email 但保持原 refresh_token（ident -> ("ok", alt_email)）；
    - mixed_dual：保留原主文件，另放入另一令牌路径、同 refresh_token 但邮箱为 alt_email（ident -> mixed）。
    """
    other_rel = UNIFIED if rel == LEGACY else LEGACY
    base = cred(orig_email, access=access, unified=(rel == UNIFIED), rt=rt)
    if mode == "missing_email":
        bad = dict(base)
        bad.pop("id_token_email", None)
        bad.pop("id_token", None)
        bad["token"] = dict(bad["token"])
        bad["token"].pop("id_token", None)
        _write_auth_file(root, rel, json.dumps(bad))
    elif mode == "changed_email":
        bad = cred(alt_email, access=access, unified=(rel == UNIFIED), rt=rt)
        _write_auth_file(root, rel, json.dumps(bad))
    elif mode == "mixed_dual":
        other = cred(alt_email, access=access, unified=(other_rel == UNIFIED), rt=rt)
        _write_auth_file(root, other_rel, json.dumps(other))
    else:
        raise ValueError(f"未知的异常模式：{mode}")


def _cred_no_rt(email: str, access: str, *, unified: bool = False, rt_mode: str = "omit") -> dict:
    """构造无有效刷新令牌的凭据（省略字段 / None / 空串 / 纯空白）。"""
    c = cred(email, access=access, unified=unified)
    if rt_mode == "omit":
        c["token"].pop("refresh_token", None)
    elif rt_mode == "none":
        c["token"]["refresh_token"] = None
    elif rt_mode == "empty":
        c["token"]["refresh_token"] = ""
    elif rt_mode == "spaces":
        c["token"]["refresh_token"] = "   "
    elif rt_mode == "tabs":
        c["token"]["refresh_token"] = "\t\n "
    else:
        raise ValueError(f"未知 rt_mode：{rt_mode}")
    return c


def _seed_au(case: Review2Base) -> None:
    """准备现场 A（老登录 + scope）与池中 #1 A、#2 U（新版登录），两者均已验证。"""
    case.set_live(cred(A))
    case.put(SCOPE, "A-scope")
    case.run_swap("save")
    case.run_swap("add", stdin=U + "\n")
    case.assertEqual(case.emails(), [A, U])


def _iso_usage_calls(case: Review2Base) -> list[dict]:
    """统计所有在隔离目录里执行的 `agy usage --json` 调用。"""
    return [
        c for c in case.agy_calls()
        if c["home"] != case.home and c["args"][:2] == ["usage", "--json"]
    ]


def _assert_kept_iso_files(case: Review2Base, name: str, files: dict) -> None:
    kept_dir = os.path.join(case.data_dir, name)
    case.assertTrue(os.path.isfile(os.path.join(kept_dir, S.KEEP_MARK)), "留存的隔离副本必须带记号")
    snap = S.snapshot(kept_dir)
    case.assertFalse(snap.problems)
    case.assertEqual(snap.files, files)


def _read_calls_safe(path: str) -> list[dict]:
    """安全读取 FAKE_AGY_LOG，忽略写入中的不完整尾行。"""
    if not os.path.exists(path):
        return []
    out = []
    with open(path, encoding="utf-8") as f:
        for line in f:
            if not line.endswith("\n"):
                continue
            try:
                out.append(json.loads(line))
            except ValueError:
                continue
    return out


# ======================================================================== 公共测试基类

class _IdentityBase(Review2Base):
    """在 Review2Base 基础上提供 subTest 级别的干净环境重置，避免跨子用例残留文件或配置。"""

    def reset_home(self):
        """清空当前测试 HOME 中的登录目录、数据目录、假 agy 行为与额度配置。"""
        self.set_behavior(None)
        for p in (self.quota, self.calls):
            with contextlib.suppress(FileNotFoundError):
                os.unlink(p)
        for rel_dir in (".gemini", ".config", os.path.join(".local", "share", "agyswap")):
            full = os.path.join(self.home, rel_dir)
            if os.path.exists(full):
                shutil.rmtree(full)


# ======================================================================== 甲2：旧池 other_files 生命周期保护

class LegacyOtherFilesBugA2Test(Review2Base):
    """甲2：0.2.0 收进池的陌生文件（.old）迁移到 other_files 后，在 rm / save 替换 / add --from 替换时不得丢失或串号。"""

    def _build_020_pool_and_migrate_with_list(self) -> tuple[str, dict]:
        """用真实 0.2.0 造出带 .old（内容为 cred(C)）且 .old 已离开现场的旧池，再跑 0.5 list 完成升级归档。"""
        old_content = json.dumps(cred(C))
        old_py = _extract_old_version(self.home, REV_020, "020")
        if old_py is not None:
            self.set_live(cred(A))
            self.put(LEGACY + ".old", old_content)
            _run_old_version(self, old_py, "0.2.0", "save")
            src_u, _ = _make_source_dir(self.home, "src_u_020", UNIFIED, cred(U, unified=True))
            _run_old_version(self, old_py, "0.2.0", "add", "--from", src_u)
            _run_old_version(self, old_py, "0.2.0", "use", "2")
        else:
            os.makedirs(self.data_dir, mode=0o700, exist_ok=True)
            self.set_live(cred(U, unified=True), rel=UNIFIED)
            self.write_pool({
                "version": 2,
                "accounts": [
                    {"email": A, "files": {LEGACY: json.dumps(cred(A)), LEGACY + ".old": old_content}, "saved_at": S.now_iso()},
                    {"email": U, "files": {UNIFIED: json.dumps(cred(U, unified=True))}, "saved_at": S.now_iso()},
                ],
            })
            os.chmod(self.pool_path, 0o600)

        # 确认 0.2.0 已把 .old 收进 A 的旧池记录，且 .old 已离开现场
        self.assertEqual(self.pool()["version"], 2)
        self.assertEqual(self.live_email(), U)
        self.assertFalse(self.exists(LEGACY + ".old"), "0.2.0 切到 U 后，.old 应已离开现场")
        self.assertEqual(self.acct(0)["files"].get(LEGACY + ".old"), old_content)

        raw_old_pool = self.read_bytes(self.pool_path)

        # 0.5 运行 list：归档 .old 到 A 的 other_files，并生成升级前备份
        self.run_swap("list")

        self.assertEqual(self.pool()["version"], S.POOL_VERSION)
        self.assertFalse(self.exists(LEGACY + ".old"), "0.5 升级后不得把 .old 放回现场")
        a0 = self.acct(0)
        self.assertNotIn(LEGACY + ".old", a0["files"])
        self.assertEqual(a0.get("other_files", {}).get(LEGACY + ".old"), old_content)

        baks = self.leftovers("accounts.json.before-")
        self.assertEqual(len(baks), 1, "首次升级必须产生恰好 1 份 accounts.json.before-* 备份")
        self.assertTrue(baks[0].startswith(f"accounts.json.before-{S.VERSION}-"))
        bak_path = os.path.join(self.data_dir, baks[0])
        self.assertEqual(self.read_bytes(bak_path), raw_old_pool)
        self.assertEqual(stat.S_IMODE(os.stat(bak_path).st_mode), 0o600)

        return old_content, dict(a0["files"])

    def _assert_u_untouched(self):
        """不串号：A 的陈年文件只跟着 A 走，另一个号 U 的记录里不能多出 other_files，U 的登录也没被换。"""
        u = next(a for a in self.pool()["accounts"] if a["email"] == U)
        self.assertNotIn("other_files", u, "A 的 other_files 不能串到 U 的记录上")
        self.assertEqual(set(u["files"]), {UNIFIED})
        self.assertEqual(json.loads(u["files"][UNIFIED])["token"]["refresh_token"], "rt-" + U)

    def test_a2_rm_preserves_other_files_in_replaced_backup(self):
        """场景 1：rm 删除 A 后，replaced-* 备份须包含旧 other_files（含 .old 及 C 原内容），池里不再有 A。"""
        old_content, old_a_files = self._build_020_pool_and_migrate_with_list()

        self.run_swap("rm", A, "-y")

        self.assertEqual(self.emails(), [U], "rm 后池里不应再有 A")
        self.assertEqual(self.live_email(), U)
        self.assertFalse(self.exists(LEGACY + ".old"))

        repls = self.leftovers("replaced-")
        self.assertEqual(len(repls), 1)
        bak_path = os.path.join(self.data_dir, repls[0])
        self.assertEqual(stat.S_IMODE(os.stat(bak_path).st_mode), 0o600)
        with open(bak_path, encoding="utf-8") as f:
            bak = json.load(f)
        self.assertEqual(bak["email"], A)
        self.assertEqual(bak["files"], old_a_files)
        self.assertEqual(bak.get("other_files"), {LEGACY + ".old": old_content}, "备份里要有整份 other_files，不多不少")
        self._assert_u_untouched()

    def test_a2_save_relogin_moves_other_files_to_backup_and_clears_new_record(self):
        """场景 2：save 用同邮箱另一次登录覆盖 A 后，replaced-* 含旧 other_files，新池记录里不得残留 other_files。"""
        old_content, old_a_files = self._build_020_pool_and_migrate_with_list()

        # 现场换成 A 的同邮箱另一次登录（不同 refresh_token）
        self.set_live(cred(A, rt="rt-a-relogin-save"))
        self.run_swap("save")

        repls = self.leftovers("replaced-")
        self.assertEqual(len(repls), 1)
        bak_path = os.path.join(self.data_dir, repls[0])
        self.assertEqual(stat.S_IMODE(os.stat(bak_path).st_mode), 0o600)
        with open(bak_path, encoding="utf-8") as f:
            bak = json.load(f)
        self.assertEqual(bak["email"], A)
        self.assertEqual(bak["files"], old_a_files)
        self.assertEqual(bak.get("other_files"), {LEGACY + ".old": old_content}, "备份里要有整份 other_files，不多不少")
        self._assert_u_untouched()

        # 新池记录里必须换成新登录且不包含旧 other_files
        a0 = self.acct(0)
        self.assertNotIn("other_files", a0, "替换成同邮箱新登录后，旧登录的 other_files 不应留在新记录下")
        self.assertEqual(self.pooled(0)["token"]["refresh_token"], "rt-a-relogin-save")
        self.assertFalse(self.exists(LEGACY + ".old"))

    def test_a2_add_from_relogin_moves_other_files_to_backup_and_clears_new_record(self):
        """场景 3：add --from 用同邮箱另一次登录替换 A 后，replaced-* 含旧 other_files，新池记录里不得残留 other_files。"""
        old_content, old_a_files = self._build_020_pool_and_migrate_with_list()

        src_a_new, src_file = _make_source_dir(self.home, "src_a_relogin", LEGACY, cred(A, rt="rt-a-relogin-add"))
        src_before = self.read_bytes(src_file)
        self.run_swap("add", "--from", src_a_new)

        self.assertEqual(self.read_bytes(src_file), src_before, "add --from 不得改动来源目录")
        repls = self.leftovers("replaced-")
        self.assertEqual(len(repls), 1)
        bak_path = os.path.join(self.data_dir, repls[0])
        self.assertEqual(stat.S_IMODE(os.stat(bak_path).st_mode), 0o600)
        with open(bak_path, encoding="utf-8") as f:
            bak = json.load(f)
        self.assertEqual(bak["email"], A)
        self.assertEqual(bak["files"], old_a_files)
        self.assertEqual(bak.get("other_files"), {LEGACY + ".old": old_content}, "备份里要有整份 other_files，不多不少")
        self._assert_u_untouched()

        # 新池记录里必须换成新登录且不包含旧 other_files
        a0 = self.acct(0)
        self.assertNotIn("other_files", a0, "add --from 替换成新登录后，旧登录的 other_files 不应留在新记录下")
        self.assertEqual(self.pooled(0)["token"]["refresh_token"], "rt-a-relogin-add")
        self.assertEqual(self.live_email(), U)
        self.assertFalse(self.exists(LEGACY + ".old"))


# ======================================================================== 乙4：身份核对与记账保护

class IdentityVerificationBug4Test(_IdentityBase):
    """乙4：登录记号相同但身份异常（邮箱没了 / 邮箱变了 / 双文件邮箱矛盾）时，绝不记账、不标 broken、不收文件。"""

    def _usage_result(self, kind: str, *, weekly: float = 0.93, five_h: float = 0.93) -> S.Q:
        """构造一个模拟的查额度结果（成功或明确认证失败）。"""
        if kind == "ok":
            return S.Q(
                {
                    "at": S.now_iso(),
                    "buckets": {
                        "gemini-5h": {"remaining": five_h, "reset": "2099-01-01T00:00:00Z"},
                        "gemini-weekly": {"remaining": weekly, "reset": "2099-01-01T00:00:00Z"},
                        "3p-5h": {"remaining": 1.0, "reset": None},
                        "3p-weekly": {"remaining": 1.0, "reset": None},
                    },
                },
                None,
                "ok",
            )
        if kind == "auth":
            return S.Q(None, 'oauth2: "invalid_grant" "Token has been expired or revoked."', "auth")
        raise ValueError(f"未知结果类型：{kind}")

    def test_01_list_current_rejects_identity_anomalies_ok_and_auth(self):
        """list 当前号：查完额度后现场发生三种同记号异常（查成功与认证失败均测），不记账、不标 broken、不收文件。"""
        for mode in _ANOMALY_MODES:
            for qkind in ("ok", "auth"):
                with self.subTest(mode=mode, qkind=qkind):
                    self.reset_home()
                    self.seed()  # #1 a (0.25), #2 b (0.75, 当前)
                    b_before = copy.deepcopy(self.acct(1))
                    pool_before = self.read_bytes(self.pool_path)
                    b_rt = self.pooled(1)["token"]["refresh_token"]
                    real_usage = S.query_usage

                    def tamper_after_usage(h=None, _mode=mode, _qkind=qkind, _rt=b_rt):
                        if h is None:
                            # 让假 agy 先按真实路径查一次（若是 auth 则模拟撤销），随后篡改现场身份但保留原 rt
                            if _qkind == "ok":
                                self.set_quota(**{B: {"gemini-weekly": 0.93}})
                                res = real_usage(h)
                                self.assertIsNotNone(res.usage)
                            else:
                                self.set_behavior({
                                    "usage_stdout": '{"status":"ERROR"}\n',
                                    "usage_stderr": 'oauth2: "invalid_grant"',
                                    "usage_exit_code": 1,
                                })
                                res = real_usage(h)
                                self.assertEqual(res.kind, "auth")
                            _tamper_same_rt(self.home, _mode, orig_email=B, rt=_rt)
                            # 确认篡改后仍然是「同记号」但「不是 B 的合法身份」
                            self.assertTrue(S.same_login(self.live_files(), b_before["files"]))
                            self.assertFalse(S.is_login_of(self.live_files(), B))
                            return res
                        return real_usage(h)

                    with mock.patch.object(S, "query_usage", tamper_after_usage):
                        rc, out, err = self.call("list", "--json")

                    self.assertEqual(rc, 0, err)
                    data = json.loads(out)
                    self.assertEqual(self.read_bytes(self.pool_path), pool_before, "现场身份异常时不得写坏账号池")
                    self.assertEqual(self.acct(1), b_before)
                    self.assertFalse(self.acct(1).get("broken"))
                    self.assertFalse(data["accounts"][1]["fresh"])
                    self.assertTrue(any("没记" in w for w in data["warnings"]))

    def test_02_save_rejects_identity_anomalies_ok_and_auth(self):
        """save：查完额度后现场发生三种同记号异常（已入池账号的成功/认证失败，及未入池新号），不记账、不标 broken、不收文件。"""
        # 1. 已入池的当前号 B：覆盖 3 种异常 × (ok, auth)
        for mode in _ANOMALY_MODES:
            for qkind in ("ok", "auth"):
                with self.subTest(scope="existing", mode=mode, qkind=qkind):
                    self.reset_home()
                    self.seed()
                    b_before = copy.deepcopy(self.acct(1))
                    pool_before = self.read_bytes(self.pool_path)
                    b_rt = self.pooled(1)["token"]["refresh_token"]
                    real_usage = S.query_usage

                    def tamper_on_save(h=None, _mode=mode, _qkind=qkind, _rt=b_rt):
                        if h is None:
                            if _qkind == "ok":
                                self.set_quota(**{B: {"gemini-weekly": 0.93}})
                                res = real_usage(h)
                            else:
                                self.set_behavior({
                                    "usage_stdout": '{"status":"ERROR"}\n',
                                    "usage_stderr": 'oauth2: "invalid_grant"',
                                    "usage_exit_code": 1,
                                })
                                res = real_usage(h)
                            _tamper_same_rt(self.home, _mode, orig_email=B, rt=_rt)
                            self.assertTrue(S.same_login(self.live_files(), b_before["files"]))
                            return res
                        return real_usage(h)

                    with mock.patch.object(S, "query_usage", tamper_on_save):
                        rc, out, err = self.call("save")

                    self.assertEqual(rc, 1)
                    self.assertNotIn("Traceback", err)
                    self.assertNotIn("更新到了最新", out)
                    self.assertIn("被别的程序改了", err, "save 自己就要认出现场变了样、照实说出来")
                    self.assertNotIn("内部核对没过", err, "不能靠 record_check 最后那道关兜底才没记错账")
                    self.assertEqual(self.read_bytes(self.pool_path), pool_before)
                    self.assertEqual(self.acct(1), b_before)
                    self.assertFalse(self.acct(1).get("broken"))

        # 2. 未入池的新号 C：查成功后现场发生 3 种异常 -> 不入池
        for mode in _ANOMALY_MODES:
            with self.subTest(scope="new_account", mode=mode):
                self.reset_home()
                self.seed()
                self.set_live(cred(C, rt="rt-new-c"))
                pool_before = self.read_bytes(self.pool_path)
                real_usage = S.query_usage

                def tamper_new_c(h=None, _mode=mode):
                    res = real_usage(h)
                    if h is None:
                        _tamper_same_rt(self.home, _mode, orig_email=C, rt="rt-new-c", alt_email=A)
                    return res

                with mock.patch.object(S, "query_usage", tamper_new_c):
                    rc, out, err = self.call("save")

                self.assertEqual(rc, 1)
                self.assertNotIn("Traceback", err)
                self.assertNotIn("已加入", out)
                self.assertIn("被别的程序改了", err, "save 自己就要认出现场变了样、照实说出来")
                self.assertNotIn("内部核对没过", err, "不能靠 record_check 最后那道关兜底才没记错账")
                self.assertEqual(self.read_bytes(self.pool_path), pool_before)
                self.assertEqual(self.emails(), [A, B])
                self.assertEqual(self.leftovers("replaced-"), [])

    def test_03_auto_current_rejects_identity_anomalies_ok_and_auth(self):
        """auto 当前号（auto_cycle）：查完额度后现场发生三种同记号异常（查成功与认证失败），不记账、不标 broken、不收文件、不换号。"""
        for mode in _ANOMALY_MODES:
            for scenario in ("ok_high", "ok_zero", "auth"):
                with self.subTest(mode=mode, scenario=scenario):
                    self.reset_home()
                    self.seed()
                    b_before = copy.deepcopy(self.acct(1))
                    pool_before = self.read_bytes(self.pool_path)
                    b_rt = self.pooled(1)["token"]["refresh_token"]
                    cfg = dict(S.CONFIG_DEFAULTS, min_dwell=0, others_ttl=0)
                    real_usage = S.query_usage

                    def tamper_auto_usage(h=None, _mode=mode, _sc=scenario, _rt=b_rt):
                        if h is None:
                            if _sc == "ok_high":
                                self.set_quota(**{B: {"gemini-5h": 0.93, "gemini-weekly": 0.93}})
                                res = real_usage(h)
                                self.assertIsNotNone(res.usage)
                            elif _sc == "ok_zero":
                                self.set_quota(**{B: {"gemini-5h": 0.0, "gemini-weekly": 0.0}})
                                res = real_usage(h)
                                self.assertIsNotNone(res.usage)
                            else:
                                self.set_behavior({
                                    "usage_stdout": '{"status":"ERROR"}\n',
                                    "usage_stderr": 'oauth2: "invalid_grant"',
                                    "usage_exit_code": 1,
                                })
                                res = real_usage(h)
                                self.assertEqual(res.kind, "auth")
                            _tamper_same_rt(self.home, _mode, orig_email=B, rt=_rt)
                            self.assertTrue(S.same_login(self.live_files(), b_before["files"]))
                            self.assertFalse(S.is_login_of(self.live_files(), B))
                            return res
                        raise AssertionError("当前号现场已变样，不应继续查询其他候选")

                    with mock.patch.object(S, "query_usage", tamper_auto_usage):
                        msg = S.auto_cycle(cfg)

                    self.assertIn("这轮不动", msg)
                    self.assertNotIn("已切换", msg)
                    self.assertEqual(self.read_bytes(self.pool_path), pool_before)
                    self.assertEqual(self.acct(1), b_before)
                    self.assertFalse(self.acct(1).get("broken"))
                    self.assertNotIn("last_switch_at", self.pool())

    def test_04_query_account_rejects_identity_anomalies_ok_and_auth(self):
        """隔离查询看到同记号的身份异常，只能报核对失败，不收文件、不记新额度、不标 broken。"""
        for mode in _ANOMALY_MODES:
            for qkind in ("ok", "auth"):
                with self.subTest(mode=mode, qkind=qkind):
                    self.reset_home()
                    self.seed()
                    a_before = copy.deepcopy(self.acct(0))
                    a_rt = self.pooled(0)["token"]["refresh_token"]
                    real_usage = S.query_usage

                    def tamper_iso_usage(h=None, _mode=mode, _qkind=qkind, _rt=a_rt):
                        if h is not None:
                            if _qkind == "ok":
                                self.set_quota(**{A: {"gemini-weekly": 0.93}})
                                res = real_usage(h)
                                self.assertIsNotNone(res.usage)
                            else:
                                self.set_behavior({
                                    "usage_stdout": '{"status":"ERROR"}\n',
                                    "usage_stderr": 'oauth2: "invalid_grant"',
                                    "usage_exit_code": 1,
                                })
                                res = real_usage(h)
                                self.assertEqual(res.kind, "auth")
                            _tamper_same_rt(h, _mode, orig_email=A, rt=_rt)
                            self.assertTrue(S.same_login(S.snapshot(h).files, a_before["files"]))
                            return res
                        return real_usage(h)

                    with mock.patch.object(S, "query_usage", tamper_iso_usage):
                        pool = S.load_pool()
                        q = S.query_account(pool, 0)

                    self.assertIsNone(q.usage)
                    self.assertEqual(q.kind, "other", "隔离副本变样后必须改判为 other 失败，不能保留 auth 或 ok")
                    a_after = self.acct(0)
                    self.assertEqual(a_after["files"], a_before["files"], "不能把异常身份文件收进池")
                    self.assertEqual(a_after["usage"], a_before["usage"], "不能把新额度记进池")
                    self.assertAlmostEqual(self.weekly(0), 0.25)
                    # 可以为重试记录一次身份核对失败，但不能把它当成 agy 对这个账号的业务结果。
                    self.assertFalse(a_after.get("broken"), "隔离副本变样时即使原查询返回 auth 也不得标 broken")
                    self.assertFalse(a_after["check_ok"], "身份未通过，不得把这次查询标为已验证")

    def test_05_import_login_rejects_identity_anomalies(self):
        """_import_login（直接调用及 add --from）：查额度后隔离副本发生三种同记号异常，抛 SwapError、不入池、不更新池。"""
        # 1. 直接调 _import_login 导入新号 U
        for mode in _ANOMALY_MODES:
            with self.subTest(scope="direct_new", mode=mode):
                self.reset_home()
                self.seed()
                pool_before = self.read_bytes(self.pool_path)
                u_rt = "rt-import-u"
                u_files = {LEGACY: json.dumps(cred(U, rt=u_rt))}
                real_usage = S.query_usage
                tampered = []

                def tamper_iso(h=None, _mode=mode):
                    self.set_quota(**{U: {"gemini-weekly": 0.93}})
                    res = real_usage(h)
                    if h is not None:
                        _tamper_same_rt(h, _mode, orig_email=U, rt=u_rt)
                        files = S.snapshot(h).files
                        self.assertTrue(S.same_login(files, u_files))
                        tampered.append(files)
                    return res

                with mock.patch.object(S, "query_usage", tamper_iso):
                    with self.assertRaisesRegex(S.SwapError, "变了样"):
                        S._import_login(u_files)

                self.assertEqual(self.read_bytes(self.pool_path), pool_before)
                self.assertEqual(self.emails(), [A, B])
                self.assertEqual(self.leftovers("iso-"), [])
                self.assertEqual(len(tampered), 1)
                (kept,) = self.leftovers("kept-iso-")
                _assert_kept_iso_files(self, kept, tampered[0])

        # 2. 通过 add --from 更新池里已有的 A
        for mode in _ANOMALY_MODES:
            with self.subTest(scope="add_from_update", mode=mode):
                self.reset_home()
                self.seed()
                a_before = copy.deepcopy(self.acct(0))
                pool_before = self.read_bytes(self.pool_path)
                a_rt = self.pooled(0)["token"]["refresh_token"]
                src = os.path.join(self.home, f"src_a_{mode}")
                _write_auth_file(src, LEGACY, json.dumps(cred(A, access="fresh", rt=a_rt)))
                real_usage = S.query_usage
                tampered = []

                def tamper_iso_update(h=None, _mode=mode, _rt=a_rt):
                    self.set_quota(**{A: {"gemini-weekly": 0.93}})
                    res = real_usage(h)
                    if h is not None:
                        _tamper_same_rt(h, _mode, orig_email=A, rt=_rt)
                        tampered.append(S.snapshot(h).files)
                    return res

                with mock.patch.object(S, "query_usage", tamper_iso_update):
                    rc, out, err = self.call("add", "--from", src)

                self.assertEqual(rc, 1)
                self.assertNotIn("Traceback", err)
                self.assertIn("变了样", err)
                self.assertNotIn("已更新", out)
                self.assertEqual(self.read_bytes(self.pool_path), pool_before)
                self.assertEqual(self.acct(0), a_before)
                self.assertEqual(self.leftovers("iso-"), [])
                self.assertEqual(len(tampered), 1)
                (kept,) = self.leftovers("kept-iso-")
                _assert_kept_iso_files(self, kept, tampered[0])

    def test_06_use_verify_target_rejects_identity_anomalies_ok_and_auth(self):
        """use 验证目标：查目标额度后现场发生三种同记号异常（查成功与认证失败），不切入成功、不记账、不标 broken、不收文件。"""
        for mode in _ANOMALY_MODES:
            for qkind in ("ok", "auth"):
                with self.subTest(mode=mode, qkind=qkind):
                    self.reset_home()
                    self.seed()  # 当前 B，切到 #1 A
                    a_before = copy.deepcopy(self.acct(0))
                    a_rt = self.pooled(0)["token"]["refresh_token"]
                    self.set_behavior({"refresh_on_usage": False})
                    b_files = self.live_files()
                    self.clear_calls()
                    real_usage = S.query_usage
                    live_calls = {"n": 0}
                    tampered = {}

                    def tamper_target_usage(h=None, _mode=mode, _qkind=qkind, _rt=a_rt):
                        if h is None:
                            live_calls["n"] += 1
                            if live_calls["n"] == 2:  # 第 1 次查切走的 B，第 2 次验证放进去的目标 A
                                if _qkind == "ok":
                                    self.set_quota(**{A: {"gemini-weekly": 0.93}})
                                    res = real_usage(h)
                                    self.assertIsNotNone(res.usage)
                                else:
                                    self.set_behavior({
                                        "usage_stdout": '{"status":"ERROR"}\n',
                                        "usage_stderr": 'oauth2: "invalid_grant"',
                                        "usage_exit_code": 1,
                                    })
                                    res = real_usage(h)
                                    self.assertEqual(res.kind, "auth")
                                _tamper_same_rt(self.home, _mode, orig_email=A, rt=_rt)
                                self.assertTrue(S.same_login(self.live_files(), a_before["files"]))
                                tampered.update(self.live_files())
                                return res
                        return real_usage(h)

                    with mock.patch.object(S, "query_usage", tamper_target_usage):
                        rc, out, err = self.call("use", "1")

                    self.assertEqual(live_calls["n"], 2)
                    self.assertEqual(self.home_calls(), [["usage", "--json"], ["login", "--status"], ["usage", "--json"]])
                    self.assertEqual(self.iso_calls(), [])
                    self.assertEqual(rc, 1)
                    self.assertNotIn("已切换", out)
                    self.assertNotIn("Traceback", err)
                    self.assertIn("被别的程序改了", err, "验证目标那一步自己就要认出现场变了样、照实说出来")
                    self.assertNotIn("内部核对没过", err, "不能靠 record_check 最后那道关兜底才没记错账")
                    # 目标 A 不记账、不标 broken、不收文件
                    a_after = self.acct(0)
                    self.assertEqual(a_after, {**a_before, "auto_recheck": True},
                                     "验证目标后现场身份异常，只保留重查记号")
                    self.assertEqual(self.emails(), [A, B])
                    self.assertEqual(self.acct(1)["files"], b_files)
                    self.assertFalse(a_after.get("broken"))
                    self.assertNotIn("last_switch_at", self.pool())
                    self.assertNotIn("last_txn", self.pool())
                    # 登录记号相同但身份矛盾，归属认不准：不覆盖主文件，也不拆混合现场。
                    self.assertNotIn("已恢复", out + err)
                    self.assertEqual(self.live_files(), tampered)
                    self.assertTrue(self.journal_exists())

                    journal_before_list = self.journal_bytes()
                    pool_before_list = self.pool_bytes()
                    self.clear_calls()
                    rc, out, err = self.call("list")
                    self.assertEqual(rc, 1)
                    self.assertIn("切换记录留在", err)
                    self.assertIn("agyswap recover", err)
                    self.assertNotIn("已恢复", out + err)
                    self.assertEqual(self.agy_calls(), [])
                    self.assertEqual(self.live_files(), tampered)
                    self.assertEqual(self.journal_bytes(), journal_before_list)
                    self.assertEqual(self.pool_bytes(), pool_before_list)

    def test_07_use_outgoing_check_rejects_identity_anomalies_ok_and_auth(self):
        """use 查原号：切走前查完原号额度后现场发生三种同记号异常（查成功与认证失败），中止切换、原号不收异常文件不记异常额度。"""
        for mode in _ANOMALY_MODES:
            for qkind in ("ok", "auth"):
                with self.subTest(mode=mode, qkind=qkind):
                    self.reset_home()
                    self.seed()  # 当前 B，切到 #1 A
                    b_before = copy.deepcopy(self.acct(1))
                    pool_before = self.read_bytes(self.pool_path)
                    b_rt = self.pooled(1)["token"]["refresh_token"]
                    real_usage = S.query_usage

                    def tamper_outgoing_usage(h=None, _mode=mode, _qkind=qkind, _rt=b_rt):
                        if h is None:
                            if _qkind == "ok":
                                self.set_quota(**{B: {"gemini-weekly": 0.93}})
                                res = real_usage(h)
                            else:
                                self.set_behavior({
                                    "usage_stdout": '{"status":"ERROR"}\n',
                                    "usage_stderr": 'oauth2: "invalid_grant"',
                                    "usage_exit_code": 1,
                                })
                                res = real_usage(h)
                            _tamper_same_rt(self.home, _mode, orig_email=B, rt=_rt)
                            self.assertTrue(S.same_login(self.live_files(), b_before["files"]))
                            tampered["live"] = self.live_files()
                            return res
                        return real_usage(h)

                    tampered = {}
                    with mock.patch.object(S, "query_usage", tamper_outgoing_usage):
                        rc, out, err = self.call("use", "1")

                    self.assertEqual(rc, 1)
                    self.assertNotIn("已切换", out)
                    self.assertNotIn("Traceback", err)
                    self.assertIn("被别的程序改了", err, "切走前查原号那一步自己就要认出现场变了样、照实说出来")
                    self.assertNotIn("内部核对没过", err, "不能靠 record_check 最后那道关兜底才没记错账")
                    self.assertEqual(self.live_files(), tampered["live"], "还没开始切，现场（别的程序改成的样子）一个字节都不能动")
                    self.assertEqual(self.leftovers("replaced-"), [])
                    self.assertEqual(self.read_bytes(self.pool_path), pool_before)
                    self.assertEqual(self.acct(1), b_before)
                    self.assertFalse(self.acct(1).get("broken"))
                    self.assertFalse(self.journal_exists())
                    self.assertNotIn("last_switch_at", self.pool())

    def test_08_record_check_rejects_mismatched_files_without_mutating_acc(self):
        """record_check 收到不是这个号的文件（别号 / 邮箱没了 / 邮箱变了 / 双文件邮箱矛盾）直接抛 SwapError 且不改坏 acc。"""
        a_rt = "rt-acc-a"
        acc = {
            "email": A,
            "files": {LEGACY: json.dumps(cred(A, access="orig", rt=a_rt))},
            "saved_at": "2026-01-01T00:00:00+00:00",
            "checked_at": "2026-01-02T00:00:00+00:00",
            "verified_at": "2026-01-02T00:00:00+00:00",
            "check_ok": True,
            "last_kind": "ok",
            "usage": {
                "at": "2026-01-02T00:00:00+00:00",
                "buckets": {"gemini-weekly": {"remaining": 0.25, "reset": None}},
            },
        }
        orig = copy.deepcopy(acc)
        q_ok = self._usage_result("ok", weekly=0.93)

        no_email = cred(A, access="x", rt=a_rt)
        no_email.pop("id_token_email")

        bad_cases = [
            ("other_account", {LEGACY: json.dumps(cred(C))}),
            ("same_rt_missing_email", {LEGACY: json.dumps(no_email)}),
            ("same_rt_changed_email", {LEGACY: json.dumps(cred(C, rt=a_rt))}),
            (
                "same_rt_mixed_dual",
                {
                    LEGACY: json.dumps(cred(A, rt=a_rt)),
                    UNIFIED: json.dumps(cred(C, unified=True, rt=a_rt)),
                },
            ),
        ]
        for name, bad_files in bad_cases:
            with self.subTest(case=name):
                with self.assertRaises(S.SwapError):
                    S.record_check(acc, q_ok, files=bad_files)
                self.assertEqual(acc, orig, f"{name} 抛错后 acc 原有字段不得被改坏")

        # 查失败时也不允许带 files 收进池
        q_auth = self._usage_result("auth")
        with self.assertRaises(S.SwapError):
            S.record_check(acc, q_auth, files=dict(acc["files"]))
        self.assertEqual(acc, orig)

        # 对照：同一个号、同一次登录、只是访问令牌刷新过（还顺带搬到了新版文件名）—— 这才是该收的
        refreshed = {UNIFIED: json.dumps(cred(A, access="orig+r", unified=True, rt=a_rt)), SESSION: ""}
        S.record_check(acc, q_ok, files=refreshed)
        self.assertEqual(acc["files"], refreshed)
        self.assertTrue(acc["check_ok"])
        self.assertEqual(acc["usage"], q_ok.usage)
        self.assertNotIn("broken", acc)

    def test_09_pool_mixed_same_rt_record_not_managed_and_use_refuses(self):
        """池里一条「同记号、双主文件邮箱矛盾」记录而现场是正常单文件 A：Live.managed=False，use 1 拒绝且非 0 退出。"""
        self.seed()
        self.set_live(cred(A, rt="rt-shared-a"))
        pool = self.pool()
        pool["accounts"][0]["files"] = {
            LEGACY: json.dumps(cred(A, rt="rt-shared-a")),
            UNIFIED: json.dumps(cred(C, unified=True, rt="rt-shared-a")),
        }
        self.write_pool(pool)
        pool_before = self.read_bytes(self.pool_path)

        loaded = S.load_pool()
        self.assertTrue(S.same_login(loaded["accounts"][0]["files"], self.live_files()))
        self.assertFalse(S.record_ok(loaded["accounts"][0]))
        live = S.Live(loaded)
        self.assertFalse(live.managed, "池记录本身不合格时 Live.managed 必须为 False")
        self.assertTrue(live.conflict)

        live_before = self.live_files()
        bad_files = dict(loaded["accounts"][0]["files"])
        self.clear_calls()

        r = self.run_swap("use", "1", ok=False)
        self.assertEqual(r.returncode, 1)
        self.assertNotIn("已经是", r.stdout)
        self.assertNotIn("已切换", r.stdout)
        self.assertIn("不对劲", r.stderr)
        self.assertEqual(self.read_bytes(self.pool_path), pool_before)
        self.assertEqual(self.live_files(), live_before, "没切成，现场一个字节都不能动")
        self.assertFalse(self.journal_exists())
        self.assertEqual(self.agy_calls(), [], "目标记录不合格是先看出来的，不用去调 agy")

        # 审查当时的后果是：接下来一次普通的 list 把这条混着的记录直接换成现场的 A，还不留底。
        # 现在 list 不把现场当成「池里这个号」：不查、不写池，照实说两边对不上。
        r_list = self.run_swap("list", "--json")
        data = json.loads(r_list.stdout)
        self.assertIsNone(data["active"])
        self.assertTrue(data["conflict"])
        self.assertFalse(data["accounts"][0]["active"])
        self.assertFalse(data["accounts"][0]["record_ok"])
        self.assertFalse(data["accounts"][0]["fresh"])
        self.assertEqual(self.read_bytes(self.pool_path), pool_before, "list 不能悄悄把不合格的记录换掉")
        self.assertEqual(self.home_calls(), [], "现场不归池管，list 不该拿它去查额度记到这条记录上")
        self.assertEqual(self.leftovers("replaced-"), [])

        # 用户明确 save：这时才换，而且换下来的那条（两个文件都在）要整份留底
        self.run_swap("save")
        baks = self.leftovers("replaced-")
        self.assertEqual(len(baks), 1)
        bak = self.backup(baks[0])
        self.assertEqual(bak["email"], A)
        self.assertEqual(bak["files"], bad_files)
        self.assertTrue(S.record_ok(self.acct(0)))
        self.assertEqual(self.acct(0)["files"], self.live_files())
        self.assertTrue(self.acct(0)["check_ok"])

    def test_11_use_final_look_rejects_identity_anomalies_after_commit(self):
        """use 最后看一眼（说「切过去了」之前的那一关）：账已经记好、切换记录也清了，这时现场变成
        「登录记号没变、身份不对」的三种样子 —— 不能报「已切换到」；要照实说账记了、现在用的不是它；现场不去动。"""
        for mode in _ANOMALY_MODES:
            with self.subTest(mode=mode):
                self.reset_home()
                self.seed()  # 当前 B，切到 #1 A
                a_rt = self.pooled(0)["token"]["refresh_token"]
                real_clear = S.clear_journal
                tampered = {}

                def clear_then_tamper(_mode=mode, _rt=a_rt):
                    real_clear()
                    if "live" in tampered:
                        return
                    # 走到这里说明已经过了提交点：池里记着这次切换的编号，切换记录刚清掉
                    self.assertIn("last_txn", self.pool())
                    self.assertFalse(self.journal_exists())
                    self.assertTrue(S.is_login_of(self.live_files(), A))
                    _tamper_same_rt(self.home, _mode, orig_email=A, rt=_rt)
                    self.assertTrue(S.same_login(self.live_files(), self.acct(0)["files"]))
                    self.assertFalse(S.is_login_of(self.live_files(), A))
                    tampered["live"] = self.live_files()

                with mock.patch.object(S, "clear_journal", clear_then_tamper):
                    rc, out, err = self.call("use", "1")

                self.assertIn("live", tampered, "应当走到了提交之后清切换记录的那一步")
                self.assertEqual(rc, 1)
                self.assertNotIn("已切换到", out, "现场已经不是目标这个号的登录，不能说切过去了")
                self.assertNotIn("Traceback", err)
                self.assertIn("已经记了账", err)
                self.assertIn("别的程序改了", err)
                # 提交是算数的：账留着，池里 A 的记录是验证时那一份真的 A，没有被后来的怪样子带坏
                pool = self.pool()
                self.assertIn("last_txn", pool)
                self.assertIn("last_switch_at", pool)
                self.assertTrue(S.record_ok(pool["accounts"][0]))
                self.assertTrue(pool["accounts"][0]["check_ok"])
                self.assertNotEqual(pool["accounts"][0]["files"], tampered["live"])
                self.assertFalse(self.journal_exists())
                # 现场是别的程序后来改成的样子：不覆盖、不撤回
                self.assertEqual(self.live_files(), tampered["live"])

    def test_10_whitespace_tokens_not_counted_as_login_markers(self):
        """纯空白 refresh_token 不算登录记号（退化用 access_token）；refresh_token 与 access_token 都纯空白则 ident 为 unknown。"""
        # 1. 纯空白 refresh_token + 正常 access_token -> refresh=None，退化用 access_token 区分登录
        for ws in ("   ", "\t\n", " \r\n "):
            with self.subTest(ws=repr(ws)):
                c1 = cred(A, access="at-one", rt=ws)
                c2 = cred(A, access="at-two", rt=ws)
                c1_other_ws = cred(A, access="at-one", rt="\t ")
                raw1, raw2, raw1_b = json.dumps(c1), json.dumps(c2), json.dumps(c1_other_ws)

                t1 = S._tok(raw1)
                self.assertIsNone(t1["refresh"], "纯空白 refresh_token 不能当成有效刷新令牌")
                self.assertEqual(t1["access"], "at-one")
                self.assertTrue(S._secret(raw1).startswith("a:"))
                self.assertEqual(S.ident({LEGACY: raw1}), ("ok", A))
                self.assertFalse(S.same_login({LEGACY: raw1}, {LEGACY: raw2}))
                self.assertTrue(S.same_login({LEGACY: raw1}, {LEGACY: raw1_b}))

        # 2. 刷新令牌和访问令牌都纯空白 -> ident 返回 ("unknown", None)
        for rt_ws, at_ws in (("   ", "\t\n"), ("\t", "   "), ("", "  "), (" \n ", "")):
            with self.subTest(rt_ws=repr(rt_ws), at_ws=repr(at_ws)):
                c = {
                    "token": {"access_token": at_ws, "token_type": "Bearer", "refresh_token": rt_ws},
                    "auth_method": "consumer",
                    "id_token_email": A,
                }
                raw = json.dumps(c)
                tok = S._tok(raw)
                self.assertIsNone(tok["refresh"])
                self.assertIsNone(tok["access"])
                self.assertEqual(S.ident({LEGACY: raw}), ("unknown", None))


# ======================================================================== 乙5：导入两次调用之间核对

class ImportBetweenCallsBug5Test(Review2Base):
    """乙5：_import_login 在 login_status 与 query_usage 之间必须核对隔离副本；期间被换 C 再换回 U 须拦截。"""

    def test_01_import_login_blocks_swap_to_c_between_calls_and_restore_before_final_snap(self):
        """login_status 返回前把隔离副本换成 C，query_usage 中查 C(93%) 后换回 U：必须在 login_status 后拦截、抛 SwapError、不入池。"""
        self.seed()  # 池里只有 A、B，没有 U
        pool_before = self.read_bytes(self.pool_path)
        u_files = {LEGACY: json.dumps(cred(U, rt="rt-u-import"))}
        c_files = {LEGACY: json.dumps(cred(C, rt="rt-c-hijack"))}
        self.set_quota(**{U: {"gemini-weekly": 0.25}, C: {"gemini-weekly": 0.93}})

        real_ls = S.login_status
        real_usage = S.query_usage
        usage_called = {"n": 0}

        def swap_to_c_before_ls_returns(h=None):
            res = real_ls(h)
            if h is not None:
                # login_status 已经正常返回 ("in", U, ...)，在返回前把隔离目录换成 C
                self.assertEqual(res[0], "in")
                self.assertEqual(res[1], U)
                S.apply_exact(h, c_files)
            return res

        def query_c_then_restore_u(h=None):
            if h is not None:
                usage_called["n"] += 1
                # 如果 login_status 后的 same() 被删掉，这里会真实查到 C 的 93%，随后换回 U 骗过最后的 same()
                res = real_usage(h)
                S.apply_exact(h, u_files)
                return res
            return real_usage(h)

        # 1. 直接调 _import_login
        with mock.patch.object(S, "login_status", swap_to_c_before_ls_returns), \
                mock.patch.object(S, "query_usage", query_c_then_restore_u):
            with self.assertRaises(S.SwapError):
                S._import_login(u_files)

        self.assertEqual(usage_called["n"], 0, "login_status 后应立即拦下，不应再进入 query_usage")
        self.assertEqual(self.read_bytes(self.pool_path), pool_before)
        self.assertNotIn(U, self.emails())
        self.assertEqual(self.leftovers("iso-"), [])
        (direct_copy,) = self.leftovers("kept-iso-")
        _assert_kept_iso_files(self, direct_copy, c_files)

        # 2. 通过 add --from 端到端走同样场景
        src = os.path.join(self.home, "src_u_between")
        _write_auth_file(src, LEGACY, u_files[LEGACY])
        with mock.patch.object(S, "login_status", swap_to_c_before_ls_returns), \
                mock.patch.object(S, "query_usage", query_c_then_restore_u):
            rc, out, err = self.call("add", "--from", src)

        self.assertEqual(rc, 1)
        self.assertNotIn("Traceback", err)
        self.assertNotIn("已加入", out)
        self.assertEqual(usage_called["n"], 0)
        self.assertNotIn(U, self.emails())
        self.assertEqual(self.read_bytes(self.pool_path), pool_before)
        self.assertEqual(self.leftovers("iso-"), [])
        copies = set(self.leftovers("kept-iso-"))
        self.assertEqual(len(copies), 2)
        self.assertIn(direct_copy, copies)
        for name in copies:
            _assert_kept_iso_files(self, name, c_files)

    def test_02_import_login_between_calls_swap_never_corrupts_existing_u_quota(self):
        """池里已有 U（25%），add --from 导入 U 时两次调用之间换成 C(93%) 再换回 U：拦截、不把 U 改成 93%。"""
        self.set_live(cred(U, rt="rt-u-orig"))
        self.set_quota(**{U: {"gemini-weekly": 0.25}, C: {"gemini-weekly": 0.93}})
        self.run_swap("save")
        self.assertAlmostEqual(self.weekly(0), 0.25)
        u_before = copy.deepcopy(self.acct(0))
        pool_before = self.read_bytes(self.pool_path)

        u_files = {LEGACY: json.dumps(cred(U, access="updated", rt="rt-u-orig"))}
        c_files = {LEGACY: json.dumps(cred(C, rt="rt-c-hijack"))}
        src = os.path.join(self.home, "src_u_existing")
        _write_auth_file(src, LEGACY, u_files[LEGACY])

        real_ls = S.login_status
        real_usage = S.query_usage

        def swap_to_c_before_ls_returns(h=None):
            res = real_ls(h)
            if h is not None:
                S.apply_exact(h, c_files)
            return res

        def query_c_then_restore_u(h=None):
            res = real_usage(h)
            if h is not None:
                S.apply_exact(h, u_files)
            return res

        with mock.patch.object(S, "login_status", swap_to_c_before_ls_returns), \
                mock.patch.object(S, "query_usage", query_c_then_restore_u):
            rc, out, err = self.call("add", "--from", src)

        self.assertEqual(rc, 1)
        self.assertNotIn("Traceback", err)
        self.assertNotIn("已更新", out)
        self.assertEqual(self.read_bytes(self.pool_path), pool_before)
        self.assertEqual(self.acct(0), u_before)
        self.assertAlmostEqual(self.weekly(0), 0.25)
        self.assertEqual(self.leftovers("replaced-"), [])


# ======================================================================== 乙7：切走原号网络失败留底备份

class OutgoingNetBackupBug7Test(Review2Base):
    """乙7：切走已入池原号遇网络错误时，不覆盖池里文件；若现场比池里新则另存 replaced-* 备份，逐字节相同则不留备份。"""

    def _seed_a_and_u(self):
        """池里 #1 A（老登录），#2 U（新版登录 + session），现场在 A。"""
        self.set_live(cred(A))
        self.run_swap("save")
        self.run_swap("add", stdin=U + "\n")
        self.assertEqual(self.emails(), [A, U])
        self.assertEqual(self.live_email(), A)

    def _assert_switched_to_u(self):
        """真的切到了 U：现场正好是池里 U 的那组文件（令牌是 U 的那一次登录，A 的文件一个不剩），账记了，切换记录清了。"""
        u = self.acct(1)
        self.assertEqual(u["email"], U)
        self.assertEqual(self.live_files(), u["files"])
        self.assertEqual(set(self.live_files()), {UNIFIED, SESSION})
        self.assertFalse(self.exists(LEGACY), "A 的老令牌文件已经从现场拿走")
        self.assertTrue(u["check_ok"])
        self.assertIn("last_txn", self.pool())
        self.assertIn("last_switch_at", self.pool())
        self.assertFalse(self.journal_exists())

    def test_01_outgoing_net_error_with_newer_access_token_backs_up_live_verbatim(self):
        """现场 A 的访问令牌比池里新，切向 U 时原号查额度遇网络错误：退出 0、切到 U、池中 A 逐字节不变、多 1 份 replaced-* 备份。"""
        self._seed_a_and_u()
        a_pool_files_before = copy.deepcopy(self.acct(0)["files"])
        a_rt = self.pooled(0)["token"]["refresh_token"]

        # 现场 A 刷出了更新的访问令牌（同一次登录）
        self.set_live(cred(A, access="latest-refreshed-token", rt=a_rt))
        live_before = copy.deepcopy(self.live_files())
        self.assertNotEqual(live_before, a_pool_files_before)
        self.assertTrue(S.same_login(live_before, a_pool_files_before))

        self.set_behavior({
            "per_email": {
                A: {"usage_stderr": "dial tcp 127.0.0.1:40123: i/o timeout", "usage_exit_code": 1},
            }
        })
        baks_before = self.leftovers("replaced-")

        r = self.run_swap("use", "2")

        self._assert_switched_to_u()
        self.assertIn("另存到", r.stdout)
        # 池里 A 的 files 逐字节不变，不标 broken，check_ok=False
        self.assertEqual(self.acct(0)["files"], a_pool_files_before)
        self.assertFalse(self.acct(0).get("broken"))
        self.assertFalse(self.acct(0)["check_ok"])
        self.assertEqual(self.acct(0)["last_kind"], "other")
        # replaced-* 备份增加 1 份且逐字节包含现场最新文件
        baks_after = self.leftovers("replaced-")
        self.assertEqual(len(baks_after), len(baks_before) + 1)
        new_bak = [n for n in baks_after if n not in baks_before][0]
        bak_path = os.path.join(self.data_dir, new_bak)
        self.assertEqual(stat.S_IMODE(os.stat(bak_path).st_mode), 0o600)
        with open(bak_path, encoding="utf-8") as f:
            bak_data = json.load(f)
        self.assertEqual(bak_data["files"], live_before)
        self.assertIn(bak_path, r.stdout, "提示里说的备份路径要就是真留下的那一份")

    def test_02_outgoing_net_error_with_migrated_unified_and_new_scope_backs_up_live(self):
        """现场 A 迁移到了新版主文件并多了新 scope，切向 U 时原号遇网络错误：池中 A 逐字节不变，备份完整包含新版文件与新 scope。"""
        self._seed_a_and_u()
        a_pool_files_before = copy.deepcopy(self.acct(0)["files"])
        a_rt = self.pooled(0)["token"]["refresh_token"]

        # 现场 A 已迁移到 UNIFIED + SESSION + 新 SCOPE（保持同一 refresh_token）
        self.set_live(cred(A, access="migrated-v2", unified=True, rt=a_rt), rel=UNIFIED)
        self.put(SESSION, "sess-payload")
        self.put(SCOPE, "scope-migrated-v2")
        live_before = copy.deepcopy(self.live_files())
        self.assertEqual(sorted(live_before), sorted([UNIFIED, SESSION, SCOPE]))
        self.assertTrue(S.same_login(live_before, a_pool_files_before))

        self.set_behavior({
            "per_email": {
                A: {"usage_stderr": "network unreachable", "usage_exit_code": 1},
            }
        })
        baks_before = self.leftovers("replaced-")

        self.run_swap("use", "2")

        self._assert_switched_to_u()
        self.assertFalse(self.exists(SCOPE), "A 的新 scope 已经从现场拿走了：它只剩备份里这一份")
        self.assertEqual(self.acct(0)["files"], a_pool_files_before, "未验证的新版文件与新 scope 不能覆盖进池")
        self.assertFalse(self.acct(0).get("broken"))
        baks_after = self.leftovers("replaced-")
        self.assertEqual(len(baks_after), len(baks_before) + 1)
        new_bak = [n for n in baks_after if n not in baks_before][0]
        with open(os.path.join(self.data_dir, new_bak), encoding="utf-8") as f:
            bak_data = json.load(f)
        self.assertEqual(bak_data["files"], live_before)

    def test_03_outgoing_net_error_when_live_matches_pool_byte_for_byte_creates_no_backup(self):
        """现场与池里 A 逐字节完全相同时，切走遇网络错误：退出 0、切到 U、池中 A 不变、且不留 replaced-* 备份。"""
        self._seed_a_and_u()
        a_pool_files_before = copy.deepcopy(self.acct(0)["files"])
        self.assertEqual(self.live_files(), a_pool_files_before)

        self.set_behavior({
            "per_email": {
                A: {"usage_stderr": "dial tcp 127.0.0.1:40123: i/o timeout", "usage_exit_code": 1},
            }
        })

        r = self.run_swap("use", "2")

        self._assert_switched_to_u()
        self.assertNotIn("另存到", r.stdout)
        self.assertEqual(self.acct(0)["files"], a_pool_files_before)
        self.assertFalse(self.acct(0).get("broken"))
        self.assertFalse(self.acct(0)["check_ok"])
        self.assertEqual(self.leftovers("replaced-"), [], "现场和池里逐字节一样时不应留多余 replaced-* 备份")

    def test_04_outgoing_auth_error_with_newer_live_copy_also_backs_it_up(self):
        """「没验证成」不只是网络错误：切走时原号查额度被明确拒绝（登录失效）、现场又比池里新 ——
        同样池不更新、现场那份另存一份再切；这时原号要标失效。"""
        self._seed_a_and_u()
        a_pool_files_before = copy.deepcopy(self.acct(0)["files"])
        a_rt = self.pooled(0)["token"]["refresh_token"]
        self.set_live(cred(A, access="latest-before-revoke", rt=a_rt))
        self.put(SCOPE, "scope-written-after-save")
        live_before = copy.deepcopy(self.live_files())
        self.assertNotEqual(live_before, a_pool_files_before)
        self.set_behavior({
            "per_email": {
                A: {"usage_stdout": '{"status":"ERROR"}\n',
                    "usage_stderr": 'oauth2: "invalid_grant" "Token has been expired or revoked."',
                    "usage_exit_code": 1},
            }
        })

        r = self.run_swap("use", "2")

        self._assert_switched_to_u()
        self.assertEqual(self.acct(0)["files"], a_pool_files_before, "没验证成的现场不能收进池")
        self.assertTrue(self.acct(0).get("broken"), "这一次是明确的登录失效，要照实标上")
        self.assertFalse(self.acct(0)["check_ok"])
        self.assertEqual(self.acct(0)["last_kind"], "auth")
        baks = self.leftovers("replaced-")
        self.assertEqual(len(baks), 1)
        self.assertEqual(self.backup(baks[0])["files"], live_before)
        self.assertIn(os.path.join(self.data_dir, baks[0]), r.stdout)

    def test_05_switch_does_not_go_ahead_when_the_backup_cannot_be_written(self):
        """「另存一份备份再切」是有先后的：备份写不出来（磁盘满）就不能接着切 —— 否则现场那份新的就真没了。"""
        self._seed_a_and_u()
        a_pool_files_before = copy.deepcopy(self.acct(0)["files"])
        a_rt = self.pooled(0)["token"]["refresh_token"]
        self.set_live(cred(A, access="latest-refreshed-token", rt=a_rt))
        self.put(SCOPE, "scope-written-after-save")
        live_before = copy.deepcopy(self.live_files())
        self.set_behavior({
            "per_email": {
                A: {"usage_stderr": "dial tcp 127.0.0.1:40123: i/o timeout", "usage_exit_code": 1},
            }
        })
        asked = []

        def no_space(files, why, **extra):
            asked.append(copy.deepcopy(files))
            raise OSError(28, "No space left on device")

        with mock.patch.object(S, "backup_files", no_space):
            rc, out, err = self.call("use", "2")

        self.assertEqual(asked, [live_before], "要另存的就是现场这一份，而且只试了这一次")
        self.assertEqual(rc, 1)
        self.assertNotIn("Traceback", err)
        self.assertNotIn("已切换", out)
        self.assertNotIn("另存到", out, "没存成就不能说另存到了哪里")
        self.assertEqual(self.live_files(), live_before, "备份没留成，现场这份较新的副本一个字节都不能动")
        self.assertFalse(self.journal_exists())
        self.assertEqual(self.acct(0)["files"], a_pool_files_before)
        self.assertFalse(self.acct(0).get("broken"))
        self.assertNotIn("last_switch_at", self.pool())
        self.assertNotIn("last_txn", self.pool())
        self.assertEqual(self.leftovers("replaced-"), [])


# ======================================================================== 乙8：隔离目录保护与改名失败

class IsolatedKeepProtectionBug8Test(_IdentityBase):
    """乙8：隔离副本从调用 agy 起即受保护；查后存前中断/出错留 kept-iso-*；改名失败报路径且不被 cleanup_stale 删。"""

    def _fail_at(self, hook: str, exc_cls, *, nth: int = 1):
        """在指定位置注入一次异常，返回可以 with 的 mock。位置：
        - "login_status_return" / "query_usage_return"：真的让假 agy 在临时目录里跑完（该刷新的已经刷新），
          在结果返回给调用方的那一刻出事（Ctrl-C 正好落在 agy 刚跑完的时候）；
        - "_iso_same"：第 nth 次核对临时目录时出事；
        - "record_check" / "save_pool"：记账、存池时出事。"""
        if hook in ("login_status_return", "query_usage_return"):
            name = hook[: -len("_return")]
            real = getattr(S, name)

            def after_real(h=None):
                real(h)
                if h is not None:
                    raise exc_cls("injected right after agy returned")
                raise AssertionError("这些用例里不该在现场调 agy")

            return mock.patch.object(S, name, after_real)
        if hook == "_iso_same":
            real_same = S._iso_same
            seen = {"n": 0}

            def fail_nth(iso, email, files):
                seen["n"] += 1
                if seen["n"] == nth:
                    raise exc_cls("injected at _iso_same")
                return real_same(iso, email, files)

            return mock.patch.object(S, "_iso_same", fail_nth)
        return mock.patch.object(S, hook, side_effect=exc_cls(f"injected at {hook}"))

    def _assert_kept_copy(self, access: str, why: str):
        """临时目录没被删：改名成了 kept-iso-*，里面带着留存记号，令牌是指定的那一版。"""
        self.assertEqual(self.leftovers("iso-"), [])
        kept = self.leftovers("kept-iso-")
        self.assertEqual(len(kept), 1, f"{why}：必须保留 kept-iso-*")
        kept_dir = os.path.join(self.data_dir, kept[0])
        self.assertTrue(os.path.isfile(os.path.join(kept_dir, S.KEEP_MARK)), "必须写入 .agyswap-keep 记号")
        with open(os.path.join(kept_dir, LEGACY), encoding="utf-8") as f:
            tok = json.load(f)
        self.assertEqual(tok["token"]["access_token"], access, f"{why}：留下的得是 agy 跑过之后的那一份")
        return tok

    def test_01_query_account_interrupt_and_oserror_before_save_keep_refreshed_dir(self):
        """query_account：从调 agy 那一刻起到存进池之前，哪一步出事（agy 刚返回 / 核对临时目录 / 记账 / 存池），
        刷新过的临时目录都要留成 kept-iso-*。Ctrl-C 和 OSError 都试。"""
        for hook_name in ("query_usage_return", "_iso_same", "record_check", "save_pool"):
            for exc_cls in (KeyboardInterrupt, OSError):
                with self.subTest(hook=hook_name, exc=exc_cls.__name__):
                    self.reset_home()
                    self.seed()
                    pool_before = self.read_bytes(self.pool_path)
                    a_rt = self.pooled(0)["token"]["refresh_token"]
                    # 确认池里 A 当前 access_token 是 "ok+r"，隔离查询成功后会刷新成 "ok+r+r"
                    self.assertEqual(self.pooled(0)["token"]["access_token"], "ok+r")

                    with self._fail_at(hook_name, exc_cls):
                        with self.assertRaises(exc_cls):
                            S.query_account(S.load_pool(), 0)

                    self.assertEqual(self.read_bytes(self.pool_path), pool_before)
                    tok = self._assert_kept_copy("ok+r+r", f"{hook_name} 处抛出 {exc_cls.__name__}")
                    self.assertEqual(tok["id_token_email"], A)
                    self.assertEqual(tok["token"]["refresh_token"], a_rt)

    def test_02_import_login_interrupt_and_oserror_before_save_keep_refreshed_dir(self):
        """_import_login：从第一次调 agy（login --status）起到存进池之前，哪一步出事，临时目录都要留成 kept-iso-*。
        login --status 不刷新令牌，那两处留下的是原样；查过额度之后留下的是刷新过的。"""
        spots = (
            ("login_status_return", 1, "ok"),   # 第一次调 agy 刚返回
            ("_iso_same", 1, "ok"),             # login --status 之后的那次核对
            ("query_usage_return", 1, "ok+r"),  # 查额度（已刷新）刚返回
            ("_iso_same", 2, "ok+r"),           # 查额度之后的那次核对
            ("record_check", 1, "ok+r"),
            ("save_pool", 1, "ok+r"),
        )
        for hook_name, nth, access in spots:
            for exc_cls in (KeyboardInterrupt, OSError):
                with self.subTest(hook=hook_name, nth=nth, exc=exc_cls.__name__):
                    self.reset_home()
                    self.seed()
                    pool_before = self.read_bytes(self.pool_path)
                    c_files = {LEGACY: json.dumps(cred(C, access="ok", rt="rt-c-keep"))}

                    with self._fail_at(hook_name, exc_cls, nth=nth):
                        with self.assertRaises(exc_cls):
                            S._import_login(c_files)

                    self.assertEqual(self.read_bytes(self.pool_path), pool_before)
                    self.assertNotIn(C, self.emails())
                    tok = self._assert_kept_copy(access, f"_import_login 在第 {nth} 次 {hook_name} 处抛出 {exc_cls.__name__}")
                    self.assertEqual(tok["id_token_email"], C)
                    self.assertEqual(tok["token"]["refresh_token"], "rt-c-keep")

    def test_03_rename_failure_reports_path_marks_keep_and_survives_cleanup_stale(self):
        """改名失败时：stderr 明确说出原 iso-* 路径、原目录仍在且带 .agyswap-keep；即使过期 cleanup_stale 也不删它（有创建证明且无留存记号的过期 iso-* 会被删）。"""
        for entry in ("query_account", "_import_login"):
            with self.subTest(entry=entry):
                self.reset_home()
                self.seed()
                real_rename = os.rename
                renames = []
                pool_raw, live = self.pool_bytes(), self.live_files()
                self.clear_calls()

                def fail_iso_rename(src, dst):
                    if os.path.basename(src).startswith("iso-"):
                        renames.append((src, dst))
                        raise OSError(18, "Invalid cross-device link")
                    return real_rename(src, dst)

                err_buf = io.StringIO()
                with contextlib.redirect_stderr(err_buf), \
                        mock.patch.object(S.os, "rename", side_effect=fail_iso_rename), \
                        mock.patch.object(S, "record_check", side_effect=OSError(28, "disk full")):
                    with self.assertRaisesRegex(OSError, "disk full"):
                        if entry == "query_account":
                            S.query_account(S.load_pool(), 0)
                        else:
                            S._import_login({LEGACY: json.dumps(cred(C, access="ok", rt="rt-c-ren"))})

                stderr_text = err_buf.getvalue()
                self.assertEqual(self.leftovers("kept-iso-"), [])
                isos = self.leftovers("iso-")
                self.assertEqual(len(isos), 1, "改名失败后原 iso-* 目录必须留在原处")
                iso_dir = os.path.join(self.data_dir, isos[0])
                self.assertEqual(renames, [(iso_dir, os.path.join(self.data_dir, "kept-" + isos[0]))])
                self.assertEqual(self.home_calls(), [])
                self.assertEqual(self.iso_calls(), [["usage", "--json"]] if entry == "query_account"
                                 else [["login", "--status"], ["usage", "--json"]])
                self.assertIn(iso_dir, stderr_text, "stderr 必须明确说出原 iso-* 目录路径")
                self.assertTrue(os.path.isfile(os.path.join(iso_dir, S.KEEP_MARK)), "原 iso-* 目录里必须已有 .agyswap-keep 记号")

                # 确认里面确实有刷新后的最新令牌
                with open(os.path.join(iso_dir, LEGACY), encoding="utf-8") as f:
                    tok = json.load(f)
                expected_at = "ok+r+r" if entry == "query_account" else "ok+r"
                self.assertEqual(tok["token"]["access_token"], expected_at)

                # 把该目录拨到很久以前，再建一个不带 .agyswap-keep 的过期对照组 iso-*
                plain_iso = self.make_cleanup_iso({LEGACY: json.dumps(tok)})
                os.utime(iso_dir, (1, 1))
                kept_files = S.snapshot(iso_dir).files

                S.cleanup_stale()

                self.assertTrue(os.path.isdir(iso_dir), "带 .agyswap-keep 的过期 iso-* 绝不能被 cleanup_stale 删掉")
                self.assertEqual(S.snapshot(iso_dir).files, kept_files)
                self.assertFalse(os.path.exists(plain_iso), "对照：有创建证明、无留存记号且过期的目录必须清掉")
                self.assertEqual(self.pool_bytes(), pool_raw)
                self.assertEqual(self.live_files(), live)
                self.assertFalse(self.journal_exists())

    # 这条当初是照规矩写出来的失败用例（复查测试时发现的代码问题）：isolated_home 收尾时「先放留存记号、再改名」
    # 写在同一个 try 里，记号文件写不出来（磁盘满 —— 这恰好也是存池最常见的失败原因）就连改名都没试，
    # 目录既没有记号、名字也还是 iso-*，过了 30 分钟被自己的 cleanup_stale 删掉。现在两步分开做了，这条是它的回归测试。
    def test_05_unsaved_copy_survives_cleanup_even_if_keep_mark_cannot_be_written(self):
        """磁盘满：存池失败，留存记号也写不出来 —— 这份刷新过、还没存进池的副本，过期之后也不能被清理掉。"""
        self.seed()
        pool_before = self.read_bytes(self.pool_path)
        real_open = builtins.open

        def no_space_for_mark(path, *a, **kw):
            if os.path.basename(os.fspath(path)) == S.KEEP_MARK:
                raise OSError(28, "No space left on device")
            return real_open(path, *a, **kw)

        with contextlib.redirect_stderr(io.StringIO()), \
                mock.patch.object(S, "save_pool", side_effect=OSError(28, "No space left on device")), \
                mock.patch("builtins.open", no_space_for_mark):
            with self.assertRaises(OSError):
                S.query_account(S.load_pool(), 0)

        self.assertEqual(self.read_bytes(self.pool_path), pool_before)
        left = self.leftovers("iso-") + self.leftovers("kept-iso-")
        self.assertEqual(len(left), 1, "没存进池的副本当场应当还在")
        copy_dir = os.path.join(self.data_dir, left[0])
        with open(os.path.join(copy_dir, LEGACY), encoding="utf-8") as f:
            self.assertEqual(json.load(f)["token"]["access_token"], "ok+r+r")

        os.utime(copy_dir, (1, 1))  # 拨到很久以前：早就过了清理期限
        S.cleanup_stale()

        self.assertTrue(os.path.isdir(copy_dir), "还没存好的副本不能被过期清理删掉")
        self.assertTrue(os.path.isfile(os.path.join(copy_dir, LEGACY)))

    def test_04_normal_success_and_explicit_failures_leave_no_kept_or_iso_dirs(self):
        """正常查成功以及明确没查成（网络失败 / 认证失败 / 导入失败），都不留 kept-iso-* 也不留 iso-*。"""
        # 1. query_account：正常查成功
        self.seed()
        self.assertEqual(self.pooled(0)["token"]["access_token"], "ok+r")
        q_ok = S.query_account(S.load_pool(), 0)
        self.assertIsNotNone(q_ok.usage)
        self.assertEqual(self.leftovers("kept-iso-"), [])
        self.assertEqual(self.leftovers("iso-"), [])
        # 临时目录可以删，是因为里面刷新过的那一份已经存进池了
        self.assertEqual(self.pooled(0)["token"]["access_token"], "ok+r+r")

        # 2. query_account：网络失败与认证失败
        for access, expected_kind in (("NET", "other"), ("REVOKED", "auth"), ("BAD", "auth")):
            with self.subTest(entry="query_account", access=access):
                self.reset_home()
                self.seed()
                self.set_pooled(0, cred(A, access=access))
                q = S.query_account(S.load_pool(), 0)
                self.assertIsNone(q.usage)
                self.assertEqual(q.kind, expected_kind)
                self.assertEqual(self.leftovers("kept-iso-"), [])
                self.assertEqual(self.leftovers("iso-"), [])

        # 3. _import_login：正常导入成功
        self.reset_home()
        self.seed()
        email, _msg = S._import_login({LEGACY: json.dumps(cred(C))})
        self.assertEqual(email, C)
        self.assertEqual(self.leftovers("kept-iso-"), [])
        self.assertEqual(self.leftovers("iso-"), [])
        self.assertEqual(self.emails(), [A, B, C])
        self.assertEqual(self.pooled(2)["token"]["access_token"], "ok+r", "存进池的得是验证时刷新过的那一份")
        self.assertTrue(self.acct(2)["check_ok"])

        # 4. _import_login：网络失败 / 认证失败 / login_status 失败
        for access in ("NET", "REVOKED", "BAD"):
            with self.subTest(entry="_import_login", access=access):
                self.reset_home()
                self.seed()
                with self.assertRaises(S.SwapError):
                    S._import_login({LEGACY: json.dumps(cred(C, access=access))})
                self.assertEqual(self.leftovers("kept-iso-"), [])
                self.assertEqual(self.leftovers("iso-"), [])


# ======================================================================== 丁5：未入池原号落盘失败不得提前报已存

class UnsavedOutgoingMsgOrderBugD5Test(Review2Base):
    """丁5：切走未入池原号时，必须等 save_pool 成功落盘后才能输出「已先存为 #N」。"""

    def _seed_au_with_unsaved_c_live(self):
        self.set_live(cred(A))
        self.run_swap("save")
        self.run_swap("add", stdin=U + "\n")
        self.assertEqual(self.emails(), [A, U])
        self.set_live(cred(C))

    def test_d5_save_pool_failure_does_not_print_saved_message(self):
        """安置未入池原号 C 的那次 save_pool 抛 OSError：退出码 1、不出现「已先存为 #」、池无 C、现场仍 C、无记录。"""
        self._seed_au_with_unsaved_c_live()
        pool_before = self.read_bytes(self.pool_path)
        real_save = S.save_pool
        hits = {"n": 0}

        def fail_when_saving_c(pool):
            if any(a.get("email") == C for a in pool.get("accounts", [])):
                hits["n"] += 1
                raise OSError(28, "No space left on device")
            return real_save(pool)

        with mock.patch.object(S, "save_pool", fail_when_saving_c):
            rc, out, err = self.call("use", "2")

        self.assertEqual(hits["n"], 1, "应精确拦截到安置原号 C 时的 save_pool 调用")
        self.assertEqual(rc, 1)
        self.assertNotIn("已先存为 #", out)
        self.assertNotIn("已先存为 #", err)
        self.assertNotIn("已切换", out)
        self.assertNotIn("Traceback", err)
        self.assertEqual(self.emails(), [A, U], "存盘失败后账号池里不能有 C")
        self.assertEqual(self.read_bytes(self.pool_path), pool_before)
        self.assertEqual(self.live_email(), C, "现场必须仍保持为 C")
        self.assertFalse(self.journal_exists(), "还没开始切换，不应留下切换记录")
        self.assertNotIn("last_switch_at", self.pool())

    def test_d5_normal_unsaved_outgoing_prints_saved_as_3_and_switches(self):
        """对照正常情况：不注入错误时，stdout 包含「已先存为 #3」，池里保存 C，现场切到 U。"""
        self._seed_au_with_unsaved_c_live()

        r = self.run_swap("use", "2")

        self.assertIn("已先存为 #3", r.stdout)
        self.assertEqual(self.emails(), [A, U, C])
        self.assertEqual(self.live_email(), U)
        self.assertFalse(self.journal_exists())
        self.assertIn("last_switch_at", self.pool())


# ======================================================================== 丁7：异常额度数字与历史非有限额度迁移

class AbnormalQuotaAndOldMigrationBugD7Test(Review2Base):
    """丁7：400 位超大整数额度不溢出；0.2.0/0.3.0 写入 NaN/Infinity 的旧池可只读查看、平滑升级且只留 1 份备份。"""

    def test_d7_400_digit_integer_quota_does_not_overflow_and_shows_question_mark(self):
        """400 位整数额度：list 返回 0、无 Traceback/OverflowError、池里 remaining 为 None、表格显示 ?。"""
        self.set_live(cred(A))
        self.run_swap("save")
        self.set_behavior({"raw_fractions": {"gemini-5h": "9" * 400}})

        r = self.run_swap("list")

        self.assertNotIn("Traceback", r.stderr)
        self.assertNotIn("OverflowError", r.stderr)
        self.assertIsNone(self.acct(0)["usage"]["buckets"]["gemini-5h"]["remaining"])

        # 找到 A 所在表格行，确认 Gemini 5h 这一列显示为 ?
        rows = [ln for ln in r.stdout.splitlines() if A in ln]
        self.assertEqual(len(rows), 1, f"应在 list 表格中找到 A 的那一行，实际输出：\n{r.stdout}")
        tokens = rows[0].split()
        email_pos = tokens.index(A)
        self.assertEqual(tokens[email_pos + 1], "?", f"Gemini 5h 列应显示 ?，实际行：{rows[0]!r}")

        # 同时核对 --cached --json 输出严格合法 JSON 且 remaining 为 None
        r_json = self.run_swap("list", "--cached", "--json")
        data = _strict_json_loads(r_json.stdout)
        self.assertIsNone(data["accounts"][0]["usage"]["buckets"]["gemini-5h"]["remaining"])

    def _assert_old_nan_inf_migration(self, rev: str, expected_old_ver: int, label: str):
        """用真实旧版本（0.2.0 或 0.3.0）写进 NaN/Infinity 额度的旧池，验证 0.5 只读查看、升级和切换全流程。"""
        old_py = _extract_old_version(self.home, rev, label)
        if old_py is not None:
            self.set_live(cred(A))
            _run_old_version(self, old_py, label, "save")
            src_u, _ = _make_source_dir(self.home, f"src_u_{label}", UNIFIED, cred(U, unified=True))
            # 让旧版本 add --from 查 U 时写入 NaN 和 Infinity（1e309）
            self.set_behavior({"raw_fractions": {"gemini-5h": "NaN", "gemini-weekly": "1e309"}})
            _run_old_version(self, old_py, label, "add", "--from", src_u)
        else:
            os.makedirs(self.data_dir, mode=0o700, exist_ok=True)
            self.set_live(cred(A))
            old_pool = {
                "version": expected_old_ver,
                "accounts": [
                    {"email": A, "files": {LEGACY: json.dumps(cred(A))}, "saved_at": S.now_iso()},
                    {
                        "email": U,
                        "files": {UNIFIED: json.dumps(cred(U, unified=True))},
                        "saved_at": S.now_iso(),
                        "usage": {
                            "at": S.now_iso(),
                            "buckets": {
                                "gemini-5h": {"remaining": float("nan"), "reset": "2099-01-01T00:00:00Z"},
                                "gemini-weekly": {"remaining": float("inf"), "reset": "2099-01-01T00:00:00Z"},
                            },
                        },
                    },
                ],
            }
            with open(self.pool_path, "w", encoding="utf-8") as f:
                json.dump(old_pool, f, allow_nan=True)
            os.chmod(self.pool_path, 0o600)

        # 恢复正常假 agy 行为，并确认旧池原始字节里确实写进了 NaN 和 Infinity
        self.set_behavior(None)
        raw_old = self.read_bytes(self.pool_path)
        self.assertIn(b"NaN", raw_old, f"{label} 旧池原始字节中应真的写进了 NaN")
        self.assertIn(b"Infinity", raw_old, f"{label} 旧池原始字节中应真的写进了 Infinity")
        self.assertEqual(json.loads(raw_old.decode("utf-8"))["version"], expected_old_ver)

        # 1. 0.5 list --cached --json：退出码 0、严格合法 JSON、非法额度洗成 null、不改旧池、不产生升级备份
        r_cached = self.run_swap("list", "--cached", "--json")
        self.assertNotIn("Traceback", r_cached.stderr)
        cached_data = _strict_json_loads(r_cached.stdout)
        self.assertEqual(cached_data["accounts"][1]["email"], U)
        u_cached_bk = cached_data["accounts"][1]["usage"]["buckets"]
        self.assertIsNone(u_cached_bk["gemini-5h"]["remaining"])
        self.assertIsNone(u_cached_bk["gemini-weekly"]["remaining"])
        self.assertEqual(self.read_bytes(self.pool_path), raw_old, "list --cached --json 不得改动旧池文件")
        self.assertEqual(self.leftovers("accounts.json.before-"), [], "只读命令不得产生升级备份")

        # 2. 0.5 list：退出码 0、升级到 POOL_VERSION=5、非法数字洗成 None、产生恰好 1 份逐字节等于旧池的备份
        r_list = self.run_swap("list")
        self.assertNotIn("Traceback", r_list.stderr)
        upgraded = _strict_json_loads(self.read_bytes(self.pool_path).decode("utf-8"))
        self.assertEqual(upgraded["version"], S.POOL_VERSION)
        u_upgraded_bk = upgraded["accounts"][1]["usage"]["buckets"]
        self.assertIsNone(u_upgraded_bk["gemini-5h"]["remaining"])
        self.assertIsNone(u_upgraded_bk["gemini-weekly"]["remaining"])

        baks_after_list = self.leftovers("accounts.json.before-")
        self.assertEqual(len(baks_after_list), 1, "首次升级应产生恰好 1 份 accounts.json.before-* 备份")
        self.assertTrue(baks_after_list[0].startswith(f"accounts.json.before-{S.VERSION}-"))
        bak_path = os.path.join(self.data_dir, baks_after_list[0])
        self.assertEqual(self.read_bytes(bak_path), raw_old, "升级备份必须逐字节等于旧池")
        self.assertEqual(stat.S_IMODE(os.stat(bak_path).st_mode), 0o600)

        # 3. 0.5 use 2：退出码 0、成功切到 U、全过程升级备份仍然只有 1 份
        r_use = self.run_swap("use", "2")
        self.assertNotIn("Traceback", r_use.stderr)
        self.assertEqual(self.live_email(), U)
        baks_after_use = self.leftovers("accounts.json.before-")
        self.assertEqual(baks_after_use, baks_after_list, "升级后继续 use 不得再额外生成升级备份")
        self.assertEqual(self.read_bytes(bak_path), raw_old)

    def test_d7_020_pool_with_nan_and_infinity_migrates_cleanly(self):
        """真实 0.2.0 写入 NaN/Infinity 的旧池：--cached --json → list 升级 → use 切换全程只留 1 份备份。"""
        self._assert_old_nan_inf_migration(REV_020, 2, "020")

    def test_d7_030_pool_with_nan_and_infinity_migrates_cleanly(self):
        """真实 0.3.0 写入 NaN/Infinity 的旧池：--cached --json → list 升级 → use 切换全程只留 1 份备份。"""
        self._assert_old_nan_inf_migration(REV_030, 3, "030")

    def test_d7_save_pool_checks_serializable_before_creating_upgrade_backup(self):
        """PLAN-0.5：先确认新内容写得出来再去另存旧池；序列化失败时不得白留 accounts.json.before-* 备份。"""
        os.makedirs(self.data_dir, mode=0o700, exist_ok=True)
        self.set_live(cred(A))
        self.write_pool({
            "version": 2,
            "accounts": [{"email": A, "files": {LEGACY: json.dumps(cred(A))}, "saved_at": S.now_iso()}],
        })
        raw_old = self.read_bytes(self.pool_path)

        pool = S.load_pool()
        self.assertTrue(pool.get("_migrated"))
        pool["unserializable"] = float("nan")
        with self.assertRaises(S.SwapError):
            S.save_pool(pool)

        self.assertEqual(self.read_bytes(self.pool_path), raw_old)
        self.assertEqual(self.leftovers("accounts.json.before-"), [], "序列化失败时不能提前留下升级备份")


# ======================================================================== 丁8：拒绝更新版本的账号池格式

class NewerPoolVersionBugD8Test(Review2Base):
    """丁8：账号池 version 高于 S.POOL_VERSION（5）时，所有命令必须拒绝读写、池文件逐字节不变、不生成升级备份。"""

    def _seed_newer_pool(self, version: int, extra: dict | None = None) -> bytes:
        self.seed()
        # 把当前号 B 额度设成 0，确保若 auto --once 未拒绝就会真的尝试改写池和切号
        self.set_quota(**{B: {"gemini-5h": 0}, A: {"gemini-weekly": 0.9}})
        pool = self.pool()
        pool["version"] = version
        pool["_future"] = "keep"
        if extra:
            pool.update(extra)
        self.write_pool(pool)
        return self.read_bytes(self.pool_path)

    def test_d8_all_commands_refuse_newer_pool_version_and_keep_bytes_untouched(self):
        """version = POOL_VERSION + 1（6）带未知字段时，全部 9 个命令均拒绝、无 Traceback、池文件逐字节不变、无升级备份。"""
        raw_before = self._seed_newer_pool(S.POOL_VERSION + 1)
        src_c, src_file = _make_source_dir(self.home, "src_c_d8", LEGACY, cred(C))
        src_before = self.read_bytes(src_file)

        commands = [
            ("list", "--cached"),
            ("list",),
            ("list", "-r"),
            ("save",),
            ("add", "--from", src_c),
            ("use", "1"),
            ("rm", "1", "-y"),
            ("status",),
            ("auto", "--once"),
        ]
        for cmd in commands:
            with self.subTest(cmd=cmd):
                r = self.run_swap(*cmd, ok=False)
                self.assertNotIn("Traceback", r.stderr, f"{cmd} 不应输出 Traceback")
                self.assertIn("更新版本", r.stderr, f"{cmd} 应提示账号池来自更新版本")
                self.assertEqual(self.read_bytes(self.pool_path), raw_before, f"{cmd} 不得改动新版本池文件的任何字节")
                self.assertEqual(self.leftovers("accounts.json.before-"), [], f"{cmd} 不得产生升级备份")
                self.assertEqual(self.live_email(), B, f"{cmd} 不得切换当前现场登录")

        self.assertEqual(self.read_bytes(src_file), src_before, "add --from 被拒时也不得改动来源目录")

    def test_d8_far_future_version_8_preserves_unknown_fields(self):
        """version = 8 且含多个未知顶层字段时，读写命令同样全部拒绝，未知字段与版本号完好保留。"""
        raw_before = self._seed_newer_pool(8, extra={"_opaque": {"nested": [1, 2]}})

        for cmd in (
            ("list", "--cached"),
            ("list",),
            ("save",),
            ("use", "1"),
            ("status",),
            ("auto", "--once"),
        ):
            with self.subTest(cmd=cmd):
                r = self.run_swap(*cmd, ok=False)
                self.assertNotIn("Traceback", r.stderr)
                self.assertIn("更新版本", r.stderr)
                self.assertEqual(self.read_bytes(self.pool_path), raw_before)
                self.assertEqual(self.leftovers("accounts.json.before-"), [])

        after = self.pool()
        self.assertEqual(after["version"], 8)
        self.assertEqual(after["_future"], "keep")
        self.assertEqual(after["_opaque"], {"nested": [1, 2]})


# ======================================================================== 丙6：其他服务的认证错误不能误判为主账号失效

class ClassifyErrorBugC6Test(Review2Base):
    """丙6：服务标签不替含糊的反证背书，第三方不能把主账号标失效。"""

    def test_c6_only_explicit_foreign_objects_exempt_auth_warnings(self):
        """明确登录对象和普通网络错误是 other；只有标签的认证提示是 error。"""
        cases = [
            ("github_not_signed_in", "Not signed in to github.com.", "other"),
            ("mcp_not_signed_in", "not signed in to MCP server git", "other"),
            ("mcp_401", "MCP server: 401 Unauthorized", "error"),
            ("mcp_expired_or_revoked", "network timeout; MCP credentials are expired or revoked", "error"),
            ("mcp_unauthenticated", "not signed in to MCP server git; UNAUTHENTICATED", "error"),
            (
                "real_binary_https_credentials",
                "the remote rejected the stored HTTPS credentials; they may be expired or revoked.",
                "error",
            ),
            ("gitlab_401", "gitlab API returned 401 Unauthorized", "error"),
            ("gitlab_expired", "gitlab token has expired or revoked", "error"),
            ("repository_401", "repository access failed: 401 Unauthorized", "error"),
            ("repository_expired", "repository credentials expired or revoked", "error"),
            ("extension_401", "extension host returned 401 Unauthorized", "error"),
            ("extension_expired", "extension auth token expired or revoked", "error"),
            ("plugin_401", "plugin server: 401 Unauthorized", "error"),
            ("plugin_expired", "plugin credentials are expired or revoked", "error"),
            ("git_401", "git credential helper: 401 Unauthorized", "error"),
            ("github_expired", "github token expired or revoked", "error"),
            ("remote_401", "remote server returned 401 Unauthorized", "error"),
            ("https_credentials_expired", "stored HTTPS credentials expired or revoked", "error"),
            ("plain_network_error", "dial tcp 127.0.0.1:443: i/o timeout", "other"),
            ("empty_string", "", "other"),
            ("none_value", None, "other"),
        ]
        for label, msg, kind in cases:
            with self.subTest(case=label):
                self.assertEqual(S.classify_error(msg), kind, msg=f"不应误判为 auth：{msg!r}")

    def test_c6_colored_and_compound_service_errors_are_not_main_auth(self):
        for service in ("plugins", "remotes", "repositories", "mcp_server", "github_token",
                        "plug\x1b[31mins\x1b[0m"):
            with self.subTest(service=service):
                self.assertEqual(S.classify_error(service + ": invalid_grant"), "error")
        self.assertEqual(S.classify_error("inva\x1b[31mlid_grant\x1b[0m"), "auth")

    def test_c6_primary_account_auth_errors_classified_as_auth(self):
        """明确属于 agy 主账号的认证错误均须判为 auth。"""
        cases = [
            ("oauth2_invalid_grant", 'oauth2: "invalid_grant"'),
            ("bare_invalid_grant", "invalid_grant"),
            ("unauthenticated", "UNAUTHENTICATED: please sign in"),
            ("not_logged_into_antigravity", "You are not logged into Antigravity."),
            ("please_sign_in_usage", "Please sign in to view account usage."),
            ("http_401_unauthorized", "401 Unauthorized"),
            ("unauthorized_then_401", "Unauthorized (HTTP 401)"),
            ("token_expired_or_revoked", "Token has been expired or revoked."),
            ("plain_not_signed_in", "Not signed in."),
        ]
        for label, msg in cases:
            with self.subTest(case=label):
                self.assertEqual(S.classify_error(msg), "auth", msg=f"主账号失效错误必须判为 auth：{msg!r}")

    def test_c6_multiline_classification_is_line_based(self):
        """混合输出中只有明确的主账号失效行判 auth；混有第三方上下文的通用认证错误不论前后顺序都判 error。"""
        main_auth_cases = [
            "Error: Please sign in to view account usage. Launch the CLI without arguments to sign in.",
            ('Error: Eligibility check failed: Post "https://daily-cloudcode-pa.googleapis.com/v1internal:'
             'loadCodeAssist": oauth2: "invalid_grant" "Bad Request"'),
            "Error: not signed in (saved credentials are expired or revoked); run 'agy login' to sign in",
        ]
        other = "Not signed in to github.com."
        for main in main_auth_cases:
            for msg in (f"{other}\n{main}", f"{main}\n{other}"):
                with self.subTest(mixed=msg):
                    self.assertEqual(S.classify_error(msg), "auth")

        all_other_cases = [
            ("other_then_generic", "MCP server: 401 Unauthorized\ninvalid_grant"),
            ("generic_then_other", "invalid_grant\nMCP server: 401 Unauthorized"),
            (
                "mcp_https_plugin",
                "MCP server: 401 Unauthorized\n"
                "the remote rejected the stored HTTPS credentials; they may be expired or revoked.\n"
                "plugin error: UNAUTHENTICATED",
            ),
            (
                "github_gitlab_repo_ext",
                "Not signed in to github.com.\n"
                "gitlab API: 401 Unauthorized\n"
                "repository token expired or revoked\n"
                "extension host: 401 Unauthorized",
            ),
        ]
        for label, msg in all_other_cases:
            with self.subTest(ambiguous=label):
                self.assertEqual(S.classify_error(msg), "error")

    def test_c6_auto_cycle_ignores_mcp_401_stderr(self):
        """端到端：当前号查额度 stderr 为 MCP 401 时，auto_cycle 不换号、不标失效、last_kind 为 other。"""
        _seed_au(self)
        self.set_behavior({"per_email": {A: {"usage_stderr": "MCP server: 401 Unauthorized"}}})

        msg = S.auto_cycle(dict(S.CONFIG_DEFAULTS, min_dwell=0))

        self.assertIn("这轮不动", msg)
        self.assertNotIn("已切换", msg)
        self.assertNotIn("登录失效", msg)
        self.assertEqual(self.live_email(), A)
        a_rec = self.acct(0)
        self.assertFalse(a_rec.get("broken"))
        self.assertEqual(a_rec.get("last_kind"), "other")
        self.assertFalse(a_rec.get("check_ok"))
        self.assertNotIn("last_switch_at", self.pool())
        self.assertFalse(self.journal_exists())

        # 对照：同样的场面，报的要是 agy 主账号自己的 invalid_grant，就该标失效、换到 U
        self.set_behavior({"per_email": {A: {"usage_stderr": 'oauth2: "invalid_grant" "Token has been expired or revoked."'}}})
        msg = S.auto_cycle(dict(S.CONFIG_DEFAULTS, min_dwell=0))
        self.assertIn("登录失效", msg)
        self.assertIn(f"已切换到 #2 {U}", msg)
        self.assertEqual(self.live_email(), U)
        self.assertTrue(self.acct(0).get("broken"))
        self.assertEqual(self.acct(0).get("last_kind"), "auth")

    def test_c6_usage_stdout_and_stderr_are_judged_as_separate_lines(self):
        """「一行一行看」也包括两路输出之间：标准输出最后一行没换行时，不能和标准错误的第一行接成一行 ——
        接上了的话，一边提到别的服务，另一边主账号的失效就被一起跳过了。"""
        self.set_live(cred(A))
        main = "Error: Please sign in to view account usage. Launch the CLI without arguments to sign in."
        foreign = "MCP server: 401 Unauthorized"
        generic = 'oauth2: "invalid_grant"'
        for stdout, stderr, kind in (
            (foreign, main, "auth"), (main, foreign, "auth"),
            (foreign, generic, "error"), (generic, foreign, "error"),
        ):
            with self.subTest(stdout=stdout, stderr=stderr, expected=kind):
                self.set_behavior({"usage_stdout": stdout, "usage_stderr": stderr, "usage_exit_code": 1})
                q = S.query_usage()
                self.assertIsNone(q.usage)
                self.assertEqual(q.kind, kind)
                self.assertTrue(q.err.endswith(f"{stdout}\n{stderr}"), "两路输出之间必须保留换行")
        # 对照：两路文案都明确写出登录的是哪个第三方 → other
        self.set_behavior({"usage_stdout": "Sign in to Slack",
                           "usage_stderr": "Not signed in to github.com.", "usage_exit_code": 1})
        self.assertEqual(S.query_usage().kind, "other")

    def test_c6_auto_once_ignores_https_credentials_revoked_stderr(self):
        """端到端（真子进程 auto --once）：当前号报错为真二进制 HTTPS credentials 句子时，不换号且不标失效。"""
        _seed_au(self)
        self.run_swap("config", "min_dwell", "0")
        self.set_behavior({
            "per_email": {
                A: {
                    "usage_stderr": (
                        "the remote rejected the stored HTTPS credentials; "
                        "they may be expired or revoked."
                    )
                }
            }
        })

        r = self.run_swap("auto", "--once")

        self.assertIn("这轮不动", r.stdout)
        self.assertNotIn("已切换", r.stdout)
        self.assertNotIn("登录失效", r.stdout)
        self.assertEqual(self.live_email(), A)
        a_rec = self.acct(0)
        self.assertFalse(a_rec.get("broken"))
        self.assertEqual(a_rec.get("last_kind"), "other")
        self.assertFalse(a_rec.get("check_ok"))
        self.assertNotIn("last_switch_at", self.pool())
        self.assertFalse(self.journal_exists())

    def test_c6_other_service_error_on_another_account_does_not_mark_it_broken(self):
        """含糊的认证提示触发手动回滚但不标失效；明确第三方仍能宽限。"""
        _seed_au(self)
        before = self.live_files()
        u_files = dict(self.acct(1)["files"])
        self.set_behavior({"refresh_on_usage": False, "per_email": {U: {
            "usage_stderr": "MCP server: 401 Unauthorized\nNot signed in to github.com.\n",
            "usage_exit_code": 1,
        }}})

        # 1. 在临时目录里查 U
        self.clear_calls()
        self.run_swap("list", "-r")
        self.assertEqual(len(_iso_usage_calls(self)), 1, "应当真的在临时目录里查过 U 一次")
        u = self.acct(1)
        self.assertFalse(u.get("broken"), "别的服务的 401 不是 U 这个号登录失效")
        self.assertEqual(u.get("last_kind"), "other")
        self.assertFalse(u.get("check_ok"))
        self.assertEqual(u["files"], u_files)
        self.assertEqual(self.live_email(), A)

        # 2. 不明确的 401 不走宽限。即使身份正常，也必须回滚，不标失效。
        self.clear_calls()
        r = self.run_swap("use", "2", ok=False)
        self.assertEqual(r.returncode, 1)
        self.assertEqual(self.live_files(), before)
        self.assertEqual(self.acct(1)["files"], u_files)
        self.assertFalse(self.acct(1).get("broken"))
        self.assertFalse(self.acct(1)["check_ok"])
        self.assertNotIn("last_txn", self.pool())
        self.assertFalse(self.journal_exists())
        self.assertEqual(self.home_calls(), [["usage", "--json"], ["login", "--status"], ["usage", "--json"]])

        # 3. 换成明确第三方的文案后，才走原来的手动宽限。
        self.set_behavior({"refresh_on_usage": False, "per_email": {U: {
            "usage_stderr": "Not signed in to github.com.\n", "usage_exit_code": 1,
        }}})
        r = self.run_swap("use", "2")
        self.assertIn(f"已切换到 #2 {U}", r.stdout)
        self.assertIn("查额度失败", r.stdout, "切过去了，但要照实说额度没查成")
        self.assertEqual(self.live_files(), u_files, "现场正好是池里 U 的那组文件")
        self.assertEqual(set(self.live_files()), {UNIFIED, SESSION})
        u = self.acct(1)
        self.assertEqual(u["files"], u_files, "额度没查成，不把现场同步回池")
        self.assertFalse(u.get("broken"))
        self.assertFalse(u.get("check_ok"))
        self.assertEqual(u.get("last_kind"), "other")
        self.assertIn("last_txn", self.pool())
        self.assertFalse(self.journal_exists())


# ======================================================================== 丙7：当场重查后重新排序 & 同额度挑编号小的

class CandidateRecheckReorderBugC7Test(Review2Base):
    """丙7：候选当场重查后额度下降须重新排序；剩余额度相同时按池编号从小到大选择（双方向验证）。"""

    def test_c7_rechecked_candidate_drop_to_6pct_reorders_and_picks_b(self):
        """缓存 U=95%(超过 60s)、B=80%(刚查过)；当场重查 U 剩 6%(仍高于 5%)后必须重新排序切到 B。"""
        _seed_au(self)
        self.run_swap("add", stdin=B + "\n")
        self.assertEqual(self.emails(), [A, U, B])

        # 先把池缓存刷成 U=95%、B=80%
        self.set_quota(**{A: {"gemini-5h": 0}, U: {"gemini-weekly": 0.95}, B: {"gemini-weekly": 0.80}})
        self.run_swap("list", "-r")
        self.assertAlmostEqual(self.weekly(1), 0.95)
        self.assertAlmostEqual(self.weekly(2), 0.80)

        t0 = S.now_utc().replace(microsecond=0)
        pool = self.pool()
        # U 的缓存超过 RECHECK_AGE(60s) 但未超过 others_ttl(900s)，B 保持刚查过
        pool["accounts"][1]["checked_at"] = (t0 - dt.timedelta(seconds=90)).isoformat()
        pool["accounts"][2]["checked_at"] = (t0 - dt.timedelta(seconds=10)).isoformat()
        self.write_pool(pool)

        # 假 agy 实际额度：U 降到 6%（仍大于默认阈值 5%），B 维持 80%
        self.set_quota(**{A: {"gemini-5h": 0}, U: {"gemini-weekly": 0.06}, B: {"gemini-weekly": 0.80}})
        self.clear_calls()

        with mock.patch.object(S, "now_utc", return_value=t0):
            msg = S.auto_cycle(dict(S.CONFIG_DEFAULTS, min_dwell=0))

        self.assertEqual(self.live_email(), B, f"重查发现 U 只剩 6% 后应重排切到 80% 的 B，实际输出：{msg}")
        self.assertIn(f"#3 {B}", msg)
        self.assertIn("80%", msg)
        self.assertAlmostEqual(self.weekly(1), 0.06)
        self.assertTrue(self.acct(1)["check_ok"])
        self.assertAlmostEqual(self.weekly(2), 0.80)
        self.assertEqual(len(_iso_usage_calls(self)), 1, "只应对超 60s 的 U 做一次当场隔离重查")

    def test_c7_tie_picks_smaller_index_u_before_b(self):
        """同额度平手方向 1：池顺序 [A, U, B]（字母序 B < U），均 80% 且在 60s 内，必须切到 #2 U。"""
        _seed_au(self)
        self.run_swap("add", stdin=B + "\n")
        self.assertEqual(self.emails(), [A, U, B])
        self.set_quota(**{A: {"gemini-5h": 0}, U: {"gemini-weekly": 0.80}, B: {"gemini-weekly": 0.80}})
        self.run_swap("list", "-r")

        t0 = S.now_utc().replace(microsecond=0)
        pool = self.pool()
        pool["accounts"][1]["checked_at"] = (t0 - dt.timedelta(seconds=10)).isoformat()
        pool["accounts"][2]["checked_at"] = (t0 - dt.timedelta(seconds=10)).isoformat()
        self.write_pool(pool)

        with mock.patch.object(S, "now_utc", return_value=t0):
            msg = S.auto_cycle(dict(S.CONFIG_DEFAULTS, min_dwell=0))

        self.assertEqual(self.live_email(), U, f"平手时应选编号更小的 #2 {U}，实际输出：{msg}")
        self.assertIn(f"#2 {U}", msg)

    def test_c7_tie_picks_smaller_index_b_before_u(self):
        """同额度平手方向 2：池顺序 [A, B, U]，均 80% 且在 60s 内，必须切到 #2 B。"""
        self.set_live(cred(A))
        self.put(SCOPE, "A-scope")
        self.run_swap("save")
        self.run_swap("add", stdin=B + "\n")
        self.run_swap("add", stdin=U + "\n")
        self.assertEqual(self.emails(), [A, B, U])
        self.set_quota(**{A: {"gemini-5h": 0}, B: {"gemini-weekly": 0.80}, U: {"gemini-weekly": 0.80}})
        self.run_swap("list", "-r")

        t0 = S.now_utc().replace(microsecond=0)
        pool = self.pool()
        pool["accounts"][1]["checked_at"] = (t0 - dt.timedelta(seconds=10)).isoformat()
        pool["accounts"][2]["checked_at"] = (t0 - dt.timedelta(seconds=10)).isoformat()
        self.write_pool(pool)

        with mock.patch.object(S, "now_utc", return_value=t0):
            msg = S.auto_cycle(dict(S.CONFIG_DEFAULTS, min_dwell=0))

        self.assertEqual(self.live_email(), B, f"平手时应选编号更小的 #2 {B}，实际输出：{msg}")
        self.assertIn(f"#2 {B}", msg)

    def test_c7_each_candidate_is_rechecked_on_the_spot_at_most_once(self):
        """「当场再查一次（每个号最多一次）」：agy 很慢、每查一次都要一分多钟时，刚重查完的结果转眼又「超过 60 秒」了 ——
        也不能对同一个号没完没了地重查，查过一次就按这次的结果动手。"""
        _seed_au(self)
        self.run_swap("add", stdin=B + "\n")
        self.assertEqual(self.emails(), [A, U, B])
        self.set_quota(**{A: {"gemini-5h": 0}, U: {"gemini-weekly": 0.95}, B: {"gemini-weekly": 0.80}})
        self.run_swap("list", "-r")

        t0 = S.now_utc().replace(microsecond=0)
        pool = self.pool()
        for i in (1, 2):
            pool["accounts"][i]["checked_at"] = (t0 - dt.timedelta(seconds=10)).isoformat()
        self.write_pool(pool)
        self.clear_calls()

        clock = {"now": t0}

        def slow_clock():
            clock["now"] += dt.timedelta(seconds=70)  # 每看一次表都又过了 70 秒
            return clock["now"]

        real_query_account = S.query_account
        rechecks = []

        def counted(pool_, i):
            rechecks.append(pool_["accounts"][i]["email"])
            if len(rechecks) > 4:  # 没有「每个号最多一次」的话这里会一直转下去，别让测试挂死
                raise AssertionError(f"同一个候选被当场重查了不止一次：{rechecks}")
            return real_query_account(pool_, i)

        with mock.patch.object(S, "now_utc", slow_clock), mock.patch.object(S, "query_account", counted):
            msg = S.auto_cycle(dict(S.CONFIG_DEFAULTS, min_dwell=0))

        self.assertEqual(rechecks, [U], f"只该对选中的 U 当场重查一次；实际输出：{msg}")
        self.assertEqual(len(_iso_usage_calls(self)), 1)
        self.assertEqual(self.live_email(), U)
        self.assertIn(f"已切换到 #2 {U}", msg)


# ======================================================================== 丙8：broken 候选重试遇网络错误不重置 6 小时冷却

class BrokenRetryNetworkBugC8Test(Review2Base):
    """丙8：已标 broken 的候选重试遇网络错误后，按 retry_failed 再试；验证成功前绝不选；成功后清 broken 并切换。"""

    def test_c8_broken_candidate_network_error_uses_retry_failed_then_recovers(self):
        """broken 候选超 21600s 重试遇网络错误：保持 broken、last_kind=other；300s 后再次查；恢复后切过去。"""
        self.set_quota(**{U: {"gemini-weekly": 0.90}})
        _seed_au(self)
        self.assertAlmostEqual(self.weekly(1), 0.90)

        # 第 0 步：U 认证失败，被标 broken=True、last_kind="auth"，同时池里仍残留旧的 0.90 高额度
        self.set_behavior({"per_email": {U: {"usage_stderr": "invalid_grant"}}})
        self.run_swap("list", "-r")
        self.assertTrue(self.acct(1).get("broken"))
        self.assertEqual(self.acct(1).get("last_kind"), "auth")
        self.assertAlmostEqual(self.weekly(1), 0.90)

        # 第 1 步：拨表超过 broken_retry(21600)，A=0%，U 重试时遇网络错误
        t0 = S.now_utc().replace(microsecond=0)
        pool = self.pool()
        pool["accounts"][1]["checked_at"] = (t0 - dt.timedelta(seconds=21601)).isoformat()
        self.write_pool(pool)

        self.set_quota(**{A: {"gemini-5h": 0}, U: {"gemini-weekly": 0.75}})
        self.set_behavior({"per_email": {U: {"usage_stderr": "dial tcp 127.0.0.1:443: i/o timeout"}}})
        self.clear_calls()

        with mock.patch.object(S, "now_utc", return_value=t0):
            msg1 = S.auto_cycle(dict(S.CONFIG_DEFAULTS, min_dwell=0))

        self.assertEqual(len(_iso_usage_calls(self)), 1, "超过 21600s 后本轮必须隔离重查 U")
        self.assertEqual(self.live_email(), A)
        self.assertIn("等恢复", msg1)
        u1 = self.acct(1)
        self.assertTrue(u1.get("broken"), "遇到网络错误后，历史 broken 标记必须保留")
        self.assertEqual(u1.get("last_kind"), "other")
        self.assertFalse(u1.get("check_ok"))
        self.assertAlmostEqual(self.weekly(1), 0.90, msg="残留旧额度仍在，但绝不能用来切号")

        # 第 2 步：300 秒后 _needs_query 必须为 True（按 retry_failed=120，而非再等 21600 秒）
        t1 = t0 + dt.timedelta(seconds=300)
        self.assertFalse(S._needs_query(u1, S.CONFIG_DEFAULTS, t0 + dt.timedelta(seconds=120)))
        self.assertTrue(S._needs_query(u1, S.CONFIG_DEFAULTS, t1))

        # 网络仍故障时跑下一轮 auto_cycle：必须再次隔离查 U，且依然不切过去
        self.clear_calls()
        with mock.patch.object(S, "now_utc", return_value=t1):
            msg2 = S.auto_cycle(dict(S.CONFIG_DEFAULTS, min_dwell=0))

        self.assertEqual(len(_iso_usage_calls(self)), 1, "300 秒后必须按 retry_failed 再次隔离查询 U")
        self.assertEqual(self.live_email(), A)
        self.assertIn("等恢复", msg2)
        u2 = self.acct(1)
        self.assertTrue(u2.get("broken"))
        self.assertEqual(u2.get("last_kind"), "other")

        # 第 3 步：网络恢复，再过 300 秒跑下一轮：查通、清 broken 并成功切到 U
        self.set_behavior(None)
        t2 = t1 + dt.timedelta(seconds=300)
        self.clear_calls()
        with mock.patch.object(S, "now_utc", return_value=t2):
            msg3 = S.auto_cycle(dict(S.CONFIG_DEFAULTS, min_dwell=0))

        self.assertEqual(len(_iso_usage_calls(self)), 1)
        self.assertEqual(self.live_email(), U)
        self.assertIn("已切换到", msg3)
        u3 = self.acct(1)
        self.assertFalse(u3.get("broken"), "重新验证成功后必须清除 broken")
        self.assertTrue(u3.get("check_ok"))
        self.assertEqual(u3.get("last_kind"), "ok")

    def test_c8_broken_candidate_with_residual_high_usage_never_selected_before_reverify(self):
        """U 仍标 broken=True 且尚未重新验证成功时，即使池里残留 0.90 高额度且不触发重查，也绝不选它。
        第二种子情况（broken 和 check_ok 同时为真）正常记账记不出来，只会出现在被手改过、或旧版本留下的池里；
        这里要的是保守：只要还标着失效，就不凭旧数字选它。"""
        self.set_quota(**{U: {"gemini-weekly": 0.90}})
        _seed_au(self)
        self.set_quota(**{A: {"gemini-5h": 0}, U: {"gemini-weekly": 0.90}})

        t0 = S.now_utc().replace(microsecond=0)
        for case_name, overrides in (
            ("broken_after_other_error", {"broken": True, "check_ok": False, "last_kind": "other"}),
            ("broken_even_if_check_ok_true", {"broken": True, "check_ok": True, "last_kind": "ok"}),
        ):
            with self.subTest(case=case_name):
                pool = self.pool()
                pool["accounts"][1].update(overrides)
                pool["accounts"][1]["checked_at"] = (t0 - dt.timedelta(seconds=30)).isoformat()
                self.write_pool(pool)
                self.clear_calls()

                with mock.patch.object(S, "now_utc", return_value=t0):
                    msg = S.auto_cycle(dict(S.CONFIG_DEFAULTS, min_dwell=0))

                self.assertEqual(self.live_email(), A, f"{case_name}：未验通的 broken 候选绝不能被选中")
                self.assertIn("等恢复", msg)
                self.assertEqual(_iso_usage_calls(self), [], "未到重试间隔不应无谓隔离查询")


# ======================================================================== 默认时间边界（绝不 sleep）

class DefaultTimingBoundariesTest(Review2Base):
    """使用 CONFIG_DEFAULTS + 固定时钟，精确锁住全部默认计时边界，不使用 time.sleep。"""

    def test_others_ttl_900_vs_901_unit_and_auto_cycle_e2e(self):
        """others_ttl 默认 900s：899/900 不重查、901 重查；端到端在 901s 触发隔离查询并切到恢复的 U。"""
        t0 = S.now_utc().replace(microsecond=0)
        usage_far = {
            "at": (t0 - dt.timedelta(seconds=900)).isoformat(),
            "buckets": {
                "gemini-5h": {"remaining": 0.0, "reset": "2099-01-01T00:00:00Z"},
                "gemini-weekly": {"remaining": 0.0, "reset": "2099-01-01T00:00:00Z"},
            },
        }
        for age, expect in ((899, False), (900, False), (901, True)):
            with self.subTest(unit_age=age):
                acc = {
                    "checked_at": (t0 - dt.timedelta(seconds=age)).isoformat(),
                    "last_kind": "ok",
                    "check_ok": True,
                    "usage": usage_far,
                }
                self.assertIs(S._needs_query(acc, S.CONFIG_DEFAULTS, t0), expect)
                # 旧版本存下的记录没有 last_kind：最近一次检查成功（check_ok）的，同样按成功缓存期
                old_rec = {k: v for k, v in acc.items() if k != "last_kind"}
                self.assertIs(S._needs_query(old_rec, S.CONFIG_DEFAULTS, t0), expect)

        # 端到端：U 缓存是 0%（不合格，因此不会进入 RECHECK_AGE 路径），实际已恢复 75%
        self.set_quota(**{U: {"gemini-5h": 0.0, "gemini-weekly": 0.0}})
        _seed_au(self)
        self.assertAlmostEqual(self.weekly(1), 0.0)
        self.set_quota(**{A: {"gemini-5h": 0.0}, U: {"gemini-5h": 1.0, "gemini-weekly": 0.75}})

        # 恰好 900 秒：不重查，按旧 0% 缓存不切
        pool = self.pool()
        ts_900 = (t0 - dt.timedelta(seconds=900)).isoformat()
        pool["accounts"][1]["checked_at"] = ts_900
        pool["accounts"][1]["usage"]["at"] = ts_900
        self.write_pool(pool)
        self.clear_calls()

        with mock.patch.object(S, "now_utc", return_value=t0):
            msg_900 = S.auto_cycle(dict(S.CONFIG_DEFAULTS))

        self.assertEqual(_iso_usage_calls(self), [], "900 秒恰好未超过 others_ttl，不应触发隔离查询")
        self.assertEqual(self.live_email(), A)
        self.assertIn("等恢复", msg_900)

        # 901 秒：超过 others_ttl，触发隔离查询发现 U 已恢复 75% 并切过去（抓住 others_ttl 翻倍成 1800）
        pool = self.pool()
        ts_901 = (t0 - dt.timedelta(seconds=901)).isoformat()
        pool["accounts"][1]["checked_at"] = ts_901
        pool["accounts"][1]["usage"]["at"] = ts_901
        self.write_pool(pool)
        self.clear_calls()

        with mock.patch.object(S, "now_utc", return_value=t0):
            msg_901 = S.auto_cycle(dict(S.CONFIG_DEFAULTS))

        self.assertEqual(len(_iso_usage_calls(self)), 1, "901 秒超过 others_ttl，必须触发一次隔离查询")
        self.assertEqual(self.live_email(), U)
        self.assertIn("已切换到", msg_901)

    def test_retry_failed_120_vs_121_boundary(self):
        """retry_failed 默认 120s：119/120 不重查、121 重查；端到端在 121s 触发隔离查询并切到 U。"""
        t0 = S.now_utc().replace(microsecond=0)
        for age, expect in ((119, False), (120, False), (121, True)):
            with self.subTest(unit_age=age):
                acc = {
                    "checked_at": (t0 - dt.timedelta(seconds=age)).isoformat(),
                    "last_kind": "other",
                    "check_ok": False,
                }
                self.assertIs(S._needs_query(acc, S.CONFIG_DEFAULTS, t0), expect)
                # 旧版本存下的记录没有 last_kind：最近一次没查成、也没标过失效的，同样按失败重试的间隔
                old_rec = {k: v for k, v in acc.items() if k != "last_kind"}
                self.assertIs(S._needs_query(old_rec, S.CONFIG_DEFAULTS, t0), expect)

        _seed_au(self)
        self.set_behavior({"per_email": {U: {"usage_stderr": "network timeout"}}})
        self.run_swap("list", "-r")
        self.set_behavior(None)
        self.set_quota(**{A: {"gemini-5h": 0.0}, U: {"gemini-weekly": 0.75}})

        # 120 秒：不重查、不切
        pool = self.pool()
        pool["accounts"][1]["checked_at"] = (t0 - dt.timedelta(seconds=120)).isoformat()
        self.write_pool(pool)
        self.clear_calls()
        with mock.patch.object(S, "now_utc", return_value=t0):
            S.auto_cycle(dict(S.CONFIG_DEFAULTS))
        self.assertEqual(_iso_usage_calls(self), [])
        self.assertEqual(self.live_email(), A)

        # 121 秒：重查并切到 U
        pool = self.pool()
        pool["accounts"][1]["checked_at"] = (t0 - dt.timedelta(seconds=121)).isoformat()
        self.write_pool(pool)
        self.clear_calls()
        with mock.patch.object(S, "now_utc", return_value=t0):
            msg = S.auto_cycle(dict(S.CONFIG_DEFAULTS))
        self.assertEqual(len(_iso_usage_calls(self)), 1)
        self.assertEqual(self.live_email(), U)
        self.assertIn("已切换到", msg)

    def test_broken_retry_21600_vs_21601_boundary(self):
        """broken_retry 默认 21600s：21599/21600 不重查、21601 重查；端到端在 21601s 触发隔离查询并切到 U。"""
        t0 = S.now_utc().replace(microsecond=0)
        for age, expect in ((21599, False), (21600, False), (21601, True)):
            with self.subTest(unit_age=age):
                acc = {
                    "checked_at": (t0 - dt.timedelta(seconds=age)).isoformat(),
                    "last_kind": "auth",
                    "check_ok": False,
                    "broken": True,
                }
                self.assertIs(S._needs_query(acc, S.CONFIG_DEFAULTS, t0), expect)

        _seed_au(self)
        self.set_behavior({"per_email": {U: {"usage_stderr": "invalid_grant"}}})
        self.run_swap("list", "-r")
        self.set_behavior(None)
        self.set_quota(**{A: {"gemini-5h": 0.0}, U: {"gemini-weekly": 0.75}})

        # 21600 秒：不重查、不切
        pool = self.pool()
        pool["accounts"][1]["checked_at"] = (t0 - dt.timedelta(seconds=21600)).isoformat()
        self.write_pool(pool)
        self.clear_calls()
        with mock.patch.object(S, "now_utc", return_value=t0):
            S.auto_cycle(dict(S.CONFIG_DEFAULTS))
        self.assertEqual(_iso_usage_calls(self), [])
        self.assertEqual(self.live_email(), A)

        # 21601 秒：重查并切到 U
        pool = self.pool()
        pool["accounts"][1]["checked_at"] = (t0 - dt.timedelta(seconds=21601)).isoformat()
        self.write_pool(pool)
        self.clear_calls()
        with mock.patch.object(S, "now_utc", return_value=t0):
            msg = S.auto_cycle(dict(S.CONFIG_DEFAULTS))
        self.assertEqual(len(_iso_usage_calls(self)), 1)
        self.assertEqual(self.live_email(), U)
        self.assertIn("已切换到", msg)

    def test_recheck_age_60_skips_isolated_recheck(self):
        """RECHECK_AGE 默认 60s：缓存恰好 60 秒时不当场隔离重查，直接切到 U。"""
        _seed_au(self)
        self.set_quota(**{A: {"gemini-5h": 0.0}, U: {"gemini-weekly": 0.75}})
        t0 = S.now_utc().replace(microsecond=0)
        pool = self.pool()
        pool["accounts"][1]["checked_at"] = (t0 - dt.timedelta(seconds=60)).isoformat()
        self.write_pool(pool)
        self.clear_calls()

        with mock.patch.object(S, "now_utc", return_value=t0):
            msg = S.auto_cycle(dict(S.CONFIG_DEFAULTS))

        self.assertEqual(self.live_email(), U)
        self.assertIn("已切换到", msg)
        self.assertEqual(_iso_usage_calls(self), [], "恰好 60 秒不应触发当场隔离重查")

    def test_recheck_age_61_performs_one_isolated_recheck(self):
        """RECHECK_AGE 默认 60s：缓存 61 秒时须当场隔离重查一次再切到 U。"""
        _seed_au(self)
        self.set_quota(**{A: {"gemini-5h": 0.0}, U: {"gemini-weekly": 0.75}})
        t0 = S.now_utc().replace(microsecond=0)
        pool = self.pool()
        pool["accounts"][1]["checked_at"] = (t0 - dt.timedelta(seconds=61)).isoformat()
        self.write_pool(pool)
        self.clear_calls()

        with mock.patch.object(S, "now_utc", return_value=t0):
            msg = S.auto_cycle(dict(S.CONFIG_DEFAULTS))

        self.assertEqual(self.live_email(), U)
        self.assertIn("已切换到", msg)
        iso = _iso_usage_calls(self)
        self.assertEqual(len(iso), 1, "61 秒超过 RECHECK_AGE，必须当场隔离重查一次")
        self.assertTrue(iso[0]["home"].startswith(self.data_dir + "/iso-"))

    def test_min_dwell_599_blocks_and_600_allows_switch(self):
        """min_dwell 默认 600s：599 秒时拒绝切号，600 秒时允许切到 U（抓住 min_dwell 翻倍成 1200）。"""
        _seed_au(self)
        self.set_quota(**{A: {"gemini-5h": 0.0}, U: {"gemini-weekly": 0.75}})
        t0 = S.now_utc().replace(microsecond=0)

        # 599 秒：刚换过号，不切
        pool = self.pool()
        pool["last_switch_at"] = (t0 - dt.timedelta(seconds=599)).isoformat()
        pool["accounts"][1]["checked_at"] = (t0 - dt.timedelta(seconds=10)).isoformat()
        self.write_pool(pool)

        with mock.patch.object(S, "now_utc", return_value=t0):
            msg_599 = S.auto_cycle(dict(S.CONFIG_DEFAULTS))

        self.assertEqual(self.live_email(), A)
        self.assertIn("刚换过号", msg_599)

        # 恰好 600 秒：允许切到 U
        pool = self.pool()
        pool["last_switch_at"] = (t0 - dt.timedelta(seconds=600)).isoformat()
        pool["accounts"][1]["checked_at"] = (t0 - dt.timedelta(seconds=10)).isoformat()
        self.write_pool(pool)

        with mock.patch.object(S, "now_utc", return_value=t0):
            msg_600 = S.auto_cycle(dict(S.CONFIG_DEFAULTS))

        self.assertEqual(self.live_email(), U)
        self.assertIn("已切换到", msg_600)

    def test_min_dwell_605_allows_switch(self):
        """min_dwell 默认 600s：605 秒时允许切到 U（再次锁住默认值不被翻倍）。"""
        _seed_au(self)
        self.set_quota(**{A: {"gemini-5h": 0.0}, U: {"gemini-weekly": 0.75}})
        t0 = S.now_utc().replace(microsecond=0)
        pool = self.pool()
        pool["last_switch_at"] = (t0 - dt.timedelta(seconds=605)).isoformat()
        pool["accounts"][1]["checked_at"] = (t0 - dt.timedelta(seconds=10)).isoformat()
        self.write_pool(pool)

        with mock.patch.object(S, "now_utc", return_value=t0):
            msg_605 = S.auto_cycle(dict(S.CONFIG_DEFAULTS))

        self.assertEqual(self.live_email(), U)
        self.assertIn("已切换到", msg_605)


# ======================================================================== 丙2（真双进程版）：暂停关口

class RealProcessPauseGateBugC2Test(Review2Base):
    """丙2 真双进程版：无进程内 mock，用两个真实 CLI 子进程验证 pause 与写切换记录的先后顺序。"""

    def _wait_calls(self, proc: subprocess.Popen, predicate, timeout: float = 25.0) -> list[dict]:
        """轮询 FAKE_AGY_LOG 直到满足条件或进程提前退出 / 超时。"""
        deadline = time.monotonic() + timeout
        while time.monotonic() < deadline:
            calls = _read_calls_safe(self.calls)
            if predicate(calls):
                return calls
            if proc.poll() is not None:
                return _read_calls_safe(self.calls)
            time.sleep(0.05)
        return _read_calls_safe(self.calls)

    def test_c2_real_processes_pause_during_outgoing_recheck_aborts_switch(self):
        """真双进程：auto --once 正在真实 HOME 第 2 次查 A（切走前复查原号）时执行 pause，必须中止切换。"""
        _seed_au(self)
        self.run_swap("config", "min_dwell", "0")
        self.set_quota(**{A: {"gemini-5h": 0.0}, U: {"gemini-weekly": 0.75}})
        # 只给 A 配 2.5s 延迟：第 1 次查当前号睡 2.5s，第 2 次切走前复查先记日志再睡 2.5s，给 pause 留足窗口
        self.set_behavior({"per_email": {A: {"sleep_before": 2.5}}})
        self.clear_calls()

        proc = subprocess.Popen(
            [sys.executable, AGYSWAP, "auto", "--once"],
            env=self.env,
            stdout=subprocess.PIPE,
            stderr=subprocess.PIPE,
            text=True,
        )
        try:
            def has_second_live_usage(calls: list[dict]) -> bool:
                live_usage = [
                    c for c in calls
                    if c["home"] == self.home and c["args"][:2] == ["usage", "--json"]
                ]
                return len(live_usage) >= 2

            calls = self._wait_calls(proc, has_second_live_usage, timeout=25.0)
            live_usage = [
                c for c in calls
                if c["home"] == self.home and c["args"][:2] == ["usage", "--json"]
            ]
            self.assertGreaterEqual(
                len(live_usage),
                2,
                msg=f"未等到切走前第 2 次查原号（poll={proc.poll()}，已记录调用={calls}）",
            )
            # 此时还没写切换记录、现场仍是 A
            self.assertEqual(self.live_email(), A)
            self.assertFalse(self.journal_exists())

            # 立即启动第二个真实 CLI 进程执行 pause 并等待返回 0
            self.run_swap("pause")

            out, err = proc.communicate(timeout=30)
        finally:
            if proc.poll() is None:
                proc.kill()
                proc.wait(timeout=5)

        self.assertEqual(proc.returncode, 0, msg=f"auto --once 应正常退出：stdout={out}\nstderr={err}")
        self.assertIn("暂停", out)
        self.assertNotIn("已切换", out)
        self.assertEqual(self.live_email(), A)
        self.assertEqual(self.read(SCOPE), "A-scope")
        self.assertFalse(self.exists(UNIFIED))
        self.assertNotIn("last_switch_at", self.pool())
        self.assertNotIn("last_txn", self.pool())
        self.assertFalse(self.journal_exists())
        self.assertEqual(S.paused_until(), "forever")
        self.assertEqual(self.emails(), [A, U])
        self.assertEqual(self.leftovers("replaced-"), [])

        # 暂停是持续的：下一轮直接说已暂停，不查额度、不动登录文件和账号池
        live_before, pool_before = self.live_files(), self.read_bytes(self.pool_path)
        self.clear_calls()
        r_next = self.run_swap("auto", "--once")
        self.assertIn("已暂停", r_next.stdout)
        self.assertEqual(self.agy_calls(), [], "暂停期间不该去调 agy")
        self.assertEqual(self.live_files(), live_before)
        self.assertEqual(self.read_bytes(self.pool_path), pool_before)

    def _holds_fd_on(self, pid: int, path: str) -> bool:
        """这个进程有没有打开 path（看 /proc/<pid>/fd）。"""
        want = os.path.realpath(path)
        try:
            names = os.listdir(f"/proc/{pid}/fd")
        except OSError:
            return False
        for n in names:
            with contextlib.suppress(OSError):
                if os.path.realpath(os.readlink(f"/proc/{pid}/fd/{n}")) == want:
                    return True
        return False

    def test_c2_real_processes_pause_while_auto_waits_for_pool_lock_skips_recovery(self):
        """真双进程：auto --once 已经过了入口那次暂停检查、正在等账号池的锁，这时另一个进程 pause 并返回。
        锁放开之后 auto 不能再做任何事：连上次没做完的切换也不处理（不撤回、不清记录），不查额度。"""
        _seed_au(self)
        before, target = dict(self.acct(0)["files"]), dict(self.acct(1)["files"])
        # 留下一次没提交的切换（A → U），现场停在目标 U：要是 auto 去处理它，现场会被撤回成 A
        self.make_journal(before, U, target)
        S.apply_exact(self.home, target)
        live_before = self.live_files()
        journal_before = self.journal_bytes()
        pool_before = self.read_bytes(self.pool_path)
        self.assertEqual(self.live_email(), U)
        self.clear_calls()

        lock_path = os.path.join(self.data_dir, ".lock")
        lock_fd = os.open(lock_path, os.O_RDWR | os.O_CREAT, 0o600)
        proc = None
        try:
            fcntl.flock(lock_fd, fcntl.LOCK_EX)  # 测试进程先占着账号池的锁
            proc = subprocess.Popen(
                [sys.executable, AGYSWAP, "auto", "--once"],
                env=self.env, stdout=subprocess.PIPE, stderr=subprocess.PIPE, text=True,
            )
            # auto 打开了锁文件 = 已经过了入口的暂停检查（那时还没暂停），正在等锁
            deadline = time.monotonic() + 20
            while time.monotonic() < deadline and proc.poll() is None and not self._holds_fd_on(proc.pid, lock_path):
                time.sleep(0.02)
            self.assertIsNone(proc.poll(), "auto --once 应当还在等锁")
            self.assertTrue(self._holds_fd_on(proc.pid, lock_path), "没等到 auto --once 去拿账号池的锁")
            self.assertIsNone(S.paused_until())

            self.run_swap("pause")  # 第二个真进程；它不用等账号池的锁，应当马上返回

            self.assertIsNone(proc.poll(), "锁还没放，auto --once 不该已经结束")
            fcntl.flock(lock_fd, fcntl.LOCK_UN)
            out, err = proc.communicate(timeout=30)
        finally:
            os.close(lock_fd)
            if proc is not None and proc.poll() is None:
                proc.kill()
                proc.wait(timeout=5)

        self.assertEqual(proc.returncode, 0, msg=f"stdout={out}\nstderr={err}")
        self.assertIn("已暂停", out)
        self.assertNotIn("中途断了", out, "暂停之后不该再去处理上次没做完的切换")
        self.assertEqual(self.journal_bytes(), journal_before, "切换记录原样留着，等人或恢复之后再处理")
        self.assertEqual(self.live_files(), live_before, "现场一个字节都不能动")
        self.assertEqual(self.read_bytes(self.pool_path), pool_before)
        self.assertEqual(self.agy_calls(), [], "暂停之后不该再调 agy")
        self.assertEqual(S.paused_until(), "forever")

        # 对照：恢复之后的下一轮才去了结那次没提交的切换 —— 撤回到切换前的 A
        self.run_swap("resume")
        r_next = self.run_swap("auto", "--once")
        self.assertIn("中途断了", r_next.stdout)
        self.assertFalse(self.journal_exists())
        self.assertEqual(self.live_email(), A)
        self.assertEqual(self.read(SCOPE), "A-scope")
        self.assertFalse(self.exists(UNIFIED))

    def test_c2_real_processes_pause_after_journal_written_completes_switch(self):
        """真双进程对照：切换记录已写下、进入目标验证时执行 pause，本次切换必须做完，且下一轮不再切换。"""
        _seed_au(self)
        self.run_swap("config", "min_dwell", "0")
        self.set_quota(**{A: {"gemini-5h": 0.0}, U: {"gemini-weekly": 0.75}})
        # 只给 U 配 2.5s 延迟：A 迅速查完并写下切换记录、放入 U，在验证 U 时睡 2.5s
        self.set_behavior({"per_email": {U: {"sleep_before": 2.5}}})
        self.clear_calls()

        proc = subprocess.Popen(
            [sys.executable, AGYSWAP, "auto", "--once"],
            env=self.env,
            stdout=subprocess.PIPE,
            stderr=subprocess.PIPE,
            text=True,
        )
        try:
            def reached_target_verify(calls: list[dict]) -> bool:
                return any(
                    c["home"] == self.home and c["args"][:2] == ["login", "--status"]
                    for c in calls
                )

            calls = self._wait_calls(proc, reached_target_verify, timeout=25.0)
            self.assertTrue(
                reached_target_verify(calls),
                msg=f"未等到目标验证 login --status（poll={proc.poll()}，已记录调用={calls}）",
            )
            self.assertTrue(self.journal_exists(), "目标验证期间切换记录应当已落盘")

            # 在切换记录已写下之后启动第二个真进程执行 pause
            self.run_swap("pause")

            out, err = proc.communicate(timeout=30)
        finally:
            if proc.poll() is None:
                proc.kill()
                proc.wait(timeout=5)

        self.assertEqual(proc.returncode, 0, msg=f"已开始的那次切换应做完：stdout={out}\nstderr={err}")
        self.assertIn("已切换到", out)
        self.assertEqual(self.live_email(), U)
        # 做完就是真的做完：现场正好是池里 U 的那组文件（A 的令牌和 scope 都拿走了），账记了、验证过
        self.assertEqual(self.live_files(), self.acct(1)["files"])
        self.assertFalse(self.exists(LEGACY))
        self.assertFalse(self.exists(SCOPE))
        self.assertTrue(self.acct(1)["check_ok"])
        self.assertIn("last_switch_at", self.pool())
        self.assertIn("last_txn", self.pool())
        self.assertFalse(self.journal_exists())
        self.assertEqual(S.paused_until(), "forever")

        # 确认暂停已生效：即使 U 耗尽、A 充足，下一轮也不会再切回 A，而且不查额度、不动登录文件和账号池
        self.set_behavior(None)
        self.set_quota(**{U: {"gemini-5h": 0.0}, A: {"gemini-weekly": 0.80}})
        live_before, pool_before = self.live_files(), self.read_bytes(self.pool_path)
        self.clear_calls()
        r_next = self.run_swap("auto", "--once")
        self.assertIn("已暂停", r_next.stdout)
        self.assertEqual(self.live_email(), U)
        self.assertEqual(self.agy_calls(), [], "暂停期间不该去调 agy")
        self.assertEqual(self.live_files(), live_before)
        self.assertEqual(self.read_bytes(self.pool_path), pool_before)


# ======================================================================== 丁9：login_status

class LoginStatusBugD9Test(Review2Base):
    """丁9：login_status 必须按行分开解析两路输出，并严格遵守退出码 0/1 契约。"""

    def test_d9_stdout_and_stderr_are_not_glued_together(self):
        """stdout 末尾无换行、stderr 有警告时，邮箱绝不能和 stderr 粘成一行。"""
        cases = [
            ("带末尾句号", f"Signed in as {A}.", "warning"),
            ("无末尾句号", f"Signed in as {A}", "warning"),
        ]
        for label, stdout, stderr in cases:
            with self.subTest(case=label):
                self.set_behavior({
                    "status_stdout": stdout,
                    "status_stderr": stderr,
                    "status_exit_code": 0,
                })
                st, email, out = S.login_status()
                self.assertEqual((st, email), ("in", A))
                self.assertIn("\n", out)
                self.assertNotIn(f"{A}.warning", out)
                self.assertNotIn(f"{A}warning", out)

    def test_d9_nonzero_exit_requires_direct_not_logged_in_text(self):
        """退出码 2 时只接受直接未登录文案，不接受日志包装。"""
        for text in ("You are not logged into Antigravity.\n", "Not signed in.\n"):
            with self.subTest(text=text.strip()):
                self.set_behavior({
                    "status_stdout": text,
                    "status_exit_code": 2,
                })
                st, email, _out = S.login_status()
                self.assertEqual((st, email), ("out", None))
                self.set_behavior({"status_stdout": f"[INFO]: {text}", "status_exit_code": 2})
                self.assertEqual(S.login_status()[:2], ("error", None))

    def test_d9_other_service_not_signed_in_is_error_not_out(self):
        """退出码 1 但未登录说的是别的服务（如 github.com / MCP），必须判为 error，不能当成主账号 out。"""
        for text in (
            "Not signed in to github.com.\n",
            "not signed in to MCP server demo\n",
            # 别的服务写在前面：这一行说的仍然是 MCP，不是 agy 主账号
            "MCP server demo: not signed in\n",
            # 「not signed in to 某处」：某处不在关键词表里，也仍然是在说别处的登录
            "Not signed in to example.org.\n",
        ):
            with self.subTest(text=text.strip()):
                self.set_behavior({
                    "status_stdout": text,
                    "status_exit_code": 1,
                })
                st, email, _out = S.login_status()
                self.assertEqual((st, email), ("error", None))

    def test_d9_signed_in_text_with_nonzero_exit_code_is_error_not_in(self):
        """只有退出码 0 才算已登录：退出码不是 0，哪怕输出里有 Signed in as，也只能算没查成（error）。"""
        for code in (1, 2, 130):
            for stdout, stderr in ((f"Signed in as {A} (Google OAuth).\n", ""), ("", f"Signed in as {A}.\n")):
                with self.subTest(code=code, on="stdout" if stdout else "stderr"):
                    self.set_behavior({"status_stdout": stdout, "status_stderr": stderr, "status_exit_code": code})
                    st, email, _out = S.login_status()
                    self.assertEqual((st, email), ("error", None))

    def test_d9_conflicting_signed_in_emails_is_error(self):
        """退出码 0 但出现两个不同邮箱的 Signed in as，必须判为 error。"""
        cases = [
            ("同在 stdout", f"Signed in as {A}.\nSigned in as {B}.\n", ""),
            ("分在 stdout 与 stderr", f"Signed in as {A}.\n", f"Signed in as {B}.\n"),
        ]
        for label, stdout, stderr in cases:
            with self.subTest(case=label):
                self.set_behavior({
                    "status_stdout": stdout,
                    "status_stderr": stderr,
                    "status_exit_code": 0,
                })
                st, email, _out = S.login_status()
                self.assertEqual((st, email), ("error", None))

    def test_d9_use_marks_target_broken_only_when_agy_clearly_says_not_signed_in(self):
        """非零退出时，直接未登录才标失效；日志里的文案只是没查成。两种都要撤回。"""
        _seed_au(self)
        before = self.live_files()
        u_files = dict(self.acct(1)["files"])

        def try_switch(status_cfg: dict) -> dict:
            self.set_behavior({"per_email": {U: status_cfg}})
            r = self.run_swap("use", "2", ok=False)
            self.assertEqual(r.returncode, 1)
            self.assertNotIn("Traceback", r.stderr)
            self.assertNotIn("已切换", r.stdout)
            self.assertFalse(self.journal_exists())
            # 撤回：令牌还是 A 的那一次登录、scope 一个字节不差、U 的文件都拿走了
            now = self.live_files()
            self.assertEqual(set(now), set(before))
            self.assertTrue(S.is_login_of(now, A, like=before))
            self.assertEqual(now[SCOPE], before[SCOPE])
            self.assertEqual(self.acct(1)["files"], u_files, "没验证成，池里 U 的文件不能动")
            self.assertFalse(self.acct(1)["check_ok"])
            self.assertNotIn("last_switch_at", self.pool())
            return self.acct(1)

        # 同为退出码 2，日志包装只是没查成。
        u = try_switch({"status_stdout": "[INFO]: Not signed in.\n", "status_exit_code": 2})
        self.assertFalse(u.get("broken"), "没查成不等于登录失效")
        self.assertEqual(u.get("last_kind"), "other")

        # 非零 + 直接未登录：明确失效。
        u = try_switch({"status_stdout": "Not signed in.\n", "status_exit_code": 2})
        self.assertTrue(u.get("broken"))
        self.assertEqual(u.get("last_kind"), "auth")

    def test_d9_normal_signed_in_and_out_controls(self):
        """正常对照：退出码 0 + Google OAuth 判 in；退出码 1 + 主账号未登录文字判 out。"""
        self.set_behavior({
            "status_stdout": f"Signed in as {A} (Google OAuth).\n",
            "status_exit_code": 0,
        })
        self.assertEqual(S.login_status()[:2], ("in", A))

        self.set_behavior({
            "status_stdout": "You are not logged into Antigravity.\n",
            "status_exit_code": 1,
        })
        self.assertEqual(S.login_status()[:2], ("out", None))


# ======================================================================== 丁10：恢复时间与显示

class ResetPassedDisplayBugD10Test(Review2Base):
    """丁10：查的那一刻恢复时间已过去的照实显示 0% 且不提前重查；查后才过的显示 ≈100% 且触发重查。"""

    def _gemini_cells(self, row: str) -> list[str]:
        """list 表格里某个号那一行的「Gemini 5h」「Gemini 周」两格（每格只取百分比那一段）。"""
        cells = row.split()
        pos = next(i for i, c in enumerate(cells) if "@" in c)
        rest = [c for c in cells[pos + 1:] if c.endswith("%")]
        return rest[:2]

    def test_d10_reset_not_after_query_shows_zero_and_skips_early_requery(self):
        """reset <= at <= now：fmt_bucket 返回 0%、端到端 list 显示 0% 不含 ≈100%、reset_passed 为 False。"""
        now = dt.datetime(2026, 6, 1, 12, 0, 0, tzinfo=dt.timezone.utc)
        at = (now - dt.timedelta(minutes=5)).isoformat()
        for label, reset_iso in (
            ("reset 早于 at", (now - dt.timedelta(hours=1)).isoformat()),
            ("reset 等于 at", at),
        ):
            with self.subTest(case=label):
                bucket = {"remaining": 0.0, "reset": reset_iso}
                self.assertEqual(S.fmt_bucket(bucket, now, at), "0%")
                usage = {
                    "at": at,
                    "buckets": {
                        "gemini-5h": bucket,
                        "gemini-weekly": {"remaining": 0.5, "reset": "2099-01-01T00:00:00Z"},
                    },
                }
                self.assertFalse(S.reset_passed(usage, "gemini", now))
                # 真正决定「要不要提前重查」的是 _needs_query：5 分钟前查成功的，还在缓存期里，不该重查
                acc = {"checked_at": at, "last_kind": "ok", "check_ok": True, "usage": usage}
                self.assertFalse(S._needs_query(acc, S.CONFIG_DEFAULTS, now))

        # 端到端 list：假 agy 返回过去 1 小时的 _reset 和 gemini-5h: 0
        self.set_live(cred(A))
        self.run_swap("save")
        past_reset = (S.now_utc() - dt.timedelta(hours=1)).isoformat()
        self.set_quota(**{A: {"gemini-5h": 0, "_reset": past_reset}})
        r = self.run_swap("list")
        row = next(line for line in r.stdout.splitlines() if A in line)
        # 按列核对（「100%」里也有「0%」这几个字，不能只看这一行里有没有）：Gemini 5h、Gemini 周 两列
        self.assertEqual(self._gemini_cells(row), ["0%", "25%"])
        self.assertNotIn("≈100%", r.stdout)
        usage_saved = self.acct(0)["usage"]
        self.assertEqual(S.effective_remaining(usage_saved, "gemini"), 0.0)
        self.assertFalse(S.reset_passed(usage_saved, "gemini", S.now_utc()))

        # 随后 list --cached 同样不能把刚查到的 0% 渲染成 ≈100%
        r_cached = self.run_swap("list", "--cached")
        row_cached = next(line for line in r_cached.stdout.splitlines() if A in line)
        self.assertEqual(self._gemini_cells(row_cached), ["0%", "25%"])
        self.assertNotIn("≈100%", r_cached.stdout)

    def test_d10_reset_passed_after_query_shows_approx_100_and_triggers_requery(self):
        """at < reset <= now：fmt_bucket 返回 ≈100%、端到端 list --cached 显示 ≈100%、reset_passed 为 True。"""
        now = dt.datetime(2026, 6, 1, 12, 0, 0, tzinfo=dt.timezone.utc)
        at = (now - dt.timedelta(hours=2)).isoformat()
        for label, reset_iso in (
            ("at < reset < now", (now - dt.timedelta(minutes=30)).isoformat()),
            ("at < reset == now", now.isoformat()),
        ):
            with self.subTest(case=label):
                bucket = {"remaining": 0.0, "reset": reset_iso}
                self.assertEqual(S.fmt_bucket(bucket, now, at), "≈100%")
                usage = {
                    "at": at,
                    "buckets": {
                        "gemini-5h": bucket,
                        "gemini-weekly": {"remaining": 0.5, "reset": "2099-01-01T00:00:00Z"},
                    },
                }
                self.assertTrue(S.reset_passed(usage, "gemini", now))
                # 才查过 10 分钟（还在 900 秒缓存期里），但相关额度在查到之后过了恢复时间：要提前重查
                fresh = (now - dt.timedelta(minutes=10)).isoformat()
                acc = {"checked_at": fresh, "last_kind": "ok", "check_ok": True, "usage": usage}
                self.assertTrue(S._needs_query(acc, S.CONFIG_DEFAULTS, now))
                # 对照：恢复时间还没到的，缓存期里不重查
                later = dict(usage, buckets=dict(usage["buckets"], **{
                    "gemini-5h": {"remaining": 0.0, "reset": (now + dt.timedelta(minutes=1)).isoformat()}}))
                self.assertFalse(S._needs_query(dict(acc, usage=later), S.CONFIG_DEFAULTS, now))

        # 端到端 list --cached：缓存里 at 在 2 小时前、reset 在 30 分钟前、remaining 为 0
        self.set_live(cred(A))
        self.run_swap("save")
        cur_now = S.now_utc()
        pool = self.pool()
        pool["accounts"][0]["usage"]["at"] = (cur_now - dt.timedelta(hours=2)).isoformat(timespec="seconds")
        pool["accounts"][0]["usage"]["buckets"]["gemini-5h"] = {
            "remaining": 0.0,
            "reset": (cur_now - dt.timedelta(minutes=30)).isoformat(timespec="seconds"),
        }
        self.write_pool(pool)

        r = self.run_swap("list", "--cached")
        row = next(line for line in r.stdout.splitlines() if A in line)
        self.assertEqual(self._gemini_cells(row), ["≈100%", "25%"], "只有过了恢复时间的那一格标成推算，别的格照旧")
        self.assertTrue(S.reset_passed(self.acct(0)["usage"], "gemini", S.now_utc()))

    def _candidate_u_cached_at_zero(self, t0: dt.datetime, *, taken_ago: int, reset_ago: int):
        """现场 A（5h 额度用光）、候选 U。把池里 U 的缓存改成：taken_ago 秒前查到 5h 额度 0%、
        它的恢复时间在 reset_ago 秒前。U 实际上已经恢复（假 agy 会答 5h 100%、周 75%）。"""
        _seed_au(self)
        self.set_quota(**{A: {"gemini-5h": 0.0}, U: {"gemini-5h": 1.0, "gemini-weekly": 0.75}})
        pool = self.pool()
        at = (t0 - dt.timedelta(seconds=taken_ago)).isoformat()
        u = pool["accounts"][1]
        u["checked_at"] = at
        u["usage"]["at"] = at
        u["usage"]["buckets"]["gemini-5h"] = {
            "remaining": 0.0, "reset": (t0 - dt.timedelta(seconds=reset_ago)).isoformat()}
        self.write_pool(pool)
        self.clear_calls()

    def test_d10_auto_requeries_early_when_reset_passed_after_the_query(self):
        """提前重查这件事本身（不只是 reset_passed 这个函数）：候选 U 缓存里是 0%，5 分钟前才查的、还在缓存期里，
        但它的恢复时间在「查到之后」过去了 → 这一轮就在临时目录里重查它，发现已经恢复，切过去。"""
        t0 = S.now_utc().replace(microsecond=0)
        self._candidate_u_cached_at_zero(t0, taken_ago=300, reset_ago=60)
        with mock.patch.object(S, "now_utc", return_value=t0):
            msg = S.auto_cycle(dict(S.CONFIG_DEFAULTS))
        self.assertEqual(len(_iso_usage_calls(self)), 1, f"恢复时间在查到之后过了，要提前重查一次；输出：{msg}")
        self.assertIn(f"已切换到 #2 {U}", msg)
        self.assertEqual(self.live_email(), U)
        self.assertAlmostEqual(self.acct(1)["usage"]["buckets"]["gemini-5h"]["remaining"], 1.0)

    def test_d10_auto_does_not_requery_every_round_for_a_reset_time_already_past_when_queried(self):
        """和上一条相对：查的那一刻恢复时间就已经过去了（服务器给的时间不准）——照查到的 0% 算，
        缓存期内连着两轮都不为它重查，也不切。"""
        t0 = S.now_utc().replace(microsecond=0)
        self._candidate_u_cached_at_zero(t0, taken_ago=300, reset_ago=3600)
        cached = copy.deepcopy(self.acct(1))
        for round_no, now in enumerate((t0, t0 + dt.timedelta(seconds=300)), 1):
            with self.subTest(round=round_no):
                self.clear_calls()
                with mock.patch.object(S, "now_utc", return_value=now):
                    msg = S.auto_cycle(dict(S.CONFIG_DEFAULTS))
                self.assertEqual(_iso_usage_calls(self), [], f"第 {round_no} 轮不该为过期的恢复时间去重查；输出：{msg}")
                self.assertIn("等恢复", msg)
                self.assertEqual(self.live_email(), A)
                self.assertEqual(self.acct(1), cached, "U 的记录没人动过")
                self.assertNotIn("last_switch_at", self.pool())

    def test_d10_use_prints_the_number_it_just_got_not_approx_100(self):
        """切过去之后打印的那一行额度也是显示：刚查到 0%、服务器给的恢复时间却已经过去 —— 照实显示 0%，不标 ≈100%。"""
        _seed_au(self)
        past_reset = (S.now_utc() - dt.timedelta(hours=1)).isoformat()
        self.set_quota(**{U: {"gemini-5h": 0, "_reset": past_reset}})

        r = self.run_swap("use", "2")

        self.assertIn(f"已切换到 #2 {U}", r.stdout)
        line = next(ln for ln in r.stdout.splitlines() if "Gemini 5h" in ln)
        self.assertIn("Gemini 5h 0%", line)
        self.assertIn("Gemini 周 75%", line)
        self.assertNotIn("≈", r.stdout)
        self.assertEqual(S.effective_remaining(self.acct(1)["usage"], "gemini"), 0.0)


# ======================================================================== 丁11：删文件与清记录后的目录落盘顺序

class FsyncDirOrderBugD11Test(Review2Base):
    """丁11（含 M04）：放入、撤回拿走文件后必须同步所在目录，清切换记录后必须同步数据目录。"""

    def _seed_au(self):
        """池里准备 #1 A（老登录 + SCOPE）、#2 U（新版登录 + SESSION，无 SCOPE），现场为 A。"""
        self.set_live(cred(A))
        self.put(SCOPE, "A-scope")
        self.run_swap("save")
        self.run_swap("add", stdin=U + "\n")
        self.assertEqual(self.emails(), [A, U])
        self.assertEqual(set(self.acct(0)["files"]), {LEGACY, SCOPE})
        self.assertEqual(set(self.acct(1)["files"]), {UNIFIED, SESSION})

    @contextlib.contextmanager
    def _record_io(self, events: list):
        """包装 os.unlink / _fsync_dir / save_pool / clear_journal，仍调用真实实现并记录完整顺序。"""
        real_unlink = os.unlink
        real_fsync_dir = S._fsync_dir
        real_save_pool = S.save_pool
        real_clear_journal = S.clear_journal

        def tracked_unlink(path, *args, **kwargs):
            res = real_unlink(path, *args, **kwargs)
            events.append(("unlink", os.path.normpath(os.fspath(path))))
            return res

        def tracked_fsync_dir(d):
            res = real_fsync_dir(d)
            events.append(("fsync_dir", os.path.normpath(d)))
            return res

        def tracked_save_pool(pool):
            kind = "commit" if "last_txn" in pool else "other"
            events.append(("save_pool_start", kind))
            res = real_save_pool(pool)
            events.append(("save_pool_end", kind))
            return res

        def tracked_clear_journal():
            events.append(("clear_journal_start",))
            res = real_clear_journal()
            events.append(("clear_journal_end",))
            return res

        with mock.patch.object(os, "unlink", side_effect=tracked_unlink), \
                mock.patch.object(S, "_fsync_dir", side_effect=tracked_fsync_dir), \
                mock.patch.object(S, "save_pool", side_effect=tracked_save_pool), \
                mock.patch.object(S, "clear_journal", side_effect=tracked_clear_journal):
            yield

    def test_d11_apply_fsyncs_auth_and_conf_before_commit_and_data_dir_after_clear_journal(self):
        """A→U 放入时：删 LEGACY 后同步 AUTH_DIR、删 SCOPE 后同步 CONF_DIR（均在提交前）；清记录后同步 data_dir。"""
        self._seed_au()
        auth_dir = os.path.normpath(os.path.join(self.home, S.AUTH_DIR))
        conf_dir = os.path.normpath(os.path.join(self.home, S.CONF_DIR))
        data_dir = os.path.normpath(self.data_dir)
        legacy_path = os.path.normpath(self.path(LEGACY))
        scope_path = os.path.normpath(self.path(SCOPE))
        jpath = os.path.normpath(S.journal_path())

        events: list = []
        with self._record_io(events):
            rc, _out, err = self.call("use", "2")

        self.assertEqual(rc, 0, err)
        self.assertEqual(self.live_email(), U)
        self.assertFalse(self.journal_exists())

        i_del_legacy = events.index(("unlink", legacy_path))
        i_del_scope = events.index(("unlink", scope_path))
        i_commit = events.index(("save_pool_start", "commit"))
        i_cj_start = events.index(("clear_journal_start",))
        i_del_journal = events.index(("unlink", jpath))
        i_cj_end = events.index(("clear_journal_end",))

        self.assertLess(i_del_legacy, i_commit)
        self.assertIn(
            ("fsync_dir", auth_dir),
            events[i_del_legacy + 1:i_commit],
            f"删掉 LEGACY 后、最终提交 save_pool 前必须对 AUTH_DIR 调 _fsync_dir；events={events}",
        )
        self.assertLess(i_del_scope, i_commit)
        self.assertIn(
            ("fsync_dir", conf_dir),
            events[i_del_scope + 1:i_commit],
            f"删掉 SCOPE 后、最终提交 save_pool 前必须对 CONF_DIR 调 _fsync_dir；events={events}",
        )
        self.assertLess(i_commit, i_cj_start)
        self.assertLess(i_cj_start, i_del_journal)
        self.assertLess(i_del_journal, i_cj_end)
        self.assertIn(
            ("fsync_dir", data_dir),
            events[i_del_journal + 1:i_cj_end],
            f"clear_journal 删掉 switch-journal.json 后必须对 data_dir 调 _fsync_dir（M04）；events={events}",
        )

    def test_d11_rollback_fsyncs_auth_before_clear_journal_and_data_dir_after_clear_journal(self):
        """A→U 验证失败撤回时：拿走 UNIFIED 和 SESSION 后、清记录前必须同步 AUTH_DIR；清记录后同步 data_dir。"""
        self._seed_au()
        self.set_behavior({
            "per_email": {
                U: {"status_stdout": "Not signed in.\n", "status_exit_code": 1},
            }
        })
        auth_dir = os.path.normpath(os.path.join(self.home, S.AUTH_DIR))
        data_dir = os.path.normpath(self.data_dir)
        unified_path = os.path.normpath(self.path(UNIFIED))
        session_path = os.path.normpath(self.path(SESSION))
        jpath = os.path.normpath(S.journal_path())

        events: list = []
        with self._record_io(events):
            rc, _out, _err = self.call("use", "2")

        self.assertEqual(rc, 1)
        self.assertEqual(self.live_email(), A)
        self.assertEqual(self.read(SCOPE), "A-scope")
        self.assertFalse(self.exists(UNIFIED))
        self.assertFalse(self.exists(SESSION))
        self.assertFalse(self.journal_exists())

        i_del_unified = events.index(("unlink", unified_path))
        i_del_session = events.index(("unlink", session_path))
        i_last_del = max(i_del_unified, i_del_session)
        i_cj_start = events.index(("clear_journal_start",))
        i_del_journal = events.index(("unlink", jpath))
        i_cj_end = events.index(("clear_journal_end",))

        self.assertLess(i_last_del, i_cj_start)
        self.assertIn(
            ("fsync_dir", auth_dir),
            events[i_last_del + 1:i_cj_start],
            f"撤回拿走 UNIFIED 和 SESSION 后、clear_journal 前必须对 AUTH_DIR 调 _fsync_dir；events={events}",
        )
        self.assertLess(i_cj_start, i_del_journal)
        self.assertLess(i_del_journal, i_cj_end)
        self.assertIn(
            ("fsync_dir", data_dir),
            events[i_del_journal + 1:i_cj_end],
            f"撤回里 clear_journal 删掉记录后必须对 data_dir 调 _fsync_dir（M04）；events={events}",
        )


# ======================================================================== 丁12：add 编号、recover 北京时间、现场 scope 读不全

class AddRecoverAndIncompleteScopeBugD12Test(Review2Base):
    """丁12：add 按最终池给编号、recover 显示北京时间、现场 scope 超限时拒绝动现场与池。"""

    def _make_src_u(self) -> str:
        src = os.path.join(self.home, "src_u")
        os.makedirs(os.path.join(src, S.AUTH_DIR), exist_ok=True)
        with open(os.path.join(src, UNIFIED), "w", encoding="utf-8") as f:
            json.dump(cred(U, unified=True), f)
        with open(os.path.join(src, SESSION), "w", encoding="utf-8") as f:
            f.write("")
        return src

    def test_d12_add_prints_final_index_after_earlier_account_is_removed(self):
        """导入时 U 原为 #2，返回后打印编号前 #1 A 被删：输出必须写 #1，绝不能写 #2。"""
        self.set_live(cred(A))
        self.run_swap("save")
        src_u = self._make_src_u()
        real_import = S._import_login

        def import_then_rm_first(files):
            res = real_import(files)
            self.assertEqual(self.emails(), [A, U], "刚存进池时 U 应排在 #2")
            self.run_swap("rm", "1", "-y")
            self.assertEqual(self.emails(), [U])
            return res

        with mock.patch.object(S, "_import_login", side_effect=import_then_rm_first):
            rc, out, err = self.call("add", "--from", src_u)

        self.assertEqual(rc, 0, err)
        self.assertIn("#1", out)
        self.assertIn("use 1", out)
        self.assertNotIn("#2", out)
        self.assertNotIn("use 2", out)

    def test_d12_add_does_not_crash_if_imported_account_is_deleted_immediately(self):
        """刚存进池的 U 在打印编号前就被别的命令删掉：add 不崩溃并如实说明已被删掉。"""
        self.set_live(cred(A))
        self.run_swap("save")
        src_u = self._make_src_u()
        real_import = S._import_login

        def import_then_rm_self(files):
            res = real_import(files)
            self.assertEqual(self.emails(), [A, U])
            self.run_swap("rm", "2", "-y")
            self.assertEqual(self.emails(), [A])
            return res

        with mock.patch.object(S, "_import_login", side_effect=import_then_rm_self):
            rc, out, err = self.call("add", "--from", src_u)

        self.assertEqual(rc, 0, err)
        self.assertNotIn("Traceback", err)
        self.assertIn(U, out)
        self.assertIn("删掉了", out)
        self.assertNotIn("它在池里是 #", out)

    def test_d12_recover_shows_beijing_time_for_cross_day_utc_started_at(self):
        """卡住的切换记录 started_at 为跨日 UTC 时间，无参数 recover 返回 1 并显示换算后的北京时间。"""
        self.set_live(cred(A))
        self.run_swap("save")
        self.run_swap("add", stdin=U + "\n")
        before = dict(self.acct(0)["files"])
        target = dict(self.acct(1)["files"])

        self.make_journal(before, U, target, started_at="2026-06-01T18:30:45+00:00")
        os.unlink(self.path(LEGACY))
        self.put(UNIFIED, "{")  # 不可解析主文件，令自动恢复停在 stuck

        r = self.run_swap("recover", ok=False)
        self.assertEqual(r.returncode, 1)
        self.assertIn("北京时间 06-02 02:30:45", r.stdout)
        self.assertNotIn("18:30:45", r.stdout)
        self.assertTrue(self.journal_exists())
        self.assertEqual(self.read(UNIFIED), "{")

    def test_d12_bad_journal_hint_hides_tokens_and_terminal_controls(self):
        live = {LEGACY: json.dumps(cred(A))}
        S.apply_exact(self.home, live)
        synthetic = "ya29.synthetic-fixture"
        raw = json.dumps({"target_email": "test\x1b[31m\n" + synthetic,
                          "started_at": "9999-12-31T23:59:59+00:00"})
        self.write_raw_journal(raw)
        self.clear_calls()
        rc, out, err = self.call("recover")
        self.assertEqual(rc, 1)
        self.assertIn("记录里写的是切到 test", err)
        self.assertIn("[已隐藏]", err)
        self.assertNotIn(synthetic, out + err)
        self.assertNotIn("\x1b", out + err)
        self.assertEqual(err.count("\n"), 1, "不能把记录里的换行直接打到终端")
        self.assertIn("换算不了北京时间", err)
        self.assertNotIn("北京时间 9999", err)
        # 不能只抛错或者把原串丢掉：保留带原时差的原值，并明确这不是北京时间。
        self.assertIn("9999-12-31T23:59:59+00:00", err)
        self.assertEqual(self.journal_bytes(), raw.encode())
        self.assertEqual(self.live_files(), live)
        self.assertEqual(self.agy_calls(), [])
        self.assertFalse(os.path.exists(self.pool_path))

    def test_d12_oversized_live_scope_blocks_save_use_and_auto_without_touching_files(self):
        """现场 SCOPE 超过 MAX_AUTH_FILE 时，save/use 2 报错、auto --once 不换号，三者均逐字节不动现场与池。"""
        self.set_live(cred(A))
        self.put(SCOPE, "A-scope")
        self.run_swap("save")
        self.run_swap("add", stdin=U + "\n")
        self.set_quota(**{A: {"gemini-5h": 0}})  # 让 auto --once 原本应触发换号

        oversized = "x" * (S.MAX_AUTH_FILE + 1)
        self.put(SCOPE, oversized)

        legacy_before = self.read_bytes(self.path(LEGACY))
        scope_before = self.read_bytes(self.path(SCOPE))
        pool_before = self.read_bytes(self.pool_path)
        self.clear_calls()

        def assert_untouched(stage: str):
            self.assertEqual(self.read_bytes(self.path(LEGACY)), legacy_before, f"{stage} 不得改动现场令牌")
            self.assertEqual(self.read_bytes(self.path(SCOPE)), scope_before, f"{stage} 不得改动现场 scope")
            self.assertFalse(self.exists(UNIFIED), f"{stage} 不得写入新令牌")
            self.assertFalse(self.exists(SESSION), f"{stage} 不得写入新 session")
            self.assertEqual(self.read_bytes(self.pool_path), pool_before, f"{stage} 不得改动账号池")
            self.assertFalse(self.journal_exists(), f"{stage} 不得留下切换记录")
            self.assertEqual(self.agy_calls(), [], f"{stage} 不应调用 agy")

        r_save = self.run_swap("save", ok=False)
        self.assertIn("读不完整", r_save.stderr)
        assert_untouched("save")

        r_use = self.run_swap("use", "2", ok=False)
        self.assertIn("读不完整", r_use.stderr)
        assert_untouched("use 2")

        r_auto = self.run_swap("auto", "--once")
        self.assertIn("读不完整", r_auto.stdout)
        self.assertNotIn("已切换到", r_auto.stdout)
        assert_untouched("auto --once")

    def test_d12_unreadable_live_does_not_block_commands_that_never_touch_live(self):
        """代码顶部第 4 条括号里的后半句：现场读不全时，查别的号（list -r）、从别的目录导入（add --from）、
        删池里的记录（rm）照常能做 —— 它们不碰现场。但现场一个字节都不能动，读不全的现场也不能收进池。"""
        self.set_live(cred(A))
        self.put(SCOPE, "A-scope")
        self.run_swap("save")
        self.run_swap("add", stdin=U + "\n")
        a_rt = self.pooled(0)["token"]["refresh_token"]
        u_access = self.pooled(1, UNIFIED)["token"]["access_token"]

        # 现场还是 A 的那一次登录，但访问令牌和池里不一样（好认出「现场有没有被收进池」），scope 大得读不了
        self.put(LEGACY, json.dumps(cred(A, access="live-only", rt=a_rt)))
        self.put(SCOPE, "x" * (S.MAX_AUTH_FILE + 1))
        legacy_before = self.read_bytes(self.path(LEGACY))
        scope_before = self.read_bytes(self.path(SCOPE))

        def assert_live_untouched(stage: str):
            self.assertEqual(self.read_bytes(self.path(LEGACY)), legacy_before, f"{stage} 不得改动现场令牌")
            self.assertEqual(self.read_bytes(self.path(SCOPE)), scope_before, f"{stage} 不得改动现场 scope")
            self.assertFalse(self.exists(UNIFIED), f"{stage} 不得往现场放别的登录")
            self.assertFalse(self.exists(SESSION))
            self.assertFalse(self.journal_exists(), f"{stage} 不得留下切换记录")
            self.assertEqual(self.home_calls(), [], f"{stage} 不该在现场调 agy")
            self.assertNotIn("live-only", self.acct(0)["files"][LEGACY], f"{stage} 不得把读不全的现场收进池")

        # 1. 查别的号：U 在临时目录里照常查成、照常收进池
        self.clear_calls()
        r_list = self.run_swap("list", "-r")
        self.assertIn("读不完整", r_list.stdout)
        self.assertEqual(self.pooled(1, UNIFIED)["token"]["access_token"], u_access + "+r", "U 应当真的查过并存好了")
        self.assertTrue(self.acct(1)["check_ok"])
        assert_live_untouched("list -r")

        # 2. 从别的目录导入
        src_c, _ = _make_source_dir(self.home, "src_c_rule4", LEGACY, cred(C))
        self.run_swap("add", "--from", src_c)
        self.assertEqual(self.emails(), [A, U, C])
        self.assertTrue(self.acct(2)["check_ok"])
        assert_live_untouched("add --from")

        # 读不全的现场不能排除同代冲突，刚导入的整组单独保存。
        import_baks = self.leftovers("replaced-")
        self.assertEqual(len(import_baks), 1)
        self.assertEqual(self.backup(import_baks[0])["email"], C)
        self.assertEqual(self.backup(import_baks[0])["files"], self.acct(2)["files"])

        # 3. 删池里的记录（删的不是现场这个号）
        u_files = dict(self.acct(1)["files"])
        self.run_swap("rm", "2", "-y")
        self.assertEqual(self.emails(), [A, C])
        baks = self.leftovers("replaced-")
        self.assertEqual(len(baks), 2)
        rm_bak, = set(baks) - set(import_baks)
        self.assertEqual(self.backup(rm_bak)["email"], U)
        self.assertEqual(self.backup(rm_bak)["files"], u_files)
        assert_live_untouched("rm")


# ======================================================================== rm：备份正确性与确认期间恢复

class RmBackupAndMidConfirmRecoveryTest(Review2Base):
    """rm 回归：删第二个号备份必须是第二个号（M24），等确认期间新切换记录须在第二次拿锁时处理（M18）。"""

    def _seed_abc_live_a(self):
        """池里准备 #1 A（老登录 + SCOPE）、#2 B（新版登录 + SESSION）、#3 C（老登录），现场摆成 A。"""
        self.set_live(cred(A))
        self.put(SCOPE, "A-scope")
        self.run_swap("save")
        self.set_live(cred(B, unified=True), UNIFIED)
        self.put(SESSION, "")
        os.unlink(self.path(SCOPE))
        self.run_swap("save")
        self.set_live(cred(C))
        self.run_swap("save")
        before = dict(self.acct(0)["files"])
        target = dict(self.acct(1)["files"])
        S.apply_exact(self.home, before)
        self.assertEqual(self.emails(), [A, B, C])
        self.assertEqual(self.live_email(), A)
        return before, target

    def test_rm_second_account_backs_up_b_not_a(self):
        """M24：池里 #1 A、#2 B，执行 rm 2 -y 时，replaced-* 备份里存的必须是 B 的登录，绝不能是 A。"""
        self.seed()
        a_before = copy.deepcopy(self.acct(0))
        b_files = dict(self.acct(1)["files"])
        self.run_swap("rm", "2", "-y")

        self.assertEqual(self.emails(), [A])
        baks = self.leftovers("replaced-")
        self.assertEqual(len(baks), 1)
        bak_path = os.path.join(self.data_dir, baks[0])
        self.assertEqual(stat.S_IMODE(os.stat(bak_path).st_mode), 0o600)
        with open(bak_path, encoding="utf-8") as f:
            bak = json.load(f)
        self.assertEqual(bak["email"], B)
        self.assertEqual(bak["files"], b_files)
        tok = json.loads(bak["files"][LEGACY])
        self.assertEqual(tok["id_token_email"], B)
        self.assertEqual(tok["token"]["refresh_token"], f"rt-{B}")
        self.assertNotIn("other_files", bak)
        self.assertEqual(self.acct(0), a_before, "留在池里的 A 一个字段都不能动")

    def test_rm_mid_confirm_rollbackable_journal_is_recovered_on_second_lock(self):
        """M18 子场景 1：等确认期间出现可自动撤回的 A→B 半截切换记录，确认后须撤回成 A、清记录并删掉 C。"""
        before, target = self._seed_abc_live_a()

        def inject_half_switch_and_confirm(_prompt):
            self.make_journal(before, B, target)
            # 现场摆成 A→B 切到一半（A 与 B 两边令牌并存）
            self.put(UNIFIED, target[UNIFIED])
            self.put(SESSION, target[SESSION])
            return "y"

        with mock.patch("builtins.input", side_effect=inject_half_switch_and_confirm):
            rc, out, err = self.call("rm", "3")

        self.assertEqual(rc, 0, err)
        self.assertEqual(self.emails(), [A, B])
        self.assertFalse(self.journal_exists(), "第二次拿锁必须处理并清掉确认期间产生的切换记录")
        self.assertEqual(self.live_files(), before, "半截切换必须撤回成切换前的 A")
        self.assertEqual(self.live_email(), A)
        self.assertIn("已恢复", out)
        baks = self.leftovers("replaced-")
        self.assertEqual(len(baks), 1)
        with open(os.path.join(self.data_dir, baks[0]), encoding="utf-8") as f:
            self.assertEqual(json.load(f)["email"], C)

    def test_rm_mid_confirm_stuck_journal_blocks_deletion_on_second_lock(self):
        """M18 子场景 2：等确认期间出现无法自动撤回的卡住记录，确认后须报错拒绝删除、C 仍在池中、记录留着。"""
        before, target = self._seed_abc_live_a()

        def inject_stuck_switch_and_confirm(_prompt):
            self.make_journal(before, B, target)
            os.unlink(self.path(LEGACY))
            self.put(UNIFIED, "{")  # 不可解析主文件，触发 stuck
            return "y"

        with mock.patch("builtins.input", side_effect=inject_stuck_switch_and_confirm):
            rc, _out, err = self.call("rm", "3")

        self.assertNotEqual(rc, 0)
        self.assertIn("agyswap recover", err)
        self.assertEqual(self.emails(), [A, B, C], "卡住的切换记录未了结前绝不能删掉 C")
        self.assertTrue(self.journal_exists())
        self.assertEqual(self.read(UNIFIED), "{")
        self.assertEqual(self.leftovers("replaced-"), [])


    def test_rm_mid_confirm_login_replaced_in_pool_is_not_deleted(self):
        """「同一个邮箱」不等于「同一次登录」对 rm 也算数：等确认的这会儿，池里这个邮箱被换成了另一次登录
        （比如别的终端重新 add 了它）—— 用户确认删的是刚才那一次，不能把新换上的这一次删掉。"""
        self._seed_abc_live_a()
        new_c = {LEGACY: json.dumps(cred(C, rt="rt-c-relogin-while-confirming"))}

        def replace_c_and_confirm(_prompt):
            pool = self.pool()
            self.assertEqual(pool["accounts"][2]["email"], C)
            pool["accounts"][2]["files"] = dict(new_c)
            self.write_pool(pool)
            return "y"

        with mock.patch("builtins.input", side_effect=replace_c_and_confirm):
            rc, out, err = self.call("rm", "3")

        self.assertEqual(rc, 1)
        self.assertNotIn("Traceback", err)
        self.assertIn("另一次登录", err)
        self.assertNotIn("已从池里删掉", out)
        self.assertEqual(self.emails(), [A, B, C])
        self.assertEqual(self.acct(2)["files"], new_c, "新换上的这一次登录原样留在池里")
        self.assertEqual(self.leftovers("replaced-"), [], "没删就不该留「删掉的这份」的备份")
        self.assertNotIn("unmanaged", self.pool())
        self.assertEqual(self.live_email(), A)


# ======================================================================== add --from：status 失败但 usage 正常（M15）

class AddFromStatusFailUsageOkTest(Review2Base):
    """M15：add --from 在 login --status 失败时，哪怕 usage 正常成功，也必须拒绝入池且不动来源目录。"""

    def _prepare_src_c(self) -> tuple[str, dict[str, bytes]]:
        src = os.path.join(self.home, "src_c")
        os.makedirs(os.path.join(src, S.AUTH_DIR), exist_ok=True)
        os.makedirs(os.path.join(src, S.CONF_DIR), exist_ok=True)
        with open(os.path.join(src, LEGACY), "w", encoding="utf-8") as f:
            json.dump(cred(C), f)
        with open(os.path.join(src, SCOPE), "w", encoding="utf-8") as f:
            f.write("C-scope")
        return src, self._snapshot_dir_bytes(src)

    def _snapshot_dir_bytes(self, root: str) -> dict[str, bytes]:
        snap: dict[str, bytes] = {}
        for base, _dirs, names in os.walk(root):
            for n in sorted(names):
                full = os.path.join(base, n)
                snap[os.path.relpath(full, root)] = self.read_bytes(full)
        return snap

    def _assert_rejected(self, behavior: dict):
        self.set_live(cred(A))
        self.run_swap("save")
        pool_before = self.read_bytes(self.pool_path)
        src_c, src_before = self._prepare_src_c()
        self.set_behavior(behavior)
        self.clear_calls()

        r = self.run_swap("add", "--from", src_c, ok=False)
        self.assertEqual(r.returncode, 1)
        self.assertNotIn("Traceback", r.stderr)
        self.assertIn("认不出", r.stderr)
        self.assertNotIn("已加入", r.stdout)
        self.assertEqual(self.emails(), [A])
        self.assertEqual(self.read_bytes(self.pool_path), pool_before)
        self.assertEqual(self._snapshot_dir_bytes(src_c), src_before, "来源目录必须逐字节不变")
        # 明确不存：来源目录还在，临时副本不用留，也不能丢在原处
        self.assertEqual(self.leftovers("kept-iso-"), [])
        self.assertEqual(self.leftovers("iso-"), [])
        self.assertEqual(self.live_email(), A)
        called_cmds = [c["args"][:2] for c in self.agy_calls()]
        self.assertIn(["login", "--status"], called_cmds)
        self.assertNotIn(["usage", "--json"], called_cmds, "status 校验没过时不应继续调 usage")

    def test_add_from_rejects_status_not_signed_in_code_1_even_when_usage_ok(self):
        """status 返回退出码 1 与 Not signed in.、usage 保持正常成功：必须拒绝导入。"""
        self._assert_rejected({
            "status_stdout": "Not signed in.\n",
            "status_exit_code": 1,
        })

    def test_add_from_rejects_status_weird_code_2_even_when_usage_ok(self):
        """status 返回退出码 2 与 weird、usage 保持正常成功：必须拒绝导入。"""
        self._assert_rejected({
            "status_stdout": "weird\n",
            "status_exit_code": 2,
        })

    def test_add_from_rejects_status_mismatched_email_even_when_usage_ok(self):
        """status 返回退出码 0 但认成别的邮箱、usage 保持正常成功：必须拒绝导入。"""
        self._assert_rejected({
            "status_stdout": "Signed in as other@example.com.\n",
            "status_exit_code": 0,
        })


# ======================================================================== same_login 边界（M01 / M02）

class SameLoginBoundaryTest(Review2Base):
    """same_login 边界：无刷新令牌时严格按访问令牌区分；记号集合部分重叠必须返回 False。"""

    def test_01_without_refresh_token_uses_access_token_to_distinguish_logins(self):
        """无刷新令牌（省略/None/空串/纯空白）时，访问令牌不同 -> False，相同 -> True；且不能和同名刷新令牌混淆。"""
        for rt_mode in ("omit", "none", "empty", "spaces", "tabs"):
            with self.subTest(rt_mode=rt_mode):
                f1 = {LEGACY: json.dumps(_cred_no_rt(A, "access-alpha", rt_mode=rt_mode))}
                f2 = {LEGACY: json.dumps(_cred_no_rt(A, "access-beta", rt_mode=rt_mode))}
                f1_same = {LEGACY: json.dumps(_cred_no_rt(A, "access-alpha", rt_mode=rt_mode))}
                f1_unified = {UNIFIED: json.dumps(_cred_no_rt(A, "access-alpha", unified=True, rt_mode=rt_mode))}

                self.assertFalse(S.same_login(f1, f2), "没有刷新令牌时，不同访问令牌不能算同一次登录")
                self.assertTrue(S.same_login(f1, f1_same), "没有刷新令牌时，相同访问令牌应算同一次登录")
                self.assertTrue(S.same_login(f1, f1_unified), "无刷新令牌同访问令牌跨文件名迁移仍为同一次登录")

        # 访问令牌值恰好等于另一个文件的刷新令牌值：前缀 a: vs r: 必须区分
        only_access = {LEGACY: json.dumps(_cred_no_rt(A, "same-literal", rt_mode="omit"))}
        has_refresh = {LEGACY: json.dumps(cred(A, access="other", rt="same-literal"))}
        self.assertFalse(S.same_login(only_access, has_refresh))

    def test_02_partial_overlap_of_login_key_sets_returns_false(self):
        """两边登录记号集合只有部分重叠时（如 {r:1} vs {r:1, r:2} 或 {r:1, r:2} vs {r:2, r:3}），same_login 必须返回 False。"""
        r1 = json.dumps(cred(A, rt="rt-1"))
        r2_u = json.dumps(cred(A, unified=True, rt="rt-2"))
        r2_l = json.dumps(cred(A, rt="rt-2"))
        r3_u = json.dumps(cred(A, unified=True, rt="rt-3"))
        r1_u = json.dumps(cred(A, unified=True, rt="rt-1"))

        single_r1 = {LEGACY: r1}
        dual_r1_r2 = {LEGACY: r1, UNIFIED: r2_u}
        dual_r2_r3 = {LEGACY: r2_l, UNIFIED: r3_u}
        dual_same_r1 = {LEGACY: r1, UNIFIED: r1_u}

        # 部分重叠：绝不能判 True
        self.assertFalse(S.same_login(single_r1, dual_r1_r2))
        self.assertFalse(S.same_login(dual_r1_r2, single_r1))
        self.assertFalse(S.same_login(dual_r1_r2, dual_r2_r3))
        self.assertFalse(S.same_login(dual_r2_r3, dual_r1_r2))

        # 无刷新令牌时的部分重叠同样返回 False
        a1 = json.dumps(_cred_no_rt(A, "at-1"))
        a2_u = json.dumps(_cred_no_rt(A, "at-2", unified=True))
        a2_l = json.dumps(_cred_no_rt(A, "at-2"))
        a3_u = json.dumps(_cred_no_rt(A, "at-3", unified=True))
        self.assertFalse(S.same_login({LEGACY: a1}, {LEGACY: a1, UNIFIED: a2_u}))
        self.assertFalse(S.same_login({LEGACY: a1, UNIFIED: a2_u}, {LEGACY: a2_l, UNIFIED: a3_u}))

        # 对照：双文件但同一记号集合相等 -> True；空集合 -> False
        self.assertTrue(S.same_login(single_r1, dual_same_r1))
        self.assertFalse(S.same_login({}, {}))
        self.assertFalse(S.same_login({}, single_r1))


if __name__ == "__main__":
    unittest.main()
