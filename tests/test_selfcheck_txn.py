"""第一遍自查那一批修正里「切换事务」这一半的回归测试（docs/PLAN-0.5.md 第一节、第八、九节）：
撤回（_rollback）、do_switch 的打断与收尾、清记录（clear_journal）、读记录与 recover 的说明。

约定和别的测试文件一样：每个用例一个临时 HOME、假 agy（tests/fake_agy.py），不碰真实登录。
断言是照规矩写的（PLAN-0.5 第一节的表、「结果」的定义、三种异常、recover 的说明），不是照代码现状写的。

用到的两种现场形状（两种都要测）：
- a→b：两个号都在老文件名下，各有自己的 credential-user-scope，内容不同（seed_ab）。
- a→u：a 是老登录 + scope；u 是新版登录，没有 scope、多一个空的 session 文件（TxnBase.seed_au）。

「别的程序插手」一律在本进程里包住某个函数注入，并断言注入确实发生过；真子进程 + 真信号只留两条
（F 类的 SIGINT、H 类的 SIGTERM），都是等假 agy 留下记号再发信号，不靠算时间。
"""
from __future__ import annotations

import base64
import contextlib
import io
import json
import os
import signal
import subprocess
import sys
import time
import unittest
from unittest import mock

HERE = os.path.dirname(os.path.abspath(__file__))
if HERE not in sys.path:
    sys.path.insert(0, HERE)

import crashkit  # noqa: E402
from test_agyswap import A, AGYSWAP, B, C, FAKE, LEGACY, SCOPE, SESSION, UNIFIED, S, cred  # noqa: E402
from test_review2 import Review2Base  # noqa: E402
from test_round3 import U, TxnBase  # noqa: E402

DEEP_JSON = "[" * 100000 + "]" * 100000  # 十万层嵌套：json 解析会抛 RecursionError
JUNK = "{这不是一份认得出的令牌"


def newer(content: str, tag: str = "+refreshed-by-old-session") -> str:
    """同一次登录（刷新令牌不变）、访问令牌更新过的令牌文件：还开着的旧会话自己刷新之后写回来的样子。"""
    c = json.loads(content)
    c["token"]["access_token"] += tag
    return json.dumps(c)


def b64(data: bytes | str) -> dict:
    if isinstance(data, str):
        data = data.encode("utf-8")
    return {"b64": base64.b64encode(data).decode("ascii")}


SLOW_AGY = r'''#!{python}
# 包一层假 agy：照常跑完（该写的文件都写完、该说的话都说完）之后，如果这一次是「在现场、以 {email} 的身份
# 跑 {sub} 子命令」，就放一个记号文件、然后一直等到被杀（或者调它的进程没了）。用来把信号准准地送进这次 agy 调用里，
# 不靠算时间；在临时目录里的调用（隔离查询）不受影响。
import json, os, runpy, sys, time
FAKE, HOME, FLAG = {fake!r}, {home!r}, {flag!r}
argv = sys.argv[1:]
sys.argv = [FAKE, *argv]
rc = 0
try:
    runpy.run_path(FAKE, run_name="__main__")
except SystemExit as e:
    rc = e.code or 0
sys.stdout.flush()
sys.stderr.flush()
if os.environ.get("HOME") == HOME and argv[:1] == [{sub!r}]:
    who = None
    for name in ("antigravity-oauth-token-unified", "antigravity-oauth-token"):
        try:
            with open(os.path.join(HOME, ".gemini", "antigravity-cli", name), encoding="utf-8") as f:
                who = json.load(f).get("id_token_email")
            break
        except (OSError, ValueError):
            continue
    if who == {email!r}:
        open(FLAG, "w").close()
        parent, deadline = os.getppid(), time.time() + 120
        while time.time() < deadline and os.getppid() == parent:
            time.sleep(0.05)
sys.exit(rc)
'''


class LoopWentOn(BaseException):
    """常驻的自动切换本该退出，却走到了「睡到下一轮」。"""


class TxnCheckBase(Review2Base, TxnBase):
    """Review2Base（假 agy 的行为开关）+ TxnBase（seed_au / crashed / assert_back_to）。"""

    # ---- 布置
    def save_live(self):
        rc, _out, err = self.call("save")
        self.assertEqual(rc, 0, err)

    def seed_ab(self):
        """现场：a 的老登录 + scope "A-scope"；池：#1 a、#2 b（老登录 + scope "B-scope"），都验证过。
        返回 (切换前的现场, 池里 b 的那组文件)。"""
        self.set_live(cred(A))
        self.put(SCOPE, "A-scope")
        self.save_live()
        self.set_live(cred(B))
        self.put(SCOPE, "B-scope")
        self.save_live()
        self.assertEqual(self.emails(), [A, B])
        before, target = dict(self.acct(0)["files"]), dict(self.acct(1)["files"])
        S.apply_exact(self.home, before)
        self.assertEqual((before[SCOPE], target[SCOPE]), ("A-scope", "B-scope"))
        self.assertEqual(self.live_files(), before)
        return before, target

    def seed_abc(self):
        """池：#1 a（scope "A-scope"）、#2 b（scope "B-scope"）、#3 c（没有 scope），都验证过；现场登录着 a。
        额度：b 比 c 多（自动切换先挑 b）。返回切换前的现场。"""
        self.set_quota(**{B: {"gemini-weekly": 0.9}, C: {"gemini-weekly": 0.6}})
        for email, scope in ((A, "A-scope"), (B, "B-scope"), (C, None)):
            self.set_live(cred(email))
            if scope is None:
                os.unlink(self.path(SCOPE))
            else:
                self.put(SCOPE, scope)
            self.save_live()
        self.assertEqual(self.emails(), [A, B, C])
        before = dict(self.acct(0)["files"])
        S.apply_exact(self.home, before)
        self.assertEqual(self.live_files(), before)
        return before

    def stable_tokens(self, **more):
        """假 agy 查额度时不刷新令牌：现场、池、切换记录可以逐字节对照。"""
        self.set_behavior({"refresh_on_usage": False, **more})

    # ---- 观察
    def list_json(self) -> dict:
        return json.loads(self.run_swap("list", "--json").stdout)

    def counts(self) -> tuple[int, int]:
        """假 agy 在现场被调用的次数：(usage, login --status)。"""
        calls = self.home_calls() if os.path.exists(self.calls) else []
        return (sum(1 for c in calls if c[:2] == ["usage", "--json"]),
                sum(1 for c in calls if c[:2] == ["login", "--status"]))

    def assert_uncommitted(self):
        pool = self.pool()
        self.assertNotIn("last_txn", pool, "没提交的切换不能在池里留下编号")
        self.assertNotIn("last_switch_at", pool, "没提交的切换不能在池里留下「换过号」的时间")

    # ---- 注入
    def after_live_call(self, func_name: str, when, act):
        """包住 S.<func_name>（login_status / query_usage）：真函数在现场跑完之后，when() 为真就做一次 act()。
        只做一次。返回 (patcher, hits)；hits 里是注入那一刻、动手之前的现场。"""
        real = getattr(S, func_name)
        hits = []

        def wrapped(h=None):
            res = real(h)
            if h is None and not hits and when():
                hits.append(self.live_files())
                act()
            return res

        return mock.patch.object(S, func_name, wrapped), hits

    def before_rollback(self, act):
        """包住 S._rollback：它看现场之前，别的程序先插一手（只插一次）。返回 (patcher, hits)。"""
        real = S._rollback
        hits = []

        def wrapped(j, skip=(), seen=None):
            if not hits:
                hits.append(self.live_files())
                act()
            return real(j, skip=skip, seen=seen)

        return mock.patch.object(S, "_rollback", wrapped), hits

    def signal_inside_agy_call(self, argv: list, sub: str, email: str, sig: int, check=None):
        """起一个真的 agyswap 子进程；等它在现场以 email 的身份调完 agy 的 sub 子命令、agy 还没返回的那一刻
        （假 agy 外面包的那一层会留下记号文件然后等着），先跑 check()，再给 agyswap 发信号 sig。
        返回 (退出码, 标准输出, 标准错误)。"""
        slow, flag = os.path.join(self.home, "slow_agy.py"), os.path.join(self.home, "slow_agy.flag")
        with open(slow, "w", encoding="utf-8") as f:
            f.write(SLOW_AGY.format(python=sys.executable, fake=FAKE, home=self.home, flag=flag, sub=sub, email=email))
        os.chmod(slow, 0o755)

        def default_signals():  # 测试要是在后台跑，SIGINT 可能是被忽略着继承下来的：让子进程按默认方式处理
            signal.signal(signal.SIGINT, signal.SIG_DFL)
            signal.signal(signal.SIGTERM, signal.SIG_DFL)

        proc = subprocess.Popen([sys.executable, AGYSWAP, *argv], env=dict(self.env, AGYSWAP_AGY=slow),
                                stdin=subprocess.DEVNULL, stdout=subprocess.PIPE, stderr=subprocess.PIPE, text=True,
                                start_new_session=True, preexec_fn=default_signals)
        try:
            deadline = time.monotonic() + 120
            while not os.path.exists(flag):
                if proc.poll() is not None:
                    out, err = proc.communicate()
                    self.fail(f"还没等到那次 agy 调用，agyswap 就退出了（rc={proc.returncode}）：\n{out}\n{err}")
                self.assertLess(time.monotonic(), deadline, "120 秒都没等到假 agy 留下记号")
                time.sleep(0.02)
            if check:
                check()
            os.kill(proc.pid, sig)
            out, err = proc.communicate(timeout=120)
        finally:
            with contextlib.suppress(ProcessLookupError, PermissionError):
                os.killpg(proc.pid, signal.SIGKILL)  # 连同还等着的假 agy 一起收掉，不留进程
            proc.wait(timeout=10)
            for stream in (proc.stdout, proc.stderr):
                if stream is not None and not stream.closed:
                    stream.close()
        return proc.returncode, out, err

    def switch(self, idx: int, **kw):
        """直接调 do_switch（拿着池锁、用刚读的池和现场）。返回 (结果, 说过的话)。"""
        said = []
        with S.pool_lock():
            res = S.do_switch(S.load_pool(), idx, self.live_files(), say=said.append, **kw)
        return res, said

    def interrupted_use(self, stop):
        """Ctrl-C 走入口检查 130；SystemExit 必须是原来那个异常，保留退出码。"""
        if isinstance(stop, KeyboardInterrupt):
            rc, out, err = self.call("use", "2")
            self.assertEqual(rc, 130, out + err)
            return rc, out, err
        out, err = io.StringIO(), io.StringIO()
        with contextlib.redirect_stdout(out), contextlib.redirect_stderr(err), self.assertRaises(SystemExit) as cm:
            S.main(["use", "2"])
        self.assertIs(cm.exception, stop)
        return stop.code, out.getvalue(), err.getvalue()

    def rollback(self, j, **kw):
        with S.pool_lock():
            return S._rollback(j, **kw)


# ======================================================================== A. 令牌是切换前那个号、附属文件却是目标的

