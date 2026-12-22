"""tests/fake_agy.py 的行为测试：每个用例使用独立临时 HOME，直接起子进程运行。"""
import json
import math
import os
import re
import stat
import subprocess
import sys
import tempfile
import time
import unittest

HERE = os.path.dirname(os.path.abspath(__file__))
ROOT = os.path.dirname(HERE)
FAKE = os.path.join(HERE, "fake_agy.py")

LEGACY = ".gemini/antigravity-cli/antigravity-oauth-token"
UNIFIED = ".gemini/antigravity-cli/antigravity-oauth-token-unified"
SESSION = UNIFIED + "-session"
SCOPE = ".config/antigravity/credential-user-scope"

EXPIRY_RE = re.compile(r"^\d{4}-\d{2}-\d{2}T\d{2}:\d{2}:\d{2}(?:\.\d+)?Z$")
RT_RAND_RE = re.compile(r"^(rt-.+-)[0-9a-f]{8}$")


def make_cred(email, access="ok", unified=False, rt=None, expiry="2090-01-01T00:00:00Z"):
    c = {
        "token": {
            "access_token": access,
            "token_type": "Bearer",
            "refresh_token": rt or f"rt-{email}-fixed",
            "expiry": expiry,
        },
        "auth_method": "consumer",
        "id_token_email": email,
    }
    if unified:
        c["unified"] = True
    return c


def normalize_cred(cred):
    c = json.loads(json.dumps(cred))
    tok = c.get("token", {})
    if "expiry" in tok and EXPIRY_RE.match(str(tok["expiry"])):
        tok["expiry"] = "<EXPIRY>"
    if "refresh_token" in tok:
        tok["refresh_token"] = RT_RAND_RE.sub(r"\1<HEX>", str(tok["refresh_token"]))
    return c


