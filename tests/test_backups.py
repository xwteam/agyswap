"""`agyswap backups`（看、收回、清理留底）的命令行测试；每个用例只碰临时 HOME 和假 agy。

规矩出处：docs/PLAN-0.5.md 第十九节，以及 docs/zh-CN/REFERENCE.md 里 `backups` 那一条。断言照规矩写，不照代码现状写。
"""

import base64
import contextlib
import datetime as dt
import errno
import io
import json
import os
from pathlib import Path
import pty
import re
import signal
import stat
import subprocess
import sys
import tempfile
import unittest
from unittest import mock

import test_selfcheck_cli as cli
from test_agyswap import A, AGYSWAP, B, C, LEGACY, S, SCOPE, SESSION, UNIFIED, cred


ACCESS = "ya29.backups-test-access"
REFRESH = "1//backups-test-refresh"
BJT = dt.timezone(dt.timedelta(hours=8))  # 北京时间
SAVED = dt.datetime(2025, 1, 2, 7, 23, tzinfo=BJT)
WARNING = "留底里是明文登录凭证；删掉就找不回来了。"
RESTORE_PROMPT = "收回这一份？[y/N] "
TIME_HEADER = "时间（北京时间）"
LONG_EMAIL_LABEL = "（邮箱长得不正常，不显示）"
LONG_EMAILS = {"characters": "a" * 65 + "@" + ".".join(("x" * 62, "y" * 62, "z" * 63)),
               "width": "宽" * 63 + "@" + ".".join(("x" * 62, "y" * 62, "z" * 63))}
LONG_NUMBER = "9" * 5000


def login(email=A, *, access=ACCESS, rt=REFRESH, rel=LEGACY):
    return {rel: json.dumps(cred(email, access=access, rt=rt, unified=(rel == UNIFIED)))}


def b64(text):
    return {"b64": base64.b64encode(text.encode("utf-8")).decode("ascii")}


def rows(out):
    return [line for line in out.splitlines() if re.match(r"^\s*[0-9]+\s", line)]


def prompt(n):
    return f"删掉这 {n} 份留底？[y/N] "


def after_removal(out, count):
    """只取删除后的汇报，避免把确认前表格里的文件名当成汇报。"""
    marker = f"已删掉 {count} 份留底"
    _before, found, remainder = out.partition(marker)
    return remainder if found else ""


class BackupCase(cli.CliBase):
    closed = cli.NoStdinAtAllTest.closed

    def backup(self, name, **fields):
        path = Path(self.data_dir, "replaced-" + name)
        data = {"saved_at": SAVED.isoformat(), "why": "测试留底", "files": login(), **fields}
        self.put(os.path.relpath(path, self.home), json.dumps(data, ensure_ascii=False))
        return path

    def pool_fixture(self, *accounts):
        self.empty_pool()
        self.write_pool({**self.pool(), "accounts": list(accounts)})

    def live_fixture(self):
        self.set_live(cred(B, unified=True), UNIFIED)
        self.put(SESSION, "")
        self.put(SCOPE, "现场范围\n")
        return self.live_snapshot()

    def live_snapshot(self):
        return {rel: self.file_bytes(self.path(rel)) for rel in (LEGACY, UNIFIED, SESSION, SCOPE)}

    def pending_switch(self):
        """模拟现场已经切到 A，但账号池尚未提交的切换；返回切换前的文件字节。"""
        self.set_live(self.pooled(1))
        before = self.live_snapshot()
        target = self.acct(0)["files"]
        self.make_journal(self.live_files(), A, target)
        self.set_live(json.loads(target[LEGACY]))
        return before

    def raw_bounded(self, *args, timeout=8):
        return subprocess.run([sys.executable, AGYSWAP, *args], env=self.env, input="",
                              capture_output=True, text=True, timeout=timeout)

    def raw_invalid_utf8(self, *args, strict):
        env = self.env.copy()
        if strict:
            env["PYTHONIOENCODING"] = "utf-8:strict"
        r = subprocess.run([sys.executable, AGYSWAP, *args], env=env, input=b"y\xff\n",
                           capture_output=True, timeout=10)
        return r.returncode, r.stdout.decode("utf-8"), r.stderr.decode("utf-8")

    def raw_tty(self, *args, typed):
        env = {k: v for k, v in self.env.items() if k != "AGYSWAP_ALLOW_NO_TTY"}
        master, slave = pty.openpty()
        try:
            os.write(master, typed)
            return subprocess.run([sys.executable, AGYSWAP, *args], env=env, stdin=slave,
                                  capture_output=True, text=True, timeout=10)
        finally:
            os.close(master)
            os.close(slave)

    def other_entries(self):
        """认识的和不认识的非留底条目，都不该进表或被删。"""
        for name, text in {
            "accounts.json.before-upgrade": "升级前的池",
            "config.json": '{"enabled": false}',
            ".lock": "锁文件",
            "gate.lock": "另一把锁",
            ".agyswap-tmp-unused": "临时稿",
            "login-kept/notes": "登录目录里的文件",
            "kept-iso-kept/sub/notes": "隔离目录里的文件",
            "not-replaced-example.json": "名字里有 replaced，但开头不是",
        }.items():
            self.put(os.path.relpath(Path(self.data_dir, name), self.home), text)

    def data_snapshot(self):
        """普通文件比字节，也比目录条目的存亡；测试里的链接另行核对。"""
        root = Path(self.data_dir)
        return self.tree(self.data_dir), sorted(str(p.relative_to(root)) for p in root.rglob("*"))

    @staticmethod
    def unreadable_backup_stat(path, *, when=None):
        real_lstat = S.os.lstat

        def lstat(candidate, *args, **kwargs):
            if os.fspath(candidate) == str(path) and (when is None or when()):
                raise OSError(errno.EIO, "模拟 I/O 错误", path)
            return real_lstat(candidate, *args, **kwargs)

        return mock.patch.object(S.os, "lstat", side_effect=lstat)

    def assert_no_tokens(self, *streams, tokens=(ACCESS, REFRESH)):
        leaked = sum(any(token in stream for stream in streams) for token in tokens)
        self.assertEqual(leaked, 0, "命令输出泄露了测试令牌的值")

    def assert_refused(self, result, message):
        rc, out, err = result
        self.assertNotEqual(rc, 0)
        self.assertIn(message, err)
        self.assert_no_tokens(out, err)


