"""子进程硬退出故障注入工具。

用于在独立子进程中加载目标模块（默认仓库根目录下的 agyswap.py），
并在指定函数的第 nth 次调用之前（before）或正常返回之后（after）
直接调用 os._exit(exit_code) 模拟突然断电 / SIGKILL 式的硬崩溃。
"""
from __future__ import annotations

import functools
import importlib.util
import json
import os
import signal
import subprocess
import sys
import threading

DEFAULT_AGYSWAP_PATH = os.path.abspath(
    os.path.join(os.path.dirname(os.path.abspath(__file__)), "..", "agyswap.py")
)

_CHILD_FLAG = "--crashkit-child"

_EXC_MAP = {
    "AttributeError": AttributeError,
    "ValueError": ValueError,
    "FileNotFoundError": FileNotFoundError,
    "TypeError": TypeError,
    "ImportError": ImportError,
    "ModuleNotFoundError": ModuleNotFoundError,
    "SyntaxError": SyntaxError,
    "OSError": OSError,
}


_OS_EXIT = os._exit
_OS_CLOSE = os.close


def _hard_exit(code: int) -> None:
    for stream in (sys.stdout, sys.stderr):
        if stream is not None:
            try:
                stream.flush()
            except Exception:
                pass
    _OS_EXIT(code)


def _args_match(args: tuple, match: str | None) -> bool:
    if match is None:
        return True
    for arg in args:
        if isinstance(arg, str):
            if match in arg:
                return True
        elif isinstance(arg, os.PathLike):
            path_val = os.fspath(arg)
            if isinstance(path_val, str) and match in path_val:
                return True
    return False


def _write_all(fd: int, data: bytes) -> None:
    view = memoryview(data)
    while view:
        written = os.write(fd, view)
        view = view[written:]


def _report_and_exit(err_fd: int, exc_name: str, msg: str) -> None:
    payload = json.dumps({"exc": exc_name, "msg": msg}, ensure_ascii=False).encode("utf-8")
    try:
        _write_all(err_fd, payload)
    finally:
        try:
            os.close(err_fd)
        except OSError:
            pass
    os._exit(2)


def _raise_child_error(raw: bytes) -> None:
    try:
        info = json.loads(raw.decode("utf-8"))
        exc_name = info.get("exc", "RuntimeError")
        msg = info.get("msg", "")
    except Exception:
        raise RuntimeError(f"子进程初始化失败：{raw.decode('utf-8', errors='replace')}") from None
    exc_cls = _EXC_MAP.get(exc_name, RuntimeError)
    raise exc_cls(msg)


