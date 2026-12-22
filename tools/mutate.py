#!/usr/bin/env python3
"""变异测试运行工具：按清单逐处改坏目标文件，验证测试能否抓到。

基本用法：
    python3 tools/mutate.py --mutations tools/mutations_example.py \\
        [--target agyswap.py] [--tests tests/test_agyswap.py] \\
        [--jobs 2] [--only 名字里的一段] [--keep-going] [--timeout 300]

工作原理：
1. 以当前工作目录（os.getcwd()）为项目根目录，先解析并加载变异清单中的 MUTATIONS。
2. 先在未改动的临时副本上跑一次基线 pytest；若本来就失败，直接以退出码 2 退出。
3. 对每条变异先检查 find 在目标文件中的出现次数是否恰好等于 count（默认 1）；
   不符则标为「改动点找不到」，不跑测试，并在最后单独列出。
4. 符合的项先对改坏后的文件内容做编译检查：编译不过直接记为「无效变异」，不跑测试。
5. 编译通过的项在独立临时副本（不含 .git、__pycache__、.pytest_cache）中替换目标文件并跑 pytest，
   按结果分别归类：
   - 断言抓到：有测试因为 AssertionError（含 unittest 断言、pytest assert/raises/fail）失败
   - 运行时错误：测试失败，但原因是被测程序抛了其他异常（如 TypeError、KeyError 等）
   - 无效变异：编译不过或 pytest 收集阶段出错（不算抓到）
   - 超时：运行超过 --timeout
   - 漏掉：测试全绿
   - 改动点找不到：find 出现次数与 count 不符
   每次跑完立刻删除临时目录。

退出码：
    0：全部变异均为有效抓到（断言抓到或运行时错误）
    1：存在「漏掉」「无效变异」「超时」或「改动点找不到」的变异项
    2：基线测试失败、参数/清单错误或筛选后无变异项
"""
from __future__ import annotations

import argparse
import concurrent.futures
import contextlib
import dataclasses
import importlib.util
import os
import re
import shutil
import signal
import stat
import subprocess
import sys
import tempfile
from typing import Iterable

EXCLUDED_NAMES = frozenset({".git", "__pycache__", ".pytest_cache"})
DEFAULT_TIMEOUT = 300.0
_EXC_LINE_RE = re.compile(r"^E\s+([A-Za-z_][A-Za-z0-9_.]*(?:Error|Exception|Failed))\b")
_COLLECTING_RE = re.compile(r"ERROR collecting\s+([^\s_]+)")
_BLOCK_HEADER_RE = re.compile(r"^_{3,}\s+.+\s+_{3,}$")
_SECTION_HEADER_RE = re.compile(r"^={3,}\s+.+\s+={3,}$")
_CAPTURED_RE = re.compile(r"^-{3,}\s+Captured\b.*-{3,}$")
_TB_FOOTER_RE = re.compile(r"^[^ \t].*:\d+:\s+([A-Za-z_][A-Za-z0-9_.]*)\s*$")
_SUBFAILED_RE = re.compile(r"^SUBFAILED(?:\([^)]*\))?\s+(\S+)")


class ConfigError(Exception):
    """运行前的参数、路径或清单配置错误。"""


@dataclasses.dataclass(frozen=True)
class MutationSpec:
    name: str
    find: str
    replace: str
    count: int = 1


@dataclasses.dataclass(frozen=True)
class MutationResult:
    spec: MutationSpec
    status: str  # "assertion" | "runtime" | "invalid" | "timeout" | "missed" | "not_found"
    detail: str = ""


def _remove_readonly_and_retry(func, path, _exc_info):
    """删除临时副本时如遇只读权限，先补写权限再重试。"""
    parent = os.path.dirname(path)
    with contextlib.suppress(OSError):
        if parent and os.path.exists(parent):
            os.chmod(parent, os.stat(parent).st_mode | stat.S_IWUSR | stat.S_IXUSR)
    with contextlib.suppress(OSError):
        if os.path.exists(path) and not os.path.islink(path):
            mode = os.stat(path).st_mode | stat.S_IWUSR
            if os.path.isdir(path):
                mode |= stat.S_IXUSR
            os.chmod(path, mode)
    func(path)


def _rmtree_force(path: str) -> None:
    if not os.path.exists(path):
        return
    if sys.version_info >= (3, 12):
        shutil.rmtree(path, onexc=_remove_readonly_and_retry)
    else:
        shutil.rmtree(path, onerror=_remove_readonly_and_retry)


