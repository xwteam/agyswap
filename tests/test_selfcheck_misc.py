"""自查第二遍里其余保护项的回归测试。

规矩出处：agyswap.py 顶部六条、docs/PLAN-0.5.md 第一、三、五、九节。
范围：
  a) cmd_list：未提交切换记录在途中被打断 / 存池出错时，已撤回提示先落到标准错误、异常与退出码照旧；正常跑完不重复；--json 同理。
  b) load_journal：令牌写成 {"b64": ...} 的合法 UTF-8 文本且 before_state 照实 → 合格且能撤回；
     before_state 写错 / step 为负数、超单子长度、布尔值、字符串 → 不合格（recover 只能 --discard）；
     省略 step → 合格，按单子上全部文件都可能碰过处理。
  c) _bad_journal_hint：不合格记录里的 target_email 带换行、控制符、令牌样式串（ya29.…、1//…、JWT）时，
     recover 报错不含控制字符、令牌被遮蔽、长度受限。
  d) _bj / 时间显示：9999-12-31T23:59:59+00:00 在 recover / status / pause 下不崩且不标成「北京时间」；
     正常时间仍按 UTC+8 正确显示为北京时间。
  e) save_pool / config：账号池或配置含 3000 层嵌套 JSON（读得进）时，
     list / save / use / rm -y / auto --once / config threshold 9 均明确报错（退出码 1、不含「意外错误」），原文件字节不变。
  f) cmd_add：agy 找不到、agy 无执行权限、登录取消 → 报错且不留 login-* 目录；登录成功但验证失败 → 留着并打印路径。
  g) recover：不带参数自动了结时输出「…不算数；…」并返回 0；已提交时只清记录（不管带什么参数）；
     自动办法卡住时把具体原因和文件名带出来，不再一律说「没有动它」。
"""
from __future__ import annotations

import base64
import builtins
import contextlib
import datetime as dt
import errno
import io
import json
import os
import subprocess
import sys
import unittest
from unittest import mock

HERE = os.path.dirname(os.path.abspath(__file__))
if HERE not in sys.path:
    sys.path.insert(0, HERE)

from test_agyswap import A, AGYSWAP, B, C, LEGACY, SCOPE, Base, S, cred  # noqa: E402

OVERFLOW_ISO = "9999-12-31T23:59:59+00:00"
DEEP_LEVELS = 3000


def b64_text(text: str) -> dict:
    return {"b64": base64.b64encode(text.encode("utf-8")).decode("ascii")}


def _splice_deep_json(raw_text: str, depth: int = DEEP_LEVELS) -> str:
    """在 JSON 对象末尾插入 depth 层嵌套数组，并确认 json.loads 读得进。"""
    idx = raw_text.rfind("}")
    assert idx != -1
    nested = "[" * depth + "]" * depth
    head = raw_text[:idx].rstrip()
    sep = "" if head.endswith("{") else ","
    out = head + f'{sep}"extra":{nested}' + raw_text[idx:]
    # 确认确实「读得进」（解析不报 RecursionError）
    parsed = json.loads(out)
    assert isinstance(parsed, dict)
    return out


def _deep_readable_but_unwritable(depth: int = DEEP_LEVELS) -> bool:
    """这个解释器上，depth 层嵌套是不是「json.loads 读得进、照程序的写法 json.dumps 写不出」。

    两头都成立才造得出 DeepNestingSaveTest 要的现场，这取决于解释器的递归上限：Python 3.12 成立；
    3.11 在这个深度已经解析不了，3.13 在这个深度写得出来。
    """
    try:
        parsed = json.loads("[" * depth + "]" * depth)
    except RecursionError:
        return False
    try:
        json.dumps(parsed, ensure_ascii=False, indent=2, allow_nan=False)   # 和 agyswap 写账号池时的参数一样；写配置时少一个 allow_nan，不影响嵌套深度
    except RecursionError:
        return True
    return False


class MiscBase(Base):
    """在 Base 上补假 systemctl、过滤掉 PATH 里的真 agy，以及行为配置与文件读写小工具。"""

    def setUp(self):
        super().setUp()
        self.behavior = os.path.join(self.home, "behavior.json")
        self.setenv("FAKE_AGY_BEHAVIOR", self.behavior)
        stub = os.path.join(self.home, "stub-bin")
        os.makedirs(stub)
        sc = os.path.join(stub, "systemctl")
        with open(sc, "w", encoding="utf-8") as f:
            f.write("#!/bin/sh\necho inactive\nexit 3\n")
        os.chmod(sc, 0o755)
        rest = [d for d in self.env["PATH"].split(os.pathsep) if d and not os.path.exists(os.path.join(d, "agy"))]
        self.setenv("PATH", os.pathsep.join([stub, *rest]))

    def setenv(self, key: str, value: str | None):
        if value is None:
            self.env.pop(key, None)
            os.environ.pop(key, None)
        else:
            self.env[key] = value
            os.environ[key] = value

    def set_behavior(self, **cfg):
        with open(self.behavior, "w", encoding="utf-8") as f:
            json.dump(cfg, f)

    @property
    def journal_path(self) -> str:
        return os.path.join(self.data_dir, "switch-journal.json")

    @property
    def config_path(self) -> str:
        return os.path.join(self.data_dir, "config.json")

    @property
    def pause_path(self) -> str:
        return os.path.join(self.data_dir, "paused")

    def write_raw_journal(self, obj) -> bytes:
        os.makedirs(self.data_dir, exist_ok=True)
        raw = json.dumps(obj, ensure_ascii=False).encode("utf-8")
        with open(self.journal_path, "wb") as f:
            f.write(raw)
        return raw

    def write_pause(self, text: str) -> None:
        os.makedirs(self.data_dir, exist_ok=True)
        with open(self.pause_path, "w", encoding="utf-8") as f:
            f.write(text)

    def read_bytes(self, path: str) -> bytes:
        with open(path, "rb") as f:
            return f.read()

    def run_swap_env(self, *args, extra_env=None, unset=(), stdin="", ok=True):
        env = dict(self.env)
        for k in unset:
            env.pop(k, None)
        if extra_env:
            env.update(extra_env)
        r = subprocess.run([sys.executable, AGYSWAP, *args], env=env, input=stdin,
                           capture_output=True, text=True, timeout=120)
        if ok:
            self.assertEqual(r.returncode, 0, msg=f"stdout={r.stdout}\nstderr={r.stderr}")
        else:
            self.assertNotEqual(r.returncode, 0, msg=f"本该失败却成功了：{r.stdout}")
        return r


