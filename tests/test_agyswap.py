"""agyswap 的测试：每个用例一个临时 HOME，用假 agy 代替真 agy。

两种跑法混着用：
- run_swap(...)：起一个真的 agyswap 子进程，测命令行整体行为。
- call(...)：在测试进程里直接调 agyswap.main，方便用 mock 在指定位置注入故障
  （Ctrl-C、磁盘满、别的程序改登录……）。
"""
import contextlib
import datetime
import fcntl
import hashlib
import importlib.util
import io
import json
import os
import stat
import subprocess
import sys
import tempfile
import unittest
from unittest import mock

HERE = os.path.dirname(os.path.abspath(__file__))
ROOT = os.path.dirname(HERE)
AGYSWAP = os.path.join(ROOT, "agyswap.py")
FAKE = os.path.join(HERE, "fake_agy.py")
LEGACY = ".gemini/antigravity-cli/antigravity-oauth-token"
UNIFIED = ".gemini/antigravity-cli/antigravity-oauth-token-unified"
SESSION = UNIFIED + "-session"
SCOPE = ".config/antigravity/credential-user-scope"
A, B, C = "a@x.com", "b@y.com", "c@z.com"

_spec = importlib.util.spec_from_file_location("agyswap", AGYSWAP)
S = importlib.util.module_from_spec(_spec)
_spec.loader.exec_module(S)


def cred(email, access="ok", unified=False, rt=None, expiry=None):
    c = {
        "token": {"access_token": access, "token_type": "Bearer", "refresh_token": rt or "rt-" + email},
        "auth_method": "consumer",
        "id_token_email": email,
    }
    if expiry:
        c["token"]["expiry"] = expiry
    if unified:
        c["unified"] = True
    return c


