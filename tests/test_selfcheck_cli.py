"""第一遍自查那一批修正里「命令行这一块」的回归测试。

规矩出处：docs/PLAN-0.5.md 第三节（命令）、第五节（隔离目录）、第八节（自查找出的问题），以及 docs/zh-CN/REFERENCE.md（行为参考）里对应的说法。
范围：
  a) 编号只认普通数字（use / rm）；
  b) rm 等确认时标准输入直接结束算没同意；
  c) add --from 空串 / 全是空白要报错，不当成没写；
  d) add 在开始登录之前先处理没做完的切换，处理不了就停；
  e) save / rm 也清过期的临时目录；
  f) 隔离目录留存：放记号、改名各做各的；
  g) status 的退出码；
  h) 行为参考里和这一批有关的几句话。

约定和别的测试文件一样：每个用例一个临时 HOME，agy 用 tests/fake_agy.py 代替；断言照规矩写，不照代码现状写。
对不上规矩的地方当初标过 expectedFailure（原因写在用例的说明里），代码改对之后都去掉了。
"""
from __future__ import annotations

import builtins
import contextlib
import fcntl
import io
import json
import os
import pty
import shutil
import subprocess
import sys
import tempfile
import time
import unittest
from unittest import mock

HERE = os.path.dirname(os.path.abspath(__file__))
if HERE not in sys.path:
    sys.path.insert(0, HERE)

from test_agyswap import A, AGYSWAP, B, C, FAKE, LEGACY, ROOT, SCOPE, SESSION, S, UNIFIED, cred  # noqa: E402
from test_round3 import U, TxnBase  # noqa: E402

# 核对文档原话：这些话都在中文的行为参考（docs/zh-CN/REFERENCE.md）里，只认这一份。
with open(os.path.join(ROOT, "docs", "zh-CN", "REFERENCE.md"), encoding="utf-8") as _f:
    REFERENCE = _f.read()

STALE = 40            # 分钟：过了 30 分钟的清理期限
FRESH = 20            # 分钟：还没到期限
ANCIENT = 60 * 24 * 3  # 分钟：三天前

# 包在假 agy 外面的一层：每次被调用先记下「这一刻」切换记录在不在、账号池的锁有没有人拿着、现场是什么样，
# 然后原样执行假 agy。用来核对「先做完甲、才调 agy」这类先后顺序，不靠计时。
_PROBE_SRC = r'''#!@PYTHON@
import fcntl, json, os, runpy, sys

REAL_HOME, DATA, OUT, FAKE, RELS = @HOME@, @DATA@, @OUT@, @FAKE@, @RELS@


def read(rel):
    try:
        with open(os.path.join(REAL_HOME, rel), "rb") as f:
            return f.read().decode("utf-8", "replace")
    except FileNotFoundError:
        return None


def locked():
    try:
        fd = os.open(os.path.join(DATA, ".lock"), os.O_RDWR)
    except OSError:
        return None
    try:
        fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
    except BlockingIOError:
        return True
    else:
        return False
    finally:
        os.close(fd)


with open(OUT, "a", encoding="utf-8") as f:
    f.write(json.dumps({"args": sys.argv[1:], "home": os.environ.get("HOME"),
                        "journal": os.path.exists(os.path.join(DATA, "switch-journal.json")),
                        "locked": locked(), "live": {r: read(r) for r in RELS}}) + "\n")
sys.argv = [FAKE] + sys.argv[1:]
runpy.run_path(FAKE, run_name="__main__")
'''


class _WatchedStdin(io.StringIO):
    """一个会在「程序来读」的那一刻先回调一下的标准输入（用来看等确认时的状态）。"""

    def __init__(self, text: str, on_read):
        super().__init__(text)
        self._on_read = on_read

    def readline(self, *a):
        self._on_read()
        return super().readline(*a)

    def read(self, *a):
        self._on_read()
        return super().read(*a)