class BeforeTokensWithTargetAuxTest(TxnCheckBase):
    """PLAN 第一节「撤回」：现场令牌全是切换前那次登录（before）时，附属文件也要逐个看 ——
    等于目标那份而不等于切换前那份的，是这次切换放的，改回去。两种触发、两种形状。
    结局都必须是：现场附属文件回到切换前的、池里原号的记录没被换成目标的附属文件、切换记录清掉。"""

    def _assert_original_record_is_clean(self, expect_files: dict):
        """下一条命令（list 会查额度、把现场收进池）之后，原号在池里的那组文件还是它自己的。"""
        data = self.list_json()
        self.assertEqual(data["active"], A)
        self.assertEqual(data["warnings"], [], "已经了结的切换不该再留下任何提示")
        self.assertEqual(self.acct(0)["files"], expect_files, "目标的附属文件绝不能进原号的池记录")
        self.assertEqual(self.live_files(), expect_files)
        self.assertFalse(self.journal_exists())

    # ---- 触发一：验证目标的那几秒里，旧会话把原号的令牌写了回来
    def test_a1_ab_old_session_writes_token_back_while_target_is_verified(self):
        before, target = self.seed_ab()
        self.stable_tokens()
        b_rec = self.acct(1)
        patch, hits = self.after_live_call("login_status", lambda: self.live_email() == B,
                                           lambda: self.put(LEGACY, before[LEGACY]))  # 旧会话只写令牌文件
        self.clear_calls()
        with patch:
            rc, out, err = self.call("use", "2")
        self.assertEqual(hits, [target], "注入要发生在目标整组（令牌 + scope）都放进现场之后")
        self.assertEqual(rc, 1)
        self.assertNotIn("已切换到", out + err)
        self.assertIn("别的程序", err, "要照实说是和别的程序撞上了")
        self.assertNotIn("agyswap recover", err, "能撤干净，不该卡住")
        self.assertEqual(self.counts(), (1, 1), "切走前查一次原号、验证目标时问一次 agy，发现现场变了就停")
        self.assertEqual(self.live_files(), before, "b 的 scope 是这次切换放的：令牌回到 a 了，它也得改回 a 的")
        self.assertFalse(self.journal_exists())
        self.assertEqual(self.acct(0)["files"], before)
        self.assert_pending_target(1, b_rec)
        self._assert_original_record_is_clean(before)

    def test_a2_au_old_session_writes_token_back_while_target_is_verified(self):
        before, target = self.seed_au()
        self.stable_tokens()
        u_rec = self.acct(1)

        def old_session():  # 旧会话把 a 写回老文件名，u 的新版令牌被它拿走；session / scope 它不管
            self.put(LEGACY, before[LEGACY])
            os.unlink(self.path(UNIFIED))

        patch, hits = self.after_live_call("login_status", lambda: self.live_email() == U, old_session)
        self.clear_calls()
        with patch:
            rc, out, err = self.call("use", "2")
        self.assertEqual(hits, [target])
        self.assertEqual(rc, 1)
        self.assertEqual(self.counts(), (1, 1))
        self.assertNotIn("已切换到", out + err)
        self.assertNotIn("agyswap recover", err)
        self.assertEqual(self.live_files(), before, "u 的空 session 要拿走，a 的 scope 要放回来")
        self.assertFalse(self.exists(SESSION))
        self.assertEqual(self.read(SCOPE), "A-scope")
        self.assertFalse(self.journal_exists())
        self.assertEqual(self.acct(0)["files"], before)
        self.assert_pending_target(1, u_rec)
        self._assert_original_record_is_clean(before)

    def test_a3_ab_old_session_writes_a_refreshed_token_back(self):
        """旧会话写回来的是它刷新过的令牌（比快照新）：令牌留着现场这份不盖，scope 照样改回切换前的。"""
        before, target = self.seed_ab()
        self.stable_tokens()
        a_newer = newer(before[LEGACY])
        patch, hits = self.after_live_call("query_usage", lambda: self.live_email() == B,
                                           lambda: self.put(LEGACY, a_newer))
        with patch:
            rc, out, err = self.call("use", "2")
        self.assertEqual(hits, [target])
        self.assertEqual(rc, 1)
        self.assertNotIn("已切换到", out + err)
        self.assertNotIn("已恢复到切换前", err, "现场留着的是 a 自己更新的那份，不是逐字节的切换前，不能说「已恢复到」")
        self.assertIn(A, err)
        expect = {LEGACY: a_newer, SCOPE: "A-scope"}
        self.assertEqual(self.live_files(), expect)
        self.assertFalse(self.journal_exists())
        self.assert_uncommitted()
        self._assert_original_record_is_clean(expect)

    def test_a4_au_old_session_writes_only_its_own_file(self):
        """旧会话只写了老文件名（u 的新版令牌还在）：现场是切了一半的样子，照样逐个文件撤干净。"""
        before, target = self.seed_au()
        self.stable_tokens()
        patch, hits = self.after_live_call("login_status", lambda: self.live_email() == U,
                                           lambda: self.put(LEGACY, before[LEGACY]))
        u_rec = self.acct(1)
        self.clear_calls()
        with patch:
            rc, _out, err = self.call("use", "2")
        self.assertEqual(hits, [target])
        self.assertEqual(rc, 1)
        self.assertEqual(self.counts(), (1, 1))
        self.assertNotIn("agyswap recover", err)
        self.assertEqual(self.live_files(), before)
        self.assertFalse(self.journal_exists())
        self.assertEqual(self.acct(0)["files"], before)
        self.assert_pending_target(1, u_rec)
        self._assert_original_record_is_clean(before)

    # ---- 触发二：recover --restore 放回令牌之后、放回附属文件之前断掉
    def test_a5_ab_restore_dies_between_tokens_and_aux_files(self):
        before, target = self.seed_ab()
        self.stable_tokens()
        self.make_journal(before, B, target)
        S.apply_exact(self.home, target)
        r = crashkit.run_and_exit_at(["recover", "--restore"], self.env, "atomic_write",
                                     match_path=self.path(SCOPE), when="before")
        self.assertEqual(r.returncode, 77, f"没有死在写 scope 之前：{r.stdout}\n{r.stderr}")
        half = {LEGACY: before[LEGACY], SCOPE: "B-scope"}
        self.assertEqual(self.live_files(), half, "断在半路：a 的令牌放回了，scope 还是 b 的")
        self.assertTrue(self.journal_exists())
        self.assertEqual(S.live_kind(half, before, target), "before")

        data = self.list_json()  # 下一次运行
        self.assertTrue(any("不算数" in w and f"已恢复到切换前的 {A}" in w for w in data["warnings"]), data["warnings"])
        self.assertEqual(data["active"], A)
        self.assertEqual(self.live_files(), before, "b 的 scope 不能留在 a 的令牌旁边")
        self.assertFalse(self.journal_exists())
        self.assertEqual(self.acct(0)["files"], before, "这一次 list 查完额度会把现场收进池：收进去的必须是 a 自己的 scope")
        self.assert_uncommitted()

    def test_a6_au_restore_dies_between_tokens_and_aux_files(self):
        before, target = self.seed_au()
        self.stable_tokens()
        self.make_journal(before, U, target)
        S.apply_exact(self.home, target)
        r = crashkit.run_and_exit_at(["recover", "--restore"], self.env, "os.unlink",
                                     match="-unified-session", when="before")
        self.assertEqual(r.returncode, 77, f"没有死在拿走 session 之前：{r.stdout}\n{r.stderr}")
        half = {LEGACY: before[LEGACY], SESSION: ""}
        self.assertEqual(self.live_files(), half, "断在半路：a 的令牌放回了，u 的 session 还在、a 的 scope 还没回来")
        self.assertTrue(self.journal_exists())

        rc, out, err = self.call("recover")  # 下一次运行：不带参数的 recover 先让自动的办法试，能了结就返回 0
        self.assertEqual(rc, 0, err)
        self.assertIn("不算数", out)
        self.assertIn(f"已恢复到切换前的 {A}", out)
        self.assertEqual(self.live_files(), before)
        self.assertFalse(self.journal_exists())
        data = self.list_json()
        self.assertEqual(data["active"], A)
        self.assertEqual(self.acct(0)["files"], before)
        self.assertNotIn(SESSION, self.acct(0)["files"], "u 的 session 不能记到 a 头上")
        self.assert_uncommitted()

    def test_a7_rollback_reports_restored_only_after_putting_aux_back(self):
        """直接调 _rollback 看结果：两种形状都是「做完之后逐字节等于切换前」→ restored。"""
        for seed, temail in ((self.seed_ab, B), (self.seed_au, U)):
            with self.subTest(target=temail):
                before, target = seed()
                j = self.make_journal(before, temail, target)
                S.apply_exact(self.home, target)
                S._run_ops(self.home, [(LEGACY, before[LEGACY]), (UNIFIED, None)], None)  # 令牌回到 a，别的没动
                self.assertNotEqual(self.live_files(), before)
                out = self.rollback(j)
                self.assertEqual(out.kind, "restored")
                self.assertEqual(self.live_files(), before)
                self.assertFalse(self.journal_exists())
                os.unlink(self.pool_path)  # 下一轮 subTest 重新布置

    # ---- 同一个触发的另一种样子：旧会话写回令牌的那一次 agy 调用里，agy 还以目标身份改写了 scope
    BY_AGY = "b 登录期间 agy 改写的 scope"

    def _old_session_writes_back_during_the_call_in_which_agy_rewrote_scope(self):
        """a→b。验证目标时查额度的那一次 agy 调用里：agy 以 b 的身份改写了 scope（假 agy 的 write_scope_on_usage），
        调用还没返回、我们还没来得及核对，旧会话就把 a 的令牌原样写了回来。
        现场 = a 的令牌（和切换前一个字节不差）+ 一份「b 登录期间写的」scope，它既不是切换前的、也不是池里 b 的那份。"""
        before, _target = self.seed_ab()
        self.stable_tokens(per_email={B: {"write_scope_on_usage": self.BY_AGY}})
        patch, hits = self.after_live_call("query_usage", lambda: self.live_email() == B,
                                           lambda: self.put(LEGACY, before[LEGACY]))
        self.clear_calls()
        pool_at_switch = []
        write = S.write_journal

        def capture(j):
            if not pool_at_switch:  # 原号切走前的正常记账已经做完，之后这份池不能再变
                pool_at_switch.append(self.pool_bytes())
            write(j)

        with patch, mock.patch.object(S, "write_journal", capture):
            rc, out, err = self.call("use", "2")
        self.assertEqual(pool_at_switch, [self.pool_bytes()])
        self.assertEqual(self.counts(), (2, 1))
        return before, hits, rc, out, err

    def test_a8_scope_rewritten_by_agy_as_target_then_token_written_back_setup_holds(self):
        """确认注入发生在目标改完 scope、调用方尚未核对的窗口。"""
        before, hits, rc, out, err = self._old_session_writes_back_during_the_call_in_which_agy_rewrote_scope()
        self.assertEqual(len(hits), 1)
        self.assertEqual(hits[0][SCOPE], self.BY_AGY)
        self.assertEqual(json.loads(hits[0][LEGACY])["id_token_email"], B)
        self.assertEqual(rc, 1)
        self.assertNotIn("已切换到", out + err)
        self.assertEqual(self.read(LEGACY), before[LEGACY], "a 的令牌不能动")
        self.assert_uncommitted()

    def _assert_stuck_until_restore(self, before, live):
        """换进程后没有 seen；list 也不能把目标的附属文件记给原号。"""
        self.assertEqual(self.live_files(), live)
        j = self.read_journal()
        self.assertEqual((j["step"], j["before"], j["target_files"]), (2, before, self.acct(1)["files"]))
        self.assertNotIn("undone", j)
        self.assertEqual(self.acct(0)["files"], before)
        pool = self.pool_bytes()
        self.clear_calls()
        r = self.run_raw("list")
        self.assertEqual(r.returncode, 1, r.stderr)
        self.assertIn(os.path.basename(SCOPE), r.stderr)
        self.assertEqual(self.live_files(), live)
        j = self.assert_hold(j, SCOPE)
        self.assertEqual(self.pool_bytes(), pool)
        rc, out, err = self.call("recover")
        self.assertEqual(rc, 1, err)
        self.assertIn(os.path.basename(SCOPE), out)
        self.assertIn("分不清", out)
        self.assertEqual(self.live_files(), live)
        self.assertEqual(self.read_journal(), j)
        self.assertEqual(self.pool_bytes(), pool)
        self.run_swap("recover", "--restore")
        self.assertEqual(self.live_files(), before)
        self.assertFalse(self.journal_exists())
        self.assertEqual(self.pool_bytes(), pool)
        self.assertEqual(self.agy_calls(), [])
        self.assert_uncommitted()

    def test_a9_scope_rewritten_by_agy_as_target_must_not_end_up_in_the_original_record(self):
        before, hits, rc, out, err = self._old_session_writes_back_during_the_call_in_which_agy_rewrote_scope()
        self.assertEqual(hits, [{**self.acct(1)["files"], SCOPE: self.BY_AGY}])
        self.assertEqual(rc, 1)
        self.assertIn(os.path.basename(SCOPE), err)
        self.assertIn("agyswap recover", err)
        self.assertNotIn("已恢复", out + err)
        self._assert_stuck_until_restore(before, {**before, SCOPE: self.BY_AGY})

    def test_a10_crash_after_target_usage_then_original_token_returns(self):
        before, target = self.seed_ab()
        self.stable_tokens(per_email={B: {"write_scope_on_usage": self.BY_AGY}})
        self.clear_calls()
        r = crashkit.run_and_exit_at(["use", "2"], self.env, "query_usage", nth=2, when="after")
        self.assertEqual(r.returncode, 77, r.stderr)
        self.assertEqual(self.counts(), (2, 1))
        self.assertEqual(self.live_files(), {**target, SCOPE: self.BY_AGY})
        self.put(LEGACY, before[LEGACY])
        self._assert_stuck_until_restore(before, {**before, SCOPE: self.BY_AGY})

    def test_a11_restore_dies_before_overwriting_rewritten_scope(self):
        before, target = self.seed_ab()
        self.make_journal(before, B, target)
        S.apply_exact(self.home, {**target, SCOPE: self.BY_AGY})
        r = crashkit.run_and_exit_at(["recover", "--restore"], self.env, "atomic_write",
                                     match_path=self.path(SCOPE), when="before")
        self.assertEqual(r.returncode, 77, r.stderr)
        self._assert_stuck_until_restore(before, {**before, SCOPE: self.BY_AGY})


# ======================================================================== B. before 时附属文件既不是切换前的、也不是目标的

