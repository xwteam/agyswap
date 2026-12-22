"""两轮自查修正（docs/PLAN-0.5.md 第八节、第九节）里和「自动切换 / agy 的输出 / status / 环境检查 / 真 agy 原文 / 候选冷却 / classify_error」有关的回归测试。

对应的规矩：PLAN-0.5 第三节（pause、status）、第四节（含连着被拒候选冷却）、第五节（认证错误、login_status、agy 的输出、JSON 读写、环境）、
第六节末尾「在真 agy 上核实过的」那几句原文。断言照规矩写，不照代码现状写；代码和规矩对不上的用例当初标过 expectedFailure，代码改对之后都去掉了。

约定和别的测试文件一样：每个用例一个临时 HOME，用 tests/fake_agy.py 代替真 agy。
- 「agy 吐出非 UTF-8 字节」的做法：给假 agy 外包一层小脚本（ScBase.raw_agy），把假 agy 输出里的记号 @@RAW@@ 换成原始字节
  0xFF 0xFE 再写出去。（不用 PYTHONIOENCODING=…:surrogateescape：Python 的标准错误不认那个错误处理方式，写不出原始字节。）
- 需要「别的程序正好在这时候插手」的地方，优先在本进程里包住函数注入；真起进程去卡并发窗口的只留了两条（暂停、SIGTERM），
  用一个外包脚本把假 agy 拦在半路、等测试放行，不靠掐时间。（status 等锁那条也起了真进程，锁由测试进程占着，它要真等满 5 秒。）
- 和时限有关的摆法都不靠「几秒内跑完」：要么把检查时间改成很久以前 / 把时限调到用不上，要么用假的钟。
"""
from __future__ import annotations

import base64
import contextlib
import datetime
import fcntl
import io
import json
import os
import shutil
import signal
import subprocess
import sys
import time
import unittest
from unittest import mock

HERE = os.path.dirname(os.path.abspath(__file__))
if HERE not in sys.path:
    sys.path.insert(0, HERE)

from test_agyswap import A, AGYSWAP, B, C, FAKE, LEGACY, SCOPE, S, cred  # noqa: E402
from test_review2 import Review2Base  # noqa: E402

RAW = "@@RAW@@"                            # ScBase.raw_agy 的外包脚本会把这个记号换成原始字节 FF FE（不是合法的 UTF-8）
REPL = "\ufffd\ufffd"                      # 规矩：读不出来的字节换成替代符
OLD = "2020-01-01T00:00:00+00:00"          # 一个明显很旧的检查时间
DEEP = "[" * 50000 + "]" * 50000           # 嵌套深得解析不了的 JSON（10 万字符，没超过登录文件的大小上限）
MID = "[" * 3000 + "]" * 3000              # 还解析得了，但已经深过 Python 自己的递归上限（写回去时会出事）
USAGE = ["usage", "--json"]
STATUS = ["login", "--status"]

# 真 agy 1.5.31 的原文（PLAN-0.5 第六节；假 agy 的 real_auth_wording 就照这几句说）
REAL_USAGE_EXPIRED = "Error: Please sign in to view account usage. Launch the CLI without arguments to sign in."
REAL_USAGE_REVOKED = ('Error: Eligibility check failed: Post "https://daily-cloudcode-pa.googleapis.com/v1internal:'
                      'loadCodeAssist": oauth2: "invalid_grant" "Bad Request"')
REAL_STATUS_EXPIRED = "Error: not signed in (saved credentials are expired or revoked); run 'agy login' to sign in"
REAL_STATUS_NONE = "Error: not signed in; run 'agy login' to sign in"


def usage_json(**fractions) -> str:
    """一份合格的 agy usage --json 输出（只有 Gemini 两项）。"""
    f = {"gemini-weekly": 0.9, "gemini-5h": 1}
    f.update({k.replace("_", "-"): v for k, v in fractions.items()})
    return json.dumps({"status": "SUCCESS", "command": {"name": "usage", "data": {"groups": [
        {"name": "Gemini Models", "buckets": [
            {"id": k, "remaining_fraction": v, "reset_time": "2099-01-01T00:00:00Z"} for k, v in f.items()]}]}}}) + "\n"


class _StopLoop(BaseException):
    """测试用：把常驻循环从 time.sleep 那里打断。"""


class ScBase(Review2Base):
    # ---- 环境变量（Base.setUp 的 patch.dict 结束时会把 os.environ 整个还原）
    def setenv(self, key: str, value: str):
        self.env[key] = value
        os.environ[key] = value

    def delenv(self, key: str):
        self.env.pop(key, None)
        os.environ.pop(key, None)

    # ---- 调用记录：一次都没调过 agy 时记录文件还不存在
    def agy_calls(self):
        if not os.path.exists(self.calls):
            return []
        return super().agy_calls()

    # ---- 起始状态（在本进程里存，省几次起进程）
    def save_here(self, c: dict, rel: str = LEGACY):
        self.set_live(c, rel)
        rc, _out, err = self.call("save")
        self.assertEqual(rc, 0, err)

    def seed2(self):
        """池里 #1 a、#2 b（都验证过），现场登录着 b。"""
        for e in (A, B):
            self.save_here(cred(e))
        self.assertEqual(self.emails(), [A, B])
        self.clear_calls()

    def seed3(self):
        """池里 #1 a、#2 b、#3 c（都验证过），现场登录着 c。"""
        for e in (A, B, C):
            self.save_here(cred(e))
        self.assertEqual(self.emails(), [A, B, C])
        self.clear_calls()

    def edit_pool(self, fn):
        pool = self.pool()
        fn(pool)
        self.write_pool(pool)

    def backdate(self, *idx: int, at: str = OLD):
        """把池里这几个号的「上次检查时间」改成 at。"""
        def fn(pool):
            for i in idx:
                pool["accounts"][i]["checked_at"] = at
        self.edit_pool(fn)

    @staticmethod
    def ago(seconds: float) -> str:
        t = datetime.datetime.now(datetime.timezone.utc) - datetime.timedelta(seconds=seconds)
        return t.isoformat(timespec="seconds")

    def assert_checked_just_now(self, acc: dict):
        self.assertNotEqual(acc["checked_at"], OLD, "这次检查的时间没记上")
        t = S._parse_time(acc["checked_at"])
        self.assertIsNotNone(t)
        self.assertLess(abs((datetime.datetime.now(datetime.timezone.utc) - t).total_seconds()), 3600)

    def write_config(self, **kv):
        os.makedirs(self.data_dir, mode=0o700, exist_ok=True)
        with open(S.config_path(), "w", encoding="utf-8") as f:
            json.dump(kv, f)

    def cfg(self, **over) -> dict:
        cfg, problems = S.load_config()
        self.assertEqual(problems, [])
        return dict(cfg, **over)

    def auto(self, **over) -> tuple[str, str]:
        """在本进程里跑一轮自动切换，返回（这一轮的那句话，这一轮打印到标准输出的东西）。"""
        out = io.StringIO()
        with contextlib.redirect_stdout(out):
            msg = S.auto_cycle(self.cfg(**over))
        return msg, out.getvalue()

    def assert_no_leftover_dirs(self):
        for prefix in ("kept-iso-", "iso-", "login-"):
            self.assertEqual(self.leftovers(prefix), [], f"数据目录里多出了 {prefix}*")

    def lock_path(self) -> str:
        return os.path.join(self.data_dir, ".lock")

    def try_pool_lock(self) -> bool:
        """另开一个文件描述符，不等、试着拿一次账号池的锁；拿到了返回 True（随即放开）。"""
        fd = os.open(self.lock_path(), os.O_RDWR | os.O_CREAT, 0o600)
        try:
            fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
            return True
        except BlockingIOError:
            return False
        finally:
            os.close(fd)

    @contextlib.contextmanager
    def holding_pool_lock(self):
        """像别的 agyswap 那样占着账号池的锁（本进程另一个文件描述符；flock 是按「打开的文件」算的，照样互斥）。"""
        os.makedirs(self.data_dir, mode=0o700, exist_ok=True)
        fd = os.open(self.lock_path(), os.O_RDWR | os.O_CREAT, 0o600)
        try:
            fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
            yield
        finally:
            os.close(fd)

    # ---- 给假 agy 外包一层小脚本
    def wrap_agy(self, body: str) -> str:
        """body 是插在「转交给假 agy」之前的 Python 代码，可以用 ARGS、TEST_HOME、os、sys、time、fcntl。
        之后 agyswap（本进程里的、起子进程的都算）调的 agy 就是这个脚本。"""
        path = os.path.join(self.home, "agy-wrapper.py")
        with open(path, "w", encoding="utf-8") as f:
            f.write(f"#!{sys.executable}\n"
                    "import fcntl, os, sys, time\n"
                    "ARGS = sys.argv[1:]\n"
                    f"FAKE = {FAKE!r}\n"
                    f"TEST_HOME = {self.home!r}\n"
                    f"{body}\n"
                    "os.execv(sys.executable, [sys.executable, FAKE, *ARGS])\n")
        os.chmod(path, 0o700)
        self.setenv("AGYSWAP_AGY", path)
        return path

    def raw_agy(self):
        """之后 agy 输出（两路都算）里的记号 RAW 会变成原始字节 0xFF 0xFE；别的原样，退出码照旧。"""
        self.wrap_agy(
            "import subprocess\n"
            "r = subprocess.run([sys.executable, FAKE, *ARGS], stdin=subprocess.DEVNULL, capture_output=True)\n"
            f"sys.stdout.buffer.write(r.stdout.replace({RAW.encode()!r}, b'\\xff\\xfe'))\n"
            "sys.stdout.buffer.flush()\n"
            f"sys.stderr.buffer.write(r.stderr.replace({RAW.encode()!r}, b'\\xff\\xfe'))\n"
            "sys.stderr.buffer.flush()\n"
            "sys.exit(r.returncode)\n")

    def block_first_usage(self, where: str) -> str:
        """让第一次 `agy usage --json`（where = "iso"：在临时目录里查别的号的；"home"：在现场查当前号的）
        停在半路，直到测试建出 release 文件。停下之前先建 entered 文件。返回放这两个文件的目录。"""
        hold = os.path.join(self.home, "hold")
        os.makedirs(hold)
        cond = "!=" if where == "iso" else "=="
        self.wrap_agy(
            f"HOLD = {hold!r}\n"
            f"if os.environ.get('HOME') {cond} TEST_HOME and ARGS[:2] == ['usage', '--json']:\n"
            "    try:\n"
            "        os.close(os.open(HOLD + '/entered', os.O_CREAT | os.O_EXCL | os.O_WRONLY))\n"
            "    except FileExistsError:\n"
            "        pass\n"
            "    else:\n"
            "        end = time.time() + 900\n"
            "        while not os.path.exists(HOLD + '/release') and time.time() < end:\n"
            "            time.sleep(0.05)\n")
        return hold

    def start(self, *args) -> subprocess.Popen:
        proc = subprocess.Popen([sys.executable, AGYSWAP, *args], env=self.env, stdin=subprocess.DEVNULL,
                                stdout=subprocess.PIPE, stderr=subprocess.PIPE, text=True)

        def reap():
            if proc.poll() is None:
                proc.kill()
            with contextlib.suppress(Exception):
                proc.communicate(timeout=60)
        self.addCleanup(reap)
        return proc

    def release(self, hold: str):
        open(os.path.join(hold, "release"), "w").close()

    def wait_entered(self, hold: str, proc: subprocess.Popen):
        """等到假 agy 被拦在半路。不掐时间：只要 agyswap 还活着就一直等（上限给得很宽，只为不让坏掉的用例挂死）。"""
        self.addCleanup(self.release, hold)  # 不管用例怎么结束，都别让被拦住的假 agy 一直等下去
        end = time.monotonic() + 600
        while not os.path.exists(os.path.join(hold, "entered")):
            if proc.poll() is not None:
                out, err = proc.communicate()
                self.fail(f"agyswap 没走到要拦的那次 agy 调用就结束了：rc={proc.returncode}\nstdout={out}\nstderr={err}")
            if time.monotonic() > end:
                self.fail("等了 10 分钟，agyswap 还没走到要拦的那次 agy 调用")
            time.sleep(0.05)


# ======================================================================== agy 的输出里夹着非 UTF-8 字节