def _child_main(err_fd: int, payload: dict) -> None:
    target_path = payload["target_path"]
    func_name = payload["func"]
    nth = payload["nth"]
    when = payload["when"]
    exit_code = payload["exit_code"]
    match = payload["match"]
    child_argv = list(payload["argv"])

    stem = os.path.splitext(os.path.basename(target_path))[0]
    if stem.isidentifier() and stem not in sys.modules:
        module_name = stem
    else:
        module_name = f"_crashkit_target_{os.getpid()}"

    spec = importlib.util.spec_from_file_location(module_name, target_path)
    if spec is None or spec.loader is None:
        _report_and_exit(err_fd, "ValueError", f"无法按路径加载模块：{target_path}")

    mod = importlib.util.module_from_spec(spec)
    sys.modules[module_name] = mod
    try:
        spec.loader.exec_module(mod)
    except BaseException as exc:
        sys.modules.pop(module_name, None)
        _report_and_exit(
            err_fd,
            type(exc).__name__,
            f"加载模块 {target_path} 失败：{type(exc).__name__}: {exc}",
        )

    parts = func_name.split(".")
    parent = mod
    for part in parts[:-1]:
        try:
            parent = getattr(parent, part)
        except AttributeError:
            _report_and_exit(
                err_fd,
                "AttributeError",
                f"模块 {target_path} 中解析 {func_name!r} 时不存在属性 {part!r}",
            )
    attr_name = parts[-1]
    try:
        orig_func = getattr(parent, attr_name)
    except AttributeError:
        _report_and_exit(
            err_fd,
            "AttributeError",
            f"模块 {target_path} 中不存在函数 {func_name!r}",
        )

    if not callable(orig_func):
        _report_and_exit(
            err_fd,
            "ValueError",
            f"模块 {target_path} 中的属性 {func_name!r} 不可调用（类型为 {type(orig_func).__name__}）",
        )

    try:
        main_attr = getattr(mod, "main")
    except AttributeError:
        _report_and_exit(
            err_fd,
            "AttributeError",
            f"模块 {target_path} 中不存在入口函数 'main'",
        )

    if not callable(main_attr):
        _report_and_exit(
            err_fd,
            "ValueError",
            f"模块 {target_path} 中的属性 'main' 不可调用（类型为 {type(main_attr).__name__}）",
        )

    lock = threading.Lock()
    hits = 0
    match_path = payload["match_path"]
    # 同目录的多个文件会交替写删。目录同步只归给本线程刚刚替换或拿走的具体文件。
    changed = threading.local()
    if match_path is not None and func_name == "_fsync_dir":
        replace, unlink = os.replace, os.unlink

        @functools.wraps(replace)
        def track_replace(src, dst, **kwargs):
            result = replace(src, dst, **kwargs)
            changed.path = os.fspath(dst)
            return result

        @functools.wraps(unlink)
        def track_unlink(path, **kwargs):
            result = unlink(path, **kwargs)
            changed.path = os.fspath(path)
            return result

        os.replace, os.unlink = track_replace, track_unlink

    def matches(args):
        if match_path is None:
            return _args_match(args, match)
        if func_name == "_fsync_dir":
            dst = getattr(changed, "path", None)
            changed.path = None
            return dst == match_path and os.fspath(args[0]) == os.path.dirname(match_path)
        if func_name == "_run_ops":
            home, ops = args[:2]
            return len(ops) == 1 and os.path.join(home, ops[0][0]) == match_path
        return os.fspath(args[1 if func_name == "os.replace" else 0]) == match_path

    def interrupt():
        if payload["sigterm"]:
            signal.raise_signal(signal.SIGTERM)
        else:
            _hard_exit(exit_code)

    @functools.wraps(orig_func)
    def _wrapped(*args, **kwargs):
        nonlocal hits
        if matches(args):
            with lock:
                hits += 1
                call_index = hits
            if when == "before" and call_index == nth:
                interrupt()
            result = orig_func(*args, **kwargs)
            if when == "after" and call_index == nth:
                interrupt()
            return result
        return orig_func(*args, **kwargs)

    try:
        setattr(parent, attr_name, _wrapped)
    except BaseException as exc:
        _report_and_exit(
            err_fd,
            type(exc).__name__,
            f"无法替换模块 {target_path} 中的属性 {func_name!r}：{type(exc).__name__}: {exc}",
        )

    # 加载与包装全部完成，进入被测 main 前关闭错误回传管道，避免向被测进程或其子进程泄漏 fd
    _OS_CLOSE(err_fd)

    sys.argv = [target_path, *child_argv]
    main_fn = getattr(mod, "main")
    rc = main_fn(list(child_argv))
    if rc is None:
        sys.exit(0)
    sys.exit(rc)