class CliBase(TxnBase):
    """TxnBase 之上加：假 agy 的行为开关、不碰 systemd 的假 systemctl、几个核对用的小工具。"""

    def setUp(self):
        super().setUp()
        self.behavior = os.path.join(self.home, "behavior.json")
        self.setenv("FAKE_AGY_BEHAVIOR", self.behavior)
        # status 会去问 systemctl：给它一个假的，测试不碰这台机器的 systemd。
        # 顺手把 PATH 里放着真 agy 的目录去掉（AGYSWAP_AGY 一直指着假 agy，这只是多一道保险）。
        stub = os.path.join(self.home, "stub-bin")
        os.makedirs(stub)
        with open(os.path.join(stub, "systemctl"), "w", encoding="utf-8") as f:
            f.write("#!/bin/sh\necho inactive\nexit 3\n")
        os.chmod(os.path.join(stub, "systemctl"), 0o755)
        rest = [d for d in self.env["PATH"].split(os.pathsep) if d and not os.path.exists(os.path.join(d, "agy"))]
        self.setenv("PATH", os.pathsep.join([stub, *rest]))

    def setenv(self, key: str, value: str):
        self.env[key] = value
        os.environ[key] = value  # Base 已经用 mock.patch.dict 包住了 os.environ，用例结束会还原

    def set_behavior(self, cfg: dict | None):
        if cfg is None:
            with contextlib.suppress(FileNotFoundError):
                os.unlink(self.behavior)
            return
        with open(self.behavior, "w", encoding="utf-8") as f:
            json.dump(cfg, f)

    # ---- 跑命令
    def raw(self, *args, stdin: str = "", cwd: str | None = None) -> subprocess.CompletedProcess:
        """起真的 agyswap 子进程，不预设成败。"""
        return subprocess.run([sys.executable, AGYSWAP, *args], env=self.env, input=stdin, cwd=cwd,
                              capture_output=True, text=True, timeout=300)

    def call_in(self, *argv, stdin: str = ""):
        """本进程里跑，标准输入换成给定的文字（空串 = 一上来就读到结尾）。"""
        with mock.patch.object(sys, "stdin", io.StringIO(stdin)):
            return self.call(*argv)

    def call_add(self, *argv, typed: str = ""):
        """本进程里跑 add；交互登录那一步（agy login --no-browser）的标准输入喂 typed，它的输出不要。
        开始登录的那一刻切换记录在不在、现场什么样、账号池的锁有没有人拿着，记在 self.at_login 里。"""
        real_child = S._run_child
        self.at_login = []

        def run_child(cmd, **options):
            if cmd[1:] != ["login", "--no-browser"]:
                return real_child(cmd, **options)
            self.at_login.append({"journal": self.journal_exists(), "live": dict(self.live_files()),
                                  "locked": self.pool_locked()})
            with tempfile.TemporaryFile() as stdin:
                stdin.write(typed.encode())
                stdin.seek(0)
                return real_child(cmd, **options, stdin=stdin, stdout=subprocess.DEVNULL)

        with mock.patch.object(S, "_run_child", run_child), mock.patch.object(sys, "stdin", io.StringIO("")):
            return self.call("add", *argv)

    def ok(self, result):
        rc, out, err = result
        self.assertEqual(rc, 0, msg=f"stdout={out}\nstderr={err}")
        return out

    # ---- 看结果
    def agy_log(self) -> list:
        try:
            with open(self.calls, encoding="utf-8") as f:
                return [json.loads(line) for line in f]
        except FileNotFoundError:
            return []

    def agy_args(self) -> list:
        return [c["args"] for c in self.agy_log()]

    def reset_calls(self):
        with contextlib.suppress(FileNotFoundError):
            os.unlink(self.calls)

    def names(self, *prefixes) -> list:
        try:
            return sorted(n for n in os.listdir(self.data_dir) if n.startswith(prefixes))
        except FileNotFoundError:
            return []

    @staticmethod
    def file_bytes(path: str) -> bytes | None:
        try:
            with open(path, "rb") as f:
                return f.read()
        except FileNotFoundError:
            return None

    def state(self) -> dict:
        """账号池（逐字节）、现场（逐文件）、切换记录（逐字节）、另存的备份有哪些。"""
        return {"pool": self.file_bytes(self.pool_path), "live": dict(self.live_files()),
                "journal": self.file_bytes(S.journal_path()), "backups": self.names("replaced-")}

    def tree(self, root: str) -> dict:
        out = {}
        for base, _dirs, files in os.walk(root):
            for n in files:
                p = os.path.join(base, n)
                out[os.path.relpath(p, root)] = self.file_bytes(p)
        return out

    def assert_plain_error(self, rc: int, err: str):
        """明确的报错：退出码 1、是 agyswap 自己说的一句话，不是兜底的「意外错误」。"""
        self.assertEqual(rc, 1, msg=err)
        self.assertTrue(err.startswith("agyswap："), msg=err)
        self.assertNotIn("意外错误", err)
        self.assertNotIn("Traceback", err)

    def pool_locked(self) -> bool:
        """这一刻账号池的锁有没有人拿着（自己拿一下试试，拿到就马上放）。"""
        fd = os.open(os.path.join(self.data_dir, ".lock"), os.O_RDWR | os.O_CREAT, 0o600)
        try:
            fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
        except BlockingIOError:
            return True
        else:
            return False
        finally:
            os.close(fd)

    @staticmethod
    def age(path: str, minutes: float):
        t = time.time() - minutes * 60
        os.utime(path, (t, t))

    def old_dir(self, name: str, minutes: float = STALE, mark: bool = False) -> str:
        """数据目录下一个放着登录副本的目录，最后改动时间拨到 minutes 分钟前。"""
        p = os.path.join(self.data_dir, name)
        os.makedirs(os.path.join(p, os.path.dirname(LEGACY)))
        with open(os.path.join(p, LEGACY), "w", encoding="utf-8") as f:
            json.dump(cred("left@over.com"), f)
        if mark:
            with open(os.path.join(p, S.KEEP_MARK), "w", encoding="utf-8") as f:
                f.write("keep\n")
        self.age(p, minutes)
        return p

    def created_iso(self, minutes: float = STALE, *, keep: bool = False) -> str:
        """用本版创建有归属的隔离副本，只跳过夹具退出时那次删除。"""
        files = {LEGACY: json.dumps(cred("left@over.com"))}
        with mock.patch.object(S.shutil, "rmtree") as cleanup, S.isolated_home(files) as iso:
            p = iso.path
            if not keep:
                os.unlink(os.path.join(p, S.KEEP_MARK))
        cleanup.assert_called_once_with(p, ignore_errors=True)
        self.assertEqual(S.snapshot(p).files, files)
        self.assertTrue(os.path.isfile(os.path.join(p, S.CREATED_MARK)))
        self.assertEqual(os.path.isfile(os.path.join(p, S.KEEP_MARK)), keep)
        self.age(p, minutes)
        return p

    def litter_contents(self, paths):
        return {p: self.tree(p) if os.path.isdir(p) else self.file_bytes(p) for p in paths}

    def assert_litter_unchanged(self, contents, who):
        for p in contents:
            self.assertTrue(os.path.lexists(p), f"{who}：{p} 不该被清掉")
        self.assertEqual(self.litter_contents(contents), contents, who)

    def stale_temp(self, directory):
        fd, path = tempfile.mkstemp(prefix=S._temp_prefix(), dir=directory)
        os.close(fd)
        self.age(path, STALE)
        return path

    def old_file(self, path: str, minutes: float = STALE) -> str:
        os.makedirs(os.path.dirname(path), exist_ok=True)
        with open(path, "w", encoding="utf-8") as f:
            f.write("half written")
        self.age(path, minutes)
        return path

    # ---- 摆场景
    def seed_ab(self):
        """池里 #1 a、#2 b（都验证过），现场登录着 b。和 Base.seed 一样，只是在本进程里跑，快一些。"""
        for email in (A, B):
            self.set_live(cred(email))
            self.ok(self.call("save"))
        self.assertEqual(self.emails(), [A, B])
        self.reset_calls()

    def seed_au(self):
        """同 TxnBase.seed_au（现场 a 的老登录 + scope；池 #1 a、#2 u），在本进程里跑。"""
        self.set_live(cred(A))
        self.put(SCOPE, "A-scope")
        self.ok(self.call("save"))
        self.ok(self.call_add(typed=U + "\n"))
        self.assertEqual(self.at_login, [{"journal": False, "live": self.live_files(), "locked": False}])
        self.assertEqual(self.agy_args(), [["usage", "--json"], ["login", "--no-browser"],
                                          ["login", "--status"], ["usage", "--json"]])
        self.assertEqual(self.emails(), [A, U])
        self.assertEqual(self.acct(0)["files"], self.live_files())
        self.assertEqual(self.acct(0)["files"][SCOPE], "A-scope")
        self.assertEqual(set(self.acct(1)["files"]), {UNIFIED, SESSION})
        self.assertEqual(self.acct(1)["files"][SESSION], "")
        self.reset_calls()
        return dict(self.live_files()), dict(self.acct(1)["files"])

    def at_target(self):
        """a → u 切到一半进程没了：切换记录留着（没提交），现场已经是 u 的那一组。"""
        before, target = self.seed_au()
        j = self.crashed(before, target, **{LEGACY: None, SCOPE: None, **target})
        self.assertEqual(self.live_files(), target)
        return before, target, j

    def source_home(self, email: str = C) -> str:
        """一个「已经登录过的 HOME」，给 add --from 用。"""
        src = os.path.join(self.home, "elsewhere")
        os.makedirs(os.path.join(src, os.path.dirname(LEGACY)))
        with open(os.path.join(src, LEGACY), "w", encoding="utf-8") as f:
            json.dump(cred(email), f)
        os.makedirs(os.path.join(src, os.path.dirname(SCOPE)))
        with open(os.path.join(src, SCOPE), "w", encoding="utf-8") as f:
            f.write("C-scope")
        return src

    def use_probe_agy(self):
        self.probe_out = os.path.join(self.home, "probe.jsonl")
        path = os.path.join(self.home, "probe_agy.py")
        src = _PROBE_SRC
        for key, val in (("@PYTHON@", sys.executable), ("@HOME@", repr(self.home)), ("@DATA@", repr(self.data_dir)),
                         ("@OUT@", repr(self.probe_out)), ("@FAKE@", repr(FAKE)), ("@RELS@", repr(list(S.KNOWN_FILES)))):
            src = src.replace(key, val)
        with open(path, "w", encoding="utf-8") as f:
            f.write(src)
        os.chmod(path, 0o755)
        self.setenv("AGYSWAP_AGY", path)

    def probe_log(self) -> list:
        try:
            with open(self.probe_out, encoding="utf-8") as f:
                return [json.loads(line) for line in f]
        except FileNotFoundError:
            return []


# ======================================================================== a) 编号只认普通数字

# 这些在 Python 里 str.isdigit() 都是真，但都不是「普通数字」：有的 int() 不认，有的 int() 认成了数（٣ = 3、３ = 3、٠١ = 1）
FANCY = ("②", "²", "٣", "３", "٠١", "१", "𝟏", "1②", "①②")


class NumberTargetTest(CliBase):
    """PLAN 第三节：编号只认普通数字（②、²、超长数字串都明确报错，不落到「意外错误」）。"""

    def setUp(self):
        super().setUp()
        for email in (A, B, C):
            self.set_live(cred(email))
            self.ok(self.call("save"))
        self.put(LEGACY, self.acct(0)["files"][LEGACY])  # 现场登录着 #1 a（就是池里那一份）
        self.assertEqual(self.emails(), [A, B, C])
        self.reset_calls()
        self.before = self.state()

    def assert_nothing_happened(self):
        self.assertEqual(self.state(), self.before, "池、现场、切换记录、备份都不该变")
        self.assertEqual(self.agy_args(), [], "连 agy 都不该调")
        self.assertEqual(self.live_email(), A)
        self.assertEqual(self.emails(), [A, B, C])

    def test_use_refuses_digits_that_are_not_plain(self):
        for t in FANCY:
            with self.subTest(t=t):
                rc, _out, err = self.call("use", t)
                self.assert_plain_error(rc, err)
                self.assertIn("编号", err)
                self.assert_nothing_happened()

    def test_rm_refuses_digits_that_are_not_plain(self):
        for t in FANCY:
            for argv, typed in ((["rm", "-y", t], ""), (["rm", t], "y\n")):
                with self.subTest(argv=argv):
                    rc, _out, err = self.call_in(*argv, stdin=typed)
                    self.assert_plain_error(rc, err)
                    self.assertIn("编号", err)
                    self.assert_nothing_happened()

    def test_overlong_digit_strings_are_refused(self):
        """5000 位（int() 自己都会报错）、带一长串前导 0 的、刚好 10 位的：都算超长，明确报错。"""
        for t in ("7" * 5000, "0" * 4999 + "1", "1" + "0" * 9, "9" * 10):
            for argv, typed in ((["use", t], ""), (["rm", "-y", t], ""), (["rm", t], "y\n")):
                with self.subTest(digits=len(t), cmd=argv[:-1]):
                    rc, _out, err = self.call_in(*argv, stdin=typed)
                    self.assert_plain_error(rc, err)
                    self.assertIn("编号", err)
                    self.assertNotIn("没有第", err, "超过 9 位的不按「第 N 个」处理")
                    self.assert_nothing_happened()

    def test_other_odd_targets_are_plain_errors_too(self):
        """不是数字的怪写法按片段找、找不到就照实说；哪一种都不该落到「意外错误」。"""
        for t in ("½", "Ⅷ", "三", "1_0", "+1", "1e3", "0x1", "1.0", "\u200b1", "1 2", "٣x"):
            for cmd in (["use"], ["rm", "-y"]):
                with self.subTest(t=t, cmd=cmd):
                    rc, _out, err = self.call(*cmd, t)
                    self.assert_plain_error(rc, err)
                    self.assert_nothing_happened()

    def test_nine_digits_is_still_a_number(self):
        """9 位以内是正经编号：池里没有就说「没有第 N 个」。"""
        for t, n in (("999999999", 999999999), ("100000000", 100000000), ("4", 4), ("0", 0), ("000000000", 0)):
            for cmd in (["use"], ["rm", "-y"]):
                with self.subTest(t=t, cmd=cmd):
                    rc, _out, err = self.call(*cmd, t)
                    self.assert_plain_error(rc, err)
                    self.assertIn(f"没有第 {n} 个", err)
                    self.assert_nothing_happened()

    def test_plain_numbers_and_leading_zeros_still_work(self):
        self.ok(self.call("use", "2"))
        self.assertEqual(self.live_email(), B)
        self.assertFalse(self.journal_exists())
        self.assertIn("last_txn", self.pool())
        self.ok(self.call("use", "01"))
        self.assertEqual(self.live_email(), A)
        self.ok(self.call("use", "000000003"))  # 9 位、带前导 0，还是 3
        self.assertEqual(self.live_email(), C)
        self.assertEqual(self.emails(), [A, B, C])
        self.ok(self.call("rm", "-y", "01"))
        self.assertEqual(self.emails(), [B, C])
        self.ok(self.call_in("rm", "02", stdin="y\n"))
        self.assertEqual(self.emails(), [B])
        self.assertEqual(len(self.names("replaced-")), 2, "删掉的两条各有一份备份")
        self.assertEqual(self.live_email(), C, "rm 不动现场")

    def test_on_the_real_command_line(self):
        """起真的子进程走一遍（参数要过一道命令行解码）。"""
        for argv, typed in ((["use", "②"], ""), (["use", "٣"], ""), (["rm", "-y", "²"], ""), (["rm", "٣"], "y\n"),
                            (["use", "8" * 5000], ""), (["rm", "-y", "8" * 5000], "")):
            with self.subTest(cmd=argv[:-1], t=argv[-1][:8]):
                r = self.raw(*argv, stdin=typed)
                self.assert_plain_error(r.returncode, r.stderr)
                self.assertIn("编号", r.stderr)
                self.assert_nothing_happened()


