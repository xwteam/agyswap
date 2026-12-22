#!/usr/bin/env python3
"""agyswap：给 agy（Antigravity CLI）切换 Google 账号，额度快用完时可以自动换号。

原理：在没有桌面钥匙串的 Linux 上，agy 把登录存成文件（见 KNOWN_FILES）。agyswap 把每个
账号的这组文件原样存进账号池，切号就是把选中账号的那组文件放回去、把别的号的拿走。

agyswap 自己不访问网络。额度数字来自 agy 自带的 `agy usage --json`（查询不耗额度）；
查「没在用的号」时，把它的登录放进一个临时目录、让 agy 在那里查，不碰当前登录。
加新号也是在临时目录里跑 `agy login --no-browser`，所以不用 /logout。

几条贯穿全文的规矩（都是审查里踩出来的）：
- 「同一个邮箱」不等于「同一次登录」。只有刷新令牌相同，才把现场那份当成池里那份的新版本；
  否则两份都留着，绝不互相覆盖。
- agy 和别的会话随时可能改登录文件。每次调用 agy 前后都重新看一眼现场，变了就放弃，
  不把结果记到错的号上，也不去覆盖不认识的登录。
- 登录文件读不全（读失败、太大、不是普通文件）时，一律不做任何会改动的事。
- 切号先写一份切换记录再动文件；中途出任何事都恢复到切换前，硬崩溃则下次运行时恢复。
"""
from __future__ import annotations

import argparse
import base64
import contextlib
import datetime as dt
import fcntl
import hashlib
import json
import os
import re
import shutil
import signal
import stat
import subprocess
import sys
import tempfile
import time
import unicodedata

VERSION = "0.3.0"
BJT = dt.timezone(dt.timedelta(hours=8))
AUTH_DIR = ".gemini/antigravity-cli"
CONF_DIR = ".config/antigravity"
# 令牌文件：老登录 / 新版登录。一个号的登录至少要有其中一个。
TOKEN_FILES = (AUTH_DIR + "/antigravity-oauth-token", AUTH_DIR + "/antigravity-oauth-token-unified")
# 附属文件：单独存在不算登录。
AUX_FILES = (AUTH_DIR + "/antigravity-oauth-token-unified-session", CONF_DIR + "/credential-user-scope")
KNOWN_FILES = TOKEN_FILES + AUX_FILES
INSTALL_ID = AUTH_DIR + "/installation_id"
MAX_AUTH_FILE = 256 * 1024
# 这些环境变量可能让 agy 把配置放到别处，agyswap 只认默认位置
REDIRECT_VARS = ("GEMINI_HOME", "ANTIGRAVITY_APP_DATA_DIR", "ANTIGRAVITY_CONFIG_REL_DIR", "ANTIGRAVITY_GEMINI_DIR")
BUCKETS = [
    ("gemini-5h", "Gemini 5h"),
    ("gemini-weekly", "Gemini 周"),
    ("3p-5h", "Claude/GPT 5h"),
    ("3p-weekly", "Claude/GPT 周"),
]
# 只有出现这些明确说法，才认定「这个登录本身不能用了」。网络、超时之类一律不算。
AUTH_PATTERNS = [re.compile(p, re.I) for p in (
    r"\binvalid_grant\b",
    r"\bunauthenticated\b",
    r"\bnot (?:signed|logged) in",
    r"\bplease (?:sign|log) in\b",
    r"\b(?:sign|log) in again\b",
    r"expired or revoked",
    r"\b401\b[^\n]{0,40}\bunauthorized\b",
    r"\bunauthorized\b[^\n]{0,40}\b401\b",
)]
SECRET_RE = re.compile(r"(ya29\.[\w.\-]+|1//[\w\-]+|eyJ[\w\-]+\.[\w\-]+\.[\w\-]+)")
CONFIG_DEFAULTS = {"threshold": 5, "interval": 300, "others_ttl": 900, "min_dwell": 600,
                   "broken_retry": 21600, "scope": "gemini"}
CONFIG_RANGES = {"threshold": (0, 99), "interval": (60, 86400), "others_ttl": (0, 604800),
                 "min_dwell": (0, 604800), "broken_retry": (60, 604800)}
CONFIG_HELP = {
    "threshold": "当前号剩余额度低于等于这个百分比就换号（0-99）",
    "interval": "每隔多少秒查一次当前号额度（至少 60）",
    "others_ttl": "别的号多少秒内查过就不重查",
    "min_dwell": "换号后至少过多少秒才允许再换",
    "broken_retry": "登录失效的号每隔多少秒再试一次",
    "scope": "看哪些额度：gemini（只看 Gemini）或 all（连 Claude/GPT 一起看）",
}


class SwapError(Exception):
    pass


class Aborted(SwapError):
    """还没动任何登录文件就放弃了。"""


class _VerifyFailed(Exception):
    def __init__(self, reason: str, broken: bool):
        super().__init__(reason)
        self.reason = reason
        self.broken = broken


# ---------------------------------------------------------------- 路径

def home() -> str:
    return os.environ.get("HOME") or os.path.expanduser("~")


def data_dir() -> str:
    d = os.environ.get("AGYSWAP_DIR")
    if d:
        return d
    base = os.environ.get("XDG_DATA_HOME") or os.path.join(home(), ".local", "share")
    return os.path.join(base, "agyswap")


def pool_path() -> str:
    return os.path.join(data_dir(), "accounts.json")


def config_path() -> str:
    return os.path.join(data_dir(), "config.json")


def journal_path() -> str:
    return os.path.join(data_dir(), "switch-journal.json")


def pause_path() -> str:
    return os.path.join(data_dir(), "paused")


def agy_bin() -> str:
    b = os.environ.get("AGYSWAP_AGY")
    if b:
        return b
    found = shutil.which("agy")
    if found:
        return found
    cand = os.path.join(home(), ".local", "bin", "agy")
    if os.path.exists(cand):
        return cand
    raise SwapError("找不到 agy 程序")


def check_env() -> None:
    hit = [v for v in REDIRECT_VARS if os.environ.get(v)]
    if hit:
        raise SwapError(f"环境里设了 {'、'.join(hit)}，agy 的登录可能不在默认位置，agyswap 不敢动")


# ---------------------------------------------------------------- 文件

def ensure_private_dir(path: str) -> None:
    os.makedirs(path, mode=0o700, exist_ok=True)
    os.chmod(path, 0o700)


def atomic_write(path: str, data: str | bytes) -> None:
    """同目录临时文件写好、落盘，再一次性换上去；权限固定 0600。"""
    if isinstance(data, str):
        data = data.encode("utf-8")
    d = os.path.dirname(path)
    os.makedirs(d, mode=0o700, exist_ok=True)
    fd, tmp = tempfile.mkstemp(prefix=".agyswap-", dir=d)
    try:
        os.fchmod(fd, 0o600)
        with os.fdopen(fd, "wb") as f:
            f.write(data)
            f.flush()
            os.fsync(f.fileno())
        os.replace(tmp, path)
    except BaseException:
        with contextlib.suppress(FileNotFoundError):
            os.unlink(tmp)
        raise
    dfd = os.open(d, os.O_RDONLY)
    try:
        os.fsync(dfd)
    finally:
        os.close(dfd)


@contextlib.contextmanager
def pool_lock():
    ensure_private_dir(data_dir())
    fd = os.open(os.path.join(data_dir(), ".lock"), os.O_RDWR | os.O_CREAT, 0o600)
    try:
        fcntl.flock(fd, fcntl.LOCK_EX)
        yield
    finally:
        os.close(fd)


def load_pool() -> dict:
    p = pool_path()
    try:
        with open(p, encoding="utf-8") as f:
            data = json.load(f)
    except FileNotFoundError:
        return {"version": 3, "accounts": []}
    except ValueError as e:
        raise SwapError(f"账号池文件 {p} 坏了（{e}），先别动它") from e
    if not isinstance(data, dict) or not isinstance(data.get("accounts"), list):
        raise SwapError(f"账号池文件 {p} 格式不对")
    for a in data["accounts"]:
        if not isinstance(a, dict) or not isinstance(a.get("email"), str):
            raise SwapError(f"账号池文件 {p} 里有一条看不懂的记录")
        if "files" not in a and "credential" in a:  # 0.1 的格式：只有一个 credential 字符串
            a["files"] = {TOKEN_FILES[0]: a.pop("credential")}
        files = a.get("files")
        if not isinstance(files, dict):
            raise SwapError(f"账号池里 {a['email']} 没有登录文件")
        a["files"] = {k: v for k, v in files.items() if k in KNOWN_FILES}
    data["version"] = 3
    return data