class BeforeTokensWithOwnAuxTest(TxnCheckBase):
    """令牌回到原号不能证明附属文件归它。相同现场分别配上碰过、没碰过的进度。"""

    def _check_aux(self, before, email, target, live, full_step, token_steps):
        S.apply_exact(self.home, live)
        pool = self.pool_bytes()
        self.clear_calls()
        for step, kind in ((full_step, "stuck"), (token_steps, "settled")):
            with self.subTest(step=step):
                j = self.make_journal(before, email, target, step=step)
                result = self.rollback(j)
                self.assertEqual(result.kind, kind)
                self.assertEqual(self.live_files(), live)
                self.assertEqual(self.journal_exists(), kind == "stuck")
                if kind == "stuck":
                    self.assertEqual(self.read_journal(), j)
                    rc, out, err = self.call("list", "--json")
                    self.assertEqual(rc, 1, err)
                    self.assertNotIn("已恢复", out + err)
                    self.assertEqual(self.read_journal(), j)
                self.assertEqual(self.live_files(), live)
                self.assertEqual(self.pool_bytes(), pool)
                self.assertEqual(self.agy_calls(), [])
        self.make_journal(before, email, target, step=token_steps)
        data = self.list_json()
        self.assertTrue(any("不算数" in w for w in data["warnings"]), data["warnings"])
        self.assertFalse(any("已恢复到切换前" in w for w in data["warnings"]), data["warnings"])
        self.assertEqual(data["active"], A)
        self.assertEqual(self.live_files(), live)
        self.assertFalse(self.journal_exists())
        self.assert_uncommitted()

    def test_b1_ab_own_scope_change_is_left_alone(self):
        before, target = self.seed_ab()
        self.stable_tokens()
        live = {LEGACY: before[LEGACY], SCOPE: "a 自己后来写的 scope"}
        self._check_aux(before, B, target, live, 2, 1)

    def test_b2_au_own_aux_changes_are_left_alone(self):
        before, target = self.seed_au()
        self.stable_tokens()
        live = {LEGACY: before[LEGACY], SCOPE: "a 自己后来写的 scope", SESSION: "a 自己的 session"}
        self._check_aux(before, U, target, live, 4, 2)

    def test_b3_each_aux_file_is_judged_on_its_own(self):
        """一个附属文件是这次切换放的（等于目标那份）、另一个是原号自己改的：只改回前一个。"""
        before, target = self.seed_ab()
        j = self.make_journal(before, B, target)
        S.apply_exact(self.home, {LEGACY: before[LEGACY], SCOPE: "B-scope", SESSION: "a 自己的 session"})
        out = self.rollback(j)
        self.assertEqual(out.kind, "settled", "现场不是逐字节的切换前（多了 a 自己的 session），不能算 restored")
        self.assertEqual(self.live_files(), {LEGACY: before[LEGACY], SCOPE: "A-scope", SESSION: "a 自己的 session"})
        self.assertFalse(self.journal_exists())

    def test_b4_before_kind_checks_each_file_right_before_touching_it(self):
        """before 这一支要改两个附属文件（a→u：拿走 u 的 session、放回 a 的 scope）。改第二个之前别的程序刚写了它：
        停在半路、不覆盖、记录留着（stuck）；下一次仍分不清，不能清记录。"""
        before, target = self.seed_au()
        j = self.make_journal(before, U, target)
        S.apply_exact(self.home, {LEGACY: before[LEGACY], SESSION: ""})  # a 的令牌回来了，附属文件还是目标的样子
        real = S._read_known
        hits = []

        def read_known(h, rel):
            if h == self.home and rel == SCOPE and not hits and not self.exists(SESSION):
                hits.append({r: value for r in S.KNOWN_FILES if (value := real(h, r)[0]) is not None})
                self.put(SCOPE, "别的程序刚写的 scope")
            return real(h, rel)

        with mock.patch.object(S, "_read_known", read_known):
            out = self.rollback(j)
        self.assertEqual(hits, [{LEGACY: before[LEGACY]}], "注入发生在 session 已经拿走、scope 还没放回的那一刻")
        self.assertEqual(out.kind, "stuck")
        self.assertIn(os.path.basename(SCOPE), out.msg)
        left = {LEGACY: before[LEGACY], SCOPE: "别的程序刚写的 scope"}
        self.assertEqual(self.live_files(), left, "别的程序刚写的不能覆盖")
        self.assertTrue(self.journal_exists())

        disk = self.read_journal()
        self.assertEqual((disk["step"], disk["undone"]), (4, [SESSION, SCOPE]))
        out = self.rollback(disk)
        self.assertEqual(out.kind, "stuck")
        self.assertIn(os.path.basename(SCOPE), out.msg)
        self.assertEqual(self.live_files(), left)
        self.assertEqual(self.read_journal(), disk)


class JournalProgressTest(TxnCheckBase):
    """进度按设计给出的顺序独立列出，不能从被测的 switch_plan 推导期望值。"""

    def _step_zero(self, before, email, target, live):
        self.clear_calls()
        self.make_journal(before, email, target, step=0)
        S.apply_exact(self.home, live)
        pool = self.pool_bytes()
        results = []
        rollback = S._rollback

        def observe(j):
            out = rollback(j)
            results.append((j["step"], out.kind))
            return out

        with mock.patch.object(S, "_rollback", observe), mock.patch.object(S, "_run_ops", wraps=S._run_ops) as ops:
            rc, out, err = self.call("recover")
        self.assertEqual(rc, 0, out + err)
        self.assertEqual(results, [(0, "settled")])
        ops.assert_not_called()
        self.assertEqual(self.live_files(), live)
        self.assertFalse(self.journal_exists())
        self.assertEqual(self.pool_bytes(), pool)
        self.assertEqual(self.agy_calls(), [])

    def test_p1_step_zero_old_login_migrated_with_empty_session(self):
        before, target = self.seed_au()
        migrated = json.dumps({**json.loads(before[LEGACY]), "unified": True})
        self._step_zero(before, U, target, {UNIFIED: migrated, SESSION: "", SCOPE: before[SCOPE]})

    def test_p2_step_zero_scope_removed_by_someone_else(self):
        before, target = self.seed_au()
        self._step_zero(before, U, target, {LEGACY: before[LEGACY]})

    def test_p3_step_zero_one_of_two_logins_signed_out(self):
        a, u = self.seed_au()
        mixed = {**a, **u}
        for email, target in ((U, u), (B, {LEGACY: json.dumps(cred(B))})):
            with self.subTest(target=email):
                # 退掉的那份本来在计划中要拿走。分别覆盖原来带着目标、没带目标。
                self._step_zero(mixed, email, target, u if email == U else a)

    def test_p4_every_step_before_and_after_the_write(self):
        a, u = self.seed_au()
        b = {LEGACY: json.dumps(cred(B)), SCOPE: "B-scope"}
        self.clear_calls()
        pool = self.pool_bytes()
        for before, email, target, paths in (
            (a, B, b, [LEGACY, SCOPE]),
            (a, U, u, [UNIFIED, LEGACY, SESSION, SCOPE]),
            (u, A, a, [LEGACY, UNIFIED, SESSION, SCOPE]),
        ):
            self.assertEqual(S.switch_plan(before, target), [(r, target.get(r)) for r in paths])
            for k in range(1, len(paths) + 1):
                for done in (k - 1, k):
                    with self.subTest(target=email, step=k, done=done):
                        # 尚未轮到的附属文件也可以恰好被别人写成目标那样，不能多撤一步。
                        live, expected = dict(before), dict(before)
                        for rel in paths[:done]:
                            if rel in target:
                                live[rel] = target[rel]
                            else:
                                live.pop(rel)
                        for rel in paths[k:]:
                            if rel in (SESSION, SCOPE):
                                for files in (live, expected):
                                    if rel in target:
                                        files[rel] = target[rel]
                                    else:
                                        files.pop(rel, None)
                        S.apply_exact(self.home, live)
                        j = self.make_journal(before, email, target, step=k)
                        with mock.patch.object(S, "_run_ops", wraps=S._run_ops) as ops:
                            result = self.rollback(self.read_journal())
                        # 第一步放入目标令牌。它已经在场时，不能把未轮到的附件差异交给原号。
                        if done > 0 and expected != before:
                            self.assertEqual(result.kind, "stuck")
                            ops.assert_not_called()
                            self.assertEqual(self.live_files(), live)
                            self.assert_hold(j, *[r for r in (SESSION, SCOPE) if expected.get(r) != before.get(r)])
                        else:
                            self.assertEqual(result.kind, "restored" if expected == before else "settled")
                            self.assertEqual(self.live_files(), expected)
                            self.assertFalse(self.journal_exists())
                            writes = [op for call in ops.call_args_list for op in call.args[1]]
                            self.assertCountEqual(writes, [(r, before.get(r)) for r in paths[:done]])
                        self.assertEqual(self.pool_bytes(), pool)
                        self.assertEqual(self.agy_calls(), [])

    def test_p5_equal_files_are_never_in_the_plan(self):
        before, target = self.seed_ab()
        target[SCOPE] = before[SCOPE]
        self.assertEqual(S.switch_plan(before, target), [(LEGACY, target[LEGACY])])
        j = self.make_journal(before, B, target, step=1)
        live = {**target, SCOPE: "另一个程序的 scope"}
        S.apply_exact(self.home, live)
        pool = self.pool_bytes()
        self.clear_calls()
        with mock.patch.object(S, "_run_ops", wraps=S._run_ops) as ops:
            self.assertEqual(self.rollback(self.read_journal()).kind, "stuck")
        ops.assert_not_called()
        self.assertEqual(self.live_files(), live)
        self.assert_hold(j, SCOPE)
        self.assertEqual(self.pool_bytes(), pool)
        self.assertEqual(self.agy_calls(), [])

    def test_p6_no_step_means_all_planned_files_may_have_been_touched(self):
        before, target = self.seed_au()
        j = self.make_journal(before, U, target)
        del j["step"]
        self.write_raw_journal(json.dumps(j))
        S.apply_exact(self.home, target)
        self.run_swap("recover")
        self.assertEqual(self.live_files(), before)
        self.assertFalse(self.journal_exists())

    def _invalid_progress(self, **fields):
        before = {LEGACY: json.dumps(cred(A))}
        target = {LEGACY: json.dumps(cred(B))}
        self.make_journal(before, B, target, **fields)
        raw = self.journal_bytes()
        S.apply_exact(self.home, target)
        self.clear_calls()
        rc, out, err = self.call("recover")
        self.assertEqual(rc, 1, out + err)
        self.assertIn("不合格", err)
        self.assertEqual(self.live_files(), target)
        self.assertEqual(self.journal_bytes(), raw)
        self.assertEqual(self.agy_calls(), [])

    def test_p7_reject_invalid_step_or_undone(self):
        for step in (-1, 2, True, False, 1.0, "1", []):
            with self.subTest(step=step):
                self._invalid_progress(step=step)
        for undone in (None, LEGACY, [LEGACY, LEGACY], ["unknown"], [1]):
            with self.subTest(undone=undone):
                self._invalid_progress(undone=undone)

    # （当初标过 expectedFailure：load_journal 用 get 把显式 null 当成缺键，竟然撤回并清掉了记录。代码改对之后去掉了，现在是回归测试。）
    def test_p8_explicit_null_is_not_a_missing_step(self):
        self._invalid_progress(step=None)

    def test_p9_preexisting_target_only_touched_paths_count(self):
        a, u = self.seed_au()
        before = {**a, **u}
        # 只拿走了 a 的令牌，尚未动 scope；同一次 u 登录的令牌后来刷新过，原计划也不碰它。
        live = {**u, UNIFIED: newer(u[UNIFIED]), SCOPE: "别人写的"}
        j = self.make_journal(before, U, u, step=1)
        S.apply_exact(self.home, live)
        self.assertEqual(self.rollback(j).kind, "settled")
        self.assertEqual(self.live_files(), {**live, LEGACY: a[LEGACY]})
        self.assertFalse(self.journal_exists())


# ======================================================================== C. 切换前是两次登录混着

class MixedBeforeTest(TxnCheckBase):
    def test_c1_token_taken_away_by_this_switch_is_put_back(self):
        """现场是老文件名 A + 新版文件名 C 混着，切到 B；B 放入后旧会话把 A 写回老文件名。
        撤回时令牌全是切换前的（A），但被这次切换拿走的 C 在现场一份都不剩：要放回去。"""
        self.set_live(cred(B))
        self.save_live()
        b_rec = self.acct(0)
        a_text, c_text = json.dumps(cred(A)), json.dumps(cred(C, unified=True))
        before = {LEGACY: a_text, UNIFIED: c_text, SESSION: "", SCOPE: "混着时的 scope"}
        S.apply_exact(self.home, before)
        self.assertEqual(S.ident(before)[0], "mixed")
        self.stable_tokens()
        patch, hits = self.after_live_call("login_status", lambda: self.live_email() == B,
                                           lambda: self.put(LEGACY, a_text))
        self.clear_calls()
        with patch:
            rc, out, err = self.call("use", "1")
        self.assertEqual(hits, [dict(b_rec["files"])], "注入时现场只有 B：C 已经被这次切换拿走了")
        self.assertEqual(rc, 1)
        self.assertEqual(self.counts(), (0, 1))
        self.assertNotIn("已切换到", out + err)
        self.assertNotIn("agyswap recover", err)
        self.assertEqual(self.live_files(), before, "被这次切换拿走的 C（连同 session、scope）要放回去")
        self.assertFalse(self.journal_exists())
        self.assert_pending_target(0, b_rec)
        self.assertEqual(self.emails(), [B], "混着的现场不能被收进池")

    def test_c2_rollback_after_a_crash_puts_the_taken_token_back(self):
        """同样的现场，这次是进程没了之后下一次运行来撤（没有 seen）。结果逐字节等于切换前 → restored。"""
        a_text, c_text, b_text = json.dumps(cred(A)), json.dumps(cred(C, unified=True)), json.dumps(cred(B))
        before = {LEGACY: a_text, UNIFIED: c_text, SESSION: ""}
        j = self.make_journal(before, B, {LEGACY: b_text})
        S.apply_exact(self.home, {LEGACY: a_text})
        out = self.rollback(j)
        self.assertEqual(out.kind, "restored")
        self.assertEqual(self.live_files(), before)
        self.assertFalse(self.journal_exists())

    def test_c3_renamed_by_itself_is_not_put_back_again(self):
        """切换前那个号自己换了文件名（老 → 新版，同一次登录）：不算丢，不拿旧快照再放一份。"""
        before, target = self.seed_ab()
        j = self.make_journal(before, B, target)
        moved = json.loads(before[LEGACY])
        moved["unified"] = True
        live = {UNIFIED: json.dumps(moved), SCOPE: "A-scope"}
        S.apply_exact(self.home, live)
        self.assertEqual(S.live_kind(live, before, target), "before")
        out = self.rollback(j)
        self.assertEqual(out.kind, "settled", "文件名变了，不是逐字节的切换前")
        self.assertEqual(self.live_files(), live, "老文件名下不能再冒出一份旧快照")
        self.assertFalse(self.journal_exists())


# ======================================================================== D. restored / settled 的新定义