def run_and_exit_at(
    argv,
    env,
    func,
    nth=1,
    when="before",
    stdin="",
    exit_code=77,
    agyswap_path=None,
    timeout=120,
    match=None,
    match_path=None,
    sigterm=False,
):
    """在子进程里加载 agyswap.py（默认是 tests 上一级目录的 agyswap.py），
    match 仍按子串匹配；match_path 则精确匹配操作路径（replace 看目的地，_run_ops 看单步路径，
    _fsync_dir 看刚刚替换或删除的文件及其父目录）。nth 只数匹配的调用。
    把模块里名为 func 的函数包一层：第 nth 次被调用时，when="before" 就在调用原函数之前、
    when="after" 就在原函数正常返回之后，立刻 os._exit(exit_code)。sigterm=True 时改为发真实 SIGTERM。
    然后执行 agyswap.main(argv)。
    没走到那一次调用就正常结束。返回 subprocess.CompletedProcess（text=True，带 stdout/stderr）。
    """
    if isinstance(argv, (str, bytes)):
        raise TypeError("argv 必须是参数序列，不能直接传单个字符串或字节串")
    argv_list = []
    for item in argv:
        if isinstance(item, os.PathLike):
            item = os.fspath(item)
        if not isinstance(item, str):
            raise TypeError(f"argv 中的元素必须是字符串，收到：{type(item).__name__}")
        argv_list.append(item)

    if not isinstance(func, str) or not func or any(not p for p in func.split(".")):
        raise ValueError(f"func 必须是非空字符串或点分属性路径，收到：{func!r}")
    if isinstance(nth, bool) or not isinstance(nth, int) or nth < 1:
        raise ValueError(f"nth 必须是 >= 1 的整数，收到：{nth!r}")
    if not isinstance(when, str) or when not in ("before", "after"):
        raise ValueError(f"when 只能是 'before' 或 'after'，收到：{when!r}")
    if isinstance(exit_code, bool) or not isinstance(exit_code, int) or not (0 <= exit_code <= 255):
        raise ValueError(f"exit_code 必须是 0..255 的整数，收到：{exit_code!r}")
    if match is not None and not isinstance(match, str):
        raise ValueError(f"match 必须是字符串或 None，收到：{match!r}")
    if match_path is not None:
        if match is not None:
            raise ValueError("match 与 match_path 不能同时指定")
        match_path = os.fsdecode(match_path)
    if stdin is not None and not isinstance(stdin, str):
        raise TypeError(f"stdin 必须是字符串或 None，收到：{type(stdin).__name__}")

    if agyswap_path is None:
        target_path = DEFAULT_AGYSWAP_PATH
    else:
        target_path = os.path.abspath(os.fspath(agyswap_path))

    if not os.path.isfile(target_path):
        raise FileNotFoundError(f"找不到模块文件：{target_path}")

    payload = {
        "target_path": target_path,
        "argv": argv_list,
        "func": func,
        "nth": nth,
        "when": when,
        "exit_code": exit_code,
        "match": match,
        "match_path": match_path,
        "sigterm": sigterm,
    }

    r_fd, w_fd = os.pipe()
    err_bytes = b""
    try:
        cmd = [
            sys.executable,
            os.path.abspath(__file__),
            _CHILD_FLAG,
            str(w_fd),
            json.dumps(payload, ensure_ascii=False),
        ]
        try:
            proc = subprocess.run(
                cmd,
                input=stdin,
                capture_output=True,
                text=True,
                env=env,
                timeout=timeout,
                pass_fds=(w_fd,),
                shell=False,
            )
        finally:
            os.close(w_fd)
            w_fd = -1
        with os.fdopen(r_fd, "rb") as rf:
            r_fd = -1
            err_bytes = rf.read()
    finally:
        if w_fd != -1:
            os.close(w_fd)
        if r_fd != -1:
            os.close(r_fd)

    if err_bytes:
        _raise_child_error(err_bytes)
    return proc


if __name__ == "__main__":
    if len(sys.argv) == 4 and sys.argv[1] == _CHILD_FLAG:
        _child_main(int(sys.argv[2]), json.loads(sys.argv[3]))
    else:
        sys.stderr.write("crashkit.py 仅供测试模块导入调用 run_and_exit_at()，不直接运行。\n")
        sys.exit(2)