# ======================================================================== b) rm 等确认时输入直接结束

class RmConfirmTest(CliBase):
    """PLAN 第三节：rm 等确认时没输入就结束（Ctrl-D）算没同意。"""

    def setUp(self):
        super().setUp()
        self.seed_ab()
        self.before = self.state()

    def assert_not_deleted(self):
        self.assertEqual(self.state(), self.before, "没同意就什么都不该变（池逐字节一样、没有新备份）")
        self.assertEqual(self.emails(), [A, B])

    def test_end_of_input_means_no(self):
        r = self.raw("rm", "1", stdin="")
        self.assert_plain_error(r.returncode, r.stderr)
        self.assertIn("没删", r.stderr)
        self.assertIn(A, r.stdout, "确认的那句话问过了（问的是 #1）")
        self.assert_not_deleted()

    def test_end_of_input_in_process_and_lock_is_free_while_asking(self):
        """本进程版：读确认的那一刻确实读到了结尾；等确认时不占账号池的锁（行为参考）。"""
        asked = []
        stdin = _WatchedStdin("", lambda: asked.append(self.pool_locked()))
        with mock.patch.object(sys, "stdin", stdin):
            rc, out, err = self.call("rm", "2")
        self.assertEqual(asked, [False], "应当正好来读过一次确认，而且那时没拿着账号池的锁")
        self.assertIn(B, out)
        self.assert_plain_error(rc, err)
        self.assertIn("没删", err)
        self.assert_not_deleted()

    @unittest.skipUnless(hasattr(os, "openpty"), "没有伪终端")
    def test_ctrl_d_on_a_real_terminal(self):
        """真终端上按 Ctrl-D：不靠 AGYSWAP_ALLOW_NO_TTY，标准输入是一个伪终端，里面只有一个 ^D。"""
        env = {k: v for k, v in self.env.items() if k != "AGYSWAP_ALLOW_NO_TTY"}
        master, slave = pty.openpty()
        try:
            os.write(master, b"\x04")
            r = subprocess.run([sys.executable, AGYSWAP, "rm", "1"], env=env, stdin=slave,
                               capture_output=True, text=True, timeout=300)
        finally:
            os.close(master)
            os.close(slave)
        self.assert_plain_error(r.returncode, r.stderr)
        self.assertIn("没删", r.stderr)
        self.assertNotIn("要确认才删", r.stderr, "这是在终端里，走的应当是问了没答，而不是「不在终端」那条路")
        self.assert_not_deleted()

    def test_only_yes_deletes(self):
        """对照：别的回答都不删；答 y 才删，删之前先另存。"""
        for typed in ("n\n", "\n", "nope\n", "yes please\n", "ｙ\n"):
            with self.subTest(typed=typed):
                rc, _out, err = self.call_in("rm", "1", stdin=typed)
                self.assert_plain_error(rc, err)
                self.assertIn("没删", err)
                self.assert_not_deleted()
        kept = dict(self.acct(0)["files"])
        self.ok(self.call_in("rm", "1", stdin="y\n"))
        self.assertEqual(self.emails(), [B])
        baks = self.names("replaced-")
        self.assertEqual(len(baks), 1)
        with open(os.path.join(self.data_dir, baks[0]), encoding="utf-8") as f:
            self.assertEqual(json.load(f)["files"], kept, "删掉的那份原样另存了")
        self.assertEqual(self.live_files(), self.before["live"], "rm 不动现场")


class NoStdinAtAllTest(CliBase):
    """标准输入根本没开（`agyswap rm 1 <&-`、`agyswap add <&-`）。每个命令两条：一条看「什么都没动」（现在就成立），
    一条看「报的是一句明白话」（当初不成立、标过 expectedFailure，代码改对之后去掉了）。

    代码和规矩对不上的地方：这时 Python 里 sys.stdin 是 None，`rm` 和 `add` 在 `sys.stdin.isatty()` 上抛
    AttributeError，落到兜底的「意外错误（AttributeError：'NoneType' object has no attribute 'isatty'）。
    这一步可能只做了一半」。PLAN 第三节说 rm 等确认时没输入就结束算没同意，第八节把「边角输入落到意外错误」
    列为要改的一类；这里没有输入，应当说「没删」/「要在终端里运行」这样的明白话。"""

    def setUp(self):
        super().setUp()
        self.seed_ab()
        self.before = self.state()

    def closed(self, *args, tty_override: bool = True) -> subprocess.CompletedProcess:
        env = dict(self.env)
        if not tty_override:
            env.pop("AGYSWAP_ALLOW_NO_TTY")
        return subprocess.run(["/bin/sh", "-c", 'exec "$0" "$@" <&-', sys.executable, AGYSWAP, *args],
                              env=env, capture_output=True, text=True, timeout=300)

    def assert_untouched(self, r):
        self.assertEqual(r.returncode, 1, msg=r.stderr)
        self.assertEqual(self.state(), self.before)
        self.assertEqual(self.emails(), [A, B])
        self.assertEqual(self.names("login-", "iso-", "kept-iso-"), [])

    def test_rm_deletes_nothing(self):
        for tty_override in (True, False):
            with self.subTest(tty_override=tty_override):
                self.assert_untouched(self.closed("rm", "1", tty_override=tty_override))

    def test_add_changes_nothing(self):
        r = self.closed("add", tty_override=False)
        self.assert_untouched(r)
        self.assertEqual(self.agy_args(), [], "不在终端里，登录不该开始")

    # （当初标过 expectedFailure：代码改对之后去掉了，现在是回归测试。）
    def test_rm_says_so_plainly(self):
        self.assert_plain_error(*self._rc_err(self.closed("rm", "1")))

    # （当初标过 expectedFailure：代码改对之后去掉了，现在是回归测试。）
    def test_add_says_so_plainly(self):
        self.assert_plain_error(*self._rc_err(self.closed("add", tty_override=False)))

    @staticmethod
    def _rc_err(r):
        return r.returncode, r.stderr


# ======================================================================== c) add --from 空串

BLANKS = ("", "   ", "\t", " \n ")