class BackupListTest(BackupCase):
    def test_missing_and_empty_data_directory_are_read_only(self):
        self.clear_calls()
        log = self.file_bytes(self.calls)
        for exists in (False, True):
            with self.subTest(exists=exists):
                if exists:
                    Path(self.data_dir).mkdir(parents=True)
                r = self.raw("backups")
                self.assertEqual(r.returncode, 0, r.stderr)
                self.assertIn("没有留底", r.stdout)
                self.assertEqual(os.path.exists(self.data_dir), exists)
                self.assertEqual(self.data_snapshot(), ({}, []))
                self.assertEqual(self.file_bytes(self.calls), log)

    def test_list_forms_and_alias_are_read_only_and_ignore_other_entries(self):
        self.seed_ab()
        self.pending_switch()
        self.other_entries()
        path = self.backup("listed.json")
        files_before = self.data_snapshot()
        live_before = self.live_snapshot()
        self.put("calls.jsonl", json.dumps({"args": ["已有记录"], "home": self.home}) + "\n")
        calls_before = self.file_bytes(self.calls)
        observed = []
        for argv in (("backups",), ("backups", "list"), ("backup",), ("backup", "list")):
            with self.subTest(argv=argv):
                r = self.raw(*argv)
                self.assertEqual(r.returncode, 0, r.stderr)
                observed.append((r.stdout, r.stderr))
                self.assertEqual(len(rows(r.stdout)), 1)
                self.assertTrue(rows(r.stdout)[0].endswith(path.name))
                self.assertIn(TIME_HEADER, r.stdout.splitlines()[0])
                self.assertIn("和池里比", r.stdout)
                self.assertIn("共 1 份留底", r.stdout)
                self.assertIn("明文登录凭证", r.stdout)
                self.assertIn("agyswap backups restore", r.stdout)
                self.assertIn("agyswap backups rm", r.stdout)
                self.assertIn("另有 2 个留着没删的登录目录", r.stdout)
                self.assertEqual(self.data_snapshot(), files_before)
                self.assertEqual(self.live_snapshot(), live_before)
                self.assertEqual(self.file_bytes(self.calls), calls_before)
                self.assert_no_tokens(r.stdout, r.stderr)
        self.assertEqual(observed, [observed[0]] * 4)

    def test_listing_does_not_acquire_the_pool_lock(self):
        path = self.backup("read-only.json")
        with mock.patch.object(S, "pool_lock", wraps=S.pool_lock) as lock:
            out = self.ok(self.call("backups"))
        lock.assert_not_called()
        self.assertIn(path.name, out)
        self.assertEqual(self.agy_log(), [])

    def test_non_regular_pool_does_not_block_listing_or_cleanup(self):
        self.seed_ab()
        pool = Path(self.pool_path)
        pool.unlink()
        live_before = self.live_snapshot()
        for kind, create, is_kind, cleanup in (("fifo", os.mkfifo, stat.S_ISFIFO, pool.unlink),
                                                ("directory", os.mkdir, stat.S_ISDIR, pool.rmdir)):
            with self.subTest(kind=kind):
                path = self.backup(f"with-{kind}.json")
                before = path.read_bytes()
                create(pool)
                try:
                    r = self.raw_bounded("backups")
                    self.assertEqual(r.returncode, 0, r.stderr)
                    line, = rows(r.stdout)
                    self.assertIn("账号池读不出，没法比", line)
                    self.assertTrue(any(line.startswith("账号池读不出") for line in r.stdout.splitlines()))
                    self.assertEqual(path.read_bytes(), before)
                    r = self.raw_bounded("backups", "rm", "-y", path.name)
                    self.assertEqual(r.returncode, 0, r.stderr)
                    self.assertIn("账号池读不出，没法比", r.stdout)
                    self.assertIn(path.name, after_removal(r.stdout, 1))
                    self.assertFalse(path.exists())
                    self.assertTrue(is_kind(pool.lstat().st_mode))
                    self.assertEqual(self.live_snapshot(), live_before)
                    self.assertEqual(self.agy_log(), [])
                finally:
                    if pool.exists():
                        cleanup()
                    path.unlink(missing_ok=True)

    @unittest.skipUnless(os.path.isdir("/proc/self/fd"), "没有 /proc/self/fd")
    def test_listing_repeatedly_with_a_pool_directory_does_not_leak_fds(self):
        path = self.backup("with-pool-directory.json")
        pool = Path(self.pool_path)
        pool.mkdir()
        before = path.read_bytes()
        fd_count = len(os.listdir("/proc/self/fd"))
        for _ in range(20):
            line, = rows(self.ok(self.call("backups")))
            self.assertIn("账号池读不出，没法比", line)
            self.assertTrue(line.endswith(path.name))
        self.assertEqual(len(os.listdir("/proc/self/fd")), fd_count)
        self.assertTrue(pool.is_dir())
        self.assertEqual(path.read_bytes(), before)
        self.assertEqual(self.agy_log(), [])

    def test_pool_b64_primary_login_is_a_bad_record_not_identical(self):
        for rel in (LEGACY, UNIFIED):
            with self.subTest(rel=rel):
                files = login(rel=rel)
                self.pool_fixture({"email": A, "files": {rel: b64(files[rel])}})
                self.backup("encoded-in-pool.json", files=files)
                line, = rows(self.ok(self.call("backups")))
                self.assertIn("池里 #1 的记录有问题，没法比", line)
                self.assertNotIn("一字不差", line)

    def test_overlong_emails_are_not_printed_in_listing(self):
        for kind, email in LONG_EMAILS.items():
            with self.subTest(kind=kind):
                self.backup("long-email.json", files=login(email))
                rc, out, err = self.call("backups")
                self.assertEqual(rc, 0, err)
                line, = rows(out)
                self.assertEqual(line.split()[3], LONG_EMAIL_LABEL)
                self.assertNotIn(email, out + err)

    def test_kept_login_entries_are_reported_even_without_backups(self):
        self.pool_fixture()
        self.other_entries()
        self.put(os.path.relpath(Path(self.data_dir, "login-regular-entry"), self.home), "普通文件")
        before = self.data_snapshot()
        out = self.ok(self.call("backups"))
        self.assertIn("没有留底", out)
        self.assertIn("另有 3 个留着没删的登录目录", out)
        self.assertEqual(self.data_snapshot(), before)
        self.assertEqual(self.agy_log(), [])

    def test_numbering_uses_saved_time_then_filename_with_mtime_fallback(self):
        old = SAVED - dt.timedelta(days=1)
        tie_z = self.backup("z-tie.json", saved_at=SAVED.isoformat())
        tie_a = self.backup("a-tie.json", saved_at=SAVED.astimezone(dt.timezone.utc).isoformat())
        bad = self.backup("invalid-time.json", saved_at="不是时间")
        missing = self.backup("missing-time.json")
        data = json.loads(missing.read_text(encoding="utf-8"))
        del data["saved_at"]
        missing.write_text(json.dumps(data), encoding="utf-8")
        for path, when in ((tie_a, old), (tie_z, old), (bad, old), (missing, SAVED + dt.timedelta(minutes=1))):
            os.utime(path, (when.timestamp(), when.timestamp()))
        out = self.ok(self.call("backups", "list"))
        self.assertIn("北京时间", out)
        actual = rows(out)
        expected = [(bad, old), (tie_a, SAVED), (tie_z, SAVED), (missing, SAVED + dt.timedelta(minutes=1))]
        self.assertEqual(len(actual), len(expected))
        for n, (line, (path, when)) in enumerate(zip(actual, expected), 1):
            with self.subTest(path=path.name):
                self.assertEqual(line.split()[:4], [str(n), *when.strftime("%Y-%m-%d %H:%M").split(), A])
                self.assertTrue(line.endswith(path.name), line)
                self.assertIn("测试留底", line)

    def test_numbers_are_reassigned_when_rotating_backups_change_or_entries_disappear(self):
        def numbered():
            return [(line.split()[0], line.split()[-1]) for line in rows(self.ok(self.call("backups")))]

        name = "isolated-0123456789abcdef.json"
        rotating = self.backup(name, saved_at=(SAVED - dt.timedelta(days=1)).isoformat())
        fixed = self.backup("fixed.json")
        self.assertEqual(numbered(), [("1", rotating.name), ("2", fixed.name)])
        self.backup(name, saved_at=(SAVED + dt.timedelta(days=1)).isoformat())
        self.assertEqual(numbered(), [("1", fixed.name), ("2", rotating.name)])
        fixed.unlink()
        self.assertEqual(numbered(), [("1", rotating.name)])

    def test_rotating_reasons_and_missing_why(self):
        self.backup("isolated-0123456789abcdef.json", why="隔离刷新")
        self.backup("unadopted-0123456789abcdef.json", why="尚未收进池")
        missing = Path(self.data_dir, "replaced-missing-why.json")
        missing.write_text(json.dumps({"saved_at": SAVED.isoformat(), "files": login()}), encoding="utf-8")
        out = self.ok(self.call("backups"))
        self.assertEqual(len(rows(out)), 3)
        for line, why in zip(rows(out), ("隔离刷新〔轮替〕", "（没写）", "尚未收进池〔轮替〕")):
            self.assertIn(why, line)

    def test_long_rotating_reason_still_marks_the_entry(self):
        for name in ("isolated", "unadopted"):
            with self.subTest(name=name):
                path = self.backup(f"{name}-0123456789abcdef.json", why="宽" * 40)
                line, = rows(self.ok(self.call("backups")))
                self.assertTrue(line.endswith(path.name))
                reason = line.split()[-2]
                self.assertRegex(reason, r"^宽+…〔轮替〕$")
                self.assertLessEqual(reason.count("宽") * 2 + 1, 60)
                path.unlink()

    def test_unreadable_and_non_login_backups(self):
        directory = Path(self.data_dir, "replaced-directory")
        directory.mkdir(parents=True)
        huge = Path(self.data_dir, "replaced-huge.json")
        with huge.open("wb") as f:
            f.truncate(8 * 1024 * 1024 + 1)
        boundary = self.backup("size-limit.json")
        with boundary.open("ab") as f:
            f.write(b" " * (8 * 1024 * 1024 - f.tell()))
        bad_json = self.backup("invalid-json.json")
        bad_json.write_bytes(b'{"files": {},}')
        non_utf8 = self.backup("non-utf8.json")
        non_utf8.write_bytes(b'{"why": "\xff"}')
        non_object = self.backup("non-object.json")
        non_object.write_bytes(b"[]")
        discard = self.backup("discard.json")
        discard.write_text(json.dumps({"before": login(), "target_files": login(B)}), encoding="utf-8")
        cases = {directory: "读不出：不是普通文件", huge: "读不出：大得不正常",
                 bad_json: "读不出：不是合格的 JSON", non_utf8: "读不出：不是合格的 JSON",
                 non_object: "读不出：格式不对", discard: "存的不是一份登录",
                 boundary: "池里没有这个号"}
        for name, files in (("empty", {}), ("list", [LEGACY]), ("unknown-key", {"other": "x"}),
                            ("integer", {LEGACY: 42}), ("bad-b64", {LEGACY: {"b64": "***"}})):
            cases[self.backup(f"files-{name}.json", files=files)] = "存的不是一份登录"
        cases[self.backup("aux-only.json", files={SCOPE: "范围", SESSION: ""})] = "只有附属文件，没有主登录"
        cases[self.backup("mixed-logins.json", files={**login(), **login(A, rt=REFRESH + "-2", rel=UNIFIED)})] = "两次登录混在一起"
        cases[self.backup("mixed-emails.json", files={**login(), **login(B, rel=UNIFIED)})] = "两次登录混在一起"
        cases[self.backup("unknown-email.json", files=login(""), email=C)] = "认不出是哪个号"
        rc, out, err = self.call("backups")
        self.assertEqual(rc, 0, err)
        self.assertEqual(len(rows(out)), len(cases))
        for path, status in cases.items():
            with self.subTest(path=path.name):
                line, = [r for r in rows(out) if r.endswith(path.name)]
                self.assertIn(status, line)
                self.assertIn(A if path == boundary else "—", line)
        self.assert_no_tokens(out, err)
        self.assertEqual(self.agy_log(), [])

    def test_nonstandard_json_constant_is_not_valid_json(self):
        path = self.backup("nonstandard-json.json")
        for constant in (b"NaN", b"Infinity", b"-Infinity"):
            with self.subTest(constant=constant):
                path.write_bytes(b'{"files": {}, "metadata": [' + constant + b']}')
                line, = rows(self.ok(self.call("backups")))
                self.assertIn("读不出：不是合格的 JSON", line)

    def test_pool_comparison_checks_file_bytes_and_other_files(self):
        files = {**login(), SCOPE: "范围\n"}
        same_extra = {"old-scope": "早期文件\n"}
        extra = {**same_extra, "only-in-pool": "池里多出来的文件"}
        encoded_aux = {**files, SCOPE: b64(files[SCOPE])}
        self.pool_fixture({"email": B, "files": {SCOPE: "没有主登录"}},
                          {"email": A, "files": encoded_aux, "other_files": extra})
        cases = (
            ("absent", {"files": login(C)}, C, "池里没有这个号"),
            ("bad-record", {"files": login(B)}, B, "池里 #1 的记录有问题，没法比"),
            ("same-text", {"files": files}, A, "和池里 #2 一字不差"),
            ("same-b64", {"files": {k: b64(v) for k, v in files.items()},
                          "other_files": {k: b64(v) for k, v in same_extra.items()}}, A, "和池里 #2 一字不差"),
            ("same-refresh", {"files": {**files, **login(access=ACCESS + "-new")}},
             A, "和池里 #2 是同一次登录，文件有差异"),
            ("different-extra", {"files": files, "other_files": {"old-scope": "不同内容"}},
             A, "和池里 #2 是同一次登录，文件有差异"),
            ("empty-extra", {"files": files, "other_files": {}}, A, "和池里 #2 一字不差"),
            ("extra-not-in-pool", {"files": files, "other_files": {**extra, "older": "池里没有的旧文件"}},
             A, "和池里 #2 是同一次登录，文件有差异"),
            ("different-refresh", {"files": {**files, **login(rt=REFRESH + "-new")}},
             A, "池里 #2 是另一次登录"),
        )
        for name, fields, _email, _status in cases:
            self.backup(f"{name}.json", **fields)
        rc, out, err = self.call("backups")
        self.assertEqual(rc, 0, err)
        self.assertEqual(len(rows(out)), len(cases))
        for name, _fields, email, status in cases:
            with self.subTest(name=name):
                line, = [r for r in rows(out) if r.endswith(f"replaced-{name}.json")]
                self.assertIn(email, line)
                self.assertIn(status, line)
        self.assert_no_tokens(out, err)

    def test_broken_pool_gives_a_note_and_marks_each_recognized_backup(self):
        self.backup("first.json")
        self.backup("second.json", files=login(B))
        self.backup("unknown.json", files=login(""))
        Path(self.pool_path).write_bytes(b'{"accounts": [')
        before = self.data_snapshot()
        rc, out, err = self.call("backups")
        self.assertEqual(rc, 0, err)
        self.assertTrue(any(line.startswith("账号池读不出") for line in out.splitlines()))
        first, second, unknown = rows(out)
        for line, email in ((first, A), (second, B)):
            self.assertIn(email, line)
            self.assertIn("账号池读不出，没法比", line)
        self.assertIn("认不出是哪个号", unknown)
        self.assertEqual(self.data_snapshot(), before)
        self.assertEqual(self.agy_log(), [])
        self.assert_no_tokens(out, err)

    def test_list_sanitizes_controls_and_truncates_why_by_display_width(self):
        path = self.backup("odd\n\x1b-name.json", why="稍\n\x1b后", files=login("odd\x1b@x.com"))
        self.backup("reason-at-limit.json", why="界" * 30)
        self.backup("wide-reason.json", why="宽" * 40)
        rc, out, err = self.call("backups", "list")
        self.assertEqual(rc, 0, err)
        self.assertNotIn("\x1b", out + err)
        odd, at_limit, wide = rows(out)
        # 邮箱用非空白控制字符，避免把邮箱格式校验和终端显示混在一起。
        self.assertIn("odd?@x.com", odd)
        self.assertIn("稍??后", odd)
        self.assertTrue(odd.endswith(path.name.replace("\n", "?").replace("\x1b", "?")))
        self.assertRegex(at_limit, r"\s" + "界" * 30 + r"\s+replaced-reason-at-limit\.json$")
        reason = wide.split()[-2]
        self.assertRegex(reason, r"^宽+…$")
        self.assertLessEqual(reason.count("宽") * 2 + 1, 60)
        self.assert_no_tokens(out, err)

    def test_list_displays_the_full_email_and_filename(self):
        email = "a" * 64 + "@" + ".".join(("x" * 62, "y" * 62, "z" * 63))
        self.assertEqual(len(email), 254)
        path = self.backup("long-" + "b" * 230 + ".json", files=login(email))
        line, = rows(self.ok(self.call("backups")))
        with self.subTest(column="email"):
            self.assertIn(email, line)
        with self.subTest(column="filename"):
            self.assertTrue(line.endswith(path.name), line)

    def test_list_does_not_echo_token_values_even_in_metadata(self):
        self.backup(f"{ACCESS}.json", why=f"原因 {REFRESH}", files=login(f"{ACCESS}@x.com"))
        rc, out, err = self.call("backups")
        self.assertEqual(rc, 0, err)
        self.assertEqual(len(rows(out)), 1)
        self.assert_no_tokens(out, err)

    def test_list_hides_token_values_regardless_of_their_prefix(self):
        access, refresh = "opaque-access-backups-test", "opaque-refresh-backups-test"
        self.backup("opaque.json", why=f"原因 {access} {refresh}", files=login(access=access, rt=refresh))
        rc, out, err = self.call("backups")
        self.assertEqual(rc, 0, err)
        self.assertEqual(len(rows(out)), 1)
        self.assert_no_tokens(out, err, tokens=(access, refresh))

    def test_list_preserves_token_like_email_fragments_unless_they_are_own_tokens(self):
        similar = ("maya29.lee@x.com", "eyJdemo.part.tail@x.com")
        own = "opaque-email-token"
        paths = [self.backup(f"email-{n}.json", files=login(email)) for n, email in enumerate(similar)]
        hidden = self.backup("email-own.json", files=login(f"{own}@x.com", access=own))
        foreign = self.backup("email-foreign.json", files=login(f"{own}@y.com"))
        rc, out, err = self.call("backups")
        self.assertEqual(rc, 0, err)
        lines = {line.split()[-1]: line for line in rows(out)}
        for path, email in zip(paths, similar):
            self.assertEqual(lines[path.name].split()[3], email)
        self.assertEqual(lines[foreign.name].split()[3], f"{own}@y.com")
        self.assertTrue(lines[hidden.name].split()[3].endswith("@x.com"))
        self.assert_no_tokens(lines[hidden.name], err, tokens=(own,))

    def test_list_still_hides_recognizable_foreign_tokens_outside_the_email_column(self):
        access, refresh, jwt = "ya29.foreign-test", "1//foreign-test", "eyJtest.header.signature"
        self.backup(f"name-{access}.json", why=f"原因 {refresh} {jwt}")
        rc, out, err = self.call("backups")
        self.assertEqual(rc, 0, err)
        line, = rows(out)
        self.assertIn("原因", line)
        self.assertIn("replaced-name-", line)
        self.assert_no_tokens(out, err, tokens=(access, refresh, jwt))

    def test_long_reason_is_listed_within_eight_seconds(self):
        path = self.backup("huge-reason.json", why="开头 " + "eyJ" * 150_000)
        r = self.raw_bounded("backups")
        self.assertEqual(r.returncode, 0, r.stderr)
        line, = rows(r.stdout)
        # 超过 4096 个字符的原因不显示原文（截断处可能切在令牌值中间，遮不干净）
        self.assertIn("（原因长得不正常，不显示）", line)
        self.assertNotIn("eyJ", r.stdout + r.stderr)
        self.assertTrue(line.endswith(path.name), line)
        self.assertEqual(self.agy_log(), [])


