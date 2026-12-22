"""tools/mutate.py 变异测试运行工具的单元测试。

所有用例都在临时目录里构造极小的假项目（calc.py + test_calc.py + 变异清单），
通过子进程调用 tools/mutate.py，并把 TMPDIR 指向隔离目录以验证跑完后不残留临时文件。
"""
import importlib.util
import os
import subprocess
import sys
import tempfile
import unittest

HERE = os.path.dirname(os.path.abspath(__file__))
ROOT = os.path.dirname(HERE)
MUTATE_SCRIPT = os.path.join(ROOT, "tools", "mutate.py")
EXAMPLE_MUTATIONS = os.path.join(ROOT, "tools", "mutations_example.py")

BASE_CALC = """\
def add(a, b):
    return a + b


def sub(a, b):
    return a - b


def unused_helper(x):
    return x * 2


def repeat_tag():
    first = "TAG_TOKEN"
    second = "TAG_TOKEN"
    return first + ":" + second
"""

BASE_TEST = """\
import calc


def test_add():
    assert calc.add(2, 3) == 5


def test_sub():
    assert calc.sub(5, 2) == 3


def test_repeat_tag():
    assert calc.repeat_tag() == "TAG_TOKEN:TAG_TOKEN"
"""


class MutateToolTest(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.proj = os.path.join(self.tmp.name, "proj")
        self.tmpdir = os.path.join(self.tmp.name, "isolated_tmp")
        os.makedirs(self.proj)
        os.makedirs(self.tmpdir)
        self._write_proj("calc.py", BASE_CALC)
        self._write_proj("test_calc.py", BASE_TEST)

    def _write_proj(self, rel, content):
        path = os.path.join(self.proj, rel)
        os.makedirs(os.path.dirname(path), exist_ok=True)
        with open(path, "w", encoding="utf-8") as f:
            f.write(content)
        return path

    def _read_proj(self, rel):
        with open(os.path.join(self.proj, rel), encoding="utf-8") as f:
            return f.read()

    def _run_mutate(self, extra_args, cwd=None):
        env = os.environ.copy()
        env["TMPDIR"] = self.tmpdir
        cmd = [sys.executable, MUTATE_SCRIPT, *extra_args]
        return subprocess.run(
            cmd,
            cwd=cwd or self.proj,
            env=env,
            capture_output=True,
            text=True,
            timeout=60,
        )

    def test_caught_missed_and_not_found(self):
        """一次覆盖抓到、漏掉、找不到（0次/次数不符/空find/非法count）以及原文件不被改动、临时目录不残留。"""
        self._write_proj(
            "mutations.py",
            """\
MUTATIONS = [
    {
        "name": "加法改成减法",
        "find": "return a + b",
        "replace": "return a - b",
    },
    {
        "name": "未覆盖辅助函数乘2改乘3",
        "find": "return x * 2",
        "replace": "return x * 3",
        "count": 1,
    },
    {
        "name": "不存在的改动点",
        "find": "THIS_DOES_NOT_EXIST",
        "replace": "X",
    },
    {
        "name": "出现次数与count不符",
        "find": "TAG_TOKEN",
        "replace": "OTHER",
        "count": 1,
    },
    {
        "name": "空find防御",
        "find": "",
        "replace": "X",
    },
    {
        "name": "非法count防御",
        "find": "return a + b",
        "replace": "return a",
        "count": 0,
    },
]
""",
        )
        res = self._run_mutate([
            "--mutations", "mutations.py",
            "--target", "calc.py",
            "--tests", "test_calc.py",
        ])
        self.assertEqual(res.returncode, 1, msg=f"stdout={res.stdout}\nstderr={res.stderr}")
        lines = [line for line in res.stdout.splitlines() if line.strip()]

        # 逐项结果行按清单顺序输出
        item_lines = lines[:6]
        self.assertIn("断言抓到", item_lines[0])
        self.assertIn("加法改成减法", item_lines[0])
        self.assertIn("test_calc.py::test_add", item_lines[0])

        self.assertIn("漏掉", item_lines[1])
        self.assertIn("未覆盖辅助函数乘2改乘3", item_lines[1])

        self.assertIn("改动点找不到", item_lines[2])
        self.assertIn("不存在的改动点", item_lines[2])

        self.assertIn("改动点找不到", item_lines[3])
        self.assertIn("出现次数与count不符", item_lines[3])

        self.assertIn("改动点找不到", item_lines[4])
        self.assertIn("空find防御", item_lines[4])

        self.assertIn("改动点找不到", item_lines[5])
        self.assertIn("非法count防御", item_lines[5])

        # 改动点找不到在最后单独列出
        tail = "\n".join(lines[6:])
        self.assertIn("改动点找不到", tail)
        self.assertIn("不存在的改动点", tail)
        self.assertIn("出现次数与count不符", tail)
        self.assertIn("空find防御", tail)
        self.assertIn("非法count防御", tail)

        # 汇总行与有效抓到行
        summary = lines[-2]
        effective = lines[-1]
        self.assertIn("共 6", summary)
        self.assertIn("断言抓到 1", summary)
        self.assertIn("运行时错误 0", summary)
        self.assertIn("无效变异 0", summary)
        self.assertIn("超时 0", summary)
        self.assertIn("漏掉 1", summary)
        self.assertIn("未覆盖辅助函数乘2改乘3", summary)
        self.assertIn("改动点找不到 4", summary)
        self.assertIn("有效抓到", effective)
        self.assertIn("1", effective)

        # 原文件未被改动，隔离临时目录无残留
        self.assertEqual(self._read_proj("calc.py"), BASE_CALC)
        self.assertEqual(os.listdir(self.tmpdir), [])

    def test_only_filter_all_caught_returns_zero(self):
        """--only 仅运行名称匹配的项，全抓到时返回退出码 0，且支持 count > 1 全部替换。"""
        self._write_proj(
            "mutations.py",
            """\
MUTATIONS = [
    {
        "name": "core-加法改坏",
        "find": "return a + b",
        "replace": "return a * b",
    },
    {
        "name": "core-双处标签替换",
        "find": "TAG_TOKEN",
        "replace": "BROKEN_TAG",
        "count": 2,
    },
    {
        "name": "other-未覆盖函数",
        "find": "return x * 2",
        "replace": "return x * 9",
    },
]
""",
        )
        res = self._run_mutate([
            "--mutations", "mutations.py",
            "--target", "calc.py",
            "--tests", "test_calc.py",
            "--only", "core-",
        ])
        self.assertEqual(res.returncode, 0, msg=f"stdout={res.stdout}\nstderr={res.stderr}")
        self.assertIn("core-加法改坏", res.stdout)
        self.assertIn("test_calc.py::test_add", res.stdout)
        self.assertIn("core-双处标签替换", res.stdout)
        self.assertIn("test_calc.py::test_repeat_tag", res.stdout)
        self.assertNotIn("other-未覆盖函数", res.stdout)
        self.assertEqual(os.listdir(self.tmpdir), [])

    def test_only_filter_no_match(self):
        """--only 过滤后 0 项时给出清晰提示并以非 0 退出。"""
        self._write_proj(
            "mutations.py",
            'MUTATIONS = [{"name": "加法改坏", "find": "return a + b", "replace": "return 0"}]\n',
        )
        res = self._run_mutate([
            "--mutations", "mutations.py",
            "--target", "calc.py",
            "--tests", "test_calc.py",
            "--only", "肯定匹配不到",
        ])
        self.assertNotEqual(res.returncode, 0)
        combined = res.stdout + res.stderr
        self.assertIn("肯定匹配不到", combined)
        self.assertEqual(os.listdir(self.tmpdir), [])

    def test_baseline_failure_exits_2_without_running_mutations(self):
        """基线测试本来就不过时，返回退出码 2，打印失败信息，不执行任何变异。"""
        self._write_proj(
            "test_calc.py",
            BASE_TEST + "\ndef test_always_fail():\n    assert 1 == 2\n",
        )
        self._write_proj(
            "mutations.py",
            """\
MUTATIONS = [
    {"name": "不应执行的变异", "find": "return a + b", "replace": "return 0"},
    {"name": "也不应检查的找不到项", "find": "NO_SUCH_TEXT", "replace": "X"},
]
""",
        )
        res = self._run_mutate([
            "--mutations", "mutations.py",
            "--target", "calc.py",
            "--tests", "test_calc.py",
        ])
        self.assertEqual(res.returncode, 2, msg=f"stdout={res.stdout}\nstderr={res.stderr}")
        combined = res.stdout + res.stderr
        self.assertIn("基线", combined)
        self.assertNotIn("不应执行的变异", combined)
        self.assertNotIn("改动点找不到", combined)
        self.assertEqual(os.listdir(self.tmpdir), [])

    def test_parallel_jobs_preserves_manifest_order(self):
        """--jobs 2 并行执行时，即使前面变异跑得慢、后面跑得快，输出顺序仍与清单顺序一致。"""
        self._write_proj(
            "calc.py",
            """\
import time

def work():
    # SLOW_HOOK
    return 10
""",
        )
        self._write_proj(
            "test_calc.py",
            """\
import calc

def test_work():
    assert calc.work() == 10
""",
        )
        self._write_proj(
            "mutations.py",
            """\
MUTATIONS = [
    {
        "name": "第1项-故意慢一点",
        "find": "# SLOW_HOOK",
        "replace": "time.sleep(0.4); return 1",
    },
    {
        "name": "第2项-立刻失败",
        "find": "return 10",
        "replace": "return 20",
    },
    {
        "name": "第3项-也是立刻失败",
        "find": "return 10",
        "replace": "return 30",
    },
]
""",
        )
        res = self._run_mutate([
            "--mutations", "mutations.py",
            "--target", "calc.py",
            "--tests", "test_calc.py",
            "--jobs", "2",
        ])
        self.assertEqual(res.returncode, 0, msg=f"stdout={res.stdout}\nstderr={res.stderr}")
        lines = [line for line in res.stdout.splitlines() if line.strip()]
        self.assertIn("第1项-故意慢一点", lines[0])
        self.assertIn("第2项-立刻失败", lines[1])
        self.assertIn("第3项-也是立刻失败", lines[2])
        self.assertEqual(os.listdir(self.tmpdir), [])

    def test_keep_going_flag_and_help(self):
        """--keep-going 开关可用，且 --help 清晰说明参数。"""
        help_res = self._run_mutate(["--help"])
        self.assertEqual(help_res.returncode, 0)
        self.assertIn("--keep-going", help_res.stdout)
        self.assertIn("--only", help_res.stdout)
        self.assertIn("--jobs", help_res.stdout)

        self._write_proj(
            "mutations.py",
            """\
MUTATIONS = [
    {"name": "先漏掉一项", "find": "return x * 2", "replace": "return x * 5"},
    {"name": "再抓到一项", "find": "return a + b", "replace": "return a - b"},
]
""",
        )
        res = self._run_mutate([
            "--mutations", "mutations.py",
            "--target", "calc.py",
            "--tests", "test_calc.py",
            "--keep-going",
        ])
        self.assertEqual(res.returncode, 1, msg=f"stdout={res.stdout}\nstderr={res.stderr}")
        self.assertIn("先漏掉一项", res.stdout)
        self.assertIn("再抓到一项", res.stdout)
        self.assertIn("test_calc.py::test_add", res.stdout)
        self.assertEqual(os.listdir(self.tmpdir), [])

    def test_syntax_error_mutation_is_invalid_and_skips_pytest(self):
        """变异引入语法错误时，编译检查直接判为无效变异（退出码非 0），不跑 pytest。"""
        marker = os.path.join(self.tmp.name, "pytest_runs.log")
        self._write_proj(
            "test_calc.py",
            f"with open({marker!r}, 'a', encoding='utf-8') as _f:\n    _f.write('run\\n')\n"
            + BASE_TEST,
        )
        self._write_proj(
            "mutations.py",
            """\
MUTATIONS = [
    {
        "name": "故意改出语法错误",
        "find": "return a + b",
        "replace": "return a +",
    },
]
""",
        )
        res = self._run_mutate([
            "--mutations", "mutations.py",
            "--target", "calc.py",
            "--tests", "test_calc.py",
        ])
        self.assertEqual(res.returncode, 1, msg=f"stdout={res.stdout}\nstderr={res.stderr}")
        self.assertIn("无效变异", res.stdout)
        self.assertIn("故意改出语法错误", res.stdout)
        self.assertIn("无效变异 1", res.stdout)
        self.assertIn("有效抓到：0", res.stdout)
        # 只有基线测试跑了 1 次 pytest，编译失败的变异没有启动 pytest
        with open(marker, encoding="utf-8") as f:
            self.assertEqual(len(f.read().splitlines()), 1)
        self.assertEqual(os.listdir(self.tmpdir), [])

    def test_timeout_mutation_is_timeout_nonzero_and_cleans_up(self):
        """变异导致死循环超时记为超时（退出码非 0，不算有效抓到），并清理子进程与临时目录。"""
        self._write_proj(
            "calc.py",
            """\
def loop_fn():
    return 1
""",
        )
        self._write_proj(
            "test_calc.py",
            """\
import calc

def test_loop():
    assert calc.loop_fn() == 1
""",
        )
        self._write_proj(
            "mutations.py",
            """\
MUTATIONS = [
    {
        "name": "改出死循环",
        "find": "return 1",
        "replace": "while True: pass",
    },
]
""",
        )
        res = self._run_mutate([
            "--mutations", "mutations.py",
            "--target", "calc.py",
            "--tests", "test_calc.py",
            "--timeout", "5",   # 留够余量：机器忙的时候 pytest 光启动就可能超过 1 秒，会被误算成超时
        ])
        self.assertEqual(res.returncode, 1, msg=f"stdout={res.stdout}\nstderr={res.stderr}")
        self.assertIn("超时 | 改出死循环", res.stdout)
        self.assertIn("超时 1", res.stdout)
        self.assertIn("有效抓到：0", res.stdout)
        self.assertEqual(os.listdir(self.tmpdir), [])

    def test_excluded_directories_not_copied(self):
        """复制项目副本时必须排除 .git、__pycache__、.pytest_cache。"""
        self._write_proj(".git/HEAD", "ref: refs/heads/main\n")
        self._write_proj("__pycache__/dummy.pyc", "x")
        self._write_proj(".pytest_cache/README.md", "cache")
        self._write_proj(
            "test_calc.py",
            BASE_TEST + """\
import os

def test_no_excluded_dirs():
    for name in (".git", "__pycache__", ".pytest_cache"):
        assert not os.path.exists(name), f"{name} 不应被复制到副本"
""",
        )
        self._write_proj(
            "mutations.py",
            'MUTATIONS = [{"name": "改加法", "find": "return a + b", "replace": "return 0"}]\n',
        )
        res = self._run_mutate([
            "--mutations", "mutations.py",
            "--target", "calc.py",
            "--tests", "test_calc.py",
        ])
        self.assertEqual(res.returncode, 0, msg=f"stdout={res.stdout}\nstderr={res.stderr}")
        self.assertEqual(os.listdir(self.tmpdir), [])

    def test_fixture_error_mutation_reports_error_nodeid(self):
        """变异导致 pytest fixture setup 报错（ERROR <nodeid>）时能提取测试名并报抓到。"""
        self._write_proj(
            "calc.py",
            """\
def init_state():
    return "ok"
""",
        )
        self._write_proj(
            "test_calc.py",
            """\
import pytest
import calc

@pytest.fixture
def ready():
    val = calc.init_state()
    if val != "ok":
        raise RuntimeError("bad state")
    return val

def test_uses_ready(ready):
    assert ready == "ok"
""",
        )
        self._write_proj(
            "mutations.py",
            'MUTATIONS = [{"name": "初始化返回错状态", "find": \'"ok"\', "replace": \'"bad"\'}]\n',
        )
        res = self._run_mutate([
            "--mutations", "mutations.py",
            "--target", "calc.py",
            "--tests", "test_calc.py",
        ])
        self.assertEqual(res.returncode, 0, msg=f"stdout={res.stdout}\nstderr={res.stderr}")
        self.assertIn("运行时错误", res.stdout)
        self.assertIn("初始化返回错状态", res.stdout)
        self.assertIn("ERROR test_calc.py::test_uses_ready", res.stdout)
        self.assertIn("RuntimeError", res.stdout)
        self.assertIn("运行时错误 1", res.stdout)
        self.assertIn("有效抓到：1", res.stdout)
        self.assertEqual(os.listdir(self.tmpdir), [])

    def test_external_mutations_path_and_absolute_tests_path(self):
        """--mutations 指向工作目录外的相对路径，--tests 传入项目内绝对路径，均应测副本而非原文件。"""
        ext_mut = os.path.join(self.tmp.name, "ext_mutations.py")
        with open(ext_mut, "w", encoding="utf-8") as f:
            f.write('MUTATIONS = [{"name": "外部清单改加法", "find": "return a + b", "replace": "return 0"}]\n')

        abs_test = os.path.join(self.proj, "test_calc.py")
        res = self._run_mutate([
            "--mutations", os.path.join("..", "ext_mutations.py"),
            "--target", "calc.py",
            "--tests", abs_test,
        ])
        self.assertEqual(res.returncode, 0, msg=f"stdout={res.stdout}\nstderr={res.stderr}")
        self.assertIn("断言抓到", res.stdout)
        self.assertIn("外部清单改加法", res.stdout)
        self.assertIn("test_calc.py::test_add", res.stdout)
        self.assertEqual(self._read_proj("calc.py"), BASE_CALC)
        self.assertEqual(os.listdir(self.tmpdir), [])

    def test_category_assertion_unittest_and_subtest(self):
        """断言抓到：unittest 的 self.assertXxx 和 subTest 断言失败归入断言抓到，退出码 0。"""
        self._write_proj(
            "test_calc.py",
            """\
import unittest
import calc

class CalcTest(unittest.TestCase):
    def test_add_unittest(self):
        self.assertEqual(calc.add(2, 3), 5)

    def test_sub_subtest(self):
        with self.subTest(case="basic"):
            self.assertEqual(calc.sub(5, 2), 3)
""",
        )
        self._write_proj(
            "mutations.py",
            """\
MUTATIONS = [
    {"name": "unittest断言抓到", "find": "return a + b", "replace": "return a - b"},
    {"name": "subTest断言抓到", "find": "return a - b", "replace": "return a + b"},
]
""",
        )
        res = self._run_mutate([
            "--mutations", "mutations.py",
            "--target", "calc.py",
            "--tests", "test_calc.py",
        ])
        self.assertEqual(res.returncode, 0, msg=f"stdout={res.stdout}\nstderr={res.stderr}")
        self.assertIn("断言抓到 | unittest断言抓到", res.stdout)
        self.assertIn("断言抓到 | subTest断言抓到", res.stdout)
        self.assertIn("断言抓到 2", res.stdout)
        self.assertIn("运行时错误 0", res.stdout)
        self.assertIn("有效抓到：2", res.stdout)
        self.assertEqual(os.listdir(self.tmpdir), [])

    def test_category_runtime_error_is_effective_catch(self):
        """运行时错误：被测代码抛出 TypeError/KeyError 等非断言异常，记为运行时错误且退出码 0。"""
        self._write_proj(
            "mutations.py",
            """\
MUTATIONS = [
    {"name": "加法抛TypeError", "find": "return a + b", "replace": "return a + str(b)"},
    {"name": "减法抛KeyError", "find": "return a - b", "replace": "return {}['missing']"},
]
""",
        )
        res = self._run_mutate([
            "--mutations", "mutations.py",
            "--target", "calc.py",
            "--tests", "test_calc.py",
        ])
        self.assertEqual(res.returncode, 0, msg=f"stdout={res.stdout}\nstderr={res.stderr}")
        self.assertIn("运行时错误 | 加法抛TypeError", res.stdout)
        self.assertIn("TypeError", res.stdout)
        self.assertIn("运行时错误 | 减法抛KeyError", res.stdout)
        self.assertIn("KeyError", res.stdout)
        self.assertIn("断言抓到 0", res.stdout)
        self.assertIn("运行时错误 2", res.stdout)
        self.assertIn("有效抓到：2", res.stdout)
        self.assertEqual(os.listdir(self.tmpdir), [])

    def test_category_collection_error_is_invalid_mutation(self):
        """无效变异：编译能过但 pytest 收集阶段导入报错（如顶层 NameError），记为无效变异且退出码非 0。"""
        self._write_proj(
            "calc.py",
            """\
BASE = 1

def add(a, b):
    return a + b + BASE - BASE
""",
        )
        self._write_proj(
            "test_calc.py",
            """\
import calc

def test_add():
    assert calc.add(1, 2) == 3
""",
        )
        self._write_proj(
            "mutations.py",
            """\
MUTATIONS = [
    {"name": "导入阶段NameError", "find": "BASE = 1", "replace": "BASE = NO_SUCH_GLOBAL"},
]
""",
        )
        res = self._run_mutate([
            "--mutations", "mutations.py",
            "--target", "calc.py",
            "--tests", "test_calc.py",
        ])
        self.assertEqual(res.returncode, 1, msg=f"stdout={res.stdout}\nstderr={res.stderr}")
        self.assertIn("无效变异 | 导入阶段NameError", res.stdout)
        self.assertIn("NameError", res.stdout)
        self.assertIn("无效变异 1", res.stdout)
        self.assertIn("有效抓到：0", res.stdout)
        self.assertEqual(os.listdir(self.tmpdir), [])

    def test_category_missed_returns_nonzero(self):
        """漏掉：测试全绿时记为漏掉且退出码非 0。"""
        self._write_proj(
            "mutations.py",
            """\
MUTATIONS = [
    {"name": "未覆盖分支漏网", "find": "return x * 2", "replace": "return x * 9"},
]
""",
        )
        res = self._run_mutate([
            "--mutations", "mutations.py",
            "--target", "calc.py",
            "--tests", "test_calc.py",
        ])
        self.assertEqual(res.returncode, 1, msg=f"stdout={res.stdout}\nstderr={res.stderr}")
        self.assertIn("漏掉 | 未覆盖分支漏网", res.stdout)
        self.assertIn("漏掉 1", res.stdout)
        self.assertIn("有效抓到：0", res.stdout)
        self.assertEqual(os.listdir(self.tmpdir), [])

    def test_category_not_found_returns_nonzero(self):
        """改动点找不到：退出码非 0，不计入有效抓到。"""
        self._write_proj(
            "mutations.py",
            """\
MUTATIONS = [
    {"name": "完全不存在的文本", "find": "NEVER_HERE", "replace": "X"},
]
""",
        )
        res = self._run_mutate([
            "--mutations", "mutations.py",
            "--target", "calc.py",
            "--tests", "test_calc.py",
        ])
        self.assertEqual(res.returncode, 1, msg=f"stdout={res.stdout}\nstderr={res.stderr}")
        self.assertIn("改动点找不到 | 完全不存在的文本", res.stdout)
        self.assertIn("改动点找不到 1", res.stdout)
        self.assertIn("有效抓到：0", res.stdout)
        self.assertEqual(os.listdir(self.tmpdir), [])

    def test_all_six_categories_summary_and_effective_total(self):
        """一次运行同时覆盖全部六类，核对汇总每类计数及「有效抓到 = 断言抓到 + 运行时错误」。"""
        self._write_proj(
            "calc.py",
            """\
def add(a, b):
    return a + b

def sub(a, b):
    return a - b

def slow():
    return 1

def unused(x):
    return x * 2
""",
        )
        self._write_proj(
            "test_calc.py",
            """\
import calc

def test_add():
    assert calc.add(2, 3) == 5

def test_sub():
    assert calc.sub(5, 2) == 3

def test_slow():
    assert calc.slow() == 1
""",
        )
        self._write_proj(
            "mutations.py",
            """\
MUTATIONS = [
    {"name": "类1-断言抓到", "find": "return a + b", "replace": "return a * b"},
    {"name": "类2-运行时错误", "find": "return a - b", "replace": "return a - str(b)"},
    {"name": "类3-无效变异", "find": "return a + b", "replace": "return a +"},
    {"name": "类4-超时", "find": "return 1", "replace": "while True: pass"},
    {"name": "类5-漏掉", "find": "return x * 2", "replace": "return x * 3"},
    {"name": "类6-改动点找不到", "find": "NO_SUCH_LINE", "replace": "pass"},
]
""",
        )
        res = self._run_mutate([
            "--mutations", "mutations.py",
            "--target", "calc.py",
            "--tests", "test_calc.py",
            "--timeout", "5",   # 留够余量：机器忙的时候 pytest 光启动就可能超过 1 秒，会被误算成超时
        ])
        self.assertEqual(res.returncode, 1, msg=f"stdout={res.stdout}\nstderr={res.stderr}")
        lines = [ln for ln in res.stdout.splitlines() if ln.strip()]
        summary, effective = lines[-2], lines[-1]
        self.assertIn("共 6", summary)
        self.assertIn("断言抓到 1", summary)
        self.assertIn("运行时错误 1", summary)
        self.assertIn("无效变异 1", summary)
        self.assertIn("超时 1", summary)
        self.assertIn("漏掉 1", summary)
        self.assertIn("改动点找不到 1", summary)
        self.assertIn("有效抓到：2", effective)
        self.assertIn("断言抓到 1", effective)
        self.assertIn("运行时错误 1", effective)
        self.assertEqual(os.listdir(self.tmpdir), [])

    def test_effective_catch_mixed_and_assertion_edge_cases(self):
        """断言抓到与运行时错误混合时退出码为 0；断言信息里出现 TypeError 或 pytest.raises 未抛异常仍归为断言抓到。"""
        self._write_proj(
            "calc.py",
            """\
def must_fail():
    raise ValueError("boom")

def add(a, b):
    return a + b

def sub(a, b):
    return a - b
""",
        )
        self._write_proj(
            "test_calc.py",
            """\
import pytest
import calc

def test_raises():
    with pytest.raises(ValueError):
        calc.must_fail()

def test_add_with_tricky_msg():
    assert calc.add(1, 2) == 3, "expected 3, not TypeError"

def test_sub():
    assert calc.sub(5, 2) == 3
""",
        )
        self._write_proj(
            "mutations.py",
            """\
MUTATIONS = [
    {"name": "pytest.raises未抛异常", "find": 'raise ValueError("boom")', "replace": "return None"},
    {"name": "断言文案含TypeError", "find": "return a + b", "replace": "return a - b"},
    {"name": "真正抛AttributeError", "find": "return a - b", "replace": "return (None).missing"},
]
""",
        )
        res = self._run_mutate([
            "--mutations", "mutations.py",
            "--target", "calc.py",
            "--tests", "test_calc.py",
        ])
        self.assertEqual(res.returncode, 0, msg=f"stdout={res.stdout}\nstderr={res.stderr}")
        self.assertIn("断言抓到 | pytest.raises未抛异常", res.stdout)
        self.assertIn("断言抓到 | 断言文案含TypeError", res.stdout)
        self.assertIn("运行时错误 | 真正抛AttributeError", res.stdout)
        self.assertIn("AttributeError", res.stdout)
        self.assertIn("断言抓到 2", res.stdout)
        self.assertIn("运行时错误 1", res.stdout)
        self.assertIn("有效抓到：3", res.stdout)
        self.assertEqual(os.listdir(self.tmpdir), [])

    def test_example_mutations_file_is_valid(self):
        """tools/mutations_example.py 存在、含中文说明且 MUTATIONS 格式合法。"""
        self.assertTrue(os.path.isfile(EXAMPLE_MUTATIONS))
        with open(EXAMPLE_MUTATIONS, encoding="utf-8") as f:
            source = f.read()
        self.assertIn("MUTATIONS", source)
        self.assertIn("name", source)
        self.assertIn("find", source)
        self.assertIn("replace", source)
        self.assertIn("count", source)

        spec = importlib.util.spec_from_file_location("mutations_example", EXAMPLE_MUTATIONS)
        mod = importlib.util.module_from_spec(spec)
        spec.loader.exec_module(mod)
        self.assertTrue(hasattr(mod, "MUTATIONS"))
        self.assertIsInstance(mod.MUTATIONS, list)
        self.assertGreaterEqual(len(mod.MUTATIONS), 2)
        self.assertLessEqual(len(mod.MUTATIONS), 3)
        for item in mod.MUTATIONS:
            self.assertIsInstance(item, dict)
            self.assertIsInstance(item.get("name"), str)
            self.assertTrue(item["name"].strip())
            self.assertIsInstance(item.get("find"), str)
            self.assertTrue(item["find"])
            self.assertIsInstance(item.get("replace"), str)
            if "count" in item:
                self.assertIsInstance(item["count"], int)
                self.assertNotIsInstance(item["count"], bool)
                self.assertGreaterEqual(item["count"], 1)


if __name__ == "__main__":
    unittest.main()