def save_pool(pool: dict) -> None:
    ensure_private_dir(data_dir())
    atomic_write(pool_path(), json.dumps(pool, ensure_ascii=False, indent=2) + "\n")


def validate_config(key: str, value):
    if key not in CONFIG_DEFAULTS:
        raise SwapError(f"没有 {key} 这个配置项，可用的：{'、'.join(CONFIG_DEFAULTS)}")
    if key == "scope":
        if value not in ("gemini", "all"):
            raise SwapError("scope 只能是 gemini 或 all")
        return value
    if isinstance(value, bool):
        raise SwapError(f"{key} 要填整数")
    try:
        val = int(value)
    except (TypeError, ValueError):
        raise SwapError(f"{key} 要填整数") from None
    lo, hi = CONFIG_RANGES[key]
    if not lo <= val <= hi:
        raise SwapError(f"{key} 要在 {lo} 到 {hi} 之间")
    return val


def load_config() -> tuple[dict, list[str]]:
    """返回 (配置, 问题说明)。配置文件里不合法的项用默认值顶上，不让常驻服务因此退出。"""
    cfg = dict(CONFIG_DEFAULTS)
    problems = []
    try:
        with open(config_path(), encoding="utf-8") as f:
            user = json.load(f)
    except FileNotFoundError:
        return cfg, problems
    except (ValueError, OSError) as e:
        return cfg, [f"配置文件读不了（{e}），先按默认值来"]
    if not isinstance(user, dict):
        return cfg, ["配置文件格式不对，先按默认值来"]
    for k, v in user.items():
        if k not in CONFIG_DEFAULTS:
            continue
        try:
            cfg[k] = validate_config(k, v)
        except SwapError as e:
            problems.append(f"配置 {k}={v!r} 不合法（{e}），先按默认值 {CONFIG_DEFAULTS[k]} 来")
    return cfg, problems


# ---------------------------------------------------------------- 登录文件

class Snap:
    """某个 HOME 里 agy 登录文件的一次快照。"""
    __slots__ = ("files", "problems", "strangers")

    def __init__(self):
        self.files: dict = {}      # {相对路径: 内容}
        self.problems: list = []   # 读不全的文件；非空时不能做任何会改动的事
        self.strangers: list = []  # 名字像登录文件、但 agyswap 不认识的；只提醒，不碰


def snapshot(h: str | None = None) -> Snap:
    h = h or home()
    s = Snap()
    for rel in KNOWN_FILES:
        p = os.path.join(h, rel)
        try:
            st = os.lstat(p)
        except (FileNotFoundError, NotADirectoryError):
            continue
        except OSError as e:
            s.problems.append(f"{rel}（{e.strerror or e}）")
            continue
        if not stat.S_ISREG(st.st_mode):
            s.problems.append(f"{rel}（不是普通文件）")
            continue
        if st.st_size > MAX_AUTH_FILE:
            s.problems.append(f"{rel}（大得不正常）")
            continue
        try:
            with open(p, "rb") as f:
                data = f.read()
        except OSError as e:
            s.problems.append(f"{rel}（{e.strerror or e}）")
            continue
        try:
            s.files[rel] = data.decode("utf-8")
        except UnicodeDecodeError:
            s.files[rel] = {"b64": base64.b64encode(data).decode("ascii")}
    d = os.path.join(h, AUTH_DIR)
    try:
        names = os.listdir(d)
    except (FileNotFoundError, NotADirectoryError):
        names = []
    except OSError as e:
        s.problems.append(f"{AUTH_DIR}（{e.strerror or e}）")
        names = []
    known = {os.path.basename(r) for r in KNOWN_FILES if r.startswith(AUTH_DIR + "/")}
    for n in sorted(names):
        if "oauth-token" in n and n not in known and not n.startswith(("mcp-", ".agyswap-")):
            s.strangers.append(n)
    return s


def _content_bytes(c) -> bytes:
    if isinstance(c, dict) and "b64" in c:
        return base64.b64decode(c["b64"])
    return str(c).encode("utf-8")


def apply_exact(h: str, files: dict) -> None:
    """让 h 里的登录文件正好等于 files：先放入，再拿走多出来的。只碰 KNOWN_FILES。"""
    for rel in files:
        if rel not in KNOWN_FILES:
            raise SwapError(f"不认识的登录文件路径：{rel}")
    for rel, content in files.items():
        atomic_write(os.path.join(h, rel), _content_bytes(content))
    for rel in KNOWN_FILES:
        if rel not in files:
            with contextlib.suppress(FileNotFoundError, NotADirectoryError):
                os.unlink(os.path.join(h, rel))


def _parse_time(s) -> dt.datetime | None:
    if not isinstance(s, str) or not s or s.startswith("0001-"):
        return None
    try:
        # agy 写的时间带 9 位小数，Python 只认 6 位
        t = dt.datetime.fromisoformat(re.sub(r"(\.\d{6})\d+", r"\1", s.replace("Z", "+00:00")))
    except ValueError:
        return None
    return t if t.tzinfo else t.replace(tzinfo=dt.timezone.utc)


def _tok(content) -> dict | None:
    """解析一个令牌文件；解析不了返回 None。"""
    if not isinstance(content, str):
        return None
    try:
        c = json.loads(content)
    except ValueError:
        return None
    if not isinstance(c, dict):
        return None
    tok = c.get("token") if isinstance(c.get("token"), dict) else {}
    email = c.get("id_token_email") if isinstance(c.get("id_token_email"), str) else None
    if not (email and email.strip()):
        email = None
        for idt in (c.get("id_token"), tok.get("id_token")):
            if isinstance(idt, str) and idt.count(".") == 2:
                payload = idt.split(".")[1]
                try:
                    claims = json.loads(base64.urlsafe_b64decode(payload + "=" * (-len(payload) % 4)))
                except (ValueError, TypeError):
                    continue
                if isinstance(claims, dict) and isinstance(claims.get("email"), str):
                    email = claims["email"]
                    break
    refresh = tok.get("refresh_token") if isinstance(tok.get("refresh_token"), str) else None
    access = tok.get("access_token") if isinstance(tok.get("access_token"), str) else None
    return {"email": email.strip() if email else None, "refresh": refresh or None, "access": access or None,
            "expiry": _parse_time(tok.get("expiry"))}


def ident(files: dict) -> tuple[str, str | None]:
    """这组文件是什么状态：none 没登录 / ok 一个号 / unknown 认不出 / mixed 两个号的文件混在一起。"""
    toks = [_tok(files[rel]) for rel in TOKEN_FILES if rel in files]
    if not toks:
        return "none", None
    if any(t is None or not t["email"] or not (t["refresh"] or t["access"]) for t in toks):
        return "unknown", None
    if len({t["email"].lower() for t in toks}) > 1:
        return "mixed", None
    return "ok", toks[0]["email"]


def _secrets(files: dict) -> frozenset:
    """这组文件里用来认「是哪一次登录」的东西：各令牌文件的刷新令牌（没有就用访问令牌）。"""
    out = set()
    for rel in TOKEN_FILES:
        if rel not in files:
            continue
        t = _tok(files[rel])
        if t and (t["refresh"] or t["access"]):
            out.add(t["refresh"] or "access:" + t["access"])
        else:
            out.add("raw:" + hashlib.sha256(_content_bytes(files[rel])).hexdigest())
    return frozenset(out)


def login_key(files: dict) -> frozenset:
    out = set()
    for rel in TOKEN_FILES:
        if rel in files:
            out.add((rel, next(iter(_secrets({rel: files[rel]})))))
    return frozenset(out)


def same_login(a: dict, b: dict) -> bool:
    """是不是同一次登录（令牌文件相同、刷新令牌相同；访问令牌和过期时间可以不同）。"""
    ka = login_key(a)
    return bool(ka) and ka == login_key(b)


def _expiry(files: dict) -> dt.datetime | None:
    best = None
    for rel in TOKEN_FILES:
        t = _tok(files[rel]) if rel in files else None
        if t and t["expiry"] and (best is None or t["expiry"] > best):
            best = t["expiry"]
    return best


def fresher(a: dict, b: dict) -> dict:
    """同一次登录的两个版本里更新的那个；分不出来取 a。"""
    ea, eb = _expiry(a), _expiry(b)
    if eb and (ea is None or eb > ea):
        return b
    return a