class Base(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.home = self.tmp.name
        self.calls = os.path.join(self.home, "calls.jsonl")
        self.quota = os.path.join(self.home, "quota.json")
        self.env = {
            "PATH": os.environ.get("PATH", "/usr/bin:/bin"),
            "HOME": self.home,
            "AGYSWAP_AGY": FAKE,
            "AGYSWAP_ALLOW_NO_TTY": "1",
            "FAKE_AGY_LOG": self.calls,
            "FAKE_AGY_QUOTA": self.quota,
            "LANG": "C.UTF-8",
        }
        penv = mock.patch.dict(os.environ, self.env, clear=True)
        penv.start()
        self.addCleanup(penv.stop)

    # ---- 测试 HOME 里 agy 的登录文件
    def path(self, rel):
        return os.path.join(self.home, rel)

    def exists(self, rel):
        return os.path.lexists(self.path(rel))

    def put(self, rel, text):
        os.makedirs(os.path.dirname(self.path(rel)), exist_ok=True)
        with open(self.path(rel), "w", encoding="utf-8") as f:
            f.write(text)
        os.chmod(self.path(rel), 0o600)

    def read(self, rel):
        with open(self.path(rel), encoding="utf-8") as f:
            return f.read()

    def set_live(self, c, rel=LEGACY):
        """把 agy 的登录换成 c（先清掉别的登录文件，等于有人重新登录了）。"""
        for r in (LEGACY, UNIFIED, SESSION):
            if self.exists(r):
                os.unlink(self.path(r))
        self.put(rel, json.dumps(c))

    def live(self):
        for r in (UNIFIED, LEGACY):
            if self.exists(r):
                return json.loads(self.read(r))
        return None

    def live_email(self):
        c = self.live()
        return c and c["id_token_email"]

    # ---- 账号池
    @property
    def data_dir(self):
        return os.path.join(self.home, ".local", "share", "agyswap")

    @property
    def pool_path(self):
        return os.path.join(self.data_dir, "accounts.json")

    def pool(self):
        with open(self.pool_path, encoding="utf-8") as f:
            return json.load(f)

    def write_pool(self, pool):
        with open(self.pool_path, "w", encoding="utf-8") as f:
            json.dump(pool, f)

    def acct(self, i):
        return self.pool()["accounts"][i]

    def assert_pending_target(self, idx, original):
        """预写已经落盘，但未提交也没记入拒绝结果：只多一个重查记号。"""
        pool = self.pool()
        self.assertEqual(pool["accounts"][idx], {**original, "auto_recheck": True})
        self.assertIs(pool["accounts"][idx]["auto_recheck"], True)
        self.assertNotIn("last_txn", pool)
        self.assertNotIn("last_switch_at", pool)

    def emails(self):
        return [a["email"] for a in self.pool()["accounts"]]

    def pooled(self, i, rel=LEGACY):
        return json.loads(self.acct(i)["files"][rel])

    def set_pooled(self, i, c, rel=LEGACY, **fields):
        pool = self.pool()
        pool["accounts"][i]["files"][rel] = json.dumps(c)
        pool["accounts"][i].update(fields)
        self.write_pool(pool)

    def weekly(self, i):
        return self.acct(i)["usage"]["buckets"]["gemini-weekly"]["remaining"]

    def set_quota(self, **by_email):
        with open(self.quota, "w", encoding="utf-8") as f:
            json.dump(by_email, f)

    def agy_calls(self):
        with open(self.calls, encoding="utf-8") as f:
            return [json.loads(line) for line in f]

    def clear_calls(self):
        open(self.calls, "w").close()

    def leftovers(self, prefix):
        return sorted(n for n in os.listdir(self.data_dir) if n.startswith(prefix))

    def journal_exists(self):
        return os.path.exists(os.path.join(self.data_dir, "switch-journal.json"))

    def make_journal(self, before, temail, tfiles, **over):
        """在磁盘上放一份合格的切换记录（就像进程在切换中途被杀留下的），返回这份记录。
        step（做到第几步）默认写成「全部做完」：记录要动的每个文件都算碰过。要模拟「记录刚写下、一个文件
        都还没碰」传 step=0；要模拟做到一半，传对应的步数（见 S.switch_plan）。"""
        j = S.new_journal(before, temail, tfiles)
        j["step"] = len(S.switch_plan(before, tfiles))
        j.update(over)
        os.makedirs(self.data_dir, exist_ok=True)
        with open(os.path.join(self.data_dir, "switch-journal.json"), "w", encoding="utf-8") as f:
            json.dump(j, f)
        return j

    def assert_hold(self, j, *paths):
        """首次停下只允许多出证据；核实路径、缺失与原始字节摘要。"""
        with open(S.journal_path(), 'rb') as f:
            disk = json.load(f)
        self.assertEqual(set(disk["hold"]), {"reason", "files"})
        self.assertEqual(disk, {**j, "hold": disk["hold"]})
        self.assertTrue(disk["hold"]["reason"])
        live = self.live_files()
        self.assertEqual(disk["hold"]["files"], {
            r: hashlib.sha256(live[r].encode()).hexdigest() if r in live else None for r in paths})
        return disk

    def live_files(self):
        return S.snapshot(self.home).files

    # ---- 两种跑法
    def run_swap(self, *args, stdin="", ok=True):
        r = subprocess.run([sys.executable, AGYSWAP, *args], env=self.env, input=stdin,
                           capture_output=True, text=True, timeout=120)
        if ok:
            self.assertEqual(r.returncode, 0, msg=f"stdout={r.stdout}\nstderr={r.stderr}")
        else:
            self.assertNotEqual(r.returncode, 0, msg=f"本该失败却成功了：{r.stdout}")
        return r

    def call(self, *argv):
        """在本进程里跑 agyswap，返回 (退出码, 标准输出, 标准错误)。"""
        out, err = io.StringIO(), io.StringIO()
        with contextlib.redirect_stdout(out), contextlib.redirect_stderr(err):
            rc = S.main(list(argv))
        return rc, out.getvalue(), err.getvalue()

    def seed(self):
        """池里 #1 a@x.com、#2 b@y.com（都验证过），agy 登录着 b。"""
        self.set_live(cred(A))
        self.run_swap("save")
        self.set_live(cred(B))
        self.run_swap("save")

    def low(self):
        """seed 之后把当前号 b 的 Gemini 5 小时额度设成 0。"""
        self.seed()
        self.set_quota(**{B: {"gemini-5h": 0}})


# ======================================================================== 基本功能

class SaveTest(Base):
    def test_save_adds_then_updates_after_verifying(self):
        self.set_live(cred(A))
        self.run_swap("save")
        self.assertEqual(self.emails(), [A])
        self.assertTrue(self.acct(0)["check_ok"])
        self.assertEqual(self.pooled(0), self.live(), "池里存的就是刚验证过的现场那一份")
        self.set_live(cred(A, access="newer"))  # 同一次登录（刷新令牌相同）的另一个版本
        r = self.run_swap("save")
        self.assertEqual(self.emails(), [A])
        self.assertEqual(self.pooled(0)["token"]["access_token"], "newer+r")
        self.assertEqual(self.pooled(0), self.live())
        self.assertIn("#1", r.stdout)

    def test_same_login_that_no_longer_works_does_not_replace_pool(self):
        """同一次登录、但现场这份查额度被拒：池里验证过的那份不能被它换掉。"""
        self.set_live(cred(A))
        self.run_swap("save")
        kept = self.acct(0)["files"]
        self.set_live(cred(A, access="BAD"))
        r = self.run_swap("save", ok=False)
        self.assertIn("已经失效", r.stderr)
        self.assertEqual(self.acct(0)["files"], kept)
        self.assertTrue(self.acct(0)["broken"])

    def test_save_without_login_fails(self):
        self.assertIn("没登录", self.run_swap("save", ok=False).stderr)

    def test_files_are_private(self):
        self.set_live(cred(A))
        self.run_swap("save")
        self.assertEqual(stat.S_IMODE(os.stat(self.pool_path).st_mode), 0o600)
        self.assertEqual(stat.S_IMODE(os.stat(self.data_dir).st_mode), 0o700)

    def test_login_files_kept_verbatim_including_scope(self):
        raw = '{"token": {"access_token": "ok", "refresh_token": "r"}, "id_token_email": "a@x.com", "future_field": [1, 2]}'
        self.put(LEGACY, raw)
        self.put(SCOPE, "uabcdef0123456789")
        self.run_swap("save")
        files = self.acct(0)["files"]
        self.assertEqual(files[LEGACY], self.read(LEGACY), "池里存的和验证后现场的文件逐字相同")
        self.assertEqual(json.loads(files[LEGACY])["future_field"], [1, 2], "不认识的字段也原样留着")
        self.assertEqual(files[SCOPE], "uabcdef0123456789")

    def test_only_known_login_files_are_captured(self):
        self.set_live(cred(A))
        for name in ("settings.json", "mcp-oauth-tokens.json", "installation_id",
                     "antigravity-oauth-token.old", "antigravity-oauth-token.bak.1"):
            self.put(".gemini/antigravity-cli/" + name, "{}")
        self.run_swap("save")
        self.assertEqual(list(self.acct(0)["files"]), [LEGACY])

    def test_old_pool_format_is_migrated(self):
        self.set_live(cred(B))
        os.makedirs(self.data_dir, mode=0o700)
        self.write_pool({"version": 1, "accounts": [
            {"email": A, "credential": json.dumps(cred(A)), "saved_at": "2026-12-19T04:50:00+00:00"}]})
        self.run_swap("use", "1")
        self.assertEqual(self.live_email(), A)
        self.assertIn("files", self.acct(0))
        self.assertNotIn("credential", self.acct(0))

    def test_save_refuses_dead_login(self):
        self.set_live(cred(A, access="REVOKED"))
        r = self.run_swap("save", ok=False)
        self.assertIn("已经失效", r.stderr)
        self.assertFalse(os.path.exists(self.pool_path) and self.emails())

    def test_save_refuses_when_login_cannot_be_verified(self):
        """网络不通、没法确认这份登录能用：不存。池里的号都必须是验证过的。"""
        self.set_live(cred(A, access="NET"))
        r = self.run_swap("save", ok=False)
        self.assertIn("没法确认", r.stderr)
        self.assertFalse(os.path.exists(self.pool_path) and self.emails())


class UseTest(Base):
    def test_use_switches_and_syncs_outgoing(self):
        self.seed()
        r = self.run_swap("use", "1")
        self.assertEqual(self.live_email(), A)
        # 切走前查过 b 的额度，假 agy 刷新过 b 的令牌，池里要存刷新后的那份
        self.assertEqual(self.pooled(1)["token"]["access_token"], "ok+r+r")
        # 切过去后验证过 a，a 的刷新也要回写到池里
        self.assertEqual(self.pooled(0), self.live())
        self.assertIn(A, r.stdout)
        self.assertEqual(stat.S_IMODE(os.stat(self.path(LEGACY)).st_mode), 0o600)
        self.assertIn("last_switch_at", self.pool())
        self.assertFalse(self.journal_exists())

    def test_use_by_substring_and_next(self):
        self.seed()
        self.run_swap("use", "x.com")
        self.assertEqual(self.live_email(), A)
        self.run_swap("use", "next")
        self.assertEqual(self.live_email(), B)
        self.run_swap("use", "next")
        self.assertEqual(self.live_email(), A)

    def test_ambiguous_and_missing_targets(self):
        self.seed()
        self.assertIn("多个", self.run_swap("use", "@", ok=False).stderr)
        self.assertIn("没有", self.run_swap("use", "zzz", ok=False).stderr)
        self.assertIn("没有第 9 个", self.run_swap("use", "9", ok=False).stderr)
        self.assertEqual(self.live_email(), B)

    def test_use_current_is_noop_and_keeps_pool(self):
        self.seed()
        with open(self.pool_path, "rb") as f:
            before_pool = f.read()
        before_live = self.read(LEGACY)
        self.clear_calls()
        r = self.run_swap("use", "2")
        self.assertIn("已经是", r.stdout)
        self.assertEqual(self.read(LEGACY), before_live)
        with open(self.pool_path, "rb") as f:
            self.assertEqual(f.read(), before_pool, "不用切的时候池文件一个字节都不该变")
        self.assertEqual(self.agy_calls(), [], "不用切的时候不该调 agy")

    def test_unsaved_live_login_is_saved_before_switch(self):
        self.seed()
        self.set_live(cred(C))
        r = self.run_swap("use", "1")
        self.assertIn(C, self.emails())
        self.assertIn("原来不在池里", r.stdout)
        self.assertEqual(self.live_email(), A)

    def test_bad_target_rolls_back(self):
        self.seed()
        self.set_pooled(0, cred(A, access="BAD"))
        r = self.run_swap("use", "1", ok=False)
        self.assertIn("已恢复", r.stderr)
        self.assertEqual(self.live_email(), B)
        self.assertTrue(self.acct(0).get("broken"))
        self.assertFalse(self.journal_exists())

    def test_target_revoked_but_status_ok_rolls_back(self):
        """login --status 说已登录、查额度才发现令牌作废：也要撤回，并标登录失效。"""
        self.seed()
        self.set_pooled(0, cred(A, access="REVOKED"))
        r = self.run_swap("use", "1", ok=False)
        self.assertIn("invalid_grant", r.stderr)
        self.assertIn("已恢复", r.stderr)
        self.assertEqual(self.live_email(), B)
        self.assertTrue(self.acct(0).get("broken"))

    def test_network_error_keeps_switch_with_warning(self):
        self.seed()
        self.set_pooled(0, cred(A, access="NET"))
        r = self.run_swap("use", "1")
        self.assertEqual(self.live_email(), A)
        self.assertIn("查额度失败", r.stdout + r.stderr)
        self.assertFalse(self.acct(0).get("broken"))

    def test_empty_pool_and_empty_target(self):
        self.set_live(cred(A))
        self.assertIn("空", self.run_swap("use", "1", ok=False).stderr)
        self.run_swap("save")
        self.assertIn("没写要哪个账号", self.run_swap("use", "", ok=False).stderr)
        self.assertIn("没写要哪个账号", self.run_swap("use", "   ", ok=False).stderr)
        self.assertEqual(self.live_email(), A)

    def test_switch_between_old_and_new_style_logins(self):
        """老登录和新版登录文件名不同：切过去要放新文件、拿走旧文件，切回来反过来。"""
        self.set_live(cred(A))
        self.put(SCOPE, "uaaaaaaaaaaaaaaaa")
        self.run_swap("save")
        self.run_swap("add", stdin="u@new.com\n")
        self.assertEqual(self.emails(), [A, "u@new.com"])
        self.assertEqual(sorted(self.acct(1)["files"]), [UNIFIED, SESSION])

        self.run_swap("use", "2")
        self.assertTrue(self.exists(UNIFIED) and self.exists(SESSION))
        self.assertFalse(self.exists(LEGACY), "老号的登录文件要拿走，不然两个号的文件并存")
        self.assertFalse(self.exists(SCOPE))
        self.assertEqual(self.live_email(), "u@new.com")

        self.run_swap("use", "1")
        self.assertTrue(self.exists(LEGACY))
        self.assertFalse(self.exists(UNIFIED) or self.exists(SESSION))
        self.assertEqual(self.read(SCOPE), "uaaaaaaaaaaaaaaaa")
        self.assertEqual(self.live_email(), A)


class AddTest(Base):
    def test_add_logs_in_isolated_and_leaves_live_alone(self):
        self.set_live(cred(A))
        before = self.read(LEGACY)
        r = self.run_swap("add", stdin="new@q.com\n")
        self.assertEqual(self.read(LEGACY), before)
        self.assertEqual(self.emails(), ["new@q.com"])
        self.assertTrue(self.acct(0)["check_ok"])  # 在隔离目录里查过新号额度
        self.assertEqual(self.leftovers("login-"), [])
        self.assertEqual(self.leftovers("iso-"), [])
        self.assertNotIn(self.home, {c["home"] for c in self.agy_calls()})
        self.assertIn("new@q.com", r.stdout)

    def test_add_cancelled(self):
        self.set_live(cred(A))
        r = self.run_swap("add", stdin="\n", ok=False)
        self.assertIn("没有登录成功", r.stderr)
        self.assertFalse(os.path.exists(self.pool_path) and self.emails())
        self.assertEqual(self.leftovers("login-"), [])

    def test_add_keeps_login_dir_when_nothing_was_found(self):
        """agy 说登录好了却找不到登录文件：目录必须留着，不能把刚登录的号删了。"""
        self.set_live(cred(A))
        r = self.run_swap("add", stdin="ghost@x.com\n", ok=False)
        self.assertIn("留着没删", r.stderr)
        kept = self.leftovers("login-")
        self.assertEqual(len(kept), 1)
        self.assertIn(kept[0], r.stderr)

    def test_add_needs_tty(self):
        del self.env["AGYSWAP_ALLOW_NO_TTY"]
        self.assertIn("终端", self.run_swap("add", stdin="x@x.com\n", ok=False).stderr)

    def test_add_from_dir_does_not_modify_source(self):
        self.set_live(cred(A))
        src = os.path.join(self.home, "kept")
        os.makedirs(os.path.join(src, ".gemini", "antigravity-cli"))
        token = os.path.join(src, UNIFIED)
        with open(token, "w", encoding="utf-8") as f:
            json.dump(cred("u@kept.com", unified=True), f)
        with open(token, "rb") as f:
            before = f.read()
        r = self.run_swap("add", "--from", src)
        self.assertEqual(self.emails(), ["u@kept.com"])
        with open(token, "rb") as f:
            self.assertEqual(f.read(), before, "导入不能改动来源目录里的文件")
        self.assertEqual(self.pooled(0, UNIFIED)["token"]["access_token"], "ok+r", "池里存的是验证时刷新过的那份")
        self.assertEqual(self.live_email(), A)
        self.assertIn("u@kept.com", r.stdout)

    def test_add_does_not_overwrite_when_new_login_is_rejected(self):
        """新登录查额度被明确拒绝：不能覆盖池里原来那份，也不能报成功。"""
        self.seed()
        good = self.acct(0)["files"]
        src = os.path.join(self.home, "src")
        os.makedirs(os.path.join(src, ".gemini", "antigravity-cli"))
        with open(os.path.join(src, LEGACY), "w", encoding="utf-8") as f:
            json.dump(cred(A, access="REVOKED", rt="rt-other"), f)
        r = self.run_swap("add", "--from", src, ok=False)
        self.assertIn("被拒", r.stderr)
        self.assertEqual(self.acct(0)["files"], good)
        self.assertFalse(self.acct(0).get("broken"))

    def test_add_does_not_replace_verified_login_with_unverifiable_one(self):
        self.seed()
        good = self.acct(0)["files"]
        src = os.path.join(self.home, "src")
        os.makedirs(os.path.join(src, ".gemini", "antigravity-cli"))
        with open(os.path.join(src, LEGACY), "w", encoding="utf-8") as f:
            json.dump(cred(A, access="NET", rt="rt-other"), f)
        r = self.run_swap("add", "--from", src, ok=False)
        self.assertIn("没法确认新登录能用", r.stderr)
        self.assertEqual(self.acct(0)["files"], good)

    def test_add_without_a_startable_agy_does_not_leave_login_directory(self):
        self.seed()
        before, pool = self.live_files(), self.pool()
        self.put("non-executable-agy", "not an executable")
        for agy, message in ((None, "找不到 agy"), (self.path("non-executable-agy"), "运行 agy 失败")):
            with self.subTest(agy=agy):
                self.clear_calls()
                with mock.patch.dict(os.environ, {"PATH": self.path("empty-path")}):
                    if agy is None:
                        del os.environ["AGYSWAP_AGY"]
                    else:
                        os.environ["AGYSWAP_AGY"] = agy
                    rc, _out, err = self.call("add")
                self.assertEqual(rc, 1)
                self.assertIn(message, err)
                self.assertEqual(self.leftovers("login-"), [])
                self.assertEqual(self.live_files(), before)
                self.assertEqual(self.pool(), pool)
                self.assertFalse(self.journal_exists())
                self.assertEqual(self.agy_calls(), [])

class ListRmTest(Base):
    def test_list_json_has_no_secrets(self):
        self.seed()
        r = self.run_swap("list", "--json")
        data = json.loads(r.stdout)
        self.assertEqual(data["active"], B)
        self.assertEqual([a["email"] for a in data["accounts"]], [A, B])
        self.assertNotIn("rt-", r.stdout)
        self.assertNotIn("access_token", r.stdout)
        b = data["accounts"][1]
        self.assertTrue(b["active"] and b["fresh"])
        self.assertFalse(data["accounts"][0]["fresh"], "a 这次没查，用的是缓存")
        self.assertAlmostEqual(b["usage"]["buckets"]["gemini-weekly"]["remaining"], 0.75)

    def test_default_command_accepts_list_flags(self):
        self.seed()
        self.assertEqual(json.loads(self.run_swap("--json").stdout)["active"], B)
        self.assertIn(A, self.run_swap("--cached").stdout)

    def test_list_table_text(self):
        self.set_live(cred(A))
        self.run_swap("save")
        r = self.run_swap("list")
        self.assertIn(A, r.stdout)
        self.assertIn("25%", r.stdout)
        self.assertNotIn("rt-", r.stdout)

    def test_list_cached_does_not_call_agy(self):
        self.set_live(cred(A))
        self.run_swap("save")
        self.clear_calls()
        self.run_swap("list", "--cached")
        self.assertEqual(self.agy_calls(), [])

    def test_list_refresh_queries_others_in_isolation(self):
        self.seed()
        self.clear_calls()
        r = self.run_swap("list", "--refresh", "--json")
        data = json.loads(r.stdout)
        self.assertAlmostEqual(data["accounts"][0]["usage"]["buckets"]["gemini-weekly"]["remaining"], 0.25)
        self.assertTrue(data["accounts"][0]["fresh"])
        usage_homes = [c["home"] for c in self.agy_calls() if c["args"] == ["usage", "--json"]]
        self.assertEqual(usage_homes[0], self.home, "当前号在真实 HOME 查")
        self.assertEqual(len(usage_homes), 2)
        self.assertTrue(usage_homes[1].startswith(self.data_dir + "/iso-"), "另一个号在临时目录查")
        # 现场还是 b 这一次登录，只是令牌被它自己刷新了；没有被 a 的文件替换
        self.assertEqual(self.live()["token"]["refresh_token"], "rt-" + B)
        self.assertEqual(self.leftovers("iso-"), [])
        self.assertEqual(self.pooled(0)["token"]["access_token"], "ok+r+r", "临时目录里刷新过的令牌要存回池里")

    def test_list_hints_unsaved_login(self):
        self.set_live(cred(A))
        self.assertIn("agyswap save", self.run_swap("list").stdout)

    def test_list_json_reports_failed_query(self):
        """当前号查不了的时候，JSON 不能装作没事。"""
        self.seed()
        self.set_live(cred(B, access="BAD"))
        data = json.loads(self.run_swap("list", "--json").stdout)
        b = data["accounts"][1]
        self.assertTrue(b["broken"])
        self.assertFalse(b["fresh"])
        self.assertTrue(b["last_error"])
        self.assertTrue(any("失败" in w for w in data["warnings"]))

    def test_rm_only_touches_pool(self):
        self.seed()
        self.run_swap("rm", B, "-y")
        self.assertEqual(self.emails(), [A])
        self.assertEqual(self.live_email(), B)

    def test_rm_needs_confirmation(self):
        self.set_live(cred(A))
        self.run_swap("save")
        self.run_swap("rm", "1", stdin="n\n", ok=False)
        self.assertEqual(self.emails(), [A])
        self.run_swap("rm", "1", stdin="y\n")
        self.assertEqual(self.emails(), [])

    def test_rm_rejects_empty_and_fuzzy_targets_with_yes(self):
        """脚本里变量为空（rm "" -y）不能把唯一的号删了；-y 只认编号或完整邮箱。"""
        self.set_live(cred(A))
        self.run_swap("save")
        self.assertIn("没写要哪个账号", self.run_swap("rm", "", "-y", ok=False).stderr)
        self.assertIn("完整邮箱", self.run_swap("rm", "x.com", "-y", ok=False).stderr)
        self.assertEqual(self.emails(), [A])

    def test_rm_does_not_hold_lock_while_waiting_for_answer(self):
        self.seed()

        def answer(_prompt):
            with open(os.path.join(self.data_dir, ".lock")) as fd:
                fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)  # 拿不到锁会抛 BlockingIOError
            return "n"

        with mock.patch("builtins.input", answer):
            rc, _out, err = self.call("rm", "1")
        self.assertEqual(rc, 1)
        self.assertIn("没删", err)

    def test_status(self):
        self.set_live(cred(A))
        self.run_swap("save")
        r = self.run_swap("status")
        self.assertIn(A, r.stdout)
        self.assertIn("#1", r.stdout)


    def test_status_missing_agy_is_not_reported_as_lock_contention(self):
        self.set_live(cred(A))
        before = self.live_files()
        self.clear_calls()
        with mock.patch.dict(os.environ, {"PATH": self.path("empty-path")}):
            del os.environ["AGYSWAP_AGY"]
            rc, out, err = self.call("status")
        self.assertEqual(rc, 1)
        self.assertIn("找不到 agy", err)
        self.assertNotIn("占着账号池", out + err)
        self.assertEqual(self.live_files(), before)
        self.assertFalse(os.path.exists(self.pool_path))
        self.assertFalse(self.journal_exists())
        self.assertEqual(self.agy_calls(), [])

    def test_status_lock_timeout_does_not_call_agy(self):
        self.seed()
        before, pool = self.live_files(), self.pool()
        self.clear_calls()
        with open(os.path.join(self.data_dir, ".lock")) as fd:
            fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
            with mock.patch.object(S.time, "monotonic", side_effect=[0, 5]), \
                    mock.patch.object(S, "_service_state", return_value="未运行"):
                rc, out, err = self.call("status")
        self.assertEqual(rc, 0, err)
        self.assertIn("占着账号池", out)
        self.assertEqual(self.agy_calls(), [])
        self.assertEqual(self.live_files(), before)
        self.assertEqual(self.pool(), pool)
        self.assertFalse(self.journal_exists())