# ======================================================================== a) cmd_list

class CmdListWarnFlushTest(MiscBase):
    """a) cmd_list 在撤回未提交切换后被打断或存池出错，提示必须落到标准错误；正常跑完只出现一次。"""

    def _setup_uncommitted_a_to_b(self):
        self.seed()
        before = dict(self.acct(0)["files"])
        target = dict(self.acct(1)["files"])
        self.set_live(json.loads(target[LEGACY]))
        self.make_journal(before, B, target)
        return before, target

    def test_list_normal_shows_recovery_once(self):
        self._setup_uncommitted_a_to_b()
        rc, out, err = self.call("list")
        self.assertEqual(rc, 0)
        self.assertEqual(err, "")
        self.assertIn(f"上次切换到 {B}", out)
        self.assertIn("不算数；", out)
        self.assertIn(f"已恢复到切换前的 {A}", out)
        self.assertEqual(out.count("不算数；"), 1)
        self.assertFalse(self.journal_exists())
        self.assertEqual(self.live_email(), A)

    def test_list_print_error_mid_warnings_does_not_repeat_recovery_to_stderr(self):
        # 第一条提示已经打到 stdout，打第二条提示时出错：不再把第一条重打到 stderr
        self._setup_uncommitted_a_to_b()
        self.put(".gemini/antigravity-cli/antigravity-oauth-token.extra", "{}")
        real_print = builtins.print
        hit = 0

        def fail_second_warn(*args, **kwargs):
            nonlocal hit
            text = " ".join(str(a) for a in args)
            if "不认识的文件" in text and kwargs.get("file") is None:
                hit += 1
                raise BrokenPipeError("broken pipe")
            return real_print(*args, **kwargs)

        with mock.patch.object(builtins, "print", side_effect=fail_second_warn):
            rc, out, err = self.call("list")

        self.assertEqual(hit, 1)
        self.assertEqual(rc, 1)
        self.assertEqual(out.count("不算数；"), 1)
        self.assertEqual(err.count("不算数；"), 0)

    def test_list_json_normal_shows_recovery_once_in_warnings(self):
        self._setup_uncommitted_a_to_b()
        rc, out, err = self.call("list", "--json")
        self.assertEqual(rc, 0)
        self.assertEqual(err, "")
        data = json.loads(out)
        hits = [w for w in data["warnings"] if f"上次切换到 {B}" in w and "不算数；" in w and f"已恢复到切换前的 {A}" in w]
        self.assertEqual(len(hits), 1, msg=f"warnings={data['warnings']}")
        self.assertEqual(data["active"], A)
        self.assertFalse(self.journal_exists())
        self.assertEqual(self.live_email(), A)

    def test_list_keyboard_interrupt_in_query_flushes_warn_to_stderr(self):
        before, _target = self._setup_uncommitted_a_to_b()
        injected = 0

        def boom(*_a, **_kw):
            nonlocal injected
            injected += 1
            raise KeyboardInterrupt()

        with mock.patch.object(S, "query_usage", side_effect=boom):
            rc, out, err = self.call("list")

        self.assertEqual(injected, 1)
        self.assertEqual(rc, 130)
        self.assertEqual(out, "")
        self.assertIn(f"上次切换到 {B}", err)
        self.assertIn("不算数；", err)
        self.assertIn(f"已恢复到切换前的 {A}", err)
        self.assertIn("已中断", err)
        self.assertEqual(err.count("不算数；"), 1)
        self.assertFalse(self.journal_exists())
        self.assertEqual(self.live_files(), before)

    def test_cmd_list_reraises_keyboard_interrupt_and_oserror_unchanged(self):
        # 直接调 cmd_list，确认原异常类型没有被吞掉或改写，且 warn 先写到 stderr
        for exc_factory in (KeyboardInterrupt, lambda: OSError(errno.ENOSPC, "disk full")):
            with self.subTest(exc=exc_factory().__class__.__name__):
                self._setup_uncommitted_a_to_b()
                args = S.build_parser().parse_args(["list"])
                injected = 0

                def boom(*_a, **_kw):
                    nonlocal injected
                    injected += 1
                    raise exc_factory()

                target_fn = "query_usage" if isinstance(exc_factory(), KeyboardInterrupt) else "save_pool"
                out, err = io.StringIO(), io.StringIO()
                with mock.patch.object(S, target_fn, side_effect=boom), \
                        contextlib.redirect_stdout(out), contextlib.redirect_stderr(err):
                    with self.assertRaises(exc_factory().__class__):
                        S.cmd_list(args)
                self.assertEqual(injected, 1)
                self.assertEqual(out.getvalue(), "")
                self.assertIn(f"上次切换到 {B}", err.getvalue())
                self.assertIn("不算数；", err.getvalue())
                self.assertIn(f"已恢复到切换前的 {A}", err.getvalue())
                self.assertEqual(err.getvalue().count("不算数；"), 1)
                self.assertFalse(self.journal_exists())

    def test_list_oserror_in_save_pool_flushes_warn_to_stderr(self):
        self._setup_uncommitted_a_to_b()
        pool_before = self.read_bytes(self.pool_path)
        injected = 0

        def boom(_pool):
            nonlocal injected
            injected += 1
            raise OSError(errno.ENOSPC, "No space left on device")

        with mock.patch.object(S, "save_pool", side_effect=boom):
            rc, out, err = self.call("list")

        self.assertEqual(injected, 1)
        self.assertEqual(rc, 1)
        self.assertEqual(out, "")
        self.assertIn(f"上次切换到 {B}", err)
        self.assertIn("不算数；", err)
        self.assertIn(f"已恢复到切换前的 {A}", err)
        self.assertIn("读写文件时出错", err)
        self.assertEqual(err.count("不算数；"), 1)
        self.assertFalse(self.journal_exists())
        self.assertEqual(self.live_email(), A)
        self.assertEqual(self.read_bytes(self.pool_path), pool_before)

    def test_list_json_interrupt_and_oserror_flush_warn_to_stderr(self):
        cases = [
            ("query_usage", KeyboardInterrupt, 130, "已中断"),
            ("save_pool", lambda: OSError(errno.EIO, "io error"), 1, "读写文件时出错"),
        ]
        for patch_name, exc_factory, want_rc, want_err_kw in cases:
            with self.subTest(patch_name=patch_name):
                before, _target = self._setup_uncommitted_a_to_b()
                injected = 0

                def boom(*_a, **_kw):
                    nonlocal injected
                    injected += 1
                    raise exc_factory()

                with mock.patch.object(S, patch_name, side_effect=boom):
                    rc, out, err = self.call("list", "--json")

                self.assertEqual(injected, 1)
                self.assertEqual(rc, want_rc)
                self.assertEqual(out, "")
                self.assertIn(f"上次切换到 {B}", err)
                self.assertIn("不算数；", err)
                self.assertIn(f"已恢复到切换前的 {A}", err)
                self.assertIn(want_err_kw, err)
                self.assertEqual(err.count("不算数；"), 1)
                self.assertFalse(self.journal_exists())
                if patch_name == "query_usage":
                    self.assertEqual(self.live_files(), before)
                else:
                    self.assertEqual(self.live_email(), A)