def absorb(acc: dict, live_files: dict) -> bool:
    """现场那份和池里是同一次登录时，把更新的版本留在池里（现场的过期时间确实更晚才换）。
    不是同一次登录就不动池。"""
    if not same_login(acc["files"], live_files):
        return False
    acc["files"] = dict(fresher(acc["files"], live_files))
    return True


def has_refresh_token(files: dict) -> bool:
    return any((_tok(files[rel]) or {}).get("refresh") for rel in TOKEN_FILES if rel in files)


def find_index(pool: dict, email: str | None) -> int:
    if not email:
        return -1
    for i, a in enumerate(pool["accounts"]):
        if a.get("email", "").lower() == email.lower():
            return i
    return -1


def now_utc() -> dt.datetime:
    return dt.datetime.now(dt.timezone.utc)


def now_iso() -> str:
    return now_utc().isoformat(timespec="seconds")


def _age(at: str | None, now: dt.datetime) -> float | None:
    t = _parse_time(at)
    return (now - t).total_seconds() if t else None


def backup_files(files: dict, why: str) -> str:
    """把一组登录文件另存成不会被覆盖的备份，返回路径。"""
    ensure_private_dir(data_dir())
    stamp = dt.datetime.now(BJT).strftime("%Y%m%d-%H%M%S")
    fd, path = tempfile.mkstemp(prefix=f"replaced-{stamp}-", suffix=".json", dir=data_dir())
    with os.fdopen(fd, "w", encoding="utf-8") as f:
        json.dump({"why": why, "saved_at": now_iso(), "files": files}, f, ensure_ascii=False, indent=2)
        f.flush()
        os.fsync(f.fileno())
    return path


def resolve(pool: dict, target: str, current: int, exact_only: bool = False) -> int:
    accounts = pool["accounts"]
    n = len(accounts)
    if n == 0:
        raise SwapError("账号池是空的：先 `agyswap save` 存当前号，或 `agyswap add` 登录新号")
    t = (target or "").strip()
    if not t:
        raise SwapError("没写要哪个账号：给编号、完整邮箱或邮箱里的一段")
    if t.lower() in ("next", "下一个") and not exact_only:
        return (current + 1) % n if current >= 0 else 0
    if t.isdigit():
        k = int(t)
        if 1 <= k <= n:
            return k - 1
        raise SwapError(f"没有第 {k} 个账号，池里一共 {n} 个")
    tl = t.lower()
    exact = [i for i, a in enumerate(accounts) if a["email"].lower() == tl]
    if exact:
        return exact[0]
    if exact_only:
        raise SwapError(f"池里没有 {t} 这个账号；这个操作要写编号或完整邮箱")
    hits = [i for i, a in enumerate(accounts) if tl in a["email"].lower()]
    if len(hits) == 1:
        return hits[0]
    if not hits:
        raise SwapError(f"池里没有包含「{t}」的账号，`agyswap` 看列表")
    names = "、".join(f"#{i + 1} {accounts[i]['email']}" for i in hits)
    raise SwapError(f"「{t}」匹配到多个账号：{names}；写具体些或用编号")


# ---------------------------------------------------------------- 调 agy

def agy_env(h: str | None = None) -> dict:
    env = dict(os.environ)
    env["AGY_CLI_DISABLE_AUTO_UPDATE"] = "1"
    if h:
        env["HOME"] = h
        for k in ("XDG_CONFIG_HOME", "XDG_DATA_HOME", "XDG_CACHE_HOME", "XDG_STATE_HOME") + REDIRECT_VARS:
            env.pop(k, None)
    return env


def _redact(msg: str) -> str:
    return SECRET_RE.sub("[已隐藏]", msg or "")


def _run_agy(args: list[str], h: str | None = None, timeout: int = 90) -> subprocess.CompletedProcess:
    ensure_private_dir(data_dir())
    return subprocess.run([agy_bin(), *args], env=agy_env(h), cwd=h or data_dir(),
                          stdin=subprocess.DEVNULL, capture_output=True, text=True, timeout=timeout)


def classify_error(msg: str | None) -> str:
    """auth = 明确是登录本身不能用了；other = 网络、超时、看不懂的错，都不能当成登录失效。"""
    m = msg or ""
    return "auth" if any(p.search(m) for p in AUTH_PATTERNS) else "other"


def query_usage(h: str | None = None) -> tuple[dict | None, str | None]:
    """查 h 这个 HOME 里登录着的号的额度，返回 (额度快照, 错误说明)。"""
    try:
        r = _run_agy(["usage", "--json"], h)
    except subprocess.TimeoutExpired:
        return None, "agy usage 超时"
    except OSError as e:
        return None, f"运行 agy 失败：{e}"
    tail = _redact((r.stderr or "").strip())[-200:]
    try:
        d = json.loads(r.stdout)
    except ValueError:
        msg = _redact((r.stderr or r.stdout or "").strip())
        return None, (msg[-300:] if msg else f"agy usage 退出码 {r.returncode}")
    if not isinstance(d, dict) or d.get("status") != "SUCCESS":
        msg = (d.get("error") or d.get("response") or d.get("status")) if isinstance(d, dict) else d
        return None, _redact(f"{msg} {tail}".strip())[:300]
    buckets = {}
    groups = (((d.get("command") or {}).get("data") or {}).get("groups")) or []
    for g in groups:
        for b in (g or {}).get("buckets") or []:
            if isinstance(b, dict) and b.get("id"):
                buckets[b["id"]] = {"remaining": b.get("remaining_fraction"), "reset": b.get("reset_time")}
    if not buckets:
        return None, "agy usage 没返回额度"
    return {"at": now_iso(), "buckets": buckets}, None


def login_status(h: str | None = None) -> tuple[str, str | None, str]:
    """返回 (状态, 邮箱, 原始输出)。状态：in 已登录 / out 明确没登录 / error 没查成。"""
    try:
        r = _run_agy(["login", "--status"], h, timeout=60)
    except subprocess.TimeoutExpired:
        return "error", None, "agy login --status 超时"
    except OSError as e:
        return "error", None, f"运行 agy 失败：{e}"
    out = _redact((r.stdout + r.stderr).strip())
    m = re.search(r"Signed in as ([^\s()]+@[^\s()]+)", out)
    if r.returncode == 0 and m:
        return "in", m.group(1).rstrip("."), out
    if re.search(r"not (?:signed|logged) in", out, re.I):
        return "out", None, out
    return "error", None, out or f"agy login --status 退出码 {r.returncode}"


def _seed_install_id(tmp: str) -> None:
    """让临时目录里的 agy 用和本机相同的安装编号，在谷歌那边看起来还是同一台机器。失败不要紧。"""
    src = os.path.join(home(), INSTALL_ID)
    with contextlib.suppress(OSError):
        if os.path.isfile(src):
            dst = os.path.join(tmp, INSTALL_ID)
            os.makedirs(os.path.dirname(dst), mode=0o700, exist_ok=True)
            shutil.copyfile(src, dst)
            os.chmod(dst, 0o600)


@contextlib.contextmanager
def isolated_home(files: dict, prefix: str = "iso-"):
    ensure_private_dir(data_dir())
    tmp = tempfile.mkdtemp(prefix=prefix, dir=data_dir())
    try:
        _seed_install_id(tmp)
        apply_exact(tmp, files)
        yield tmp
    finally:
        shutil.rmtree(tmp, ignore_errors=True)


def cleanup_stale(max_age: int = 1800) -> None:
    """清掉崩溃时留下的东西：临时查询目录（里面有登录副本）和写了一半的中间文件。
    login-*（没存好的新登录）和 replaced-*（被换下来的登录）是特意留的，不动。"""
    now = time.time()
    with contextlib.suppress(OSError):
        for n in os.listdir(data_dir()):
            p = os.path.join(data_dir(), n)
            with contextlib.suppress(OSError):
                if now - os.lstat(p).st_mtime <= max_age:
                    continue
                if n.startswith(("iso-", "probe-")) and os.path.isdir(p) and not os.path.islink(p):
                    shutil.rmtree(p, ignore_errors=True)
                elif n.startswith(".agyswap-"):
                    os.unlink(p)
    for d in (os.path.join(home(), AUTH_DIR), os.path.join(home(), CONF_DIR)):
        with contextlib.suppress(OSError):
            for n in os.listdir(d):
                if n.startswith(".agyswap-"):
                    p = os.path.join(d, n)
                    with contextlib.suppress(OSError):
                        if now - os.lstat(p).st_mtime > max_age:
                            os.unlink(p)