class ConfigTest(Base):
    def test_defaults_set_and_validate(self):
        self.assertIn("threshold = 5", self.run_swap("config").stdout)
        self.run_swap("config", "threshold", "10")
        self.assertEqual(self.run_swap("config", "threshold").stdout.strip(), "10")
        self.assertIn("0 到 99", self.run_swap("config", "threshold", "150", ok=False).stderr)
        self.assertIn("60 到 86400", self.run_swap("config", "interval", "5", ok=False).stderr)
        self.assertIn("没有", self.run_swap("config", "nope", "1", ok=False).stderr)
        self.run_swap("config", "scope", "all")
        self.assertIn("gemini 或 all", self.run_swap("config", "scope", "x", ok=False).stderr)

    def test_bad_values_in_config_file_fall_back_to_defaults(self):
        """手改配置损坏：默认值仍可展示，但整轮应停止，不查询。"""
        self.seed()
        with open(os.path.join(self.data_dir, "config.json"), "w", encoding="utf-8") as f:
            json.dump({"interval": None, "threshold": "abc", "scope": 7, "min_dwell": 30}, f)
        cfg, problems = S.load_config()
        self.assertEqual((cfg["interval"], cfg["threshold"], cfg["scope"], cfg["min_dwell"]), (300, 5, "gemini", 30))
        self.assertEqual(len(problems), 3)
        self.clear_calls()
        r = self.run_swap("auto", "--once")
        self.assertIn("本轮跳过", r.stdout)
        self.assertIn("不合法", r.stdout)
        with open(os.path.join(self.data_dir, "config.json"), "w", encoding="utf-8") as f:
            f.write("{not json")
        self.assertIn("读不了", self.run_swap("auto", "--once").stdout)
        self.assertEqual(self.agy_calls(), [])

    def test_redirecting_env_is_refused(self):
        self.seed()
        self.env["GEMINI_HOME"] = "/somewhere/else"
        self.assertIn("GEMINI_HOME", self.run_swap("list", ok=False).stderr)


    def test_relative_xdg_matching_default_directory_is_still_refused(self):
        self.set_live(cred(A))
        before = self.live_files()
        self.clear_calls()
        # 相对于进程当前目录确实是测试 HOME 的默认配置目录；仍然必须拒绝。
        rel = os.path.relpath(self.path(".config"), os.getcwd())
        with mock.patch.dict(os.environ, {"XDG_CONFIG_HOME": rel}):
            rc, _out, err = self.call("save")
        self.assertEqual(rc, 1)
        self.assertIn("XDG_CONFIG_HOME", err)
        self.assertEqual(self.live_files(), before)
        self.assertEqual(self.agy_calls(), [])
        self.assertFalse(os.path.exists(self.pool_path))
        self.assertFalse(self.journal_exists())

    def test_recursion_error_serializing_pool_or_config_does_not_publish(self):
        self.seed()
        self.run_swap("config", "threshold", "10")
        self.put("no-refresh.json", '{"refresh_on_usage": false}')
        os.environ["FAKE_AGY_BEHAVIOR"] = self.path("no-refresh.json")
        before = self.live_files()
        for args, path in ((["config", "threshold", "12"], S.config_path()), (["save"], self.pool_path)):
            with self.subTest(command=args[0]):
                with open(path, "rb") as f:
                    original = f.read()
                self.clear_calls()
                with mock.patch.object(S.json, "dumps", side_effect=RecursionError("injected JSON depth")) as dumps:
                    rc, out, err = self.call(*args)
                dumps.assert_called_once()
                self.assertEqual(rc, 1)
                self.assertIn("有存不了的内容", err)
                self.assertIn("没保存", err)
                self.assertNotIn("意外错误", err)
                self.assertEqual(out, "")
                with open(path, "rb") as f:
                    self.assertEqual(f.read(), original)
                self.assertFalse(self.journal_exists())
                self.assertEqual(len(self.agy_calls()), 0 if args[0] == "config" else 1)
                self.assertEqual(self.live_files(), before)