# ======================================================================== b) load_journal

class LoadJournalValidationTest(MiscBase):
    """b) load_journal 的先统一写法再验身份、before_state、step 校验与省略 step 的保守口径。"""

    def _base_files(self):
        before = {LEGACY: json.dumps(cred(A)), SCOPE: "scope-a"}
        target = {LEGACY: json.dumps(cred(B)), SCOPE: "scope-b"}
        return before, target

    def _put_files(self, files: dict):
        for rel in S.KNOWN_FILES:
            if self.exists(rel):
                os.unlink(self.path(rel))
        for rel, content in files.items():
            self.put(rel, content)

    def test_b64_valid_utf8_tokens_and_matching_before_state_are_valid_and_rollback(self):
        before, target = self._base_files()
        j = S.new_journal(before, B, target)
        j["before"] = {k: b64_text(v) for k, v in before.items()}
        j["target_files"] = {k: b64_text(v) for k, v in target.items()}
        j["before_state"] = "ok"
        j["step"] = len(S.switch_plan(before, target))
        self.write_raw_journal(j)
        self.write_pool({"version": S.POOL_VERSION, "accounts": []})
        self._put_files(target)

        loaded = S.load_journal()
        self.assertIsNotNone(loaded)
        self.assertEqual(loaded["before"], before)
        self.assertEqual(loaded["target_files"], target)

        r = self.run_swap("recover")
        self.assertEqual(r.stderr, "")
        self.assertIn(f"上次切换到 {B}", r.stdout)
        self.assertIn("不算数；", r.stdout)
        self.assertIn(f"已恢复到切换前的 {A}", r.stdout)
        self.assertFalse(self.journal_exists())
        self.assertEqual(self.live_files(), before)

    def test_b64_canonicalized_before_switch_plan_step_limit(self):
        # 两边 SCOPE 字节相同，只是目标里写成 b64：统一写法后不在单子里，单子长度应为 1，step=2 必须判不合格
        before = {LEGACY: json.dumps(cred(A)), SCOPE: "same-scope"}
        target_plain = {LEGACY: json.dumps(cred(B)), SCOPE: "same-scope"}
        self.assertEqual(len(S.switch_plan(before, target_plain)), 1)

        j = S.new_journal(before, B, target_plain)
        j["target_files"] = {LEGACY: b64_text(target_plain[LEGACY]), SCOPE: b64_text("same-scope")}
        j["step"] = 1
        self.write_raw_journal(j)
        self.assertEqual(S.load_journal()["target_files"], target_plain)

        j["step"] = 2
        self.write_raw_journal(j)
        with self.assertRaises(S.Unrecovered):
            S.load_journal()

    def test_wrong_before_state_is_rejected_for_both_b64_and_plain(self):
        before, target = self._base_files()
        cases = [
            ("b64_claims_unknown", {k: b64_text(v) for k, v in before.items()},
             {k: b64_text(v) for k, v in target.items()}, "unknown"),
            ("plain_claims_none", before, target, "none"),
            ("plain_claims_mixed", before, target, "mixed"),
            ("empty_claims_ok", {}, target, "ok"),
        ]
        for label, b_files, t_files, bad_state in cases:
            with self.subTest(case=label):
                self._put_files(target)
                j = S.new_journal(before if b_files else {}, B, target)
                j["before"] = b_files
                j["target_files"] = t_files
                j["before_state"] = bad_state
                j["step"] = 1
                raw = self.write_raw_journal(j)

                with self.assertRaises(S.Unrecovered):
                    S.load_journal()
                self.assertEqual(self.live_files(), target)
                self.assertTrue(self.journal_exists())

                r = self.run_swap("recover", ok=False)
                self.assertEqual(r.returncode, 1)
                self.assertIn("不合格", r.stderr)
                self.assertIn("--discard", r.stderr)
                self.assertEqual(self.live_files(), target)

                r2 = self.run_swap("recover", "--restore", ok=False)
                self.assertEqual(r2.returncode, 1)
                self.assertIn("--discard", r2.stderr)
                self.assertEqual(self.live_files(), target)

                before_bads = set(self.leftovers("switch-journal.json.bad-"))
                r3 = self.run_swap("recover", "--discard")
                self.assertEqual(r3.returncode, 0)
                self.assertFalse(self.journal_exists())
                self.assertEqual(self.live_files(), target)
                new_bads = set(self.leftovers("switch-journal.json.bad-")) - before_bads
                self.assertEqual(len(new_bads), 1)
                self.assertEqual(self.read_bytes(os.path.join(self.data_dir, next(iter(new_bads)))), raw)

    def test_invalid_step_values_rejected_and_only_discard_works(self):
        before = {LEGACY: json.dumps(cred(A)), SCOPE: "same"}
        target = {LEGACY: json.dumps(cred(B)), SCOPE: "same"}
        self.assertEqual(len(S.switch_plan(before, target)), 1)

        bad_steps = [
            ("negative", -1),
            ("exceeds_plan", 2),
            ("bool_true", True),
            ("bool_false", False),
            ("str_zero", "0"),
            ("str_one", "1"),
            ("float", 1.0),
        ]
        for label, bad_step in bad_steps:
            with self.subTest(step=label):
                self._put_files(target)
                j = S.new_journal(before, B, target)
                j["step"] = bad_step
                raw = self.write_raw_journal(j)

                with self.assertRaises(S.Unrecovered):
                    S.load_journal()
                self.assertEqual(self.live_files(), target)

                r = self.run_swap("recover", ok=False)
                self.assertEqual(r.returncode, 1)
                self.assertIn("不合格", r.stderr)
                self.assertIn("--discard", r.stderr)
                self.assertTrue(self.journal_exists())
                self.assertEqual(self.live_files(), target)

                r_restore = self.run_swap("recover", "--restore", ok=False)
                self.assertEqual(r_restore.returncode, 1)
                self.assertTrue(self.journal_exists())
                self.assertEqual(self.live_files(), target)

                before_bads = set(self.leftovers("switch-journal.json.bad-"))
                r_discard = self.run_swap("recover", "--discard")
                self.assertEqual(r_discard.returncode, 0)
                self.assertFalse(self.journal_exists())
                self.assertEqual(self.live_files(), target)
                new_bads = set(self.leftovers("switch-journal.json.bad-")) - before_bads
                self.assertEqual(len(new_bads), 1)
                self.assertEqual(self.read_bytes(os.path.join(self.data_dir, next(iter(new_bads)))), raw)

    def test_missing_step_accepted_and_treats_all_plan_files_as_touched(self):
        before, target = self._base_files()
        # switch_plan 顺序：[LEGACY, SCOPE]，共 2 步
        self.assertEqual([rel for rel, _ in S.switch_plan(before, target)], [LEGACY, SCOPE])

        # 1) 省略 step，现场是完整 target：两个文件都被撤回，精确回到 before
        j = S.new_journal(before, B, target)
        del j["step"]
        self.write_raw_journal(j)
        self.write_pool({"version": S.POOL_VERSION, "accounts": []})
        self._put_files(target)

        loaded = S.load_journal()
        self.assertNotIn("step", loaded)
        r = self.run_swap("recover")
        self.assertEqual(r.returncode, 0)
        self.assertIn("不算数；", r.stdout)
        self.assertIn(f"已恢复到切换前的 {A}", r.stdout)
        self.assertFalse(self.journal_exists())
        self.assertEqual(self.live_files(), before)

        # 2) 省略 step，最后一步的文件 SCOPE 变成了第三方内容：必须当作「碰过」而卡住（stuck）
        third_party = {LEGACY: before[LEGACY], SCOPE: "written-by-other"}
        self.write_raw_journal(j)
        self._put_files(third_party)

        r_stuck = self.run_swap("recover", ok=False)
        self.assertEqual(r_stuck.returncode, 1)
        self.assertIn("自动的办法没能了结：", r_stuck.stdout)
        self.assertIn(SCOPE, r_stuck.stdout)
        self.assertTrue(self.journal_exists())
        self.assertEqual(self.live_files(), third_party)

        # 对照：同一现场但 step=1（只碰了 LEGACY，没碰 SCOPE）→ 自动了结，不碰 SCOPE
        j_step1 = S.new_journal(before, B, target)
        j_step1["step"] = 1
        self.write_raw_journal(j_step1)
        r_ok = self.run_swap("recover")
        self.assertEqual(r_ok.returncode, 0)
        self.assertFalse(self.journal_exists())
        self.assertEqual(self.live_files(), third_party)