def mark_checked(acc: dict, usage: dict | None, err: str | None) -> None:
    """记下这次查额度的结果。只有查成功才算验证过；只有明确的认证错误才标登录失效。"""
    acc["checked_at"] = now_iso()
    if usage:
        acc["usage"] = usage
        acc["verified_at"] = usage["at"]
        acc["check_ok"] = True
        acc.pop("broken", None)
        acc.pop("last_error", None)
    else:
        acc["check_ok"] = False
        acc["last_error"] = (err or "")[:200]
        if classify_error(err) == "auth":
            acc["broken"] = True


def query_account(pool: dict, i: int) -> tuple[dict | None, str | None]:
    """不切号，查池里第 i 个号的额度：把它的登录放进临时目录让 agy 在那里查。
    结果（含 agy 刷新过的令牌）在删临时目录之前就写进池文件。"""
    acc = pool["accounts"][i]
    with isolated_home(acc["files"]) as h:
        usage, err = query_usage(h)
        snap = snapshot(h)
        if not snap.problems:
            absorb(acc, snap.files)
        mark_checked(acc, usage, err)
        save_pool(pool)
    return usage, err


def running_agy_pids() -> list[int]:
    try:
        target = os.path.realpath(agy_bin())
    except SwapError:
        return []
    me = os.getpid()
    pids = []
    for name in os.listdir("/proc"):
        if not name.isdigit() or int(name) == me:
            continue
        try:
            exe = os.readlink(f"/proc/{name}/exe")
        except OSError:
            continue
        if exe.endswith(" (deleted)"):
            exe = exe[: -len(" (deleted)")]
        if exe == target or os.path.realpath(exe) == target:
            pids.append(int(name))
    return sorted(pids)


# ---------------------------------------------------------------- 额度与显示

def _fraction(b: dict | None) -> float | None:
    rem = (b or {}).get("remaining")
    if not isinstance(rem, (int, float)) or isinstance(rem, bool):
        return None
    return max(0.0, min(1.0, float(rem)))


def effective_remaining(usage: dict | None, scope: str) -> float | None:
    """一个号「还能用多少」= 相关几个额度里最少的那个（0~1）。只用查到的真实数字；
    有哪个额度查到了却没给数字，就算不出来（返回 None），不拿剩下的凑。"""
    if not usage:
        return None
    buckets = usage.get("buckets") or {}
    ids = ["gemini-5h", "gemini-weekly"] + (["3p-5h", "3p-weekly"] if scope == "all" else [])
    vals = []
    for i in ids:
        if i not in buckets:
            continue
        v = _fraction(buckets[i])
        if v is None:
            return None
        vals.append(v)
    return min(vals) if vals else None


def _w(s: str) -> int:
    return sum(2 if unicodedata.east_asian_width(ch) in "WF" else 1 for ch in s)


def _pad(s: str, width: int) -> str:
    return s + " " * max(0, width - _w(s))


def _dur(sec: float) -> str:
    sec = int(sec)
    d, h, m = sec // 86400, sec % 86400 // 3600, sec % 3600 // 60
    if d:
        return f"{d}天{h}时"
    if h:
        return f"{h}时{m:02d}分"
    return f"{max(1, m)}分"


def fmt_bucket(b: dict | None, now: dt.datetime) -> str:
    """只用于显示。快照之后已经过了恢复时间的，标成「≈100%」表示是推算、没重查。"""
    if b is None:
        return "-"
    reset = _parse_time(b.get("reset"))
    rem = _fraction(b)
    if reset and reset <= now:
        return "≈100%"
    if rem is None:
        return "?"
    pct = round(rem * 100)
    s = f"{pct}%"
    if pct < 100 and reset:
        s += f" {_dur((reset - now).total_seconds())}后满"
    return s


def fmt_age(at: str | None, now: dt.datetime) -> str:
    sec = _age(at, now)
    if sec is None:
        return "-"
    if sec < 90:
        return "刚刚"
    if sec < 3600:
        return f"{int(sec // 60)}分钟前"
    if sec < 86400:
        return f"{int(sec // 3600)}小时前"
    return _parse_time(at).astimezone(BJT).strftime("%m-%d %H:%M")


def _pct(v: float | None) -> str:
    return "?" if v is None else f"{round(v * 100)}%"


def print_table(pool: dict, active: str | None) -> None:
    now = now_utc()
    head = ["", "#", "账号"] + [name for _, name in BUCKETS] + ["额度更新"]
    rows = []
    for i, a in enumerate(pool["accounts"]):
        u = a.get("usage") or {}
        bk = u.get("buckets") or {}
        mark = "*" if active and a["email"].lower() == active.lower() else ""
        name = a["email"] + ("（登录失效）" if a.get("broken") else "")
        rows.append([mark, str(i + 1), name] + [fmt_bucket(bk.get(k), now) for k, _ in BUCKETS]
                    + [fmt_age(u.get("at"), now)])
    widths = [max(_w(r[c]) for r in [head] + rows) for c in range(len(head))]
    for r in [head] + rows:
        print("  ".join(_pad(cell, widths[c]) for c, cell in enumerate(r)).rstrip())
    print("百分比是剩余额度，「后满」是离完全恢复还有多久；≈ 是按恢复时间推算、没重查；* 是 agy 现在登录的号。")


# ---------------------------------------------------------------- 切换记录与恢复

def write_journal(j: dict) -> None:
    atomic_write(journal_path(), json.dumps(j, ensure_ascii=False))


def clear_journal() -> None:
    with contextlib.suppress(FileNotFoundError):
        os.unlink(journal_path())


def _restore(before: dict, target_files: dict) -> tuple[bool, str]:
    """把现场恢复成 before。现场要是出现了既不属于 before 也不属于目标的登录（别人刚登录的），
    就不去动它。返回 (现场是不是 before, 一句说明)；只有核对过才说「已恢复」。"""
    cur = snapshot()
    if not cur.problems and cur.files == before:
        clear_journal()
        return True, "登录没有变"
    ours = _secrets(before) | _secrets(target_files)
    seen = _secrets(cur.files)
    if not cur.problems and seen and not seen <= ours:
        clear_journal()
        return False, "但 agy 的登录已经被别的程序换成了另一个，没有去动它"
    try:
        apply_exact(home(), before)
        after = snapshot()
    except Exception as e:  # noqa: BLE001
        return False, f"恢复切换前的登录也没成（{e}）；切换记录留在 {journal_path()}，下次运行会再试"
    if after.problems or after.files != before:
        return False, f"恢复后核对不上；切换记录留在 {journal_path()}，下次运行会再试"
    clear_journal()
    who = ident(before)[1]
    return True, f"已恢复到切换前的 {who}" if who else "已恢复到切换前的状态"


def recover_journal(say) -> None:
    """上次切换要是中途断了（进程被杀、断电），这里把登录恢复到切换前。调用方要拿着 pool_lock。"""
    try:
        with open(journal_path(), encoding="utf-8") as f:
            j = json.load(f)
        before, target_files = j["before"], j["target_files"]
        if not isinstance(before, dict) or not isinstance(target_files, dict):
            raise ValueError("格式不对")
    except FileNotFoundError:
        return
    except (ValueError, KeyError, OSError) as e:
        raise SwapError(f"有一份没做完的切换记录，但读不了（{e}）：{journal_path()}，需要人工看一下") from e
    ok, msg = _restore(before, target_files)
    say(f"上次切换到 {j.get('target_email', '?')} 时中途断了，{msg}。")
    if os.path.exists(journal_path()):
        raise SwapError("上次没做完的切换还没恢复好，先不做别的")


# ---------------------------------------------------------------- 切号

def _verify_target(temail: str, tfiles: dict, no_usage: bool) -> tuple[dict | None, str, dict]:
    """刚放进去的登录 agy 认不认、能不能用。返回 (额度, 备注, 现场文件)；不行就抛 _VerifyFailed。"""
    st, st_email, out = login_status()
    last = out.splitlines()[-1][:160] if out else ""
    if st == "out":
        raise _VerifyFailed(last or "agy 说没登录", True)
    if st != "in":
        raise _VerifyFailed(f"没法确认 agy 认不认这个登录（{last}）", False)
    if st_email.lower() != temail.lower():
        raise _VerifyFailed(f"agy 认成了 {st_email}", False)
    usage, note = None, ""
    if not no_usage:
        usage, err = query_usage()
        if not usage:
            if classify_error(err) == "auth":
                raise _VerifyFailed(err, True)
            note = f"（查额度失败：{err}，可能只是网络问题，号已经切过去了）"
    post = snapshot()
    if post.problems or not same_login(post.files, tfiles):
        raise _VerifyFailed("验证的这几秒里登录又被别的程序改了", False)
    return usage, note, post.files