# ======================================================================== 自动切换

class AutoTest(Base):
    def setUp(self):
        super().setUp()
        self.seed()  # #1 a，#2 b（当前）
        self.run_swap("config", "others_ttl", "0")
        self.run_swap("config", "min_dwell", "0")

    def test_switches_when_active_is_low(self):
        self.set_quota(**{B: {"gemini-5h": 0.02}, A: {"gemini-weekly": 0.8}})
        r = self.run_swap("auto", "--once")
        self.assertEqual(self.live_email(), A)
        self.assertIn("已切换", r.stdout)
        self.assertIn("实际剩 80%", r.stdout)

    def test_exactly_at_threshold_counts_as_low(self):
        self.set_quota(**{B: {"gemini-5h": 0.05}, A: {"gemini-weekly": 0.8}})
        self.run_swap("auto", "--once")
        self.assertEqual(self.live_email(), A)

    def test_stays_when_active_is_fine(self):
        self.set_quota(**{B: {"gemini-5h": 0.5, "gemini-weekly": 0.5}})
        r = self.run_swap("auto", "--once")
        self.assertEqual(self.live_email(), B)
        self.assertIn("够用", r.stdout)

    def test_stays_when_everyone_is_low(self):
        self.set_quota(**{B: {"gemini-weekly": 0.01}, A: {"gemini-5h": 0.0}})
        r = self.run_swap("auto", "--once")
        self.assertEqual(self.live_email(), B)
        self.assertIn("等恢复", r.stdout)

    def test_picks_the_account_with_most_left(self):
        self.set_live(cred(C))
        self.run_swap("save")  # #3 c，当前
        self.set_quota(**{C: {"gemini-5h": 0.0}, A: {"gemini-weekly": 0.3}, B: {"gemini-weekly": 0.9}})
        self.run_swap("auto", "--once")
        self.assertEqual(self.live_email(), B)

    def test_ignores_third_party_buckets_by_default(self):
        self.set_quota(**{B: {"3p-5h": 0.0, "3p-weekly": 0.0}})
        self.run_swap("auto", "--once")
        self.assertEqual(self.live_email(), B)
        self.run_swap("config", "scope", "all")
        self.set_quota(**{B: {"3p-5h": 0.0}, A: {"gemini-weekly": 0.9}})
        self.run_swap("auto", "--once")
        self.assertEqual(self.live_email(), A)

    def test_does_not_touch_unmanaged_login(self):
        self.set_live(cred("stranger@z.com"))
        self.set_quota(**{"stranger@z.com": {"gemini-5h": 0.0}})
        r = self.run_swap("auto", "--once")
        self.assertEqual(self.live_email(), "stranger@z.com")
        self.assertIn("不在池里", r.stdout)
        self.assertNotIn("stranger@z.com", self.emails())

    def test_min_dwell_prevents_flapping(self):
        self.run_swap("config", "min_dwell", "3600")
        self.set_quota(**{B: {"gemini-5h": 0.0}, A: {"gemini-weekly": 0.9}})
        self.run_swap("auto", "--once")
        self.assertEqual(self.live_email(), A)
        self.set_quota(**{A: {"gemini-5h": 0.0}, B: {"gemini-weekly": 0.9}})
        r = self.run_swap("auto", "--once")
        self.assertEqual(self.live_email(), A)
        self.assertIn("刚换过号", r.stdout)

    def test_broken_active_login_is_switched_away(self):
        self.set_live(cred(B, access="REVOKED"))  # status 说已登录，usage 的 invalid_grant 在标准错误里
        self.set_quota(**{A: {"gemini-weekly": 0.9}})
        r = self.run_swap("auto", "--once")
        self.assertEqual(self.live_email(), A, "当前号登录失效时要换到能用的号")
        self.assertIn("登录失效", r.stdout)
        self.assertTrue(self.acct(1).get("broken"))

    def test_network_error_on_active_is_not_treated_as_dead(self):
        """当前号查额度遇到网络错误：不能当成额度 0、更不能当成登录失效去换号。"""
        self.set_live(cred(B, access="NET"))
        self.set_quota(**{A: {"gemini-weekly": 0.9}})
        r = self.run_swap("auto", "--once")
        self.assertEqual(self.live_email(), B)
        self.assertIn("这轮不动", r.stdout)
        self.assertFalse(self.acct(1).get("broken"))

    def test_broken_candidate_is_skipped_and_not_requeried_every_cycle(self):
        self.set_pooled(0, cred(A, access="BAD"))
        self.set_quota(**{B: {"gemini-5h": 0.0}})
        self.clear_calls()
        for _ in range(3):
            r = self.run_swap("auto", "--once")
            self.assertEqual(self.live_email(), B)
            self.assertIn("等恢复", r.stdout)
        self.assertTrue(self.acct(0).get("broken"))
        isolated = [c for c in self.agy_calls() if c["home"] != self.home]
        self.assertEqual(len(isolated), 1, "已经知道登录失效的号，不该每轮都去查")

    def test_single_account_pool(self):
        self.run_swap("rm", "1", "-y")
        self.set_quota(**{B: {"gemini-5h": 0.0}})
        self.assertIn("没处可换", self.run_swap("auto", "--once").stdout)

    def test_second_auto_refuses_while_first_holds_lock(self):
        fd = os.open(os.path.join(self.data_dir, "auto.lock"), os.O_RDWR | os.O_CREAT, 0o600)
        try:
            fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
            self.assertIn("已经有一个", self.run_swap("auto", "--once", ok=False).stderr)
        finally:
            os.close(fd)

    def test_pause_and_resume(self):
        self.set_quota(**{B: {"gemini-5h": 0.0}, A: {"gemini-weekly": 0.9}})
        self.run_swap("pause", "30")
        r = self.run_swap("auto", "--once")
        self.assertIn("已暂停", r.stdout)
        self.assertEqual(self.live_email(), B)
        self.assertIn("已暂停", self.run_swap("status").stdout)
        self.run_swap("resume")
        self.run_swap("auto", "--once")
        self.assertEqual(self.live_email(), A)

    def test_candidate_whose_query_failed_is_not_chosen_on_old_numbers(self):
        """别的号缓存里还有 25%，但这一轮查它失败了：不能凭旧数字换过去。"""
        self.set_quota(**{B: {"gemini-5h": 0.0}})
        self.run_swap("list", "-r")  # a 有了新鲜缓存：25%
        self.set_pooled(0, cred(A, access="NET"))
        r = self.run_swap("auto", "--once")
        self.assertEqual(self.live_email(), B)
        self.assertIn("等恢复", r.stdout)
        self.assertIn("失败", r.stdout)

    def test_reports_real_numbers_when_target_turns_out_empty(self):
        """缓存说 a 还有 25%，换过去一查实际是 0：要照实说，而且不能因此触发「刚换过号」。"""
        self.run_swap("config", "others_ttl", "900")
        self.run_swap("config", "min_dwell", "3600")
        self.set_quota(**{B: {"gemini-5h": 0.0}})
        self.run_swap("list", "-r")  # a 缓存 25%，15 分钟内不重查
        self.set_quota(**{A: {"gemini-weekly": 0.0}, B: {"gemini-5h": 0.0}})
        r = self.run_swap("auto", "--once")
        self.assertIn("实际只剩 0%", r.stdout)
        self.assertNotIn("已切换", r.stdout)
        self.assertEqual(self.live_email(), B, "目标实际不够：要撤回来，不能留在一个用不了的号上")
        self.assertNotIn("last_switch_at", self.pool())
        self.assertEqual(self.weekly(0), 0)
        self.assertFalse(self.journal_exists())
        r = self.run_swap("auto", "--once")
        self.assertNotIn("刚换过号", r.stdout)
        self.assertIn("等恢复", r.stdout)

    def test_incomplete_quota_numbers_block_decisions(self):
        """Gemini 5 小时额度有、但没给数字：不能只凭周额度就判断。"""
        self.set_quota(**{B: {"gemini-5h": None, "gemini-weekly": 0.99}})
        r = self.run_swap("auto", "--once")
        self.assertIn("数字不全", r.stdout)
        self.assertEqual(self.live_email(), B)
        # 候选号的数字不全，也不能选它
        self.set_quota(**{B: {"gemini-5h": 0.0}, A: {"gemini-5h": None, "gemini-weekly": 0.99}})
        r = self.run_swap("auto", "--once")
        self.assertEqual(self.live_email(), B)
        self.assertIn("等恢复", r.stdout)

    def test_snapshot_past_reset_time_is_not_assumed_full(self):
        past = (datetime.datetime.now(datetime.timezone.utc) - datetime.timedelta(seconds=5)).isoformat()
        usage = {"buckets": {"gemini-5h": {"remaining": 0.01, "reset": past},
                             "gemini-weekly": {"remaining": 0.9, "reset": past}}}
        self.assertAlmostEqual(S.effective_remaining(usage, "gemini"), 0.01)
        self.assertTrue(S.reset_passed(usage, "gemini", S.now_utc()), "过了恢复时间的快照要标成该重查")
        usage["buckets"]["gemini-5h"].pop("remaining")
        self.assertIsNone(S.effective_remaining(usage, "gemini"))
        usage["buckets"]["gemini-5h"]["remaining"] = 0.01
        self.assertEqual(S.fmt_bucket(usage["buckets"]["gemini-5h"], S.now_utc()), "≈100%")