class BackupRestoreTest(BackupCase):
    def assert_isolated_validation(self):
        calls = self.agy_log()
        self.assertEqual([c["args"] for c in calls], [["login", "--status"], ["usage", "--json"]])
        self.assertTrue(all(c["home"] != self.home for c in calls))
        homes = {c["home"] for c in calls}
        self.assertEqual(len(homes), 1)
        isolated, = homes
        self.assertEqual(os.path.commonpath([isolated, self.home]), self.home)
        self.assertFalse(os.path.lexists(isolated), "验证结束后不留临时验证目录")

    def test_adds_verified_login_by_number_name_and_absolute_path(self):
        self.pool_fixture({"email": B, "files": login(B, rt=REFRESH + "-existing")})
        live_before = self.live_fixture()
        first = self.backup("a.json", files=login(A))
        unified = login(C, rel=UNIFIED)[UNIFIED]
        second = self.backup("b.json", files={UNIFIED: b64(unified)})
        third = self.backup("c.json", files=login("d@example.com"))
        # 三份一起存在，按编号选第二份时不能误收第一份。
        for index, (argv, path, email, rel) in enumerate((
            (("backups", "restore", "2"), second, C, UNIFIED),
            (("backups", "restore", first.name), first, A, LEGACY),
            (("backup", "restore", str(third)), third, "d@example.com", LEGACY),
        ), 2):
            with self.subTest(argv=argv):
                before = {p: p.read_bytes() for p in (first, second, third)}
                self.reset_calls()
                r = self.raw(*argv, stdin="y\n" if argv[-1] == "2" else "")
                self.assertEqual(r.returncode, 0, r.stderr)
                if argv[-1] == "2":
                    self.assertIn(RESTORE_PROMPT, r.stdout)
                else:
                    self.assertNotIn(RESTORE_PROMPT, r.stdout)
                self.assertIn(f"已加入 {email}", r.stdout)
                self.assertIn(f"从留底 {path.name} 收回", r.stdout)
                self.assertRegex(r.stdout, rf"池里[^\n]*#{index}\b")
                self.assertEqual(self.emails()[index - 1], email)
                self.assertEqual(self.pooled(index - 1, rel)["token"]["access_token"], ACCESS + "+r")
                self.assertEqual({p: p.read_bytes() for p in before}, before)
                self.assertEqual(self.live_snapshot(), live_before)
                self.assert_isolated_validation()
                self.assert_no_tokens(r.stdout, r.stderr)

    def test_number_restore_shows_the_current_row_and_waits_without_pool_lock(self):
        self.seed_ab()
        chosen = self.backup("second.json", files=login(C))
        older = self.backup("older.json", saved_at=(SAVED - dt.timedelta(days=1)).isoformat())
        self.backup("newer.json", files=login("unselected@x.com"),
                    saved_at=(SAVED + dt.timedelta(days=1)).isoformat())
        listing = self.ok(self.call("backups", "list"))
        before = self.state()
        asked = []

        def at_prompt():
            asked.append((sys.stdout.getvalue(), self.pool_locked(), self.state(), self.agy_log()))
            # 编号已变，但用户看到的那份没变；不能凭旧编号改收另一份。
            older.unlink()

        with mock.patch.object(sys, "stdin", cli._WatchedStdin(" \tYeS  \n", at_prompt)):
            rc, out, err = self.call("backups", "restore", "2")
        (seen, locked, state, calls), = asked
        self.assertFalse(locked)
        self.assertEqual(state, before)
        self.assertEqual(calls, [])
        header, = [line for line in seen.splitlines() if line.startswith("#")]
        self.assertIn(TIME_HEADER, header)
        self.assertEqual(header.split(), listing.splitlines()[0].split())
        row, = rows(seen)
        self.assertEqual(row.split(), rows(listing)[1].split())
        self.assertLess(seen.index(header), seen.index(row))
        self.assertLess(seen.index(row), seen.index(RESTORE_PROMPT))
        self.assertEqual(rc, 0, err)
        self.assertIn(f"从留底 {chosen.name} 收回", out)
        self.assertEqual(self.emails(), [A, B, C])
        self.assert_isolated_validation()

    def test_number_restore_refuses_non_yes_blank_eof_closed_and_invalid_utf8(self):
        self.seed_ab()
        self.backup("chosen.json", files=login(C))
        before = self.data_snapshot(), self.live_snapshot()
        argv = ("backups", "restore", "1")

        def check(result, prompted=True):
            self.assert_refused(result, "没收回")
            self.assertNotIn("意外错误", result[2])
            row, = rows(result[1])
            self.assertIn("replaced-chosen.json", row)
            if prompted:
                self.assertIn(RESTORE_PROMPT, result[1])
            self.assertEqual((self.data_snapshot(), self.live_snapshot()), before)
            self.assertEqual(self.agy_log(), [])

        for answer in ("n\n", "\n", "", " \t\n", "yes please\n", "ｙ\n"):
            with self.subTest(answer=answer):
                check(self.call_in(*argv, stdin=answer))
        with self.subTest(stdin="closed"):
            # 标准输入根本没开时问不出口（Python 的 input 直接报错），只要求亮出这一份并报「没收回」
            r = self.closed(*argv)
            check((r.returncode, r.stdout, r.stderr), prompted=False)
        for strict in (False, True):
            with self.subTest(invalid_utf8=True, strict=strict):
                check(self.raw_invalid_utf8(*argv, strict=strict))

    def assert_unreadable_pool_preview(self, result, path):
        _rc, out, err = result
        self.assert_refused(result, "账号池读不出")
        self.assertIn("没收回", err)
        self.assertNotIn("收回这一份？", out + err)
        self.assertIn(TIME_HEADER, out)
        line, = rows(out)
        self.assertTrue(line.endswith(path.name))
        self.assertIn("账号池读不出，没法比", line)
        self.assertEqual(self.agy_log(), [])

    def test_number_restore_refuses_broken_pool_without_asking(self):
        path = self.backup("chosen.json")
        Path(self.pool_path).write_bytes(b"{")
        before = self.data_snapshot(), self.live_snapshot()
        result = self.call_in("backups", "restore", "1", stdin="y\n")
        self.assert_unreadable_pool_preview(result, path)
        self.assertEqual((self.data_snapshot(), self.live_snapshot()), before)

    def test_number_restore_does_not_proceed_if_the_broken_pool_becomes_readable(self):
        self.pool_fixture({"email": B, "files": login(B)})
        path = self.backup("chosen.json")
        before = self.data_snapshot(), self.live_snapshot()
        pool = Path(self.pool_path)
        original = pool.read_bytes()
        pool.write_bytes(b"{")
        print_backups = S._print_backups
        recovered = []
        asked = []

        def print_and_repair(numbered, preview_pool):
            print_backups(numbered, preview_pool)
            if not recovered:
                self.assertIsNone(preview_pool)
                pool.write_bytes(original)
                recovered.append(self.emails())

        # 等坏池的预览已经亮出来再恢复池；就算这时能读，也不能开始确认。
        stdin = cli._WatchedStdin("y\n", lambda: asked.append(True))
        with (mock.patch.object(S, "_print_backups", side_effect=print_and_repair),
              mock.patch.object(sys, "stdin", stdin)):
            result = self.call("backups", "restore", "1")
        self.assertEqual(recovered, [[B]])
        self.assertEqual(asked, [])
        self.assert_unreadable_pool_preview(result, path)
        self.assertEqual((self.data_snapshot(), self.live_snapshot()), before)

    def test_number_restore_without_tty_or_override_does_not_ask(self):
        self.seed_ab()
        self.backup("chosen.json", files=login(C))
        before = self.data_snapshot(), self.live_snapshot()
        del self.env["AGYSWAP_ALLOW_NO_TTY"]
        argv = ("backups", "restore", "1")
        for r in (self.raw(*argv, stdin="y\n"), self.closed(*argv)):
            self.assert_refused((r.returncode, r.stdout, r.stderr), "按编号收回要先确认")
            self.assertNotIn(RESTORE_PROMPT, r.stdout)
            self.assertEqual((self.data_snapshot(), self.live_snapshot()), before)
            self.assertEqual(self.agy_log(), [])

    @unittest.skipUnless(hasattr(os, "openpty"), "没有伪终端")
    def test_number_restore_accepts_yes_and_refuses_ctrl_d_on_a_tty(self):
        self.seed_ab()
        self.backup("chosen.json", files=login(C))
        before = self.data_snapshot(), self.live_snapshot()
        argv = ("backups", "restore", "1")
        r = self.raw_tty(*argv, typed=b"\x04")
        self.assertIn(RESTORE_PROMPT, r.stdout)
        self.assert_refused((r.returncode, r.stdout, r.stderr), "没收回")
        self.assertEqual((self.data_snapshot(), self.live_snapshot()), before)
        self.assertEqual(self.agy_log(), [])
        r = self.raw_tty(*argv, typed=b" Y \n")
        self.assertIn(RESTORE_PROMPT, r.stdout)
        self.assertEqual(r.returncode, 0, r.stderr)
        self.assertEqual(self.emails(), [A, B, C])
        self.assert_isolated_validation()

    def test_number_restore_refuses_a_rewritten_replaced_or_missing_backup(self):
        self.seed_ab()
        bystander = self.backup("other.json", saved_at=(SAVED + dt.timedelta(days=1)).isoformat())
        for change in ("rewrite", "replace", "remove"):
            with self.subTest(change=change):
                path = self.backup("chosen.json", files=login(C))
                before = self.file_bytes(self.pool_path), self.live_snapshot(), bystander.read_bytes()
                old = path.read_bytes()
                rewritten = old.replace("测试留底".encode(), "另一个原因".encode())
                staged = Path(self.home, "replacement.json")
                staged.write_bytes(old)
                asked = []

                def at_prompt():
                    asked.append(sys.stdout.getvalue())
                    if change == "rewrite":
                        path.write_bytes(rewritten)
                    elif change == "replace":
                        staged.replace(path)  # 字节相同，但已不是展示时的文件。
                    else:
                        path.unlink()

                with mock.patch.object(sys, "stdin", cli._WatchedStdin("y\n", at_prompt)):
                    result = self.call("backups", "restore", "1")
                seen, = asked
                self.assertIn(RESTORE_PROMPT, seen)
                self.assertIn(path.name, seen)
                self.assertEqual((self.file_bytes(self.pool_path), self.live_snapshot(), bystander.read_bytes()), before)
                self.assertEqual(self.agy_log(), [])
                self.assertEqual(self.file_bytes(path), {"rewrite": rewritten, "replace": old, "remove": None}[change])
                self.assert_refused(result, "变了，没收回")

    def test_number_restore_refuses_if_the_pool_login_appears_disappears_or_changes(self):
        self.seed_ab()
        chosen = self.backup("chosen.json", files=login(C))
        saved = chosen.read_bytes()
        baseline = self.pool()
        live = self.live_snapshot()
        account = {"email": C, "files": login(C)}
        for change in ("appears", "removed", "replaced"):
            with self.subTest(change=change):
                self.write_pool({**baseline, "accounts": baseline["accounts"] + ([account] if change != "appears" else [])})
                if change == "appears":
                    preview = "池里没有这个号"
                else:
                    preview = "和池里 #3 一字不差"
                observed = []

                def at_prompt():
                    seen = sys.stdout.getvalue()
                    if change == "removed":
                        self.run_swap("rm", "-y", C)
                    else:
                        pool = self.pool()
                        if change == "appears":
                            pool["accounts"].append(account)
                        else:
                            pool["accounts"][-1] = {**account, "files": login(C, rt=REFRESH + "-next")}
                        self.write_pool(pool)
                    observed.append((seen, self.data_snapshot()))

                with mock.patch.object(sys, "stdin", cli._WatchedStdin("y\n", at_prompt)):
                    result = self.call("backups", "restore", " 1 ")
                (seen, after_change), = observed
                self.assertIn(preview, seen)
                self.assertIn(RESTORE_PROMPT, seen)
                self.assert_refused(result, "没收回")
                self.assertIn("池里", result[2])
                self.assertEqual(self.data_snapshot(), after_change)
                self.assertEqual(self.live_snapshot(), live)
                self.assertEqual(chosen.read_bytes(), saved)
                self.assertEqual(self.agy_log(), [])

    def test_number_restore_allows_refresh_or_quota_changes_to_the_same_pool_login(self):
        self.seed_ab()
        chosen = self.backup("chosen.json", files=login(C))
        saved = chosen.read_bytes()
        live = self.live_snapshot()
        baseline = self.pool()
        for change in ("files", "quota"):
            with self.subTest(change=change):
                self.reset_calls()
                account = {"email": C, "files": login(C), "usage": self.acct(1)["usage"]}
                self.write_pool({**baseline, "accounts": [*baseline["accounts"], account]})
                asked = []

                def at_prompt():
                    asked.append(sys.stdout.getvalue())
                    pool = self.pool()
                    if change == "files":
                        pool["accounts"][-1]["files"] = login(C, access=ACCESS + "-updated")
                    else:
                        pool["accounts"][-1]["usage"]["buckets"]["gemini-weekly"]["remaining"] = 0.01
                    self.write_pool(pool)

                with mock.patch.object(sys, "stdin", cli._WatchedStdin("y\n", at_prompt)):
                    out = self.ok(self.call("backups", "restore", "1"))
                seen, = asked
                self.assertIn(RESTORE_PROMPT, seen)
                self.assertIn(f"从留底 {chosen.name} 收回", out)
                self.assertEqual(self.emails(), [A, B, C])
                self.assertEqual(self.pooled(2)["token"]["access_token"], ACCESS + "+r")
                self.assertEqual(chosen.read_bytes(), saved)
                self.assertEqual(self.live_snapshot(), live)
                self.assert_isolated_validation()

    def test_named_restore_reports_an_unreadable_backup_stat_not_a_missing_name(self):
        self.pool_fixture({"email": B, "files": login(B)})
        live = self.live_fixture()
        path = self.backup("chosen.json")
        saved = path.read_bytes(), self.file_bytes(self.pool_path), self.names("replaced-")
        with self.unreadable_backup_stat(path):
            result = self.call("backups", "restore", path.name)
        self.assert_refused(result, "读不到")
        self.assertIn("没法核实", result[2])
        self.assertNotIn("没有叫", result[2])
        self.assertNotIn("不在了", result[2])
        self.assertEqual((path.read_bytes(), self.file_bytes(self.pool_path), self.names("replaced-")), saved)
        self.assertEqual(self.live_snapshot(), live)
        self.assertEqual(self.agy_log(), [])

    def test_number_restore_reports_a_stat_error_after_confirmation_not_a_changed_backup(self):
        self.pool_fixture({"email": B, "files": login(B)})
        live = self.live_fixture()
        path = self.backup("chosen.json")
        saved = path.read_bytes(), self.file_bytes(self.pool_path), self.names("replaced-")
        asked = []

        def at_prompt():
            asked.append(sys.stdout.getvalue())

        stdin = cli._WatchedStdin("y\n", at_prompt)
        with self.unreadable_backup_stat(path, when=lambda: bool(asked)), mock.patch.object(sys, "stdin", stdin):
            result = self.call("backups", "restore", "1")
        seen, = asked
        self.assertIn(RESTORE_PROMPT, seen)
        line, = rows(seen)
        self.assertTrue(line.endswith(path.name))
        self.assertIn("池里没有这个号", line)
        self.assert_refused(result, "读不到")
        self.assertIn("没法核实", result[2])
        self.assertNotIn("变了", result[2])
        self.assertNotIn("没有叫", result[2])
        self.assertNotIn("不在了", result[2])
        self.assertEqual((path.read_bytes(), self.file_bytes(self.pool_path), self.names("replaced-")), saved)
        self.assertEqual(self.live_snapshot(), live)
        self.assertEqual(self.agy_log(), [])

    def test_named_restore_does_not_compare_against_a_prior_pool_preview(self):
        self.seed_ab()
        path = self.backup("chosen.json", files=login(C))
        before = path.read_bytes()
        live = self.live_snapshot()
        real_lock = S.pool_lock
        concurrent = []

        def lock(*args, **kwargs):
            if not concurrent:
                concurrent.append(True)
                pool = self.pool()
                pool["accounts"].append({"email": C, "files": login(C, rt=REFRESH + "-concurrent")})
                self.write_pool(pool)
            return real_lock(*args, **kwargs)

        with mock.patch.object(S, "pool_lock", side_effect=lock):
            out = self.ok(self.call_in("backups", "restore", path.name, stdin="n\n"))
        self.assertEqual(concurrent, [True])
        self.assertNotIn(RESTORE_PROMPT, out)
        self.assertIn(f"从留底 {path.name} 收回", out)
        self.assertEqual(self.pooled(2)["token"]["refresh_token"], REFRESH)
        self.assertEqual(path.read_bytes(), before)
        self.assertEqual(self.live_snapshot(), live)
        self.assert_isolated_validation()

    def test_disappearing_numbered_backup_leaves_pending_switch_untouched(self):
        self.seed_ab()
        self.pending_switch()
        path = self.backup("chosen.json", files=login(C))
        data, entries = self.data_snapshot()
        live = self.live_snapshot()
        asked = []

        def at_prompt():
            asked.append(sys.stdout.getvalue())
            path.unlink()

        with mock.patch.object(sys, "stdin", cli._WatchedStdin("y\n", at_prompt)):
            result = self.call("backups", "restore", "1")
        seen, = asked
        self.assertIn(RESTORE_PROMPT, seen)
        self.assertIn(path.name, seen)
        self.assert_refused(result, "变了，没收回")
        del data[path.name]
        entries.remove(path.name)
        self.assertEqual(self.data_snapshot(), (data, entries))
        self.assertTrue(self.journal_exists())
        self.assertEqual(self.live_snapshot(), live)
        self.assertEqual(self.agy_log(), [])

    def test_name_and_path_restore_exact_whitespace_names_without_reading_stdin(self):
        self.seed_ab()
        live_before = self.live_snapshot()
        del self.env["AGYSWAP_ALLOW_NO_TTY"]
        plain = self.backup(" spaced.json", files=login("unselected@x.com"))
        named = self.backup(" spaced.json ", files=login(C))
        absolute = self.backup("\tother.json\t", files=login("absolute@x.com"))
        before = {path: path.read_bytes() for path in (plain, named, absolute)}
        for target, email in ((named.name, C), (str(absolute), "absolute@x.com")):
            with self.subTest(target=target):
                r = self.closed("backups", "restore", target)
                self.assertEqual(r.returncode, 0, r.stderr)
                self.assertNotIn(RESTORE_PROMPT, r.stdout)
                self.assertIn(f"已加入 {email}", r.stdout)
        self.assertEqual(self.emails(), [A, B, C, "absolute@x.com"])
        self.assertEqual({path: path.read_bytes() for path in before}, before)
        self.assertEqual(self.live_snapshot(), live_before)

    def test_replaces_another_login_and_saves_the_previous_pool_record(self):
        old = login(A, rt=REFRESH + "-old")
        self.pool_fixture({"email": A, "files": old}, {"email": B, "files": login(B)})
        live_before = self.live_fixture()
        path = self.backup("replacement.json", files=login(A, rt=REFRESH + "-new"))
        before = path.read_bytes()
        rc, out, err = self.call("backups", "restore", path.name)
        self.assertEqual(rc, 0, err)
        self.assertEqual(self.emails(), [A, B])
        self.assertEqual(self.pooled(0)["token"]["refresh_token"], REFRESH + "-new")
        self.assertEqual(self.pooled(0)["token"]["access_token"], ACCESS + "+r")
        new_name, = set(self.names("replaced-")) - {path.name}
        saved = json.loads(Path(self.data_dir, new_name).read_bytes())
        self.assertEqual(saved["files"], old)
        self.assertEqual(path.read_bytes(), before)
        self.assertEqual(self.live_snapshot(), live_before)
        self.assert_isolated_validation()
        self.assert_no_tokens(out, err)

    def test_restore_rechecks_the_target_record_after_isolated_validation(self):
        old = {"email": A, "files": login(A, rt=REFRESH + "-old")}
        other = {"email": B, "files": login(B, rt=REFRESH + "-other")}
        live = self.live_fixture()
        path = self.backup("chosen.json", files=login(A))
        saved = path.read_bytes()
        query_usage = S.query_usage
        for change in ("delete-target", "replace-target", "replace-other"):
            with self.subTest(change=change):
                self.pool_fixture(old, other)
                self.reset_calls()
                concurrent = []

                def query_and_change_pool(home):
                    # 模拟另一条命令在隔离验证进行时拿锁、提交自己的修改。
                    self.assertNotEqual(home, self.home)
                    usage = query_usage(home)
                    self.assertTrue(usage.usage)
                    with S.pool_lock(wait=0):
                        pool = self.pool()
                        if change == "delete-target":
                            del pool["accounts"][0]
                        else:
                            i = 0 if change == "replace-target" else 1
                            pool["accounts"][i]["files"] = login(pool["accounts"][i]["email"],
                                                                 rt=REFRESH + "-concurrent")
                        self.write_pool(pool)
                        concurrent.append((self.file_bytes(self.pool_path), pool["accounts"][-1]))
                    return usage

                with mock.patch.object(S, "query_usage", side_effect=query_and_change_pool):
                    rc, out, err = self.call("backups", "restore", path.name)
                (pool_after_change, other_after_change), = concurrent
                if change == "replace-other":
                    self.assertEqual(rc, 0, err)
                    self.assertIn(f"从留底 {path.name} 收回", out)
                    self.assertEqual(self.emails(), [A, B])
                    self.assertEqual(self.pooled(0)["token"]["refresh_token"], REFRESH)
                    self.assertEqual(self.acct(1), other_after_change)
                    self.assert_isolated_validation()
                else:
                    self.assertNotEqual(rc, 0, out)
                    self.assertNotIn("从留底", out)
                    self.assertEqual(self.file_bytes(self.pool_path), pool_after_change)
                    self.assertEqual(self.names("replaced-"), [path.name])
                    self.assertEqual(self.agy_args(), [["login", "--status"], ["usage", "--json"]])
                self.assertEqual(path.read_bytes(), saved)
                self.assertEqual(self.live_snapshot(), live)
                self.assert_no_tokens(out, err)

    def test_failed_validation_does_not_replace_pool_or_change_backup(self):
        self.pool_fixture({"email": A, "files": login()})
        live_before = self.live_fixture()
        for failure in ("REVOKED", "NET"):
            with self.subTest(failure=failure):
                access = failure + "-backups-test-access"
                path = self.backup(f"{failure}.json", files=login(access=access, rt=REFRESH + "-new"))
                before = path.read_bytes()
                pool_before = self.file_bytes(self.pool_path)
                names_before = self.names("replaced-")
                self.reset_calls()
                r = self.raw("backups", "restore", path.name)
                self.assertNotEqual(r.returncode, 0)
                self.assertEqual(self.file_bytes(self.pool_path), pool_before)
                self.assertEqual(path.read_bytes(), before)
                self.assertEqual(self.names("replaced-"), names_before)
                self.assertEqual(self.live_snapshot(), live_before)
                self.assert_isolated_validation()
                self.assert_no_tokens(r.stdout, r.stderr, tokens=(access, ACCESS, REFRESH))

    def test_unrestorable_backups_do_not_call_agy_or_change_pool(self):
        self.pool_fixture({"email": B, "files": login(B)})
        live_before = self.live_fixture()
        bad_json = self.backup("bad-json.json")
        bad_json.write_bytes(b"{")
        directory = Path(self.data_dir, "replaced-not-a-file")
        directory.mkdir()
        paths = (
            bad_json, directory, self.backup("wrong-files.json", files={}),
            self.backup("aux-only.json", files={SCOPE: "范围", SESSION: ""}),
            self.backup("unknown.json", files=login("")),
            self.backup("mixed.json", files={**login(), **login(A, rt=REFRESH + "-2", rel=UNIFIED)}),
        )
        pool_before = self.file_bytes(self.pool_path)
        for path in paths:
            with self.subTest(path=path.name):
                before = path.read_bytes() if path.is_file() else None
                self.assert_refused(self.call("backups", "restore", path.name), "没法收回")
                self.assertEqual(self.file_bytes(self.pool_path), pool_before)
                self.assertEqual(self.live_snapshot(), live_before)
                self.assertEqual(self.agy_log(), [])
                if before is None:
                    self.assertTrue(path.is_dir())
                else:
                    self.assertEqual(path.read_bytes(), before)

    def test_bad_restore_targets_are_rejected_without_changes(self):
        self.pool_fixture({"email": B, "files": login(B)})
        path = self.backup("valid.json")
        outside = Path(self.home, path.name)
        outside.write_bytes(path.read_bytes())
        before = self.state()
        files_before = (path.read_bytes(), outside.read_bytes())
        for target, message in (("0", "没有第"), ("2", "没有第"), (LONG_NUMBER, "没有第"),
                                ("replaced-missing.json", "没有叫"), (str(outside), "不在数据目录")):
            with self.subTest(target=target[:40]):
                result = self.call("backups", "restore", target)
                self.assert_refused(result, message)
                self.assertNotIn("意外错误", result[2])
                self.assertNotIn(RESTORE_PROMPT, result[1])
                self.assertNotIn(str(outside), result[1] + result[2])
                self.assertEqual(self.state(), before)
                self.assertEqual((path.read_bytes(), outside.read_bytes()), files_before)
                self.assertEqual(self.agy_log(), [])

    def test_restoring_a_removed_live_account_clears_only_its_unmanaged_mark(self):
        self.seed_ab()
        # 先删现场的 A，给 B 的回收留一个不该被清掉的对照指纹。
        for email, i in ((A, 0), (B, 0)):
            self.set_live(self.pooled(i))
            self.ok(self.call("rm", email, "-y"))
            if email == A:
                other, = self.pool()["unmanaged"]
                first, = self.names("replaced-")
        self.assertEqual(self.emails(), [])
        marks = set(self.pool()["unmanaged"])
        self.assertEqual(len(marks), 2)
        self.assertIn(other, marks)
        removed, = set(self.names("replaced-")) - {first}
        backup = Path(self.data_dir, removed)
        before = backup.read_bytes()
        self.assertEqual(json.loads(before)["email"], B)
        live_before = self.live_snapshot()
        self.ok(self.call("backups", "restore", removed))
        self.assertEqual(self.emails(), [B])
        self.assertEqual(self.pool().get("unmanaged"), [other])
        self.assertEqual(backup.read_bytes(), before)
        self.assertEqual(self.live_snapshot(), live_before)

    def test_restore_settles_a_pending_switch_first_like_add_from(self):
        # 有没做完的切换时，和 `add --from` 一样先了结它（这里是撤回到切换前的 B），再验证入池。
        self.seed_ab()
        before_live = self.pending_switch()
        self.assertTrue(self.journal_exists())
        path = self.backup("pending-switch.json", files=login(C))
        before = path.read_bytes()
        at_validation = []
        real_run = S._run_agy

        def observe(args, *rest, **kwargs):
            at_validation.append((self.journal_exists(), self.live_snapshot()))
            return real_run(args, *rest, **kwargs)

        with mock.patch.object(S, "_run_agy", side_effect=observe):
            rc, out, err = self.call("backups", "restore", path.name)
        self.assertEqual(rc, 0, err)
        self.assertIn(f"已加入 {C}", out)
        self.assertEqual(self.emails(), [A, B, C])
        self.assertEqual(path.read_bytes(), before)
        self.assert_isolated_validation()
        self.assertTrue(at_validation)
        self.assertTrue(all(state == (False, before_live) for state in at_validation))
        self.assertFalse(self.journal_exists())
        self.assertEqual(self.live_snapshot(), before_live)
        self.assert_no_tokens(out, err)

    def test_restore_stops_before_validation_if_the_pending_switch_cannot_be_settled(self):
        self.seed_ab()
        self.pending_switch()
        path = self.backup("pending-switch.json", files=login(C))
        # 切换记录确实存在，但内容损坏，不能安全了结。
        Path(S.journal_path()).write_bytes(b"{")
        before = self.data_snapshot(), self.live_snapshot()
        rc, out, err = self.call("backups", "restore", path.name)
        self.assertNotEqual(rc, 0)
        self.assertNotIn("意外错误", err)
        self.assertNotIn("已加入", out)
        self.assertEqual((self.data_snapshot(), self.live_snapshot()), before)
        self.assertEqual(self.agy_log(), [])
        self.assert_no_tokens(out, err)

    def test_other_files_are_reported_and_not_imported(self):
        self.set_behavior({"refresh_on_usage": False})
        files = {**login(rel=UNIFIED), SESSION: "", SCOPE: "留底范围"}
        path = self.backup("with-extra.json", files=files, other_files={"old-credential": b64("旧文件")})
        before = path.read_bytes()
        live_before = self.live_fixture()
        rc, out, err = self.call("backups", "restore", path.name)
        self.assertEqual(rc, 0, err)
        self.assertIn("没有收进池里", out)
        self.assertEqual(self.acct(0)["files"], files)
        self.assertFalse(self.acct(0).get("other_files"))
        self.assertEqual(path.read_bytes(), before)
        self.assertEqual(self.live_snapshot(), live_before)
        self.assert_no_tokens(out, err)

    def test_malformed_other_files_do_not_match_and_are_not_imported(self):
        self.set_behavior({"refresh_on_usage": False})
        files = login()
        for extra in (["旧文件"], {"old-token": {"b64": "***"}}):
            with self.subTest(shape=type(extra).__name__):
                self.pool_fixture({"email": A, "files": files, "other_files": {"old-token": "旧文件"}})
                path = self.backup("malformed-extra.json", files=files, other_files=extra)
                before = path.read_bytes()
                line, = rows(self.ok(self.call("backups")))
                self.assertNotIn("一字不差", line)
                self.assertIn("是同一次登录，文件有差异", line)
                out = self.ok(self.call("backups", "restore", path.name))
                self.assertIn("格式认不出", out)
                self.assertIn("没有收进池里", out)
                self.assertEqual(self.acct(0)["files"], files)
                self.assertEqual(self.acct(0).get("other_files"), {"old-token": "旧文件"})
                self.assertEqual(path.read_bytes(), before)

    def test_restore_hints_follow_the_live_login_and_current_pool_number(self):
        self.set_behavior({"refresh_on_usage": False})
        path = self.backup("chosen.json")
        for case in ("same-different", "same-identical", "another-login", "another-account", "unreadable", "renumbered"):
            with self.subTest(case=case):
                self.pool_fixture({"email": B, "files": login(B)})
                self.reset_calls()
                live = {
                    "same-different": login(access=ACCESS + "-live"), "same-identical": login(),
                    "another-login": login(rt=REFRESH + "-live"),
                    "another-account": login(B), "unreadable": login(B), "renumbered": login(B),
                }[case]
                self.set_live(json.loads(live[LEGACY]))
                bad_scope = Path(self.path(SCOPE))
                if case == "unreadable":
                    bad_scope.parent.mkdir(parents=True, exist_ok=True)
                    bad_scope.symlink_to(self.path("missing-scope"))
                try:
                    if case == "renumbered":
                        real_import = S._import_login

                        def import_and_renumber(sample):
                            result = real_import(sample)
                            self.assertEqual(self.emails(), [B, A])
                            pool = self.pool()
                            pool["accounts"].insert(0, {"email": C, "files": login(C)})
                            self.write_pool(pool)
                            return result

                        with mock.patch.object(S, "_import_login", side_effect=import_and_renumber):
                            out = self.ok(self.call("backups", "restore", path.name))
                    else:
                        out = self.ok(self.call("backups", "restore", path.name))
                finally:
                    if case == "unreadable":
                        bad_scope.unlink()
                index = 3 if case == "renumbered" else 2
                self.assertEqual(self.emails()[index - 1], A)
                self.assertIn(f"它在池里是 #{index}。", out)
                self.assert_isolated_validation()
                if case == "same-different":
                    self.assertIn("不能确认哪份更新", out)
                elif case == "same-identical":
                    self.assertIn("现场与池中记录一致", out)
                elif case == "unreadable":
                    self.assertIn("不能确认 agy 当前用的是哪份登录", out)
                elif case == "another-login":
                    self.assertIn("不是刚收回的这一次登录", out)
                    self.assertIn(f"`agyswap use {index}`", out)
                else:
                    self.assertIn(f"现在登录的是 {B}", out)
                    self.assertIn(f"要换过去运行 `agyswap use {index}`", out)
                if case in ("same-different", "same-identical", "unreadable"):
                    self.assertNotIn("agyswap use", out)
                elif case == "renumbered":
                    self.assertNotIn("`agyswap use 2`", out)

    def test_restore_does_not_suggest_use_if_the_imported_login_is_already_gone_or_replaced(self):
        live = self.live_fixture()
        path = self.backup("chosen.json")
        saved = path.read_bytes()
        real_import = S._import_login
        for change, message in (("deleted", "刚收回就又被别的命令从池里删掉了"),
                                ("replaced", "已被替换或无法核实")):
            with self.subTest(change=change):
                self.pool_fixture({"email": B, "files": login(B)})
                self.reset_calls()
                concurrent = []

                def import_and_change_pool(sample):
                    result = real_import(sample)
                    self.assertEqual(self.emails(), [B, A])
                    self.assertEqual(self.pooled(1)["token"]["refresh_token"], REFRESH)
                    with S.pool_lock(wait=0):
                        pool = self.pool()
                        if change == "deleted":
                            del pool["accounts"][1]
                        else:
                            pool["accounts"][1]["files"] = login(A, rt=REFRESH + "-concurrent")
                        self.write_pool(pool)
                        concurrent.append(self.file_bytes(self.pool_path))
                    return result

                with mock.patch.object(S, "_import_login", side_effect=import_and_change_pool):
                    _rc, out, err = self.call("backups", "restore", path.name)
                expected, = concurrent
                self.assertIn(f"从留底 {path.name} 收回", out)
                self.assertIn(message, out)
                self.assertNotIn("agyswap use", out + err)
                self.assertEqual(self.file_bytes(self.pool_path), expected)
                self.assertEqual(path.read_bytes(), saved)
                self.assertEqual(self.live_snapshot(), live)
                self.assert_isolated_validation()
                self.assert_no_tokens(out, err)

    def test_restore_success_uses_placeholder_for_an_overlong_email(self):
        for kind, email in LONG_EMAILS.items():
            with self.subTest(kind=kind):
                self.reset_calls()
                path = self.backup(f"long-{kind}.json", files=login(email))
                rc, out, err = self.call("backups", "restore", path.name)
                self.assertEqual(rc, 0, err)
                self.assertIn(f"已加入 {LONG_EMAIL_LABEL}", out)
                self.assertNotIn(email, out + err)
                self.assertIn(email, self.emails())
                self.assert_isolated_validation()