class AddFromBlankTest(CliBase):
    """PLAN 第三节：`--from ""` 报错，不当成没写（当成没写就会进交互登录）。"""

    def setUp(self):
        super().setUp()
        self.seed_ab()
        self.stale = self.old_dir("iso-stale-before-add")
        self.before = self.state()

    def assert_refused(self, rc, err):
        self.assert_plain_error(rc, err)
        self.assertEqual(self.agy_args(), [], "不该进交互登录，也不该调 agy 做别的")
        self.assertEqual(self.state(), self.before)
        self.assertEqual(self.emails(), [A, B])
        self.assertEqual(self.names("login-", "kept-iso-"), [])
        self.assertTrue(os.path.isfile(os.path.join(self.stale, LEGACY)), "add --from 不清理临时目录")

    def test_blank_from_is_an_error_not_a_login(self):
        """标准输入里备好了一个邮箱：要是被当成「没写 --from」，假 agy 就会把 c 登进来、存进池。"""
        for blank in BLANKS:
            for argv in (["--from", blank], ["--from=" + blank]):
                with self.subTest(argv=argv):
                    rc, _out, err = self.call_add(*argv, typed=C + "\n")
                    self.assert_refused(rc, err)

    def test_blank_from_on_the_real_command_line(self):
        for argv in (["add", "--from", ""], ["add", "--from="], ["login", "--from", ""], ["add", "--from", "  "]):
            with self.subTest(argv=argv):
                r = self.raw(*argv, stdin=C + "\n")
                self.assert_refused(r.returncode, r.stderr)

    def test_blank_from_is_not_the_current_directory(self):
        """空串也不能悄悄当成「当前目录」：就算人正好站在一个登录过的 HOME 里，也是报错、不导入。"""
        src = self.source_home(C)
        src_before = self.tree(src)
        for blank in ("", "  "):
            with self.subTest(blank=blank):
                r = self.raw("add", "--from", blank, stdin=C + "\n", cwd=src)
                self.assert_refused(r.returncode, r.stderr)
                self.assertEqual(self.tree(src), src_before)

    def test_blank_from_does_not_create_a_pool(self):
        """池还没建的时候也一样：报错，不留下任何东西。"""
        os.unlink(self.pool_path)
        r = self.raw("add", "--from", "", stdin=C + "\n")
        self.assert_plain_error(r.returncode, r.stderr)
        self.assertEqual(self.agy_args(), [])
        self.assertFalse(os.path.exists(self.pool_path))
        self.assertEqual(self.names("login-", "kept-iso-"), [])

    def test_from_a_real_directory_still_works(self):
        src = self.source_home(C)
        src_before = self.tree(src)
        r = self.raw("add", "--from", src)
        self.assertEqual(r.returncode, 0, msg=r.stderr)
        self.assertEqual(self.emails(), [A, B, C])
        acc = self.acct(2)
        self.assertTrue(acc["check_ok"])
        self.assertEqual(json.loads(acc["files"][LEGACY])["token"]["refresh_token"], "rt-" + C)
        self.assertEqual(acc["files"][SCOPE], "C-scope")
        self.assertIn("gemini-5h", acc["usage"]["buckets"])
        self.assertEqual(self.tree(src), src_before, "来源目录一个字节都不动")
        calls = self.agy_log()
        self.assertEqual([c["args"] for c in calls], [["login", "--status"], ["usage", "--json"]])
        for c in calls:
            self.assertNotIn(c["home"], (self.home, src), "验证只在另一个临时目录里做")
        self.assertEqual(self.live_files(), self.before["live"], "现场不动")
        self.assertEqual(self.names("login-", "kept-iso-"), [])
        self.assertEqual(self.names("iso-"), ["iso-stale-before-add"], "自己的临时目录收走了；旧的没去清")
        self.assertTrue(os.path.isfile(os.path.join(self.stale, LEGACY)))
        self.assertIn("#3", r.stdout)


# ======================================================================== d) add 开始之前先处理切换记录