class RestoredMeansByteIdenticalTest(TxnCheckBase):
    """restored：做完之后现场和切换前逐字节一样 → Rejected，自动切换接着试下一个，这次失败记进池。
    settled：切换前那个号的令牌在现场比快照新 → Aborted，自动切换这一轮到此为止。"""

    def _b_turns_out_low(self):
        """b 放进现场、查额度的那一刻才发现它其实快用完了（池里缓存的数字还是够的）。"""
        real = S.query_usage
        hits = []

        def wrapped(h=None):
            if h is None and not hits and self.live_email() == B:
                hits.append(1)
                self.set_quota(**{A: {"gemini-5h": 0}, B: {"gemini-5h": 0.02, "gemini-weekly": 0.9},
                                  C: {"gemini-weekly": 0.6}})
            return real(h)

        return mock.patch.object(S, "query_usage", wrapped), hits

    def _low_a(self):
        before = self.seed_abc()
        self.stable_tokens()
        self.set_quota(**{A: {"gemini-5h": 0}, B: {"gemini-weekly": 0.9}, C: {"gemini-weekly": 0.6}})
        self.clear_calls()
        return before, S.load_config()[0]

    def test_d1_auto_tries_next_candidate_after_a_byte_identical_rollback(self):
        before, cfg = self._low_a()
        patch, hits = self._b_turns_out_low()
        with patch:
            msg = S.auto_cycle(cfg)
        self.assertEqual(hits, [1])
        self.assertEqual(msg.count(f"切到 #2 {B}"), 1, msg)
        self.assertIn(f"切到 #2 {B} 没成", msg)
        self.assertEqual(msg.count(f"已恢复到切换前的 {A}"), 1, msg)
        self.assertEqual(msg.count(f"已切换到 #3 {C}"), 1, msg)
        self.assertEqual(self.live_email(), C)
        self.assertEqual(self.live_files(), self.acct(2)["files"])
        self.assertNotIn(SCOPE, self.live_files(), "c 没有 scope：a / b 的都不能留在它旁边")
        self.assertEqual(self.counts(), (5, 2), "现场一共：查 a、[查 a、问 b、查 b]、[查 a、问 c、查 c]")
        b_rec = self.acct(1)
        self.assertEqual(b_rec["usage"]["buckets"]["gemini-5h"]["remaining"], 0.02, "b 这次查到的真实额度要记进池")
        self.assertEqual(self.acct(0)["files"], before)
        self.assertEqual(self.acct(1)["files"][SCOPE], "B-scope")
        self.assertFalse(self.journal_exists())
        self.assertRegex(self.pool()["last_txn"], r"^[0-9a-f]{16}$")

    def test_d2_auto_stops_the_round_when_the_previous_login_is_newer_than_the_snapshot(self):
        before, cfg = self._low_a()
        a_newer = newer(before[LEGACY])
        patch_q, low = self._b_turns_out_low()
        # b 被拒之后、撤回动手之前，旧会话把它刷新过的 a 写了回来
        patch_rb, hits = self.before_rollback(lambda: self.put(LEGACY, a_newer))
        with patch_q, patch_rb:
            msg = S.auto_cycle(cfg)
        self.assertEqual(low, [1])
        self.assertEqual(len(hits), 1)
        self.assertEqual(hits[0][SCOPE], "B-scope", "注入时 b 整组都在现场")
        self.assertIn(f"切到 #2 {B} 没成", msg)
        self.assertNotIn("已切换到", msg, "settled 之后这一轮到此为止，不能再去试 c")
        self.assertNotIn("已恢复到切换前", msg, "现场的 a 比快照新，不是逐字节的切换前")
        self.assertEqual(self.counts(), (3, 1), "现场只有：查 a、[查 a、问 b、查 b]；c 一次都不能碰")
        self.assertEqual(self.live_files(), {LEGACY: a_newer, SCOPE: "A-scope"},
                         "a 自己更新的令牌留着不盖；b 的 scope 是这次放的，改回 a 的")
        self.assertFalse(self.journal_exists())
        self.assert_uncommitted()

    def test_d3_do_switch_raises_aborted_not_rejected_when_only_settled(self):
        """直接调 do_switch。顺带看「seen」：验证期间 agy 以目标身份改写的 scope，令牌回到切换前之后也要改回去。"""
        before, target = self.seed_ab()
        self.stable_tokens(per_email={B: {"write_scope_on_usage": "b 登录期间 agy 改写的 scope"}})
        b_rec = self.acct(1)
        a_newer = newer(before[LEGACY])
        hits = []

        def accept(q):  # 目标查完、核对完之后才被拒；这时旧会话把刷新过的 a 写回来
            hits.append(self.live_files())
            self.put(LEGACY, a_newer)
            return "测试：这个目标不合要求"

        self.clear_calls()
        with self.assertRaises(S.Aborted) as cm:
            self.switch(1, accept=accept)
        self.assertEqual(self.counts(), (2, 1))
        self.assertEqual(len(hits), 1)
        self.assertEqual(hits[0][SCOPE], "b 登录期间 agy 改写的 scope", "agy 确实以目标身份改写过 scope")
        self.assertIn("测试：这个目标不合要求", str(cm.exception))
        self.assertNotIn("已恢复到切换前", str(cm.exception))
        self.assertEqual(self.live_files(), {LEGACY: a_newer, SCOPE: "A-scope"})
        self.assertFalse(self.journal_exists())
        self.assertEqual(self.acct(0)["files"], before)
        self.assert_pending_target(1, b_rec)

    def test_d4_do_switch_raises_rejected_and_records_the_failure_when_restored(self):
        before, target = self.seed_ab()
        self.stable_tokens()
        self.assertEqual(self.weekly(1), 0.75, "池里缓存的是存号时查到的数字")
        self.set_quota(**{B: {"gemini-weekly": 0.33}})  # b 现在的真实额度
        with self.assertRaises(S.Rejected) as cm:
            self.switch(1, accept=lambda q: "测试：这个目标不合要求")
        self.assertIn(f"已恢复到切换前的 {A}", str(cm.exception))
        self.assertIn("测试：这个目标不合要求", str(cm.exception))
        self.assertEqual(self.live_files(), before)
        self.assertFalse(self.journal_exists())
        self.assert_uncommitted()
        self.assertEqual(self.acct(1)["files"], target)
        self.assertEqual(self.weekly(1), 0.33, "这次查到的真实额度（只是不合要求）要照实记进池")
        self.assertTrue(self.acct(1)["check_ok"])
        self.assertEqual(self.acct(1)["last_kind"], "ok")
        self.assertEqual(self.acct(1)["live_rejects"], 1)
        self.assertIsNotNone(S._parse_time(self.acct(1)["live_rejected_at"]))

    # （当初标过 expectedFailure：do_switch 把认证错误也累加进了非认证连拒计数。代码改对之后去掉了，现在是回归测试。）
    def test_d5_auth_rejection_marks_broken_not_live_rejection(self):
        """PLAN 第四节：连拒计数只记非认证错误，明确失效走 broken。"""
        before, _ = self.seed_ab()
        self.stable_tokens()
        self.set_pooled(1, cred(B, access="BAD-token"))
        self.clear_calls()
        rc, out, err = self.call("use", "2")
        self.assertEqual(rc, 1, out + err)
        self.assertEqual(self.counts(), (1, 1))
        self.assertEqual(self.live_files(), before)
        self.assertFalse(self.journal_exists())
        self.assert_uncommitted()
        rec = self.acct(1)
        self.assertTrue(rec["broken"])
        self.assertEqual(rec["last_kind"], "auth")
        self.assertEqual(rec.get("live_rejects", 0), 0)
        self.assertIsNone(rec.get("live_rejected_at"))


# ======================================================================== E. 切换前的现场里本来就带着目标那次登录

class BeforeAlreadyHoldsTargetLoginTest(TxnCheckBase):
    """现场是 A（老文件名）+ C（新版）混着，use A。按「哪一次登录」分不出哪个文件归谁，只认逐字节。"""

    def _mixed_with_pooled_a(self):
        """池：#1 a（它的访问令牌已经被吊销，验证会失败）。现场：a 的同一次登录（内容比池里新）+ c 的新版登录。"""
        self.set_live(cred(A))
        self.put(SCOPE, "A-scope")
        self.save_live()
        self.set_pooled(0, cred(A, access="REVOKED-by-google"))  # 同一个刷新令牌：还是同一次登录
        target = dict(self.acct(0)["files"])
        before = {LEGACY: json.dumps(cred(A, access="现场这份比池里新")), UNIFIED: json.dumps(cred(C, unified=True)),
                  SESSION: "", SCOPE: "混着时的 scope"}
        S.apply_exact(self.home, before)
        self.assertEqual(S.ident(before)[0], "mixed")
        self.assertTrue(S.same_login({LEGACY: before[LEGACY]}, target))
        self.assertNotEqual(before[LEGACY], target[LEGACY])
        self.clear_calls()
        return before, target

    def test_e1_untouched_target_is_swapped_back_as_a_whole(self):
        before, target = self._mixed_with_pooled_a()
        rc, out, err = self.call("use", "1")
        self.assertEqual(rc, 1)
        self.assertEqual(self.counts(), (1, 1), "目标确实放进去验证过：问了一次 agy、查了一次额度")
        self.assertIn(f"切到 #1 {A} 没成", err)
        self.assertIn("已恢复到切换前", err)
        self.assertNotIn("agyswap recover", err, "现场和放进去的一模一样，不该卡住")
        self.assertNotIn("已切换到", out + err)
        self.assertEqual(self.live_files(), before, "整组换回切换前：A（现场那份）和 C 都在，session、scope 也回来")
        self.assertFalse(self.journal_exists())
        self.assert_uncommitted()
        a_rec = self.acct(0)
        self.assertEqual(a_rec["files"], target)
        self.assertTrue(a_rec["broken"], "这次验证失败（登录失效）要记进池")
        self.assertFalse(a_rec["check_ok"])
        (bak,) = self.leftovers("replaced-")
        self.assertEqual(self.backup(bak)["files"], before, "切走前混着的现场另存过一份")

    def test_e2_changed_during_verification_is_left_alone_and_stuck(self):
        before, target = self._mixed_with_pooled_a()
        c_again = newer(before[UNIFIED], "+c 的会话又写了一次")
        patch, hits = self.after_live_call("login_status", lambda: self.live_email() == A and not self.exists(UNIFIED),
                                           lambda: self.put(UNIFIED, c_again))
        with patch:
            rc, out, err = self.call("use", "1")
        self.assertEqual(hits, [target], "注入时现场正好是放进去的那一组")
        self.assertEqual(rc, 1)
        self.assertIn("agyswap recover", err)
        self.assertIn("别的程序改了", err, "没了结的提示里要带上这次为什么没成（验证时登录被别的程序改了）")
        self.assertNotIn("已切换到", out + err)
        stuck = dict(target, **{UNIFIED: c_again})
        self.assertEqual(self.live_files(), stuck, "现场和放进去的不一样：一个文件都不能动")
        self.assertTrue(self.journal_exists())
        self.assert_uncommitted()
        self.assertNotIn("broken", self.acct(0), "没了结的切换不能往池里记结果")

        # 之后每条会改动的命令都停在这里
        rc, _out, err = self.call("use", "1")
        self.assertEqual(rc, 1)
        self.assertIn("agyswap recover", err)
        self.assertEqual(self.live_files(), stuck)
        # recover 把情况摆出来：现场现在是什么照实说（两次登录混着），不说成「认不准」
        rc, out, _err = self.call("recover")
        self.assertEqual(rc, 1)
        now_line = next(ln for ln in out.splitlines() if ln.startswith("现在 agy 的登录"))
        self.assertIn("两次登录", now_line)
        self.assertNotIn("认不准", now_line)
        self.assertEqual(self.live_files(), stuck)
        self.assertTrue(self.journal_exists())
        # 人来了结
        rc, out, err = self.call("recover", "--restore")
        self.assertEqual(rc, 0, err)
        self.assertEqual(self.live_files(), before)
        self.assertFalse(self.journal_exists())

    def test_e0_skipped_step_with_shared_login_is_left_to_a_human(self):
        """放入时有一步撞上别的程序被跳过（skip），而切换前的现场本来就带着目标那次登录：
        按「哪一次登录」分不出哪个文件归谁，自动的办法不能了结，要原样留下、带上证据交给人。
        （全量变异复跑时发现这条判断没有专门的测试：去掉它，现场会被自动撤回、记录被清掉。）"""
        before, target = self._mixed_with_pooled_a()
        j = self.make_journal(before, A, target)
        c_again = newer(before[UNIFIED], "+c 的会话在放入途中又写了一次")
        # 放入做到一半：老文件名下已经换成目标那份，新版那个文件本该删掉、却被别的程序抢先改了（跳过，归它）
        scene = {LEGACY: target[LEGACY], UNIFIED: c_again, SESSION: "", SCOPE: before[SCOPE]}
        S.apply_exact(self.home, scene)
        out = self.rollback(j, skip=[UNIFIED])
        self.assertEqual(out.kind, "stuck")
        self.assertIn("本来就带着目标这一次登录", out.msg)
        self.assertEqual(self.live_files(), scene, "一个文件都不能动")
        self.assertTrue(self.journal_exists())
        held = S.load_journal()["hold"]
        self.assertEqual(held["reason"], "同一次登录放入时发生冲突")
        self.assertEqual(set(held["files"]), {UNIFIED})
        # 之后的普通命令也停在这里，不清记录、不动现场
        rc, _out, err = self.call("list")
        self.assertEqual(rc, 1)
        self.assertIn("需人工了结", err)
        self.assertEqual(self.live_files(), scene)
        self.assertTrue(self.journal_exists())

    def test_e3_next_run_only_trusts_byte_identical_files(self):
        """进程没了之后下一次运行（没有 seen）：现场逐字节等于放进去的 → 整组换回；差一个字节 → 不动。"""
        before, target = self._mixed_with_pooled_a()
        j = self.make_journal(before, A, target)
        drifted = dict(target, **{LEGACY: newer(target[LEGACY], "+agy 验证时刷新过")})
        S.apply_exact(self.home, drifted)
        out = self.rollback(j)
        self.assertEqual(out.kind, "stuck")
        self.assertEqual(self.live_files(), drifted)
        self.assertTrue(self.journal_exists())
        rc, out_text, _err = self.call("recover")
        self.assertEqual(rc, 1)
        now_line = next(ln for ln in out_text.splitlines() if ln.startswith("现在 agy 的登录"))
        self.assertIn(A, now_line, "现场现在就是一个完整的 a，要照实说是谁")
        self.assertNotIn("认不准", now_line)
        self.assertEqual(self.live_files(), drifted)

        # 旧冲突不能追补授权；独立对照从开始就有 seen。
        self.assertEqual(self.rollback(j, seen=drifted).kind, "stuck")
        j = self.make_journal(before, A, target, verifying=True)
        out = self.rollback(j, seen=drifted)
        self.assertEqual(out.kind, "restored")
        self.assertEqual(self.live_files(), before)
        self.assertFalse(self.journal_exists())

        j = self.make_journal(before, A, target)
        S.apply_exact(self.home, target)
        out = self.rollback(j)
        self.assertEqual(out.kind, "restored")
        self.assertEqual(self.live_files(), before)
        self.assertFalse(self.journal_exists())


    def test_e4_preexisting_target_with_third_party_or_skip(self):
        before, target = self._mixed_with_pooled_a()
        third = json.dumps(cred(B))
        pool = self.pool_bytes()
        for case, live, skip, kind in (
            ("完整的第三次登录", {LEGACY: third}, (), "settled"),
            ("第三次登录混着原来的令牌", {**before, LEGACY: third}, (), "stuck"),
            ("不能认出的第三份令牌", {LEGACY: JUNK}, (), "stuck"),
            ("撞上别的程序", target, (SCOPE,), "stuck"),
        ):
            with self.subTest(case=case):
                j = self.make_journal(before, A, target)
                S.apply_exact(self.home, live)
                with mock.patch.object(S, "_run_ops", wraps=S._run_ops) as ops:
                    result = self.rollback(j, skip=skip)
                self.assertEqual(result.kind, kind)
                ops.assert_not_called()
                self.assertEqual(self.live_files(), live)
                self.assertEqual(self.journal_exists(), kind == "stuck")
                if kind == "stuck":
                    self.assertEqual(self.read_journal(), j)
                self.assertEqual(self.pool_bytes(), pool)
                self.assertEqual(self.agy_calls(), [])