class BackupRmTest(BackupCase):
    def setUp(self):
        super().setUp()
        self.seed_ab()  # 先建好正常账号池和锁；下列操作不该再改它们。
        self.live_fixture()
        self.other_entries()
        self.first = self.backup("first.json")
        self.second = self.backup("second.json", files=login(B))

    def assert_untouched(self, before):
        data, live = before
        self.assertEqual(self.data_snapshot(), data)
        self.assertEqual(self.live_snapshot(), live)
        self.assertEqual(self.agy_log(), [])

    def test_select_exactly_one_of_targets_older_and_all(self):
        before = self.data_snapshot(), self.live_snapshot()
        for args in ((), (self.first.name, "--older", "1"), (self.first.name, "--all"),
                     ("--older", "1", "--all"), (self.first.name, "--older", "1", "--all")):
            with self.subTest(args=args):
                self.assert_refused(self.call_in("backups", "rm", *args, stdin="y\n"), "要删哪些")
                self.assert_untouched(before)

    def test_repeated_older_is_rejected_regardless_of_values_or_yes_flag(self):
        before = self.data_snapshot(), self.live_snapshot()
        for earlier, later in (("0", "1"), ("1", "0"), ("-1", "1"), ("100000000", "1"), ("30", "1")):
            for flags in ((), ("-y",)):
                with self.subTest(earlier=earlier, later=later, flags=flags):
                    r = self.raw("backups", "rm", *flags, "--older", earlier, "--older", later, stdin="y\n")
                    self.assertGreater(r.returncode, 0)
                    self.assert_untouched(before)

    def test_ambiguous_cli_forms_are_rejected_without_changes(self):
        before = self.data_snapshot(), self.live_snapshot()
        for args in (("rm", "-y", "--al"), ("rm", "-y", "--ol", "1"), ("rm", "--all", "--ye"),
                     ("rm", self.first.name, "--all", self.second.name),
                     ("restore", "--hel", self.first.name), ("rest", self.first.name)):
            with self.subTest(args=args):
                r = self.raw("backups", *args, stdin="y\n")
                self.assertGreater(r.returncode, 0)
                self.assert_untouched(before)

    def test_older_must_be_at_least_one_day(self):
        before = self.data_snapshot(), self.live_snapshot()
        for days in ("0", "-1"):
            with self.subTest(days=days):
                rc, out, _err = self.call("backups", "rm", "--older", days, "-y")
                self.assertNotEqual(rc, 0)
                self.assertNotIn(prompt(1), out)
                self.assert_untouched(before)

    def test_older_overflow_is_a_cli_error_without_deleting_anything(self):
        before = self.data_snapshot(), self.live_snapshot()
        # 分别越过日期下界、timedelta 的范围和 Python 的整数字符串转换上限。
        for days in ("100000000", "1000000000", LONG_NUMBER):
            with self.subTest(days=days[:20]):
                r = self.raw("backups", "rm", "--older", days, "-y")
                self.assertGreater(r.returncode, 0)
                self.assertIn("--older", r.stderr)
                self.assertNotIn("Traceback", r.stderr)
                self.assertNotIn("意外错误", r.stderr)
                self.assertNotIn("已删掉", r.stdout)
                self.assert_untouched(before)

    def test_older_includes_the_exact_cutoff_and_uses_mtime_only_as_fallback(self):
        now = SAVED + dt.timedelta(days=3)
        cutoff = now - dt.timedelta(days=2)
        second = dt.timedelta(seconds=1)
        at_cutoff = self.backup("at-cutoff.json", saved_at=cutoff.isoformat())
        by_mtime = self.backup("by-mtime.json", saved_at="坏时间")
        newer = self.backup("too-new.json", saved_at=(cutoff + second).isoformat())
        future = self.backup("future.json", saved_at=(now + second).isoformat())
        for path, when in ((at_cutoff, now), (by_mtime, cutoff - second), (newer, SAVED), (future, SAVED)):
            os.utime(path, (when.timestamp(), when.timestamp()))
        keep = {p: p.read_bytes() for p in (newer, future)}
        with mock.patch.object(S, "now_utc", return_value=now.astimezone(dt.timezone.utc)):
            rc, out, err = self.call("backups", "rm", "-y", "--older", "2")
        self.assertEqual(rc, 0, err)
        self.assertNotIn("？[y/N]", out)
        summary = after_removal(out, 4)
        for path in (self.first, self.second, at_cutoff, by_mtime):
            self.assertFalse(path.exists())
            self.assertIn(path.name, summary)
        self.assertEqual({p: p.read_bytes() for p in keep}, keep)
        self.assertEqual(self.agy_log(), [])
        self.assert_no_tokens(out, err)

    def test_no_match_is_a_success_without_prompt_or_deletion(self):
        before = self.data_snapshot(), self.live_snapshot()
        with mock.patch.object(S, "now_utc", return_value=SAVED.astimezone(dt.timezone.utc)):
            out = self.ok(self.call("backups", "rm", "--older", "1"))
        self.assertIn("没有符合条件的留底，什么都没删。", out)
        self.assertNotIn("？[y/N]", out)
        self.assert_untouched(before)
        self.first.unlink()
        self.second.unlink()
        before = self.data_snapshot(), self.live_snapshot()
        out = self.ok(self.call("backups", "rm", "--all"))
        self.assertIn("没有符合条件的留底，什么都没删。", out)
        self.assertNotIn("？[y/N]", out)
        self.assert_untouched(before)

    def test_preview_uses_full_list_numbers_and_precedes_confirmation(self):
        full = rows(self.ok(self.call("backups", "list")))
        before = self.data_snapshot(), self.live_snapshot()
        asked = []

        def at_prompt():
            locked = self.pool_locked()
            self.assert_untouched(before)
            asked.append((sys.stdout.getvalue(), locked))

        with mock.patch.object(sys, "stdin", cli._WatchedStdin("n\n", at_prompt)):
            rc, out, err = self.call("backups", "rm", self.second.name)
        self.assert_refused((rc, out, err), "没删")
        (seen, locked), = asked
        self.assertFalse(locked)
        header, = [line for line in seen.splitlines() if line.startswith("#")]
        self.assertIn(TIME_HEADER, header)
        row, = rows(seen)
        # 列宽可能随要删的行数变化；内容和原编号不能变。
        self.assertEqual(row.split(), full[1].split())
        self.assertLess(seen.index(row), seen.index(WARNING))
        self.assertLess(seen.index(WARNING), seen.index(prompt(1)))
        self.assert_untouched(before)

    def test_non_yes_answers_and_eof_leave_everything_untouched(self):
        before = self.data_snapshot(), self.live_snapshot()
        for answer in ("n\n", "\n", "", "   \t\n", "yes please\n", "ｙ\n"):
            with self.subTest(answer=answer):
                result = self.call_in("backups", "rm", "1", stdin=answer)
                self.assertIn(prompt(1), result[1])
                self.assert_refused(result, "没删")
                self.assert_untouched(before)

    def test_invalid_utf8_is_not_confirmation_to_remove(self):
        before = self.data_snapshot(), self.live_snapshot()
        for strict in (False, True):
            with self.subTest(strict=strict):
                result = self.raw_invalid_utf8("backups", "rm", "1", strict=strict)
                self.assert_refused(result, "没删")
                self.assertIn(prompt(1), result[1])
                self.assertNotIn("意外错误", result[2])
                self.assert_untouched(before)

    def test_older_and_all_also_require_confirmation_when_they_select_entries(self):
        before = self.data_snapshot(), self.live_snapshot()
        now = SAVED + dt.timedelta(days=2)
        with mock.patch.object(S, "now_utc", return_value=now.astimezone(dt.timezone.utc)):
            for args in (("--older", "1"), ("--all",)):
                with self.subTest(args=args):
                    result = self.call_in("backups", "rm", *args, stdin="n\n")
                    self.assert_refused(result, "没删")
                    self.assertIn(prompt(2), result[1])
                    self.assertEqual(len(rows(result[1])), 2)
                    self.assert_untouched(before)

    def test_closed_stdin_with_override_counts_as_no_confirmation(self):
        before = self.data_snapshot(), self.live_snapshot()
        r = self.closed("backups", "rm", "1")
        self.assert_refused((r.returncode, r.stdout, r.stderr), "没删")
        self.assertNotIn("Traceback", r.stderr)
        self.assert_untouched(before)

    def test_without_tty_or_override_it_does_not_ask(self):
        before = self.data_snapshot(), self.live_snapshot()
        del self.env["AGYSWAP_ALLOW_NO_TTY"]
        piped = self.raw("backups", "rm", "1", stdin="y\n")
        closed = self.closed("backups", "rm", "1")
        for r in (piped, closed):
            self.assert_refused((r.returncode, r.stdout, r.stderr), "要确认才删")
            self.assertNotIn(prompt(1), r.stdout)
            self.assert_untouched(before)

    @unittest.skipUnless(hasattr(os, "openpty"), "没有伪终端")
    def test_real_tty_accepts_yes_and_treats_ctrl_d_as_no(self):
        before = self.data_snapshot(), self.live_snapshot()
        for typed in (b"\x04", b" \tYeS  \n"):
            with self.subTest(typed=typed):
                r = self.raw_tty("backups", "rm", "1", typed=typed)
                self.assertIn(prompt(1), r.stdout)
                if typed == b"\x04":
                    self.assert_refused((r.returncode, r.stdout, r.stderr), "没删")
                    self.assertNotIn("要确认才删", r.stderr)
                    self.assert_untouched(before)
                else:
                    self.assertEqual(r.returncode, 0, r.stderr)
                    self.assertIn("已删掉 1 份留底", r.stdout)
                    self.assertFalse(self.first.exists())
                    self.assertTrue(self.second.exists())
                    self.assert_no_tokens(r.stdout, r.stderr)
        self.assertEqual(self.agy_log(), [])

    def test_yes_is_case_insensitive_and_allows_outer_whitespace(self):
        for path, reply in ((self.first, "y\n"), (self.second, " \tY  \n")):
            with self.subTest(reply=reply):
                out = self.ok(self.call_in("backups", "rm", path.name, stdin=reply))
                self.assertIn(prompt(1), out)
                self.assertIn(path.name, after_removal(out, 1))
                self.assertFalse(path.exists())

    def test_yes_flag_rejects_numbers_even_mixed_with_filenames(self):
        before = self.data_snapshot(), self.live_snapshot()
        for targets in (("1",), (self.first.name, "2")):
            with self.subTest(targets=targets):
                result = self.call("backups", "rm", "-y", *targets)
                self.assert_refused(result, "带 -y 时要写完整的文件名")
                self.assertNotIn("？[y/N]", result[1])
                self.assert_untouched(before)

    def test_yes_flag_with_filenames_deletes_only_selected_backups(self):
        keep = self.backup("unselected.json")
        data, entries = self.data_snapshot()
        live_before = self.live_snapshot()
        r = self.raw("backup", "rm", "-y", self.first.name, self.second.name, stdin="n\n")
        self.assertEqual(r.returncode, 0, r.stderr)
        self.assertNotIn("？[y/N]", r.stdout)
        summary = after_removal(r.stdout, 2)
        for path in (self.first, self.second):
            self.assertIn(path.name, summary)
            del data[path.name]
            entries.remove(path.name)
        self.assert_untouched(((data, entries), live_before))
        self.assertTrue(keep.exists())
        self.assert_no_tokens(r.stdout, r.stderr)

    def test_cleanup_refuses_while_a_switch_is_pending(self):
        # 有没做完的切换时拒绝清理——不删留底，也不顺手去撤回或了结那次切换。
        self.pending_switch()
        before = self.data_snapshot(), self.live_snapshot()
        for args in (("-y", self.first.name), ("-y", "--all"), ("-y", "--older", "1"), ("1",)):
            with self.subTest(args=args):
                rc, out, err = self.call_in("backups", "rm", *args, stdin="y\n")
                self.assertNotEqual(rc, 0)
                self.assertIn("切换没做完", err)
                self.assertNotIn("？[y/N]", out)
                self.assertNotIn("已删掉", out)
                self.assertTrue(self.journal_exists())
                self.assert_untouched(before)

    def test_cleanup_refuses_when_it_cannot_check_for_a_pending_switch(self):
        before = self.data_snapshot(), self.live_snapshot()
        journal = S.journal_path()
        real_lstat = os.lstat
        for phase in ("before", "after"):
            with self.subTest(phase=phase):
                asked = []

                def at_prompt():
                    asked.append(sys.stdout.getvalue())

                def lstat(path, *args, **kwargs):
                    if os.fspath(path) == journal and (phase == "before" or asked):
                        raise PermissionError(errno.EACCES, "测试：无法检查切换记录", journal)
                    return real_lstat(path, *args, **kwargs)

                stdin = cli._WatchedStdin("y\n", at_prompt)
                with mock.patch.object(os, "lstat", side_effect=lstat), mock.patch.object(sys, "stdin", stdin):
                    result = self.call("backups", "rm", "1")
                self.assert_refused(result, "没法确认有没有没做完的切换")
                self.assertNotIn("意外错误", result[2])
                self.assertNotIn("已删掉", result[1])
                if phase == "before":
                    self.assertEqual(asked, [])
                    self.assertNotIn(prompt(1), result[1])
                else:
                    seen, = asked
                    self.assertIn(prompt(1), seen)
                self.assert_untouched(before)

    def test_cleanup_checks_again_for_a_switch_that_starts_during_confirmation(self):
        asked = []

        def at_prompt():
            self.pending_switch()
            asked.append((sys.stdout.getvalue(), self.data_snapshot(), self.live_snapshot()))

        with mock.patch.object(sys, "stdin", cli._WatchedStdin("y\n", at_prompt)):
            result = self.call("backups", "rm", "1")
        (seen, data, live), = asked
        self.assertIn(prompt(1), seen)
        self.assertIn(self.first.name, seen)
        self.assert_refused(result, "切换没做完")
        self.assertNotIn("已删掉", result[1])
        self.assertTrue(self.journal_exists())
        self.assert_untouched((data, live))

    def test_partial_interruption_or_error_reports_exactly_which_entry_was_removed(self):
        real_unlink = os.unlink
        for error, expected_rc in ((KeyboardInterrupt, 130), (RuntimeError, 1)):
            with self.subTest(error=error.__name__):
                self.backup("first.json")
                self.backup("second.json", files=login(B))
                data, entries = self.data_snapshot()
                live = self.live_snapshot()
                attempted = []

                def unlink(path, *args, **kwargs):
                    candidate = Path(path)
                    if candidate in (self.first, self.second):
                        attempted.append(candidate)
                        if len(attempted) == 2:
                            raise error("测试：第二次删除中断")
                    return real_unlink(path, *args, **kwargs)

                with mock.patch.object(os, "unlink", side_effect=unlink):
                    rc, out, err = self.call("backups", "rm", "-y", self.first.name, self.second.name)
                self.assertEqual(rc, expected_rc, err)
                self.assertEqual(set(attempted), {self.first, self.second})
                deleted, remaining = attempted
                summary, = [line for line in err.splitlines() if "已经删掉" in line]
                self.assertIn("已经删掉 1 份留底", summary)
                self.assertIn(deleted.name, summary)
                self.assertNotIn(remaining.name, summary)
                del data[deleted.name]
                entries.remove(deleted.name)
                self.assert_untouched(((data, entries), live))
                self.assert_no_tokens(out, err)

    def test_sigint_after_unlink_reports_every_file_actually_deleted(self):
        real_unlink = os.unlink
        for interrupt_after in (1, 2):
            with self.subTest(interrupt_after=interrupt_after):
                self.backup("first.json")
                self.backup("second.json", files=login(B))
                paths = {self.first, self.second, self.backup("third.json", files=login(C))}
                data, entries = self.data_snapshot()
                live = self.live_snapshot()
                unlinked = []

                def unlink(path, *args, **kwargs):
                    real_unlink(path, *args, **kwargs)
                    candidate = Path(path)
                    if candidate in paths:
                        unlinked.append(candidate)
                        if len(unlinked) == interrupt_after:
                            signal.raise_signal(signal.SIGINT)

                # 固定 SIGINT 的默认 Python 行为，退出测试时还原 pytest 的处理器。
                handler = signal.signal(signal.SIGINT, signal.default_int_handler)
                try:
                    with mock.patch.object(S.os, "unlink", side_effect=unlink):
                        rc, out, err = self.call("backups", "rm", "-y", "--all")
                finally:
                    signal.signal(signal.SIGINT, handler)
                self.assertEqual(rc, 130, err)
                removed = {path.name for path in paths if not path.exists()}
                self.assertEqual(len(removed), interrupt_after)
                self.assertEqual(removed, {path.name for path in unlinked})
                summary, = [line for line in err.splitlines() if "已经删掉" in line]
                match = re.search(r"已经删掉 ([0-9]+) 份留底", summary)
                self.assertIsNotNone(match, summary)
                reported = re.findall(r"replaced-[A-Za-z0-9.-]+", summary)
                self.assertEqual(int(match[1]), len(removed))
                self.assertCountEqual(reported, removed)
                for name in removed:
                    del data[name]
                    entries.remove(name)
                self.assert_untouched(((data, entries), live))
                self.assert_no_tokens(out, err)

    def test_cleanup_rechecks_pool_relation_but_allows_same_login_refresh(self):
        self.set_pooled(0, json.loads(login()[LEGACY]))
        stable = self.second
        changed = self.first
        baseline = self.pool()
        live = self.live_snapshot()
        for change in ("removed", "replaced", "refreshed"):
            with self.subTest(change=change):
                self.write_pool(baseline)
                self.backup("first.json")
                self.backup("second.json", files=login(B))
                asked = []

                def at_prompt():
                    seen = sys.stdout.getvalue()
                    if change == "removed":
                        self.run_swap("rm", "-y", A)
                    elif change == "replaced":
                        self.set_pooled(0, json.loads(login(rt=REFRESH + "-next")[LEGACY]))
                    else:
                        self.set_pooled(0, json.loads(login(access=ACCESS + "-refreshed")[LEGACY]))
                    asked.append((seen, self.data_snapshot()))

                with mock.patch.object(sys, "stdin", cli._WatchedStdin("yes\n", at_prompt)):
                    rc, out, err = self.call("backups", "rm", changed.name, stable.name)
                (seen, (data, entries)), = asked
                self.assertIn(prompt(2), seen)
                line, = [line for line in rows(seen) if line.endswith(changed.name)]
                self.assertIn("和池里 #1 一字不差", line)
                if change == "refreshed":
                    self.assertEqual(rc, 0, err)
                    self.assertIn(changed.name, after_removal(out, 2))
                    deleted = (stable, changed)
                else:
                    self.assertEqual(rc, 1, err)
                    self.assertTrue(any("没删" in line and changed.name in line for line in err.splitlines()))
                    self.assertIn(stable.name, after_removal(out, 1))
                    deleted = (stable,)
                for path in deleted:
                    del data[path.name]
                    entries.remove(path.name)
                self.assert_untouched(((data, entries), live))
                self.assert_no_tokens(out, err)

    def test_cleanup_checks_digest_when_file_stamp_and_size_match(self):
        original = self.first.read_bytes()
        changed = original.replace("测试留底".encode(), "改过留底".encode())
        self.assertNotEqual(original, changed)
        self.assertEqual(len(original), len(changed))
        data, entries = self.data_snapshot()
        live = self.live_snapshot()
        stamp = self.first.stat()
        asked = []

        def at_prompt():
            asked.append(sys.stdout.getvalue())
            self.first.write_bytes(changed)
            os.utime(self.first, ns=(stamp.st_atime_ns, stamp.st_mtime_ns))

        with mock.patch.object(S, "_file_stamp", return_value=("fixed",)), \
                mock.patch.object(sys, "stdin", cli._WatchedStdin("y\n", at_prompt)):
            rc, out, err = self.call("backups", "rm", self.first.name)
        seen, = asked
        self.assertIn(prompt(1), seen)
        self.assertEqual(rc, 1, err)
        self.assertTrue(any("没删" in line and self.first.name in line for line in err.splitlines()))
        data[self.first.name] = changed
        self.assert_untouched(((data, entries), live))
        self.assert_no_tokens(out, err)

    def test_rechecks_rewritten_replaced_and_missing_entries_after_prompt(self):
        rewritten = self.backup("rewritten.json")
        replaced = self.backup("replaced-in-place.json")
        missing = self.backup("vanished.json")
        stable = self.first
        old_bytes = replaced.read_bytes()
        other = self.second.read_bytes()
        staged = Path(self.home, "replacement.json")
        staged.write_bytes(old_bytes)
        rewrite = rewritten.read_bytes().replace("测试留底".encode(), "改过留底".encode())
        asked = []

        def at_prompt():
            asked.append(sys.stdout.getvalue())
            self.assertTrue(all(path.exists() for path in (stable, rewritten, replaced, missing)))
            rewritten.write_bytes(rewrite)
            os.replace(staged, replaced)  # 新 inode，内容没有变。
            missing.unlink()

        with mock.patch.object(sys, "stdin", cli._WatchedStdin("yes\n", at_prompt)):
            rc, out, err = self.call("backups", "rm", *(p.name for p in (stable, rewritten, replaced, missing)))
        seen, = asked
        self.assertIn(prompt(4), seen)
        self.assertEqual(rc, 1)
        for path in (rewritten, replaced, missing):
            with self.subTest(path=path.name):
                self.assertTrue(any("没删" in line and path.name in line for line in err.splitlines()), err)
        self.assertEqual(rewritten.read_bytes(), rewrite)
        self.assertEqual(replaced.read_bytes(), old_bytes)
        self.assertFalse(missing.exists())
        self.assertFalse(stable.exists())
        self.assertEqual(self.second.read_bytes(), other)
        summary = after_removal(out, 1)
        self.assertIn(stable.name, summary)
        self.assertIn("3 份没删", summary)
        self.assertEqual(self.agy_log(), [])
        self.assert_no_tokens(out, err)

    def test_duplicate_targets_count_as_one_entry(self):
        for targets in (("1", "1"), ("1", self.first.name)):
            with self.subTest(targets=targets):
                path = self.backup("first.json")
                out = self.ok(self.call_in("backups", "rm", *targets, stdin="y\n"))
                self.assertEqual(len(rows(out)), 1)
                self.assertIn(prompt(1), out)
                self.assertIn("已删掉 1 份留底", out)
                self.assertFalse(path.exists())
                self.assertTrue(self.second.exists())

    def test_bad_backups_can_be_removed_by_number_name_or_all(self):
        # 每种坏法都分别试三种选法；编号从列表取，不依赖文件系统给的 mtime。
        for kind in ("too-big", "not-json", "not-login"):
            for mode in ("number", "filename", "all"):
                with self.subTest(kind=kind, mode=mode):
                    path = self.backup(f"{kind}.json", files={})
                    if kind == "too-big":
                        with path.open("r+b") as f:
                            f.truncate(8 * 1024 * 1024 + 1)
                    elif kind == "not-json":
                        path.write_bytes(b"{")
                    listed = rows(self.ok(self.call("backups", "list")))
                    if mode == "number":
                        number, = [line.split()[0] for line in listed if line.endswith(path.name)]
                        args = (number,)
                    elif mode == "filename":
                        args = ("-y", path.name)
                    else:
                        args = ("-y", "--all")
                    rc, out, err = self.call_in("backups", "rm", *args, stdin="y\n")
                    self.assertEqual(rc, 0, err)
                    expected_count = len(listed) if mode == "all" else 1
                    self.assertIn(f"已删掉 {expected_count} 份留底", out)
                    self.assertIn(path.name, out.splitlines()[-1])
                    self.assertFalse(path.exists())
                    if mode == "all":
                        self.assertEqual(self.names("replaced-"), [])
                        self.assertNotIn("？[y/N]", out)
                    self.assert_no_tokens(out, err)
        self.assertEqual(self.agy_log(), [])

    def test_removing_a_symlink_unlinks_only_the_link(self):
        outside = Path(self.home, "elsewhere.json")
        outside.write_bytes(b"do not remove")
        link = Path(self.data_dir, "replaced-link.json")
        link.symlink_to(outside)
        line, = [r for r in rows(self.ok(self.call("backups"))) if r.endswith(link.name)]
        self.assertIn("读不出：不是普通文件", line)
        out = self.ok(self.call("backups", "rm", "-y", link.name))
        self.assertIn("已删掉 1 份留底", out)
        self.assertIn(link.name, out.splitlines()[-1])
        self.assertFalse(os.path.lexists(link))
        self.assertEqual(outside.read_bytes(), b"do not remove")
        self.assertEqual(self.agy_log(), [])

    def test_replaced_directory_is_not_recursively_removed(self):
        directory = Path(self.data_dir, "replaced-directory")
        directory.mkdir()
        child = directory / "child"
        child.write_bytes(b"keep me")
        rc, out, err = self.call("backups", "rm", "--all", "-y")
        self.assertEqual(rc, 1)
        self.assertIn("没删成", err)
        self.assertIn(directory.name, err)
        self.assertEqual(child.read_bytes(), b"keep me")
        self.assertFalse(self.first.exists())
        self.assertFalse(self.second.exists())
        self.assertIn("已删掉 2 份留底", err)
        self.assertIn("1 份没删", out + err)
        self.assert_no_tokens(out, err)

    def test_bad_targets_abort_the_entire_removal(self):
        outside = Path(self.home, self.second.name)
        outside.write_bytes(self.second.read_bytes())
        before = self.data_snapshot(), self.live_snapshot()
        outside_before = outside.read_bytes()
        for target, message in (("0", "没有第"), ("3", "没有第"), (LONG_NUMBER, "没有第"),
                                ("replaced-missing.json", "没有叫"), (str(outside), "不在数据目录")):
            with self.subTest(target=target[:40]):
                result = self.call_in("backups", "rm", self.first.name, target, stdin="y\n")
                self.assert_refused(result, message)
                self.assertNotIn("意外错误", result[2])
                self.assertNotIn("？[y/N]", result[1])
                self.assert_untouched(before)
                self.assertEqual(outside.read_bytes(), outside_before)

    def test_removal_uses_exact_whitespace_in_the_filename(self):
        plain = self.backup(" spaced.json")
        spaced = self.backup(" spaced.json ")
        before = plain.read_bytes()
        rc, out, err = self.call("backups", "rm", "-y", spaced.name)
        self.assertEqual(rc, 0, err)
        self.assertIn(spaced.name, after_removal(out, 1))
        self.assertFalse(spaced.exists())
        self.assertEqual(plain.read_bytes(), before)
        self.assertEqual(self.agy_log(), [])

    def test_success_summary_lists_the_complete_filename(self):
        path = self.backup("long-" + "b" * 130 + ".json")
        out = self.ok(self.call("backups", "rm", "-y", path.name))
        self.assertFalse(path.exists())
        self.assertIn(path.name, out.splitlines()[-1])