class AddHandlesJournalFirstTest(CliBase):
    """PLAN 第三节：add 开始登录之前先处理没做完的切换，处理不了就停在那里（不让人白登录一遍）。"""

    def assert_c_added(self, attachments=None):
        self.assertEqual(self.emails(), [A, U, C])
        acc = self.acct(2)
        self.assertTrue(acc["check_ok"])
        self.assertEqual({p: v for p, v in acc["files"].items() if p != LEGACY}, attachments or {})
        token = json.loads(acc["files"][LEGACY])
        self.assertEqual(token["id_token_email"], C)
        self.assertEqual(token["token"]["access_token"], "ok+r")
        self.assertIn("gemini-5h", acc["usage"]["buckets"])
        self.assertEqual(self.names("login-", "iso-", "kept-iso-"), [])

    def test_unfinished_switch_is_rolled_back_before_login_starts(self):
        """能撤回的没提交记录：先撤回并说一句，然后照常登录入池。先后顺序由包在假 agy 外的那层在登录那一刻记下。"""
        before, _target, _j = self.at_target()
        previous = self.pool()["accounts"]
        self.use_probe_agy()
        r = self.raw("add", stdin=C + "\n")
        self.assertEqual(r.returncode, 0, msg=r.stderr)
        seen = self.probe_log()
        logins = [p for p in seen if p["args"] == ["login", "--no-browser"]]
        self.assertEqual(len(logins), 1, "正好登录一次")
        self.assertEqual([p["args"] for p in seen],
                         [["login", "--no-browser"], ["login", "--status"], ["usage", "--json"]])
        self.assertFalse(logins[0]["journal"], "开始登录的那一刻，切换记录应当已经了结")
        self.assertIs(logins[0]["locked"], False, "锁只在处理切换记录时拿着；人去浏览器里登录的那几分钟不该占着账号池")
        self.assertEqual(logins[0]["live"], {rel: before.get(rel) for rel in S.KNOWN_FILES},
                         "开始登录的那一刻，现场应当已经撤回到切换前（逐文件）")
        self.assertIn("不算数", r.stdout)
        self.assertIn("已恢复到切换前的 " + A, r.stdout)
        self.assertFalse(self.journal_exists())
        self.assertEqual(self.live_files(), before, "现场和切换前逐字节一样")
        self.assertEqual([p["args"] for p in seen if p["home"] == self.home], [], "add 从头到尾不在现场调 agy")
        self.assert_c_added()
        self.assertEqual(self.pool()["accounts"][:2], previous, "原号和未提交目标的池记录没被动")
        self.assertNotIn("last_txn", self.pool(), "撤回的切换不记账")
        self.assertIn("#3", r.stdout)

    def test_rollback_runs_under_the_pool_lock(self):
        """撤回要拿着账号池的锁做（recover_journal 的约定）；这里登录随后取消，只看开头那一步。"""
        before, _target, _j = self.at_target()
        pool_before = self.file_bytes(self.pool_path)
        real, held = S._rollback, []

        def spy(*a, **kw):
            held.append(self.pool_locked())
            return real(*a, **kw)

        with mock.patch.object(S, "_rollback", spy):
            rc, out, err = self.call_add(typed="\n")
        self.assertEqual(held, [True], "应当正好撤回一次，而且那时拿着账号池的锁")
        self.assertEqual(self.at_login, [{"journal": False, "live": before, "locked": False}],
                         "开始登录时：记录已了结、现场已撤回、锁已放开")
        self.assertFalse(self.pool_locked(), "做完就放开")
        self.assertEqual(rc, 1, msg=err)
        self.assertIn("不算数", out)
        self.assertFalse(self.journal_exists())
        self.assertEqual(self.live_files(), before)
        self.assertEqual(self.file_bytes(self.pool_path), pool_before)
        self.assertEqual(self.agy_args(), [["login", "--no-browser"]])
        self.assertEqual(self.names("login-", "iso-", "kept-iso-"), [])

    def test_switch_settled_without_restoring_also_lets_add_go_on(self):
        """记录了结了但没恢复（现场已经没登录了：不动、清记录）：照实说一句，接着登录。"""
        before, target = self.seed_au()
        self.crashed(before, target, **{LEGACY: None, SCOPE: None})
        self.assertEqual(self.live_files(), {})
        previous = self.pool()["accounts"]
        rc, out, err = self.call_add(typed=C + "\n")
        self.assertEqual(rc, 0, msg=err)
        self.assertEqual(self.at_login, [{"journal": False, "live": {}, "locked": False}],
                         "正好登录一次；那一刻记录已经了结、现场没被动、锁已经放开")
        self.assertIn("不算数", out)
        self.assertNotIn("已恢复", out)
        self.assertFalse(self.journal_exists())
        self.assertEqual(self.live_files(), {}, "没登录的现场不去动它")
        self.assert_c_added()
        self.assertEqual(self.pool()["accounts"][:2], previous)
        self.assertNotIn("last_txn", self.pool())
        self.assertEqual(self.agy_args(), [["login", "--no-browser"], ["login", "--status"], ["usage", "--json"]])

    def test_committed_switch_is_only_tidied(self):
        """其实已经提交的切换：只清记录，不撤，接着登录。"""
        _before, target, j = self.at_target()
        pool = self.pool()
        pool["last_txn"] = j["id"]
        self.write_pool(pool)
        rc, out, err = self.call_add(typed=C + "\n")
        self.assertEqual(rc, 0, msg=err)
        self.assertEqual(self.at_login, [{"journal": False, "live": target, "locked": False}],
                         "正好登录一次；那一刻记录已经清掉、现场还是目标、锁已经放开")
        self.assertIn("已经做完", out)
        self.assertNotIn("不算数", out)
        self.assertFalse(self.journal_exists())
        self.assertEqual(self.live_files(), target, "已提交的切换不撤")
        self.assert_c_added()
        self.assertEqual(self.pool()["last_txn"], j["id"])
        self.assertEqual(self.pool()["accounts"][:2], pool["accounts"])
        self.assertEqual(self.agy_args(), [["login", "--no-browser"], ["login", "--status"], ["usage", "--json"]])

    # ---- 处理不了的：停在那里
    def _stuck_bad_json(self):
        self.seed_au()
        os.makedirs(self.data_dir, exist_ok=True)
        with open(S.journal_path(), "w", encoding="utf-8") as f:
            f.write('{"v": 2, "id": "0123456789abcdef", "before": ')

    def _stuck_old_format(self):
        before, target = self.seed_au()
        j = self.crashed(before, target, **{LEGACY: None, SCOPE: None, **target})
        j.pop("v")
        j["undo"] = True  # 0.4 写的记录长这样
        with open(S.journal_path(), "w", encoding="utf-8") as f:
            json.dump(j, f)

    def _stuck_too_deep(self):
        self.seed_au()
        with open(S.journal_path(), "w", encoding="utf-8") as f:
            f.write("[" * 200000)

    def _stuck_foreign_aux(self):
        """现场是目标的令牌，外加一个既不是切换前、也不是这次放进去的附属文件：分不清归谁，撤回会卡住。"""
        self.at_target()
        self.put(SCOPE, "written-by-someone-else")

    def assert_stopped(self, rc, err, before):
        self.assert_plain_error(rc, err)
        self.assertIn("agyswap recover", err)
        self.assertEqual(self.agy_args(), [], "登录根本不该开始，agy 一次都不该被调")
        self.assertEqual(self.names("login-", "iso-", "kept-iso-"), [], "不留登录目录、不留隔离目录")
        if before["live"].get(SCOPE) == "written-by-someone-else":
            journal = json.loads(before["journal"])
            if "hold" not in journal:
                self.assert_hold(journal, SCOPE)
                before["journal"] = self.file_bytes(S.journal_path())
        self.assertEqual(self.state(), before, "除首次记录冲突外，池、现场、备份和记录都原样")
        self.assertIsNotNone(before["journal"], "切换记录留着")
        self.assertEqual(self.emails(), [A, U])

    def _check_interactive_add_stops(self, setup: str):
        getattr(self, setup)()
        before = self.state()
        r = self.raw("add", stdin=C + "\n")
        self.assert_stopped(r.returncode, r.stderr, before)
        self.assertNotIn("example.invalid", r.stdout, "登录网址都不该给出来")
        # 本进程里再来一遍，结果一样
        rc, _out, err = self.call_add(typed=C + "\n")
        self.assertEqual(self.at_login, [])
        self.assert_stopped(rc, err, before)

    def _check_add_from_stops(self, setup: str):
        getattr(self, setup)()
        src = self.source_home(C)
        src_before = self.tree(src)
        before = self.state()
        r = self.raw("add", "--from", src)
        self.assert_stopped(r.returncode, r.stderr, before)
        self.assertEqual(self.tree(src), src_before)

    def test_interactive_add_stops_on_unreadable_journal(self):
        self._check_interactive_add_stops("_stuck_bad_json")

    def test_interactive_add_stops_on_old_format_journal(self):
        self._check_interactive_add_stops("_stuck_old_format")

    def test_interactive_add_stops_on_too_deep_journal(self):
        self._check_interactive_add_stops("_stuck_too_deep")

    def test_interactive_add_stops_when_rollback_is_stuck(self):
        self._check_interactive_add_stops("_stuck_foreign_aux")

    def test_add_from_stops_on_unreadable_journal(self):
        self._check_add_from_stops("_stuck_bad_json")

    def test_add_from_stops_on_old_format_journal(self):
        self._check_add_from_stops("_stuck_old_format")

    def test_add_from_stops_on_too_deep_journal(self):
        self._check_add_from_stops("_stuck_too_deep")

    def test_add_from_stops_when_rollback_is_stuck(self):
        self._check_add_from_stops("_stuck_foreign_aux")

    def test_add_from_rolls_back_then_imports(self):
        """add --from 同理：能撤回的先撤回，再导入。"""
        before, _target, _j = self.at_target()
        previous = self.pool()["accounts"]
        src = self.source_home(C)
        src_before = self.tree(src)
        self.use_probe_agy()
        r = self.raw("add", "--from", src)
        self.assertEqual(r.returncode, 0, msg=r.stderr)
        seen = self.probe_log()
        self.assertEqual([p["args"] for p in seen], [["login", "--status"], ["usage", "--json"]])
        for p in seen:
            self.assertFalse(p["journal"], "开始验证的时候切换记录应当已经了结")
            self.assertEqual(p["live"], {rel: before.get(rel) for rel in S.KNOWN_FILES})
        self.assertIn("已恢复到切换前的 " + A, r.stdout)
        self.assertEqual(self.live_files(), before)
        self.assertEqual(self.tree(src), src_before)
        self.assert_c_added({SCOPE: src_before[SCOPE].decode("utf-8")})
        self.assertEqual(self.pooled(2)["token"]["refresh_token"],
                         json.loads(src_before[LEGACY])["token"]["refresh_token"])
        self.assertEqual(self.pool()["accounts"][:2], previous)
        self.assertFalse(self.journal_exists())
        self.assertNotIn("last_txn", self.pool())


# ======================================================================== e) save / rm 也清过期的临时目录