@contextlib.contextmanager
def project_copy(root_dir: str):
    """复制项目根目录到临时目录（不含 .git/__pycache__/.pytest_cache），退出时立刻清理。"""
    root_real = os.path.realpath(root_dir)
    tmp_root = tempfile.mkdtemp(prefix="mutate-")
    tmp_root_real = os.path.realpath(tmp_root)
    work_dir = os.path.join(tmp_root, "work")

    def _ignore(cur_dir: str, names: list[str]) -> set[str]:
        ignored = {n for n in names if n in EXCLUDED_NAMES}
        # 防御极端情况：TMPDIR 被设在项目根目录内部，避免把临时目录递归复制进去
        cur_real = os.path.realpath(cur_dir)
        for n in names:
            if n in ignored:
                continue
            cand_real = os.path.realpath(os.path.join(cur_real, n))
            if cand_real == tmp_root_real:
                ignored.add(n)
        return ignored

    try:
        shutil.copytree(root_real, work_dir, ignore=_ignore, symlinks=True)
        yield work_dir
    finally:
        _rmtree_force(tmp_root)


def load_mutations(mutations_path: str) -> list[MutationSpec]:
    """按绝对路径加载变异清单模块，校验并返回 MutationSpec 列表。"""
    if not os.path.isfile(mutations_path):
        raise ConfigError(f"找不到变异清单文件：{mutations_path}")

    spec = importlib.util.spec_from_file_location("_mutate_manifest", mutations_path)
    if spec is None or spec.loader is None:
        raise ConfigError(f"无法加载变异清单文件：{mutations_path}")

    mod = importlib.util.module_from_spec(spec)
    try:
        spec.loader.exec_module(mod)
    except Exception as exc:
        raise ConfigError(f"加载变异清单失败（{mutations_path}）：{type(exc).__name__}: {exc}") from exc

    raw = getattr(mod, "MUTATIONS", None)
    if not isinstance(raw, (list, tuple)):
        raise ConfigError(f"变异清单 {mutations_path} 中缺少列表 MUTATIONS")

    items: list[MutationSpec] = []
    for idx, entry in enumerate(raw, start=1):
        if not isinstance(entry, dict):
            raise ConfigError(f"MUTATIONS 第 {idx} 项不是字典：{entry!r}")
        name = entry.get("name")
        find = entry.get("find")
        replace = entry.get("replace")
        count = entry.get("count", 1)

        if not isinstance(name, str) or not name.strip():
            raise ConfigError(f"MUTATIONS 第 {idx} 项缺少非空字符串字段 'name'")
        if not isinstance(find, str):
            raise ConfigError(f"MUTATIONS 第 {idx} 项（{name}）缺少字符串字段 'find'")
        if not isinstance(replace, str):
            raise ConfigError(f"MUTATIONS 第 {idx} 项（{name}）缺少字符串字段 'replace'")
        if isinstance(count, bool) or not isinstance(count, int):
            raise ConfigError(f"MUTATIONS 第 {idx} 项（{name}）的 'count' 必须是整数：{count!r}")

        items.append(MutationSpec(name=name, find=find, replace=replace, count=count))
    return items


def resolve_target_rel(root_dir: str, target_arg: str) -> str:
    """校验目标文件在项目根目录内且为普通文件，返回相对路径。"""
    root_real = os.path.realpath(root_dir)
    target_abs = os.path.abspath(os.path.join(root_dir, target_arg))
    target_real = os.path.realpath(target_abs)

    if os.path.commonpath([root_real, target_real]) != root_real:
        raise ConfigError(f"目标文件超出当前项目根目录：{target_arg}")
    if not os.path.isfile(target_real):
        raise ConfigError(f"找不到目标文件：{target_arg}")
    return os.path.relpath(target_real, root_real)


def normalize_tests_arg(root_dir: str, tests_arg: str) -> str:
    """若 --tests 指向项目根目录内的绝对路径，则转为相对路径以确保测的是副本。"""
    path_part, sep, suffix = tests_arg.partition("::")
    if not os.path.isabs(path_part):
        return tests_arg
    root_real = os.path.realpath(root_dir)
    path_real = os.path.realpath(path_part)
    if os.path.commonpath([root_real, path_real]) == root_real:
        rel = os.path.relpath(path_real, root_real)
        return f"{rel}{sep}{suffix}" if sep else rel
    return tests_arg