class GarbledAgyOutputTest(ScBase):
    """PLAN 五：agy 的输出固定按 UTF-8 读，读不出来的字节换成替代符 —— 不让一个乱码字节把整轮自动切换作废。"""

    def setUp(self):
        super().setUp()
        self.seed3()  # #1 a、#2 b、#3 c（当前）
        self.set_quota(**{C: {"gemini-5h": 0.0}, B: {"gemini-weekly": 0.6}})
        self.raw_agy()

    def auto_once(self) -> subprocess.CompletedProcess:
        r = self.run_raw("auto", "--once")
        self.assertNotIn("意外错误", r.stdout + r.stderr)
        self.assertEqual(r.returncode, 0, f"stdout={r.stdout}\nstderr={r.stderr}")
        self.assertEqual(r.stderr, "")
        return r

    def assert_a_failed_plainly_and_b_is_in_use(self, a_files: dict, garbled: str):
        a = self.acct(0)
        self.assertEqual(a["last_kind"], "other", "乱码不是登录失效，也不是意外错误：就是一次普通的失败")
        self.assertIs(a["check_ok"], False)
        self.assertNotIn("broken", a)
        self.assert_checked_just_now(a)
        self.assertIn(garbled, a["last_error"], "读不出来的字节要换成替代符，别的字照常留着")
        self.assertEqual(a["files"], a_files, "没查成功的号，池里的登录文件不该动")
        self.assertEqual(self.live_email(), B, "前一个候选查坏了，要接着换到后面好的候选")
        self.assertTrue(self.acct(1)["check_ok"])
        self.assertTrue(self.pool().get("last_txn"), "换过去要记账（提交点）")
        self.assertFalse(self.journal_exists())
        self.assert_no_leftover_dirs()

    def test_the_fake_really_writes_raw_non_utf8_bytes(self):
        """先确认注入手段本身成立：假 agy 写出来的确实是原始的 0xFF 0xFE。"""
        self.set_behavior({"usage_stderr": "boom " + RAW + "\n", "status_stdout": "x" + RAW})
        r = subprocess.run([S.agy_bin(), "usage", "--json"], env=self.env, capture_output=True, timeout=300)
        self.assertEqual((r.returncode, r.stdout, r.stderr), (1, b"", b"boom \xff\xfe\n"))
        with self.assertRaises(UnicodeDecodeError):
            r.stderr.decode("utf-8")
        r = subprocess.run([S.agy_bin(), "login", "--status"], env=self.env, capture_output=True, timeout=300)
        self.assertEqual((r.returncode, r.stdout, r.stderr), (1, b"x\xff\xfe", b""))
        q = S._run_agy(USAGE)
        self.assertEqual(q.stderr, "boom " + REPL + "\n")

    def test_candidate_with_garbled_stderr_is_a_plain_failure_and_the_next_one_is_used(self):
        self.write_config(others_ttl=0, min_dwell=0)
        self.set_behavior({"per_email": {A: {"usage_stderr": "boom " + RAW + " tail\n"}}})
        self.backdate(0, 1)
        a_files = dict(self.acct(0)["files"])
        r = self.auto_once()
        self.assertIn(f"已切换到 #2 {B}", r.stdout)
        self.assert_a_failed_plainly_and_b_is_in_use(a_files, "boom " + REPL + " tail")
        self.assertEqual(self.iso_calls(), [USAGE, USAGE], "两个候选各查一次，不多不少")

    def test_candidate_with_garbled_stdout_and_exit_code_zero(self):
        """乱码在标准输出里、退出码还是 0：照样只是「这次没查成」。"""
        self.set_behavior({"per_email": {A: {"usage_stdout": '{"status": "SUCCESS", "note": "' + RAW,
                                             "usage_exit_code": 0}}})
        self.backdate(0, 1)
        a_files = dict(self.acct(0)["files"])
        msg, _ = self.auto(others_ttl=0, min_dwell=0)
        self.assertIn(f"已切换到 #2 {B}", msg)
        self.assert_a_failed_plainly_and_b_is_in_use(a_files, REPL)
        self.assertEqual(self.iso_calls(), [USAGE, USAGE])

    def test_garbled_noise_on_stderr_does_not_spoil_a_successful_query(self):
        """额度其实查到了（标准输出是合格的 JSON、退出码 0），只是标准错误里有一行带乱码的提示：这次查询照常算成功。"""
        self.set_behavior({"per_email": {A: {"usage_stdout": usage_json(gemini_weekly=0.9),
                                             "usage_stderr": "warning: " + RAW + "\n", "usage_exit_code": 0}}})
        self.backdate(0, 1)
        msg, _ = self.auto(others_ttl=0, min_dwell=0)
        a = self.acct(0)
        self.assertEqual(a["last_kind"], "ok")
        self.assertIs(a["check_ok"], True)
        self.assertEqual(self.weekly(0), 0.9)
        self.assertEqual(self.live_email(), A, "a 剩 90%，比 b 的 60% 多，该换到 a")
        self.assertIn(f"已切换到 #1 {A}", msg)
        self.assertFalse(self.journal_exists())
        self.assert_no_leftover_dirs()

    def test_target_with_garbled_usage_during_verification_is_rejected_and_the_next_one_is_tried(self):
        """乱码出在「切过去之后验证目标」的那次查询上：这个目标不行（撤回、记一次普通失败），接着试下一个候选。"""
        self.set_behavior({"per_email": {A: {"usage_stderr": "boom " + RAW + "\n"}}})

        def fresh_and_best(pool):  # 两个候选的缓存都是刚查的（这一轮不用再查），a 的缓存说它剩得最多
            for acc in pool["accounts"][:2]:
                acc["checked_at"] = self.ago(0)
            pool["accounts"][0]["usage"]["buckets"]["gemini-weekly"]["remaining"] = 0.95
        self.edit_pool(fresh_and_best)
        # 「缓存还新鲜」不靠掐时间：把两个时限都调到用不上（机器再忙，这一轮里也不会有候选被重查）
        with mock.patch.object(S, "RECHECK_AGE", 10 ** 9):
            msg, _ = self.auto(others_ttl=10 ** 6, min_dwell=0)
        self.assertEqual(self.iso_calls(), [], "这个摆法下候选不用在临时目录里查")
        self.assertEqual(self.home_calls().count(STATUS), 2, "两个目标都放进现场验证过（a 先、b 后）")
        self.assertIn(f"已切换到 #2 {B}", msg)
        self.assertEqual(self.live_email(), B)
        a = self.acct(0)
        self.assertEqual(a["last_kind"], "other")
        self.assertIs(a["check_ok"], False)
        self.assertNotIn("broken", a)
        self.assertEqual(self.pooled(0)["token"]["refresh_token"], "rt-" + A, "被拒的目标，池里的登录还在")
        self.assertTrue(self.pool().get("last_txn"))
        self.assertFalse(self.journal_exists())
        self.assert_no_leftover_dirs()

    def test_current_account_with_garbled_usage_output_this_round_does_nothing(self):
        self.write_config(others_ttl=0, min_dwell=0)
        self.set_behavior({"per_email": {C: {"usage_stdout": RAW, "usage_stderr": "boom " + RAW + "\n"}}})
        live = dict(self.live_files())
        others = self.pool()["accounts"][:2]
        r = self.auto_once()
        self.assertIn("不动", r.stdout)
        self.assertNotIn("已切换", r.stdout)
        self.assertEqual(self.live_files(), live, "当前号没查成：现场一个字节都不该动")
        self.assertEqual(self.home_calls(), [USAGE])
        self.assertEqual(self.iso_calls(), [], "当前号没查成就不该去查别的号")
        c = self.acct(2)
        self.assertEqual(c["last_kind"], "other")
        self.assertIs(c["check_ok"], False)
        self.assertNotIn("broken", c)
        self.assertIn(REPL, c["last_error"])
        self.assertEqual(self.pool()["accounts"][:2], others)
        self.assertNotIn("last_txn", self.pool())
        self.assertFalse(self.journal_exists())
        self.assert_no_leftover_dirs()

    def test_list_and_save_report_a_plain_failure_for_garbled_usage_output(self):
        self.set_behavior({"usage_stderr": "boom " + RAW + "\n"})  # 谁查都一样：当前号、别的号
        live = dict(self.live_files())
        files = [dict(a["files"]) for a in self.pool()["accounts"]]
        self.backdate(0, 1, 2)
        rc, out, err = self.call("list", "-r")
        self.assertEqual((rc, err), (0, ""))
        self.assertIn("boom " + REPL, out)
        for i in range(3):
            with self.subTest(i=i):
                acc = self.acct(i)
                self.assertEqual(acc["last_kind"], "other")
                self.assertIs(acc["check_ok"], False)
                self.assertNotIn("broken", acc)
                self.assert_checked_just_now(acc)
                self.assertEqual(acc["files"], files[i])
        self.assertEqual(self.home_calls(), [USAGE])
        self.assertEqual(self.iso_calls(), [USAGE, USAGE])
        rc, out, err = self.call("save")
        self.assertEqual(rc, 1)
        self.assertNotIn("意外错误", err)
        self.assertIn("没存", err)
        self.assertIn("boom " + REPL, err)
        self.assertEqual(self.live_files(), live)
        self.assert_no_leftover_dirs()

    def test_status_shows_a_signed_in_login_despite_garbled_noise(self):
        self.set_behavior({"status_stdout": f"Signed in as {C} (Google OAuth).\n",
                           "status_stderr": "note " + RAW + "\n", "status_exit_code": 0})
        r = self.run_raw("status")
        self.assertNotIn("意外错误", r.stdout + r.stderr)
        self.assertEqual(r.returncode, 0, r.stderr)
        self.assertIn(f"Signed in as {C}", r.stdout)
        self.assertIn("note " + REPL, r.stdout)
        self.assertEqual(self.home_calls(), [STATUS])

    def test_status_with_nothing_but_garbage_from_agy_still_finishes(self):
        self.set_behavior({"status_stdout": RAW, "status_stderr": "x" + RAW + "\n"})
        r = self.run_raw("status")
        self.assertNotIn("意外错误", r.stdout + r.stderr)
        self.assertEqual(r.returncode, 1, "agy 没说清登录着没有，status 的退出码是 1（不是崩了）")
        self.assertEqual(r.stderr, "")
        self.assertIn("x" + REPL, r.stdout)
        self.assertIn(self.pool_path, r.stdout, "后面该说的照常说完")

    def test_use_goes_through_when_login_status_has_garbled_noise(self):
        self.set_behavior({"per_email": {A: {"status_stdout": f"Signed in as {A} (Google OAuth).\n",
                                             "status_stderr": "note " + RAW + "\n", "status_exit_code": 0}}})
        rc, out, err = self.call("use", "1")
        self.assertEqual((rc, err), (0, ""))
        self.assertIn(f"已切换到 #1 {A}", out)
        self.assertEqual(self.live_email(), A)
        self.assertTrue(self.pool().get("last_txn"))
        self.assertFalse(self.journal_exists())

    def test_use_with_unreadable_login_status_is_rejected_recorded_and_undone(self):
        """切过去之后 login --status 只吐出乱码：没法确认 → 这个目标不行，撤回到切换前逐字节一样，结果照常记进池。"""
        self.set_behavior({"refresh_on_usage": False,
                           "per_email": {A: {"status_stdout": RAW, "status_stderr": "x" + RAW + "\n"}}})
        self.backdate(0)
        before = dict(self.live_files())
        rc, out, err = self.call("use", "1")
        self.assertEqual(rc, 1)
        self.assertNotIn("意外错误", err)
        self.assertNotIn("已切换", out + err)
        self.assertEqual(self.live_files(), before)
        self.assertFalse(self.journal_exists())
        a = self.acct(0)
        self.assertEqual(a["last_kind"], "other")
        self.assertIs(a["check_ok"], False)
        self.assertNotIn("broken", a)
        self.assert_checked_just_now(a)
        self.assertNotIn("last_txn", self.pool())
        self.assertNotIn("last_switch_at", self.pool())
        self.assertIn(STATUS, self.home_calls(), "注入的那次 login --status 确实发生过")


class AgyOutputLocaleTest(ScBase):
    """PLAN 五：agy 的输出「固定」按 UTF-8 读 —— 不看运行环境的语言设置。"""

    def test_utf8_output_is_read_correctly_under_an_ascii_locale(self):
        self.seed2()
        # 只给起的子进程用，本进程照旧。PYTHONIOENCODING 只管「自己往外写」用什么编码（让 agyswap 和假 agy 在 ASCII 环境里
        # 也能把中文写出来），不管 agyswap 怎么读 agy 的输出 —— 那正是要测的。
        for k, v in (("LC_ALL", "C"), ("LANG", "C"), ("PYTHONUTF8", "0"), ("PYTHONCOERCECLOCALE", "0"),
                     ("PYTHONIOENCODING", "utf-8")):
            self.env[k] = v
        probe = subprocess.run([sys.executable, "-c", "import locale; print(locale.getencoding())"],
                               env=self.env, capture_output=True, text=True, timeout=300)
        enc = probe.stdout.strip().lower().replace("-", "").replace("_", "")
        if enc in ("utf8", ""):
            self.skipTest(f"这台机器摆不出非 UTF-8 的语言环境（得到 {probe.stdout!r}）")
        self.set_behavior({"usage_stderr": "网络不通：连接超时\n"})
        r = self.run_raw("list")
        self.assertNotIn("意外错误", r.stdout + r.stderr)
        self.assertEqual(r.returncode, 0, r.stderr)
        self.assertIn("网络不通：连接超时", r.stdout, "agy 用 UTF-8 说的话要原样读出来")
        b = self.acct(1)
        self.assertEqual(b["last_kind"], "other")
        self.assertIn("网络不通：连接超时", b["last_error"])
        self.assertNotIn("\ufffd", b["last_error"])


# ======================================================================== 暂停：pause 返回时正在跑的那一轮