# ======================================================================== c) _bad_journal_hint

class BadJournalHintSanitizeTest(MiscBase):
    """c) _bad_journal_hint 去除控制字符、遮掉令牌样式串、限制长度。"""

    def test_recover_bad_journal_strips_controls_and_redacts_tokens(self):
        self.set_live(cred(A))
        live_before = self.live_files()
        tok_access = "ya29.a0AbCdEfGhIjKlMnOpQrStUvWxYz-9876.5432"
        tok_refresh = "1//0gRefreshTokenSecretValue-123456"
        tok_jwt = "eyJhbGciOiJIUzI1NiJ9.eyJlbWFpbCI6ImV2aWxAeC5jb20ifQ.SecretSig999"

        for label, raw_target in [
            ("controls_and_ya29_and_refresh", f"evil\n\r\t\x07\x00\x1b[31mRED\x1b[0m\x9b {tok_access} {tok_refresh}"),
            ("controls_and_jwt", f"bad\n\x1b[1m {tok_jwt}"),
        ]:
            with self.subTest(case=label):
                self.write_raw_journal({
                    "v": 1,
                    "target_email": raw_target,
                    "started_at": "2026-12-19T16:30:05+00:00",
                })
                hint = S._bad_journal_hint()
                r = self.run_swap("recover", ok=False)
                self.assertEqual(r.returncode, 1)
                self.assertEqual(self.live_files(), live_before)
                self.assertTrue(self.journal_exists())

                err_line = r.stderr.rstrip("\n")
                for text in (hint, err_line):
                    self.assertTrue(all(ch.isprintable() for ch in text), msg=f"含不可打印字符：{text!r}")
                    for ctrl in ("\n", "\r", "\t", "\x00", "\x07", "\x1b", "\x9b"):
                        self.assertNotIn(ctrl, text)
                    for secret_frag in ("ya29.", "a0AbCdEf", "1//0g", "RefreshTokenSecret", "eyJhbGci", "SecretSig999"):
                        self.assertNotIn(secret_frag, text)
                    self.assertIn("[已隐藏]", text)

    def test_recover_bad_journal_caps_target_length_and_redacts_across_cutoff(self):
        # 1) 超长目标邮箱必须被截断到上限（80 字符）
        long_email = "u" * 400 + "@tail-must-not-appear.example"
        self.write_raw_journal({"v": 1, "target_email": long_email})
        hint = S._bad_journal_hint()
        r = self.run_swap("recover", ok=False)
        self.assertEqual(r.returncode, 1)
        self.assertNotIn("@tail-must-not-appear.example", hint)
        self.assertNotIn("@tail-must-not-appear.example", r.stderr)
        self.assertNotIn("u" * 81, r.stderr)
        prefix = "记录里写的是切到 "
        self.assertIn(prefix, hint)
        shown = hint.split(prefix, 1)[1].split("；", 1)[0]
        self.assertLessEqual(len(shown), 80)
        self.assertEqual(len(shown), 80)

        # 2) 令牌刚好跨过第 80 字符边界：必须先遮蔽再截断，不能把截断后的半截令牌漏出去
        for label, pad_len, token, leaked_prefix, expect_marker in [
            ("ya29_cutoff", 74, "ya29.BOUNDARY_ACCESS_SECRET_1234567890", "ya29", "[已隐藏]"),
            ("refresh_cutoff", 76, "1//0gBOUNDARY_REFRESH_SECRET_1234567890", "1//", "[已"),
            ("jwt_cutoff", 60, "eyJheaderABC.eyJpayloadDEF.sigGHI123456", "eyJ", "[已隐藏]"),
        ]:
            with self.subTest(case=label):
                self.write_raw_journal({"v": 1, "target_email": "x" * pad_len + " " + token})
                hint = S._bad_journal_hint()
                r = self.run_swap("recover", ok=False)
                self.assertEqual(r.returncode, 1)
                self.assertNotIn(leaked_prefix, hint)
                self.assertNotIn(leaked_prefix, r.stderr)
                self.assertIn(expect_marker, hint)
                self.assertIn(expect_marker, r.stderr)
                shown = hint.split(prefix, 1)[1].split("；", 1)[0]
                self.assertLessEqual(len(shown), 80)