# ======================================================================== F. 被打断在 agy 调用里

class InterruptedInsideAgyCallTest(TxnCheckBase):
    """PLAN 第一节：被打断在某次 agy 调用里时，seen 还停在那次调用之前；撤回前要补看一眼现场，
    不然会把「agy 以目标身份改写的附属文件」当成别的程序改的，卡成 stuck。"""

    def _interrupt_after_target_usage(self, email: str, exc: BaseException):
        """包住 S._run_agy：在现场以 email 的身份查额度的那次 agy 调用跑完（文件已经改写）之后，抛 exc。"""
        real = S._run_agy
        hits = []

        def wrapped(args, h=None, timeout=90):
            mine = h is None and args[:1] == ["usage"] and self.live_email() == email
            r = real(args, h, timeout)
            if mine and not hits:
                hits.append(self.live_files())
                raise exc
            return r

        return mock.patch.object(S, "_run_agy", wrapped), hits

    def _assert_undone_on_the_spot(self, target_rec: dict, scope_by_agy: str, hits: list):
        self.assertEqual(self.counts(), (2, 1))
        self.assertEqual(len(hits), 1)
        self.assertEqual(hits[0][SCOPE], scope_by_agy, "被打断的那次 agy 调用确实以目标身份改写了 scope")
        before = self.acct(0)["files"]  # 切走前验证过的 a 已经收进池：切换前的现场就是它
        self.assertEqual(self.live_files(), before, "当场撤回：现场逐字节回到切换前")
        self.assertEqual(self.read(SCOPE), "A-scope")
        self.assertFalse(self.journal_exists(), "不能卡成 stuck")
        self.assert_pending_target(1, target_rec)

    def test_f1_ab_ctrl_c_after_agy_rewrote_scope_as_target(self):
        self.seed_ab()
        self.clear_calls()
        self.set_behavior({"per_email": {B: {"write_scope_on_usage": "b 登录期间 agy 改写的 scope"}}})
        b_rec = self.acct(1)
        patch, hits = self._interrupt_after_target_usage(B, KeyboardInterrupt())
        with patch:
            rc, out, err = self.call("use", "2")
        self.assertEqual(rc, 130)
        self.assertIn("切换被打断", out)
        self.assertEqual((out + err).count("切换被打断"), 1, (out, err))
        self.assertIn(f"已恢复到切换前的 {A}", out)
        self.assertNotIn("agyswap recover", out + err)
        self._assert_undone_on_the_spot(b_rec, "b 登录期间 agy 改写的 scope", hits)

    def test_f2_au_system_exit_after_agy_created_scope_as_target(self):
        """a→u：目标本来没有 scope，被打断的那次调用里 agy 新写了一个。异常原样是 SystemExit。"""
        self.seed_au()
        self.clear_calls()
        self.set_behavior({"per_email": {U: {"write_scope_on_usage": "u 登录期间 agy 新写的 scope"}}})
        u_rec = self.acct(1)
        stop = SystemExit(0)
        patch, hits = self._interrupt_after_target_usage(U, stop)
        with patch, self.assertRaises(SystemExit) as cm:
            self.switch(1)
        self.assertIs(cm.exception, stop, "被打断的异常要原样往外抛")
        self._assert_undone_on_the_spot(u_rec, "u 登录期间 agy 新写的 scope", hits)
        self.assertFalse(self.exists(UNIFIED))
        self.assertFalse(self.exists(SESSION))

    def test_f4_ctrl_c_in_the_middle_of_putting_the_target_in(self):
        """放入目标做到第 n 步被 Ctrl-C（两种形状、每一步都试）：当场撤回、话说到、退出码 130。"""
        for seed, temail in ((self.seed_ab, B), (self.seed_au, U)):
            before, target = seed()
            self.stable_tokens()
            t_rec = self.acct(1)
            real = S._run_ops
            plan = ([(LEGACY, target[LEGACY]), (SCOPE, target[SCOPE])] if temail == B else
                    [(UNIFIED, target[UNIFIED]), (LEGACY, None), (SESSION, ""), (SCOPE, None)])
            for n in range(1, len(plan) + 1):
                with self.subTest(target=temail, done=n):
                    hits = []
                    self.clear_calls()

                    def partial(h, ops, expect):
                        if h == self.home and expect == before:
                            disk = self.read_journal()
                            hits.append((disk["step"], disk.get("undone"), ops))
                            real(h, ops, expect)
                            if len(hits) == n:
                                raise KeyboardInterrupt
                            return
                        return real(h, ops, expect)

                    with mock.patch.object(S, "_run_ops", partial):
                        rc, out, err = self.call("use", "2")
                    self.assertEqual(hits, [(i, None, [op]) for i, op in enumerate(plan[:n], 1)])
                    self.assertEqual(self.counts(), (1, 0))
                    self.assertEqual(rc, 130, err)
                    self.assertIn("切换被打断", out)
                    self.assertIn(f"已恢复到切换前的 {A}", out)
                    self.assertEqual(self.live_files(), before)
                    self.assertFalse(self.journal_exists())
                    self.assertEqual(self.acct(0)["files"], before)
                    self.assert_pending_target(1, t_rec)
            os.unlink(self.pool_path)  # 换下一种形状，重新布置

    def test_f3_real_sigint_lands_inside_the_agy_call(self):
        """真子进程、真 SIGINT：信号落在「agy 已经以目标身份改写完 scope、还没返回」的那一刻。"""
        self.seed_ab()
        self.clear_calls()
        self.set_behavior({"per_email": {B: {"write_scope_on_usage": "b 登录期间 agy 改写的 scope"}}})
        b_rec = self.acct(1)
        hits = []

        def check():  # 发信号之前：切换记录在、现场是 b、scope 已经被这次 agy 调用改写
            self.assertTrue(self.journal_exists())
            self.assertEqual(self.live_email(), B)
            hits.append(self.live_files())

        rc, out, err = self.signal_inside_agy_call(["use", "2"], "usage", B, signal.SIGINT, check)
        self.assertEqual(rc, 130, f"stdout={out}\nstderr={err}")
        self.assertIn("切换被打断", out)
        self.assertEqual((out + err).count("切换被打断"), 1, (out, err))
        self.assertIn(f"已恢复到切换前的 {A}", out)
        self.assertNotIn("agyswap recover", out + err)
        self.assertNotIn("Traceback", err)
        self._assert_undone_on_the_spot(b_rec, "b 登录期间 agy 改写的 scope", hits)


class SeenBoundaryTest(TxnCheckBase):
    """和 f1、f2 对照：没有尚未核对的目标调用，不能补认外部写入。"""

    def _put_failed(self, failure, expected_rc):
        before, target = self.seed_au()
        self.stable_tokens()
        rec = self.acct(1)
        self.clear_calls()
        hits = []
        real = S._run_ops
        foreign = "别的程序写的 session"

        def fail(h, ops, expect):
            # 已经放好目标令牌和空 session；在移除 scope 之前插手，目标还没有被验证过。
            if h == self.home and expect == before and ops == [(SCOPE, None)]:
                hits.append((self.live_files(), self.read_journal()["step"]))
                self.put(SESSION, foreign)
                raise failure
            return real(h, ops, expect)

        with mock.patch.object(S, "_run_ops", fail):
            rc, out, err = self.call("use", "2")
        self.assertEqual(hits, [({**target, SCOPE: before[SCOPE]}, 4)])
        self.assertEqual(rc, expected_rc, out + err)
        self.assertEqual(self.counts(), (1, 0))
        self.assertIn(os.path.basename(SESSION), out + err)
        self.assertIn("agyswap recover", out + err)
        self.assertNotIn("已恢复", out + err)
        self.assertEqual(self.live_files(), {**target, SESSION: foreign, SCOPE: before[SCOPE]})
        self.assertEqual(self.read_journal()["step"], 4)
        self.assertNotIn("undone", self.read_journal())
        self.assertEqual(self.acct(0)["files"], before)
        self.assert_pending_target(1, rec)

    def test_s1_write_error_during_put(self):
        self._put_failed(OSError("模拟放入失败"), 1)

    def test_s2_interrupt_during_put(self):
        self._put_failed(KeyboardInterrupt(), 130)

    def test_s3_pool_save_failed_after_verification(self):
        before, target = self.seed_ab()
        self.stable_tokens(per_email={B: {"write_scope_on_usage": "已核对的 scope"}})
        self.clear_calls()
        rec = self.acct(1)
        hits = []
        save = S.save_pool

        def fail(pool):
            if "last_txn" in pool:
                hits.append((pool["last_txn"], self.live_files(), pool["accounts"][1]["files"]))
                self.put(SCOPE, "核对之后别人写的 scope")
                raise OSError("模拟提交失败")
            save(pool)

        with mock.patch.object(S, "save_pool", fail):
            rc, out, err = self.call("use", "2")
        verified = {**target, SCOPE: "已核对的 scope"}
        self.assertEqual(rc, 1, out + err)
        self.assertEqual(self.counts(), (2, 1))
        self.assertNotIn("已恢复", out + err)
        self.assertIn(os.path.basename(SCOPE), err)
        self.assertIn("agyswap recover", err)
        j = self.read_journal()
        self.assertEqual(hits, [(j["id"], verified, target)])
        self.assertEqual(j["verified_aux"], {SCOPE: verified[SCOPE]})
        self.assertEqual(j["step"], 2)
        self.assertNotIn("undone", j)
        self.assertEqual(self.live_files(), {**target, SCOPE: "核对之后别人写的 scope"})
        self.assertEqual(self.acct(0)["files"], before)
        self.assert_pending_target(1, rec)

    def test_s4_interrupt_in_target_status_before_first_check(self):
        before, target = self.seed_ab()
        self.stable_tokens()
        self.clear_calls()
        rec = self.acct(1)

        def interrupt():
            self.put(SCOPE, "目标 status 期间的 scope")
            raise KeyboardInterrupt

        patch, hits = self.after_live_call("login_status", lambda: self.live_email() == B, interrupt)
        with patch:
            rc, out, err = self.call("use", "2")
        self.assertEqual(hits, [target])
        self.assertEqual(rc, 130, err)
        self.assertIn("已恢复", out)
        self.assertEqual(self.counts(), (1, 1))
        self.assertEqual(self.live_files(), before)
        self.assertEqual(self.acct(0)["files"], before)
        self.assert_pending_target(1, rec)
        self.assertFalse(self.journal_exists())