class PauseMidCycleTest(ScBase):
    """PLAN 三 pause：pause 返回时正在跑的那一轮 —— 已经发出去的那一次查询做完、结果照常进池；
    之后每查一个号之前都再看一眼暂停，看到就结束这一轮；不会切换。"""

    def setUp(self):
        super().setUp()
        self.seed3()  # #1 a、#2 b、#3 c（当前，额度见底）
        self.set_quota(**{C: {"gemini-5h": 0.0}, A: {"gemini-weekly": 0.6}, B: {"gemini-weekly": 0.9}})
        self.fired = []

    def pause_when(self, when):
        """在选中的查询启动子进程后、等待前（during），或查询返回后（after）执行 pause。"""
        real_query = S.query_usage
        real_communicate = subprocess.Popen.communicate

        def pause(h):
            self.fired.append(h)
            self.assertEqual(self.call("pause")[0], 0)

        def wrapped(h=None):
            how = when(h) if not self.fired else None
            if how == "during":
                def communicate(proc, *args, **kwargs):
                    if proc.args == [FAKE, *USAGE] and not self.fired:
                        # Popen 已返回；先用非阻塞锁验证启动关口已放开，避免回归时卡死在 pause。
                        fd = os.open(S.gate_path(), os.O_RDWR)
                        try:
                            fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
                        finally:
                            os.close(fd)
                        pause(h)
                    return real_communicate(proc, *args, **kwargs)

                with mock.patch.object(subprocess.Popen, "communicate", communicate):
                    return real_query(h)
            out = real_query(h)
            if how == "after":
                pause(h)
            return out
        return mock.patch.object(S, "query_usage", wrapped)

    def assert_paused_and_nothing_switched(self, msg: str):
        self.assertEqual(len(self.fired), 1, "注入的 pause 应该正好发生一次")
        self.assertTrue(os.path.exists(S.pause_path()))
        self.assertIsNotNone(S.paused_until())
        self.assertIn("已暂停", msg)
        self.assertNotIn("已切换", msg)
        self.assertEqual(self.live_email(), C)
        self.assertTrue(S.same_login(self.live_files(), self.acct(2)["files"]))
        self.assertFalse(self.journal_exists())
        self.assertNotIn("last_txn", self.pool())
        self.assertNotIn("last_switch_at", self.pool())
        self.assert_no_leftover_dirs()

    def test_pause_during_a_candidate_query_no_new_agy_calls_for_the_others(self):
        self.backdate(0, 1)
        with self.pause_when(lambda h: "during" if h is not None else None):
            msg, _ = self.auto(others_ttl=0, min_dwell=0)
        self.assert_paused_and_nothing_switched(msg)
        self.assertEqual(self.home_calls(), [USAGE], "现场只有开头查当前号的那一次")
        self.assertEqual(self.iso_calls(), [USAGE], "pause 返回之后不该再去查第二个候选")
        a = self.acct(0)  # 已经在飞的那一次：结果照常进池
        self.assertIs(a["check_ok"], True)
        self.assertEqual(a["last_kind"], "ok")
        self.assertEqual(self.weekly(0), 0.6)
        self.assert_checked_just_now(a)
        self.assertEqual(self.acct(1)["checked_at"], OLD, "b 没被查，记录不该动")
        self.assertEqual(self.weekly(1), 0.75)

    def test_pause_during_the_current_accounts_query_no_candidate_is_queried(self):
        self.backdate(0, 1)
        with self.pause_when(lambda h: "during" if h is None else None):
            msg, _ = self.auto(others_ttl=0, min_dwell=0)
        self.assert_paused_and_nothing_switched(msg)
        self.assertEqual(self.home_calls(), [USAGE])
        self.assertEqual(self.iso_calls(), [], "pause 返回之后一个候选都不该再查")
        c = self.acct(2)  # 当前号那一次已经在飞：结果照常进池
        self.assertIs(c["check_ok"], True)
        self.assertEqual(c["usage"]["buckets"]["gemini-5h"]["remaining"], 0)
        self.assertEqual([self.acct(i)["checked_at"] for i in (0, 1)], [OLD, OLD])

    def stale_but_cached(self):
        """两个候选都是两分钟前查成功的：缓存期内不用重查（用例里把缓存期给得很长，不靠掐时间），
        但超过了「动手前当场再查」的时限。"""
        self.at = self.ago(S.RECHECK_AGE + 60)
        self.backdate(0, 1, at=self.at)

    def test_control_without_pause_the_candidate_is_rechecked_on_the_spot(self):
        """对照：同样的摆法、没有暂停时，确实会当场重查再换过去（否则下面那条什么都没测到）。"""
        self.stale_but_cached()
        msg, _ = self.auto(others_ttl=10 ** 6, min_dwell=0)
        self.assertIn(f"已切换到 #2 {B}", msg)
        self.assertEqual(self.iso_calls(), [USAGE])
        self.assertEqual(self.live_email(), B)

    def test_pause_before_the_on_the_spot_recheck_skips_the_recheck(self):
        self.stale_but_cached()
        with self.pause_when(lambda h: "after" if h is None else None):
            msg, _ = self.auto(others_ttl=10 ** 6, min_dwell=0)
        self.assert_paused_and_nothing_switched(msg)
        self.assertIn("不换", msg)
        self.assertEqual(self.iso_calls(), [], "已经暂停了，不该再做当场重查")
        self.assertEqual(self.home_calls(), [USAGE])
        self.assertEqual([self.acct(i)["checked_at"] for i in (0, 1)], [self.at, self.at])

    def test_pause_during_the_on_the_spot_recheck_result_is_kept_and_nothing_else_runs(self):
        self.stale_but_cached()
        with self.pause_when(lambda h: "during" if h is not None else None):
            msg, _ = self.auto(others_ttl=10 ** 6, min_dwell=0)
        self.assert_paused_and_nothing_switched(msg)
        self.assertEqual(self.iso_calls(), [USAGE], "只有已经在飞的那一次当场重查")
        self.assertEqual(self.home_calls(), [USAGE], "不该再去复查原号")
        b = self.acct(1)  # 剩得最多的 b 被挑中、当场重查：结果照常进池
        self.assertEqual(self.weekly(1), 0.9)
        self.assert_checked_just_now(b)
        self.assertNotEqual(b["checked_at"], self.at)
        self.assertEqual(self.acct(0)["checked_at"], self.at)

    def test_pause_during_the_last_candidate_query_no_recheck_of_the_current_account(self):
        self.backdate(0, 1)
        seen = []

        def second_isolated(h):
            if h is None:
                return None
            seen.append(h)
            return "during" if len(seen) == 2 else None
        with self.pause_when(second_isolated):
            msg, _ = self.auto(others_ttl=0, min_dwell=0)
        self.assert_paused_and_nothing_switched(msg)
        self.assertEqual(self.iso_calls(), [USAGE, USAGE])
        self.assertEqual(self.home_calls(), [USAGE], "暂停之后不该再发起「换号前复查原号」那一次")
        self.assertEqual(self.weekly(1), 0.9)

    def test_real_processes_pause_returns_while_a_candidate_query_is_in_flight(self):
        """真起进程的版本：自动切换那一轮查第一个候选时被拦在 agy 里，另一个进程的 `agyswap pause` 这时跑完返回。"""
        hold = self.block_first_usage("iso")
        self.write_config(others_ttl=0, min_dwell=0)
        self.backdate(0, 1)
        proc = self.start("auto", "--once")
        self.wait_entered(hold, proc)
        r = self.run_raw("pause")
        self.assertEqual(r.returncode, 0, r.stderr)
        self.assertIsNone(proc.poll(), "pause 返回时那一轮应该还卡在查第一个候选上")
        self.release(hold)
        out, err = proc.communicate(timeout=900)
        self.assertEqual((proc.returncode, err), (0, ""), out)
        self.assertIn("已暂停", out)
        self.assertNotIn("已切换", out)
        self.assertEqual(self.iso_calls(), [USAGE], "pause 返回之后不该再去查第二个候选")
        self.assertEqual(self.home_calls(), [USAGE])
        a = self.acct(0)
        self.assertIs(a["check_ok"], True)
        self.assertEqual(self.weekly(0), 0.6)
        self.assert_checked_just_now(a)
        self.assertEqual(self.acct(1)["checked_at"], OLD)
        self.assertEqual(self.live_email(), C)
        self.assertFalse(self.journal_exists())
        self.assertNotIn("last_txn", self.pool())
        self.assert_no_leftover_dirs()


# ======================================================================== 这一轮攒下的话不丢

class NotesNotLostTest(ScBase):
    """PLAN 八：自动切换出事时先把这一轮攒下的话说出来（SwapError 带在消息里，其余打印后原样抛）。
    摆法：上一次切换（c → b）进程被杀在「目标已放好、还没提交」；这一轮开头会把它撤回并说一句「…不算数…」。"""

    def setUp(self):
        super().setUp()
        self.seed3()
        self.set_behavior({"refresh_on_usage": False})
        self.set_quota(**{C: {"gemini-5h": 0.0}})
        self.backdate(0, 1)
        self.before = dict(self.live_files())
        self.target = dict(self.acct(1)["files"])
        self.put_crashed_switch()

    def put_crashed_switch(self):
        self.make_journal(self.before, B, self.target)
        S.apply_exact(self.home, self.target)
        self.assertEqual(self.live_email(), B)
        self.assertTrue(self.journal_exists())

    def assert_last_switch_was_undone(self):
        self.assertFalse(self.journal_exists(), "上次没提交的切换应该已经撤回、记录清掉")
        self.assertEqual(self.live_files(), self.before, "撤回之后现场和切换前逐字节一样")
        self.assertNotIn("last_txn", self.pool())

    def assert_note(self, text: str):
        self.assertIn("不算数", text)
        self.assertIn(f"上次切换到 {B}", text)

    def run_cycle(self):
        out = io.StringIO()
        with contextlib.redirect_stdout(out):
            try:
                return S.auto_cycle(self.cfg(others_ttl=0, min_dwell=0)), None, out.getvalue()
            except BaseException as e:  # noqa: BLE001 —— 用例自己看是什么
                return None, e, out.getvalue()

    def test_control_the_note_is_part_of_a_normal_result(self):
        """对照：这一轮没出事时，那句话就在返回的那句里（证明摆法确实会攒下这句话）。"""
        msg, exc, printed = self.run_cycle()
        self.assertIsNone(exc)
        self.assert_note(msg)
        self.assertIn("已切换到", msg)
        self.assertEqual(printed, "")

    def test_unrecovered_from_the_switch_carries_the_earlier_note(self):
        with mock.patch.object(S, "do_switch", side_effect=S.Unrecovered("卡住了-XYZ")) as sw:
            msg, exc, _printed = self.run_cycle()
        self.assertEqual(sw.call_count, 1, "注入的那次切换确实走到了")
        self.assertIsNone(msg)
        self.assertIsInstance(exc, S.SwapError)
        self.assertIn("卡住了-XYZ", str(exc))
        self.assert_note(str(exc))
        self.assert_last_switch_was_undone()

    def test_a_really_stuck_switch_later_in_the_cycle_still_carries_the_earlier_note(self):
        """不用假的异常：这一轮真的去切 b，验证时别的程序把令牌文件写成了认不出的东西 → 撤不了，Unrecovered。"""
        real, hit = S.login_status, []

        def then_someone_scribbles(h=None):
            out = real(h)
            if h is None and not hit:
                hit.append(self.live_email())
                self.put(LEGACY, "{not a login")
            return out

        with mock.patch.object(S, "login_status", then_someone_scribbles):
            msg, exc, _printed = self.run_cycle()
        self.assertEqual(hit, [B], "注入发生在「b 已经放进去、正在验证」的时候")
        self.assertIsNone(msg)
        self.assertIsInstance(exc, S.SwapError)
        self.assertIn("agyswap recover", str(exc), "没了结的切换要交给人用 recover 处理")
        self.assert_note(str(exc))
        self.assertTrue(self.journal_exists(), "这一次没了结，切换记录留着")
        self.assertEqual(self.read(LEGACY), "{not a login", "别的程序写的东西不能被覆盖")
        self.assertNotIn("last_txn", self.pool())

    def test_failing_to_save_the_pool_carries_the_earlier_note(self):
        with mock.patch.object(S, "save_pool", side_effect=S.SwapError("存不进去-XYZ")) as sp:
            msg, exc, _printed = self.run_cycle()
        self.assertGreaterEqual(sp.call_count, 1)
        self.assertIsNone(msg)
        self.assertIsInstance(exc, S.SwapError)
        self.assertIn("存不进去-XYZ", str(exc))
        self.assert_note(str(exc))
        self.assert_last_switch_was_undone()

    def test_auto_once_reports_both_on_stderr_with_exit_code_1(self):
        old = signal.getsignal(signal.SIGTERM)
        self.addCleanup(signal.signal, signal.SIGTERM, old)  # cmd_auto 会换掉 SIGTERM 的处理
        with mock.patch.object(S, "do_switch", side_effect=S.Unrecovered("卡住了-XYZ")):
            rc, out, err = self.call("auto", "--once")
        self.assertEqual(rc, 1)
        self.assertIn("卡住了-XYZ", err)
        self.assert_note(err)
        self.assert_last_switch_was_undone()

    def test_resident_loop_logs_both(self):
        """常驻的自动切换：这一轮「没法继续」的那行日志里也要带着前面那句。"""
        old = signal.getsignal(signal.SIGTERM)
        self.addCleanup(signal.signal, signal.SIGTERM, old)
        real_sleep = time.sleep

        def sleep(sec):  # 只打断「等下一轮」那一下（至少 60 秒）；别处零点几秒的等待照常
            if sec >= 60:
                raise _StopLoop
            real_sleep(sec)

        with mock.patch.object(S, "do_switch", side_effect=S.Unrecovered("卡住了-XYZ")), \
                mock.patch.object(S.time, "sleep", sleep):
            out = io.StringIO()
            with contextlib.redirect_stdout(out), self.assertRaises(_StopLoop):
                S.main(["auto"])
        line = [ln for ln in out.getvalue().splitlines() if "卡住了-XYZ" in ln]
        self.assertEqual(len(line), 1, out.getvalue())
        self.assert_note(line[0])
        self.assert_last_switch_was_undone()

    def test_nothing_is_added_when_there_was_nothing_to_say(self):
        """对照：这一轮什么话都没攒下时，后面的错原样抛，不多一个字、也不多打印一行。"""
        S.apply_exact(self.home, self.before)
        os.unlink(S.journal_path())
        with mock.patch.object(S, "do_switch", side_effect=S.Unrecovered("卡住了-XYZ")):
            msg, exc, printed = self.run_cycle()
        self.assertIsInstance(exc, S.Unrecovered)
        self.assertEqual(str(exc), "卡住了-XYZ")
        self.assertEqual(printed, "")
        stop = KeyboardInterrupt()
        with mock.patch.object(S, "do_switch", side_effect=stop):
            msg, exc, printed = self.run_cycle()
        self.assertIs(exc, stop)
        self.assertEqual(printed, "")

    def interrupted(self, target: str, raised: BaseException):
        with mock.patch.object(S, target, side_effect=raised) as m:
            msg, exc, printed = self.run_cycle()
        self.assertEqual(m.call_count, 1, "注入的打断确实发生了")
        self.assertIsNone(msg)
        self.assertIs(exc, raised, "被打断 / 意外错误要原样继续抛，不换成别的异常")
        self.assert_note(printed)
        self.assert_last_switch_was_undone()

    def test_keyboard_interrupt_later_prints_the_note_and_stays_keyboard_interrupt(self):
        self.interrupted("query_usage", KeyboardInterrupt())

    def test_system_exit_later_prints_the_note_and_stays_system_exit(self):
        e = SystemExit(0)
        self.interrupted("do_switch", e)
        self.assertEqual(e.code, 0)

    def test_unexpected_error_later_prints_the_note_and_is_raised_unchanged(self):
        self.interrupted("query_account", RuntimeError("boom-XYZ"))

    def test_real_sigterm_during_the_cycle_still_prints_the_note(self):
        """真起进程的版本：这一轮查当前号时被拦在 agy 里，这时收到 SIGTERM（systemctl stop）。"""
        hold = self.block_first_usage("home")
        self.write_config(others_ttl=0, min_dwell=0)
        proc = self.start("auto", "--once")
        self.wait_entered(hold, proc)
        self.assertFalse(self.journal_exists(), "被拦住之前，上次的切换应该已经撤回了")
        proc.send_signal(signal.SIGTERM)
        out, err = proc.communicate(timeout=900)
        self.assertEqual(proc.returncode, 0, f"被 SIGTERM 停掉是正常退出：stdout={out}\nstderr={err}")
        self.assert_note(out)
        self.assertNotIn("意外错误", out + err)
        self.assert_last_switch_was_undone()
        self.assertEqual(self.iso_calls(), [])