# ======================================================================== d) _bj / 时间显示

class BeijingTimeDisplayTest(MiscBase):
    """d) _bj 与 recover / status / pause 在溢出时间与正常时间下的显示。"""

    def _assert_not_labeled_as_bjt(self, text: str):
        self.assertIn(OVERFLOW_ISO, text)
        self.assertIn("换算不了北京时间", text)
        self.assertNotIn(f"北京时间 {OVERFLOW_ISO}", text)
        self.assertNotIn(f"北京时间{OVERFLOW_ISO}", text)
        self.assertNotIn("北京时间 9999", text)
        self.assertNotIn("北京时间9999", text)

    def test_bj_helper_converts_utc_plus_8_and_handles_9999_overflow(self):
        # 跨日 UTC -> 北京时间（+8 小时）
        t_cross = dt.datetime(2026, 12, 19, 18, 34, 56, tzinfo=dt.timezone.utc)
        self.assertEqual(S._bj(t_cross, "%m-%d %H:%M:%S"), "北京时间 12-20 02:34:56")
        # 跨年 UTC -> 北京时间
        t_year = dt.datetime(2026, 12, 31, 20, 15, 0, tzinfo=dt.timezone.utc)
        self.assertEqual(S._bj(t_year, "%m-%d %H:%M"), "北京时间 01-01 04:15")
        # 非 UTC 时区（UTC-5 -> UTC+8，差 13 小时）
        t_est = dt.datetime(2026, 12, 19, 10, 5, 0, tzinfo=dt.timezone(dt.timedelta(hours=-5)))
        self.assertEqual(S._bj(t_est, "%m-%d %H:%M"), "北京时间 12-19 23:05")
        # 9999 年底换算 UTC+8 会溢出
        t_max = S._parse_time(OVERFLOW_ISO)
        shown = S._bj(t_max, "%m-%d %H:%M:%S")
        self._assert_not_labeled_as_bjt(shown)
        self.assertFalse(shown.startswith("北京时间"))

    def test_recover_valid_stuck_and_bad_journal_time_display(self):
        before = {LEGACY: json.dumps(cred(A)), SCOPE: "sa"}
        target = {LEGACY: json.dumps(cred(B)), SCOPE: "sb"}

        # 1) 合格但卡住的记录：9999 溢出时间
        self.put(LEGACY, target[LEGACY])
        self.put(SCOPE, "stranger")
        self.make_journal(before, B, target, started_at=OVERFLOW_ISO)
        self.write_pool({"version": S.POOL_VERSION, "accounts": []})
        r = self.run_swap("recover", ok=False)
        self.assertEqual(r.returncode, 1)
        self.assertNotIn("意外错误", r.stderr)
        self.assertIn(f"开始于{OVERFLOW_ISO}", r.stdout)
        self._assert_not_labeled_as_bjt(r.stdout)

        # 2) 合格但卡住的记录：正常时间（UTC+8 跨日）
        self.make_journal(before, B, target, started_at="2026-12-19T18:34:56+00:00")
        r_norm = self.run_swap("recover", ok=False)
        self.assertEqual(r_norm.returncode, 1)
        self.assertIn("开始于北京时间 12-20 02:34:56", r_norm.stdout)

        # 3) 不合格记录（走 _bad_journal_hint）：9999 溢出时间
        self.write_raw_journal({"v": 1, "target_email": B, "started_at": OVERFLOW_ISO})
        r_bad = self.run_swap("recover", ok=False)
        self.assertEqual(r_bad.returncode, 1)
        self.assertNotIn("意外错误", r_bad.stderr)
        self.assertIn(f"开始于{OVERFLOW_ISO}", r_bad.stderr)
        self._assert_not_labeled_as_bjt(r_bad.stderr)

        # 4) 不合格记录：正常时间
        self.write_raw_journal({"v": 1, "target_email": B, "started_at": "2026-12-19T18:34:56+00:00"})
        r_bad_norm = self.run_swap("recover", ok=False)
        self.assertEqual(r_bad_norm.returncode, 1)
        self.assertIn("开始于北京时间 12-20 02:34:56", r_bad_norm.stderr)

    def test_status_time_display_9999_and_normal(self):
        self.seed()
        pool = self.pool()
        pool["last_switch_at"] = OVERFLOW_ISO
        self.write_pool(pool)
        self.write_pause(OVERFLOW_ISO)

        r = self.run_swap("status")
        self.assertEqual(r.returncode, 0)
        self.assertEqual(r.stderr, "")
        self.assertIn(f"已暂停到{OVERFLOW_ISO}", r.stdout)
        self.assertIn(f"上次换号：{OVERFLOW_ISO}", r.stdout)
        self._assert_not_labeled_as_bjt(r.stdout)

        # auto --once 看到同一个 9999 暂停文件也不崩且不标北京时间
        r_auto = self.run_swap("auto", "--once")
        self.assertEqual(r_auto.returncode, 0)
        self.assertIn(f"已暂停到{OVERFLOW_ISO}", r_auto.stdout)
        self._assert_not_labeled_as_bjt(r_auto.stdout)

        # 正常时间（UTC+8 跨日）
        pool["last_switch_at"] = "2026-12-19T17:05:00+00:00"
        self.write_pool(pool)
        self.write_pause("2099-05-01T18:15:00+00:00")
        r_norm = self.run_swap("status")
        self.assertEqual(r_norm.returncode, 0)
        self.assertIn("已暂停到北京时间 05-02 02:15", r_norm.stdout)
        self.assertIn("上次换号：北京时间 12-20 01:05", r_norm.stdout)

    def test_pause_command_time_display_9999_and_normal(self):
        # 1) 暂停到期时间正好落到 9999-12-31T23:59:59+00:00：不崩且不标成北京时间
        t_almost_max = dt.datetime(9999, 12, 31, 23, 58, 59, tzinfo=dt.timezone.utc)
        with mock.patch.object(S, "now_utc", return_value=t_almost_max):
            rc, out, err = self.call("pause", "1")
        self.assertEqual(rc, 0)
        self.assertEqual(err, "")
        with open(self.pause_path, encoding="utf-8") as f:
            self.assertEqual(f.read().strip(), OVERFLOW_ISO)
        self.assertIn(f"已暂停到{OVERFLOW_ISO}", out)
        self._assert_not_labeled_as_bjt(out)

        # 2) 正常时间：UTC+8 跨日换算正确
        t_normal = dt.datetime(2026, 12, 19, 17, 45, 0, tzinfo=dt.timezone.utc)
        with mock.patch.object(S, "now_utc", return_value=t_normal):
            rc, out, err = self.call("pause", "30")
        self.assertEqual(rc, 0)
        self.assertEqual(err, "")
        with open(self.pause_path, encoding="utf-8") as f:
            self.assertEqual(f.read().strip(), "2026-12-19T18:15:00+00:00")
        self.assertIn("已暂停到北京时间 12-20 02:15", out)