class InterruptedWhileUndoingTest(TxnCheckBase):
    """验证没过、正在撤回的途中被 Ctrl-C 打断：异常原样抛（退出码 130），记录留着，下次运行接着撤完。"""

    def _interrupt_in_the_middle_of_undo(self, stop):
        before, _target = self.seed_ab()
        self.stable_tokens()
        self.set_pooled(1, cred(B, access="BAD-token"))  # 放进去之后 agy 会说没登录
        target = dict(self.acct(1)["files"])
        real = S._run_ops
        hits = []

        def partial(h, ops, expect):
            # 放入时 expect 是切换前的现场；撤回时 expect 是目标。撤回只做完第一步就被打断
            if h == self.home and expect == target and not hits:
                hits.append((ops, self.read_journal()["undone"]))
                real(h, ops, expect)
                raise stop
            return real(h, ops, expect)

        self.clear_calls()
        rec = self.acct(1)
        with mock.patch.object(S, "_run_ops", partial):
            rc, out, err = self.interrupted_use(stop)
        self.assertEqual(hits, [([(SCOPE, before[SCOPE])], [SCOPE])])
        self.assertEqual(self.counts(), (1, 1))
        self.assertEqual(self.acct(0)["files"], before)
        self.assert_pending_target(1, rec)
        self.assertEqual(self.live_files(), {**target, SCOPE: before[SCOPE]})
        self.assertEqual(self.read_journal()["step"], 2)
        self.assertEqual(self.read_journal()["undone"], [SCOPE])
        self.assertIn("撤回又被打断", out)
        self.assertIn("切换记录留在", out)
        self.assertIn(S.journal_path(), out)
        return before, target, rc, out, err

    def test_u1_interrupt_is_reraised_and_the_next_run_finishes_the_undo(self):
        before, target, rc, out, err = self._interrupt_in_the_middle_of_undo(KeyboardInterrupt())
        self.assertEqual(rc, 130)
        self.assertNotIn("已切换到", out + err)
        self.assertNotIn("已恢复", out + err, "撤回只做了一半，不能说已恢复")
        self.assertEqual(self.live_files(), {LEGACY: target[LEGACY], SCOPE: "A-scope"}, "停在半路：scope 改回了，令牌还是 b 的")
        self.assertTrue(self.journal_exists())
        self.assertNotIn("broken", self.acct(1), "没撤完，这次的结果不能记进池")
        data = self.list_json()
        self.assertTrue(any("不算数" in w and f"已恢复到切换前的 {A}" in w for w in data["warnings"]), data["warnings"])
        self.assertEqual(self.live_files(), before)
        self.assertFalse(self.journal_exists())

    def test_u2_interrupt_in_the_middle_of_undo_still_says_something_about_the_switch(self):
        before, _, _, out, err = self._interrupt_in_the_middle_of_undo(SystemExit(23))
        self.assertIn(B, out)
        self.assertNotIn("已恢复", out + err)
        self.run_swap("recover")
        self.assertEqual(self.live_files(), before)
        self.assertFalse(self.journal_exists())


    def test_u3_interrupt_after_initial_journal_write(self):
        before, target = self.seed_ab()
        self.stable_tokens()
        rec = self.acct(1)
        write = S.write_journal
        for stop in (KeyboardInterrupt(), SystemExit(23)):
            with self.subTest(signal=type(stop).__name__):
                self.clear_calls()
                hits = []

                def interrupt(j):
                    write(j)
                    hits.append((self.read_journal(), self.live_files()))
                    raise stop

                with mock.patch.object(S, "write_journal", interrupt), mock.patch.object(S, "_run_ops") as ops:
                    _, out, err = self.interrupted_use(stop)
                ops.assert_not_called()
                self.assertEqual(len(hits), 1)
                j, live = hits[0]
                self.assertEqual((j["step"], j["before"], j["target_files"], live), (0, before, target, before))
                self.assertNotIn("undone", j)
                self.assertIn("切换被打断，登录没有变", out)
                self.assertNotIn("已切换到", out + err)
                self.assertEqual(self.live_files(), before)
                self.assertFalse(self.journal_exists())
                self.assertEqual(self.acct(0)["files"], before)
                self.assert_pending_target(1, rec)
                self.run_swap("recover")
                self.assertFalse(self.journal_exists())
                self.assertEqual(self.live_files(), before)
                self.assertEqual(self.counts(), (1, 0))

    def test_u4_interrupt_recording_rejection_after_undo(self):
        before, _ = self.seed_ab()
        self.stable_tokens()
        self.set_pooled(1, cred(B, access="BAD-token"))
        rec = self.acct(1)
        save = S.save_pool
        for stop in (KeyboardInterrupt(), SystemExit(23)):
            with self.subTest(signal=type(stop).__name__):
                hits = []
                self.clear_calls()

                def interrupt(pool):
                    if pool["accounts"][1].get("broken"):
                        hits.append((self.live_files(), self.journal_exists()))
                        raise stop
                    save(pool)

                with mock.patch.object(S, "save_pool", interrupt):
                    _, out, err = self.interrupted_use(stop)
                self.assertEqual(hits, [(before, False)])
                self.assertEqual(self.counts(), (1, 1))
                self.assertIn("正要把这次的结果记进账号池时被打断", out)
                self.assertIn("已恢复", out)
                self.assertNotIn("切换记录留在", out + err)
                self.assertEqual(self.live_files(), before)
                self.assertFalse(self.journal_exists())
                self.assertEqual(self.acct(0)["files"], before)
                self.assert_pending_target(1, rec)


class UndoProgressTest(TxnCheckBase):
    def test_r1_recover_reports_partial_undo_and_the_conflicting_file(self):
        before, target = self.seed_ab()
        j = self.make_journal(before, B, target)
        S.apply_exact(self.home, target)
        pool = self.pool_bytes()
        self.clear_calls()
        run = S._run_ops
        hits = []
        changed = newer(target[LEGACY])

        def race(h, ops, expect):
            hits.append((self.read_journal()["undone"], self.live_files(), ops))
            if ops == [(LEGACY, before[LEGACY])]:
                self.put(LEGACY, changed)
            run(h, ops, expect)

        with mock.patch.object(S, "_run_ops", race):
            rc, out, err = self.call("recover")
        self.assertEqual(hits, [([SCOPE], target, [(SCOPE, before[SCOPE])]),
                                ([SCOPE, LEGACY], {**target, SCOPE: before[SCOPE]}, [(LEGACY, before[LEGACY])])])
        self.assertEqual(rc, 1, err)
        self.assertIn(os.path.basename(LEGACY), out)
        self.assertIn("停在半路", out)
        self.assertNotIn("没有动它", out + err)
        self.assertEqual(self.live_files(), {**before, LEGACY: changed})
        conflict = {**j, "undone": [SCOPE, LEGACY], "conflict": LEGACY}
        conflict = self.assert_hold(conflict, LEGACY)
        self.assertEqual(self.pool_bytes(), pool)
        # 已经认出是外部更新，重试也不能当成普通目标刷新撤掉。
        with mock.patch.object(S, "_run_ops", wraps=run) as retry:
            rc, out, err = self.call("recover")
        self.assertEqual(rc, 1, out + err)
        self.assertIn(os.path.basename(LEGACY), out)
        retry.assert_not_called()
        self.assertEqual(self.live_files(), {**before, LEGACY: changed})
        self.assertEqual(self.read_journal(), conflict)
        self.assertEqual(self.pool_bytes(), pool)
        self.assertEqual(self.agy_calls(), [])

    def test_r2_already_undone_scope_changed_back_to_target_is_not_ours(self):
        a, b = self.seed_ab()
        pool = self.pool_bytes()
        self.clear_calls()
        for shared in (False, True):
            with self.subTest(shared=shared):
                before = {**a, LEGACY: newer(b[LEGACY])} if shared else a
                # 断在写下撤令牌的进度之后。别的程序又把已撤好的 scope 写成了目标那份。
                j = self.make_journal(before, B, b, undone=[SCOPE, LEGACY])
                S.apply_exact(self.home, b)
                with mock.patch.object(S, "_run_ops", wraps=S._run_ops) as run:
                    rc, out, err = self.call("recover")
                self.assertEqual(rc, 1, err)
                self.assertIn(os.path.basename(SCOPE), out)
                self.assertIn("分不清", out)
                run.assert_not_called()
                self.assertEqual(self.live_files(), b)
                self.assert_hold(j, SCOPE)
                self.assertEqual(self.pool_bytes(), pool)
                self.assertEqual(self.agy_calls(), [])

    def test_r3_already_restored_token_refreshed_by_original_login(self):
        a, u = self.seed_au()
        refreshed = newer(a[LEGACY])
        live = {**a, LEGACY: refreshed, UNIFIED: u[UNIFIED]}
        j = self.make_journal(a, U, u, undone=[SESSION, SCOPE, LEGACY, UNIFIED])
        S.apply_exact(self.home, live)
        result = self.rollback(j)
        self.assertEqual(result.kind, "settled")
        self.assertEqual(self.live_files(), {**a, LEGACY: refreshed})
        self.assertFalse(self.journal_exists())


# ======================================================================== G. 提交之后的收尾被打断 / 出错

class AfterCommitTest(TxnCheckBase):
    """PLAN 第一节：清记录、最后核对这两步被打断或出错，不撤回，照实说「已切换到 …，账也记好了」；
    被打断的原样继续抛（命令行退出码 130），出错的是 SwapError（退出码 1）。"""

    def _fail_final_check(self, exc: BaseException):
        """包住 S._same_live：提交、清完记录之后的那一次（最后核对）抛 exc，别的照常。"""
        real = S._same_live
        hits = []

        def wrapped(files, email):
            if not hits and not self.journal_exists() and "last_txn" in self.pool():
                hits.append(self.live_email())
                raise exc
            return real(files, email)

        return mock.patch.object(S, "_same_live", wrapped), hits

    def _fail_clearing(self, exc: BaseException):
        hits = []

        def wrapped():
            hits.append(self.pool().get("last_txn"))
            raise exc

        return mock.patch.object(S, "clear_journal", wrapped), hits

    def _assert_switched(self, target: dict, journal_left: bool):
        self.assertEqual(self.live_files(), target, "已经提交的切换不能撤")
        pool = self.pool()
        self.assertRegex(pool["last_txn"], r"^[0-9a-f]{16}$")
        self.assertIn("last_switch_at", pool)
        self.assertEqual(self.journal_exists(), journal_left)
        if journal_left:
            self.assertEqual(self.read_journal()["id"], pool["last_txn"])
        data = self.list_json()  # 下一次运行：切换算数，只清记录
        self.assertEqual(data["active"], U)
        self.assertEqual(any("已经做完" in w for w in data["warnings"]), journal_left, data["warnings"])
        self.assertFalse(any("不算数" in w for w in data["warnings"]), data["warnings"])
        self.assertFalse(self.journal_exists())
        self.assertEqual(self.live_files(), target)
        self.assertEqual(self.pool()["last_txn"], pool["last_txn"])
        self.assertEqual(self.acct(1)["files"], target)

    def test_g1_ctrl_c_while_clearing_the_journal(self):
        _before, target = self.seed_au()
        self.stable_tokens()
        patch, hits = self._fail_clearing(KeyboardInterrupt())
        with patch:
            rc, out, err = self.call("use", "2")
        self.assertEqual(len(hits), 1)
        self.assertIsNotNone(hits[0], "清记录是在提交之后")
        self.assertEqual(rc, 130)
        self.assertIn(f"已切换到 #2 {U}", out)
        self.assertEqual((out + err).count("已切换到"), 1, (out, err))
        self.assertIn("账也记好了", out)
        self.assertNotIn("已恢复", out + err)
        self._assert_switched(target, journal_left=True)

    def test_g2_ctrl_c_during_the_final_check(self):
        _before, target = self.seed_au()
        self.stable_tokens()
        patch, hits = self._fail_final_check(KeyboardInterrupt())
        with patch:
            rc, out, err = self.call("use", "2")
        self.assertEqual(hits, [U])
        self.assertEqual(rc, 130)
        self.assertIn(f"已切换到 #2 {U}", out)
        self.assertEqual((out + err).count("已切换到"), 1, (out, err))
        self.assertIn("账也记好了", out)
        self.assertNotIn("已恢复", out + err)
        self._assert_switched(target, journal_left=False)

    def test_g3_the_interrupt_is_reraised_as_is(self):
        """直接调 do_switch：抛出来的就是原来那个异常对象，话是在抛之前说的。"""
        for name, make_patch in (("清记录", self._fail_clearing), ("最后核对", self._fail_final_check)):
            for boom in (KeyboardInterrupt(), SystemExit(0)):
                with self.subTest(step=name, exc=type(boom).__name__):
                    _before, target = self.seed_au()
                    self.stable_tokens()
                    patch, hits = make_patch(boom)
                    said = []
                    with patch, self.assertRaises(BaseException) as cm, S.pool_lock():
                        S.do_switch(S.load_pool(), 1, self.live_files(), say=said.append)
                    self.assertIs(cm.exception, boom)
                    self.assertEqual(len(hits), 1)
                    self.assertTrue(any(f"已切换到 #2 {U}" in m and "被打断" in m for m in said), said)
                    self.assertEqual(self.live_files(), target)
                    self.assertRegex(self.pool()["last_txn"], r"^[0-9a-f]{16}$")
                    # 下一轮 subTest 重新布置
                    with contextlib.suppress(FileNotFoundError):
                        os.unlink(S.journal_path())
                    os.unlink(self.pool_path)

    def test_g4_error_during_the_final_check_is_reported_as_switched(self):
        _before, target = self.seed_au()
        self.stable_tokens()
        patch, hits = self._fail_final_check(RuntimeError("最后核对时出的错"))
        with patch:
            rc, out, err = self.call("use", "2")
        self.assertEqual(hits, [U])
        self.assertEqual(rc, 1, "收尾出了错要照实报")
        self.assertIn(f"已切换到 #2 {U}", err)
        self.assertIn("账也记好了", err)
        self.assertIn("最后核对时出的错", err)
        self.assertNotIn("意外错误", err)
        self.assertNotIn("已恢复", out + err)
        self._assert_switched(target, journal_left=False)

    def test_g5_ctrl_c_right_after_the_pool_file_was_replaced(self):
        """提交点本身：池文件已经换上去（last_txn 落盘），随后被打断 → 切换算数，原样抛。"""
        _before, target = self.seed_au()
        self.stable_tokens()
        real = S.atomic_write
        hits = []

        def replaced_then_interrupted(path, data):
            real(path, data)
            if path == S.pool_path() and b"last_txn" in (data if isinstance(data, bytes) else data.encode()):
                hits.append(1)
                raise KeyboardInterrupt

        with mock.patch.object(S, "atomic_write", replaced_then_interrupted):
            rc, out, err = self.call("use", "2")
        self.assertEqual(hits, [1])
        self.assertEqual(rc, 130)
        self.assertIn(f"已切换到 #2 {U}", out)
        self.assertNotIn("已恢复", out + err)
        self._assert_switched(target, journal_left=True)


# ======================================================================== H. 自动切换被停掉