# ======================================================================== 审查里踩出来的坑

class ReloginTest(Base):
    """同一个邮箱不等于同一次登录。"""

    def relogin(self):
        self.set_live(cred(A, access="BAD"))          # 现场的 a 已经失效
        r = self.run_swap("add", stdin=A + "\n")      # 重新登录 a（新的刷新令牌）
        self.assertIn("不是刚才这一次登录", r.stdout)
        new = self.acct(0)["files"]
        self.assertEqual(self.pooled(0)["token"]["access_token"], "ok+r")
        return new

    def test_use_restores_the_fresh_login_instead_of_overwriting_it(self):
        new = self.relogin()
        self.run_swap("use", "1")
        self.assertEqual(self.live()["token"]["refresh_token"], json.loads(new[LEGACY])["token"]["refresh_token"])
        self.assertTrue(self.live()["token"]["access_token"].startswith("ok"))
        self.assertEqual(self.pooled(0)["token"]["refresh_token"], self.live()["token"]["refresh_token"])
        self.assertEqual(len(self.leftovers("replaced-")), 1, "被换下来的旧登录另存一份，不是直接丢掉")

    def test_list_does_not_overwrite_the_fresh_login(self):
        new = self.relogin()
        r = self.run_swap("list")
        self.assertEqual(self.acct(0)["files"], new)
        self.assertIn("不是同一次登录", r.stdout)

    def test_switching_away_does_not_overwrite_the_fresh_login(self):
        self.seed()                                    # 池里 a、b；现场 b
        self.set_live(cred(A, access="BAD", rt="rt-old-a"))   # 现场换成 a 的另一次（失效的）登录
        good = self.acct(0)["files"]
        self.run_swap("use", "2")
        self.assertEqual(self.live_email(), B)
        self.assertEqual(self.acct(0)["files"], good, "池里 a 那份验证过的登录不能被现场的旧登录覆盖")
        self.assertEqual(len(self.leftovers("replaced-")), 1)

    def test_auto_leaves_conflicting_login_alone(self):
        self.seed()
        self.set_live(cred(B, access="ok", rt="rt-another-b"))
        self.set_quota(**{B: {"gemini-5h": 0.0}})
        r = self.run_swap("auto", "--once")
        self.assertIn("不是同一次登录", r.stdout)
        self.assertEqual(self.live()["token"]["refresh_token"], "rt-another-b")

    def test_save_replaces_pool_only_after_verifying_and_keeps_backup(self):
        self.seed()
        self.set_live(cred(B, rt="rt-another-b"))
        r = self.run_swap("save")
        self.assertIn("另存到", r.stdout)
        self.assertEqual(self.pooled(1)["token"]["refresh_token"], "rt-another-b")
        self.assertEqual(len(self.leftovers("replaced-")), 1)
        self.assertTrue(self.acct(1)["check_ok"])
        # 现场这份没法验证时不替换
        self.set_live(cred(B, access="NET", rt="rt-third-b"))
        self.assertIn("没法确认", self.run_swap("save", ok=False).stderr)
        self.assertEqual(self.pooled(1)["token"]["refresh_token"], "rt-another-b")