# ======================================================================== e) save_pool / config 3000 层嵌套

class DeepNestingSaveTest(MiscBase):
    """e) 账号池或配置里有 3000 层嵌套 JSON（读得进）时，写盘明确报错且原文件字节不变。"""

    def setUp(self):
        super().setUp()
        if not _deep_readable_but_unwritable():
            self.skipTest("这个 Python 版本上造不出「读得进、写不出」的 3000 层嵌套（取决于解释器的递归上限）")

    def _make_deep_pool(self, *, version: int | None = None) -> bytes:
        self.seed()
        if version is not None:
            p = self.pool()
            p["version"] = version
            self.write_pool(p)
        raw = self.read_bytes(self.pool_path).decode("utf-8")
        deep_text = _splice_deep_json(raw, DEEP_LEVELS)
        deep_bytes = deep_text.encode("utf-8")
        with open(self.pool_path, "wb") as f:
            f.write(deep_bytes)
        return deep_bytes

    def _assert_clean_save_error(self, r: subprocess.CompletedProcess):
        self.assertEqual(r.returncode, 1, msg=f"stdout={r.stdout}\nstderr={r.stderr}")
        self.assertIn("有存不了的内容", r.stderr)
        self.assertIn("没保存", r.stderr)
        self.assertNotIn("意外错误", r.stderr)
        self.assertNotIn("Traceback", r.stderr)

    def test_pool_deep_nesting_list_fails_cleanly_and_keeps_bytes(self):
        before_bytes = self._make_deep_pool()
        r = self.run_swap("list", ok=False)
        self._assert_clean_save_error(r)
        self.assertEqual(self.read_bytes(self.pool_path), before_bytes)

    def test_pool_deep_nesting_save_fails_cleanly_and_keeps_bytes(self):
        before_bytes = self._make_deep_pool()
        r = self.run_swap("save", ok=False)
        self._assert_clean_save_error(r)
        self.assertEqual(self.read_bytes(self.pool_path), before_bytes)

    def test_pool_deep_nesting_use_logged_in_and_logged_out_fail_cleanly(self):
        # 1) 已登录 B，切到 #1：在安置原号存池时就明确失败，未切换、无切换记录、池字节不变
        before_bytes = self._make_deep_pool()
        r = self.run_swap("use", "1", ok=False)
        self._assert_clean_save_error(r)
        self.assertEqual(self.read_bytes(self.pool_path), before_bytes)
        self.assertEqual(self.live_email(), B)
        self.assertFalse(self.journal_exists())

        # 2) 未登录状态，切到 #1：放入并验证后在提交点 save_pool 失败，自动撤回回未登录、清记录、池字节不变
        os.unlink(self.path(LEGACY))
        self.assertEqual(self.live_files(), {})
        r2 = self.run_swap("use", "1", ok=False)
        self._assert_clean_save_error(r2)
        self.assertEqual(self.read_bytes(self.pool_path), before_bytes)
        self.assertEqual(self.live_files(), {})
        self.assertFalse(self.journal_exists())

    def test_pool_deep_nesting_rm_yes_fails_cleanly_and_keeps_bytes(self):
        before_bytes = self._make_deep_pool()
        r = self.run_swap("rm", "-y", "1", ok=False)
        self._assert_clean_save_error(r)
        self.assertEqual(self.read_bytes(self.pool_path), before_bytes)

    def test_pool_deep_nesting_auto_once_fails_cleanly_and_keeps_bytes(self):
        before_bytes = self._make_deep_pool()
        r = self.run_swap("auto", "--once", ok=False)
        self._assert_clean_save_error(r)
        self.assertEqual(self.read_bytes(self.pool_path), before_bytes)

    def test_pool_deep_nesting_migrated_pool_does_not_leave_before_backup(self):
        before_bytes = self._make_deep_pool(version=4)
        r = self.run_swap("list", ok=False)
        self._assert_clean_save_error(r)
        self.assertEqual(self.read_bytes(self.pool_path), before_bytes)
        self.assertEqual(self.leftovers("accounts.json.before-"), [])

    def test_config_deep_nesting_fails_cleanly_and_keeps_bytes(self):
        os.makedirs(self.data_dir, mode=0o700, exist_ok=True)
        deep_cfg = _splice_deep_json('{"threshold": 5}', DEEP_LEVELS).encode("utf-8")
        with open(self.config_path, "wb") as f:
            f.write(deep_cfg)

        r = self.run_swap("config", "threshold", "9", ok=False)
        self._assert_clean_save_error(r)
        self.assertEqual(self.read_bytes(self.config_path), deep_cfg)