def do_switch(pool: dict, idx: int, before: dict, *, no_usage: bool, say, outgoing_check=None) -> dict:
    """把 agy 的登录换成池里第 idx 个号。调用方要拿着 pool_lock，并且已经确认 before 读全了。
    返回 {"msg", "usage"}；没切成抛 SwapError（没动文件的是 Aborted）。"""
    target = pool["accounts"][idx]
    temail = target["email"]
    tfiles = dict(target["files"])
    tstate, tid = ident(tfiles)
    if tstate != "ok" or tid.lower() != temail.lower():
        raise Aborted(f"池里 #{idx + 1} {temail} 存的登录文件不对劲，没切；重新 `agyswap add` 这个号")
    state, active = ident(before)
    cur = find_index(pool, active) if state == "ok" else -1

    # 1. 安置要切走的登录：是池里某个号的同一次登录 → 存回池；别的情况 → 另存备份，不覆盖池
    if state == "ok" and cur >= 0 and cur != idx and same_login(pool["accounts"][cur]["files"], before):
        out_acc = pool["accounts"][cur]
        absorb(out_acc, before)
        if not no_usage:
            usage, err = query_usage()
            again = snapshot()
            if again.problems or not same_login(again.files, before):
                raise Aborted("查额度的这几秒里 agy 的登录被别的程序改了，这次没切")
            before = again.files
            absorb(out_acc, before)
            mark_checked(out_acc, usage, err)
            save_pool(pool)
            reason = outgoing_check(usage) if (usage and outgoing_check) else None
            if reason:
                raise Aborted(reason)
    elif state == "ok" and cur < 0:
        pool["accounts"].append({"email": active, "files": dict(before), "saved_at": now_iso()})
        say(f"agy 现在登录的 {active} 原来不在池里，已先存为 #{len(pool['accounts'])}。")
    elif state != "none":
        why = {"unknown": "认不出是哪个号", "mixed": "两个号的登录文件混在一起",
               "ok": f"和池里存的 {active} 不是同一次登录"}[state]
        bak = backup_files(before, why)
        say(f"agy 现在的登录{why}，已另存到 {bak}（没有覆盖池里的）。")
    save_pool(pool)

    # 2. 动文件之前再看一眼现场，然后写切换记录
    check = snapshot()
    if check.problems or check.files != before:
        raise Aborted("agy 的登录刚被别的程序改了，这次没切")
    write_journal({"started_at": now_iso(), "before": before, "target_email": temail, "target_files": tfiles})

    # 3. 放入目标登录 → 验证 → 记账。任何一步出事都恢复到切换前。
    try:
        apply_exact(home(), tfiles)
        usage, note, post_files = _verify_target(temail, tfiles, no_usage)
        target["files"] = dict(fresher(post_files, tfiles))
        if usage:
            mark_checked(target, usage, None)
        save_pool(pool)
    except _VerifyFailed as vf:
        _ok, msg = _restore(before, tfiles)
        target["checked_at"] = now_iso()
        target["check_ok"] = False
        target["last_error"] = vf.reason[:200]
        if vf.broken:
            target["broken"] = True
        with contextlib.suppress(Exception):
            save_pool(pool)
        hint = "这个号可能要重新 `agyswap add` 登录。" if vf.broken else ""
        raise SwapError(f"切到 #{idx + 1} {temail} 没成（{vf.reason}），{msg}。{hint}") from None
    except BaseException as e:
        _ok, msg = _restore(before, tfiles)
        if isinstance(e, Exception):
            raise SwapError(f"切到 #{idx + 1} {temail} 时出错（{e}），{msg}。") from e
        say(f"切换被打断，{msg}。")
        raise
    clear_journal()
    return {"msg": f"已切换到 #{idx + 1} {temail}{note}", "usage": usage}


def live_state(pool: dict) -> tuple[Snap, str, str | None, int, bool]:
    """返回 (现场快照, 状态, 邮箱, 池里编号, 是否和池里不是同一次登录)。"""
    snap = snapshot()
    state, active = ident(snap.files)
    cur = find_index(pool, active) if state == "ok" else -1
    conflict = cur >= 0 and not same_login(pool["accounts"][cur]["files"], snap.files)
    return snap, state, active, cur, conflict


def _problem_text(snap: Snap) -> str:
    return "agy 的登录文件读不完整：" + "；".join(snap.problems)


def _state_text(state: str, snap: Snap) -> str:
    if state == "unknown":
        return "agy 现在的登录文件认不出是哪个号"
    if state == "mixed":
        emails = sorted({(_tok(snap.files[r]) or {}).get("email") or "?" for r in TOKEN_FILES if r in snap.files})
        return f"agy 的登录目录里同时有两个号的登录文件（{'、'.join(emails)}）"
    return "agy 现在没登录"


# ---------------------------------------------------------------- 命令

def cmd_list(args) -> int:
    cleanup_stale()
    warn: list[str] = []
    with pool_lock():
        recover_journal(warn.append)
        pool = load_pool()
        snap, state, active, cur, conflict = live_state(pool)
        fresh: set[int] = set()
        if snap.problems:
            warn.append(_problem_text(snap) + "；这次没有查当前号")
        elif state == "ok" and cur >= 0 and not conflict:
            acc = pool["accounts"][cur]
            absorb(acc, snap.files)
            if not args.cached:
                usage, err = query_usage()
                again = snapshot()
                if again.problems or not same_login(again.files, snap.files):
                    warn.append("查额度的这几秒里 agy 的登录被别的程序改了，这次的结果没记")
                else:
                    absorb(acc, again.files)
                    mark_checked(acc, usage, err)
                    if usage:
                        fresh.add(cur)
                    else:
                        warn.append(f"查当前号额度失败：{err}")
        if args.refresh:
            for i, a in enumerate(pool["accounts"]):
                if i == cur:
                    continue
                usage, err = query_account(pool, i)
                if usage:
                    fresh.add(i)
                else:
                    warn.append(f"查 #{i + 1} {a['email']} 额度失败：{err}")
        save_pool(pool)
    if snap.strangers:
        warn.append("登录目录里有 agyswap 不认识的文件（没碰）：" + "、".join(snap.strangers))
    if not snap.problems:
        if state == "none":
            warn.append("agy 现在没登录任何账号。")
        elif state != "ok":
            warn.append(_state_text(state, snap) + "。")
        elif cur < 0:
            warn.append(f"agy 现在登录的 {active} 还不在池里，运行 `agyswap save` 存进来。")
        elif conflict:
            warn.append(f"agy 现在登录的 {active} 和池里存的不是同一次登录："
                        f"`agyswap save` 用现在这份替换池里的，或 `agyswap use {cur + 1}` 换回池里那份。")
    if args.json:
        out = {"active": active if state == "ok" else None, "state": state, "warnings": warn, "accounts": [
            {"index": i + 1, "email": a["email"],
             "active": state == "ok" and a["email"].lower() == active.lower(),
             "broken": bool(a.get("broken")), "fresh": i in fresh,
             "last_error": a.get("last_error"), "checked_at": a.get("checked_at"), "usage": a.get("usage")}
            for i, a in enumerate(pool["accounts"])]}
        print(json.dumps(out, ensure_ascii=False, indent=2))
        return 0
    if pool["accounts"]:
        print_table(pool, active if state == "ok" else None)
    else:
        print("账号池还是空的。")
    for w in warn:
        print(w)
    return 0