class BackupRmErrorsTest(BackupCase):
    def setUp(self):
        super().setUp()
        self.pool_fixture({"email": B, "files": login(B)})
        self.live_fixture()
        # 先建好管理文件，后面可以逐项比对数据目录，只允许删掉选中的普通留底。
        with S.pool_lock():
            pass

    def check_partial_removal(self, bad, first, last, failed_message, *, extra_message=None):
        data, entries = self.data_snapshot()
        live = self.live_snapshot()
        rc, out, err = self.call("backups", "rm", "-y", "--all")
        self.assertEqual(rc, 1, err)
        failure, = [line for line in err.splitlines() if bad.name in line]
        self.assertIn(failed_message, failure)
        if extra_message:
            self.assertIn(extra_message, failure)
            self.assertNotIn("不在了", failure)
            self.assertNotIn("没有叫", failure)
        summary = after_removal(err, 2)
        self.assertIn(first.name, summary)
        self.assertIn(last.name, summary)
        self.assertNotIn(bad.name, summary)
        for path in (first, last):
            del data[path.name]
            entries.remove(path.name)
        self.assertEqual(self.data_snapshot(), (data, entries))
        self.assertEqual(self.live_snapshot(), live)
        self.assertEqual(self.agy_log(), [])
        self.assert_no_tokens(out, err)

    def test_partial_cleanup_reports_deleted_names_on_stderr_with_a_nonempty_directory(self):
        first, last = self.backup("a"), self.backup("c")
        directory = Path(self.data_dir, "replaced-b")
        directory.mkdir()
        child = directory / "child"
        child.write_bytes(b"keep me")
        self.check_partial_removal(directory, first, last, "没删成")
        self.assertTrue(directory.is_dir())
        self.assertEqual(child.read_bytes(), b"keep me")

    def test_partial_cleanup_reports_deleted_names_on_stderr_with_permission_denied(self):
        first, bad, last = (self.backup(name) for name in ("a", "b", "c"))
        real_unlink = S.os.unlink

        def unlink(path, *args, **kwargs):
            if os.fspath(path) == str(bad):
                raise PermissionError(errno.EACCES, "模拟权限不足", path)
            return real_unlink(path, *args, **kwargs)

        with mock.patch.object(S.os, "unlink", side_effect=unlink):
            self.check_partial_removal(bad, first, last, "没删成")

    def test_partial_cleanup_reports_an_unreadable_backup_stat_and_keeps_that_file(self):
        first, bad, last = (self.backup(name) for name in ("a", "b", "c"))
        with self.unreadable_backup_stat(bad):
            self.check_partial_removal(bad, first, last, "读不到", extra_message="没法核实")

    def test_cleanup_keeps_a_backup_unreadable_during_preview_even_if_stat_recovers(self):
        bad, other = self.backup("a"), self.backup("b")
        data, entries = self.data_snapshot()
        live = self.live_snapshot()
        failed_once = False

        def first_stat():
            nonlocal failed_once
            first = not failed_once
            failed_once = True
            return first

        # 只让预览取样失败；动手时文件信息已能正常读到。
        with self.unreadable_backup_stat(bad, when=first_stat):
            rc, out, err = self.call("backups", "rm", "-y", "--all")
        self.assertTrue(failed_once)
        self.assertEqual(rc, 1, err)
        preview, = [line for line in rows(out) if line.endswith(bad.name)]
        self.assertIn("读不出", preview)
        failure, = [line for line in err.splitlines() if bad.name in line]
        self.assertIn("读不到", failure)
        self.assertIn("没法核实", failure)
        self.assertNotIn("变了", err)
        self.assertIn(other.name, after_removal(err, 1))
        del data[other.name]
        entries.remove(other.name)
        self.assertEqual(self.data_snapshot(), (data, entries))
        self.assertEqual(self.live_snapshot(), live)
        self.assertEqual(self.agy_log(), [])
        self.assert_no_tokens(out, err)

    def test_cleanup_hides_own_filename_token_after_preview_stat_recovers(self):
        access = "opaque-own-token-value-123"
        path = self.backup(f"{access}.json", files=login(access=access))
        before = path.read_bytes()
        for mode, args, stdin in (("all", ("-y", "--all"), ""), ("filename", (path.name,), "y\n")):
            with self.subTest(mode=mode):
                samples = 0

                def first_stat():
                    nonlocal samples
                    samples += 1
                    return samples == 1

                with self.unreadable_backup_stat(path, when=first_stat):
                    rc, out, err = self.call_in("backups", "rm", *args, stdin=stdin)
                self.assertGreaterEqual(samples, 2)
                self.assertEqual(rc, 1, err)
                preview, = rows(out)
                self.assertIn("读不出", preview)
                if stdin:
                    self.assertIn(prompt(1), out)
                # 预览时还不知道令牌；重读后，标准错误里的文件名才必须遮盖它。
                failure, = [line for line in err.splitlines() if "没法核实" in line]
                self.assertIn("读不到", failure)
                self.assertIn("replaced-", failure)
                self.assertIn(".json", failure)
                self.assert_no_tokens(err, tokens=(access,))
                self.assertEqual(path.read_bytes(), before)
                self.assertEqual(self.agy_log(), [])