# ======================================================================== 真 agy 1.5.31 的原文

class RealAgyWordingTest(ScBase):
    """PLAN 六「在真 agy 上核实过的」：登录失效 / 没登录时真 agy 说的那几句，都要被认成登录失效（或没登录）。"""

    def setUp(self):
        super().setUp()
        self.seed2()  # #1 a、#2 b（当前）
        self.set_behavior({"real_auth_wording": True})

    def home_with(self, name: str, access: str | None) -> str:
        """另一个目录，里面放着一份 access_token 以 access 开头的登录（None = 没有登录文件）。"""
        d = os.path.join(self.home, name)
        os.makedirs(d)
        if access is not None:
            S.apply_exact(d, {LEGACY: json.dumps(cred(C, access=access))})
        return d

    # ---- 单元级
    def test_classify_error_on_the_four_real_sentences(self):
        for s in (REAL_USAGE_EXPIRED, REAL_USAGE_REVOKED, REAL_STATUS_EXPIRED, REAL_STATUS_NONE):
            with self.subTest(s=s):
                self.assertEqual(S.classify_error(s), "auth")
                self.assertEqual(S.classify_error("\n" + s + "\n"), "auth", "标准输出为空、文字在标准错误里的拼法")
        # 对照：不是什么都算登录失效
        self.assertEqual(S.classify_error("dial tcp 127.0.0.1:40123: i/o timeout"), "other")
        self.assertEqual(S.classify_error("Error: not signed in to GitHub; run 'gh auth login' to sign in"), "other")
        self.assertEqual(S.classify_error(""), "other")

    def test_the_fake_says_exactly_these_sentences_and_touches_nothing(self):
        """先确认注入成立：打开 real_auth_wording 后假 agy 说的就是上面那四句（标准输出为空、退出码 1、不改登录文件）。"""
        none, bad, rev = self.home_with("h-none", None), self.home_with("h-bad", "BAD"), self.home_with("h-rev", "REVOKED")
        for h, args, text in ((none, USAGE, REAL_USAGE_EXPIRED), (bad, USAGE, REAL_USAGE_EXPIRED),
                              (rev, USAGE, REAL_USAGE_REVOKED), (none, STATUS, REAL_STATUS_NONE),
                              (bad, STATUS, REAL_STATUS_EXPIRED)):
            with self.subTest(h=os.path.basename(h), args=args):
                files = dict(S.snapshot(h).files)
                r = S._run_agy(args, h)
                self.assertEqual((r.returncode, r.stdout, r.stderr), (1, "", text + "\n"))
                self.assertEqual(S.snapshot(h).files, files)

    def test_login_status_reads_both_real_sentences_as_signed_out(self):
        self.assertEqual(S.login_status(self.home_with("h-none", None)), ("out", None, REAL_STATUS_NONE))
        self.assertEqual(S.login_status(self.home_with("h-bad", "BAD")), ("out", None, REAL_STATUS_EXPIRED))

    def test_login_status_needs_nonzero_exit_for_direct_signed_out_text(self):
        """PLAN 五：非零退出码才接受直接未登录文案。"""
        bad = self.home_with("h-bad", "BAD")
        for code, kind in ((2, "out"), (0, "error"), (137, "out")):
            with self.subTest(code=code):
                self.set_behavior({"real_auth_wording": True, "status_exit_code": code})
                st, email, _out = S.login_status(bad)
                self.assertEqual((st, email), (kind, None))

    def test_query_usage_reads_the_real_sentences_as_auth(self):
        for name, access, text in (("h-none", None, REAL_USAGE_EXPIRED), ("h-bad", "BAD", REAL_USAGE_EXPIRED),
                                   ("h-rev", "REVOKED", REAL_USAGE_REVOKED)):
            with self.subTest(name=name):
                q = S.query_usage(self.home_with(name, access))
                self.assertEqual((q.usage, q.kind), (None, "auth"))
                self.assertIn(text, q.err)

    # ---- 当前号登录失效 → 自动切换换走
    def current_invalid(self, access: str, said: str):
        self.set_quota(**{A: {"gemini-weekly": 0.8}})
        self.set_live(cred(B, access=access))  # 还是池里那一次登录（刷新令牌没变），只是失效了
        pooled_b = dict(self.acct(1)["files"])
        self.backdate(0, 1)
        self.clear_calls()
        msg, _ = self.auto(others_ttl=0, min_dwell=0)
        self.assertIn("登录失效", msg)
        self.assertIn(f"已切换到 #1 {A}", msg)
        self.assertEqual(self.live_email(), A, "当前号登录失效，要换到好的候选")
        b = self.acct(1)
        self.assertIs(b.get("broken"), True)
        self.assertEqual(b["last_kind"], "auth")
        self.assertIs(b["check_ok"], False)
        self.assertIn(said[:150], b["last_error"], "池里记的就是真 agy 的原话（证明走的是 real_auth_wording）")
        self.assertEqual(b["files"], pooled_b, "失效的现场不该收进池")
        a = self.acct(0)
        self.assertIs(a["check_ok"], True)
        self.assertEqual(self.weekly(0), 0.8)
        self.assertTrue(self.pool().get("last_txn"))
        self.assertFalse(self.journal_exists())
        self.assert_no_leftover_dirs()

    def test_auto_switches_away_when_the_current_login_has_expired(self):
        self.current_invalid("BAD", REAL_USAGE_EXPIRED)

    def test_auto_switches_away_when_the_current_login_was_revoked(self):
        self.current_invalid("REVOKED", REAL_USAGE_REVOKED)

    # ---- 失效的候选
    def candidate_invalid(self, access: str, said: str):
        self.set_pooled(0, cred(A, access=access))
        self.set_quota(**{B: {"gemini-5h": 0.0}})
        self.backdate(0)
        cfg = dict(others_ttl=0, retry_failed=0, min_dwell=0)
        for n in range(3):
            msg, _ = self.auto(**cfg)
            self.assertNotIn("已切换", msg, f"第 {n + 1} 轮")
            self.assertEqual(self.live_email(), B)
        a = self.acct(0)
        self.assertIs(a.get("broken"), True)
        self.assertEqual(a["last_kind"], "auth")
        self.assertIs(a["check_ok"], False)
        self.assertIn(said[:150], a["last_error"])
        self.assertEqual(self.iso_calls(), [USAGE], "已知登录失效的号按 broken_retry 等着，不该每轮都查（三轮只查一次）")
        self.assertFalse(self.journal_exists())
        self.assert_no_leftover_dirs()
        # 过了 broken_retry 才再试一次
        self.backdate(0, at=self.ago(S.CONFIG_DEFAULTS["broken_retry"] + 60))
        self.auto(**cfg)
        self.assertEqual(self.iso_calls(), [USAGE, USAGE])
        self.assertIs(self.acct(0).get("broken"), True)

    def test_expired_candidate_is_marked_broken_and_not_requeried_every_cycle(self):
        self.candidate_invalid("BAD", REAL_USAGE_EXPIRED)

    def test_revoked_candidate_is_marked_broken_and_not_requeried_every_cycle(self):
        self.candidate_invalid("REVOKED", REAL_USAGE_REVOKED)

    # ---- use 一个失效的号
    def use_invalid(self, access: str):
        self.set_behavior({"real_auth_wording": True, "refresh_on_usage": False})
        self.set_pooled(0, cred(A, access=access))
        self.backdate(0)
        before = dict(self.live_files())
        rc, out, err = self.call("use", "1")
        self.assertEqual(rc, 1)
        self.assertNotIn("已切换", out + err)
        self.assertEqual(self.live_files(), before, "目标登录失效：要撤回到切换前，逐字节一样")
        self.assertFalse(self.journal_exists())
        a = self.acct(0)
        self.assertIs(a.get("broken"), True, "目标要标成登录失效")
        self.assertEqual(a["last_kind"], "auth")
        self.assertIs(a["check_ok"], False)
        self.assert_checked_just_now(a)
        self.assertIn("agyswap add", err, "要提示重新 add 这个号")
        self.assertNotIn("last_txn", self.pool())
        self.assertNotIn("last_switch_at", self.pool())
        return err

    def test_use_an_expired_account_is_undone_marked_broken_and_suggests_add(self):
        err = self.use_invalid("BAD")
        self.assertIn("expired or revoked", err, "agy 的原话要让人看到")
        self.assertEqual(self.home_calls(), [USAGE, STATUS], "login --status 说了没登录就不用再查额度")

    def test_use_a_revoked_account_is_undone_marked_broken_and_suggests_add(self):
        err = self.use_invalid("REVOKED")
        self.assertIn("invalid_grant", err)
        self.assertEqual(self.home_calls(), [USAGE, STATUS, USAGE])

    # ---- save 现场失效的登录
    def test_save_refuses_an_invalid_login_that_is_not_in_the_pool(self):
        for access, said in (("BAD", REAL_USAGE_EXPIRED), ("REVOKED", REAL_USAGE_REVOKED)):
            with self.subTest(access=access):
                self.set_live(cred(C, access=access))
                live, pool_bytes = dict(self.live_files()), self.pool_bytes()
                rc, out, err = self.call("save")
                self.assertEqual(rc, 1)
                self.assertIn("失效", err)
                self.assertIn("没存", err)
                self.assertIn(said[:60], err)
                self.assertEqual(self.pool_bytes(), pool_bytes, "失效的登录不入池，账号池一个字节都不变")
                self.assertEqual(self.live_files(), live)
                self.assertNotIn("已加入", out)

    def test_save_marks_a_pooled_login_invalid_without_overwriting_it(self):
        pooled = dict(self.acct(1)["files"])
        self.set_live(cred(B, access="BAD"))  # 池里那一次登录，现在失效了
        live = dict(self.live_files())
        self.backdate(1)
        rc, _out, err = self.call("save")
        self.assertEqual(rc, 1)
        self.assertIn("失效", err)
        self.assertIn("没存", err)
        b = self.acct(1)
        self.assertIs(b.get("broken"), True)
        self.assertEqual(b["last_kind"], "auth")
        self.assert_checked_just_now(b)
        self.assertEqual(b["files"], pooled, "失效的现场不该盖掉池里那份")
        self.assertEqual(self.live_files(), live)
        self.assertEqual(self.emails(), [A, B])

    # ---- add --from 一个失效登录的目录
    def add_from_invalid(self, access: str, iso_calls: list):
        src = self.home_with("elsewhere", access)
        src_files, pool_bytes, live = dict(S.snapshot(src).files), self.pool_bytes(), dict(self.live_files())
        self.clear_calls()
        rc, out, err = self.call("add", "--from", src)
        self.assertEqual(rc, 1)
        self.assertNotIn("意外错误", err)
        self.assertNotIn("已加入", out + err)
        self.assertNotIn("已更新", out + err)
        self.assertEqual(self.emails(), [A, B])
        self.assertEqual(self.pool_bytes(), pool_bytes, "失效的登录不入池")
        self.assertEqual(S.snapshot(src).files, src_files, "来源目录不该被改动")
        self.assertEqual(self.live_files(), live)
        self.assertEqual(self.home_calls(), [], "导入不该在现场调 agy")
        self.assertEqual(self.iso_calls(), iso_calls)
        self.assert_no_leftover_dirs()
        return err

    def test_add_from_a_directory_with_an_expired_login_adds_nothing(self):
        err = self.add_from_invalid("BAD", [STATUS])
        self.assertIn("expired or revoked", err)

    def test_add_from_a_directory_with_a_revoked_login_adds_nothing(self):
        err = self.add_from_invalid("REVOKED", [STATUS, USAGE])
        self.assertIn("invalid_grant", err, "agy 的原话要让人看到")

    # ---- status
    def test_status_when_not_signed_in_shows_agys_words_and_exits_zero(self):
        os.unlink(self.path(LEGACY))
        rc, out, err = self.call("status")
        self.assertEqual((rc, err), (0, ""))
        self.assertIn("没登录", out)
        self.assertIn(REAL_STATUS_NONE, out)

    def test_status_with_an_expired_login_exits_one_and_shows_agys_words(self):
        self.set_live(cred(B, access="BAD"))
        rc, out, _err = self.call("status")
        self.assertEqual(rc, 1)
        self.assertIn(REAL_STATUS_EXPIRED, out)