class ConcurrentChangeTest(Base):
    """agy 或别的会话在我们操作的几秒里改了登录文件。"""

    def test_auto_aborts_when_login_changes_during_candidate_query(self):
        self.low()
        real = S.query_account

        def then_someone_logs_in_c(pool, i):
            out = real(pool, i)
            self.set_live(cred(C))
            return out

        cfg, _ = S.load_config()
        with mock.patch.object(S, "query_account", then_someone_logs_in_c):
            msg = S.auto_cycle(dict(cfg, others_ttl=0))
        self.assertIn("没切", msg)
        self.assertEqual(self.live_email(), C, "刚登录、还没入池的 c 不能被覆盖")
        self.assertEqual(self.acct(1)["usage"]["buckets"]["gemini-5h"]["remaining"], 0, "c 的额度不能记到 b 名下")
        self.assertFalse(self.journal_exists())

    def test_use_does_not_claim_success_when_login_is_written_back(self):
        self.seed()
        real = S.login_status

        def then_old_session_writes_b_back(h=None):
            out = real(h)
            self.set_live(cred(B))
            return out

        with mock.patch.object(S, "login_status", then_old_session_writes_b_back):
            rc, out, err = self.call("use", "1")
        self.assertEqual(rc, 1)
        self.assertNotIn("已切换", out)
        self.assertIn("又被别的程序改了", err)
        self.assertEqual(self.live_email(), B)
        self.assertAlmostEqual(self.weekly(0), 0.25, msg="b 的额度不能记到 a 名下")
        self.assertFalse(self.journal_exists())

    def test_use_aborts_when_login_changes_just_before_files_are_touched(self):
        """安置完要切走的号、正要动文件的那一刻，现场被别人换成了 c：必须放弃，不能覆盖 c。"""
        self.seed()
        real = S.save_pool
        done = {"n": 0}

        def then_someone_logs_in_c(pool):
            real(pool)
            done["n"] += 1
            if done["n"] == 1:
                self.set_live(cred(C))

        with mock.patch.object(S, "save_pool", then_someone_logs_in_c):
            rc, _out, err = self.call("use", "1")
        self.assertEqual(rc, 1)
        self.assertIn("没切", err)
        self.assertEqual(self.live_email(), C)
        self.assertFalse(self.journal_exists())

    def test_list_does_not_record_usage_when_login_changes_mid_query(self):
        self.seed()
        real = S.query_usage

        def then_login_changes(h=None):
            out = real(h)
            if h is None:
                self.set_live(cred(C))
            return out

        with mock.patch.object(S, "query_usage", then_login_changes):
            rc, out, _err = self.call("list")
        self.assertEqual(rc, 0)
        self.assertIn("没记", out)
        self.assertEqual(self.live_email(), C)
        self.assertEqual(self.pooled(1)["token"]["refresh_token"], "rt-" + B)

    def test_auto_cancels_switch_when_outgoing_account_has_recovered(self):
        self.low()
        real = S.query_account

        def and_b_recovers(pool, i):
            out = real(pool, i)
            self.set_quota(**{B: {"gemini-5h": 1, "gemini-weekly": 1}})
            return out

        cfg, _ = S.load_config()
        with mock.patch.object(S, "query_account", and_b_recovers):
            msg = S.auto_cycle(dict(cfg, others_ttl=0))
        self.assertIn("已经恢复", msg)
        self.assertEqual(self.live_email(), B)


class IncompleteSnapshotTest(Base):
    """登录文件读不全时，什么会改动的事都不做。"""

    def oversized_c(self):
        self.put(LEGACY, json.dumps(cred(C)) + " " * S.MAX_AUTH_FILE)

    def test_use_refuses_and_keeps_everything(self):
        self.seed()
        self.oversized_c()
        before = self.read(LEGACY)
        r = self.run_swap("use", "1", ok=False)
        self.assertIn("读不完整", r.stderr)
        self.assertEqual(self.read(LEGACY), before)
        self.assertEqual(self.emails(), [A, B])

    def test_save_refuses_when_only_the_scope_file_is_readable(self):
        self.seed()
        good = self.acct(1)["files"]
        os.unlink(self.path(LEGACY))
        os.symlink("/nonexistent", self.path(LEGACY))  # 不是普通文件
        self.put(SCOPE, "uffffffffffffffff")
        self.assertIn("读不完整", self.run_swap("save", ok=False).stderr)
        self.assertEqual(self.acct(1)["files"], good)

    def test_symlinked_login_file_is_not_followed(self):
        self.seed()
        elsewhere = os.path.join(self.home, "elsewhere.json")
        with open(elsewhere, "w", encoding="utf-8") as f:
            json.dump(cred(C), f)
        os.unlink(self.path(LEGACY))
        os.symlink(elsewhere, self.path(LEGACY))
        self.assertIn("不是普通文件", self.run_swap("use", "1", ok=False).stderr)
        self.assertTrue(os.path.islink(self.path(LEGACY)))
        self.assertEqual(self.emails(), [A, B])

    def test_auto_and_list_do_nothing(self):
        self.low()
        self.oversized_c()
        before = self.read(LEGACY)
        self.assertIn("读不完整", self.run_swap("auto", "--once").stdout)
        self.assertIn("读不完整", self.run_swap("list").stdout)
        self.assertEqual(self.read(LEGACY), before)

    def test_scope_file_alone_is_not_a_login(self):
        self.put(SCOPE, "uffffffffffffffff")
        self.assertIn("没登录", self.run_swap("save", ok=False).stderr)


class MixedLoginTest(Base):
    """登录目录里同时有两个号的文件。"""

    def mixed(self):
        self.seed()
        self.put(UNIFIED, json.dumps(cred(C, unified=True)))  # 现场：老文件是 b，新文件是 c

    def test_save_list_and_auto_refuse(self):
        self.mixed()
        self.assertIn("混在一起", self.run_swap("save", ok=False).stderr)
        self.assertIn("混在一起", self.run_swap("list").stdout)
        self.assertIn("不动", self.run_swap("auto", "--once").stdout)
        self.assertEqual(self.emails(), [A, B])
        for i in (0, 1):
            self.assertEqual(list(self.acct(i)["files"]), [LEGACY])

    def test_use_backs_up_the_mix_and_leaves_a_clean_login(self):
        self.mixed()
        self.run_swap("use", "1")
        self.assertEqual(self.live_email(), A)
        self.assertFalse(self.exists(UNIFIED), "切完不能还留着别的号的文件")
        self.assertEqual(self.emails(), [A, B], "混在一起的文件不能记到任何一个号名下")
        (bak,) = self.leftovers("replaced-")
        with open(os.path.join(self.data_dir, bak), encoding="utf-8") as f:
            self.assertEqual(sorted(json.load(f)["files"]), [LEGACY, UNIFIED])
        self.assertEqual(stat.S_IMODE(os.stat(os.path.join(self.data_dir, bak)).st_mode), 0o600)