def cmd_save(args) -> int:
    with pool_lock():
        recover_journal(print)
        pool = load_pool()
        snap, state, active, cur, conflict = live_state(pool)
        if snap.problems:
            raise SwapError(_problem_text(snap) + "；没存")
        if state != "ok":
            raise SwapError(_state_text(state, snap) + "，没东西可存" if state == "none"
                            else _state_text(state, snap) + "，没存")
        if cur >= 0 and not conflict:
            absorb(pool["accounts"][cur], snap.files)
            save_pool(pool)
            print(f"#{cur + 1} {active} 已经在池里，令牌更新到了最新。")
            return 0
        # 新号，或者同一个邮箱的另一次登录：先确认这份登录能用，再决定存不存
        files, usage, err, tried = snap.files, None, None, False
        if not args.no_usage:
            tried = True
            usage, err = query_usage()
            again = snapshot()
            if again.problems or not same_login(again.files, snap.files):
                raise Aborted("查额度的这几秒里 agy 的登录被别的程序改了，没存")
            files = again.files
            if not usage and classify_error(err) == "auth":
                raise SwapError(f"现在这份登录查额度被拒（{err}），看起来已经失效，没存。重新登录用 `agyswap add`")
        if cur >= 0:
            if not usage and not args.force:
                raise SwapError(f"没法确认现在这份登录能用（{err or '没查额度'}），池里原来那份没动。"
                                f"确定要用现在这份替换，加 --force")
            bak = backup_files(pool["accounts"][cur]["files"], f"被 save 替换下来的 {active}")
            acc = pool["accounts"][cur]
            acc["files"] = dict(files)
            acc["saved_at"] = now_iso()
            print(f"已用现在这份登录替换 #{cur + 1} {active}；池里原来那份另存到 {bak}")
        else:
            acc = {"email": active, "files": dict(files), "saved_at": now_iso()}
            pool["accounts"].append(acc)
            cur = len(pool["accounts"]) - 1
            print(f"已加入 #{cur + 1} {active}" + ("" if usage else "（还没验证能不能用）"))
        if tried:
            mark_checked(acc, usage, err)
        save_pool(pool)
    if not has_refresh_token(files):
        print("注意：这份登录里没有刷新令牌，过一小时左右就会失效，建议用 `agyswap add` 重新登录这个号。")
    return 0


def _listing(root: str, limit: int = 40) -> str:
    out = []
    for base, _dirs, names in os.walk(root):
        for n in names:
            out.append(os.path.relpath(os.path.join(base, n), root))
    out.sort()
    more = f" …（共 {len(out)} 个）" if len(out) > limit else ""
    return "、".join(out[:limit]) + more if out else "（空的）"


def _import_login(files: dict, no_usage: bool) -> tuple[int, bool, str, str]:
    """把一组刚登录得到的文件验证后存进池里。验证全在另一个临时目录里做，不碰来源目录。
    返回 (编号, 是不是新加的, 邮箱, 备注)。没存成抛 SwapError。"""
    state, email = ident(files)
    if state == "none":
        raise SwapError("没找到 agy 写下的登录文件")
    if state != "ok":
        raise SwapError("登录文件里看不出是哪一个号" if state == "unknown" else "登录目录里混着两个号的登录文件")
    usage = err = None
    with isolated_home(files) as h2:
        st, e2, out = login_status(h2)
        if st != "in" or e2.lower() != email.lower():
            raise SwapError(f"取到的登录文件换个目录后 agy 认不出（{(out or '无输出')[-160:]}），没存进池里")
        if not no_usage:
            usage, err = query_usage(h2)
        got = snapshot(h2)
        if not got.problems and same_login(got.files, files):
            files = dict(fresher(got.files, files))  # agy 可能刷新了令牌，存最新的
    if not usage and not no_usage and classify_error(err) == "auth":
        raise SwapError(f"新登录查额度被拒（{err}），没存进池里")
    note = "" if usage or no_usage else f"（查额度失败：{err}；还没验证能不能用）"
    with pool_lock():
        pool = load_pool()
        i = find_index(pool, email)
        added = i < 0
        if added:
            acc = {"email": email, "files": files, "saved_at": now_iso()}
            pool["accounts"].append(acc)
            i = len(pool["accounts"]) - 1
        else:
            acc = pool["accounts"][i]
            if same_login(acc["files"], files):
                absorb(acc, files)
            else:
                if not usage and acc.get("verified_at") and not acc.get("broken"):
                    raise SwapError(f"没法确认新登录能用（{err or '没查额度'}），而池里 #{i + 1} {email} 原来那份是验证过的，没有覆盖")
                bak = backup_files(acc["files"], f"被新登录替换下来的 {email}")
                note += f"（池里原来那份另存到 {bak}）"
                acc["files"] = files
                acc["saved_at"] = now_iso()
        if not no_usage:
            mark_checked(acc, usage, err)
        save_pool(pool)
    return i, added, email, note


def cmd_add(args) -> int:
    cleanup_stale()
    ensure_private_dir(data_dir())
    if args.from_dir:
        src = os.path.abspath(args.from_dir)
        if not os.path.isdir(src):
            raise SwapError(f"{src} 不是目录")
        got = snapshot(src)
        if got.problems:
            raise SwapError(f"{src} 里的登录文件读不完整：" + "；".join(got.problems))
        if ident(got.files)[0] == "none":
            raise SwapError(f"{src} 里没找到 agy 的登录文件。目录里有：{_listing(src)}")
        i, added, email, note = _import_login(got.files, args.no_usage)
        print(f"{'已加入' if added else '已更新'} #{i + 1} {email}{note}（从 {src} 导入，没有改动这个目录）")
    else:
        if not sys.stdin.isatty() and not os.environ.get("AGYSWAP_ALLOW_NO_TTY"):
            raise SwapError("登录要粘授权码，请在终端（或 tmux）里运行 `agyswap add`")
        tmp = tempfile.mkdtemp(prefix="login-", dir=data_dir())
        keep = True  # 没确认存进池里之前，这个目录不删：里面是刚登录的号
        try:
            _seed_install_id(tmp)
            print("在隔离目录里登录新账号，不会动 agy 当前的登录。")
            print("下面会给出一个网址：用浏览器打开，登录要加的 Google 账号，"
                  "把页面上的授权码（或整个网址）粘回来回车。\n", flush=True)
            r = subprocess.run([agy_bin(), "login", "--no-browser"], env=agy_env(tmp), cwd=tmp)
            got = snapshot(tmp)
            if ident(got.files)[0] == "none" and not got.problems:
                if r.returncode != 0:
                    keep = False
                    raise SwapError("没有登录成功，账号池没变")
                raise SwapError(f"agy 说登录好了，但没找到它写下的登录文件。目录先留着没删：{tmp}，"
                                f"里面有：{_listing(tmp)}")
            try:
                if got.problems:
                    raise SwapError("登录文件读不完整：" + "；".join(got.problems))
                i, added, email, note = _import_login(got.files, args.no_usage)
            except SwapError as e:
                raise SwapError(f"{e}。登录目录先留着没删：{tmp}（之后可以 `agyswap add --from {tmp}` 再试）") from e
            keep = False
        except KeyboardInterrupt:
            keep = ident(snapshot(tmp).files)[0] != "none"
            raise
        finally:
            if not keep:
                shutil.rmtree(tmp, ignore_errors=True)
        print(f"\n{'已加入' if added else '已更新'} #{i + 1} {email}{note}")
    live = snapshot()
    state, now_email = ident(live.files)
    if state == "ok" and now_email.lower() == email.lower() and not same_login(live.files, load_pool()["accounts"][i]["files"]):
        print(f"agy 现在登录的也是 {email}，但不是刚才这一次登录；运行 `agyswap use {i + 1}` 换成刚登录的这份。")
    else:
        who = now_email if state == "ok" else "（没登录或认不出）"
        print(f"agy 当前登录没变，还是 {who}；要换过去运行 `agyswap use {i + 1}`。")
    return 0


def cmd_use(args) -> int:
    cleanup_stale()
    with pool_lock():
        recover_journal(print)
        pool = load_pool()
        snap, state, active, cur, conflict = live_state(pool)
        if snap.problems:
            raise SwapError(_problem_text(snap) + "；没切")
        idx = resolve(pool, args.target, cur)
        target = pool["accounts"][idx]
        if state == "ok" and cur == idx and not conflict:
            absorb(target, snap.files)
            save_pool(pool)
            print(f"agy 已经是 #{idx + 1} {target['email']}，不用切。")
            return 0
        res = do_switch(pool, idx, snap.files, no_usage=args.no_usage, say=print)
        pool["last_switch_at"] = now_iso()
        save_pool(pool)
        print(res["msg"])
    if res["usage"]:
        now = now_utc()
        bk = res["usage"].get("buckets") or {}
        print("  " + "  ".join(f"{name} {fmt_bucket(bk.get(k), now)}" for k, name in BUCKETS))
    pids = running_agy_pids()
    if pids:
        print(f"提醒：有 {len(pids)} 个 agy 进程还在跑（PID {', '.join(map(str, pids))}），它们还在用旧号，"
              f"要退出重开才会换。它们刷新令牌时可能把旧号写回来，过一会儿用 `agyswap status` 确认一下。")
    else:
        print("新开的 agy 会话就用这个号了。")
    return 0