class TidyOnSaveRmTest(CliBase):
    """PLAN 三、五节：save / rm 也清过期的、有本版创建证明且无留存记号的 iso-* 和 .agyswap-* 残留。
    无创建证明的旧目录、留存目录和未过期残留仍不清。"""

    def setUp(self):
        super().setUp()
        self.set_behavior({"refresh_on_usage": False})

    def litter(self):
        d = self.data_dir
        auth, conf = self.path(S.AUTH_DIR), self.path(S.CONF_DIR)
        gone = [self.created_iso(STALE), self.created_iso(ANCIENT),
                self.stale_temp(d), self.stale_temp(auth), self.stale_temp(conf)]
        kept = [self.old_file(os.path.join(d, ".agyswap-stale")),
                self.old_file(os.path.join(auth, ".agyswap-stale")),
                self.old_file(os.path.join(conf, ".agyswap-stale")),
                self.created_iso(FRESH), self.created_iso(ANCIENT, keep=True),
                self.old_dir("iso-legacy", ANCIENT), self.old_dir("probe-stale", STALE),
                self.old_dir("login-old", ANCIENT),
                self.old_dir("kept-iso-old", ANCIENT),
                self.old_dir("kept-iso-marked", ANCIENT, mark=True),
                self.old_file(os.path.join(d, "replaced-old.json"), ANCIENT),
                self.old_file(os.path.join(d, ".agyswap-fresh"), FRESH),
                self.old_file(os.path.join(auth, ".agyswap-fresh"), FRESH)]
        return gone, self.litter_contents(kept)

    def assert_tidied(self, gone, kept, who):
        for p in gone:
            self.assertFalse(os.path.lexists(p), f"{who}：过期的 {os.path.relpath(p, self.home)} 应当被清掉")
        self.assert_litter_unchanged(kept, who)

    def assert_saved(self, live):
        self.assertEqual(self.live_files(), live)
        self.assertEqual(self.emails(), [A])
        self.assertEqual(self.acct(0)["files"], live)
        self.assertFalse(self.journal_exists())
        self.assertNotIn("last_txn", self.pool())
        self.assertEqual(self.agy_args(), [["usage", "--json"]])

    def test_save_tidies(self):
        self.set_live(cred(A))
        live = self.live_files()
        gone, kept = self.litter()
        self.ok(self.call("save"))
        self.assert_saved(live)
        self.assert_tidied(gone, kept, "save")

    def test_save_tidies_first_even_if_nothing_can_be_saved(self):
        """清理在开头：现场没登录、存不了，过期的也已经清了。"""
        gone, kept = self.litter()
        rc, _out, err = self.call("save")
        self.assert_plain_error(rc, err)
        self.assertIn("没登录", err)
        self.assertEqual(self.state(), {"pool": None, "live": {}, "journal": None, "backups": ["replaced-old.json"]})
        self.assertEqual(self.agy_args(), [])
        self.assert_tidied(gone, kept, "没存成的 save")

    def test_rm_tidies(self):
        self.seed_ab()
        live, b = self.live_files(), self.acct(1)
        gone, kept = self.litter()
        self.ok(self.call("rm", "-y", "1"))
        self.assertEqual(self.pool()["accounts"], [b])
        self.assertNotIn("last_txn", self.pool())
        self.assertFalse(self.journal_exists())
        self.assertEqual(self.live_files(), live)
        self.assertEqual(self.agy_args(), [])
        self.assert_tidied(gone, kept, "rm -y")

    def test_rm_tidies_before_it_asks(self):
        """清理在开头：问确认的那一刻过期的已经没了；随后没同意、没删，也不影响。"""
        self.seed_ab()
        gone, kept = self.litter()
        before = self.state()
        at_prompt = []
        stdin = _WatchedStdin("", lambda: at_prompt.append([os.path.lexists(p) for p in gone]))
        with mock.patch.object(sys, "stdin", stdin):
            rc, _out, err = self.call("rm", "1")
        self.assertEqual(at_prompt, [[False] * len(gone)], "应当正好问过一次，而且那时过期的都已经清掉")
        self.assert_plain_error(rc, err)
        self.assertIn("没删", err)
        self.assertEqual(self.state(), before)
        self.assertEqual(self.agy_args(), [])
        self.assert_tidied(gone, kept, "没删成的 rm")

    def test_subprocess_save_and_rm_tidy(self):
        """真子进程各走一遍。"""
        self.set_live(cred(A))
        live = self.live_files()
        gone, kept = self.litter()
        r = self.raw("save")
        self.assertEqual(r.returncode, 0, msg=r.stderr)
        self.assert_saved(live)
        self.assert_tidied(gone, kept, "save")
        self.reset_calls()
        again = [self.created_iso(), self.stale_temp(self.data_dir)]
        r = self.raw("rm", "-y", "1")
        self.assertEqual(r.returncode, 0, msg=r.stderr)
        self.assertEqual(self.pool()["accounts"], [])
        self.assertNotIn("last_txn", self.pool())
        self.assertFalse(self.journal_exists())
        self.assertEqual(self.live_files(), live)
        self.assertEqual(self.agy_args(), [])
        self.assert_tidied(again, kept, "rm -y")

    def test_read_only_commands_and_add_from_do_not_tidy(self):
        """对照（行为参考）：list --cached、status 只看不清；add --from 不在导入前清理旧的临时目录。"""
        self.seed_ab()
        gone, kept = self.litter()
        kept.update(self.litter_contents(gone))
        src = self.source_home(C)
        before, source = self.state(), self.tree(src)
        accounts = self.pool()["accounts"]
        for argv, calls in ((["list", "--cached"], []), (["status"], [["login", "--status"]]),
                            (["add", "--from", src], [["login", "--status"], ["usage", "--json"]])):
            with self.subTest(argv=argv[:2]):
                self.reset_calls()
                self.ok(self.call(*argv))
                self.assert_litter_unchanged(kept, " ".join(argv[:2]))
                self.assertEqual(self.agy_args(), calls)
                if argv[0] != "add":
                    self.assertEqual(self.state(), before)
        self.assertEqual(self.tree(src), source)
        self.assertEqual(self.live_files(), before["live"])
        self.assertEqual(self.emails(), [A, B, C])
        self.assertEqual(self.pool()["accounts"][:2], accounts)
        self.assertEqual(self.acct(2)["files"], {p: v.decode("utf-8") for p, v in source.items()})
        self.assertFalse(self.journal_exists())
        self.assertNotIn("last_txn", self.pool())


# ======================================================================== f) 隔离目录留存：记号和改名各做各的

class IsolatedHomeKeepTest(CliBase):
    """PLAN 第五节：留存时先在目录里放记号文件、再改名，两步各做各的：记号写不成不耽误改名；改名没成会说出来，
    带记号的 iso-* 不会被清理；两样都没成，照实说「过 30 分钟会被清理，要留请现在拷走」。
    （「记号写不成、存池也失败时副本留得住」那一条在 test_review3.py 里已有，这里补另外几种组合。）"""

    NEWER = json.dumps(cred(C, access="refreshed-inside", rt="rt-c-first"))

    def crash_inside(self, *, mark_ok: bool, rename_ok: bool):
        """进隔离目录、标「要留」、模拟 agy 在里面刷新了令牌，然后出事。
        返回 (那个目录原来的路径, 标准错误里说的话, {"mark": 放记号试了几次, "rename": 改名试了几次})。"""
        files = {LEGACY: json.dumps(cred(C, rt="rt-c-first")), SCOPE: "C-scope"}
        tries = {"mark": 0, "rename": 0}
        box = {}
        real_open = builtins.open

        def guarded_open(path, *a, **kw):
            if isinstance(path, (str, os.PathLike)) and os.path.basename(os.fspath(path)) == S.KEEP_MARK:
                tries["mark"] += 1
                if not mark_ok:
                    raise OSError(28, "No space left on device")
            return real_open(path, *a, **kw)

        def guarded(real):
            def move(src, dst, *a, **kw):
                if os.path.basename(os.fspath(src)).startswith("iso-"):
                    tries["rename"] += 1
                    if not rename_ok:
                        raise OSError(18, "Invalid cross-device link")
                return real(src, dst, *a, **kw)
            return move

        err = io.StringIO()
        with contextlib.redirect_stderr(err), mock.patch.object(builtins, "open", guarded_open), \
                mock.patch.object(os, "rename", guarded(os.rename)), \
                mock.patch.object(os, "replace", guarded(os.replace)):
            with self.assertRaises(ZeroDivisionError):
                with S.isolated_home(files) as iso:
                    box["path"] = iso.path
                    iso.keep = True
                    with real_open(os.path.join(iso.path, LEGACY), "w", encoding="utf-8") as f:
                        f.write(self.NEWER)
                    1 / 0
        return box["path"], err.getvalue(), tries

    def assert_copy_in(self, d: str):
        with open(os.path.join(d, LEGACY), encoding="utf-8") as f:
            self.assertEqual(f.read(), self.NEWER, "留下来的是刷新过的那一份")
        with open(os.path.join(d, SCOPE), encoding="utf-8") as f:
            self.assertEqual(f.read(), "C-scope")

    def status_out(self) -> str:
        _rc, out, _err = self.call("status")
        return out

    def test_mark_written_but_rename_failed(self):
        path, said, tries = self.crash_inside(mark_ok=True, rename_ok=False)
        self.assertGreaterEqual(tries["rename"], 1, "改名确实试过、确实被拦下了")
        self.assertTrue(os.path.basename(path).startswith("iso-"))
        self.assertTrue(os.path.isdir(path), "目录还在原处")
        self.assertTrue(os.path.isfile(os.path.join(path, S.KEEP_MARK)), "目录带着记号")
        self.assert_copy_in(path)
        self.assertEqual(self.names("kept-iso-"), [])
        self.assertIn(path, said)
        self.assertIn("原处", said)
        self.assertIn("别删", said)
        self.assertNotIn("30 分钟", said, "带着记号不会被清理，不该说会被清")
        # 这句话是实话：过期之后清理也不动它
        self.age(path, ANCIENT)
        S.cleanup_stale()
        self.assert_copy_in(path)

    def test_mark_and_rename_both_failed(self):
        path, said, tries = self.crash_inside(mark_ok=False, rename_ok=False)
        self.assertGreaterEqual(tries["mark"], 1, "放记号确实试过、确实被拦下了")
        self.assertGreaterEqual(tries["rename"], 1, "记号没放成也要去试改名")
        self.assertFalse(os.path.lexists(os.path.join(path, S.KEEP_MARK)))
        self.assertTrue(os.path.isdir(path))
        self.assert_copy_in(path)
        self.assertEqual(self.names("kept-iso-"), [])
        self.assertIn(path, said)
        for word in ("30 分钟", "清理", "拷走"):
            self.assertIn(word, said)
        # 和「只是改名没成」的那一句不能是同一句话
        path2, said2, _ = self.crash_inside(mark_ok=True, rename_ok=False)
        self.assertNotEqual(said.replace(path, "<目录>"), said2.replace(path2, "<目录>"))
        self.assertNotIn("拷走", said2)
        # 这句话也是实话：没到期限不会被清，过了期限就被清掉
        S.cleanup_stale()
        self.assert_copy_in(path)
        self.age(path, STALE)
        S.cleanup_stale()
        self.assertFalse(os.path.lexists(path), "没记号、名字也没改成的，过期就会被清掉 —— 所以才要当场说清楚")
        self.assertTrue(os.path.isdir(path2), "带记号的那个不受影响")

    def test_mark_failed_but_rename_went_through(self):
        path, said, tries = self.crash_inside(mark_ok=False, rename_ok=True)
        self.assertGreaterEqual(tries["mark"], 1, "放记号确实试过、确实被拦下了")
        self.assertGreaterEqual(tries["rename"], 1, "记号没放成不耽误改名")
        kept = "kept-" + os.path.basename(path)
        self.assertEqual(self.names("kept-iso-"), [kept])
        self.assertEqual(self.names("iso-"), [])
        self.assertFalse(os.path.lexists(path))
        kept_dir = os.path.join(self.data_dir, kept)
        self.assertFalse(os.path.lexists(os.path.join(kept_dir, S.KEEP_MARK)), "（记号确实没写成）")
        self.assert_copy_in(kept_dir)
        self.assertNotIn("拷走", said, "已经留住了，不该吓人说会被清理")
        self.assertIn(kept, self.status_out(), "status 要能列出它")
        self.age(kept_dir, ANCIENT)
        S.cleanup_stale()
        self.assert_copy_in(kept_dir)

    def test_both_steps_fine(self):
        path, said, tries = self.crash_inside(mark_ok=True, rename_ok=True)
        self.assertGreaterEqual(min(tries.values()), 1, "两步都确实做过")
        kept = "kept-" + os.path.basename(path)
        self.assertEqual(self.names("kept-iso-"), [kept])
        self.assertEqual(self.names("iso-"), [])
        kept_dir = os.path.join(self.data_dir, kept)
        self.assertTrue(os.path.isfile(os.path.join(kept_dir, S.KEEP_MARK)))
        self.assert_copy_in(kept_dir)
        self.assertNotIn("没成", said, "两步都成了，没有什么失败可报")
        self.assertIn(kept, self.status_out())

    def test_list_refresh_disk_full_keeps_the_copy_and_status_shows_it(self):
        """从命令走一遍：list -r 查别的号，查成了、存池时磁盘满，记号也写不出来 → 副本改名留下，status 列得出。"""
        self.seed_ab()
        pool_before = self.file_bytes(self.pool_path)
        real_save, real_open = S.save_pool, builtins.open
        saves, marks = [], []

        def full_on_second_save(pool):
            saves.append(1)
            if len(saves) >= 2:  # 第一次是当前号的结果，第二次是隔离查询 #1 a 的结果
                raise OSError(28, "No space left on device")
            return real_save(pool)

        def no_room_for_mark(path, *a, **kw):
            if isinstance(path, (str, os.PathLike)) and os.path.basename(os.fspath(path)) == S.KEEP_MARK:
                marks.append(1)
                raise OSError(28, "No space left on device")
            return real_open(path, *a, **kw)

        with mock.patch.object(S, "save_pool", full_on_second_save), \
                mock.patch.object(builtins, "open", no_room_for_mark):
            rc, _out, err = self.call("list", "-r")
        self.assertEqual(rc, 1, msg=err)
        self.assertEqual(len(saves), 2, "第二次存池确实被拦下了")
        self.assertGreaterEqual(len(marks), 1, "放记号确实试过、确实被拦下了")
        self.assertNotIn("意外错误", err)
        kept = self.names("kept-iso-")
        self.assertEqual(len(kept), 1, "记号写不成也要改名留下")
        self.assertEqual(self.names("iso-"), [])
        with open(os.path.join(self.data_dir, kept[0], LEGACY), encoding="utf-8") as f:
            left = json.load(f)
        self.assertEqual(left["id_token_email"], A)
        self.assertEqual(left["token"]["access_token"], "ok+r+r", "留下的是这次查询刷新过、还没存进池的那一份")
        self.assertEqual(json.loads(self.acct(0)["files"][LEGACY])["token"]["access_token"], "ok+r", "池里还是旧的")
        self.assertNotEqual(self.file_bytes(self.pool_path), pool_before, "（当前号那一次是存成了的）")
        self.assertIn(kept[0], self.status_out())