class TransactionTest(Base):
    """切号中途出事：要么回到切换前，要么老老实实说没恢复。"""

    def test_ctrl_c_during_verification_restores_previous_login(self):
        self.seed()
        with mock.patch.object(S, "login_status", side_effect=KeyboardInterrupt):
            rc, out, _err = self.call("use", "1")
        self.assertEqual(rc, 130)
        self.assertEqual(self.live_email(), B)
        self.assertIn("已恢复", out)
        self.assertNotIn("last_switch_at", self.pool())
        self.assertFalse(self.journal_exists())

    def test_service_stop_during_verification_restores_previous_login(self):
        self.low()
        cfg, _ = S.load_config()
        with mock.patch.object(S, "login_status", side_effect=SystemExit(0)):
            with self.assertRaises(SystemExit):
                S.auto_cycle(dict(cfg, others_ttl=0))
        self.assertEqual(self.live_email(), B)
        self.assertFalse(self.journal_exists())

    def test_disk_full_while_writing_second_file_restores_previous_login(self):
        self.set_live(cred(A))
        self.run_swap("save")
        self.run_swap("add", stdin="u@new.com\n")
        real = S.atomic_write

        def full_on_session(path, data):
            if path.endswith("-session"):
                raise OSError(28, "No space left on device")
            real(path, data)

        with mock.patch.object(S, "atomic_write", full_on_session):
            rc, _out, err = self.call("use", "2")
        self.assertEqual(rc, 1)
        self.assertIn("已恢复", err)
        self.assertEqual([self.exists(r) for r in (LEGACY, UNIFIED, SESSION)], [True, False, False])
        self.assertEqual(self.live_email(), A)
        self.assertFalse(self.journal_exists())

    def test_failure_to_save_pool_at_the_end_restores_previous_login(self):
        self.seed()
        real = S.save_pool
        calls = {"n": 0}

        def fail_last(pool):
            calls["n"] += 1
            if calls["n"] == 2:  # 第一次是安置切走的号，第二次（也是最后一次）是切换成功后的记账
                raise OSError(28, "No space left on device")
            real(pool)

        with mock.patch.object(S, "save_pool", fail_last):
            rc, _out, err = self.call("use", "1")
        self.assertEqual(calls["n"], 2, "这次切换一共只该存两次池；多了说明记账不在事务里")
        self.assertEqual(rc, 1)
        self.assertIn("已恢复", err)
        self.assertEqual(self.live_email(), B)
        self.assertNotIn("last_switch_at", self.pool())
        self.assertFalse(self.journal_exists())

    def test_rollback_is_verified_even_if_agy_created_new_files(self):
        """没启动目标进程就多出新版令牌：不能认作目标迁移，也不能把它留给原号。"""
        self.seed()
        target_before = self.acct(0)
        self.put("stable.json", '{"refresh_on_usage": false}')
        os.environ["FAKE_AGY_BEHAVIOR"] = self.path("stable.json")
        before = self.live_files()
        unified = json.dumps(cred(A, unified=True, rt=self.pooled(0)["token"]["refresh_token"]))
        seen = []
        self.clear_calls()

        def creates_unified_then_fails(h=None):
            seen.append(self.live_email())
            self.put(UNIFIED, unified)
            return "error", None, "failed"

        with mock.patch.object(S, "login_status", creates_unified_then_fails):
            rc, _out, err = self.call("use", "1")
        self.assertEqual(seen, [A])
        self.assertEqual(rc, 1)
        self.assertIn(UNIFIED, err)
        self.assertIn("agyswap recover", err)
        self.assertNotIn("已恢复", err)
        self.assertNotIn("已把这次放进去的撤掉", err)
        self.assertEqual(self.live_files(), {**target_before["files"], UNIFIED: unified})
        self.assertEqual(self.acct(1)["files"], before)
        self.assert_pending_target(0, target_before)
        j = S.load_journal()
        self.assertEqual((j["before"], j["target_files"]), (before, target_before["files"]))
        self.assertEqual((j["step"], j["verifying"], j["conflict"]), (1, True, UNIFIED))
        self.assertNotIn("undone", j)
        self.assertEqual(self.agy_calls(), [{"home": self.home, "args": ["usage", "--json"]}])

    def test_rollback_does_not_touch_a_third_login_and_says_so(self):
        self.seed()

        def someone_logs_in_c_then_fails(h=None):
            self.set_live(cred(C))
            return "error", None, "failed"

        with mock.patch.object(S, "login_status", someone_logs_in_c_then_fails):
            rc, _out, err = self.call("use", "1")
        self.assertEqual(rc, 1)
        self.assertNotIn("已恢复", err)
        self.assertIn("没有去动它", err)
        self.assertEqual(self.live_email(), C)
        self.assertFalse(self.journal_exists())

    def test_reports_honestly_when_restore_fails(self):
        self.seed()
        real = S._run_ops
        calls = {"n": 0}

        def fail_second(h, ops, expect):
            calls["n"] += 1
            if calls["n"] == 2:  # 第一次是放入目标，第二次是撤回
                raise OSError(5, "Input/output error")
            real(h, ops, expect)

        with mock.patch.object(S, "login_status", return_value=("error", None, "failed")), \
                mock.patch.object(S, "_run_ops", fail_second):
            rc, _out, err = self.call("use", "1")
        self.assertEqual(rc, 1)
        self.assertNotIn("已恢复", err)
        self.assertIn("也没成", err)
        self.assertIn("agyswap recover", err)
        self.assertTrue(self.journal_exists(), "没恢复好，切换记录要留着")
        self.assertEqual(self.live_email(), A, "这时现场还停在没验证过的目标上")
        # 只看不改的命令不会去动它
        self.assertIn("没做完", self.run_swap("list", "--cached").stdout)
        self.assertTrue(self.journal_exists())
        # 下一条会改动的命令先把上次没撤完的撤完：没提交的切换不算数
        r = self.run_swap("list")
        self.assertIn("中途断了", r.stdout)
        self.assertIn("已恢复", r.stdout)
        self.assertEqual(self.live_email(), B)
        self.assertFalse(self.journal_exists())
        self.assertNotIn("last_switch_at", self.pool())

    def test_restore_that_silently_does_nothing_is_not_reported_as_restored(self):
        """恢复这一步没报错、但其实没恢复成：核对不上就不能说已恢复，切换记录要留着。"""
        self.seed()
        real = S._run_ops
        calls = {"n": 0}

        def second_call_does_nothing(h, ops, expect):
            calls["n"] += 1
            if calls["n"] != 2:
                real(h, ops, expect)

        with mock.patch.object(S, "login_status", return_value=("error", None, "failed")), \
                mock.patch.object(S, "_run_ops", second_call_does_nothing):
            rc, _out, err = self.call("use", "1")
        self.assertEqual(rc, 1)
        self.assertNotIn("已恢复", err)
        self.assertIn("核对不上", err)
        self.assertTrue(self.journal_exists())

    def crashed_mid_switch(self):
        """模拟进程在放入目标文件的中途被杀：切换记录还在，现场是两个号的文件各一半。"""
        self.seed()
        before = {LEGACY: self.read(LEGACY)}
        target = {UNIFIED: json.dumps(cred("u@new.com", unified=True)), SESSION: ""}
        self.make_journal(before, "u@new.com", target)
        return before, target

    def test_hard_crash_is_recovered_on_next_run(self):
        before, target = self.crashed_mid_switch()
        self.put(UNIFIED, target[UNIFIED])  # 写了一半：老文件还在，新文件已放入，session 还没写
        r = self.run_swap("list")
        self.assertIn("中途断了", r.stdout)
        self.assertIn("已恢复", r.stdout)
        self.assertEqual(self.live()["token"]["refresh_token"], json.loads(before[LEGACY])["token"]["refresh_token"])
        self.assertFalse(self.exists(UNIFIED))
        self.assertFalse(self.journal_exists())

    def test_recovery_leaves_a_third_login_alone(self):
        self.crashed_mid_switch()
        self.set_live(cred(C))  # 崩溃之后有人登录了 c
        r = self.run_swap("list")
        self.assertIn("没有去动它", r.stdout)
        self.assertEqual(self.live_email(), C)
        self.assertFalse(self.journal_exists())

    def test_auto_also_recovers_before_doing_anything(self):
        before, target = self.crashed_mid_switch()
        self.put(UNIFIED, target[UNIFIED])
        self.run_swap("auto", "--once")
        self.assertFalse(self.exists(UNIFIED))
        self.assertEqual(json.loads(self.read(LEGACY))["token"]["refresh_token"], json.loads(before[LEGACY])["token"]["refresh_token"])
        self.assertEqual(self.live_email(), B)
        self.assertFalse(self.journal_exists())


class RecoverCommandTest(Base):
    """自动恢复没把握的时候，留给人用 `agyswap recover` 了结。"""

    def stuck(self):
        """切换记录：从 b 切到新版登录 u。现场：老文件被换成了不认识的 c，新文件是 u 的 —— 认不出的混合。"""
        self.seed()
        self.before = {LEGACY: self.read(LEGACY)}
        self.target = {UNIFIED: json.dumps(cred("u@new.com", unified=True)), SESSION: ""}
        self.make_journal(self.before, "u@new.com", self.target, started_at="2026-12-19T08:00:00+00:00")
        self.put(LEGACY, json.dumps(cred(C)))
        self.put(UNIFIED, self.target[UNIFIED])

    def test_nothing_to_recover(self):
        self.seed()
        self.assertIn("没有没做完的切换", self.run_swap("recover").stdout)

    def test_stuck_state_blocks_changes_and_points_to_recover(self):
        self.stuck()
        live_before = (self.read(LEGACY), self.read(UNIFIED))
        for cmd in (("list",), ("use", "1"), ("save",), ("auto", "--once"), ("rm", "1", "-y")):
            r = self.run_swap(*cmd, ok=False)
            self.assertIn("agyswap recover", r.stderr, cmd)
        self.assertEqual((self.read(LEGACY), self.read(UNIFIED)), live_before, "没把握就一个字节都不动")
        self.assertTrue(self.journal_exists())
        self.assertEqual(self.emails(), [A, B])
        # 只看不改的命令照常能用
        self.assertIn("没做完", self.run_swap("list", "--cached").stdout)
        r = self.run_swap("recover", ok=False)
        self.assertIn("--restore", r.stdout)
        self.assertIn("--discard", r.stdout)
        self.assertIn("认不准", r.stdout)
        self.assertIn("北京时间 12-19 16:00:00", r.stdout, "开始时间要换算成北京时间再给人看")
        self.assertTrue(self.journal_exists(), "只是看一眼，不能把记录了结掉")

    def test_restore_puts_back_the_login_from_before_and_keeps_a_copy(self):
        self.stuck()
        was = {LEGACY: self.read(LEGACY), UNIFIED: self.read(UNIFIED)}
        r = self.run_swap("recover", "--restore")
        self.assertIn(B, r.stdout)
        self.assertEqual(self.read(LEGACY), self.before[LEGACY])
        self.assertFalse(self.exists(UNIFIED))
        self.assertFalse(self.journal_exists())
        (bak,) = self.leftovers("replaced-")
        with open(os.path.join(self.data_dir, bak), encoding="utf-8") as f:
            self.assertEqual(json.load(f)["files"], was, "恢复之前的现场要原样另存，c 的登录不能就这么没了")
        self.run_swap("list")  # 了结之后一切照常

    def test_discard_leaves_the_live_login_alone_and_keeps_the_record(self):
        self.stuck()
        was = (self.read(LEGACY), self.read(UNIFIED))
        self.run_swap("recover", "--discard")
        self.assertEqual((self.read(LEGACY), self.read(UNIFIED)), was)
        self.assertFalse(self.journal_exists())
        (bak,) = self.leftovers("replaced-")
        with open(os.path.join(self.data_dir, bak), encoding="utf-8") as f:
            kept = json.load(f)["files"]
        self.assertEqual(kept["before"], self.before)
        self.assertEqual(kept["target_files"], self.target)

    def test_restore_refuses_when_live_files_cannot_be_read(self):
        self.stuck()
        self.put(LEGACY, json.dumps(cred(C)) + " " * S.MAX_AUTH_FILE)
        r = self.run_swap("recover", "--restore", ok=False)
        self.assertIn("读不完整", r.stderr)
        self.assertTrue(self.journal_exists())
        self.assertEqual(self.leftovers("replaced-"), [])

    def test_unreadable_record_is_renamed_not_deleted(self):
        self.seed()
        j = os.path.join(self.data_dir, "switch-journal.json")
        with open(j, "w", encoding="utf-8") as f:
            f.write('{"before": {"' + LEGACY + '": nul')
        before_live = self.read(LEGACY)
        self.assertIn("agyswap recover", self.run_swap("use", "1", ok=False).stderr)
        self.assertIn("--discard", self.run_swap("recover", ok=False).stderr)
        self.assertTrue(os.path.exists(j))
        self.run_swap("recover", "--discard")
        self.assertFalse(os.path.exists(j))
        kept = [n for n in os.listdir(self.data_dir) if n.startswith("switch-journal.json.bad-")]
        self.assertEqual(len(kept), 1, "读不了的记录改名留着，不删")
        self.assertEqual(self.read(LEGACY), before_live)
        self.run_swap("use", "1")
        self.assertEqual(self.live_email(), A)