class AutoStoppedTest(TxnCheckBase):
    """PLAN 第一节：被打断时把话说到之后原样继续抛，不换成别的异常（否则常驻的自动切换接住它就不退出了）。
    第八节：自动切换被停掉时，这一轮攒下的话（「切换被打断，已恢复到…」）要说出来。"""

    def _low(self):
        before, target = self.seed_au()
        self.stable_tokens()
        self.set_quota(**{A: {"gemini-5h": 0}})
        self.clear_calls()
        return before, target

    def _stop_while_verifying(self, exc: BaseException, meddle=None):
        """包住 S.login_status：在现场问「目标 u 登录了没有」的那一刻（先让别的程序插一手，再）抛 exc。"""
        real = S.login_status
        hits = []

        def wrapped(h=None):
            if h is None and self.live_email() == U:
                hits.append(self.live_files())
                if meddle:
                    meddle()
                raise exc
            return real(h)

        return mock.patch.object(S, "login_status", wrapped), hits

    def test_h1_system_exit_message_is_printed_after_rollback(self):
        before, target = self._low()
        stop = SystemExit(0)
        patch, hits = self._stop_while_verifying(stop)
        buf = io.StringIO()
        with patch, contextlib.redirect_stdout(buf), self.assertRaises(SystemExit) as cm:
            S.auto_cycle(S.load_config()[0])
        self.assertIs(cm.exception, stop)
        self.assertEqual(hits, [target])
        self.assertEqual(buf.getvalue().count("切换被打断"), 1, buf.getvalue())
        self.assertIn(f"已恢复到切换前的 {A}", buf.getvalue())
        self.assertEqual(self.live_files(), before)
        self.assertFalse(self.journal_exists())
        self.assert_uncommitted()

    def test_h2_stuck_rollback_still_raises_system_exit(self):
        before, target = self._low()
        stop = SystemExit(0)
        patch, hits = self._stop_while_verifying(stop, meddle=lambda: self.put(LEGACY, JUNK))
        buf = io.StringIO()
        with patch, contextlib.redirect_stdout(buf), self.assertRaises(BaseException) as cm:
            S.auto_cycle(S.load_config()[0])
        self.assertIs(cm.exception, stop, f"撤回卡住时抛出去的也得是原来的 SystemExit，实际：{cm.exception!r}")
        self.assertEqual(hits, [target])
        said = buf.getvalue()
        self.assertIn("agyswap recover", said, "卡住了要把话说出来")
        self.assertIn("被打断", said)
        stuck = dict(target, **{LEGACY: JUNK})
        self.assertEqual(self.live_files(), stuck, "认不准的现场一个文件都不动")
        self.assertTrue(self.journal_exists())
        self.assert_uncommitted()
        # 下一轮：停在这里，直到人处理
        with self.assertRaises(S.Unrecovered):
            S.auto_cycle(S.load_config()[0])
        self.assertEqual(self.live_files(), stuck)

    def test_h3_daemon_exits_when_stopped_even_if_rollback_is_stuck(self):
        """常驻的 `agyswap auto`：被停掉（SIGTERM → SystemExit）时撤回卡住了，进程也得退出，不能接着睡到下一轮。"""
        before, target = self._low()
        old_handler = signal.getsignal(signal.SIGTERM)
        self.addCleanup(signal.signal, signal.SIGTERM, old_handler)
        patch, hits = self._stop_while_verifying(SystemExit(0), meddle=lambda: self.put(LEGACY, JUNK))
        real_sleep = time.sleep

        def sleep(sec):
            if sec >= 30:  # 轮与轮之间的间隔至少 60 秒；别的地方（等子进程之类）睡的都很短
                raise LoopWentOn(f"没退出，准备睡 {sec} 秒等下一轮")
            real_sleep(sec)

        with patch, mock.patch.object(time, "sleep", sleep), self.assertRaises(SystemExit) as cm:
            self.call("auto")
        self.assertEqual(cm.exception.code, 0)
        self.assertEqual(hits, [target])
        self.assertEqual(self.live_files(), dict(target, **{LEGACY: JUNK}))
        self.assertTrue(self.journal_exists())

    def test_h4_keyboard_interrupt_with_unreadable_pool_is_reraised_as_is(self):
        """被打断时连账号池都读不了（没法确认提交了没有）：不动登录文件、记录留着，话说到，异常原样抛（退出码 130）。"""
        before, target = self.seed_au()
        self.stable_tokens()

        def break_pool():
            with open(self.pool_path, "w", encoding="utf-8") as f:
                f.write("{坏掉的账号池")

        patch, hits = self._stop_while_verifying(KeyboardInterrupt(), meddle=break_pool)
        with patch:
            rc, out, err = self.call("use", "2")
        self.assertEqual(hits, [target])
        self.assertEqual(rc, 130, f"被打断不能换成别的错：{err}")
        self.assertIn("agyswap recover", out)
        self.assertIn("账号池", out)
        self.assertEqual(self.live_files(), target, "没法确认提交了没有：登录文件不能再动")
        self.assertTrue(self.journal_exists())

    def test_h5_real_sigterm_to_auto_once_prints_what_happened(self):
        """真子进程、真 SIGTERM：`agyswap auto --once` 正在验证目标（问 agy 认不认这个登录）时被停掉。"""
        before, target = self.seed_au()
        self.stable_tokens()
        self.set_quota(**{A: {"gemini-5h": 0}})

        def check():
            self.assertTrue(self.journal_exists())
            self.assertEqual(self.live_files(), target, "发信号时目标已经整组放进现场")

        rc, out, err = self.signal_inside_agy_call(["auto", "--once"], "login", U, signal.SIGTERM, check)
        self.assertEqual(rc, 0, f"要自己收拾完再退出，不是被信号打死：\n{out}\n{err}")
        self.assertNotIn("Traceback", err)
        self.assertIn("切换被打断", out)
        self.assertEqual((out + err).count("切换被打断"), 1, (out, err))
        self.assertIn(f"已恢复到切换前的 {A}", out)
        self.assertEqual(self.live_files(), before)
        self.assertFalse(self.journal_exists())
        self.assert_uncommitted()


# ======================================================================== I. 清记录

class ClearJournalTest(TxnCheckBase):
    """PLAN 第一节：记录文件删掉了、只是之后目录没落盘成，算清掉了。删不掉才算失败。"""

    def _dir_sync_fails_inside_clear_journal(self):
        real_clear, real_sync = S.clear_journal, S._fsync_dir
        state = {"inside": 0, "hits": 0}

        def clear():
            state["inside"] += 1
            try:
                return real_clear()
            finally:
                state["inside"] -= 1

        def sync(d):
            if state["inside"]:
                state["hits"] += 1
                raise OSError(5, "Input/output error")
            return real_sync(d)

        return mock.patch.multiple(S, clear_journal=clear, _fsync_dir=sync), state

    def _unlink_of_journal_fails(self):
        real = os.unlink
        hits = []

        def unlink(path, *a, **kw):
            if path == S.journal_path():
                hits.append(path)
                raise PermissionError(13, "Permission denied")
            return real(path, *a, **kw)

        return mock.patch.object(os, "unlink", unlink), hits

    def test_i1_dir_sync_failure_after_unlink_is_not_an_error(self):
        before, target = self.seed_au()
        self.make_journal(before, U, target)
        patch, state = self._dir_sync_fails_inside_clear_journal()
        with patch:
            try:
                S.clear_journal()
            except OSError as e:
                self.fail(f"切换记录已经 unlink，目录同步失败不能上浮：{e}")
            self.assertEqual(state["hits"], 1)
            self.assertFalse(self.journal_exists())
            S.clear_journal()  # 本来就没有：什么都不做
            self.assertEqual(state["hits"], 1)

    def test_i2_use_reports_a_normal_rejection_when_only_the_dir_sync_failed(self):
        before, target = self.seed_ab()
        self.stable_tokens()
        self.set_pooled(1, cred(B, access="BAD-token"))  # 放进去之后 agy 会说没登录
        patch, state = self._dir_sync_fails_inside_clear_journal()
        with patch:
            rc, out, err = self.call("use", "2")
        self.assertEqual(state["hits"], 1, "记录确实是在「删掉了、目录落盘报错」的情况下清的")
        self.assertEqual(rc, 1)
        self.assertIn(f"切到 #2 {B} 没成", err)
        self.assertIn(f"已恢复到切换前的 {A}", err)
        self.assertNotIn("agyswap recover", err, "撤回成功了，不能报成没了结")
        self.assertNotIn("已切换到", out + err)
        self.assertEqual(self.live_files(), before)
        self.assertFalse(self.journal_exists())
        self.assert_uncommitted()
        b_rec = self.acct(1)
        self.assertTrue(b_rec["broken"], "目标这次验证失败要记进池")
        self.assertFalse(b_rec["check_ok"])
        self.assertEqual(b_rec["last_kind"], "auth")
        self.assertTrue(b_rec["last_error"])

    def test_i3_committed_switch_does_not_claim_the_journal_is_still_there(self):
        before, target = self.seed_au()
        self.stable_tokens()
        patch, state = self._dir_sync_fails_inside_clear_journal()
        with patch:
            rc, out, err = self.call("use", "2")
        self.assertEqual(state["hits"], 1)
        self.assertEqual(rc, 0, err)
        self.assertIn(f"已切换到 #2 {U}", out)
        self.assertNotIn("没清掉", out + err, "记录已经删掉了，不能说没清掉")
        self.assertFalse(self.journal_exists())
        self.assertEqual(self.live_files(), target)
        self.assertRegex(self.pool()["last_txn"], r"^[0-9a-f]{16}$")

    def test_i4_unlink_failure_still_raises(self):
        before, target = self.seed_au()
        self.stable_tokens()
        self.make_journal(before, U, target)
        patch, hits = self._unlink_of_journal_fails()
        with patch:
            with self.assertRaises(OSError):
                S.clear_journal()
            self.assertEqual(len(hits), 1)
            self.assertTrue(self.journal_exists())
            # 撤回做完了、记录却删不掉：不能算了结
            S.apply_exact(self.home, target)
            rc, _out, err = self.call("list")
            self.assertEqual(rc, 1)
            self.assertNotIn("意外错误", err)
        self.assertTrue(self.journal_exists())
        self.assertEqual(self.live_files(), before, "登录文件已经撤回来了")
        rc, out, err = self.call("list")  # 记录能删了：下一次运行认出现场就是切换前，清掉
        self.assertEqual(rc, 0, err)
        self.assertFalse(self.journal_exists())
        self.assertEqual(self.live_files(), before)


# ======================================================================== J. 嵌套极深的 JSON

class DeepJsonTest(TxnCheckBase):
    """PLAN 第五节：嵌套深得解析不了（RecursionError）和格式错一样算「读不了」，不能落到「意外错误」。"""

    def test_j1_deep_journal_is_unreadable_and_can_only_be_discarded(self):
        before, _target = self.seed_au()
        self.write_raw_journal(DEEP_JSON)
        raw, pool_raw = self.journal_bytes(), self.pool_bytes()
        self.clear_calls()
        for argv in (["list"], ["use", "2"], ["recover"], ["recover", "--restore"]):
            with self.subTest(argv=argv):
                r = self.run_raw(*argv)
                self.assertEqual(r.returncode, 1, r.stderr)
                self.assertIn("读不了", r.stderr)
                self.assertNotIn("意外错误", r.stderr)
                self.assertNotIn("Traceback", r.stderr)
                self.assertEqual(self.journal_bytes(), raw)
                self.assertEqual(self.live_files(), before)
                self.assertEqual(self.pool_bytes(), pool_raw)
        self.assertIn("--discard", self.run_raw("recover").stderr)
        self.assertEqual(self.counts(), (0, 0), "记录读不了的时候什么都不该做")

        r = self.run_raw("recover", "--discard")
        self.assertEqual(r.returncode, 0, r.stderr)
        self.assertFalse(self.journal_exists())
        (bad,) = self.leftovers("switch-journal.json.bad-")
        self.assertEqual(self.read_bytes(os.path.join(self.data_dir, bad)), raw, "改名留着，内容原样")
        self.assertIn(bad, r.stdout)
        self.assertEqual(self.live_files(), before)
        self.assertEqual(self.pool_bytes(), pool_raw)
        self.assertEqual(self.list_json()["active"], A)

    def test_j2_deep_pool_file_is_reported_as_broken(self):
        self.seed_au()
        with open(self.pool_path, "w", encoding="utf-8") as f:
            f.write(DEEP_JSON)
        raw = self.pool_bytes()
        for argv in (["list"], ["list", "--cached"], ["use", "2"]):
            with self.subTest(argv=argv):
                r = self.run_raw(*argv)
                self.assertEqual(r.returncode, 1, r.stderr)
                self.assertIn("账号池文件", r.stderr)
                self.assertIn("坏了", r.stderr)
                self.assertNotIn("意外错误", r.stderr)
                self.assertNotIn("Traceback", r.stderr)
                self.assertEqual(self.pool_bytes(), raw)

    def test_j3_deep_live_token_file_is_an_unrecognised_login(self):
        before, target = self.seed_au()
        self.put(LEGACY, DEEP_JSON)
        self.clear_calls()
        r = self.run_raw("list", "--json")
        self.assertEqual(r.returncode, 0, r.stderr)
        data = json.loads(r.stdout)
        self.assertEqual(data["state"], "unknown")
        self.assertIsNone(data["active"])
        self.assertTrue(any("认不出" in w for w in data["warnings"]), data["warnings"])
        self.assertNotIn("意外错误", r.stdout + r.stderr)
        self.assertEqual(self.read(LEGACY), DEEP_JSON)
        self.assertEqual(self.counts(), (0, 0), "认不出的现场不能拿去查额度")

        # 有一份没提交的切换记录时：撤回看到认不出的令牌 → 不动、留给人，同样不是「意外错误」
        self.make_journal(before, U, target)
        r = self.run_raw("list")
        self.assertEqual(r.returncode, 1, r.stderr)
        self.assertIn("agyswap recover", r.stderr)
        self.assertNotIn("意外错误", r.stderr)
        self.assertEqual(self.read(LEGACY), DEEP_JSON)
        self.assertTrue(self.journal_exists())