def run_pytest(work_dir: str, tests_arg, timeout: float) -> tuple[int, str, str, bool]:
    """在指定副本目录运行 pytest，返回 (returncode, stdout, stderr, timed_out)。tests_arg 可以是一个路径或路径列表。"""
    paths = list(tests_arg) if isinstance(tests_arg, (list, tuple)) else [tests_arg]
    cmd = [sys.executable, "-m", "pytest", "-q", "-x", "-p", "no:cacheprovider", *paths]
    env = os.environ.copy()
    env["PYTHONDONTWRITEBYTECODE"] = "1"
    proc = subprocess.Popen(
        cmd,
        cwd=work_dir,
        stdout=subprocess.PIPE,
        stderr=subprocess.PIPE,
        text=True,
        env=env,
        start_new_session=True,
    )
    try:
        stdout, stderr = proc.communicate(timeout=timeout)
        return proc.returncode, stdout, stderr, False
    except subprocess.TimeoutExpired:
        with contextlib.suppress(ProcessLookupError, OSError):
            os.killpg(proc.pid, signal.SIGKILL)
        stdout, stderr = proc.communicate()
        return -1, stdout, stderr, True
    except BaseException:
        with contextlib.suppress(ProcessLookupError, OSError):
            os.killpg(proc.pid, signal.SIGKILL)
        with contextlib.suppress(Exception):
            proc.wait(timeout=5)
        raise


def _extract_last_exception_name(text: str) -> str | None:
    last_exc = None
    for line in text.splitlines():
        m = _EXC_LINE_RE.match(line.strip())
        if m:
            last_exc = m.group(1)
    return last_exc


def _extract_failure_exceptions(text: str) -> list[str]:
    """从 pytest FAILURES/ERRORS 各失败块末尾的 `<file>:<line>: <ExcType>` 提取每条失败的最终异常类型。"""
    lines = text.splitlines()
    body_end = len(lines)
    for i, line in enumerate(lines):
        if "short test summary info" in line:
            body_end = i
            break

    excs: list[str] = []
    in_block = False
    in_captured = False
    block_exc: str | None = None

    for line in lines[:body_end]:
        stripped = line.strip()
        if _BLOCK_HEADER_RE.match(stripped):
            if in_block and block_exc:
                excs.append(block_exc)
            in_block = True
            in_captured = False
            block_exc = None
            continue
        if _SECTION_HEADER_RE.match(stripped):
            if in_block and block_exc:
                excs.append(block_exc)
            in_block = False
            in_captured = False
            block_exc = None
            continue
        if not in_block:
            continue
        if _CAPTURED_RE.match(stripped):
            in_captured = True
            continue
        if in_captured:
            continue
        m = _TB_FOOTER_RE.match(line.rstrip())
        if m:
            block_exc = m.group(1)

    if in_block and block_exc:
        excs.append(block_exc)
    return excs


def _is_assertion_exc(exc_name: str) -> bool:
    return exc_name == "AssertionError" or exc_name.endswith(".AssertionError") or exc_name == "Failed"


def _summary_indicates_assertion(text: str) -> bool:
    for raw in text.splitlines():
        line = raw.strip()
        if line.startswith(("FAILED ", "ERROR ")) and " - " in line:
            reason = line.split(" - ", 1)[1].strip()
            if reason.startswith(("assert ", "AssertionError", "Failed:")):
                return True
        if re.match(r"^E\s+(?:AssertionError\b|assert\s|Failed:)", line):
            return True
    return False


