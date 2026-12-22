"""tests/crashkit.py 的单元测试。

所有测试均在临时目录中构造极简假模块，不触碰真实 agyswap 或用户主目录。
"""
import json
import os
from pathlib import Path
import subprocess
import sys
import tempfile
import textwrap
import unittest
from unittest import mock

HERE = os.path.dirname(os.path.abspath(__file__))
if HERE not in sys.path:
    sys.path.insert(0, HERE)

import crashkit
from crashkit import run_and_exit_at


FAKE_MODULE_SRC = textwrap.dedent(
    """\
    import atexit
    from dataclasses import dataclass
    import json
    import os
    from pathlib import Path
    import sys

    NOT_A_FUNC = 12345


    @dataclass
    class Record:
        label: str


    def write_file(path, content, *, tag=""):
        p = Path(os.fspath(path))
        p.write_text(f"{content}:{tag}", encoding="utf-8")
        return str(p)


    def may_fail(flag_file, should_fail=False):
        if should_fail:
            raise RuntimeError("boom-inside-func")
        Path(flag_file).write_text("ok", encoding="utf-8")
        return "ok"


    def _write_marker(path, text):
        Path(path).write_text(text, encoding="utf-8")


    def main(argv=None):
        argv = list(argv or [])
        assert sys.modules.get(__name__) is not None, "module missing from sys.modules"
        _ = Record("check-dataclass")

        mode = argv[0]
        workdir = Path(argv[1])
        finally_marker = workdir / "finally.marker"
        atexit_marker = workdir / "atexit.marker"
        atexit.register(_write_marker, str(atexit_marker), "atexit-ran")

        try:
            if mode == "single":
                print("before-write")
                print("stderr-note", file=sys.stderr)
                write_file(workdir / "one.txt", "v1")
                print("after-write")
                return 0

            if mode == "multi":
                write_file(str(workdir / "step1.txt"), "1")
                write_file(str(workdir / "step2.txt"), "2")
                write_file(str(workdir / "step3.txt"), "3")
                return 0

            if mode == "match":
                # 第 1 次：字符串不匹配，关键字参数包含 target（不应计入）
                write_file(str(workdir / "plain1.txt"), "p1", tag="target")
                # 第 2 次：非字符串位置参数（通过包装传入不匹配）+ 含 PathLike 匹配
                write_file(workdir / "target-first.txt", "t1")
                # 第 3 次：字符串不匹配
                write_file(str(workdir / "plain2.txt"), "p2")
                # 第 4 次：字符串匹配
                write_file(str(workdir / "target-second.txt"), "t2")
                # 第 5 次：后续步骤
                write_file(str(workdir / "after-all.txt"), "end")
                return 0

            if mode == "non_str_args":
                write_file(workdir / "real-target.txt", 999)
                return 0

            if mode == "return_code":
                return int(argv[2])

            if mode == "return_none":
                return None

            if mode == "system_exit":
                raise SystemExit(int(argv[2]))

            if mode == "system_exit_str":
                raise SystemExit("fatal-exit-message")

            if mode == "bytes_pathlike":
                class BytesPath:
                    def __fspath__(self):
                        return b"target-bytes"

                write_file(str(workdir / "after-bytes.txt"), BytesPath())
                return 0

            if mode == "sleep_slow":
                import time
                time.sleep(5)
                return 0

            if mode == "after_raises_caught":
                try:
                    may_fail(workdir / "f1.txt", should_fail=True)
                except RuntimeError:
                    print("caught-boom")
                may_fail(workdir / "f2.txt", should_fail=False)
                return 0

            if mode == "after_raises_uncaught":
                may_fail(workdir / "f1.txt", should_fail=True)
                return 0

            if mode == "io_env":
                data = sys.stdin.read()
                payload = {
                    "stdin": data,
                    "env": dict(os.environ),
                    "argv": argv,
                }
                print(json.dumps(payload))
                return 0

            return 2
        finally:
            finally_marker.write_text("finally-ran", encoding="utf-8")
    """
)