def cmd_rm(args) -> int:
    with pool_lock():
        pool = load_pool()
        _snap, state, active, cur, _c = live_state(pool)
        idx = resolve(pool, args.target, cur, exact_only=args.yes)
        email = pool["accounts"][idx]["email"]
    if not args.yes:  # 等人确认的时候不占着锁，免得卡住自动切换
        if not sys.stdin.isatty() and not os.environ.get("AGYSWAP_ALLOW_NO_TTY"):
            raise SwapError("要确认才删；在脚本里用 -y，并且写编号或完整邮箱")
        ans = input(f"从账号池删掉 #{idx + 1} {email}？只删池里存的这份，不动 agy 当前登录 [y/N] ")
        if ans.strip().lower() not in ("y", "yes"):
            raise SwapError("没删")
    with pool_lock():
        pool = load_pool()
        i = find_index(pool, email)
        if i < 0:
            raise SwapError(f"{email} 已经不在池里了")
        del pool["accounts"][i]
        save_pool(pool)
    print(f"已从池里删掉 {email}")
    if state == "ok" and active.lower() == email.lower():
        print("它就是 agy 现在登录的号：agy 照常能用，只是池里没存了，自动切换也不再管它。")
    return 0


def _service_state() -> str:
    if not shutil.which("systemctl"):
        return "（这台机器没有 systemctl）"
    try:
        r = subprocess.run(["systemctl", "--user", "is-active", "agyswap-auto"], capture_output=True, text=True, timeout=10)
    except (OSError, subprocess.TimeoutExpired):
        return "查不到"
    s = r.stdout.strip()
    return {"active": "在运行", "inactive": "没运行", "failed": "出错停了"}.get(s, s or "没安装")


def paused_until() -> str | None:
    """返回 None（没暂停）、"forever" 或到期时间。过期的暂停顺手清掉。"""
    try:
        with open(pause_path(), encoding="utf-8") as f:
            v = f.read().strip()
    except FileNotFoundError:
        return None
    except OSError:
        return "forever"
    if v == "forever":
        return v
    t = _parse_time(v)
    if t is None:
        return "forever"
    if t <= now_utc():
        with contextlib.suppress(OSError):
            os.unlink(pause_path())
        return None
    return v


def _pause_text(v: str) -> str:
    if v == "forever":
        return "已暂停（`agyswap resume` 恢复）"
    return f"已暂停到北京时间 {_parse_time(v).astimezone(BJT).strftime('%m-%d %H:%M')}（`agyswap resume` 提前恢复）"


def cmd_pause(args) -> int:
    ensure_private_dir(data_dir())
    if args.minutes is None:
        atomic_write(pause_path(), "forever")
    else:
        if not 1 <= args.minutes <= 60 * 24 * 30:
            raise SwapError("暂停的分钟数要在 1 到 43200 之间")
        atomic_write(pause_path(), (now_utc() + dt.timedelta(minutes=args.minutes)).isoformat(timespec="seconds"))
    print("自动切换" + _pause_text(paused_until() or "forever") + "。手动 `agyswap use` 不受影响。")
    return 0


def cmd_resume(args) -> int:
    with contextlib.suppress(FileNotFoundError):
        os.unlink(pause_path())
    print("自动切换已恢复。")
    return 0


def cmd_status(args) -> int:
    pool = load_pool()
    snap, state, active, cur, conflict = live_state(pool)
    if snap.problems:
        print(_problem_text(snap))
    elif state != "ok":
        print(_state_text(state, snap) + "。")
    else:
        if cur < 0:
            where = "不在池里（`agyswap save` 存进来）"
        elif conflict:
            where = f"池里 #{cur + 1}，但不是同一次登录"
        else:
            where = f"池里 #{cur + 1}"
        print(f"agy 登录的是：{active}（{where}）")
    st, _email, out = login_status()
    print(f"agy login --status：{out or '无输出'}")
    pids = running_agy_pids()
    print(f"正在运行的 agy 进程：{len(pids)} 个" + (f"（PID {', '.join(map(str, pids))}）" if pids else ""))
    cfg, problems = load_config()
    p = paused_until()
    print(f"自动切换服务：{_service_state()}" + (f"，{_pause_text(p)}" if p else "")
          + f"（剩余 ≤{cfg['threshold']}% 换号，每 {cfg['interval']} 秒查一次）")
    for m in problems:
        print(m)
    last = _parse_time(pool.get("last_switch_at"))
    if last:
        print(f"上次换号：北京时间 {last.astimezone(BJT).strftime('%m-%d %H:%M')}")
    print(f"账号池：{len(pool['accounts'])} 个号，存在 {pool_path()}")
    if os.path.exists(journal_path()):
        print("有一次没做完的切换，下次运行 use / save / list 或自动切换时会先恢复。")
    if snap.strangers:
        print("登录目录里有 agyswap 不认识的文件（没碰）：" + "、".join(snap.strangers))
    with contextlib.suppress(FileNotFoundError):
        names = sorted(os.listdir(data_dir()))
        kept = [n for n in names if n.startswith("login-")]
        repl = [n for n in names if n.startswith("replaced-")]
        if kept:
            print("留着没删的登录目录（里面有登录，确认不要了再删）：" + "、".join(kept))
        if repl:
            print(f"被换下来另存的登录：{len(repl)} 份（{data_dir()}/replaced-*，确认不要了再删）")
    return 0 if st == "in" or state == "none" else 1


def cmd_config(args) -> int:
    cfg, problems = load_config()
    if not args.key:
        for k in CONFIG_DEFAULTS:
            print(f"{k} = {cfg[k]}    # {CONFIG_HELP[k]}")
        for m in problems:
            print(m)
        return 0
    if args.key not in CONFIG_DEFAULTS:
        raise SwapError(f"没有 {args.key} 这个配置项，可用的：{'、'.join(CONFIG_DEFAULTS)}")
    if args.value is None:
        print(cfg[args.key])
        return 0
    val = validate_config(args.key, args.value)
    with pool_lock():
        user = {}
        with contextlib.suppress(FileNotFoundError, ValueError):
            with open(config_path(), encoding="utf-8") as f:
                user = json.load(f)
        if not isinstance(user, dict):
            user = {}
        user[args.key] = val
        atomic_write(config_path(), json.dumps(user, ensure_ascii=False, indent=2) + "\n")
    print(f"{args.key} = {val}（自动切换服务下一轮就按新值来，不用重启）")
    return 0


# ---------------------------------------------------------------- 自动切换