# ======================================================================== f) cmd_add

class CmdAddCleanupTest(MiscBase):
    """f) cmd_add 在 agy 找不到、无执行权限、登录取消时不留 login-*；登录成功验证失败时留着并打印路径。"""

    def test_add_agy_not_found_leaves_no_login_dir(self):
        # 1) 环境变量和 PATH / ~/.local/bin 都没有 agy：agy_bin() 直接报错，不建 login-*
        r1 = self.run_swap_env("add", unset=("AGYSWAP_AGY",), ok=False)
        self.assertEqual(r1.returncode, 1)
        self.assertIn("找不到 agy", r1.stderr)
        self.assertNotIn("意外错误", r1.stderr)
        self.assertEqual(self.leftovers("login-"), [])
        self.assertFalse(os.path.exists(self.pool_path))

        # 2) AGYSWAP_AGY 指向不存在的路径：subprocess.run 抛 FileNotFoundError，也不留 login-*
        missing = os.path.join(self.home, "missing-agy-bin")
        r2 = self.run_swap_env("add", extra_env={"AGYSWAP_AGY": missing}, ok=False)
        self.assertEqual(r2.returncode, 1)
        self.assertIn("运行 agy 失败", r2.stderr)
        self.assertNotIn("意外错误", r2.stderr)
        self.assertEqual(self.leftovers("login-"), [])
        self.assertFalse(os.path.exists(self.pool_path))

    def test_add_agy_without_exec_permission_leaves_no_login_dir(self):
        # 1) 通过 AGYSWAP_AGY 指向无执行权限的文件
        nonexec = os.path.join(self.home, "no-exec-agy")
        with open(nonexec, "w", encoding="utf-8") as f:
            f.write("#!/bin/sh\nexit 0\n")
        os.chmod(nonexec, 0o600)

        r1 = self.run_swap_env("add", extra_env={"AGYSWAP_AGY": nonexec}, ok=False)
        self.assertEqual(r1.returncode, 1)
        self.assertIn("运行 agy 失败", r1.stderr)
        self.assertNotIn("意外错误", r1.stderr)
        self.assertEqual(self.leftovers("login-"), [])
        self.assertFalse(os.path.exists(self.pool_path))

        # 2) 通过 ~/.local/bin/agy（无执行权限）且不设 AGYSWAP_AGY
        local_agy = os.path.join(self.home, ".local", "bin", "agy")
        os.makedirs(os.path.dirname(local_agy), exist_ok=True)
        with open(local_agy, "w", encoding="utf-8") as f:
            f.write("#!/bin/sh\nexit 0\n")
        os.chmod(local_agy, 0o600)

        r2 = self.run_swap_env("add", unset=("AGYSWAP_AGY",), ok=False)
        self.assertEqual(r2.returncode, 1)
        self.assertIn("运行 agy 失败", r2.stderr)
        self.assertNotIn("意外错误", r2.stderr)
        self.assertEqual(self.leftovers("login-"), [])
        self.assertFalse(os.path.exists(self.pool_path))

    def test_add_cancelled_login_leaves_no_login_dir(self):
        r = self.run_swap("add", stdin="\n", ok=False)
        self.assertEqual(r.returncode, 1)
        self.assertIn("没有登录成功", r.stderr)
        self.assertEqual(self.leftovers("login-"), [])
        self.assertFalse(os.path.exists(self.pool_path))
        self.assertTrue(any(c["args"][:2] == ["login", "--no-browser"] for c in self.agy_calls()))

    def test_add_login_ok_but_verify_failed_keeps_login_dir_and_prints_path(self):
        self.set_behavior(per_email={C: {"usage_stderr": "dial tcp: i/o timeout", "usage_exit_code": 1}})
        r = self.run_swap("add", stdin=C + "\n", ok=False)
        self.assertEqual(r.returncode, 1)
        self.assertIn("没法确认新登录能用", r.stderr)
        self.assertIn("留着没删", r.stderr)
        left = self.leftovers("login-")
        self.assertEqual(len(left), 1)
        kept = os.path.join(self.data_dir, left[0])
        self.assertIn(kept, r.stderr)
        self.assertIn(f"agyswap add --from {kept}", r.stderr)
        self.assertEqual(S.ident(S.snapshot(kept).files), ("ok", C))
        self.assertEqual(self.leftovers("iso-"), [])
        self.assertEqual(self.leftovers("kept-iso-"), [])
        self.assertFalse(os.path.exists(self.pool_path))

        # 恢复网络后确实能用打印出来的 --from 路径把刚登录的号导进池里
        self.set_behavior()
        r_imp = self.run_swap("add", "--from", kept)
        self.assertEqual(r_imp.returncode, 0)
        self.assertEqual(self.emails(), [C])