class BackupTargetsTest(BackupCase):
    def assert_unchanged(self, before):
        self.assertEqual((self.data_snapshot(), self.live_snapshot()), before)
        self.assertEqual(self.agy_log(), [])

    def test_missing_whitespace_name_does_not_fall_back_to_the_trimmed_name(self):
        self.seed_ab()
        plain = self.backup("x.json", files=login(C))
        spaced = self.backup("x.json ", files=login("other@x.com"))
        other = self.backup("other.json")
        # 曾经确实有这两个不同的名字；带空格的那份移走后，不能猜成另一份。
        spaced.rename(Path(self.home, "moved.json"))
        before = self.data_snapshot(), self.live_snapshot()
        for args in (("restore", spaced.name), ("rm", "-y", spaced.name),
                     ("rm", "-y", other.name, spaced.name, plain.name)):
            with self.subTest(args=args):
                self.assert_refused(self.call("backups", *args), "没有叫")
                self.assert_unchanged(before)
                self.assertTrue(plain.exists())
                self.assertFalse(spaced.exists())

    def test_whitespace_in_absolute_target_is_not_stripped(self):
        self.seed_ab()
        path = self.backup("x.json", files=login(C))
        before = self.data_snapshot(), self.live_snapshot()
        for target, message in ((str(path) + " ", "没有叫"), (" " + str(path), "不在数据目录")):
            for args in (("restore",), ("rm", "-y")):
                with self.subTest(args=args, message=message):
                    self.assert_refused(self.call("backups", *args, target), message)
                    self.assert_unchanged(before)

    def test_target_paths_must_not_traverse_missing_or_non_directory_components(self):
        self.seed_ab()
        path = self.backup("x.json", files=login(C))
        other = self.backup("other.json")
        Path(self.data_dir, "regular-file").write_bytes(b"not a directory")
        before = self.data_snapshot(), self.live_snapshot()
        for component in ("not_here", "regular-file"):
            target = os.path.join(self.data_dir, component, "..", path.name)
            for args in (("restore", target), ("rm", "-y", target), ("rm", "-y", other.name, target)):
                with self.subTest(component=component, action=args[0], targets=len(args)):
                    result = self.call("backups", *args)
                    self.assert_refused(result, "不在数据目录")
                    self.assertNotIn(target, result[1] + result[2])
                    self.assert_unchanged(before)

    def test_target_paths_are_checked_before_a_fresh_home_is_bound(self):
        for component in (".config", ".agyswap.data"):
            for action in ("rm", "restore"):
                with self.subTest(component=component, action=action):
                    # 每条命令都用从未取过锁的 HOME；只手工放两份留底。
                    with (tempfile.TemporaryDirectory(dir=self.home) as fresh,
                          mock.patch.object(self, "home", fresh), mock.patch.dict(self.env, HOME=fresh)):
                        first, second = self.backup("a"), self.backup("b")
                        before = self.data_snapshot()
                        bindings = [self.path(name) for name in (".config", ".agyswap.data")]
                        self.assertFalse(any(os.path.lexists(path) for path in bindings))
                        if component == ".config":
                            target = self.path(f".config/../.local/share/agyswap/{second.name}")
                        else:
                            target = self.path(f".agyswap.data/{second.name}")
                        args = ("rm", "-y", first.name, target) if action == "rm" else ("restore", target)
                        r = self.raw("backups", *args)
                        self.assert_refused((r.returncode, r.stdout, r.stderr), "不在数据目录")
                        self.assertNotIn(target, r.stdout + r.stderr)
                        self.assertEqual(self.data_snapshot(), before)
                        self.assertFalse(any(os.path.lexists(path) for path in bindings))
                        self.assertEqual(self.agy_log(), [])