class CrashkitTest(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.root = Path(self.tmp.name)
        self.mod_path = self.root / "fake_target.py"
        self.mod_path.write_text(FAKE_MODULE_SRC, encoding="utf-8")
        self.workdir = self.root / "work"
        self.workdir.mkdir()
        self.base_env = {
            "PATH": os.environ.get("PATH", "/usr/bin:/bin"),
            "HOME": str(self.root),
        }

    def test_before_skips_call_and_finally_and_atexit(self):
        res = run_and_exit_at(
            argv=["single", str(self.workdir)],
            env=self.base_env,
            func="write_file",
            nth=1,
            when="before",
            exit_code=77,
            agyswap_path=self.mod_path,
        )
        self.assertIsInstance(res, subprocess.CompletedProcess)
        self.assertEqual(res.returncode, 77)
        self.assertIsInstance(res.stdout, str)
        self.assertIsInstance(res.stderr, str)
        self.assertIn("before-write", res.stdout)
        self.assertNotIn("after-write", res.stdout)
        self.assertIn("stderr-note", res.stderr)
        self.assertFalse((self.workdir / "one.txt").exists())
        self.assertFalse((self.workdir / "finally.marker").exists())
        self.assertFalse((self.workdir / "atexit.marker").exists())

    def test_after_writes_file_but_skips_finally_and_atexit(self):
        res = run_and_exit_at(
            argv=["single", str(self.workdir)],
            env=self.base_env,
            func="write_file",
            nth=1,
            when="after",
            exit_code=42,
            agyswap_path=self.mod_path,
        )
        self.assertEqual(res.returncode, 42)
        self.assertEqual((self.workdir / "one.txt").read_text(encoding="utf-8"), "v1:")
        self.assertIn("before-write", res.stdout)
        self.assertNotIn("after-write", res.stdout)
        self.assertFalse((self.workdir / "finally.marker").exists())
        self.assertFalse((self.workdir / "atexit.marker").exists())

    def test_nth_before_and_after_distinguish_calls(self):
        res_before = run_and_exit_at(
            argv=["multi", str(self.workdir)],
            env=self.base_env,
            func="write_file",
            nth=2,
            when="before",
            exit_code=77,
            agyswap_path=self.mod_path,
        )
        self.assertEqual(res_before.returncode, 77)
        self.assertTrue((self.workdir / "step1.txt").exists())
        self.assertFalse((self.workdir / "step2.txt").exists())
        self.assertFalse((self.workdir / "step3.txt").exists())
        self.assertFalse((self.workdir / "finally.marker").exists())

        work2 = self.root / "work2"
        work2.mkdir()
        res_after = run_and_exit_at(
            argv=["multi", str(work2)],
            env=self.base_env,
            func="write_file",
            nth=2,
            when="after",
            exit_code=78,
            agyswap_path=self.mod_path,
        )
        self.assertEqual(res_after.returncode, 78)
        self.assertTrue((work2 / "step1.txt").exists())
        self.assertTrue((work2 / "step2.txt").exists())
        self.assertFalse((work2 / "step3.txt").exists())
        self.assertFalse((work2 / "finally.marker").exists())

    def test_match_filters_positional_str_and_pathlike_only(self):
        # 第 1 次匹配到 target 应该是 PathLike 的 target-first.txt，而非关键字 tag="target" 的 plain1.txt
        res1 = run_and_exit_at(
            argv=["match", str(self.workdir)],
            env=self.base_env,
            func="write_file",
            nth=1,
            when="before",
            match="target",
            exit_code=77,
            agyswap_path=self.mod_path,
        )
        self.assertEqual(res1.returncode, 77)
        self.assertTrue((self.workdir / "plain1.txt").exists())
        self.assertFalse((self.workdir / "target-first.txt").exists())
        self.assertFalse((self.workdir / "finally.marker").exists())

        # 第 2 次匹配到 target 应该是 target-second.txt，after 时 target-second 已落盘但 after-all 未落盘
        work2 = self.root / "work_match_2"
        work2.mkdir()
        res2 = run_and_exit_at(
            argv=["match", str(work2)],
            env=self.base_env,
            func="write_file",
            nth=2,
            when="after",
            match="target",
            exit_code=79,
            agyswap_path=self.mod_path,
        )
        self.assertEqual(res2.returncode, 79)
        self.assertTrue((work2 / "plain1.txt").exists())
        self.assertTrue((work2 / "target-first.txt").exists())
        self.assertTrue((work2 / "plain2.txt").exists())
        self.assertTrue((work2 / "target-second.txt").exists())
        self.assertFalse((work2 / "after-all.txt").exists())
        self.assertFalse((work2 / "finally.marker").exists())

    def test_match_handles_non_string_positional_args(self):
        res = run_and_exit_at(
            argv=["non_str_args", str(self.workdir)],
            env=self.base_env,
            func="write_file",
            nth=1,
            when="before",
            match="real-target",
            exit_code=77,
            agyswap_path=self.mod_path,
        )
        self.assertEqual(res.returncode, 77)
        self.assertFalse((self.workdir / "real-target.txt").exists())

    def test_unreached_call_finishes_normally_and_runs_finally(self):
        res = run_and_exit_at(
            argv=["multi", str(self.workdir)],
            env=self.base_env,
            func="write_file",
            nth=99,
            when="before",
            exit_code=77,
            agyswap_path=self.mod_path,
        )
        self.assertEqual(res.returncode, 0)
        self.assertTrue((self.workdir / "step1.txt").exists())
        self.assertTrue((self.workdir / "step2.txt").exists())
        self.assertTrue((self.workdir / "step3.txt").exists())
        self.assertTrue((self.workdir / "finally.marker").exists())
        self.assertTrue((self.workdir / "atexit.marker").exists())

    def test_unreached_returns_main_exit_code_none_and_system_exit(self):
        res_code = run_and_exit_at(
            argv=["return_code", str(self.workdir), "5"],
            env=self.base_env,
            func="write_file",
            nth=1,
            when="before",
            agyswap_path=self.mod_path,
        )
        self.assertEqual(res_code.returncode, 5)
        self.assertTrue((self.workdir / "finally.marker").exists())

        res_none = run_and_exit_at(
            argv=["return_none", str(self.workdir)],
            env=self.base_env,
            func="write_file",
            nth=1,
            when="before",
            agyswap_path=self.mod_path,
        )
        self.assertEqual(res_none.returncode, 0)

        res_sysexit = run_and_exit_at(
            argv=["system_exit", str(self.workdir), "9"],
            env=self.base_env,
            func="write_file",
            nth=1,
            when="before",
            agyswap_path=self.mod_path,
        )
        self.assertEqual(res_sysexit.returncode, 9)

    def test_after_does_not_hard_exit_when_func_raises(self):
        # 情况 1：第 1 次调用抛异常被 main 捕获，后续正常执行完
        res1 = run_and_exit_at(
            argv=["after_raises_caught", str(self.workdir)],
            env=self.base_env,
            func="may_fail",
            nth=1,
            when="after",
            exit_code=77,
            agyswap_path=self.mod_path,
        )
        self.assertEqual(res1.returncode, 0)
        self.assertIn("caught-boom", res1.stdout)
        self.assertTrue((self.workdir / "f2.txt").exists())
        self.assertTrue((self.workdir / "finally.marker").exists())

        # 情况 2：未捕获异常正常传播并执行 finally，退出码为 1 而非 77
        work2 = self.root / "work_uncaught"
        work2.mkdir()
        res2 = run_and_exit_at(
            argv=["after_raises_uncaught", str(work2)],
            env=self.base_env,
            func="may_fail",
            nth=1,
            when="after",
            exit_code=77,
            agyswap_path=self.mod_path,
        )
        self.assertEqual(res2.returncode, 1)
        self.assertIn("boom-inside-func", res2.stderr)
        self.assertTrue((work2 / "finally.marker").exists())

    def test_missing_or_non_callable_func_raises_clear_error(self):
        with self.assertRaises(AttributeError) as ctx:
            run_and_exit_at(
                argv=["single", str(self.workdir)],
                env=self.base_env,
                func="does_not_exist",
                agyswap_path=self.mod_path,
            )
        msg = str(ctx.exception)
        self.assertIn("does_not_exist", msg)
        self.assertIn(str(self.mod_path), msg)

        with self.assertRaises(ValueError) as ctx2:
            run_and_exit_at(
                argv=["single", str(self.workdir)],
                env=self.base_env,
                func="NOT_A_FUNC",
                agyswap_path=self.mod_path,
            )
        msg2 = str(ctx2.exception)
        self.assertIn("NOT_A_FUNC", msg2)
        self.assertIn(str(self.mod_path), msg2)

    def test_missing_module_path_raises_file_not_found(self):
        missing = self.root / "nonexistent_mod.py"
        with self.assertRaises(FileNotFoundError) as ctx:
            run_and_exit_at(
                argv=["single", str(self.workdir)],
                env=self.base_env,
                func="write_file",
                agyswap_path=missing,
            )
        self.assertIn(str(missing), str(ctx.exception))

    def test_stdin_and_custom_env_passed_verbatim(self):
        custom_env = {
            "CUSTOM_TOKEN": "hello-env",
            "PATH": os.environ.get("PATH", "/usr/bin:/bin"),
        }
        env_snapshot = dict(custom_env)
        with mock.patch.dict(os.environ, {"PARENT_ONLY_LEAK_CHECK": "must-not-appear"}):
            res = run_and_exit_at(
                argv=["io_env", str(self.workdir)],
                env=custom_env,
                func="write_file",
                nth=1,
                stdin="alpha\nbeta\n",
                agyswap_path=self.mod_path,
            )
        self.assertEqual(custom_env, env_snapshot)
        self.assertEqual(res.returncode, 0)
        payload = json.loads(res.stdout)
        self.assertEqual(payload["stdin"], "alpha\nbeta\n")
        child_env = payload["env"]
        self.assertEqual(child_env.get("CUSTOM_TOKEN"), "hello-env")
        self.assertNotIn("PARENT_ONLY_LEAK_CHECK", child_env)
        # 确认 crashkit 没有往 env 中注入任何额外键（允许 Python/glibc 在无 locale 时自行设 LC_CTYPE）
        extra_keys = set(child_env.keys()) - set(custom_env.keys()) - {"LC_CTYPE"}
        self.assertEqual(extra_keys, set())

        # env=None 时正常继承父进程环境
        with mock.patch.dict(os.environ, {"INHERIT_CHECK": "yes-inherited"}):
            res_inherit = run_and_exit_at(
                argv=["io_env", str(self.workdir)],
                env=None,
                func="write_file",
                nth=1,
                stdin="",
                agyswap_path=self.mod_path,
            )
        self.assertEqual(res_inherit.returncode, 0)
        self.assertEqual(json.loads(res_inherit.stdout)["env"].get("INHERIT_CHECK"), "yes-inherited")

    def test_exit_code_2_does_not_confuse_with_loader_error(self):
        res = run_and_exit_at(
            argv=["single", str(self.workdir)],
            env=self.base_env,
            func="write_file",
            nth=1,
            when="before",
            exit_code=2,
            agyswap_path=self.mod_path,
        )
        self.assertEqual(res.returncode, 2)
        self.assertFalse((self.workdir / "one.txt").exists())

    def test_missing_main_or_broken_module_raises_clear_error(self):
        no_main = self.root / "no_main.py"
        no_main.write_text("def helper():\n    return 1\n", encoding="utf-8")
        with self.assertRaises(AttributeError) as ctx:
            run_and_exit_at(
                argv=[],
                env=self.base_env,
                func="helper",
                agyswap_path=no_main,
            )
        self.assertIn("main", str(ctx.exception))
        self.assertIn(str(no_main), str(ctx.exception))

        broken = self.root / "broken_syntax.py"
        broken.write_text("def oops(:\n    pass\n", encoding="utf-8")
        with self.assertRaises(SyntaxError) as ctx2:
            run_and_exit_at(
                argv=[],
                env=self.base_env,
                func="oops",
                agyswap_path=broken,
            )
        self.assertIn(str(broken), str(ctx2.exception))

    def test_func_is_main_bytes_pathlike_and_system_exit_str(self):
        # 拦截 main 本身也能生效
        res_main = run_and_exit_at(
            argv=["single", str(self.workdir)],
            env=self.base_env,
            func="main",
            nth=1,
            when="before",
            exit_code=66,
            agyswap_path=self.mod_path,
        )
        self.assertEqual(res_main.returncode, 66)
        self.assertFalse((self.workdir / "one.txt").exists())
        self.assertFalse((self.workdir / "finally.marker").exists())

        # PathLike 返回 bytes 时 match 不崩溃，正常继续
        res_bytes = run_and_exit_at(
            argv=["bytes_pathlike", str(self.workdir)],
            env=self.base_env,
            func="write_file",
            nth=1,
            when="before",
            match="target-bytes",
            exit_code=77,
            agyswap_path=self.mod_path,
        )
        self.assertEqual(res_bytes.returncode, 0)
        self.assertTrue((self.workdir / "after-bytes.txt").exists())

        # SystemExit("msg") 遵循 Python 标准行为（returncode=1 且 stderr 打印消息）
        res_str = run_and_exit_at(
            argv=["system_exit_str", str(self.workdir)],
            env=self.base_env,
            func="write_file",
            nth=1,
            agyswap_path=self.mod_path,
        )
        self.assertEqual(res_str.returncode, 1)
        self.assertIn("fatal-exit-message", res_str.stderr)

    def test_timeout_raises_without_hanging(self):
        with self.assertRaises(subprocess.TimeoutExpired):
            run_and_exit_at(
                argv=["sleep_slow", str(self.workdir)],
                env=self.base_env,
                func="write_file",
                nth=1,
                timeout=0.2,
                agyswap_path=self.mod_path,
            )

    def test_invalid_arguments_raise_value_error(self):
        for bad_when in ("during", "", "BEFORE", None, 1):
            with self.subTest(bad_when=bad_when):
                with self.assertRaises(ValueError):
                    run_and_exit_at(
                        argv=["single", str(self.workdir)],
                        env=self.base_env,
                        func="write_file",
                        when=bad_when,
                        agyswap_path=self.mod_path,
                    )

        for bad_nth in (0, -1, -100, True, False, 1.5, "1", None):
            with self.subTest(bad_nth=bad_nth):
                with self.assertRaises(ValueError):
                    run_and_exit_at(
                        argv=["single", str(self.workdir)],
                        env=self.base_env,
                        func="write_file",
                        nth=bad_nth,
                        agyswap_path=self.mod_path,
                    )

        for bad_func in ("", None, 123):
            with self.subTest(bad_func=bad_func):
                with self.assertRaises(ValueError):
                    run_and_exit_at(
                        argv=["single", str(self.workdir)],
                        env=self.base_env,
                        func=bad_func,
                        agyswap_path=self.mod_path,
                    )

        for bad_code in (-1, 256, True, "77"):
            with self.subTest(bad_code=bad_code):
                with self.assertRaises(ValueError):
                    run_and_exit_at(
                        argv=["single", str(self.workdir)],
                        env=self.base_env,
                        func="write_file",
                        exit_code=bad_code,
                        agyswap_path=self.mod_path,
                    )

    def test_default_agyswap_path_points_to_repo_root(self):
        expected = os.path.abspath(os.path.join(HERE, "..", "agyswap.py"))
        self.assertEqual(os.path.abspath(crashkit.DEFAULT_AGYSWAP_PATH), expected)


if __name__ == "__main__":
    unittest.main()