def extract_failure_detail(
    stdout: str,
    stderr: str,
    returncode: int,
    timed_out: bool,
    timeout: float,
) -> str:
    """从 pytest 输出中提取第一个失败的测试名或收集/超时标识。"""
    if timed_out:
        return f"超时（>{timeout:g}s）"

    combined = stdout + ("\n" + stderr if stderr else "")
    lines = combined.splitlines()
    is_collection_error = ("ERROR collecting" in combined) or ("during collection" in combined)
    exc_name = _extract_last_exception_name(combined)

    # 优先读取 short test summary info 段，没有则扫全文
    summary_start = 0
    for i, line in enumerate(lines):
        if "short test summary info" in line:
            summary_start = i + 1
            break

    scan_ranges: Iterable[list[str]] = (
        [lines[summary_start:], lines[:summary_start]] if summary_start else [lines]
    )

    for block in scan_ranges:
        for raw in block:
            line = raw.strip()
            if line.startswith("FAILED "):
                rest = line[len("FAILED "):].strip()
                nodeid = rest.split(" - ", 1)[0].strip()
                if nodeid:
                    return nodeid
            m_sub = _SUBFAILED_RE.match(line)
            if m_sub:
                return m_sub.group(1)
            if line.startswith("ERROR "):
                rest = line[len("ERROR "):].strip()
                if rest.startswith("collecting "):
                    target = rest[len("collecting "):].strip().strip("_").strip()
                    suffix = f": {exc_name}" if exc_name else ""
                    return f"收集错误（ERROR collecting {target}{suffix}）"
                nodeid = rest.split(" - ", 1)[0].strip()
                if nodeid:
                    if is_collection_error:
                        suffix = f": {exc_name}" if exc_name else ""
                        return f"收集错误（ERROR {nodeid}{suffix}）"
                    return f"ERROR {nodeid}"

    m = _COLLECTING_RE.search(combined)
    if m:
        target = m.group(1)
        suffix = f": {exc_name}" if exc_name else ""
        return f"收集错误（{target}{suffix}）"

    for candidate in reversed(lines):
        s = candidate.strip()
        if s:
            return f"pytest 退出码 {returncode}（{s[:80]}）"
    return f"pytest 退出码 {returncode}"


def classify_pytest_result(
    stdout: str,
    stderr: str,
    returncode: int,
    timed_out: bool,
    timeout: float,
) -> tuple[str, str]:
    """将 pytest 运行结果分类为 (status, detail)。"""
    if timed_out:
        return "timeout", f"超时（>{timeout:g}s）"
    if returncode == 0:
        return "missed", ""

    combined = stdout + ("\n" + stderr if stderr else "")
    detail = extract_failure_detail(stdout, stderr, returncode, False, timeout)

    is_collection_error = (
        "ERROR collecting" in combined
        or "during collection" in combined
        or (returncode in (2, 4, 5) and "FAILURES" not in combined)
    )
    if is_collection_error:
        return "invalid", detail

    excs = _extract_failure_exceptions(combined)
    if excs:
        if any(_is_assertion_exc(e) for e in excs):
            return "assertion", detail
        exc_label = excs[0]
        if exc_label not in detail:
            detail = f"{detail}（{exc_label}）"
        return "runtime", detail

    if _summary_indicates_assertion(combined):
        return "assertion", detail
    exc_name = _extract_last_exception_name(combined)
    if exc_name and exc_name not in detail:
        detail = f"{detail}（{exc_name}）"
    return "runtime", detail


def check_compile(mutated_text: str, filename: str) -> str | None:
    """应用变异后、跑测试前的编译检查；编译不过返回错误说明，通过返回 None。"""
    try:
        compile(mutated_text.encode("utf-8"), filename, "exec", dont_inherit=True)
    except SyntaxError as exc:
        loc = f"第 {exc.lineno} 行 " if exc.lineno else ""
        return f"编译失败（{loc}{type(exc).__name__}: {exc.msg}）"
    except ValueError as exc:
        return f"编译失败（{type(exc).__name__}: {exc}）"
    return None


def check_mutation_point(target_text: str, spec: MutationSpec) -> str | None:
    """检查改动点匹配次数；若不符返回原因说明，符合返回 None。"""
    if spec.find == "":
        return "find 为空字符串"
    if spec.count < 1:
        return f"期望次数 count={spec.count} 非法（必须 >= 1）"
    actual = target_text.count(spec.find)
    if actual != spec.count:
        return f"期望出现 {spec.count} 次，实际找到 {actual} 次"
    return None