class BrokenFlagTest(Base):
    def test_timeout_while_verifying_does_not_mark_account_broken(self):
        self.low()
        cfg, _ = S.load_config()
        cfg = dict(cfg, others_ttl=0, min_dwell=0, retry_failed=0)
        with mock.patch.object(S, "login_status", return_value=("error", None, "agy login --status 超时")):
            msg = S.auto_cycle(cfg)
        self.assertIn("没成", msg)
        self.assertFalse(self.acct(0)["check_ok"], "没验证成，就不能还留着上一次「验证成功」的标记")
        self.assertEqual(self.live_email(), B)
        self.assertFalse(self.acct(0).get("broken"))
        S.auto_cycle(cfg)  # 下一轮没有超时了，照常能换过去
        self.assertEqual(self.live_email(), A)

    def test_save_does_not_clear_broken_flag_of_a_dead_login(self):
        self.seed()
        self.set_live(cred(B, access="BAD"))
        self.run_swap("list")
        self.assertTrue(self.acct(1).get("broken"))
        self.run_swap("save", ok=False)
        self.assertTrue(self.acct(1).get("broken"), "登录还是坏的，save 不能把标记抹掉")

    def test_next_candidate_is_tried_when_the_best_one_fails(self):
        self.seed()
        self.set_live(cred(C))
        self.run_swap("save")  # 池里 a、b、c；现场 c
        self.set_quota(**{C: {"gemini-5h": 0}, A: {"gemini-weekly": 0.25}, B: {"gemini-weekly": 0.75}})
        real = S.login_status

        def b_is_rejected(h=None):
            if h is None and self.live_email() == B:
                return "out", None, "Not signed in."
            return real(h)

        cfg, _ = S.load_config()
        with mock.patch.object(S, "login_status", b_is_rejected):
            msg = S.auto_cycle(dict(cfg, others_ttl=0))
        self.assertEqual(self.live_email(), A, "最好的 b 换不成，要接着试 a")
        self.assertTrue(self.acct(1).get("broken"))
        self.assertIn("已切换", msg)


class ErrorClassifyTest(Base):
    def test_only_explicit_auth_errors_count(self):
        auth = ["invalid_grant", "UNAUTHENTICATED: please sign in", "You are not logged into Antigravity.",
                'oauth2: "invalid_grant" "Token has been expired or revoked."', "HTTP 401 Unauthorized",
                "Not signed in."]
        other = ["dial tcp 127.0.0.1:40123: i/o timeout", "failed to refresh credentials: context deadline exceeded",
                 "dial tcp: i/o timeout", "agy usage 超时", "ERROR", "", None, "port 4010 refused", "login server unreachable"]
        for m in auth:
            self.assertEqual(S.classify_error(m), "auth", m)
        for m in other:
            self.assertEqual(S.classify_error(m), "other", m)

    def test_reason_on_stderr_is_not_lost(self):
        self.set_live(cred(A, access="REVOKED"))
        q = S.query_usage()
        self.assertIsNone(q.usage)
        self.assertEqual(q.kind, "auth")
        self.assertIn("invalid_grant", q.err)

    def test_tokens_in_agy_output_are_redacted(self):
        self.assertNotIn("ya29.abcDEF", S._redact("failed with ya29.abcDEF-123 and 1//0gLongRefreshToken"))
        self.assertNotIn("1//0gLong", S._redact("failed with ya29.abcDEF-123 and 1//0gLongRefreshToken"))


class HousekeepingTest(Base):
    def test_refreshed_tokens_are_saved_before_the_next_query(self):
        """查完一个号就落盘：后面的查询被打断，前面刷新过的令牌也不能丢。"""
        self.seed()
        self.set_live(cred(C))
        self.run_swap("save")  # 池里 a、b、c；现场 c
        real = S.query_account

        def interrupted_on_b(pool, i):
            if pool["accounts"][i]["email"] == B:
                raise KeyboardInterrupt
            return real(pool, i)

        with mock.patch.object(S, "query_account", interrupted_on_b):
            rc, _out, _err = self.call("list", "-r")
        self.assertEqual(rc, 130)
        self.assertEqual(self.pooled(0)["token"]["access_token"], "ok+r+r")
        self.assertEqual(self.leftovers("iso-"), [])

    def test_backups_never_overwrite_each_other(self):
        os.makedirs(self.data_dir, mode=0o700)
        fixed = datetime.datetime(2026, 12, 19, 12, 0, 0, tzinfo=S.BJT)
        with mock.patch.object(S.dt, "datetime", wraps=S.dt.datetime) as d:
            d.now.return_value = fixed
            p1 = S.backup_files({LEGACY: "one"}, "x")
            p2 = S.backup_files({LEGACY: "two"}, "x")
        self.assertNotEqual(p1, p2)
        self.assertEqual(len(self.leftovers("replaced-")), 2)

    def test_cleanup_removes_stale_temp_things_but_keeps_logins_and_backups(self):
        os.makedirs(self.data_dir, mode=0o700)
        os.makedirs(self.path(".gemini/antigravity-cli"))
        old = []
        for name in ("iso-x", "probe-x", "login-x"):
            os.mkdir(os.path.join(self.data_dir, name))
            old.append(os.path.join(self.data_dir, name))
        for p in (os.path.join(self.data_dir, ".agyswap-half"), os.path.join(self.data_dir, "replaced-x.json"),
                  self.path(".gemini/antigravity-cli/.agyswap-half")):
            open(p, "w").close()
            old.append(p)
        for p in old:
            os.utime(p, (1, 1))
        fresh = os.path.join(self.data_dir, ".agyswap-inflight")
        open(fresh, "w").close()
        # iso-x / probe-x 没有创建证明。用本版建的、双向绑定的目录做可删对照，
        # 在上下文退出之前检查，避免把 isolated_home 自己的收尾当成例行清理。
        with S.isolated_home({}) as stale, S.isolated_home({}) as probe, S.isolated_home({}) as protected:
            probe_path = os.path.join(self.data_dir, "probe-stale")
            os.rename(probe.path, probe_path)  # 同一个目录，创建记号仍然匹配
            for path in (stale.path, probe_path):
                os.unlink(os.path.join(path, S.KEEP_MARK))
                os.utime(path, (1, 1))
            os.utime(protected.path, (1, 1))
            S.cleanup_stale()
            self.assertFalse(os.path.lexists(stale.path))
            self.assertFalse(os.path.lexists(probe_path))
            self.assertTrue(os.path.isfile(os.path.join(protected.path, S.KEEP_MARK)))
        self.assertEqual(sorted(os.listdir(self.data_dir)),
                         [".agyswap-half", ".agyswap-inflight", ".agyswap.home", "iso-x", "login-x", "probe-x", "replaced-x.json"])
        self.assertEqual(sorted(os.listdir(self.path(".gemini/antigravity-cli"))), [".agyswap-half", ".agyswap.owner"])

    def test_unknown_token_like_files_are_reported_not_moved(self):
        self.seed()
        self.put(LEGACY + ".old", "local backup")
        r = self.run_swap("use", "1")
        self.assertTrue(self.exists(LEGACY + ".old"), "用户自己留的文件不能被拿走")
        self.assertNotIn(LEGACY + ".old", self.acct(1)["files"])
        self.assertIn("不认识的文件", self.run_swap("list", "--cached").stdout)
        self.assertEqual(r.returncode, 0)

    def test_isolated_runs_do_not_inherit_redirecting_env(self):
        env = S.agy_env("/tmp/x")
        self.assertEqual(env["HOME"], "/tmp/x")
        with mock.patch.dict(os.environ, {"XDG_CONFIG_HOME": "/real/.config", "GEMINI_HOME": "/real/.gemini"}):
            env = S.agy_env("/tmp/x")
        self.assertNotIn("XDG_CONFIG_HOME", env)
        self.assertNotIn("GEMINI_HOME", env)

    def test_pool_with_path_outside_known_files_is_ignored(self):
        self.seed()
        pool = self.pool()
        pool["accounts"][0]["files"]["../../.ssh/authorized_keys"] = "evil"
        pool["accounts"][0]["files"][".gemini/antigravity-cli/settings.json"] = "{}"
        self.write_pool(pool)
        self.run_swap("use", "1")
        self.assertFalse(os.path.exists(os.path.join(self.home, ".ssh")))
        self.assertFalse(self.exists(".gemini/antigravity-cli/settings.json"))
        self.assertEqual(self.live_email(), A)


if __name__ == "__main__":
    unittest.main()