# ======================================================================== g) status 的退出码

class StatusExitCodeTest(CliBase):
    """agy 说已登录 → 0；现场没登录 → 0；agy 说没登录而现场有登录文件 → 1。status 不改登录文件和账号池。"""

    def test_signed_in_is_zero(self):
        self.seed_ab()
        before = self.state()
        rc, out, err = self.call("status")
        self.assertEqual(rc, 0, msg=err)
        self.assertIn("Signed in as " + B, out)
        self.assertEqual(self.agy_log(), [{"home": self.home, "args": ["login", "--status"]}])
        self.assertEqual(self.state(), before)

    def test_signed_in_but_not_in_pool_is_zero(self):
        self.set_live(cred(C))
        rc, out, err = self.call("status")
        self.assertEqual(rc, 0, msg=err)
        self.assertIn("Signed in as " + C, out)
        self.assertEqual(self.agy_args(), [["login", "--status"]])
        self.assertFalse(os.path.exists(self.pool_path), "status 不建账号池")

    def test_not_signed_in_at_all_is_zero(self):
        for with_pool in (False, True):  # 先在没有账号池的时候看，再存两个号进池、退出登录后看
            if with_pool:
                self.set_behavior(None)
                self.seed_ab()
                os.unlink(self.path(LEGACY))
            for real_wording in (False, True):
                with self.subTest(with_pool=with_pool, real_wording=real_wording):
                    self.set_behavior({"real_auth_wording": real_wording})
                    self.assertEqual(self.live_files(), {})
                    self.reset_calls()
                    rc, out, err = self.call("status")
                    self.assertEqual(rc, 0, msg=err)
                    self.assertIn("没登录", out)
                    self.assertRegex(out, r"(?i)not signed in")
                    self.assertEqual(self.agy_args(), [["login", "--status"]])
                    self.assertEqual(self.live_files(), {})

    def test_agy_says_signed_out_while_login_files_exist_is_one(self):
        for pooled in (False, True):  # 先是池里没有的号，再是池里 #2 的同一次登录
            if pooled:
                self.set_behavior(None)
                self.seed_ab()
            for real_wording in (False, True):
                with self.subTest(pooled=pooled, real_wording=real_wording):
                    self.set_behavior({"real_auth_wording": real_wording})
                    self.set_live(cred(B, access="BAD-expired"))
                    before = self.state()
                    self.reset_calls()
                    rc, out, err = self.call("status")
                    self.assertEqual(rc, 1, msg=out + err)
                    self.assertNotIn("意外错误", err, "退出码 1 是结论，不是出了意外")
                    self.assertRegex(out, r"(?i)not signed in")
                    self.assertEqual(self.agy_args(), [["login", "--status"]])
                    self.assertEqual(self.state(), before, "status 不改登录文件和账号池")

    def test_exit_codes_of_the_real_process(self):
        self.set_behavior({"real_auth_wording": True})
        r = self.raw("status")
        self.assertEqual(r.returncode, 0, msg=r.stdout + r.stderr)  # 没登录
        self.assertIn("没登录", r.stdout)
        self.set_live(cred(A))
        r = self.raw("status")
        self.assertEqual(r.returncode, 0, msg=r.stdout + r.stderr)  # 已登录
        self.assertIn("Signed in as " + A, r.stdout)
        self.set_live(cred(A, access="BAD-expired"))
        r = self.raw("status")
        self.assertEqual(r.returncode, 1, msg=r.stdout + r.stderr)  # agy 说没登录，现场却有登录文件
        self.assertIn("expired or revoked", r.stdout)
        self.assertNotIn("意外错误", r.stderr)

    def test_asks_agy_while_holding_the_pool_lock(self):
        """PLAN 第三节：问 agy login --status 的那一下拿着账号池的锁；问完放开。"""
        self.seed_ab()
        self.use_probe_agy()
        rc, _out, err = self.call("status")
        self.assertEqual(rc, 0, msg=err)
        seen = self.probe_log()
        self.assertEqual([(p["args"], p["home"]) for p in seen], [(["login", "--status"], self.home)])
        self.assertIs(seen[0]["locked"], True, "agy 被调用的那一刻，账号池的锁应当有人（status 自己）拿着")
        self.assertFalse(self.pool_locked())

    def test_pool_busy_means_agy_is_not_asked_and_exit_code_is_zero(self):
        """等不到锁（这里一直占着）就不问 agy，照实说，退出码按 0 算 —— 哪怕问了的话结论会是 1。"""
        self.assertIn("等 5 秒拿不到锁，就说明账号池被占用，这次不问", REFERENCE)
        self.seed_ab()
        self.set_live(cred(B, access="BAD-expired"))
        before = self.state()
        fd = os.open(os.path.join(self.data_dir, ".lock"), os.O_RDWR)
        try:
            fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
            r = self.raw("status")
            self.assertTrue(self.pool_locked(), "（锁确实一直占着）")
        finally:
            os.close(fd)
        self.assertEqual(r.returncode, 0, msg=r.stdout + r.stderr)
        self.assertEqual(self.agy_args(), [], "没拿到锁就不该去问 agy")
        self.assertRegex(r.stdout, r"占着|锁", "要照实说是因为账号池被占着才没问")
        self.assertNotRegex(r.stdout, r"(?i)signed in")
        self.assertEqual(self.state(), before)

    def _status_without_agy(self):
        self.seed_ab()
        before = self.state()
        with mock.patch.object(S, "agy_bin", side_effect=S.SwapError("找不到 agy 程序")) as gone:
            rc, out, err = self.call("status")
        self.assertGreaterEqual(gone.call_count, 1, "确实去找过 agy、确实没找到")
        self.assertEqual(self.state(), before)
        self.assertFalse(self.pool_locked())
        return rc, out, err

    def test_agy_missing_changes_nothing(self):
        rc, out, err = self._status_without_agy()
        self.assertIn(rc, (0, 1))
        self.assertNotIn("意外错误", out + err)

    # （当初标过 expectedFailure：代码改对之后去掉了，现在是回归测试。）
    def test_agy_missing_is_not_reported_as_a_busy_pool(self):
        """代码和规矩对不上：cmd_status 用 `except SwapError` 接「等不到锁」，把锁里面 login_status() →
        agy_bin() 抛的「找不到 agy 程序」也一起接走了，于是说成「别的 agyswap 正占着账号池…没去问 agy」、退出码 0。
        其实没有谁占着池（锁当场就拿到了）。规矩是「等 5 秒拿不到就不问，照实说」；这一批之前这里是照实报
        「找不到 agy 程序」、退出码 1。"""
        _rc, out, err = self._status_without_agy()
        self.assertNotIn("占着账号池", out)
        self.assertIn("找不到 agy", out + err)