def execute_single_mutation(
    root_dir: str,
    target_rel: str,
    target_text: str,
    tests_arg: str,
    spec: MutationSpec,
    timeout: float,
    fast_tests=None,
) -> MutationResult:
    """应用变异、先做编译检查，编译通过再在独立临时副本中运行 pytest 并分类。
    给了 fast_tests（一组跑得快的测试文件）时分两段：先只跑它们，抓到了（断言 / 运行时错误）就算抓到；
    没抓到的再跑完整的 tests_arg 确认。结论和直接跑完整测试一样（快的那组是完整测试的一部分），只是省时间。"""
    mutated_text = target_text.replace(spec.find, spec.replace)
    compile_err = check_compile(mutated_text, target_rel)
    if compile_err is not None:
        return MutationResult(spec=spec, status="invalid", detail=compile_err)

    with project_copy(root_dir) as work_dir:
        target_copy = os.path.join(work_dir, target_rel)
        if os.path.islink(target_copy):
            os.unlink(target_copy)
        elif os.path.exists(target_copy):
            with contextlib.suppress(OSError):
                os.chmod(target_copy, os.stat(target_copy).st_mode | stat.S_IWUSR)
        with open(target_copy, "w", encoding="utf-8", newline="") as f:
            f.write(mutated_text)

        if fast_tests:
            rc, stdout, stderr, timed_out = run_pytest(work_dir, fast_tests, timeout)
            status, detail = classify_pytest_result(stdout, stderr, rc, timed_out, timeout)
            if status in ("assertion", "runtime"):
                return MutationResult(spec=spec, status=status, detail=detail)
        rc, stdout, stderr, timed_out = run_pytest(work_dir, tests_arg, timeout)

    status, detail = classify_pytest_result(stdout, stderr, rc, timed_out, timeout)
    return MutationResult(spec=spec, status=status, detail=detail)


def format_result_line(result: MutationResult) -> str:
    if result.status == "assertion":
        return f"断言抓到 | {result.spec.name} | {result.detail}"
    if result.status == "runtime":
        return f"运行时错误 | {result.spec.name} | {result.detail}"
    if result.status == "invalid":
        return f"无效变异 | {result.spec.name} | {result.detail}"
    if result.status == "timeout":
        return f"超时 | {result.spec.name} | {result.detail}"
    if result.status == "missed":
        return f"漏掉 | {result.spec.name}"
    return f"改动点找不到 | {result.spec.name}（{result.detail}）"


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        prog="mutate.py",
        description="按变异清单逐处改坏目标文件并运行 pytest，检查测试能否抓到每处改动。",
    )
    parser.add_argument(
        "--mutations",
        required=True,
        help="变异清单 Python 文件路径（包含 MUTATIONS 列表，按当前工作目录解析）",
    )
    parser.add_argument(
        "--target",
        default="agyswap.py",
        help="被变异的目标文件路径（默认：agyswap.py）",
    )
    parser.add_argument(
        "--tests",
        default="tests/test_agyswap.py",
        help="传给 pytest 的测试路径（默认：tests/test_agyswap.py）",
    )
    parser.add_argument(
        "--fast-tests",
        default=None,
        help="可选：空格分开的一组跑得快的测试文件。每处变异先只跑它们，抓到就算；没抓到再跑 --tests 确认",
    )
    parser.add_argument(
        "--jobs",
        type=int,
        default=2,
        help="并发执行的工人数（默认：2）",
    )
    parser.add_argument(
        "--only",
        default=None,
        help="仅运行 name 包含该子串的变异项",
    )
    parser.add_argument(
        "--keep-going",
        action="store_true",
        help="遇到漏掉或改动点找不到时继续跑完剩余变异并完整汇总（默认已开启，保留此开关便于显式指定）",
    )
    parser.add_argument(
        "--timeout",
        type=float,
        default=DEFAULT_TIMEOUT,
        help=f"单个 pytest 运行超时秒数（默认：{int(DEFAULT_TIMEOUT)}）",
    )
    return parser