def auto_cycle(cfg: dict) -> str:
    """查一次当前号额度，够低就换到别的号。返回一句话说明这一轮做了什么。"""
    thr = cfg["threshold"] / 100.0
    scope = cfg["scope"]
    notes: list[str] = []

    def tail() -> str:
        return ("；" + "；".join(notes)) if notes else ""

    with pool_lock():
        recover_journal(notes.append)
        p = paused_until()
        if p:
            return "自动切换" + _pause_text(p) + tail()
        pool = load_pool()
        snap, state, active, cur, conflict = live_state(pool)
        if snap.problems:
            return _problem_text(snap) + "，不动" + tail()
        if state != "ok":
            return _state_text(state, snap) + "，不动" + tail()
        if cur < 0:
            return f"当前登录的 {active} 不在池里，不接管（`agyswap save` 之后才管）" + tail()
        if conflict:
            return f"当前登录的 {active} 和池里存的不是同一次登录，不动（`agyswap save` 或 `agyswap use {cur + 1}`）" + tail()
        if len(pool["accounts"]) < 2:
            return f"池里只有 {active} 一个号，没处可换" + tail()
        acc = pool["accounts"][cur]
        absorb(acc, snap.files)
        usage, err = query_usage()
        again = snapshot()
        if again.problems or not same_login(again.files, snap.files):
            return "查额度的这几秒里 agy 的登录被别的程序改了，这轮不动" + tail()
        live = again.files
        absorb(acc, live)
        mark_checked(acc, usage, err)
        save_pool(pool)
        if usage:
            rem = effective_remaining(usage, scope)
            if rem is None:
                return f"{active} 的额度数字不全，没法判断，不动" + tail()
        elif acc.get("broken"):
            rem = 0.0
            notes.append(f"{active} 登录失效（{err}）")
        else:
            return f"查 {active} 额度失败（{err}），这轮不动" + tail()
        if rem > thr:
            return f"{active} 剩 {_pct(rem)}，够用" + tail()
        now = now_utc()
        dwell = _age(pool.get("last_switch_at"), now)
        if dwell is not None and dwell < cfg["min_dwell"]:
            return f"{active} 剩 {_pct(rem)}，但刚换过号，先不换" + tail()

        # 当前号不够了：看别的号。只用这一轮（或 others_ttl 内）真查到的数字，查不到的不选。
        cands = []
        for i, a in enumerate(pool["accounts"]):
            if i == cur:
                continue
            age = _age(a.get("checked_at"), now_utc())
            ttl = cfg["broken_retry"] if a.get("broken") else cfg["others_ttl"]
            if age is None or age > ttl:
                _u, qerr = query_account(pool, i)
                if qerr:
                    notes.append(f"查 {a['email']} 失败：{qerr}")
            if a.get("broken") or not a.get("check_ok"):
                continue
            r = effective_remaining(a.get("usage"), scope)
            if r is not None and r > thr and r > rem:
                cands.append((r, i))
        if not cands:
            return f"{active} 剩 {_pct(rem)}，别的号也没有更多的，等恢复" + tail()
        cands.sort(key=lambda c: (-c[0], c[1]))

        def outgoing_check(u: dict) -> str | None:
            r2 = effective_remaining(u, scope)
            if r2 is not None and r2 > thr:
                return f"{active} 已经恢复到 {_pct(r2)}，不换了"
            return None

        for r, i in cands:
            temail = pool["accounts"][i]["email"]
            try:
                res = do_switch(pool, i, live, no_usage=False, say=notes.append,
                                outgoing_check=None if acc.get("broken") else outgoing_check)
            except Aborted as e:
                return f"{e}" + tail()
            except SwapError as e:
                notes.append(str(e))
                snap2 = snapshot()
                if snap2.problems or not same_login(snap2.files, live):
                    return f"{active} 剩 {_pct(rem)}，想换号但没成，而且现场变了，这轮到此为止" + tail()
                live = snap2.files  # 还是原来那次登录（令牌可能刚刷新过），接着试下一个
                continue
            real = effective_remaining(res["usage"], scope) if res["usage"] else None
            if real is None or real > thr:
                pool["last_switch_at"] = now_iso()  # 目标号实际也不够的话不算数，下一轮还能再换
                save_pool(pool)
            left = f"它实际剩 {_pct(real)}" if real is not None else f"换之前查到它剩 {_pct(r)}"
            return f"{active} 剩 {_pct(rem)} → {res['msg']}（{left}）" + tail()
        return f"{active} 剩 {_pct(rem)}，想换号但都没换成" + tail()


def _log(msg: str) -> None:
    print(f"[{dt.datetime.now(BJT).strftime('%m-%d %H:%M:%S')} 北京] {msg}", flush=True)


def cmd_auto(args) -> int:
    ensure_private_dir(data_dir())
    cleanup_stale()
    lock_fd = os.open(os.path.join(data_dir(), "auto.lock"), os.O_RDWR | os.O_CREAT, 0o600)
    try:
        fcntl.flock(lock_fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
    except BlockingIOError:
        raise SwapError("已经有一个 agyswap auto 在跑了（多半是后台服务），不用再开") from None
    if args.once:
        cfg, problems = load_config()
        for m in problems:
            print(m)
        print(auto_cycle(cfg))
        return 0

    def _term(_sig, _frm):
        raise SystemExit(0)

    signal.signal(signal.SIGTERM, _term)
    _log(f"agyswap {VERSION} auto 启动")
    last_msg, last_at = None, 0.0
    while True:
        interval = CONFIG_DEFAULTS["interval"]
        try:
            cfg, problems = load_config()  # 每轮重读，改配置不用重启
            interval = cfg["interval"]
            msg = auto_cycle(cfg)
            if problems:
                msg += "；" + "；".join(problems)
        except SwapError as e:
            msg = f"出错：{e}"
        except Exception as e:  # noqa: BLE001 —— 常驻进程不能因为一次意外就退出
            msg = f"意外错误：{e!r}"
        if msg != last_msg or time.time() - last_at > 3600:  # 没变化就一小时报一次平安
            _log(msg)
            last_msg, last_at = msg, time.time()
        with contextlib.suppress(Exception):
            cleanup_stale()
        time.sleep(interval)


# ---------------------------------------------------------------- 入口

LIST_FLAGS = ("--cached", "-r", "--refresh", "--json")


def build_parser() -> argparse.ArgumentParser:
    p = argparse.ArgumentParser(
        prog="agyswap",
        description="给 agy（Antigravity CLI）切换 Google 账号。不带参数 = 列出账号和额度。",
        epilog="加号：agyswap add（隔离登录，不影响当前号）；切号：agyswap use 2 / use next / use 邮箱片段；"
               "自动切换由后台服务 agyswap-auto 负责。",
    )
    p.add_argument("-V", "--version", action="version", version=f"agyswap {VERSION}")
    sub = p.add_subparsers(dest="cmd")

    s = sub.add_parser("list", aliases=["ls"], help="列出账号池和额度（默认）")
    s.add_argument("--cached", action="store_true", help="不实时查当前号额度，只看缓存")
    s.add_argument("-r", "--refresh", action="store_true", help="把别的号的额度也重新查一遍（不切号，每个号约 6 秒）")
    s.add_argument("--json", action="store_true", help="输出 JSON（不含令牌）")
    s.set_defaults(func=cmd_list)

    s = sub.add_parser("save", help="把 agy 当前登录的号存进账号池")
    s.add_argument("--no-usage", action="store_true", help="不查额度验证（新号会标成还没验证）")
    s.add_argument("--force", action="store_true", help="没法验证时也用现在这份登录替换池里同一个号的那份")
    s.set_defaults(func=cmd_save)

    s = sub.add_parser("add", aliases=["login"], help="隔离登录一个新号加进池里（不影响当前号）")
    s.add_argument("--no-usage", action="store_true", help="登录后不查新号额度")
    s.add_argument("--from", dest="from_dir", metavar="目录", help="不登录，从一个已经登录过的 HOME 目录导入")
    s.set_defaults(func=cmd_add)

    s = sub.add_parser("use", aliases=["switch"], help="切到池里的某个号：编号 / 邮箱片段 / next")
    s.add_argument("target")
    s.add_argument("--no-usage", action="store_true", help="切换前后都不查额度（更快，但少一道验证）")
    s.set_defaults(func=cmd_use)

    s = sub.add_parser("rm", aliases=["remove"], help="从池里删掉一个号（不动 agy 当前登录）")
    s.add_argument("target")
    s.add_argument("-y", "--yes", action="store_true", help="不问直接删（要写编号或完整邮箱）")
    s.set_defaults(func=cmd_rm)

    s = sub.add_parser("status", help="看 agy 现在登录的是谁、自动切换服务在不在跑")
    s.set_defaults(func=cmd_status)

    s = sub.add_parser("config", help="看或改自动切换的设置：agyswap config [项 [值]]")
    s.add_argument("key", nargs="?")
    s.add_argument("value", nargs="?")
    s.set_defaults(func=cmd_config)

    s = sub.add_parser("pause", help="暂停自动切换：agyswap pause [分钟]，不写分钟就一直停到 resume")
    s.add_argument("minutes", nargs="?", type=int)
    s.set_defaults(func=cmd_pause)

    s = sub.add_parser("resume", help="恢复自动切换")
    s.set_defaults(func=cmd_resume)

    s = sub.add_parser("auto", help="自动切换（常驻；平时由后台服务 agyswap-auto 跑，不用手动开）")
    s.add_argument("--once", action="store_true", help="只查一轮就退出")
    s.set_defaults(func=cmd_auto)
    return p


def main(argv: list[str] | None = None) -> int:
    argv = list(sys.argv[1:] if argv is None else argv)
    if not argv or argv[0] in LIST_FLAGS:  # `agyswap`、`agyswap --json` 都等于 list
        argv = ["list", *argv]
    args = build_parser().parse_args(argv)
    try:
        check_env()
        return args.func(args)
    except SwapError as e:
        print(f"agyswap：{e}", file=sys.stderr)
        return 1
    except KeyboardInterrupt:
        print("\nagyswap：已中断", file=sys.stderr)
        return 130


if __name__ == "__main__":
    sys.exit(main())