# ======================================================================== K. 记录里的内容写成 b64

class JournalContentSpellingTest(TxnCheckBase):
    """PLAN 第一节 recover：记录里的内容读进来之后统一成一种写法（能按 UTF-8 读成文字的写成字符串），
    再和现场逐字节比。普通文本写成 {"b64": …} 的记录是合法的，恢复做对了不能报「核对不上」。"""

    def _spellings(self, before, target):
        return (
            ("切换前的 scope 写成 b64", dict(before, **{SCOPE: b64(before[SCOPE])}), target),
            ("目标的 session 写成 b64", before, dict(target, **{SESSION: b64("")})),
            ("两边的附属文件都写成 b64", dict(before, **{SCOPE: b64(before[SCOPE])}), dict(target, **{SESSION: b64("")})),
        )

    def test_k1_list_rolls_back_a_journal_that_spells_text_as_b64(self):
        before, target = self.seed_au()
        self.stable_tokens()
        for name, jb, jt in self._spellings(before, target):
            with self.subTest(name):
                self.make_journal(jb, U, jt)
                loaded = S.load_journal()
                self.assertEqual((loaded["before"], loaded["target_files"]), (before, target), "读进来要统一成字符串")
                S.apply_exact(self.home, target)
                r = self.run_raw("list")
                self.assertEqual(r.returncode, 0, r.stderr)
                self.assertIn("不算数", r.stdout)
                self.assertIn(f"已恢复到切换前的 {A}", r.stdout)
                self.assertNotIn("核对不上", r.stdout + r.stderr)
                self.assertEqual(self.live_files(), before)
                self.assertFalse(self.journal_exists())
                self.assert_uncommitted()

    def test_k2_recover_restore_with_b64_spelling(self):
        before, target = self.seed_au()
        self.stable_tokens()
        for name, jb, jt in self._spellings(before, target):
            with self.subTest(name):
                self.make_journal(jb, U, jt)
                S.apply_exact(self.home, dict(target, **{SCOPE: "别的程序写的，自动的办法不敢动"}))
                rc, _out, err = self.call("list")
                self.assertEqual(rc, 1, "先确认自动的办法确实卡住了")
                rc, out, err = self.call("recover", "--restore")
                self.assertEqual(rc, 0, err)
                self.assertIn(f"已恢复成切换前的 {A}", out)
                self.assertNotIn("核对不上", out + err)
                self.assertEqual(self.live_files(), before)
                self.assertFalse(self.journal_exists())

    def test_k3_real_binary_content_keeps_its_bytes(self):
        """真的不是 UTF-8 的内容照旧用 b64 表示，撤回时原样写回那些字节。"""
        before, target = self.seed_au()
        self.stable_tokens()
        binary = b"\xff\xfe scope \x80"
        jb = dict(before, **{SCOPE: b64(binary)})
        self.make_journal(jb, U, target)
        self.assertEqual(S.load_journal()["before"][SCOPE], b64(binary))
        S.apply_exact(self.home, target)
        rc, out, err = self.call("list")
        self.assertEqual(rc, 0, err)
        self.assertNotIn("核对不上", out + err)
        self.assertEqual(self.read_bytes(self.path(SCOPE)), binary)
        self.assertEqual(self.live_files(), jb)
        self.assertFalse(self.journal_exists())


# ======================================================================== L. recover：切换前是混着 / 认不出

class RecoverWordingTest(TxnCheckBase):
    """PLAN 第一节 recover：切换前是两次登录混着 / 认不出时照实这么说，不说成「没登录」。"""

    def _stuck(self, before: dict, word: str):
        b_text = json.dumps(cred(B))
        self.make_journal(before, B, {LEGACY: b_text})
        self.write_pool({"version": S.POOL_VERSION, "accounts": []})
        live = {LEGACY: JUNK}  # 现场认不准：自动的办法不敢动
        S.apply_exact(self.home, live)

        rc, out, err = self.call("recover")
        self.assertEqual(rc, 1)
        self.assertEqual(err, "")
        self.assertNotIn("没登录", out, "切换前不是没登录，现场也不是没登录")
        head = next(ln for ln in out.splitlines() if ln.startswith("有一次没做完的切换"))
        self.assertIn(word, head)
        self.assertIn(f"切到 {B}", head)
        restore = next(ln for ln in out.splitlines() if "recover --restore" in ln)
        self.assertIn(word, restore)
        self.assertEqual(self.live_files(), live)
        self.assertTrue(self.journal_exists())

        rc, out, err = self.call("recover", "--restore")
        self.assertEqual(rc, 0, err)
        self.assertNotIn("没登录", out)
        self.assertIn(word, out)
        self.assertEqual(self.live_files(), before)
        self.assertFalse(self.journal_exists())
        (bak,) = self.leftovers("replaced-")
        self.assertEqual(self.backup(bak)["files"], live, "恢复前的现场另存过")

    def test_l1_before_was_two_logins_mixed(self):
        before = {LEGACY: json.dumps(cred(A)), UNIFIED: json.dumps(cred(C, unified=True)), SESSION: ""}
        self.assertEqual(S.ident(before)[0], "mixed")
        self._stuck(before, "两次登录")

    def test_l2_before_was_unrecognisable(self):
        before = {LEGACY: "{切换前就认不出的令牌", SCOPE: "那时的 scope"}
        self.assertEqual(S.ident(before)[0], "unknown")
        self._stuck(before, "认不出")

    def test_l3_before_really_was_logged_out(self):
        """对照：切换前真的是没登录，才说「没登录」。"""
        self.make_journal({}, B, {LEGACY: json.dumps(cred(B))})
        self.write_pool({"version": S.POOL_VERSION, "accounts": []})
        S.apply_exact(self.home, {LEGACY: JUNK})
        rc, out, _err = self.call("recover")
        self.assertEqual(rc, 1)
        head = next(ln for ln in out.splitlines() if ln.startswith("有一次没做完的切换"))
        self.assertIn("没登录", head)

    def test_l4_start_time_at_the_edge_of_the_calendar_is_still_shown(self):
        """开始时间是日历顶到头的年份（换算成北京时间会溢出）：recover 照样把情况摆出来，不落到「意外错误」。"""
        before = {LEGACY: json.dumps(cred(A)), UNIFIED: json.dumps(cred(C, unified=True))}
        self.make_journal(before, B, {LEGACY: json.dumps(cred(B))}, started_at="9999-12-31T23:59:59+00:00")
        self.write_pool({"version": S.POOL_VERSION, "accounts": []})
        live = {LEGACY: JUNK}
        S.apply_exact(self.home, live)
        rc, out, err = self.call("recover")
        self.assertEqual(rc, 1)
        self.assertEqual(err, "", "自动的办法没把握只是把情况摆出来，不是出错")
        head = next(ln for ln in out.splitlines() if ln.startswith("有一次没做完的切换"))
        self.assertIn(f"切到 {B}", head)
        self.assertIn("23:59:59", head)
        self.assertIn("recover --restore", out)
        self.assertEqual(self.live_files(), live)
        self.assertTrue(self.journal_exists())


# ======================================================================== M. 带 skip 的撤回说明

class SkipWordingTest(TxnCheckBase):
    """PLAN 第一节：用了 skip 的撤回，说明里按完整的现场（包括被点名的文件）照实说现在登录的是谁。
    （别的登录、两次登录混着这两种在 test_mutation_gaps.py 的 test_10g / test_10i 里。）"""

    def _use_while_old_session_refreshes(self, seed, temail):
        before, target = seed()
        self.stable_tokens()
        t_rec = self.acct(1)
        a_newer = newer(before[LEGACY])
        real = S._run_ops
        hits = []
        self.clear_calls()

        def refreshed_then_apply(h, ops, expect):
            if h == self.home and expect == before and ops[0][0] == LEGACY and not hits:
                hits.append((self.read_journal()["step"], self.live_files(), ops))
                self.put(LEGACY, a_newer)  # 正要覆盖或移除老令牌，旧会话先刷新了它
            return real(h, ops, expect)

        with mock.patch.object(S, "_run_ops", refreshed_then_apply):
            rc, out, err = self.call("use", "2")
        scene = before if temail == B else {**before, UNIFIED: target[UNIFIED]}
        self.assertEqual(hits, [(1 if temail == B else 2, scene, [(LEGACY, target.get(LEGACY))])])
        self.assertEqual(self.counts(), (1, 0))
        self.assertEqual(rc, 1)
        self.assertIn(os.path.basename(LEGACY), err, "要点名是哪个文件被改了")
        self.assertIn("刚被别的程序改了", err)
        self.assertIn(f"现在登录的是 {A}", err)
        self.assertNotIn("没登录", err)
        self.assertNotIn("已切换到", out + err)
        self.assertEqual(self.live_files(), dict(before, **{LEGACY: a_newer}),
                         "原号刷新过的那份原样留着；这次已经放进去的（a→u 时是 u 的新版令牌）撤掉，别的没动过")
        self.assertFalse(self.journal_exists())
        self.assertEqual(self.acct(0)["files"], before)
        self.assert_pending_target(1, t_rec)

    def test_m1_ab_refreshed_original_written_into_the_named_file(self):
        self._use_while_old_session_refreshes(self.seed_ab, B)

    def test_m2_au_refreshed_original_written_into_the_named_file(self):
        self._use_while_old_session_refreshes(self.seed_au, U)


# ======================================================================== N. 记录不合格但读得出 JSON

class BadJournalHintTest(TxnCheckBase):
    """PLAN 第一节 recover：记录不合格时只能 --discard；不带 --discard 时尽量把记录里写的
    「切到谁、什么时候开始」和现场现在是谁说出来。"""

    def _old_journal(self, before, target):
        self.write_raw_journal(json.dumps({"target_email": U, "started_at": "2026-12-19T01:02:03+00:00",
                                           "before": before, "target_files": target, "undo": True}))
        return self.journal_bytes()

    def test_n1_journal_written_by_0_4(self):
        before, target = self.seed_au()
        raw = self._old_journal(before, target)
        pool_raw = self.pool_bytes()
        self.clear_calls()
        for argv in (["recover"], ["recover", "--restore"]):
            with self.subTest(argv=argv):
                rc, out, err = self.call(*argv)
                self.assertEqual(rc, 1, "不合格的记录只能 --discard")
                self.assertIn(f"切到 {U}", err)
                self.assertIn(f"现在登录的是 {A}", err)
                self.assertIn("09:02:03", err, "开始时间按北京时间说")
                self.assertIn("--discard", err)
                self.assertEqual(self.journal_bytes(), raw)
                self.assertEqual(self.live_files(), before)
                self.assertEqual(self.pool_bytes(), pool_raw)
        self.assertEqual(self.counts(), (0, 0))

        rc, out, err = self.call("recover", "--discard")
        self.assertEqual(rc, 0, err)
        self.assertFalse(self.journal_exists())
        (bad,) = self.leftovers("switch-journal.json.bad-")
        self.assertEqual(self.read_bytes(os.path.join(self.data_dir, bad)), raw)
        self.assertEqual(self.live_files(), before)
        self.assertEqual(self.pool_bytes(), pool_raw)

    def test_n3_hint_survives_a_start_time_at_the_edge_of_the_calendar(self):
        before, target = self.seed_au()
        self.write_raw_journal(json.dumps({"target_email": U, "started_at": "9999-12-31T23:59:59+00:00",
                                           "before": before, "target_files": target}))
        raw = self.journal_bytes()
        rc, _out, err = self.call("recover")
        self.assertEqual(rc, 1)
        self.assertNotIn("意外错误", err)
        self.assertIn(f"切到 {U}", err)
        self.assertIn(f"现在登录的是 {A}", err)
        self.assertIn("--discard", err)
        self.assertEqual(self.journal_bytes(), raw)
        self.assertEqual(self.live_files(), before)

    def test_n2_hint_describes_the_scene_as_it_is_now(self):
        """现场停在那次切换的中途（目标已经放进去）：照实说现在登录的是目标，不动它。"""
        before, target = self.seed_au()
        raw = self._old_journal(before, target)
        S.apply_exact(self.home, target)
        rc, _out, err = self.call("recover")
        self.assertEqual(rc, 1)
        self.assertIn(f"切到 {U}", err)
        self.assertIn(f"现在登录的是 {U}", err)
        self.assertEqual(self.live_files(), target)
        self.assertEqual(self.journal_bytes(), raw)

        S.apply_exact(self.home, {})
        rc, _out, err = self.call("recover")
        self.assertEqual(rc, 1)
        self.assertIn("没登录", err)
        self.assertEqual(self.live_files(), {})


# ======================================================================== 没了结时的提示带上原因

class UnrecoveredSaysWhyTest(TxnCheckBase):
    def test_x1_verification_failure_reason_survives_a_stuck_rollback(self):
        before, target = self.seed_ab()
        self.stable_tokens()
        self.set_pooled(1, cred(B, access="BAD-token"))
        target = dict(self.acct(1)["files"])
        b_rec = self.acct(1)
        patch, hits = self.before_rollback(lambda: self.put(LEGACY, JUNK))  # 撤回动手之前，令牌文件被写成了认不出的东西
        self.clear_calls()
        with patch:
            rc, out, err = self.call("use", "2")
        self.assertEqual(hits, [target])
        self.assertEqual(rc, 1)
        self.assertEqual(self.counts(), (1, 1))
        self.assertIn("agyswap recover", err)
        self.assertIn("Not signed in", err, "为什么没切成（agy 说没登录）不能因为撤回卡住就不说了")
        self.assertEqual(self.live_files(), dict(target, **{LEGACY: JUNK}))
        j = self.read_journal()
        self.assertEqual((j["before"], j["target_files"], j["step"], j["verifying"]), (before, target, 2, True))
        self.assertNotIn("undone", j)
        self.assertEqual(self.acct(0)["files"], before)
        self.assert_pending_target(1, b_rec)


if __name__ == "__main__":
    unittest.main()