class BackupEmptyRmTest(BackupCase):
    def test_empty_home_is_not_initialized_or_locked_by_cleanup(self):
        # 基类会准备假命令等夹具；另取一个全空的 HOME 给命令。
        with tempfile.TemporaryDirectory(dir=self.home) as fresh:
            self.setenv("HOME", fresh)
            with mock.patch.object(S, "pool_lock", wraps=S.pool_lock) as lock:
                rc, out, err = self.call("backups", "rm", "-y", "--all")
                self.assertEqual(rc, 0, err)
                self.assertIn("没有符合条件的留底，什么都没删。", out)
                self.assertEqual(os.listdir(fresh), [])
                self.assert_refused(self.call("backups", "rm", "-y", "replaced-x.json"), "没有叫")
                self.assertEqual(os.listdir(fresh), [])
            lock.assert_not_called()
        self.assertEqual(self.agy_log(), [])

    def assert_empty_cleanup_refused_without_lock(self, message):
        self.assertEqual(self.names("replaced-"), [])
        before = self.data_snapshot(), self.live_snapshot()
        for args in (("-y", "--all"), ("--older", "1")):
            with self.subTest(args=args):
                with mock.patch.object(S, "pool_lock", wraps=S.pool_lock) as lock:
                    result = self.call_in("backups", "rm", *args, stdin="y\n")
                self.assert_refused(result, message)
                lock.assert_not_called()
                self.assertNotIn(prompt(0), result[1])
                self.assertEqual((self.data_snapshot(), self.live_snapshot()), before)
                self.assertEqual(self.agy_log(), [])

    def test_empty_cleanup_refuses_a_pending_switch_without_taking_a_lock(self):
        self.pool_fixture({"email": A, "files": login(A)}, {"email": B, "files": login(B)})
        self.pending_switch()
        self.assertTrue(self.journal_exists())
        self.assert_empty_cleanup_refused_without_lock("切换没做完")

    def test_empty_cleanup_refuses_when_it_cannot_check_for_a_switch_without_taking_a_lock(self):
        self.pool_fixture({"email": A, "files": login(A)}, {"email": B, "files": login(B)})
        self.pending_switch()
        with mock.patch.object(S, "pending_journal_note", return_value=f"{S.JOURNAL_UNKNOWN}（模拟 I/O 错误）"):
            self.assert_empty_cleanup_refused_without_lock("没法确认有没有没做完的切换")