# ======================================================================== status：问 agy 的那一下拿着账号池的锁

class StatusPoolLockTest(ScBase):
    """PLAN 三 status：问 agy login --status 的那一下拿着账号池的锁；等 5 秒拿不到就不问，照实说。"""

    def setUp(self):
        super().setUp()
        self.seed2()

    def status_line(self, out: str) -> str:
        lines = [ln for ln in out.splitlines() if ln.startswith("agy login --status：")]
        self.assertEqual(len(lines), 1, out)
        return lines[0]

    def assert_did_not_ask(self, rc: int, out: str):
        self.assertEqual(rc, 0, "只是没问成，退出码按 0 算")
        self.assertEqual(self.agy_calls(), [], "别的 agyswap 占着账号池时，status 不该在现场调 agy")
        line = self.status_line(out)
        self.assertIn("占着账号池", line, "要说出没去问的原因：账号池被别的 agyswap 占着")
        self.assertNotIn("找不到 agy", out)
        self.assertNotIn("Signed in", out)
        self.assertNotIn("无输出", line, "不能说成「agy 什么都没输出」")
        self.assertIn(B, out, "不用问 agy 也知道的（现场登录的是谁）照常说")
        self.assertIn(self.pool_path, out, "后面该说的照常说完")

    def test_lock_free_agy_is_asked_exactly_once(self):
        live, pool_bytes = dict(self.live_files()), self.pool_bytes()
        rc, out, err = self.call("status")
        self.assertEqual((rc, err), (0, ""))
        self.assertEqual(self.agy_calls(), [{"home": self.home, "args": STATUS}])
        self.assertIn(f"Signed in as {B}", self.status_line(out))
        self.assertNotIn("没去问", out)
        self.assertEqual(self.live_files(), live)
        self.assertEqual(self.pool_bytes(), pool_bytes)

    def test_lock_held_by_another_process_status_does_not_call_agy(self):
        """真起一个 agyswap status 进程，锁由测试进程占着：它真的等满了才放弃（所以这条要跑 5 秒多）。"""
        with self.holding_pool_lock():
            r = self.run_raw("status")
            self.assertFalse(self.try_pool_lock(), "注入确实成立：锁这时还被占着")
        self.assertEqual(r.stderr, "")
        self.assert_did_not_ask(r.returncode, r.stdout)

    def test_lock_held_gives_up_after_about_five_seconds_not_the_default_wait(self):
        """同一件事在本进程里测，用假的钟看它等了多久：规矩写的是等 5 秒，不是别的命令那样等上几分钟。"""
        clock = {"now": 1000.0, "slept": 0.0}

        def fake_sleep(sec):
            clock["now"] += sec
            clock["slept"] += sec

        # status 还会起 systemctl 问服务状态，等子进程时标准库自己也会 sleep：让它找不到 systemctl，
        # 这样假钟上走掉的时间就全是等账号池的锁花的
        empty = os.path.join(self.home, "empty-bin")
        os.makedirs(empty)
        self.setenv("PATH", empty)
        with self.holding_pool_lock(), \
                mock.patch.object(S.time, "monotonic", lambda: clock["now"]), \
                mock.patch.object(S.time, "sleep", fake_sleep):
            rc, out, err = self.call("status")
        self.assertEqual(err, "")
        self.assert_did_not_ask(rc, out)
        self.assertGreaterEqual(clock["slept"], 4.9)
        self.assertLess(clock["slept"], 10)

    def test_agy_is_asked_while_the_pool_lock_is_held(self):
        real, seen = S.login_status, []

        def spy(h=None, *, diagnostic):
            self.assertTrue(diagnostic)
            seen.append("free" if self.try_pool_lock() else "held")
            return real(h, diagnostic=diagnostic)

        self.assertTrue(self.try_pool_lock(), "对照：没人占着的时候这把锁是拿得到的")
        with mock.patch.object(S, "login_status", spy):
            rc, out, _err = self.call("status")
        self.assertEqual(rc, 0)
        self.assertEqual(seen, ["held"], "问 agy 的那一刻应该正拿着账号池的锁")
        self.assertIn(f"Signed in as {B}", out)
        self.assertTrue(self.try_pool_lock(), "问完要放开")

    def test_the_agy_process_itself_runs_inside_the_lock(self):
        """同一件事从 agy 那一头看：agy 进程跑着的时候去试那把锁，拿不到。"""
        seen = os.path.join(self.home, "lock-seen.txt")
        os.makedirs(self.data_dir, exist_ok=True)
        self.wrap_agy(
            f"fd = os.open({self.lock_path()!r}, os.O_RDWR | os.O_CREAT, 0o600)\n"
            "try:\n"
            "    fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)\n"
            "    got = 'free'\n"
            "except BlockingIOError:\n"
            "    got = 'held'\n"
            "os.close(fd)\n"
            f"with open({seen!r}, 'a') as f:\n"
            "    f.write(' '.join(ARGS) + ' ' + got + '\\n')\n")
        r = self.run_raw("status")
        self.assertEqual(r.returncode, 0, r.stderr)
        with open(seen, encoding="utf-8") as f:
            self.assertEqual(f.read().splitlines(), ["login --status held"])
        self.assertIn(f"Signed in as {B}", r.stdout)

    def test_missing_agy_is_not_reported_as_someone_holding_the_pool(self):
        """PLAN 三 status：只有等锁超时（LockBusy）才说账号池被占；找不到 agy 照常报错、退出码 1。"""
        empty = os.path.join(self.home, "empty-bin")
        os.makedirs(empty)
        self.delenv("AGYSWAP_AGY")
        self.setenv("PATH", empty)
        self.assertIsNone(shutil.which("agy"), "这条用例绝不能找到真的 agy")
        self.assertFalse(os.path.exists(os.path.join(self.home, ".local", "bin", "agy")))
        self.assertTrue(self.try_pool_lock(), "账号池的锁没人占着")
        live, pool_bytes = dict(self.live_files()), self.pool_bytes()
        rc, out, err = self.call("status")
        said = out + err
        self.assertEqual(rc, 1, "找不到 agy 时退出码必须是 1")
        self.assertEqual(self.agy_calls(), [])
        self.assertIn("找不到 agy", err)
        self.assertNotIn("占着账号池", said)
        self.assertNotIn("没去问", said)
        self.assertNotIn("意外错误", said)
        self.assertTrue(self.try_pool_lock(), "报错退出后账号池的锁要已放开")
        self.assertEqual(self.live_files(), live)
        self.assertEqual(self.pool_bytes(), pool_bytes)

    def test_missing_agy_in_real_process_and_when_signed_out_exits_one(self):
        """真起子进程、无论现场有没有登录，找不到 agy 都报找不到 agy 且退出码 1，不说账号池被占。"""
        empty = os.path.join(self.home, "empty-bin")
        os.makedirs(empty)
        self.delenv("AGYSWAP_AGY")
        self.setenv("PATH", empty)
        self.assertIsNone(shutil.which("agy"))
        self.assertFalse(os.path.exists(os.path.join(self.home, ".local", "bin", "agy")))
        for signed_in in (True, False):
            if not signed_in:
                os.unlink(self.path(LEGACY))
            with self.subTest(signed_in=signed_in):
                r = self.run_raw("status")
                self.assertEqual(r.returncode, 1, f"stdout={r.stdout}\nstderr={r.stderr}")
                self.assertIn("找不到 agy", r.stderr)
                self.assertNotIn("占着账号池", r.stdout + r.stderr)
                self.assertNotIn("意外错误", r.stdout + r.stderr)
                self.assertEqual(self.agy_calls(), [])


# ======================================================================== 环境：XDG_CONFIG_HOME

class CheckEnvXdgTest(ScBase):
    """PLAN 五 环境：XDG_CONFIG_HOME 指到 ~/.config 以外的地方时拒绝工作。"""

    COMMANDS = (("list",), ("list", "--cached"), ("--json",), ("save",), ("use", "1"), ("use", "next"),
                ("rm", "1", "-y"), ("status",), ("config",), ("config", "threshold", "9"), ("recover",),
                ("recover", "--discard"), ("pause",), ("pause", "5"), ("resume",), ("auto", "--once"),
                ("add",), ("add", "--from", "SRC"))

    def setUp(self):
        super().setUp()
        self.seed2()
        self.src = os.path.join(self.home, "src")
        S.apply_exact(self.src, {LEGACY: json.dumps(cred(C))})

    def state(self):
        names = sorted(os.listdir(self.data_dir))
        return dict(self.live_files()), self.pool_bytes(), names, dict(S.snapshot(self.src).files)

    def refused_everywhere(self, value: str):
        self.setenv("XDG_CONFIG_HOME", value)
        before = self.state()
        for argv in self.COMMANDS:
            argv = tuple(self.src if a == "SRC" else a for a in argv)
            with self.subTest(argv=argv):
                rc, out, err = self.call(*argv)
                self.assertEqual(rc, 1)
                self.assertIn("XDG_CONFIG_HOME", err, "要点名是哪个环境变量")
                self.assertEqual(out, "")
        self.assertEqual(self.agy_calls(), [], "拒绝工作就一次 agy 都不该调")
        self.assertEqual(self.state(), before, "拒绝工作就什么都不该动（登录文件、账号池、数据目录里的文件）")

    def test_pointing_somewhere_else_every_command_refuses(self):
        self.refused_everywhere(os.path.join(self.home, "elsewhere-config"))

    def test_a_subdirectory_or_a_lookalike_is_still_somewhere_else(self):
        for value in (os.path.join(self.home, ".config", "sub"), os.path.join(self.home, ".config2"),
                      os.path.dirname(self.home) or "/", self.home):
            with self.subTest(value=value):
                self.setenv("XDG_CONFIG_HOME", value)
                rc, out, err = self.call("list", "--cached")
                self.assertEqual((rc, out), (1, ""))
                self.assertIn("XDG_CONFIG_HOME", err)

    def test_a_symlink_that_leads_somewhere_else_is_refused(self):
        os.makedirs(os.path.join(self.home, "other"))
        os.symlink(os.path.join(self.home, "other"), os.path.join(self.home, "cfg-link"))
        self.refused_everywhere(os.path.join(self.home, "cfg-link"))

    def test_refused_in_a_real_process_too(self):
        self.setenv("XDG_CONFIG_HOME", os.path.join(self.home, "elsewhere-config"))
        r = self.run_raw("use", "1")
        self.assertEqual(r.returncode, 1)
        self.assertIn("XDG_CONFIG_HOME", r.stderr)
        self.assertEqual(self.live_email(), B)
        self.assertEqual(self.agy_calls(), [])

    def allowed(self, value: str | None):
        if value is None:
            self.delenv("XDG_CONFIG_HOME")
        else:
            self.setenv("XDG_CONFIG_HOME", value)
        rc, out, err = self.call("list", "--cached")
        self.assertEqual((rc, err), (0, ""), f"XDG_CONFIG_HOME={value!r}")
        self.assertIn(B, out)

    def test_not_set_or_empty_is_fine(self):
        self.allowed(None)
        self.allowed("")

    def test_equal_to_the_default_place_is_fine(self):
        default = os.path.join(self.home, ".config")
        os.makedirs(default, exist_ok=True)
        for value in (default, default + "/", default + "//", os.path.join(self.home, ".local", "..", ".config"),
                      os.path.join(self.home, ".", ".config", ".")):
            with self.subTest(value=value):
                self.allowed(value)

    def reset_config_binding(self):
        # seed2 首次加锁已建立配置目录归属。模拟旧版尚未绑定的空配置目录。
        os.unlink(self.path(".agyswap.config"))
        os.unlink(self.path(S.CONF_DIR + "/.agyswap.owner"))
        os.rmdir(self.path(S.CONF_DIR))
        os.rmdir(self.path(".config"))

    def test_equal_to_the_default_place_before_it_exists_is_fine(self):
        self.reset_config_binding()
        default = os.path.join(self.home, ".config")
        self.assertFalse(os.path.exists(default))
        self.allowed(default)
        self.allowed(default + "/")

    def test_a_symlink_that_resolves_to_the_default_place_is_fine(self):
        default = os.path.join(self.home, ".config")
        os.makedirs(default, exist_ok=True)
        os.symlink(default, os.path.join(self.home, "cfg-link"))
        self.allowed(os.path.join(self.home, "cfg-link"))
        self.allowed(os.path.join(self.home, "cfg-link") + "/")

    def test_default_place_itself_a_symlink_and_the_variable_names_its_target(self):
        self.reset_config_binding()
        real = os.path.join(self.home, "real-config")
        os.makedirs(real)
        os.symlink(real, os.path.join(self.home, ".config"))
        self.allowed(real)
        self.allowed(os.path.join(self.home, ".config"))

    def test_whole_switch_works_with_the_variable_set_to_the_default_place(self):
        self.setenv("XDG_CONFIG_HOME", os.path.join(self.home, ".config") + "/")
        self.put(SCOPE, "B-scope")
        self.run_swap("save")  # 先明确收录 B 的附件；这里检查 XDG 默认目录下的切换
        r = self.run_raw("use", "1")
        self.assertEqual(r.returncode, 0, r.stderr)
        self.assertIn(f"已切换到 #1 {A}", r.stdout)
        self.assertEqual(self.live_email(), A)
        self.assertFalse(self.exists(SCOPE), "a 的那组登录里没有 scope 文件，切过去后现场也不该有")
        self.assertEqual(self.acct(1)["files"][SCOPE], "B-scope")

    def test_a_relative_value_is_refused_even_when_run_from_home(self):
        """PLAN 五 环境：相对路径的 XDG_CONFIG_HOME 一律拒绝并点名 —— 哪怕在 $HOME 里运行正好解析成 ~/.config。"""
        default = os.path.join(self.home, ".config")
        os.makedirs(default, exist_ok=True)
        self.assertEqual(os.path.realpath(os.path.join(self.home, ".config")), os.path.realpath(default))
        seen = os.path.join(self.home, "agy-saw.jsonl")
        self.wrap_agy(
            "import json\n"
            f"with open({seen!r}, 'a') as f:\n"
            "    f.write(json.dumps({'cwd': os.getcwd(), 'xdg': os.environ.get('XDG_CONFIG_HOME')}) + '\\n')\n")
        before = self.state()
        self.env["XDG_CONFIG_HOME"] = ".config"
        r = subprocess.run([sys.executable, AGYSWAP, "status"], env=self.env, cwd=self.home,
                           capture_output=True, text=True, timeout=300)
        self.assertEqual(r.returncode, 1, f"stdout={r.stdout}\nstderr={r.stderr}")
        self.assertEqual(r.stdout, "")
        self.assertIn("XDG_CONFIG_HOME", r.stderr)
        self.assertNotIn("意外错误", r.stderr)
        self.assertFalse(os.path.exists(seen), "拒绝工作就不该启动 agy")
        self.assertEqual(self.agy_calls(), [])
        self.assertEqual(self.state(), before)

    def test_relative_xdg_config_home_refused_across_forms_and_commands(self):
        """在 $HOME 里跑各种相对路径写法，所有命令都拒绝并点名 XDG_CONFIG_HOME。"""
        default = os.path.join(self.home, ".config")
        os.makedirs(default, exist_ok=True)
        old_cwd = os.getcwd()
        os.chdir(self.home)
        self.addCleanup(os.chdir, old_cwd)
        self.assertEqual(os.path.realpath(".config"), os.path.realpath(default))
        self.refused_everywhere(".config")
        base = os.path.basename(self.home)
        for value in ("./.config", ".config/", "sub/../.config", f"../{base}/.config", "~/.config", ".", "other"):
            with self.subTest(value=value):
                self.setenv("XDG_CONFIG_HOME", value)
                rc, out, err = self.call("list", "--cached")
                self.assertEqual((rc, out), (1, ""))
                self.assertIn("XDG_CONFIG_HOME", err)
                self.assertEqual(self.agy_calls(), [])