class FakeAgyTest(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.home = os.path.join(self.tmp.name, "home")
        os.makedirs(self.home, exist_ok=True)
        self.log_path = os.path.join(self.tmp.name, "calls.jsonl")
        self.quota_path = os.path.join(self.tmp.name, "quota.json")
        self.behavior_path = os.path.join(self.tmp.name, "behavior.json")

    def p(self, rel, home=None):
        return os.path.join(home or self.home, rel)

    def put_cred(self, rel, cred, home=None):
        path = self.p(rel, home)
        os.makedirs(os.path.dirname(path), exist_ok=True)
        with open(path, "w", encoding="utf-8") as f:
            json.dump(cred, f)
        os.chmod(path, 0o600)

    def read_cred(self, rel, home=None):
        with open(self.p(rel, home), encoding="utf-8") as f:
            return json.load(f)

    def write_behavior(self, data):
        with open(self.behavior_path, "w", encoding="utf-8") as f:
            json.dump(data, f)
        return self.behavior_path

    def write_quota(self, data, path=None):
        target = path or self.quota_path
        with open(target, "w", encoding="utf-8") as f:
            json.dump(data, f)
        return target

    def make_env(self, home=None, behavior=None, quota=None, log=None):
        env = {
            "PATH": os.environ.get("PATH", "/usr/bin:/bin"),
            "HOME": home or self.home,
            "LANG": "C.UTF-8",
        }
        if log is not False:
            env["FAKE_AGY_LOG"] = log or self.log_path
        if behavior is not None:
            env["FAKE_AGY_BEHAVIOR"] = behavior
        if quota is not None:
            env["FAKE_AGY_QUOTA"] = quota
        return env

    def run_fake(self, *args, stdin="", behavior=None, quota=None, home=None, script=FAKE, log=None):
        env = self.make_env(home=home, behavior=behavior, quota=quota, log=log)
        return subprocess.run(
            [script, *args],
            env=env,
            input=stdin,
            capture_output=True,
            text=True,
            timeout=15,
        )

    def test_behavior_unset_empty_and_missing_file_keep_default(self):
        for idx, bval in enumerate((None, "", os.path.join(self.tmp.name, "no-such.json"))):
            h = os.path.join(self.tmp.name, f"h{idx}")
            os.makedirs(h, exist_ok=True)
            self.put_cred(LEGACY, make_cred("a@x.com", access="ok"), home=h)
            r = self.run_fake("usage", "--json", behavior=bval, home=h)
            self.assertEqual(r.returncode, 0, msg=r.stderr)
            data = json.loads(r.stdout)
            self.assertEqual(data["status"], "SUCCESS")
            self.assertEqual(self.read_cred(LEGACY, home=h)["token"]["access_token"], "ok+r")

    def test_prefer_unified_and_legacy(self):
        self.put_cred(LEGACY, make_cred("legacy@x.com", access="acc-l"))
        self.put_cred(UNIFIED, make_cred("unified@x.com", access="acc-u", unified=True))

        # 默认与显式 unified 都优先新版
        for cfg in ({}, {"prefer": "unified"}):
            b = self.write_behavior(cfg)
            r = self.run_fake("login", "--status", behavior=b)
            self.assertEqual(r.returncode, 0)
            self.assertIn("unified@x.com", r.stdout)

        # prefer: legacy 优先老版，且 usage 只刷新老版文件
        b = self.write_behavior({"prefer": "legacy"})
        r_status = self.run_fake("login", "--status", behavior=b)
        self.assertEqual(r_status.returncode, 0)
        self.assertIn("legacy@x.com", r_status.stdout)

        r_usage = self.run_fake("usage", "--json", behavior=b)
        self.assertEqual(r_usage.returncode, 0)
        self.assertEqual(self.read_cred(LEGACY)["token"]["access_token"], "acc-l+r")
        self.assertEqual(self.read_cred(UNIFIED)["token"]["access_token"], "acc-u")

    def test_refresh_on_usage_false_preserves_token_file(self):
        orig = make_cred("a@x.com", access="orig-acc", expiry="2088-05-05T00:00:00Z")
        self.put_cred(LEGACY, orig)
        before_raw = open(self.p(LEGACY), encoding="utf-8").read()

        b = self.write_behavior({"refresh_on_usage": False})
        r = self.run_fake("usage", "--json", behavior=b)
        self.assertEqual(r.returncode, 0)
        self.assertEqual(json.loads(r.stdout)["status"], "SUCCESS")
        after_raw = open(self.p(LEGACY), encoding="utf-8").read()
        self.assertEqual(after_raw, before_raw)

    def test_write_scope_on_usage_creates_parent_and_skips_on_error(self):
        b = self.write_behavior({"write_scope_on_usage": "user-scope-value\n"})

        # BAD 令牌时 usage 失败，不应写 scope
        self.put_cred(LEGACY, make_cred("a@x.com", access="BAD-tok"))
        r_bad = self.run_fake("usage", "--json", behavior=b)
        self.assertEqual(r_bad.returncode, 1)
        self.assertFalse(os.path.exists(self.p(SCOPE)))

        # 正常令牌时 usage 成功，自动创建父目录并写入指定内容
        self.put_cred(LEGACY, make_cred("a@x.com", access="ok"))
        r_ok = self.run_fake("usage", "--json", behavior=b)
        self.assertEqual(r_ok.returncode, 0)
        self.assertTrue(os.path.exists(self.p(SCOPE)))
        with open(self.p(SCOPE), encoding="utf-8") as f:
            self.assertEqual(f.read(), "user-scope-value\n")

    def test_migrate_on_usage_moves_legacy_to_unified_with_refresh(self):
        orig = make_cred("a@x.com", access="acc0", rt="rt-keep-me", expiry="2088-01-01T00:00:00Z")
        self.put_cred(LEGACY, orig)

        b = self.write_behavior({"migrate_on_usage": True})
        r = self.run_fake("usage", "--json", behavior=b)
        self.assertEqual(r.returncode, 0)
        self.assertFalse(os.path.exists(self.p(LEGACY)))
        self.assertTrue(os.path.exists(self.p(UNIFIED)))

        migrated = self.read_cred(UNIFIED)
        self.assertIs(migrated.get("unified"), True)
        self.assertEqual(migrated["token"]["refresh_token"], "rt-keep-me")
        self.assertEqual(migrated["token"]["access_token"], "acc0+r")
        self.assertNotEqual(migrated["token"]["expiry"], "2088-01-01T00:00:00Z")
        mode = stat.S_IMODE(os.stat(self.p(UNIFIED)).st_mode)
        self.assertEqual(mode, 0o600)

    def test_migrate_on_usage_with_refresh_false_keeps_access_and_expiry(self):
        orig = make_cred("a@x.com", access="acc0", rt="rt-keep-me-2", expiry="2088-02-02T00:00:00Z")
        self.put_cred(LEGACY, orig)

        b = self.write_behavior({"migrate_on_usage": True, "refresh_on_usage": False})
        r = self.run_fake("usage", "--json", behavior=b)
        self.assertEqual(r.returncode, 0)
        self.assertFalse(os.path.exists(self.p(LEGACY)))
        self.assertTrue(os.path.exists(self.p(UNIFIED)))

        migrated = self.read_cred(UNIFIED)
        self.assertIs(migrated.get("unified"), True)
        self.assertEqual(migrated["token"]["refresh_token"], "rt-keep-me-2")
        self.assertEqual(migrated["token"]["access_token"], "acc0")
        self.assertEqual(migrated["token"]["expiry"], "2088-02-02T00:00:00Z")

    def test_migrate_on_usage_when_already_unified_keeps_file(self):
        orig = make_cred("u@x.com", access="acc-u", unified=True, expiry="2088-03-03T00:00:00Z")
        self.put_cred(UNIFIED, orig)
        b = self.write_behavior({"migrate_on_usage": True, "refresh_on_usage": False})
        r = self.run_fake("usage", "--json", behavior=b)
        self.assertEqual(r.returncode, 0)
        self.assertTrue(os.path.exists(self.p(UNIFIED)))
        self.assertEqual(self.read_cred(UNIFIED), orig)

    def test_omit_buckets(self):
        self.put_cred(LEGACY, make_cred("a@x.com"))
        b = self.write_behavior({"omit_buckets": ["gemini-5h", "3p-weekly"]})
        r = self.run_fake("usage", "--json", behavior=b)
        self.assertEqual(r.returncode, 0)
        groups = json.loads(r.stdout)["command"]["data"]["groups"]
        self.assertEqual(len(groups), 2)
        ids_by_group = [[bk["id"] for bk in g["buckets"]] for g in groups]
        self.assertEqual(ids_by_group, [["gemini-weekly"], ["3p-5h"]])

    def test_omit_groups(self):
        self.put_cred(LEGACY, make_cred("a@x.com"))
        b = self.write_behavior({"omit_groups": True})
        r = self.run_fake("usage", "--json", behavior=b)
        self.assertEqual(r.returncode, 0)
        data = json.loads(r.stdout)
        self.assertEqual(data["status"], "SUCCESS")
        self.assertEqual(data["command"]["data"]["groups"], [])

    def test_raw_fractions_unquoted_and_overrides_null_quota(self):
        self.put_cred(LEGACY, make_cred("a@x.com"))
        q = self.write_quota({"a@x.com": {"gemini-5h": None, "3p-5h": None}})
        b = self.write_behavior({
            "raw_fractions": {
                "gemini-5h": "NaN",
                "gemini-weekly": "Infinity",
                "3p-5h": "-1",
                "3p-weekly": "2",
            }
        })
        r = self.run_fake("usage", "--json", behavior=b, quota=q)
        self.assertEqual(r.returncode, 0)
        # 确认原始输出中值不带引号
        self.assertIn('"remaining_fraction": NaN', r.stdout)
        self.assertIn('"remaining_fraction": Infinity', r.stdout)
        self.assertIn('"remaining_fraction": -1', r.stdout)
        self.assertIn('"remaining_fraction": 2', r.stdout)

        parsed = json.loads(r.stdout)
        by_id = {
            bk["id"]: bk["remaining_fraction"]
            for g in parsed["command"]["data"]["groups"]
            for bk in g["buckets"]
        }
        self.assertTrue(math.isnan(by_id["gemini-5h"]))
        self.assertTrue(math.isinf(by_id["gemini-weekly"]) and by_id["gemini-weekly"] > 0)
        self.assertEqual(by_id["3p-5h"], -1)
        self.assertEqual(by_id["3p-weekly"], 2)

    def test_usage_exit_code_keeps_normal_output(self):
        self.put_cred(LEGACY, make_cred("a@x.com"))
        b = self.write_behavior({"usage_exit_code": 7})
        r = self.run_fake("usage", "--json", behavior=b)
        self.assertEqual(r.returncode, 7)
        self.assertEqual(json.loads(r.stdout)["status"], "SUCCESS")
        self.assertEqual(self.read_cred(LEGACY)["token"]["access_token"], "ok+r")

    def test_usage_stdout_stderr_short_circuit_no_side_effects(self):
        orig = make_cred("a@x.com", access="acc0", expiry="2088-01-01T00:00:00Z")
        self.put_cred(LEGACY, orig)

        b = self.write_behavior({
            "usage_stdout": "raw-usage-out",
            "usage_stderr": "raw-usage-err",
            "refresh_on_usage": True,
            "write_scope_on_usage": "should-not-write",
            "migrate_on_usage": True,
        })
        r = self.run_fake("usage", "--json", behavior=b)
        self.assertEqual(r.returncode, 1)
        self.assertEqual(r.stdout, "raw-usage-out")
        self.assertEqual(r.stderr, "raw-usage-err")
        # 不刷新、不写 scope、不迁移
        self.assertTrue(os.path.exists(self.p(LEGACY)))
        self.assertFalse(os.path.exists(self.p(UNIFIED)))
        self.assertFalse(os.path.exists(self.p(SCOPE)))
        self.assertEqual(self.read_cred(LEGACY), orig)

        # 空字符串也应触发短路，且 usage_exit_code=0 生效（不被误判成 falsy）
        b2 = self.write_behavior({"usage_stdout": "", "usage_exit_code": 0})
        r2 = self.run_fake("usage", "--json", behavior=b2)
        self.assertEqual(r2.returncode, 0)
        self.assertEqual(r2.stdout, "")
        self.assertEqual(r2.stderr, "")
        self.assertEqual(self.read_cred(LEGACY), orig)

        # 只设 usage_stderr（不设 usage_stdout）同样短路且默认退出码 1
        b3 = self.write_behavior({"usage_stderr": "stderr-only"})
        r3 = self.run_fake("usage", "--json", behavior=b3)
        self.assertEqual(r3.returncode, 1)
        self.assertEqual(r3.stdout, "")
        self.assertEqual(r3.stderr, "stderr-only")
        self.assertEqual(self.read_cred(LEGACY), orig)

    def test_status_stdout_stderr_and_exit_code(self):
        self.put_cred(LEGACY, make_cred("a@x.com"))

        # 只设 status_exit_code：输出照常，退出码被覆盖
        b1 = self.write_behavior({"status_exit_code": 3})
        r1 = self.run_fake("login", "--status", behavior=b1)
        self.assertEqual(r1.returncode, 3)
        self.assertIn("Signed in as a@x.com", r1.stdout)

        # 只设 status_stdout：不加额外换行，默认退出码 1
        b2 = self.write_behavior({"status_stdout": "custom-status"})
        r2 = self.run_fake("login", "--status", behavior=b2)
        self.assertEqual(r2.returncode, 1)
        self.assertEqual(r2.stdout, "custom-status")
        self.assertEqual(r2.stderr, "")

        # 设 status_stderr 和 status_exit_code=0：原样输出，退出码 0
        b3 = self.write_behavior({"status_stderr": "status-warn", "status_exit_code": 0})
        r3 = self.run_fake("login", "--status", behavior=b3)
        self.assertEqual(r3.returncode, 0)
        self.assertEqual(r3.stdout, "")
        self.assertEqual(r3.stderr, "status-warn")

        # 空字符串 status_stdout 也应短路且默认退出码 1
        b4 = self.write_behavior({"status_stdout": ""})
        r4 = self.run_fake("login", "--status", behavior=b4)
        self.assertEqual(r4.returncode, 1)
        self.assertEqual(r4.stdout, "")
        self.assertEqual(r4.stderr, "")

    def test_sleep_before_after_log_and_per_email(self):
        self.put_cred(LEGACY, make_cred("slow@x.com"))
        b = self.write_behavior({
            "sleep_before": 0.0,
            "per_email": {"slow@x.com": {"sleep_before": 0.3}},
        })
        env = self.make_env(behavior=b)
        t0 = time.monotonic()
        proc = subprocess.Popen(
            [FAKE, "login", "--status"],
            env=env,
            stdout=subprocess.PIPE,
            stderr=subprocess.PIPE,
            text=True,
        )
        # 在 sleep 结束前，FAKE_AGY_LOG 应当已经写好且进程仍在 sleep
        logged_while_sleeping = False
        deadline = t0 + 0.2
        while time.monotonic() < deadline:
            if os.path.exists(self.log_path) and os.path.getsize(self.log_path) > 0:
                time.sleep(0.05)
                if proc.poll() is None:
                    logged_while_sleeping = True
                break
            time.sleep(0.01)
        out, err = proc.communicate(timeout=5)
        elapsed = time.monotonic() - t0

        self.assertEqual(proc.returncode, 0, msg=err)
        self.assertIn("slow@x.com", out)
        self.assertTrue(logged_while_sleeping, "sleep_before 应在写 FAKE_AGY_LOG 之后执行")
        self.assertGreaterEqual(elapsed, 0.25)

        # 全局 sleep_before 对其他子命令（如 login --no-browser）也生效
        b_login = self.write_behavior({"sleep_before": 0.2})
        t1 = time.monotonic()
        r_login = self.run_fake("login", "--no-browser", stdin="\n", behavior=b_login)
        elapsed_login = time.monotonic() - t1
        self.assertEqual(r_login.returncode, 1)
        self.assertGreaterEqual(elapsed_login, 0.18)

    def test_per_email_overrides_and_prefer_reselect_without_loop(self):
        # 1. 普通键按邮箱覆盖，且不影响其他邮箱
        b = self.write_behavior({
            "refresh_on_usage": True,
            "omit_groups": False,
            "per_email": {
                "a@x.com": {"refresh_on_usage": False, "omit_groups": True},
            },
        })
        self.put_cred(LEGACY, make_cred("a@x.com", access="acc-a"))
        ra = self.run_fake("usage", "--json", behavior=b)
        self.assertEqual(ra.returncode, 0)
        self.assertEqual(json.loads(ra.stdout)["command"]["data"]["groups"], [])
        self.assertEqual(self.read_cred(LEGACY)["token"]["access_token"], "acc-a")

        self.put_cred(LEGACY, make_cred("b@y.com", access="acc-b"))
        rb = self.run_fake("usage", "--json", behavior=b)
        self.assertEqual(rb.returncode, 0)
        self.assertEqual(len(json.loads(rb.stdout)["command"]["data"]["groups"]), 2)
        self.assertEqual(self.read_cred(LEGACY)["token"]["access_token"], "acc-b+r")

        # 2. per_email 覆盖 prefer：同邮箱新老并存时重选老文件
        h2 = os.path.join(self.tmp.name, "reselect_same")
        os.makedirs(h2, exist_ok=True)
        self.put_cred(LEGACY, make_cred("a@x.com", access="acc-l"), home=h2)
        self.put_cred(UNIFIED, make_cred("a@x.com", access="acc-u", unified=True), home=h2)
        b2 = self.write_behavior({
            "prefer": "unified",
            "per_email": {"a@x.com": {"prefer": "legacy"}},
        })
        r2 = self.run_fake("usage", "--json", behavior=b2, home=h2)
        self.assertEqual(r2.returncode, 0)
        self.assertEqual(self.read_cred(LEGACY, home=h2)["token"]["access_token"], "acc-l+r")
        self.assertEqual(self.read_cred(UNIFIED, home=h2)["token"]["access_token"], "acc-u")

        # 3. 互相指向的 prefer 不会死循环（只重选一次）
        h3 = os.path.join(self.tmp.name, "reselect_noloop")
        os.makedirs(h3, exist_ok=True)
        self.put_cred(LEGACY, make_cred("b@y.com", access="acc-b"), home=h3)
        self.put_cred(UNIFIED, make_cred("a@x.com", access="acc-a", unified=True), home=h3)
        b3 = self.write_behavior({
            "prefer": "unified",
            "per_email": {
                "a@x.com": {"prefer": "legacy"},
                "b@y.com": {"prefer": "unified"},
            },
        })
        r3 = self.run_fake("login", "--status", behavior=b3, home=h3)
        self.assertEqual(r3.returncode, 0)
        self.assertIn("b@y.com", r3.stdout)

    def test_default_behavior_matches_head_without_behavior_env(self):
        old_script = None
        if os.path.exists(os.path.join(ROOT, ".git")):
            try:
                head_res = subprocess.run(
                    ["git", "show", "HEAD:tests/fake_agy.py"],
                    cwd=ROOT,
                    capture_output=True,
                    text=True,
                )
            except FileNotFoundError:
                head_res = None
            if head_res is not None and head_res.returncode == 0:
                old_script = os.path.join(self.tmp.name, "head_fake_agy.py")
                with open(old_script, "w", encoding="utf-8") as f:
                    f.write(head_res.stdout)
                os.chmod(old_script, 0o755)

        def snapshot_files(home):
            snap = {}
            for rel in (LEGACY, UNIFIED, SESSION, SCOPE):
                full = self.p(rel, home)
                if os.path.exists(full):
                    with open(full, encoding="utf-8") as f:
                        raw = f.read()
                    if rel in (LEGACY, UNIFIED):
                        snap[rel] = normalize_cred(json.loads(raw))
                    else:
                        snap[rel] = raw
            return snap

        def run_case(case_name, setup_fn, args, stdin="", quota_data=None):
            h_new = os.path.join(self.tmp.name, f"{case_name}_new")
            os.makedirs(h_new, exist_ok=True)
            setup_fn(h_new)
            q_path = None
            if quota_data is not None:
                q_path = self.write_quota(quota_data, os.path.join(self.tmp.name, f"{case_name}_q.json"))
            rn = self.run_fake(*args, stdin=stdin, quota=q_path, home=h_new, script=FAKE, log=False)
            snap_new = snapshot_files(h_new)
            if old_script is not None:
                h_old = os.path.join(self.tmp.name, f"{case_name}_old")
                os.makedirs(h_old, exist_ok=True)
                setup_fn(h_old)
                ro = self.run_fake(*args, stdin=stdin, quota=q_path, home=h_old, script=old_script, log=False)
                self.assertEqual(rn.returncode, ro.returncode, msg=f"{case_name}: rc mismatch")
                self.assertEqual(rn.stdout, ro.stdout, msg=f"{case_name}: stdout mismatch")
                self.assertEqual(rn.stderr, ro.stderr, msg=f"{case_name}: stderr mismatch")
                self.assertEqual(snap_new, snapshot_files(h_old), msg=f"{case_name}: files mismatch")
            return rn, snap_new

        # 1. 未登录
        r, snap = run_case("anon_status", lambda h: None, ["login", "--status"])
        self.assertEqual(r.returncode, 1)
        self.assertEqual(r.stdout, "Not signed in.\n")
        self.assertEqual(r.stderr, "")
        self.assertEqual(snap, {})

        r, snap = run_case("anon_usage", lambda h: None, ["usage", "--json"])
        self.assertEqual(r.returncode, 1)
        self.assertEqual(json.loads(r.stdout), {"status": "ERROR", "error": "UNAUTHENTICATED: please sign in"})
        self.assertEqual(r.stderr, "")
        self.assertEqual(snap, {})

        # 2. login --no-browser 各路径
        r, snap = run_case("login_cancel", lambda h: None, ["login", "--no-browser"], stdin="\n")
        self.assertEqual(r.returncode, 1)
        self.assertIn("Error: login cancelled", r.stdout)
        self.assertEqual(r.stderr, "")
        self.assertEqual(snap, {})

        r, snap = run_case("login_ghost", lambda h: None, ["login", "--no-browser"], stdin="ghost@x.com\n")
        self.assertEqual(r.returncode, 0)
        self.assertIn("Signed in as ghost@x.com (Google OAuth).", r.stdout)
        self.assertEqual(r.stderr, "")
        self.assertEqual(snap, {})

        r, snap = run_case("login_legacy", lambda h: None, ["login", "--no-browser"], stdin="a@x.com\n")
        self.assertEqual(r.returncode, 0)
        self.assertIn("Signed in as a@x.com (Google OAuth).", r.stdout)
        self.assertEqual(r.stderr, "")
        self.assertEqual(set(snap.keys()), {LEGACY})
        self.assertEqual(snap[LEGACY]["id_token_email"], "a@x.com")
        self.assertEqual(snap[LEGACY]["token"]["access_token"], "ok")
        self.assertEqual(snap[LEGACY]["token"]["refresh_token"], "rt-a@x.com-<HEX>")
        self.assertEqual(snap[LEGACY]["token"]["expiry"], "<EXPIRY>")
        self.assertNotIn("unified", snap[LEGACY])

        r, snap = run_case("login_unified", lambda h: None, ["login", "--no-browser"], stdin="u1@x.com\n")
        self.assertEqual(r.returncode, 0)
        self.assertIn("Signed in as u1@x.com (Google OAuth).", r.stdout)
        self.assertEqual(r.stderr, "")
        self.assertEqual(set(snap.keys()), {UNIFIED, SESSION})
        self.assertIs(snap[UNIFIED].get("unified"), True)
        self.assertEqual(snap[UNIFIED]["id_token_email"], "u1@x.com")
        self.assertEqual(snap[UNIFIED]["token"]["access_token"], "ok")
        self.assertEqual(snap[UNIFIED]["token"]["refresh_token"], "rt-u1@x.com-<HEX>")
        self.assertEqual(snap[SESSION], "")

        # 3. 正常登录态下的 status 与 usage（含 null 额度与 _reset）
        r, snap = run_case(
            "ok_status",
            lambda h: self.put_cred(LEGACY, make_cred("a@x.com", access="ok"), home=h),
            ["login", "--status"],
        )
        self.assertEqual(r.returncode, 0)
        self.assertEqual(r.stdout, "Signed in as a@x.com (Google OAuth).\n")
        self.assertEqual(r.stderr, "")

        r, snap = run_case(
            "ok_usage",
            lambda h: self.put_cred(LEGACY, make_cred("a@x.com", access="ok"), home=h),
            ["usage", "--json"],
            quota_data={"a@x.com": {"gemini-5h": None, "gemini-weekly": 0.4, "_reset": "2099-06-01T00:00:00Z"}},
        )
        self.assertEqual(r.returncode, 0)
        self.assertEqual(r.stderr, "")
        self.assertEqual(json.loads(r.stdout), {
            "status": "SUCCESS",
            "command": {"name": "usage", "data": {"groups": [
                {"name": "Gemini Models", "buckets": [
                    {"id": "gemini-weekly", "remaining_fraction": 0.4, "reset_time": "2099-06-01T00:00:00Z"},
                    {"id": "gemini-5h", "reset_time": "2099-06-01T00:00:00Z"},
                ]},
                {"name": "Claude and GPT models", "buckets": [
                    {"id": "3p-weekly", "remaining_fraction": 1},
                    {"id": "3p-5h", "remaining_fraction": 1},
                ]},
            ]}},
        })
        self.assertEqual(snap[LEGACY]["token"]["access_token"], "ok+r")

        # 4. BAD / REVOKED / NET 前缀
        r, _ = run_case("BAD_login", lambda h: self.put_cred(LEGACY, make_cred("a@x.com", access="BAD1"), home=h), ["login", "--status"])
        self.assertEqual(r.returncode, 1)
        self.assertEqual(r.stdout, "Not signed in.\n")

        r, _ = run_case("BAD_usage", lambda h: self.put_cred(LEGACY, make_cred("a@x.com", access="BAD1"), home=h), ["usage", "--json"])
        self.assertEqual(r.returncode, 1)
        self.assertEqual(json.loads(r.stdout), {"status": "ERROR", "error": "UNAUTHENTICATED: please sign in"})

        r, _ = run_case("REVOKED_login", lambda h: self.put_cred(LEGACY, make_cred("a@x.com", access="REVOKED1"), home=h), ["login", "--status"])
        self.assertEqual(r.returncode, 0)
        self.assertEqual(r.stdout, "Signed in as a@x.com (Google OAuth).\n")

        r, _ = run_case("REVOKED_usage", lambda h: self.put_cred(LEGACY, make_cred("a@x.com", access="REVOKED1"), home=h), ["usage", "--json"])
        self.assertEqual(r.returncode, 1)
        self.assertEqual(json.loads(r.stdout), {"status": "ERROR"})
        self.assertIn("invalid_grant", r.stderr)

        r, _ = run_case("NET_login", lambda h: self.put_cred(LEGACY, make_cred("a@x.com", access="NET1"), home=h), ["login", "--status"])
        self.assertEqual(r.returncode, 0)
        self.assertEqual(r.stdout, "Signed in as a@x.com (Google OAuth).\n")

        r, _ = run_case("NET_usage", lambda h: self.put_cred(LEGACY, make_cred("a@x.com", access="NET1"), home=h), ["usage", "--json"])
        self.assertEqual(r.returncode, 1)
        self.assertEqual(r.stdout, "")
        self.assertIn("i/o timeout", r.stderr)

        # 5. 双文件并存默认优先 unified
        def put_both(h):
            self.put_cred(LEGACY, make_cred("old@x.com", access="ok"), home=h)
            self.put_cred(UNIFIED, make_cred("new@x.com", access="ok", unified=True), home=h)

        r, _ = run_case("both_status", put_both, ["login", "--status"])
        self.assertEqual(r.returncode, 0)
        self.assertEqual(r.stdout, "Signed in as new@x.com (Google OAuth).\n")

        r, snap = run_case("both_usage", put_both, ["usage", "--json"])
        self.assertEqual(r.returncode, 0)
        self.assertEqual(snap[UNIFIED]["token"]["access_token"], "ok+r")
        self.assertEqual(snap[LEGACY]["token"]["access_token"], "ok")

        # 6. 未知子命令
        r, _ = run_case("unknown_cmd", lambda h: None, ["unknown", "--flag"])
        self.assertEqual(r.returncode, 2)
        self.assertEqual(r.stdout, "")
        self.assertEqual(r.stderr, "fake agy: unsupported unknown --flag\n")

    # ---- server status（共享后台服务的状态）
    def server(self, cfg=None, home=None, *args):
        behavior = self.write_behavior(cfg) if cfg is not None else None
        log = os.path.join(self.tmp.name, "server.log")
        r = self.run_fake("server", "status", *args, behavior=behavior, home=home, log=log)
        return r

    def test_server_status_default_is_inactive_and_touches_nothing(self):
        h = os.path.join(self.tmp.name, "empty-home")     # 连登录都没有也能答
        os.makedirs(h)
        r = self.server(None, h)
        self.assertEqual((r.returncode, r.stdout, r.stderr), (0, "Status: inactive\n", ""))
        self.assertEqual(os.listdir(h), [])
        with open(os.path.join(self.tmp.name, "server.log"), encoding="utf-8") as f:
            self.assertEqual(json.loads(f.readlines()[-1])["args"], ["server", "status"])

    def test_server_status_number_inactive_and_sequence(self):
        r = self.server({"server_status": 3})
        self.assertEqual(r.returncode, 0)
        self.assertIn("Status: running\n", r.stdout)
        self.assertIn("Active turns: 3\n", r.stdout)
        self.assertIn("Auth: ok\n", r.stdout)
        self.assertEqual(self.server({"server_status": "inactive"}).stdout, "Status: inactive\n")
        self.assertIn("Active turns: 0\n", self.server({"server_status": 0}).stdout)
        seq = {"server_status": [2, "inactive", {"stdout": "weird", "stderr": "E", "exit_code": 7}, 1]}
        self.write_behavior(seq)
        counter = self.behavior_path + ".server-n"
        if os.path.exists(counter):
            os.unlink(counter)
        outs = [self.run_fake("server", "status", behavior=self.behavior_path) for _ in range(6)]
        self.assertIn("Active turns: 2\n", outs[0].stdout)
        self.assertEqual(outs[1].stdout, "Status: inactive\n")
        self.assertEqual((outs[2].returncode, outs[2].stdout, outs[2].stderr), (7, "weird", "E"))
        for r in outs[3:]:                                 # 用完重复最后一项
            self.assertIn("Active turns: 1\n", r.stdout)
        self.assertEqual(os.path.getsize(counter), 6)

    def test_server_status_raw_output_exit_code_sleep_and_touch(self):
        r = self.server({"server_status": 2, "server_status_stdout": "x"})
        self.assertEqual((r.returncode, r.stdout), (1, "x"))             # 原样输出，退出码没设是 1
        r = self.server({"server_status_stderr": "boom", "server_status_exit_code": 0})
        self.assertEqual((r.returncode, r.stdout, r.stderr), (0, "", "boom"))
        r = self.server({"server_status": 2, "server_status_exit_code": 5})
        self.assertEqual(r.returncode, 5)                                # 只换退出码，输出照常
        self.assertIn("Active turns: 2\n", r.stdout)
        t0 = time.monotonic()
        self.server({"server_status": 1, "server_status_sleep": 0.4})
        self.assertGreaterEqual(time.monotonic() - t0, 0.4)
        t0 = time.monotonic()
        self.run_fake("login", "--status", behavior=self.behavior_path)  # 只卡 server status，不拖别的子命令
        self.assertLess(time.monotonic() - t0, 0.35)
        self.put_cred(LEGACY, make_cred("a@x.com", access="ok"))
        self.server({"server_status": 0})
        self.assertEqual(self.read_cred(LEGACY)["token"]["access_token"], "ok")        # 平时不碰登录文件
        self.server({"server_status": 0, "server_status_touch_login": True})
        self.assertEqual(self.read_cred(LEGACY)["token"]["access_token"], "ok+t")

    def test_other_server_subcommands_stay_unsupported(self):
        for args in (["server"], ["server", "run"], ["server", "stop"], ["server", "restart", "--force"],
                     ["server", "status", "--json"]):
            r = self.run_fake(*args)
            self.assertEqual(r.returncode, 2, args)
            self.assertIn("unsupported", r.stderr)


if __name__ == "__main__":
    unittest.main()