def main(argv: list[str] | None = None) -> int:
    parser = build_parser()
    args = parser.parse_args(argv)

    if args.jobs < 1:
        print(f"错误：--jobs 必须是大于等于 1 的整数，当前为 {args.jobs}", file=sys.stderr)
        return 2
    if args.timeout <= 0:
        print(f"错误：--timeout 必须大于 0，当前为 {args.timeout}", file=sys.stderr)
        return 2

    root_dir = os.path.abspath(os.getcwd())
    mutations_abs = os.path.abspath(args.mutations)

    try:
        target_rel = resolve_target_rel(root_dir, args.target)
        all_mutations = load_mutations(mutations_abs)
    except ConfigError as exc:
        print(f"错误：{exc}", file=sys.stderr)
        return 2

    if args.only is not None:
        selected = [m for m in all_mutations if args.only in m.name]
        if not selected:
            print(f"提示：没有匹配 --only {args.only!r} 的变异项（共 0 处），未执行测试。", file=sys.stderr)
            return 2
    else:
        selected = all_mutations
        if not selected:
            print("提示：变异清单 MUTATIONS 为空（共 0 处），未执行测试。", file=sys.stderr)
            return 2

    tests_arg = normalize_tests_arg(root_dir, args.tests)
    fast_tests = [normalize_tests_arg(root_dir, t) for t in args.fast_tests.split()] if args.fast_tests else None

    # 基线测试：未改动副本上必须先全过
    with project_copy(root_dir) as baseline_dir:
        base_rc, base_out, base_err, base_timed_out = run_pytest(baseline_dir, tests_arg, args.timeout)

    if base_timed_out or base_rc != 0:
        reason = f"超时（>{args.timeout:g}s）" if base_timed_out else f"退出码 {base_rc}"
        print(f"基线测试未通过（{reason}），放弃执行变异测试。", file=sys.stderr)
        if base_out.strip():
            print(base_out.rstrip(), file=sys.stderr)
        if base_err.strip():
            print(base_err.rstrip(), file=sys.stderr)
        return 2

    # 读取目标文件原文并预检每项改动点
    target_abs = os.path.join(os.path.realpath(root_dir), target_rel)
    try:
        with open(target_abs, encoding="utf-8", newline="") as f:
            target_text = f.read()
    except (OSError, UnicodeDecodeError) as exc:
        print(f"错误：读取目标文件 {args.target} 失败：{exc}", file=sys.stderr)
        return 2

    prechecked: dict[int, MutationResult] = {}
    to_run: list[tuple[int, MutationSpec]] = []
    for idx, spec in enumerate(selected):
        mismatch = check_mutation_point(target_text, spec)
        if mismatch is not None:
            prechecked[idx] = MutationResult(spec=spec, status="not_found", detail=mismatch)
        else:
            to_run.append((idx, spec))

    results: list[MutationResult] = []
    if to_run:
        with concurrent.futures.ThreadPoolExecutor(max_workers=args.jobs) as executor:
            future_map = {
                idx: executor.submit(
                    execute_single_mutation,
                    root_dir,
                    target_rel,
                    target_text,
                    tests_arg,
                    spec,
                    args.timeout,
                    fast_tests,
                )
                for idx, spec in to_run
            }
            for idx in range(len(selected)):
                result = prechecked[idx] if idx in prechecked else future_map[idx].result()
                results.append(result)
                print(format_result_line(result), flush=True)
    else:
        for idx in range(len(selected)):
            result = prechecked[idx]
            results.append(result)
            print(format_result_line(result), flush=True)

    assertions = [r for r in results if r.status == "assertion"]
    runtimes = [r for r in results if r.status == "runtime"]
    invalids = [r for r in results if r.status == "invalid"]
    timeouts = [r for r in results if r.status == "timeout"]
    missed = [r for r in results if r.status == "missed"]
    not_found = [r for r in results if r.status == "not_found"]

    if invalids:
        print(f"\n无效变异的项（共 {len(invalids)} 处）：")
        for r in invalids:
            print(f"  - {r.spec.name}（{r.detail}）")

    if timeouts:
        print(f"\n超时的项（共 {len(timeouts)} 处）：")
        for r in timeouts:
            print(f"  - {r.spec.name}（{r.detail}）")

    if not_found:
        print(f"\n改动点找不到的项（共 {len(not_found)} 处）：")
        for r in not_found:
            print(f"  - {r.spec.name}（{r.detail}）")

    if missed:
        missed_names = "、".join(r.spec.name for r in missed)
        missed_part = f"漏掉 {len(missed)} 处（{missed_names}）"
    else:
        missed_part = "漏掉 0 处"

    effective = len(assertions) + len(runtimes)
    print(
        f"汇总：共 {len(results)} 处，"
        f"断言抓到 {len(assertions)} 处，"
        f"运行时错误 {len(runtimes)} 处，"
        f"无效变异 {len(invalids)} 处，"
        f"超时 {len(timeouts)} 处，"
        f"{missed_part}，"
        f"改动点找不到 {len(not_found)} 处"
    )
    print(f"有效抓到：{effective} 处（断言抓到 {len(assertions)} + 运行时错误 {len(runtimes)}）")

    if missed or invalids or timeouts or not_found:
        return 1
    return 0


if __name__ == "__main__":
    sys.exit(main())