# ======================================================================== 嵌套极深的 JSON

class DeepJsonTest(ScBase):
    """PLAN 五 JSON 读取：嵌套深得解析不了（RecursionError）和格式错一样算「读不了」。"""

    def setUp(self):
        super().setUp()
        self.seed2()
        with self.assertRaises(RecursionError):  # 先确认这份内容确实深得解析不了
            json.loads(DEEP)

    # ---- _tok：认不出
    def test_tok_and_ident_on_a_deep_token_file(self):
        self.assertIsNone(S._tok(DEEP))
        self.assertEqual(S.ident({LEGACY: DEEP}), ("unknown", None))

    def test_tok_with_a_deep_id_token_payload(self):
        payload = base64.urlsafe_b64encode(DEEP.encode("ascii")).decode("ascii").rstrip("=")
        content = json.dumps({"token": {"access_token": "at", "refresh_token": "rt"},
                              "id_token": f"h.{payload}.s"})
        t = S._tok(content)
        self.assertEqual((t["email"], t["refresh"]), (None, "rt"))
        self.assertEqual(S.ident({LEGACY: content}), ("unknown", None))

    def test_commands_treat_a_deep_live_token_file_as_unrecognised(self):
        self.put(LEGACY, DEEP)
        live, pool_bytes = dict(self.live_files()), self.pool_bytes()
        for argv, code in ((("list", "--cached"), 0), (("list",), 0), (("save",), 1)):
            with self.subTest(argv=argv):
                rc, out, err = self.call(*argv)
                self.assertNotIn("意外错误", err)
                self.assertEqual(rc, code)
                self.assertIn("认不出", out + err)
        msg, _ = self.auto(min_dwell=0)
        self.assertIn("认不出", msg)
        self.assertIn("不动", msg)
        self.assertEqual(self.live_files(), live)
        self.assertEqual(self.pool_bytes(), pool_bytes)
        self.assertEqual(self.agy_calls(), [], "认不出的登录不该拿去问 agy")

    def test_use_can_still_switch_away_from_a_deep_live_token_file(self):
        """认不出的现场登录：切走前原样另存一份，然后照常切过去（PLAN 一：切换前可以是认不出，那是合法的起点）。"""
        self.put(LEGACY, DEEP)
        rc, out, err = self.call("use", "1")
        self.assertNotIn("意外错误", err)
        self.assertEqual((rc, err), (0, ""))
        self.assertEqual(self.live_email(), A)
        self.assertFalse(self.journal_exists())
        kept = self.leftovers("replaced-")
        self.assertEqual(len(kept), 1, "认不出的那份登录要另存，不能就这么盖掉")
        self.assertEqual(self.backup(kept[0])["files"], {LEGACY: DEEP})

    # ---- load_pool：账号池坏了
    def test_load_pool_on_a_deep_pool_file(self):
        with open(self.pool_path, "w", encoding="utf-8") as f:
            f.write(DEEP)
        with self.assertRaises(S.SwapError) as cm:
            S.load_pool()
        self.assertIn("坏了", str(cm.exception))

    def test_commands_report_a_deep_pool_file_as_broken_and_leave_it_alone(self):
        for body in (DEEP, '{"version": 5, "accounts": ' + DEEP + "}"):
            with open(self.pool_path, "w", encoding="utf-8") as f:
                f.write(body)
            live, pool_bytes = dict(self.live_files()), self.pool_bytes()
            for argv in (("list",), ("list", "--cached"), ("use", "1"), ("save",), ("rm", "1", "-y"), ("status",),
                         ("add", "--from", self.home)):
                with self.subTest(argv=argv, size=len(body)):
                    rc, out, err = self.call(*argv)
                    self.assertEqual(rc, 1)
                    self.assertNotIn("意外错误", err)
                    self.assertIn("账号池", err)
                    self.assertIn("坏了", err)
            with self.subTest(what="auto", size=len(body)):
                with self.assertRaises(S.SwapError) as cm:
                    S.auto_cycle(dict(S.CONFIG_DEFAULTS))
                self.assertIn("坏了", str(cm.exception))
            self.assertEqual(self.pool_bytes(), pool_bytes, "坏了的账号池不该被改写")
            self.assertEqual(self.live_files(), live)
            self.assertEqual(self.leftovers("accounts.json.before-"), [])
        self.assertEqual(self.home_calls(), [], "账号池读不了，就不该在现场调 agy")

    # ---- load_config：按默认值
    def test_load_config_on_a_deep_config_file(self):
        self.write_raw_config(DEEP)
        cfg, problems = S.load_config()
        self.assertEqual(cfg, S.CONFIG_DEFAULTS)
        self.assertEqual(len(problems), 1)
        self.assertIn("默认值", problems[0])

    def test_deep_config_displays_defaults_but_skips_round(self):
        self.write_raw_config(DEEP)
        rc, out, err = self.call("config")
        self.assertEqual((rc, err), (0, ""))
        for k, v in S.CONFIG_DEFAULTS.items():
            self.assertIn(f"{k} = {v} ", out)
        self.assertIn("默认值", out)
        rc, out, err = self.call("status")
        self.assertEqual((rc, err), (0, ""))
        self.assertIn("默认值", out)
        self.set_quota(**{B: {"gemini-5h": 0.06}})
        before = self.pool_bytes()
        self.clear_calls()
        r = self.run_raw("auto", "--once")
        self.assertEqual((r.returncode, r.stderr), (0, ""), r.stdout)
        self.assertIn("默认值", r.stdout)
        self.assertNotIn("已切换", r.stdout)
        self.assertEqual(self.live_email(), B)
        self.assertIn("本轮跳过", r.stdout)
        self.assertEqual(self.agy_calls(), [])
        self.assertEqual(self.pool_bytes(), before)
        with open(S.config_path(), encoding="utf-8") as f:
            self.assertEqual(f.read(), DEEP, "只是读，不该改写配置文件")

    def test_setting_a_value_preserves_unreadable_deep_config(self):
        self.write_raw_config(DEEP)
        rc, out, err = self.call("config", "threshold", "9")
        self.assertEqual((rc, out), (1, ""))
        self.assertIn("配置文件读不了", err)
        self.assertIn("没保存", err)
        self.assertNotIn("意外错误", err)
        self.assertEqual(self.read_bytes(S.config_path()), DEEP.encode())

    # ---- 解析得了、但写不回去的深度
    def need_parseable_mid(self):
        try:
            parsed = json.loads(MID)
        except RecursionError:
            self.skipTest("这个 Python 在 3000 层就已经解析不了，走的是上面「读不了」那条路")
        try:
            json.dumps(parsed, ensure_ascii=False, indent=2, allow_nan=False)   # 和 agyswap 写账号池时的参数一样；写配置时少一个 allow_nan，不影响嵌套深度
        except RecursionError:
            return
        self.skipTest("这个 Python 写得出 3000 层嵌套，造不出「读得进、写不出」的内容")

    def test_pool_nested_deep_but_still_parseable_does_not_end_in_unexpected_errors(self):
        """PLAN 五 JSON 读写：读得进、写不出的账号池，写出时照实说「有存不了的内容，没保存」，不动原文件、不留切换记录或升级备份。"""
        self.need_parseable_mid()
        self.set_behavior({"refresh_on_usage": False})
        text = json.dumps(self.pool())
        text = text[:text.rindex("}")] + ', "junk": ' + MID + "}"
        with open(self.pool_path, "w", encoding="utf-8") as f:
            f.write(text)
        pool_bytes = self.pool_bytes()
        live = dict(self.live_files())
        # 只读命令照常能看
        rc, out, err = self.call("list", "--cached")
        self.assertEqual((rc, err), (0, ""))
        self.assertIn(B, out)
        # 凡是会写盘的命令：明确报「有存不了的内容」「没保存」，不是意外错误，原文件和现场都不动
        for argv in (("list",), ("save",), ("use", "1")):
            with self.subTest(argv=argv):
                rc, _out, err = self.call(*argv)
                self.assertEqual(rc, 1)
                self.assertNotIn("意外错误", err)
                self.assertIn("有存不了的内容", err)
                self.assertIn("没保存", err)
                self.assertEqual(self.pool_bytes(), pool_bytes, "写不出去时原账号池一个字节不该变")
                self.assertEqual(self.live_files(), live)
                self.assertFalse(self.journal_exists())
                self.assertEqual(self.leftovers("accounts.json.before-"), [])
        # 现场没登录时 use 1 走到提交点 save_pool 才写盘失败：也要撤回目标、清切换记录、不报意外错误
        os.unlink(self.path(LEGACY))
        rc, _out, err = self.call("use", "1")
        self.assertEqual(rc, 1)
        self.assertNotIn("意外错误", err)
        self.assertIn("有存不了的内容", err)
        self.assertIn("没保存", err)
        self.assertEqual(self.live_files(), {}, "提交点写盘失败必须把放进去的目标撤回")
        self.assertFalse(self.journal_exists())
        self.assertEqual(self.pool_bytes(), pool_bytes)
        # 旧版本号池写不出去时，也不该提前留一份 accounts.json.before-* 备份
        old_ver = self.pool()
        old_ver["version"] = S.POOL_VERSION - 1
        old_text = json.dumps(old_ver)
        old_text = old_text[:old_text.rindex("}")] + ', "junk": ' + MID + "}"
        with open(self.pool_path, "w", encoding="utf-8") as f:
            f.write(old_text)
        with self.assertRaises(S.SwapError) as cm:
            S.save_pool(S.load_pool())
        self.assertIn("有存不了的内容", str(cm.exception))
        self.assertIn("没保存", str(cm.exception))
        self.assertEqual(self.leftovers("accounts.json.before-"), [])

    def test_config_nested_deep_but_still_parseable_reports_unsavable_and_stays_unchanged(self):
        """PLAN 五 JSON 读写：读得进、写不出的配置文件，写入时照实说「有存不了的内容，没保存」，原文件不动、不报意外错误。"""
        self.need_parseable_mid()
        raw = '{"interval": 120, "junk": ' + MID + "}"
        self.write_raw_config(raw)
        self.assertEqual(S.load_config(), (dict(S.CONFIG_DEFAULTS, interval=120), []), "读是读得了的")
        rc, out, err = self.call("config")
        self.assertEqual((rc, err), (0, ""))
        self.assertIn("interval = 120 ", out)
        rc, out, err = self.call("config", "threshold", "9")
        self.assertEqual(rc, 1)
        self.assertEqual(out, "")
        self.assertNotIn("意外错误", err)
        self.assertIn("有存不了的内容", err)
        self.assertIn("没保存", err)
        with open(S.config_path(), encoding="utf-8") as f:
            self.assertEqual(f.read(), raw, "没保存时原配置文件一个字节不该动")
        self.assertEqual(S.load_config(), (dict(S.CONFIG_DEFAULTS, interval=120), []))

    # ---- query_usage：普通失败
    def test_query_usage_on_deep_output(self):
        self.set_behavior({"usage_stdout": DEEP, "usage_exit_code": 0})
        q = S.query_usage()
        self.assertEqual((q.usage, q.kind), (None, "other"))
        self.assertTrue(q.err)
        self.assertEqual(self.home_calls(), [USAGE], "注入的那次调用确实发生过")

    def test_candidate_with_deep_usage_output_is_a_plain_failure(self):
        self.save_here(cred(C))  # #3 c，当前
        self.set_quota(**{C: {"gemini-5h": 0.0}, B: {"gemini-weekly": 0.6}})
        self.set_behavior({"per_email": {A: {"usage_stdout": DEEP, "usage_exit_code": 0}}})
        self.backdate(0, 1)
        self.clear_calls()
        a_files = dict(self.acct(0)["files"])
        msg, _ = self.auto(others_ttl=0, min_dwell=0)
        a = self.acct(0)
        self.assertEqual(a["last_kind"], "other")
        self.assertIs(a["check_ok"], False)
        self.assertNotIn("broken", a)
        self.assert_checked_just_now(a)
        self.assertEqual(a["files"], a_files)
        self.assertIn(f"已切换到 #2 {B}", msg)
        self.assertEqual(self.live_email(), B)
        self.assertEqual(self.iso_calls(), [USAGE, USAGE])
        self.assertFalse(self.journal_exists())
        self.assert_no_leftover_dirs()

    def test_current_account_with_deep_usage_output_this_round_does_nothing(self):
        self.set_quota(**{B: {"gemini-5h": 0.0}})
        self.set_behavior({"per_email": {B: {"usage_stdout": DEEP, "usage_exit_code": 0}}})
        live = dict(self.live_files())
        r = self.run_raw("auto", "--once")
        self.assertEqual((r.returncode, r.stderr), (0, ""), r.stdout)
        self.assertIn("不动", r.stdout)
        self.assertEqual(self.live_files(), live)
        b = self.acct(1)
        self.assertEqual(b["last_kind"], "other")
        self.assertIs(b["check_ok"], False)
        self.assertNotIn("broken", b)
        self.assertEqual(self.iso_calls(), [])
        r = self.run_raw("save")
        self.assertEqual(r.returncode, 1)
        self.assertNotIn("意外错误", r.stderr)
        self.assertIn("没存", r.stderr)