class BackupOutputTest(BackupCase):
    def test_list_hides_own_token_values_in_nested_objects_strings_and_b64(self):
        # 三个无样式的值分别来自字符串、b64 和普通嵌套对象；8 字符整也要遮。
        access, refresh, id_token = "opaque-access-token", "R8tokenX", "OpaqueIdentityToken"
        files = login(access=access, rt="unrelated-refresh-token")
        path = self.backup(f"{access}.json", files=files, why=f"原因 {refresh} {id_token}",
                           other_files={"old-token": b64(json.dumps({"refresh_token": refresh}))},
                           metadata={"history": [{"id_token": id_token}]})
        rc, out, err = self.call("backups")
        self.assertEqual(rc, 0, err)
        line, = rows(out)
        self.assertIn("原因", line)
        self.assertIn("replaced-", line)
        self.assertIn(".json", line)
        self.assert_no_tokens(out, err, tokens=(access, refresh, id_token))
        self.assertTrue(path.exists())

    def test_list_hides_own_token_values_in_json_array_strings_and_b64(self):
        tokens = ("opaque-array-token", "opaque-b64-array-token")
        history = json.dumps([{"access_token": tokens[0]}])
        old_file = b64(json.dumps([{"id_token": tokens[1]}]))
        self.backup("arrays.json", why="原因 " + " ".join(tokens),
                    metadata=history, other_files={"old-token": old_file})
        rc, out, err = self.call("backups")
        self.assertEqual(rc, 0, err)
        self.assert_no_tokens(out, err, tokens=tokens)

    def test_list_hides_own_token_values_in_deep_or_large_metadata(self):
        token = "opaque-hidden-token"
        nested = {"id_token": token}
        for _ in range(12):
            nested = {"nested": nested}
        many = [{"access_token": f"longer-opaque-test-token-{i:03d}"} for i in range(65)]
        for metadata in (nested, [*many, {"id_token": token}]):
            with self.subTest(shape=type(metadata).__name__):
                self.backup("metadata.json", why=f"原因 {token}", metadata=metadata)
                rc, out, err = self.call("backups")
                self.assertEqual(rc, 0, err)
                line, = rows(out)
                self.assertIn("原因", line)
                self.assert_no_tokens(out, err, tokens=(token,))

    def test_restore_own_token_values_are_hidden_in_preview_and_success_message(self):
        access, id_token = "opaque-email-access-token", "opaque-source-id-token"
        email = f"{access}@x.com"
        path = self.backup(f"{id_token}.json", files=login(email, access=access),
                           why=f"原因 {id_token}", metadata={"id_token": id_token})
        before = path.read_bytes()
        rc, out, err = self.call_in("backups", "restore", "1", stdin="y\n")
        self.assertEqual(rc, 0, err)
        preview, asked, success = out.partition(RESTORE_PROMPT)
        self.assertTrue(asked)
        self.assertEqual(len(rows(preview)), 1)
        self.assertIn("已加入", success)
        self.assertIn("收回", success)
        self.assert_no_tokens(preview, success, err, tokens=(access, id_token))
        self.assertEqual(self.emails(), [email])
        self.assertEqual(path.read_bytes(), before)

    def test_rm_hides_own_tokens_in_preview_and_removal_summary(self):
        access, id_token = "opaque-removal-access", "opaque-removal-id"
        path = self.backup(f"{access}.json", files=login(access=access),
                           why=f"原因 {id_token}", metadata={"id_token": id_token})
        rc, out, err = self.call_in("backups", "rm", "1", stdin="yes\n")
        self.assertEqual(rc, 0, err)
        self.assertIn(prompt(1), out)
        self.assertIn("replaced-", after_removal(out, 1))
        self.assertFalse(path.exists())
        self.assert_no_tokens(out, err, tokens=(access, id_token))
        self.assertEqual(self.agy_log(), [])

    def test_bad_pool_record_diagnostics_do_not_echo_the_account_email(self):
        access = "opaque-own-token-value-123"
        emails = {"token": f"{access}@x.com", **LONG_EMAILS}
        live = self.live_fixture()
        for kind, email in emails.items():
            files = login(email, access=access)
            bad_fields = {"files-not-object": {"files": [LEGACY]},
                          "files-invalid-content": {"files": {LEGACY: 42}},
                          "other-files-not-object": {"other_files": ["旧文件"]}}
            for bad_field, overrides in bad_fields.items():
                self.pool_fixture({"email": email, "files": files, **overrides})
                pool_before = self.file_bytes(self.pool_path)
                # 清理仍能继续；每种回答都从同一份留底开始。
                for action in ("list", "restore", "rm-no", "rm-yes", "rm-force"):
                    with self.subTest(email_kind=kind, bad_field=bad_field, action=action):
                        path = self.backup("chosen.json", files=files)
                        before = path.read_bytes()
                        args, stdin = {
                            "list": ((), ""),
                            "restore": (("restore", "1"), "y\n"),
                            "rm-no": (("rm", path.name), "n\n"),
                            "rm-yes": (("rm", path.name), "y\n"),
                            "rm-force": (("rm", "-y", path.name), ""),
                        }[action]
                        rc, out, err = self.call_in("backups", *args, stdin=stdin)
                        self.assert_no_tokens(out, err, tokens=(access,))
                        self.assertNotIn(email, out + err)
                        row, = rows(out)
                        self.assertTrue(row.endswith(path.name))
                        self.assertIn("账号池读不出，没法比", row)
                        if kind != "token":
                            self.assertIn(LONG_EMAIL_LABEL, row)
                            # 只查完整邮箱会漏掉被诊断长度上限截断的原文。
                            self.assertNotIn(email[:32], out + err)
                        if action == "restore":
                            self.assertNotEqual(rc, 0)
                            self.assertRegex(err, r"(?m)^(?:agyswap：)?账号池读不出")
                            self.assertIn("没收回", err)
                            self.assertNotIn("收回这一份？", out + err)
                        else:
                            self.assertRegex(out, r"(?m)^账号池读不出")
                            if action == "rm-no":
                                self.assertNotEqual(rc, 0)
                                self.assertIn("没删", err)
                            else:
                                self.assertEqual(rc, 0, err)
                        if action in ("rm-no", "rm-yes"):
                            self.assertIn(prompt(1), out)
                        if action in ("rm-yes", "rm-force"):
                            self.assertFalse(path.exists())
                        else:
                            self.assertEqual(path.read_bytes(), before)
                        self.assertEqual(self.file_bytes(self.pool_path), pool_before)
                        self.assertEqual(self.live_snapshot(), live)
                        self.assertEqual(self.agy_log(), [])

    def restore_with_import_notice(self, path, *notices, error=None):
        real_import = S._import_login

        def import_with_notice(sample):
            # 模拟验证入池自己打印的通知，不走 fake agy 的诊断通道。
            for notice in notices:
                print(notice)
            if error is not None:
                raise error
            return real_import(sample)

        with mock.patch.object(S, "_import_login", side_effect=import_with_notice):
            return self.call("backups", "restore", path.name)

    def test_restore_hides_unrecognizable_own_token_in_import_notice(self):
        access = "opaque-own-token-value-123"
        path = self.backup("chosen.json", files=login(access=access))
        rc, out, err = self.restore_with_import_notice(path, f"验证入池通知：凭证 {access} 已处理")
        self.assert_no_tokens(out, err, tokens=(access,))
        self.assertEqual(rc, 0, err)
        notice, = [line for line in out.splitlines() if line.startswith("验证入池通知：凭证 ")]
        self.assertTrue(notice.endswith("已处理"))
        self.assertIn(f"从留底 {path.name} 收回", out)
        self.assertEqual(self.emails(), [A])

    def test_restore_only_replaces_the_restored_overlong_email_in_import_notices(self):
        for kind, email in LONG_EMAILS.items():
            with self.subTest(email_kind=kind):
                other = LONG_EMAILS["width" if kind == "characters" else "characters"]
                self.pool_fixture()
                path = self.backup("chosen.json", files=login(email))
                rc, out, err = self.restore_with_import_notice(path, f"切换通知：从 {email} 切到 {other} 的切换已撤回")
                self.assertEqual(rc, 0, err)
                self.assertIn(f"切换通知：从 {LONG_EMAIL_LABEL} 切到 {other} 的切换已撤回", out.splitlines())
                self.assertNotIn(email, out + err)
                self.assertEqual(self.emails(), [email])

    def test_restore_keeps_normal_emails_in_import_notices_even_next_to_chinese(self):
        email, other = "maya29.lee@x.com", "eyJdemo.part.tail@y.com"
        path = self.backup("chosen.json", files=login(email))
        notices = (f"切换通知：目标邮箱 {other} 已撤回", f"从{email}切到{other}的切换已撤回")
        rc, out, err = self.restore_with_import_notice(path, *notices)
        self.assertEqual(rc, 0, err)
        for notice in notices:
            self.assertIn(notice, out.splitlines())
        self.assertEqual(self.emails(), [email])

    def raw_restore_with_import_message(self, path, message, *, fail=False):
        # 在子进程里注入验证入池的消息，超时就终止，不让长文本回归拖住整套测试。
        script = """
import sys
from unittest import mock
import agyswap as S

message = sys.stdin.read()
real_import = S._import_login

def import_with_message(sample):
    if sys.argv[2] == "error":
        raise S.SwapError(message)
    print(message)
    return real_import(sample)

with mock.patch.object(S, "_import_login", side_effect=import_with_message):
    sys.exit(S.main(["backups", "restore", sys.argv[1]]))
"""
        return subprocess.run([sys.executable, "-B", "-c", script, path.name, "error" if fail else "notice"],
                              cwd=Path(AGYSWAP).parent, env=self.env, input=message,
                              capture_output=True, text=True, timeout=10)

    def test_restore_import_notice_with_a_very_long_foreign_email_finishes_within_ten_seconds(self):
        path = self.backup("chosen.json")
        email = "a" * 40_000 + "@中文.测试"
        notice = f"切换通知：目标邮箱 {email} 已撤回"
        r = self.raw_restore_with_import_message(path, notice)
        self.assertEqual(r.returncode, 0, r.stderr)
        self.assertTrue(notice in r.stdout.splitlines(), "转来的长通知不完整")
        self.assertEqual(self.emails(), [A])

    def test_restore_import_error_with_a_very_long_foreign_email_finishes_within_ten_seconds(self):
        path = self.backup("chosen.json")
        email = "a" * 40_000 + "@中文.测试"
        message = f"验证入池失败：目标邮箱 {email} 没收回"
        r = self.raw_restore_with_import_message(path, message, fail=True)
        self.assertEqual(r.returncode, 1)
        self.assertTrue(message in r.stderr, "转来的长报错不完整")

    def test_restore_flushes_the_import_notice_once_on_return_error_or_interrupt(self):
        notice = "切换通知：待处理的切换已撤回。"
        path = self.backup("chosen.json")
        for error, expected_rc in ((None, 0), (S.SwapError("模拟验证失败"), 1), (KeyboardInterrupt(), 130)):
            with self.subTest(outcome=type(error).__name__ if error is not None else "return"):
                self.pool_fixture()
                rc, out, err = self.restore_with_import_notice(path, notice, error=error)
                self.assertEqual(rc, expected_rc, err)
                self.assertEqual(out.splitlines().count(notice), 1, out)
                self.assertNotIn(notice, err)
                if isinstance(error, S.SwapError):
                    self.assertIn("模拟验证失败", err)

    def test_restore_finishes_flushing_the_import_notice_even_on_sigint(self):
        notice = "切换通知：待处理的切换已撤回。"
        path = self.backup("chosen.json")
        out, err = io.StringIO(), io.StringIO()
        real_import, write = S._import_login, out.write
        interrupted = False

        def import_with_notice(sample):
            print(notice)
            return real_import(sample)

        def write_and_interrupt(text):
            nonlocal interrupted
            if text.startswith("切换通知：") and not interrupted:
                # 在真正写入通知前送出信号，不留给受测命令靠碰时机通过的机会。
                interrupted = True
                signal.raise_signal(signal.SIGINT)
            return write(text)

        handler = signal.signal(signal.SIGINT, signal.default_int_handler)
        try:
            with (contextlib.redirect_stdout(out), contextlib.redirect_stderr(err),
                  mock.patch.object(out, "write", side_effect=write_and_interrupt),
                  mock.patch.object(S, "_import_login", side_effect=import_with_notice)):
                try:
                    rc = S.main(["backups", "restore", path.name])
                except KeyboardInterrupt:
                    rc = 130
        finally:
            signal.signal(signal.SIGINT, handler)
        self.assertTrue(interrupted)
        self.assertEqual(rc, 130, err.getvalue())
        actual = out.getvalue()
        self.assertIn(notice + "\n", actual)
        self.assertEqual(actual.count(notice), 1, actual)
        self.assertNotIn(notice, err.getvalue())

    def test_restore_own_token_in_email_is_hidden_in_command_generated_failure(self):
        access = "opaque-email-access-token"
        emails = {"token": f"{access}@x.com", **LONG_EMAILS,
                  "long-with-token": access + LONG_EMAILS["characters"]}
        live = self.live_fixture()
        real_run = S._run_agy
        for case, email in emails.items():
            with self.subTest(case=case):
                path = self.backup("chosen.json", files=login(email, access=access))
                saved = path.read_bytes()
                self.pool_fixture()
                concurrent = []

                def run_and_add_to_pool(args, *rest, **kwargs):
                    result = real_run(args, *rest, **kwargs)
                    if args == ["usage", "--json"]:
                        # 验证期间另一个命令存入同一邮箱，触发 agyswap 自己的报错，而非 agy 的诊断。
                        self.pool_fixture({"email": email, "files": login(email, rt=REFRESH + "-concurrent")})
                        concurrent.append(self.file_bytes(self.pool_path))
                    return result

                with mock.patch.object(S, "_run_agy", side_effect=run_and_add_to_pool):
                    rc, out, err = self.call("backups", "restore", path.name)
                expected, = concurrent
                self.assertNotEqual(rc, 0)
                self.assertIn("没覆盖", err)
                self.assert_no_tokens(out, err, tokens=(access,))
                if case != "token":
                    self.assertIn(LONG_EMAIL_LABEL, err)
                self.assertEqual(self.file_bytes(self.pool_path), expected)
                self.assertEqual(path.read_bytes(), saved)
                self.assertEqual(self.live_snapshot(), live)

    def test_restore_switch_hint_does_not_expose_the_backups_token_in_the_live_email(self):
        access = "opaque-email-access-token"
        self.set_live(cred(f"{access}@x.com"))
        path = self.backup("chosen.json", files=login(access=access))
        rc, out, err = self.call("backups", "restore", path.name)
        self.assertEqual(rc, 0, err)
        self.assertIn("要换过去运行 `agyswap use 1`", out)
        self.assert_no_tokens(out, err, tokens=(access,))

    def test_restore_switch_hint_uses_placeholder_for_an_overlong_live_email(self):
        email = LONG_EMAILS["characters"]
        self.assertGreater(len(email), 254)
        self.set_live(cred(email))
        live = self.live_snapshot()
        path = self.backup("chosen.json", files=login(A))
        rc, out, err = self.call("backups", "restore", path.name)
        self.assertEqual(rc, 0, err)
        hint, = [line for line in out.splitlines() if line.startswith("agy 现在登录的是 ")]
        self.assertIn(f"agy 现在登录的是 {LONG_EMAIL_LABEL}", hint)
        self.assertIn("要换过去运行 `agyswap use 1`", hint)
        self.assertNotIn(email, out + err)
        self.assertEqual(self.live_snapshot(), live)
        self.assertEqual(self.emails(), [A])
        self.assert_no_tokens(out, err)

    def test_restore_does_not_echo_recognizable_tokens_from_agy_diagnostics(self):
        # agy 自己打印的诊断按全工具通用的规则处理（认得出的令牌样式遮掉），和 `add --from` 一样。
        access, refresh = ACCESS, REFRESH
        path = self.backup("diagnostic.json", files=login(access=access, rt=refresh))
        for step in ("status_stderr", "usage_stdout", "usage_stderr"):
            with self.subTest(step=step):
                self.reset_calls()
                self.set_behavior({step: f"测试诊断：{access} {refresh}"})
                before = path.read_bytes()
                rc, out, err = self.call("backups", "restore", path.name)
                self.assertNotEqual(rc, 0)
                expected = [["login", "--status"]]
                if step != "status_stderr":
                    expected.append(["usage", "--json"])
                self.assertEqual(self.agy_args(), expected)
                self.assertFalse(os.path.exists(self.pool_path))
                self.assertEqual(path.read_bytes(), before)
                self.assert_no_tokens(out, err, tokens=(access, refresh))

    def test_token_values_are_not_echoed_in_outside_path_errors(self):
        path = self.backup(f"{ACCESS}.json", files=login())
        outside = Path(self.home, path.name)
        outside.write_bytes(path.read_bytes())
        for args in (("restore",), ("rm", "-y")):
            with self.subTest(args=args):
                rc, out, err = self.call("backups", *args, str(outside))
                self.assertNotEqual(rc, 0)
                self.assertIn("不在数据目录", err)
                self.assert_no_tokens(out, err)
                self.assertTrue(outside.exists())
                self.assertTrue(path.exists())