# ======================================================================== h) 行为参考里和这一批有关的几句话

class ReadmeTest(CliBase):
    """行为参考说的和实际做的对得上（挑能核对的）。每条先确认行为参考里还有那句话，再核对行为。"""

    def setUp(self):
        super().setUp()
        self.seed_ab()

    def test_add_cancelled_or_failed_login_leaves_no_login_dir(self):
        self.assertIn("确认没有登录可留时自动删", REFERENCE)
        before = self.state()
        for typed in ("\n", ""):  # 空行 = 取消；什么都没输就结束
            with self.subTest(typed=typed):
                self.reset_calls()
                r = self.raw("add", stdin=typed)
                self.assert_plain_error(r.returncode, r.stderr)
                self.assertEqual(self.agy_args(), [["login", "--no-browser"]], "（确实进过登录这一步）")
                self.assertEqual(self.names("login-", "iso-", "kept-iso-"), [], "没有东西可留，临时目录直接删掉")
                self.assertEqual(self.state(), before)

    def test_add_keeps_login_dir_when_login_wrote_files_but_checking_failed(self):
        self.assertIn("会保留 `login-*`；一般的验证失败会在报错里给出路径", REFERENCE)
        self.assertIn("导入不会改动来源目录", REFERENCE)
        before = self.state()
        self.set_behavior({"per_email": {C: {"usage_stderr": "dial tcp 127.0.0.1:1: i/o timeout\n",
                                             "usage_exit_code": 1}}})
        r = self.raw("add", stdin=C + "\n")
        self.assert_plain_error(r.returncode, r.stderr)
        kept = self.names("login-")
        self.assertEqual(len(kept), 1)
        kept_dir = os.path.join(self.data_dir, kept[0])
        self.assertIn(kept_dir, r.stderr, "路径要打出来")
        with open(os.path.join(kept_dir, LEGACY), encoding="utf-8") as f:
            self.assertEqual(json.load(f)["id_token_email"], C)
        self.assertEqual(self.state(), before, "没验证成的不入池")
        self.assertEqual(self.names("iso-", "kept-iso-"), [])
        rc, out, _err = self.call("status")
        self.assertEqual(rc, 0)
        self.assertIn(kept[0], out, "status 能看到留着的目录")
        # 网络好了：add --from 那个目录再试，成；来源目录不动
        self.set_behavior(None)
        left = self.tree(kept_dir)
        r = self.raw("add", "--from", kept_dir)
        self.assertEqual(r.returncode, 0, msg=r.stderr)
        self.assertEqual(self.emails(), [A, B, C])
        self.assertTrue(self.acct(2)["check_ok"])
        self.assertEqual(self.tree(kept_dir), left)

    def test_which_commands_tidy_stale_temp_dirs(self):
        self.assertIn("会由普通 `list`（包括 `-r`）、`save`、`use`、`rm`、交互式 `add` 或 `auto` 例行清理", REFERENCE)
        self.assertIn("也不会清理过期临时目录", REFERENCE)
        src = self.source_home(C)

        self.set_behavior({"refresh_on_usage": False})
        initial_pool = self.file_bytes(self.pool_path)
        initial_accounts = self.pool()["accounts"]
        initial_live = self.live_files()
        source = self.tree(src)
        usage, status, login = ["usage", "--json"], ["login", "--status"], ["login", "--no-browser"]
        cases = [(["list"], True, 0, [usage]), (["save"], True, 0, [usage]),
                 (["use", "1"], True, 0, [usage, status, usage]),
                 (["rm", "1"], True, 1, []), (["add"], True, 1, [login]),
                 (["add", "--from", src], False, 0, [status, usage]),
                 (["list", "--cached"], False, 0, [])]
        for i, (argv, tidies, code, calls) in enumerate(cases):
            with self.subTest(argv=argv[:2]):
                # 每项都从同一份池、同一组现场文件开始，临时文件也各有自己的路径。
                with open(self.pool_path, "wb") as f:
                    f.write(initial_pool)
                S.apply_exact(self.home, initial_live)
                self.reset_calls()
                stale = [self.created_iso(), self.stale_temp(self.data_dir)]
                kept = [self.old_dir(f"probe-legacy-{i}")]
                untouched = self.litter_contents(kept if tidies else kept + stale)
                try:
                    if argv == ["add"]:
                        rc, _out, err = self.call_add(typed="\n")
                        self.assertEqual(self.at_login, [{"journal": False, "live": initial_live, "locked": False}])
                        self.assertIn("没有登录成功", err)
                    else:
                        rc, _out, err = self.call_in(*argv, stdin="n\n")
                        if argv[0] == "rm":
                            self.assertIn("没删", err)
                    self.assertEqual(rc, code, msg=err)
                    self.assertNotIn("意外错误", err)
                    self.assertEqual(self.agy_args(), calls)
                    self.assertFalse(self.journal_exists())
                    if argv == ["use", "1"]:
                        self.assertEqual(self.live_files(), initial_accounts[0]["files"])
                        self.assertTrue(self.pool()["last_txn"])
                    else:
                        self.assertEqual(self.live_files(), initial_live)
                        self.assertNotIn("last_txn", self.pool())
                    self.assertEqual(self.emails(), [A, B, C] if argv[:2] == ["add", "--from"] else [A, B])
                    self.assertEqual([self.acct(j)["files"] for j in range(2)], [a["files"] for a in initial_accounts])
                    if argv[:2] == ["add", "--from"]:
                        self.assertTrue(self.acct(2)["check_ok"])
                        self.assertEqual(self.acct(2)["files"], {p: v.decode("utf-8") for p, v in source.items()})
                    if argv in (["rm", "1"], ["add"], ["list", "--cached"]):
                        self.assertEqual(self.file_bytes(self.pool_path), initial_pool)
                    self.assertEqual(self.tree(src), source)
                    if tidies:
                        self.assertEqual([os.path.lexists(p) for p in stale], [False, False])
                    self.assert_litter_unchanged(untouched, " ".join(argv[:2]))
                finally:
                    for p in stale + kept:
                        if os.path.isdir(p):
                            shutil.rmtree(p)
                        elif os.path.lexists(p):
                            os.unlink(p)

    def test_add_deals_with_unfinished_switch_first(self):
        """行为参考：add（包括 add --from）开始之前会先处理没做完的切换；处理不了就停在那里并提示用 agyswap recover。"""
        self.assertIn("在登录或导入前会先处理没做完的切换", REFERENCE)
        self.assertIn("开头就处理不了时会提示用 `agyswap recover`，不会让你先白登录一遍", REFERENCE)
        with open(S.journal_path(), "w", encoding="utf-8") as f:
            f.write("not a journal")
        before = self.state()
        src = self.source_home(C)
        for argv in (["add"], ["add", "--from", src]):
            with self.subTest(argv=argv[:2]):
                r = self.raw(*argv, stdin=C + "\n")
                self.assert_plain_error(r.returncode, r.stderr)
                self.assertIn("agyswap recover", r.stderr)
                self.assertEqual(self.agy_args(), [])
                self.assertEqual(self.names("login-", "iso-", "kept-iso-"), [])
                self.assertEqual(self.state(), before)


if __name__ == "__main__":
    unittest.main()