# ======================================================================== 连着被拒的候选先冷却

class LiveRejectCooldownTest(ScBase):
    """PLAN 四末尾：连着被拒（不是认证错误）的候选先冷却。"""

    def setUp(self):
        super().setUp()
        self.seed2()  # #1 a、#2 b（当前）

    def spy_live_status(self) -> tuple[list[str | None], contextlib.AbstractContextManager]:
        """记下每次在现场调 login --status 时，当时现场登录的是哪个邮箱。"""
        seen: list[str | None] = []
        real = S.login_status

        def wrapped(h=None):
            if h is None:
                seen.append(self.live_email())
            return real(h)

        return seen, mock.patch.object(S, "login_status", wrapped)

    def set_cooling(self, idx: int, rejects: int = 2, age_sec: float = 60):
        def fn(pool):
            pool["accounts"][idx]["live_rejects"] = rejects
            pool["accounts"][idx]["live_rejected_at"] = self.ago(age_sec)
        self.edit_pool(fn)

    def test_candidate_rejected_twice_in_live_cools_down_then_retries_after_broken_retry(self):
        """在临时目录里一直查得成、放进现场后 login --status 失败：
        第 1 轮放进去撤回 live_rejects=1；第 2 轮过 retry_failed 再试一次 live_rejects=2；
        第 3 轮起进入冷却不再放进现场（即使临时目录 list -r 查成功也不清零）；过 broken_retry 后才再试。"""
        self.set_quota(**{B: {"gemini-5h": 0.0}, A: {"gemini-weekly": 0.9}})
        self.set_behavior({"refresh_on_usage": False,
                           "per_email": {A: {"status_exit_code": 2, "status_stderr": "status glitch\n"}}})
        cfg = dict(others_ttl=0, retry_failed=120, min_dwell=0, broken_retry=21600)
        before = dict(self.live_files())

        # 第 1 轮：放进去验证没过 → 撤回 → live_rejects == 1
        self.backdate(0)
        self.clear_calls()
        status_emails, spy = self.spy_live_status()
        with spy:
            msg1, _ = self.auto(**cfg)
        self.assertEqual(status_emails, [A], "第 1 轮确实把 a 放进现场调过 login --status")
        self.assertEqual(self.iso_calls(), [USAGE])
        self.assertEqual(self.live_files(), before, "撤回后现场和切换前逐字节一样")
        self.assertFalse(self.journal_exists())
        self.assertNotIn("last_txn", self.pool())
        self.assertNotIn("last_switch_at", self.pool())
        self.assertNotIn("已切换", msg1)
        self.assertNotIn("先不试它", msg1)
        a1 = self.acct(0)
        self.assertEqual(a1.get("live_rejects"), 1)
        self.assertIsNotNone(S._parse_time(a1.get("live_rejected_at")))
        self.assertIs(a1["check_ok"], False)
        self.assertEqual(a1["last_kind"], "other")
        self.assertNotIn("broken", a1)

        # 第 2 轮：把 checked_at 拨过 retry_failed（live_rejected_at 仍新）→ 还会再试一次 → live_rejects == 2
        self.backdate(0, at=self.ago(cfg["retry_failed"] + 60))
        self.clear_calls()
        status_emails, spy = self.spy_live_status()
        with spy:
            msg2, _ = self.auto(**cfg)
        self.assertEqual(status_emails, [A], "头一次被拒不影响下一轮再试")
        self.assertEqual(self.iso_calls(), [USAGE])
        self.assertEqual(self.live_files(), before)
        self.assertFalse(self.journal_exists())
        self.assertNotIn("已切换", msg2)
        a2 = self.acct(0)
        self.assertEqual(a2.get("live_rejects"), 2)
        self.assertIsNotNone(S._parse_time(a2.get("live_rejected_at")))
        self.assertNotIn("broken", a2)

        # 第 3 轮：连着 2 次被拒，进入冷却 → 不查临时目录、也不放进现场，日志里有说明
        self.backdate(0, at=self.ago(cfg["retry_failed"] + 60))
        self.clear_calls()
        status_emails, spy = self.spy_live_status()
        with spy:
            msg3, _ = self.auto(**cfg)
        self.assertEqual(status_emails, [], "冷却期间不该把 a 放进现场调 login --status")
        self.assertNotIn(STATUS, self.home_calls())
        self.assertEqual(self.home_calls(), [USAGE])
        self.assertEqual(self.iso_calls(), [])
        self.assertIn(f"{A} 连着 2 次换过去都没验证过，先不试它", msg3)
        self.assertEqual(self.live_files(), before)
        self.assertEqual(self.acct(0).get("live_rejects"), 2)

        # 在临时目录里查成功（list -r）不算数：live_rejects 不清零，下一轮仍冷却、不放进现场
        rc, _out, err = self.call("list", "-r")
        self.assertEqual((rc, err), (0, ""))
        self.assertIs(self.acct(0)["check_ok"], True)
        self.assertEqual(self.acct(0).get("live_rejects"), 2, "临时目录里查成功不该清掉 live_rejects")
        self.clear_calls()
        status_emails, spy = self.spy_live_status()
        with spy:
            msg3b, _ = self.auto(**cfg)
        self.assertEqual(status_emails, [])
        self.assertNotIn(STATUS, self.home_calls())
        self.assertIn(f"{A} 连着 2 次换过去都没验证过，先不试它", msg3b)
        self.assertEqual(self.live_files(), before)

        # 第 4 轮：把时间拨过 broken_retry 之后才再试；若还是不过，计数涨到 3 并再次冷却
        self.set_cooling(0, rejects=2, age_sec=cfg["broken_retry"] + 60)
        self.backdate(0, at=self.ago(cfg["broken_retry"] + 60))
        self.clear_calls()
        status_emails, spy = self.spy_live_status()
        with spy:
            msg4, _ = self.auto(**cfg)
        self.assertEqual(status_emails, [A], "过了 broken_retry 应该重新尝试 a")
        self.assertEqual(self.iso_calls(), [USAGE])
        self.assertEqual(self.live_files(), before)
        self.assertNotIn("已切换", msg4)
        self.assertEqual(self.acct(0).get("live_rejects"), 3)

        # 再次冷却后日志里的次数跟着变成 3
        self.backdate(0, at=self.ago(cfg["retry_failed"] + 60))
        self.clear_calls()
        status_emails, spy = self.spy_live_status()
        with spy:
            msg5, _ = self.auto(**cfg)
        self.assertEqual(status_emails, [])
        self.assertIn(f"{A} 连着 3 次换过去都没验证过，先不试它", msg5)
        self.assertFalse(self.journal_exists())
        self.assert_no_leftover_dirs()

    def test_cooling_candidate_is_skipped_and_switches_to_another_healthy_candidate(self):
        """有另一个合格候选时，哪怕冷却中的号缓存额度更高，也跳过它、换到另一个。"""
        self.save_here(cred(C))  # #1 a、#2 b、#3 c（当前）
        self.set_quota(**{C: {"gemini-5h": 0.0}, A: {"gemini-weekly": 0.95}, B: {"gemini-weekly": 0.6}})
        self.set_cooling(0, rejects=2, age_sec=60)
        self.edit_pool(lambda p: p["accounts"][0]["usage"]["buckets"]["gemini-weekly"].update({"remaining": 0.95}))
        self.backdate(1)
        self.clear_calls()
        status_emails, spy = self.spy_live_status()
        with spy:
            msg, _ = self.auto(others_ttl=0, min_dwell=0)
        self.assertIn(f"已切换到 #2 {B}", msg)
        self.assertIn(f"{A} 连着 2 次换过去都没验证过，先不试它", msg)
        self.assertEqual(self.live_email(), B)
        self.assertEqual(status_emails, [B], "冷却中的 a 绝不该被放进现场，只验证 b")
        self.assertEqual(self.iso_calls(), [USAGE], "只查 b，不查冷却中的 a")
        self.assertEqual(self.acct(0).get("live_rejects"), 2)
        self.assertTrue(self.pool().get("last_txn"))
        self.assertFalse(self.journal_exists())
        self.assert_no_leftover_dirs()

    def test_cooldown_is_cleared_by_successful_auto_switch_save_and_add_from(self):
        """切换成功、save 验证成功、add --from 验证成功，都会清零 live_rejects 和 live_rejected_at。"""
        # 1) 自动切换成功（冷却期已过）→ 清零
        self.set_quota(**{B: {"gemini-5h": 0.0}, A: {"gemini-weekly": 0.8}})
        self.set_cooling(0, rejects=2, age_sec=S.CONFIG_DEFAULTS["broken_retry"] + 60)
        self.backdate(0)
        msg, _ = self.auto(others_ttl=0, min_dwell=0)
        self.assertIn(f"已切换到 #1 {A}", msg)
        self.assertEqual(self.live_email(), A)
        self.assertNotIn("live_rejects", self.acct(0))
        self.assertNotIn("live_rejected_at", self.acct(0))

        # 2) save：没验证成不清零；同一次登录 save 验证成功 → 清零
        self.set_cooling(0, rejects=2, age_sec=60)
        self.set_behavior({"per_email": {A: {"usage_stderr": "network timeout\n"}}})
        rc, _out, _err = self.call("save")
        self.assertEqual(rc, 1)
        self.assertEqual(self.acct(0).get("live_rejects"), 2, "save 没验证成不该清掉计数")
        self.set_behavior({})
        rc, _out, err = self.call("save")
        self.assertEqual((rc, err), (0, ""))
        self.assertNotIn("live_rejects", self.acct(0))
        self.assertNotIn("live_rejected_at", self.acct(0))

        # 3) add --from：用同一次登录验证成功（不走 replace_login）→ 也要清零
        self.set_cooling(1, rejects=2, age_sec=60)
        src = os.path.join(self.home, "from-b")
        S.apply_exact(src, self.acct(1)["files"])
        rc, out, err = self.call("add", "--from", src)
        self.assertEqual((rc, err), (0, ""), out)
        self.assertNotIn("live_rejects", self.acct(1))
        self.assertNotIn("live_rejected_at", self.acct(1))
        self.assert_no_leftover_dirs()

    def test_manual_use_ignores_cooldown_and_clears_count_on_success(self):
        """手动 use 不受冷却限制；失败仍照常撤回并计数，成功后计数清零。"""
        self.set_cooling(0, rejects=2, age_sec=0)
        # 即使正在冷却里且仍会失败，手动 use 依然会真的放进现场试一次（不跳过）
        self.set_behavior({"refresh_on_usage": False,
                           "per_email": {A: {"status_exit_code": 2, "status_stderr": "still broken\n"}}})
        before = dict(self.live_files())
        self.clear_calls()
        status_emails, spy = self.spy_live_status()
        with spy:
            rc, _out, err = self.call("use", "1")
        self.assertEqual(rc, 1)
        self.assertNotIn("先不试它", err)
        self.assertEqual(status_emails, [A], "手动 use 不受冷却限制，必须真的放进现场验证")
        self.assertEqual(self.live_files(), before)
        self.assertEqual(self.acct(0).get("live_rejects"), 3)

        # 恢复正常后，仍在冷却里的号手动 use 直接切过去并清零计数
        self.set_behavior({"refresh_on_usage": False})
        rc, out, err = self.call("use", "1")
        self.assertEqual((rc, err), (0, ""))
        self.assertIn(f"已切换到 #1 {A}", out)
        self.assertEqual(self.live_email(), A)
        self.assertNotIn("live_rejects", self.acct(0))
        self.assertNotIn("live_rejected_at", self.acct(0))
        self.assertTrue(self.pool().get("last_txn"))
        self.assertFalse(self.journal_exists())

    def test_auth_rejection_in_live_marks_broken_and_waits_broken_retry_immediately(self):
        """对照：在现场因认证错误被拒时立刻标 broken（last_kind=auth），下一轮过了 retry_failed 也不会再试（走 broken_retry）。"""
        self.set_behavior({"real_auth_wording": True, "refresh_on_usage": False})
        self.set_quota(**{B: {"gemini-5h": 0.0}})
        self.set_pooled(0, cred(A, access="BAD"))
        self.edit_pool(lambda p: p["accounts"][0].update({"checked_at": self.ago(0)}))
        before = dict(self.live_files())
        cfg = dict(others_ttl=10 ** 6, retry_failed=120, min_dwell=0, broken_retry=21600)
        with mock.patch.object(S, "RECHECK_AGE", 10 ** 9):
            self.auto(**cfg)
        self.assertEqual(self.live_files(), before)
        a = self.acct(0)
        self.assertIs(a.get("broken"), True)
        self.assertEqual(a["last_kind"], "auth")
        self.assertIs(a["check_ok"], False)
        # 过了 retry_failed 也不重查、不放进现场（因为 broken 走 broken_retry，不是第 1 次非认证被拒）
        self.backdate(0, at=self.ago(cfg["retry_failed"] + 60))
        self.clear_calls()
        status_emails, spy = self.spy_live_status()
        with spy:
            msg, _ = self.auto(others_ttl=0, retry_failed=120, min_dwell=0, broken_retry=21600)
        self.assertEqual(status_emails, [])
        self.assertEqual(self.iso_calls(), [])
        self.assertNotIn("先不试它", msg)

    # （当初标过 expectedFailure：当时 do_switch 的 _VerifyFailed 分支没判断 vf.broken，认证错误被拒时也会把 live_rejects 加一。代码改对之后去掉了，现在是回归测试。）
    def test_auth_rejection_does_not_record_live_rejects(self):
        """PLAN 四：只有「不是认证错误」的现场被拒才记 live_rejects；认证错误的被拒只走 broken，不累加 live_rejects，
        也不会在连着两次认证失败后把号锁进「连着 2 次换过去都没验证过」的冷却里。"""
        self.set_behavior({"real_auth_wording": True, "refresh_on_usage": False})
        for access in ("BAD", "REVOKED"):
            with self.subTest(access=access):
                self.set_pooled(0, cred(A, access=access))
                self.edit_pool(lambda p: [p["accounts"][0].pop(k, None)
                                          for k in ("broken", "live_rejects", "live_rejected_at")])
                before = dict(self.live_files())
                rc, _out, _err = self.call("use", "1")
                self.assertEqual(rc, 1)
                self.assertEqual(self.live_files(), before)
                a = self.acct(0)
                self.assertIs(a.get("broken"), True)
                self.assertEqual(a["last_kind"], "auth")
                self.assertNotIn("live_rejects", a, "认证错误的被拒不该写 live_rejects")
                self.assertNotIn("live_rejected_at", a, "认证错误的被拒不该写 live_rejected_at")
        # 连着两次认证失败后，如果登录恢复正常（list -r 清了 broken），自动切换不该被 live_rejects 卡住
        self.set_pooled(0, cred(A, access="BAD"))
        self.assertEqual(self.call("use", "1")[0], 1)
        self.assertEqual(self.call("use", "1")[0], 1)
        self.set_pooled(0, cred(A, access="ok"))
        self.assertEqual(self.call("list", "-r")[0], 0)
        self.set_quota(**{B: {"gemini-5h": 0.0}, A: {"gemini-weekly": 0.8}})
        msg, _ = self.auto(others_ttl=0, min_dwell=0)
        self.assertNotIn("换过去都没验证过", msg)
        self.assertIn(f"已切换到 #1 {A}", msg)
        self.assertEqual(self.live_email(), A)

    def test_malformed_live_rejects_and_timestamp_types_never_crash(self):
        """账号池里的 live_rejects / live_rejected_at 出现乱七八糟的类型时，_cooling 和自动切换都不崩。"""
        cfg = self.cfg(others_ttl=0, retry_failed=120, min_dwell=0, broken_retry=21600)
        bad_counts = (None, True, False, "2", "abc", 2.5, [2], {"n": 2}, -5, 0, 1)
        for bad in bad_counts:
            with self.subTest(live_rejects=bad):
                self.assertIs(S._cooling({"live_rejects": bad, "live_rejected_at": self.ago(0)}, cfg), False)

        # 端到端：脏类型（含 bool True —— 在 Python 里 isinstance(True, int) 为真）在现场被拒时不崩，且重置为 1（不是 2）
        self.set_quota(**{B: {"gemini-5h": 0.0}, A: {"gemini-weekly": 0.8}})
        self.set_behavior({"refresh_on_usage": False,
                           "per_email": {A: {"status_exit_code": 2, "status_stderr": "err\n"}}})
        for bad in (True, "2", [2], {"n": 2}, -3, 2.5, None):
            with self.subTest(e2e_bad=bad):
                self.edit_pool(lambda p, v=bad: p["accounts"][0].update({
                    "live_rejects": v, "live_rejected_at": self.ago(0), "checked_at": OLD}))
                msg, _ = self.auto(**cfg)
                self.assertNotIn("意外错误", msg)
                self.assertNotIn("先不试它", msg)
                self.assertEqual(self.acct(0).get("live_rejects"), 1, f"脏值 {bad!r} 被拒后应该记成 1")

        # live_rejects == 2 但 live_rejected_at 缺失或格式/类型不对：不崩，保守按仍在冷却处理
        for bad_ts in (None, "", 123, [], {}, "not-a-date", "0001-01-01T00:00:00Z"):
            with self.subTest(live_rejected_at=bad_ts):
                self.assertIs(S._cooling({"live_rejects": 2, "live_rejected_at": bad_ts}, cfg), True)
                self.edit_pool(lambda p, ts=bad_ts: p["accounts"][0].update({
                    "live_rejects": 2, "live_rejected_at": ts, "checked_at": OLD}))
                self.clear_calls()
                msg, _ = self.auto(**cfg)
                self.assertIn(f"{A} 连着 2 次换过去都没验证过，先不试它", msg)
                self.assertNotIn(STATUS, self.home_calls())


