"""tools/set_version.py：统一改版本号的脚本。每条用例在临时目录里搭一个最小的工程副本来跑。"""
import importlib.util
import os
import shutil
import signal
import stat
import subprocess
import sys
import tempfile
import unittest
from unittest import mock

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
SCRIPT = os.path.join(ROOT, "tools", "set_version.py")
LANGS = ("zh-CN", "zh-TW", "en", "ja", "ko")
READMES = ("README.md",) + tuple(f"docs/{lang}/README.md" for lang in LANGS)
TARGETS = ("agyswap.py",) + READMES
BADGE = '<img src="https://img.shields.io/badge/version-v{v}-success?style=flat-square" alt="Version">'

_spec = importlib.util.spec_from_file_location("set_version_under_test", SCRIPT)
SV = importlib.util.module_from_spec(_spec)
_spec.loader.exec_module(SV)


class SetVersionTest(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.d = os.path.join(self.tmp.name, "proj")
        os.makedirs(os.path.join(self.d, "tools"))
        shutil.copy2(SCRIPT, os.path.join(self.d, "tools", "set_version.py"))
        self.write("agyswap.py", '#!/usr/bin/env python3\nVERSION = "1.2.3"\nprint(VERSION)\n')
        os.chmod(os.path.join(self.d, "agyswap.py"), 0o755)
        for rel in READMES:
            self.write(rel, "# 标题\r\n\n" + BADGE.format(v="1.2.3") + "\n\n正文里提到 1.2.3 起的一个功能。\n")
        self.write("CHANGELOG.md", "## [1.2.3]\n")
        self.write("tests/fixtures/old.py", 'VERSION = "1.2.3"\n')

    def write(self, rel, text):
        p = os.path.join(self.d, rel)
        os.makedirs(os.path.dirname(p), exist_ok=True)
        with open(p, "w", encoding="utf-8", newline="") as f:
            f.write(text)

    def read(self, rel):
        with open(os.path.join(self.d, rel), "rb") as f:
            return f.read().decode("utf-8")

    def snapshot(self):
        """七个目标的原始字节和权限，外加整个工程里有哪些文件（多出临时文件也看得出来）。"""
        out = {}
        for rel in TARGETS:
            p = os.path.join(self.d, rel)
            try:
                with open(p, "rb") as f:
                    out[rel] = (f.read(), stat.S_IMODE(os.lstat(p).st_mode), os.path.islink(p))
            except OSError as e:
                out[rel] = type(e).__name__
        names = []
        for dp, dns, fns in os.walk(self.d, onerror=lambda e: names.append(f"!{e.filename}")):
            names += [os.path.relpath(os.path.join(dp, n), self.d) for n in fns]
        out["*files*"] = sorted(names)
        return out

    def run_script(self, *args, cwd="/", env=None):
        return subprocess.run([sys.executable, os.path.join(self.d, "tools", "set_version.py"), *args],
                              cwd=cwd, env=env, capture_output=True, text=True, timeout=60)

    # ---- 正常路径
    def test_changes_version_line_and_every_badge_and_lists_leftovers(self):
        r = self.run_script("2.0.0")
        self.assertEqual(r.returncode, 0, r.stderr)
        self.assertEqual(self.read("agyswap.py"), '#!/usr/bin/env python3\nVERSION = "2.0.0"\nprint(VERSION)\n')
        for rel in READMES:
            self.assertEqual(self.read(rel), "# 标题\r\n\n" + BADGE.format(v="2.0.0") + "\n\n正文里提到 1.2.3 起的一个功能。\n",
                             "只换徽章里的版本号，别的字节（包括换行符、讲历史的旧版本号）原样")
        self.assertEqual(stat.S_IMODE(os.stat(os.path.join(self.d, "agyswap.py")).st_mode), 0o755, "权限要保留")
        listed = [ln.split(":", 1)[0] for ln in r.stdout.splitlines() if ln.startswith("./")]
        self.assertEqual(sorted(set(listed)), sorted("./" + rel for rel in READMES), "更新日志和测试素材不在清单里")
        self.assertEqual(r.stderr, "")

    def test_round_trip_restores_every_byte_and_mode(self):
        before = self.snapshot()
        self.assertEqual(self.run_script("9.8.7").returncode, 0)
        self.assertNotEqual(self.snapshot(), before)
        r = self.run_script("1.2.3")
        self.assertEqual(r.returncode, 0, r.stderr)
        self.assertEqual(self.snapshot(), before)

    def test_works_from_any_directory_and_ignores_cdpath(self):
        other = os.path.join(self.tmp.name, "other")
        shutil.copytree(self.d, other)
        r = self.run_script("2.0.0", cwd=self.d, env=dict(os.environ, CDPATH=other))
        self.assertEqual(r.returncode, 0, r.stderr)
        self.assertIn('VERSION = "2.0.0"', self.read("agyswap.py"))
        with open(os.path.join(other, "agyswap.py"), encoding="utf-8") as f:
            self.assertIn('VERSION = "1.2.3"', f.read(), "不能改到别的工程去")

    # ---- 核对不过：什么都不改
    def assert_refused(self, *args, code=1, needle="什么都没改"):
        before = self.snapshot()
        r = self.run_script(*(args or ("2.0.0",)))
        self.assertEqual(r.returncode, code, r.stdout + r.stderr)
        self.assertIn(needle, r.stderr)
        self.assertEqual(self.snapshot(), before)
        return r

    def test_bad_arguments_change_nothing(self):
        for args in ((), ("1.2",), ("v2.0.0",), ("2.0.0", "--dry-run"), ("2.0.0", "3.0.0"), ("2x0y0",)):
            with self.subTest(args=args):
                before = self.snapshot()
                r = self.run_script(*args)
                self.assertEqual(r.returncode, 2)
                self.assertIn("用法", r.stderr)
                self.assertEqual(self.snapshot(), before)

    def test_refuses_when_a_readme_has_no_badge_or_two_badges(self):
        for text in ("# 没有徽章\n", BADGE.format(v="1.2.3") + " " + BADGE.format(v="1.2.3") + "\n"):
            with self.subTest(text=text[:20]):
                self.write("docs/ja/README.md", text)
                self.assertIn("docs/ja/README.md", self.assert_refused().stderr)

    def test_refuses_when_a_badge_disagrees_with_the_program(self):
        self.write("docs/en/README.md", BADGE.format(v="1.2.2") + "\n")
        self.assertIn("对不上", self.assert_refused().stderr)

    def test_refuses_when_version_line_is_missing_or_duplicated(self):
        for text in ('print("没有版本行")\n', 'VERSION = "1.2.3"\nVERSION = "1.2.3"\n'):
            with self.subTest(text=text[:20]):
                self.write("agyswap.py", text)
                self.assertIn("VERSION", self.assert_refused().stderr)

    def test_a_missing_language_readme_changes_nothing(self):
        os.unlink(os.path.join(self.d, "docs", "zh-CN", "README.md"))
        self.assertIn("docs/zh-CN/README.md", self.assert_refused().stderr)

    def test_symlinked_file_or_aliased_directory_is_refused(self):
        real = os.path.join(self.d, "docs", "ko", "README.md")
        os.rename(real, real + ".real")
        os.symlink("README.md.real", real)
        self.assertIn("docs/ko/README.md", self.assert_refused().stderr)
        os.unlink(real)
        os.rename(real + ".real", real)
        shutil.rmtree(os.path.join(self.d, "docs", "en"))
        os.symlink("zh-CN", os.path.join(self.d, "docs", "en"))
        self.assertIn("docs/en/README.md", self.assert_refused().stderr)

    @unittest.skipIf(os.geteuid() == 0, "root 不受目录权限限制")
    def test_a_language_directory_that_cannot_be_entered_changes_nothing(self):
        sub = os.path.join(self.d, "docs", "ko")
        os.chmod(sub, 0o000)
        try:
            r = self.run_script("2.0.0")
        finally:
            os.chmod(sub, 0o755)
        self.assertEqual(r.returncode, 1)
        self.assertIn("什么都没改", r.stderr)
        for rel in TARGETS:
            self.assertIn("1.2.3", self.read(rel), rel)
        self.assertNotIn("2.0.0", "".join(self.read(rel) for rel in TARGETS))

    # ---- 动手之后出错或被打断：换回原样
    @unittest.skipIf(os.geteuid() == 0, "root 不受目录权限限制")
    def test_unwritable_directory_rolls_back_everything(self):
        sub = os.path.join(self.d, "docs", "ja")
        os.chmod(sub, 0o555)
        self.addCleanup(os.chmod, sub, 0o755)
        before = self.snapshot()
        r = self.run_script("2.0.0")
        self.assertEqual(r.returncode, 1)
        self.assertIn("换回原样", r.stderr)
        self.assertEqual(self.snapshot(), before, "有一个文件换不了时，已经换掉的也要换回去，不留临时文件")

    def test_failure_at_every_replace_step_rolls_back_every_byte(self):
        real_replace = os.replace
        for fail_at in range(1, len(TARGETS) + 1):
            with self.subTest(fail_at=fail_at):
                before = self.snapshot()
                calls = []

                def flaky(src, dst, _n=fail_at):
                    calls.append(dst)
                    if len(calls) == _n:
                        raise OSError(28, "No space left on device")
                    return real_replace(src, dst)

                with mock.patch.object(SV.os, "replace", flaky), mock.patch("sys.stderr"), mock.patch("sys.stdout"):
                    self.assertEqual(SV.main(["2.0.0"], root=self.d), 1)
                self.assertEqual(self.snapshot(), before)

    def test_interrupt_right_after_a_replace_still_rolls_that_file_back(self):
        """信号正好落在「文件已经换上去、还没来得及记下」的那一刻：也要换回去。"""
        real_replace = os.replace
        for hit_at in (1, 4, len(TARGETS)):
            with self.subTest(hit_at=hit_at):
                before = self.snapshot()
                calls = []

                def then_interrupt(src, dst, _n=hit_at):
                    real_replace(src, dst)
                    calls.append(dst)
                    if len(calls) == _n:
                        raise KeyboardInterrupt

                with mock.patch.object(SV.os, "replace", then_interrupt), mock.patch("sys.stderr"), mock.patch("sys.stdout"):
                    self.assertEqual(SV.main(["2.0.0"], root=self.d), 130)
                self.assertEqual(self.snapshot(), before)

    def test_real_sigterm_in_the_middle_rolls_back(self):
        """真起一个进程，在换第 3 个文件时给自己发 SIGTERM。"""
        before = self.snapshot()
        code = (
            "import importlib.util, os, signal, sys\n"
            f"spec = importlib.util.spec_from_file_location('sv', {os.path.join(self.d, 'tools', 'set_version.py')!r})\n"
            "sv = importlib.util.module_from_spec(spec); spec.loader.exec_module(sv)\n"
            "real, n = os.replace, [0]\n"
            "def replace(src, dst):\n"
            "    real(src, dst); n[0] += 1\n"
            "    if n[0] == 3: os.kill(os.getpid(), signal.SIGTERM)\n"
            "sv.os.replace = replace\n"
            "sys.exit(sv.main(['2.0.0']))\n"
        )
        r = subprocess.run([sys.executable, "-B", "-c", code], cwd="/", capture_output=True, text=True, timeout=60)
        self.assertEqual(r.returncode, 130, r.stdout + r.stderr)
        self.assertIn("换回原样", r.stderr)
        self.assertEqual(self.snapshot(), before)

    def test_staged_content_differs_only_in_the_version_token(self):
        old, files = SV.plan(self.d, "10.20.30")
        self.assertEqual(old, "1.2.3")
        self.assertEqual(list(files), list(TARGETS))
        for rel, (raw, new) in files.items():
            self.assertEqual(len(new), len(raw) + 3, rel)
            self.assertEqual(new.count(b"10.20.30"), 1, rel)
            self.assertEqual(new.replace(b"10.20.30", b"1.2.3", 1), raw, rel)


if __name__ == "__main__":
    unittest.main()