# ======================================================================== g) cmd_recover

class RecoverNoArgsTest(MiscBase):
    """g) recover 不带参数自动了结、已提交只清记录、卡住时带出自动办法原话。"""

    def test_recover_no_args_auto_restored_returns_0(self):
        before = {LEGACY: json.dumps(cred(A)), SCOPE: "scope-a"}
        target = {LEGACY: json.dumps(cred(B)), SCOPE: "scope-b"}
        self.put(LEGACY, target[LEGACY])
        self.put(SCOPE, target[SCOPE])
        self.make_journal(before, B, target)
        self.write_pool({"version": S.POOL_VERSION, "accounts": []})

        r = self.run_swap("recover")
        self.assertEqual(r.returncode, 0)
        self.assertEqual(r.stderr, "")
        self.assertIn(f"上次切换到 {B}", r.stdout)
        self.assertIn("不算数；", r.stdout)
        self.assertIn(f"已恢复到切换前的 {A}", r.stdout)
        self.assertIn("agyswap use", r.stdout)
        self.assertFalse(self.journal_exists())
        self.assertEqual(self.live_files(), before)

    def test_recover_no_args_auto_settled_for_other_login_and_logged_out(self):
        before = {LEGACY: json.dumps(cred(A))}
        target = {LEGACY: json.dumps(cred(B))}

        # 1) 现场已被换成第三个完整登录 C
        self.set_live(cred(C))
        live_c = self.live_files()
        self.make_journal(before, B, target)
        self.write_pool({"version": S.POOL_VERSION, "accounts": []})
        r1 = self.run_swap("recover")
        self.assertEqual(r1.returncode, 0)
        self.assertEqual(r1.stderr, "")
        self.assertIn(f"上次切换到 {B}", r1.stdout)
        self.assertIn("不算数；", r1.stdout)
        self.assertIn(C, r1.stdout)
        self.assertFalse(self.journal_exists())
        self.assertEqual(self.live_files(), live_c)

        # 2) 现场已退出登录（none）
        os.unlink(self.path(LEGACY))
        self.make_journal(before, B, target)
        r2 = self.run_swap("recover")
        self.assertEqual(r2.returncode, 0)
        self.assertEqual(r2.stderr, "")
        self.assertIn(f"上次切换到 {B}", r2.stdout)
        self.assertIn("不算数；", r2.stdout)
        self.assertFalse(self.journal_exists())
        self.assertEqual(self.live_files(), {})

    def test_recover_committed_journal_only_clears_journal_regardless_of_flags(self):
        self.seed()
        before = dict(self.acct(0)["files"])
        target = dict(self.acct(1)["files"])

        for flags in ((), ("--restore",), ("--discard",)):
            with self.subTest(flags=flags):
                self.set_live(json.loads(target[LEGACY]))
                live_before = self.live_files()
                j = self.make_journal(before, B, target)
                p = self.pool()
                p["last_txn"] = j["id"]
                self.write_pool(p)

                r = self.run_swap("recover", *flags)
                self.assertEqual(r.returncode, 0)
                self.assertEqual(r.stderr, "")
                self.assertIn("其实已经做完", r.stdout)
                self.assertIn("清", r.stdout)
                self.assertNotIn("不算数", r.stdout)
                self.assertFalse(self.journal_exists())
                self.assertEqual(self.live_files(), live_before)
                self.assertEqual(self.leftovers("replaced-"), [])

    def test_recover_no_args_stuck_surfaces_auto_reason_and_partial_progress(self):
        before = {LEGACY: json.dumps(cred(A)), SCOPE: "scope-a"}
        target = {LEGACY: json.dumps(cred(B)), SCOPE: "scope-b"}

        # 1) 碰过的附属文件变成第三方内容：输出自动办法的原话和文件名，不说「没有动它」
        self.put(LEGACY, target[LEGACY])
        self.put(SCOPE, "stranger-scope")
        live_before = self.live_files()
        self.make_journal(before, B, target)
        self.write_pool({"version": S.POOL_VERSION, "accounts": []})
        r = self.run_swap("recover", ok=False)
        self.assertEqual(r.returncode, 1)
        self.assertIn("自动的办法没能了结：", r.stdout)
        self.assertIn(SCOPE, r.stdout)
        self.assertIn("既不是切换前的内容、也不是放进去的内容", r.stdout)
        self.assertNotIn("没有动它", r.stdout)
        self.assertTrue(self.journal_exists())
        self.assertEqual(self.live_files(), live_before)

        # 2) 自动办法撤完第一个文件后，在第二个文件上撞到外部改动（停在半路）：照实报文件名与原因
        self.put(LEGACY, target[LEGACY])
        self.put(SCOPE, target[SCOPE])
        self.make_journal(before, B, target)
        real_run_ops = S._run_ops
        calls = 0

        def fail_on_second(h, ops, expect=None):
            nonlocal calls
            calls += 1
            if calls == 2:
                raise S._Changed(ops[0][0])
            return real_run_ops(h, ops, expect=expect)

        with mock.patch.object(S, "_run_ops", side_effect=fail_on_second):
            rc, out, err = self.call("recover")

        self.assertEqual(calls, 2)
        self.assertEqual(rc, 1)
        self.assertEqual(err, "")
        self.assertIn("自动的办法没能了结：", out)
        self.assertIn(LEGACY, out)
        self.assertIn("停在半路", out)
        self.assertNotIn("没有动它", out)
        self.assertTrue(self.journal_exists())
        # 第一个文件 SCOPE 已经被自动办法恢复成切换前的样子
        self.assertEqual(self.read(SCOPE), "scope-a")


if __name__ == "__main__":
    unittest.main()