# ======================================================================== classify_error：复数、连写、ANSI 颜色与端到端

class ClassifyErrorTest(ScBase):
    """PLAN 五：服务标签不能替含糊反证背书；ANSI 不改变判定；真 agy 原文仍判 auth。"""

    def setUp(self):
        super().setUp()
        self.seed2()  # #1 a、#2 b（当前）

    def test_service_plurals_and_underscore_compounds_do_not_exempt_warnings(self):
        cases = (
            "failed to load plugins: 401 Unauthorized",
            "extensions sync failed: invalid_grant",
            "fetching remotes failed: 401 Unauthorized",
            "cannot access repositories: unauthenticated",
            "mcp_server returned 401 Unauthorized",
            "github_token expired or revoked",
            "gitlab_auth: invalid_grant",
            "plugin_host: not signed in",
            "extension_registry: 401 Unauthorized",
            "remote_origin: unauthenticated",
            "repository_sync: expired or revoked",
            "MCP_SERVER_2: 401 Unauthorized",
            "GITHUB_TOKEN: invalid_grant",
            "git-credential: 401 Unauthorized",
            "https credentials rejected: 401 Unauthorized",
        )
        for line in cases:
            with self.subTest(line=line):
                self.assertEqual(S.classify_error(line), "error")
        # 即使额外文字没有已知服务名，泛用报错也不能和它一道证明主账号失效。
        for note, direct in (("digital signature", "401 Unauthorized"),
                             ("legitimate response", "Token expired or revoked")):
            with self.subTest(control=note):
                self.assertEqual(S.classify_error(f"{note}: {direct}"), "error")
                self.assertEqual(S.classify_error(f"{note}\n{direct}"), "error")
                self.assertEqual(S.classify_error(direct), "auth")

    def test_ansi_colored_lines_classify_other_service_and_main_auth_correctly(self):
        # 带 ANSI 颜色的别的服务行（尤其转义序列以 m 结尾紧挨着词首，不去转义就会破坏词边界）
        other_colored = (
            "\x1b[31mfailed to load plugins: 401 Unauthorized\x1b[0m",
            "\x1b[31mplugins\x1b[0m: 401 Unauthorized",
            "\x1b[1;33mextensions\x1b[0m: invalid_grant",
            "\x1b[31mremotes\x1b[0m: not signed in",
            "\x1b[38;5;196mrepositories\x1b[0m: unauthenticated",
            "\x1b[31mmcp_server\x1b[0m: \x1b[1;31m401 Unauthorized\x1b[0m",
            "\x1b[31mgithub_token\x1b[0m expired or revoked",
        )
        for line in other_colored:
            with self.subTest(other=line):
                self.assertEqual(S.classify_error(line), "error")

        # 带 ANSI 颜色的 agy 主账号失效行仍必须判 auth
        auth_colored = (
            f"\x1b[31m{REAL_USAGE_EXPIRED}\x1b[0m",
            f"\x1b[31m{REAL_USAGE_REVOKED}\x1b[0m",
            f"\x1b[31m{REAL_STATUS_EXPIRED}\x1b[0m",
            "\x1b[31mnot signed in\x1b[0m",
            "\x1b[31minvalid_grant\x1b[0m",
            "\x1b[31m401\x1b[0m \x1b[1mUnauthorized\x1b[0m",
        )
        for line in auth_colored:
            with self.subTest(auth=line):
                self.assertEqual(S.classify_error(line), "auth")

        # 多行：只有服务标签和模糊信号 → error；夹着一行直接主账号失效 → auth。
        self.assertEqual(S.classify_error("\x1b[31mplugins\x1b[0m: 401 Unauthorized\nmcp_server: invalid_grant"), "error")
        self.assertEqual(S.classify_error("failed to load plugins: 401 Unauthorized\n" + REAL_USAGE_REVOKED), "auth")

    def test_three_real_agy_main_account_sentences_still_classify_as_auth(self):
        for s in (REAL_USAGE_EXPIRED, REAL_USAGE_REVOKED, REAL_STATUS_EXPIRED):
            with self.subTest(s=s):
                self.assertEqual(S.classify_error(s), "auth")
                self.assertEqual(S.classify_error(f"\x1b[31m{s}\x1b[0m"), "auth")

    def test_e2e_current_account_plugin_401_does_not_switch_or_mark_broken(self):
        """端到端：当前号 usage 报错「failed to load plugins: 401 Unauthorized」（纯文本及带 ANSI 颜色）时，
        自动切换不换号、不标失效、不去查候选。"""
        self.write_config(others_ttl=0, min_dwell=0)
        self.set_quota(**{A: {"gemini-weekly": 0.9}})
        for label, stderr in (
            ("plain", "failed to load plugins: 401 Unauthorized\n"),
            ("ansi", "\x1b[31mfailed to load plugins: 401 Unauthorized\x1b[0m\n"),
        ):
            with self.subTest(label=label):
                self.set_behavior({"per_email": {B: {"usage_stderr": stderr, "usage_exit_code": 1}}})
                self.backdate(0, 1)
                self.clear_calls()
                live = dict(self.live_files())
                b_files = dict(self.acct(1)["files"])
                r = self.run_raw("auto", "--once")
                self.assertEqual((r.returncode, r.stderr), (0, ""), r.stdout)
                self.assertIn("不动", r.stdout)
                self.assertNotIn("已切换", r.stdout)
                self.assertNotIn("登录失效", r.stdout)
                self.assertEqual(self.live_email(), B)
                self.assertEqual(self.live_files(), live)
                self.assertEqual(self.home_calls(), [USAGE])
                self.assertEqual(self.iso_calls(), [], "当前号不是登录失效，不该去查别的号")
                b = self.acct(1)
                self.assertEqual(b["last_kind"], "other")
                self.assertIs(b["check_ok"], False)
                self.assertNotIn("broken", b)
                self.assertEqual(b["files"], b_files)
                self.assertIn("failed to load plugins: 401 Unauthorized", b["last_error"])
                self.assertNotIn("last_txn", self.pool())
                self.assertNotIn("last_switch_at", self.pool())
                self.assertFalse(self.journal_exists())
                self.assert_no_leftover_dirs()

        # 对照：同一摆法下换成带颜色的真 agy 主账号失效原文，确实会标失效并换到 #1 a
        self.set_behavior({"per_email": {B: {"usage_stderr": f"\x1b[31m{REAL_USAGE_REVOKED}\x1b[0m\n",
                                             "usage_exit_code": 1}}})
        self.backdate(0, 1)
        self.clear_calls()
        r = self.run_raw("auto", "--once")
        self.assertEqual((r.returncode, r.stderr), (0, ""), r.stdout)
        self.assertIn("登录失效", r.stdout)
        self.assertIn(f"已切换到 #1 {A}", r.stdout)
        self.assertEqual(self.live_email(), A)
        self.assertIs(self.acct(1).get("broken"), True)
        self.assertEqual(self.acct(1)["last_kind"], "auth")
        self.assertTrue(self.pool().get("last_txn"))
        self.assertFalse(self.journal_exists())


if __name__ == "__main__":
    unittest.main()
