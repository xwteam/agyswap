#!/usr/bin/env python3
"""统一改版本号：agyswap.py 里的 VERSION，和各语言 README 的版本徽章。

用法：python3 tools/set_version.py 0.5.2

发版顺序：先跑本脚本 → CHANGELOG.md 加一节 → 各语言 README「最近更新」表各加一行（各写各的语言）
        → 按脚本最后列出的清单，把别处写死的旧版本号改掉 → 跑测试 → 提交、打 tag。

做法：先把七个目标文件全部读进内存、算出改后的内容并逐个核对，任何一处对不上就什么都不改；
然后逐个替换，中途出错或被打断（Ctrl-C、SIGTERM）就用内存里的原文把已经换掉的文件换回去。
进程被强杀、断电时来不及换回，那种情况以 git 里的版本为准。
"""
from __future__ import annotations

import os
import re
import signal
import sys
import tempfile

ROOT = os.path.dirname(os.path.dirname(os.path.realpath(__file__)))
PROGRAM = "agyswap.py"
READMES = ("README.md",) + tuple(f"docs/{lang}/README.md" for lang in ("zh-CN", "zh-TW", "en", "ja", "ko"))
VER = r"[0-9]+\.[0-9]+\.[0-9]+"
VERSION_LINE = re.compile(rf'^VERSION = "({VER})"$', re.M)
BADGE = re.compile(rf"badge/version-v({VER})-")
LEFTOVER_SUFFIXES = (".py", ".md", ".json", ".service", ".bash")
LEFTOVER_SKIP_DIRS = {".git", "__pycache__", ".pytest_cache", "fixtures"}


class Refuse(Exception):
    """核对没过：什么都不改。"""


def plan(root: str, new: str) -> tuple[str, dict[str, tuple[bytes, bytes]]]:
    """读全部目标并算出改后的内容。返回（旧版本号，{相对路径: (原字节, 新字节)}）。"""
    seen: dict[str, str] = {}
    out: dict[str, tuple[bytes, bytes]] = {}
    old = None
    for rel in (PROGRAM,) + READMES:
        path = os.path.join(root, rel)
        if os.path.islink(path) or not os.path.isfile(path):
            raise Refuse(f"{rel} 不存在，或者不是普通文件（不接受符号链接）")
        real = os.path.realpath(path)
        if os.path.dirname(real) != os.path.realpath(os.path.dirname(path)) or real in seen:
            raise Refuse(f"{rel} 和 {seen.get(real, '别的路径')} 指向同一个文件，或者所在目录是别的目录的别名")
        seen[real] = rel
        with open(path, "rb") as f:
            raw = f.read()
        try:
            text = raw.decode("utf-8")
        except UnicodeDecodeError:
            raise Refuse(f"{rel} 不是 UTF-8 文本") from None
        pattern = VERSION_LINE if rel == PROGRAM else BADGE
        found = pattern.findall(text)
        what = "VERSION 行" if rel == PROGRAM else "版本徽章"
        if len(found) != 1:
            raise Refuse(f"{rel} 里的{what}应该恰好一处，实际 {len(found)} 处")
        if old is None:
            old = found[0]
        elif found[0] != old:
            raise Refuse(f"{rel} 的{what}是 {found[0]}，和 {PROGRAM} 的 {old} 对不上，先弄清楚再改")
        m = pattern.search(text)
        changed = text[:m.start(1)] + new + text[m.end(1):]      # 只换这一处，别的字节原样
        if pattern.findall(changed) != [new]:
            raise Refuse(f"{rel} 改后的{what}不对")
        out[rel] = (raw, changed.encode("utf-8"))
    return old, out


def _replace(path: str, data: bytes) -> None:
    """在同一个目录里写临时文件再原子换上去，保留原来的权限。"""
    mode = os.stat(path).st_mode & 0o7777
    fd, tmp = tempfile.mkstemp(prefix=".set-version-", dir=os.path.dirname(path))
    try:
        with os.fdopen(fd, "wb") as f:
            f.write(data)
            f.flush()
            os.fsync(f.fileno())
        os.chmod(tmp, mode)
        os.replace(tmp, path)
    except BaseException:
        try:
            os.unlink(tmp)
        except OSError:
            pass
        raise


def apply(root: str, files: dict[str, tuple[bytes, bytes]]) -> None:
    """逐个替换；出错或被打断就把已经动过的文件按内存里的原文换回去，再把原来的异常抛出去。"""
    touched: list[str] = []
    try:
        for rel, (_old, new) in files.items():
            touched.append(rel)          # 先登记再动：换到一半被打断也会把它换回去
            _replace(os.path.join(root, rel), new)
    except BaseException:
        failed = []
        for rel in touched:
            path = os.path.join(root, rel)
            try:
                with open(path, "rb") as f:
                    if f.read() == files[rel][0]:
                        continue
                _replace(path, files[rel][0])
            except BaseException:
                failed.append(rel)
        if failed:
            print("出错了，而且这些文件没能换回原样，请对照 git 里的版本检查：" + "、".join(failed), file=sys.stderr)
        else:
            print("出错了，已经把动过的文件都换回原样，什么都没改。", file=sys.stderr)
        raise


def leftovers(root: str, old: str) -> list[str]:
    """别处还写着旧版本号的行（更新日志和测试素材不算）。"""
    hits = []
    for dirpath, dirnames, filenames in os.walk(root):
        dirnames[:] = sorted(d for d in dirnames if d not in LEFTOVER_SKIP_DIRS)
        for name in sorted(filenames):
            rel = os.path.relpath(os.path.join(dirpath, name), root)
            if not name.endswith(LEFTOVER_SUFFIXES) or rel == "CHANGELOG.md":
                continue
            with open(os.path.join(dirpath, name), encoding="utf-8", errors="replace") as f:
                for n, line in enumerate(f, 1):
                    if old in line:
                        hits.append(f"./{rel}:{n}:{line.rstrip()}")
    return hits


def main(argv: list[str], root: str = ROOT) -> int:
    if len(argv) != 1 or not re.fullmatch(VER, argv[0]):
        print("用法：python3 tools/set_version.py X.Y.Z（只接受一个参数）", file=sys.stderr)
        return 2
    new = argv[0]
    try:
        old, files = plan(root, new)
    except (Refuse, OSError) as e:
        print(f"{e}；什么都没改", file=sys.stderr)
        return 1

    def stop(signum, _frame):
        raise KeyboardInterrupt(f"收到信号 {signum}")

    previous = {s: signal.signal(s, stop) for s in (signal.SIGINT, signal.SIGTERM)}
    try:
        apply(root, files)
    except KeyboardInterrupt:
        return 130
    except OSError as e:
        print(f"原因：{e}", file=sys.stderr)
        return 1
    finally:
        for s, h in previous.items():
            signal.signal(s, h)
    print(f"版本号 {old} → {new}，已改：{' '.join(files)}")
    if old != new:
        print(f"\n下面这些地方还写着 {old}（讲历史的保留，其余的手动改；CHANGELOG.md 和 tests/fixtures 不在此列）：")
        hits = leftovers(root, old)
        print("\n".join(hits) if hits else "（没有）")
    return 0


if __name__ == "__main__":
    sys.exit(main(sys.argv[1:]))
