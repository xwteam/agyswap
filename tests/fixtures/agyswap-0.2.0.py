#!/usr/bin/env python3
"""agyswap：给 agy（Antigravity CLI）切换 Google 账号，额度快用完时可以自动换号。

原理：在没有桌面钥匙串的 Linux 上，agy 把登录存成 ~/.gemini/antigravity-cli/ 下的文件
（老登录叫 antigravity-oauth-token，新版登录叫 antigravity-oauth-token-unified，
另有 ~/.config/antigravity/credential-user-scope）。agyswap 把每个账号的这组文件原样存进
账号池，切号就是把选中账号的那组文件放回去、把别的号留下的同类文件拿走。

agyswap 自己不访问网络。额度数字来自 agy 自带的 `agy usage --json`（查询不耗额度）；
查「没在用的号」时，把它的登录放进一个临时目录、让 agy 在那里查，不碰当前登录。
加新号也是在临时目录里跑 `agy login --no-browser`，所以不用 /logout。
"""
from __future__ import annotations

import argparse
import base64
import contextlib
import datetime as dt
import fcntl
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

VERSION = "0.2.0"
BJT = dt.timezone(dt.timedelta(hours=8))
AUTH_DIR = ".gemini/antigravity-cli"
CONF_DIR = ".config/antigravity"
MAIN_TOKEN = AUTH_DIR + "/antigravity-oauth-token"
INSTALL_ID = AUTH_DIR + "/installation_id"
MAX_AUTH_FILE = 256 * 1024
BUCKETS = [
    ("gemini-5h", "Gemini 5h"),
    ("gemini-weekly", "Gemini 周"),
    ("3p-5h", "Claude/GPT 5h"),
    ("3p-weekly", "Claude/GPT 周"),
]
# agy usage 失败时，错误里出现这些字样就当作「这个登录本身不能用」
AUTH_ERROR_HINTS = ("invalid_grant", "unauthenticated", "unauthorized", "401", "not signed in",
                    "sign in", "signed out", "credential", "expired or revoked")
CONFIG_DEFAULTS = {"threshold": 5, "interval": 300, "others_ttl": 900, "min_dwell": 600, "scope": "gemini"}
CONFIG_HELP = {
    "threshold": "当前号剩余额度低于等于这个百分比就换号（0-99）",
    "interval": "每隔多少秒查一次当前号额度（至少 60）",
    "others_ttl": "别的号的额度缓存多少秒内不重查",
    "min_dwell": "换号后至少过多少秒才允许再换",
    "scope": "看哪些额度：gemini（只看 Gemini）或 all（连 Claude/GPT 一起看）",
}


class SwapError(Exception):
    pass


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
        return {"version": 2, "accounts": []}
    except ValueError as e:
        raise SwapError(f"账号池文件 {p} 坏了（{e}），先别动它") from e
    if not isinstance(data, dict) or not isinstance(data.get("accounts"), list):
        raise SwapError(f"账号池文件 {p} 格式不对")
    for a in data["accounts"]:  # 0.1 的格式：只有一个 credential 字符串
        if "files" not in a and "credential" in a:
            a["files"] = {MAIN_TOKEN: a.pop("credential")}
    data["version"] = 2
    return data


def save_pool(pool: dict) -> None:
    ensure_private_dir(data_dir())
    atomic_write(pool_path(), json.dumps(pool, ensure_ascii=False, indent=2) + "\n")


def load_config() -> dict:
    cfg = dict(CONFIG_DEFAULTS)
    try:
        with open(config_path(), encoding="utf-8") as f:
            user = json.load(f)
        if isinstance(user, dict):
            cfg.update({k: v for k, v in user.items() if k in CONFIG_DEFAULTS})
    except FileNotFoundError:
        pass
    except ValueError as e:
        raise SwapError(f"配置文件 {config_path()} 坏了（{e}）") from e
    return cfg


# ---------------------------------------------------------------- 登录文件

def _is_token_name(name: str) -> bool:
    return ("oauth-token" in name and not name.startswith(("mcp-", "."))
            and ".tmp" not in name and not name.endswith(("~", ".lock", ".bak")))


def _is_conf_name(name: str) -> bool:
    return name == "credential-user-scope" or _is_token_name(name)


def discover(h: str | None = None) -> dict:
    """找出 h 这个 HOME 里 agy 的登录文件，返回 {相对路径: 内容}。"""
    h = h or home()
    out = {}
    for rel_dir, pred in ((AUTH_DIR, _is_token_name), (CONF_DIR, _is_conf_name)):
        d = os.path.join(h, rel_dir)
        try:
            names = sorted(os.listdir(d))
        except (FileNotFoundError, NotADirectoryError):
            continue
        for n in names:
            if not pred(n):
                continue
            p = os.path.join(d, n)
            try:
                st = os.lstat(p)
                if not stat.S_ISREG(st.st_mode) or st.st_size > MAX_AUTH_FILE:
                    continue
                with open(p, "rb") as f:
                    data = f.read()
            except OSError:
                continue
            try:
                out[f"{rel_dir}/{n}"] = data.decode("utf-8")
            except UnicodeDecodeError:
                out[f"{rel_dir}/{n}"] = {"b64": base64.b64encode(data).decode("ascii")}
    return out


def _content_bytes(c) -> bytes:
    if isinstance(c, dict) and "b64" in c:
        return base64.b64decode(c["b64"])
    return str(c).encode("utf-8")


def _safe_rel(rel: str) -> str:
    norm = os.path.normpath(rel)
    if os.path.isabs(norm) or norm.startswith("..") or not (norm.startswith(".gemini/") or norm.startswith(".config/")):
        raise SwapError(f"账号池里有不该出现的路径：{rel}")
    return norm


def apply_files(h: str, new: dict, old: dict) -> None:
    """把 new 这组登录文件放进 h，再拿走 old 里有、new 里没有的。"""
    for rel, content in new.items():
        atomic_write(os.path.join(h, _safe_rel(rel)), _content_bytes(content))
    for rel in old:
        if rel not in new:
            with contextlib.suppress(FileNotFoundError):
                os.unlink(os.path.join(h, _safe_rel(rel)))


def email_of(raw: str) -> str | None:
    try:
        c = json.loads(raw)
    except ValueError:
        return None
    if not isinstance(c, dict):
        return None
    e = c.get("id_token_email")
    if isinstance(e, str) and e.strip():
        return e.strip()
    tok = c.get("token") if isinstance(c.get("token"), dict) else {}
    for idt in (c.get("id_token"), tok.get("id_token")):
        if isinstance(idt, str) and idt.count(".") == 2:
            payload = idt.split(".")[1]
            try:
                claims = json.loads(base64.urlsafe_b64decode(payload + "=" * (-len(payload) % 4)))
            except (ValueError, TypeError):
                continue
            if isinstance(claims, dict) and isinstance(claims.get("email"), str):
                return claims["email"]
    return None


def emails_in(files: dict) -> list[str]:
    seen = []
    for rel in sorted(files):
        c = files[rel]
        e = email_of(c) if isinstance(c, str) else None
        if e and e.lower() not in [s.lower() for s in seen]:
            seen.append(e)
    return seen


def account_email(files: dict, h: str | None = None) -> str | None:
    """这组登录文件是哪个号。文件里看不出（或有两个号的文件并存）时问 agy。"""
    if not files:
        return None
    found = emails_in(files)
    if len(found) == 1:
        return found[0]
    ok, email, _ = login_status(h)
    return email if ok else None


def has_refresh_token(files: dict) -> bool:
    for c in files.values():
        if isinstance(c, str):
            try:
                tok = json.loads(c).get("token")
            except (ValueError, AttributeError):
                continue
            if isinstance(tok, dict) and tok.get("refresh_token"):
                return True
    return False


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


def upsert(pool: dict, email: str, files: dict, usage: dict | None = None) -> tuple[int, bool]:
    i = find_index(pool, email)
    added = i < 0
    if added:
        pool["accounts"].append({"email": email, "files": files, "saved_at": now_iso()})
        i = len(pool["accounts"]) - 1
    else:
        acc = pool["accounts"][i]
        if acc.get("files") != files:
            acc["files"] = files
            acc["saved_at"] = now_iso()
        acc.pop("broken", None)
    if usage:
        pool["accounts"][i]["usage"] = usage
    return i, added


def resolve(pool: dict, target: str, current: int) -> int:
    accounts = pool["accounts"]
    n = len(accounts)
    if n == 0:
        raise SwapError("账号池是空的：先 `agyswap save` 存当前号，或 `agyswap add` 登录新号")
    t = target.strip()
    if t.lower() in ("next", "下一个"):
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
        for k in ("XDG_CONFIG_HOME", "XDG_DATA_HOME", "XDG_CACHE_HOME", "XDG_STATE_HOME"):
            env.pop(k, None)
    return env


def _run_agy(args: list[str], h: str | None = None, timeout: int = 90) -> subprocess.CompletedProcess:
    ensure_private_dir(data_dir())
    return subprocess.run([agy_bin(), *args], env=agy_env(h), cwd=h or data_dir(),
                          stdin=subprocess.DEVNULL, capture_output=True, text=True, timeout=timeout)


def query_usage(h: str | None = None) -> tuple[dict | None, str | None]:
    """查 h 这个 HOME 里登录着的号的额度，返回 (额度快照, 错误说明)。"""
    try:
        r = _run_agy(["usage", "--json"], h)
    except subprocess.TimeoutExpired:
        return None, "agy usage 超时"
    except OSError as e:
        return None, f"运行 agy 失败：{e}"
    try:
        d = json.loads(r.stdout)
    except ValueError:
        msg = (r.stderr or r.stdout).strip()
        return None, (msg[-300:] if msg else f"agy usage 退出码 {r.returncode}")
    if not isinstance(d, dict) or d.get("status") != "SUCCESS":
        msg = (d.get("error") or d.get("response") or d.get("status")) if isinstance(d, dict) else d
        return None, str(msg)[:300]
    buckets = {}
    groups = (((d.get("command") or {}).get("data") or {}).get("groups")) or []
    for g in groups:
        for b in (g or {}).get("buckets") or []:
            if isinstance(b, dict) and b.get("id"):
                buckets[b["id"]] = {"remaining": b.get("remaining_fraction"), "reset": b.get("reset_time")}
    if not buckets:
        return None, "agy usage 没返回额度"
    return {"at": now_iso(), "buckets": buckets}, None


def login_status(h: str | None = None) -> tuple[bool, str | None, str]:
    try:
        r = _run_agy(["login", "--status"], h, timeout=60)
    except (subprocess.TimeoutExpired, OSError) as e:
        return False, None, str(e)
    out = (r.stdout + r.stderr).strip()
    m = re.search(r"Signed in as ([^\s()]+@[^\s()]+)", out)
    email = m.group(1).rstrip(".") if m else None
    return r.returncode == 0 and email is not None, email, out


def _is_auth_error(msg: str | None) -> bool:
    m = (msg or "").lower()
    return any(h in m for h in AUTH_ERROR_HINTS)


def _seed_install_id(tmp: str) -> None:
    """让临时目录里的 agy 用和本机相同的安装编号，在谷歌那边看起来还是同一台机器。"""
    src = os.path.join(home(), INSTALL_ID)
    if os.path.isfile(src):
        dst = os.path.join(tmp, INSTALL_ID)
        os.makedirs(os.path.dirname(dst), mode=0o700, exist_ok=True)
        shutil.copyfile(src, dst)


@contextlib.contextmanager
def isolated_home(files: dict, prefix: str = "iso-"):
    ensure_private_dir(data_dir())
    tmp = tempfile.mkdtemp(prefix=prefix, dir=data_dir())
    try:
        _seed_install_id(tmp)
        apply_files(tmp, files, {})
        yield tmp
    finally:
        shutil.rmtree(tmp, ignore_errors=True)


def cleanup_stale(max_age: int = 1800) -> None:
    """清掉崩溃时留下的临时查询目录（里面有登录副本）。login-* 是特意留的，不动。"""
    try:
        names = os.listdir(data_dir())
    except FileNotFoundError:
        return
    now = time.time()
    for n in names:
        if n.startswith(("iso-", "probe-")):
            p = os.path.join(data_dir(), n)
            with contextlib.suppress(OSError):
                if os.path.isdir(p) and now - os.lstat(p).st_mtime > max_age:
                    shutil.rmtree(p, ignore_errors=True)


def query_account(acc: dict) -> tuple[dict | None, str | None]:
    """不切号，查池里某个号的额度：把它的登录放进临时目录让 agy 在那里查。"""
    with isolated_home(acc["files"]) as h:
        usage, err = query_usage(h)
        fresh = discover(h)
    if fresh and [e.lower() for e in emails_in(fresh)] == [acc["email"].lower()]:
        acc["files"] = fresh  # agy 可能刷新了令牌，留最新的
    if usage:
        acc["usage"] = usage
        acc.pop("broken", None)
    elif _is_auth_error(err):
        acc["broken"] = True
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

def _parse_time(s) -> dt.datetime | None:
    if not isinstance(s, str) or not s or s.startswith("0001-"):
        return None
    try:
        t = dt.datetime.fromisoformat(s.replace("Z", "+00:00"))
    except ValueError:
        return None
    return t if t.tzinfo else t.replace(tzinfo=dt.timezone.utc)


def bucket_remaining(b: dict | None, now: dt.datetime) -> float | None:
    if not b:
        return None
    reset = _parse_time(b.get("reset"))
    if reset and reset <= now:
        return 1.0  # 这份快照之后已经过了恢复时间
    rem = b.get("remaining")
    if not isinstance(rem, (int, float)) or isinstance(rem, bool):
        return None
    return max(0.0, min(1.0, float(rem)))


def effective_remaining(usage: dict | None, scope: str, now: dt.datetime) -> float | None:
    """一个号「还能用多少」= 相关几个额度里最少的那个（0~1）。"""
    if not usage:
        return None
    buckets = usage.get("buckets") or {}
    ids = ["gemini-5h", "gemini-weekly"] + (["3p-5h", "3p-weekly"] if scope == "all" else [])
    vals = [v for v in (bucket_remaining(buckets.get(i), now) for i in ids) if v is not None]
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
    rem = bucket_remaining(b, now)
    if b is None:
        return "-"
    if rem is None:
        return "?"
    pct = round(rem * 100)
    s = f"{pct}%"
    reset = _parse_time(b.get("reset"))
    if pct < 100 and reset and reset > now:
        s += f" {_dur((reset - now).total_seconds())}后满"
    return s


def fmt_age(at: str | None, now: dt.datetime) -> str:
    t = _parse_time(at)
    if not t:
        return "-"
    sec = (now - t).total_seconds()
    if sec < 90:
        return "刚刚"
    if sec < 3600:
        return f"{int(sec // 60)}分钟前"
    if sec < 86400:
        return f"{int(sec // 3600)}小时前"
    return t.astimezone(BJT).strftime("%m-%d %H:%M")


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
    print("百分比是剩余额度，「后满」是离完全恢复还有多久；* 是 agy 现在登录的号。")


def _sync_active(pool: dict, cur: int, active: str, usage: dict | None) -> dict:
    """把当前登录的最新文件（agy 可能刚刷新过令牌）和额度存回池里。"""
    fresh = discover()
    if fresh and [e.lower() for e in emails_in(fresh)] == [active.lower()]:
        pool["accounts"][cur]["files"] = fresh
    if usage:
        pool["accounts"][cur]["usage"] = usage
        pool["accounts"][cur].pop("broken", None)
    return fresh


# ---------------------------------------------------------------- 切号

def do_switch(pool: dict, idx: int, live: dict, active: str | None, cur: int,
              no_usage: bool, say) -> str:
    """把 agy 的登录换成池里第 idx 个号。调用方要拿着 pool_lock。返回一句结果。"""
    target = pool["accounts"][idx]
    temail = target["email"]
    h = home()

    # 1. 先把要切走的号存好（不在池里的自动存进去），再动 agy 的登录文件
    if active:
        if cur < 0:
            cur, _ = upsert(pool, active, live)
            say(f"agy 现在登录的 {active} 原来不在池里，已先存为 #{cur + 1}。")
        else:
            pool["accounts"][cur]["files"] = live
        if not no_usage:
            usage, _err = query_usage()
            fresh = _sync_active(pool, cur, active, usage)
            if fresh and [e.lower() for e in emails_in(fresh)] == [active.lower()]:
                live = fresh
    elif live:
        bak = os.path.join(data_dir(), "unrecognized-" + dt.datetime.now(BJT).strftime("%Y%m%d-%H%M%S") + ".json")
        atomic_write(bak, json.dumps(live, ensure_ascii=False, indent=2))
        say(f"agy 现在的登录文件认不出是哪个号，已备份到 {bak}")
    save_pool(pool)

    # 2. 放入目标账号的登录文件，拿走切走那个号的
    apply_files(h, target["files"], live)

    def rollback(reason: str):
        apply_files(h, live, target["files"])
        back = active or "原来的状态"
        raise SwapError(f"切到 #{idx + 1} {temail} 后 agy 用不了这个登录（{reason}），已恢复 {back}。"
                        f"这个号可能要重新 `agyswap add` 登录。")

    # 3. 验证：agy 认得这个登录，并且能查到额度
    ok, st_email, out = login_status()
    if not ok or not st_email or st_email.lower() != temail.lower():
        target["broken"] = True
        save_pool(pool)
        rollback(out.splitlines()[-1] if out else "agy login --status 失败")
    note = ""
    if not no_usage:
        usage, err = query_usage()
        if usage:
            _sync_active(pool, idx, temail, usage)
        elif _is_auth_error(err):
            target["broken"] = True
            save_pool(pool)
            rollback(err)
        else:
            note = f"（查额度失败：{err}，可能只是网络问题，号已经切过去了）"
    target.pop("broken", None)
    pool["last_switch_at"] = now_iso()
    save_pool(pool)
    return f"已切换到 #{idx + 1} {temail}{note}"


def live_state(pool: dict) -> tuple[dict, str | None, int]:
    live = discover()
    active = account_email(live)
    return live, active, find_index(pool, active)


# ---------------------------------------------------------------- 命令

def cmd_list(args) -> int:
    cleanup_stale()
    warn = []
    with pool_lock():
        pool = load_pool()
        live, active, cur = live_state(pool)
        if live and active and not args.cached:
            usage, err = query_usage()
            if cur >= 0:
                _sync_active(pool, cur, active, usage)
            if not usage:
                warn.append(f"查当前号额度失败：{err}")
        if args.refresh:
            for i, a in enumerate(pool["accounts"]):
                if i == cur:
                    continue
                _usage, err = query_account(a)
                if err:
                    warn.append(f"查 #{i + 1} {a['email']} 额度失败：{err}")
        save_pool(pool)
    if args.json:
        out = {"active": active, "accounts": [
            {"index": i + 1, "email": a["email"],
             "active": bool(active) and a["email"].lower() == active.lower(),
             "broken": bool(a.get("broken")), "usage": a.get("usage")}
            for i, a in enumerate(pool["accounts"])]}
        print(json.dumps(out, ensure_ascii=False, indent=2))
        return 0
    if pool["accounts"]:
        print_table(pool, active)
    else:
        print("账号池还是空的。")
    for w in warn:
        print(w)
    if not live:
        print("agy 现在没登录任何账号。")
    elif not active:
        print("agy 现在的登录认不出是哪个号。")
    elif cur < 0:
        print(f"agy 现在登录的 {active} 还不在池里，运行 `agyswap save` 存进来。")
    return 0


def cmd_save(args) -> int:
    with pool_lock():
        pool = load_pool()
        live, active, _cur = live_state(pool)
        if not live:
            raise SwapError("agy 现在没登录，没东西可存")
        if not active:
            raise SwapError("agy 现在的登录认不出是哪个号，没存")
        i, added = upsert(pool, active, live)
        save_pool(pool)
    print(f"{'已加入' if added else '已更新'} #{i + 1} {active}")
    if not has_refresh_token(live):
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


def _import_login_home(src: str, no_usage: bool) -> tuple[int, bool, str, str | None]:
    """从一个登录过的 HOME 目录里取出登录文件，验证后存进池里。"""
    files = discover(src)
    if not files:
        raise SwapError(f"没找到 agy 写下的登录文件。目录里有：{_listing(src)}")
    email = account_email(files, src)
    if not email:
        raise SwapError("登录文件里看不出是哪个号，agy 也说没登录")
    # 把取到的文件放进全新的目录，agy 必须能认出同一个号，才算取全了
    with isolated_home(files) as h2:
        ok, e2, out = login_status(h2)
    if not ok or not e2 or e2.lower() != email.lower():
        raise SwapError(f"取到的登录文件换个目录后 agy 认不出（{out or '无输出'}），没存进池里")
    usage, err = (None, None)
    if not no_usage:
        usage, err = query_usage(src)
        fresh = discover(src)
        if fresh and [e.lower() for e in emails_in(fresh)] == [email.lower()]:
            files = fresh  # 查额度时 agy 可能刷新了令牌，存最新的
    with pool_lock():
        pool = load_pool()
        i, added = upsert(pool, email, files, usage)
        save_pool(pool)
    return i, added, email, err


def cmd_add(args) -> int:
    cleanup_stale()
    ensure_private_dir(data_dir())
    if args.from_dir:
        src = os.path.abspath(args.from_dir)
        if not os.path.isdir(src):
            raise SwapError(f"{src} 不是目录")
        i, added, email, err = _import_login_home(src, args.no_usage)
        print(f"{'已加入' if added else '已更新'} #{i + 1} {email}（从 {src} 导入，这个目录没动，确认没问题后自己删）")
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
            if not discover(tmp):
                if r.returncode != 0:
                    keep = False
                    raise SwapError("没有登录成功，账号池没变")
                raise SwapError(f"agy 说登录好了，但没找到它写下的登录文件。目录先留着没删：{tmp}，"
                                f"里面有：{_listing(tmp)}")
            try:
                i, added, email, err = _import_login_home(tmp, args.no_usage)
            except SwapError as e:
                raise SwapError(f"{e}。登录目录先留着没删：{tmp}（可以之后 `agyswap add --from {tmp}` 再试）") from e
            keep = False
        except KeyboardInterrupt:
            keep = bool(discover(tmp))
            raise
        finally:
            if not keep:
                shutil.rmtree(tmp, ignore_errors=True)
        print(f"\n{'已加入' if added else '已更新'} #{i + 1} {email}")
    if err:
        print(f"（查新号额度失败：{err}）")
    live = discover()
    now_email = account_email(live) if live else None
    print(f"agy 当前登录没变，还是 {now_email or '（没登录）'}；要换过去运行 `agyswap use {i + 1}`。")
    return 0


def cmd_use(args) -> int:
    cleanup_stale()
    with pool_lock():
        pool = load_pool()
        live, active, cur = live_state(pool)
        idx = resolve(pool, args.target, cur)
        target = pool["accounts"][idx]
        if active and active.lower() == target["email"].lower():
            if live != target.get("files"):
                target["files"] = live
                save_pool(pool)
            print(f"agy 已经是 #{idx + 1} {target['email']}，不用切。")
            return 0
        print(do_switch(pool, idx, live, active, cur, args.no_usage, print))
    if target.get("usage") and not args.no_usage:
        now = now_utc()
        bk = target["usage"].get("buckets") or {}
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
        _live, active, cur = live_state(pool)
        idx = resolve(pool, args.target, cur)
        email = pool["accounts"][idx]["email"]
        if not args.yes:
            if not sys.stdin.isatty() and not os.environ.get("AGYSWAP_ALLOW_NO_TTY"):
                raise SwapError("要确认才删；在脚本里用 -y")
            ans = input(f"从账号池删掉 #{idx + 1} {email}？只删池里存的这份，不动 agy 当前登录 [y/N] ")
            if ans.strip().lower() not in ("y", "yes"):
                raise SwapError("没删")
        del pool["accounts"][idx]
        save_pool(pool)
    print(f"已从池里删掉 {email}")
    if active and active.lower() == email.lower():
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


def cmd_status(args) -> int:
    pool = load_pool()
    live, active, cur = live_state(pool)
    if not live:
        print("agy 现在没登录。")
    elif not active:
        print("agy 现在的登录认不出是哪个号。")
    else:
        where = f"池里 #{cur + 1}" if cur >= 0 else "不在池里（`agyswap save` 存进来）"
        print(f"agy 登录的是：{active}（{where}）")
    ok, _email, out = login_status()
    print(f"agy login --status：{out or '无输出'}")
    pids = running_agy_pids()
    print(f"正在运行的 agy 进程：{len(pids)} 个" + (f"（PID {', '.join(map(str, pids))}）" if pids else ""))
    cfg = load_config()
    print(f"自动切换服务：{_service_state()}（剩余 ≤{cfg['threshold']}% 换号，每 {cfg['interval']} 秒查一次）")
    last = _parse_time(pool.get("last_switch_at"))
    if last:
        print(f"上次换号：北京时间 {last.astimezone(BJT).strftime('%m-%d %H:%M')}")
    print(f"账号池：{len(pool['accounts'])} 个号，存在 {pool_path()}")
    with contextlib.suppress(FileNotFoundError):
        kept = [n for n in os.listdir(data_dir()) if n.startswith("login-")]
        if kept:
            print("留着没删的登录目录（里面有登录，确认不要了再删）：" + "、".join(kept))
    return 0 if ok or not live else 1


def cmd_config(args) -> int:
    cfg = load_config()
    if not args.key:
        for k in CONFIG_DEFAULTS:
            print(f"{k} = {cfg[k]}    # {CONFIG_HELP[k]}")
        return 0
    if args.key not in CONFIG_DEFAULTS:
        raise SwapError(f"没有 {args.key} 这个配置项，可用的：{'、'.join(CONFIG_DEFAULTS)}")
    if args.value is None:
        print(cfg[args.key])
        return 0
    if args.key == "scope":
        if args.value not in ("gemini", "all"):
            raise SwapError("scope 只能是 gemini 或 all")
        val = args.value
    else:
        try:
            val = int(args.value)
        except ValueError:
            raise SwapError(f"{args.key} 要填整数") from None
        lo, hi = {"threshold": (0, 99), "interval": (60, 86400)}.get(args.key, (0, 86400 * 7))
        if not lo <= val <= hi:
            raise SwapError(f"{args.key} 要在 {lo} 到 {hi} 之间")
    with pool_lock():
        user = {}
        with contextlib.suppress(FileNotFoundError, ValueError):
            with open(config_path(), encoding="utf-8") as f:
                user = json.load(f)
        user[args.key] = val
        atomic_write(config_path(), json.dumps(user, ensure_ascii=False, indent=2) + "\n")
    print(f"{args.key} = {val}（自动切换服务下一轮就按新值来，不用重启）")
    return 0


# ---------------------------------------------------------------- 自动切换

def auto_cycle(cfg: dict) -> str:
    """查一次当前号额度，够低就换到最好的那个号。返回一句话说明这一轮做了什么。"""
    thr = cfg["threshold"] / 100.0
    scope = cfg["scope"]
    notes = []
    with pool_lock():
        pool = load_pool()
        live, active, cur = live_state(pool)
        if not live:
            return "agy 没登录，不动"
        if not active:
            return "agy 的登录认不出是哪个号，不动"
        if cur < 0:
            return f"当前登录的 {active} 不在池里，不接管（`agyswap save` 之后才管）"
        if len(pool["accounts"]) < 2:
            return f"池里只有 {active} 一个号，没处可换"
        usage, err = query_usage()
        _sync_active(pool, cur, active, usage)
        now = now_utc()
        if usage:
            rem = effective_remaining(usage, scope, now)
        elif _is_auth_error(err):
            pool["accounts"][cur]["broken"] = True
            rem = 0.0
            notes.append(f"{active} 登录失效（{err}）")
        else:
            save_pool(pool)
            return f"查 {active} 额度失败（{err}），这轮不动"
        save_pool(pool)
        if rem is None:
            return f"{active} 没有可判断的额度，不动"
        if rem > thr:
            return f"{active} 剩 {round(rem * 100)}%，够用"
        last = _parse_time(pool.get("last_switch_at"))
        if last and (now - last).total_seconds() < cfg["min_dwell"]:
            return f"{active} 剩 {round(rem * 100)}%，但刚换过号，先不换"

        # 当前号不够了：看别的号
        best, best_rem = -1, -1.0
        for i, a in enumerate(pool["accounts"]):
            if i == cur:
                continue
            at = _parse_time((a.get("usage") or {}).get("at"))
            if at is None or (now - at).total_seconds() > cfg["others_ttl"]:
                _u, qerr = query_account(a)
                if qerr:
                    notes.append(f"查 {a['email']} 失败：{qerr}")
            if a.get("broken"):
                continue
            r = effective_remaining(a.get("usage"), scope, now_utc())
            if r is not None and r > best_rem:
                best, best_rem = i, r
        save_pool(pool)
        extra = ("；" + "；".join(notes)) if notes else ""
        if best < 0 or best_rem <= thr or best_rem <= rem:
            return f"{active} 剩 {round(rem * 100)}%，别的号也没有更多的，等恢复{extra}"
        try:
            msg = do_switch(pool, best, live, active, cur, False, notes.append)
        except SwapError as e:
            return f"{active} 剩 {round(rem * 100)}%，想换号但没成：{e}"
        return f"{active} 剩 {round(rem * 100)}% → {msg}（它剩 {round(best_rem * 100)}%）{extra}"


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
        print(auto_cycle(load_config()))
        return 0

    def _term(_sig, _frm):
        raise SystemExit(0)

    signal.signal(signal.SIGTERM, _term)
    cfg = load_config()
    _log(f"agyswap auto 启动：剩余 ≤{cfg['threshold']}% 换号，每 {cfg['interval']} 秒查一次")
    last_msg, last_at = None, 0.0
    while True:
        try:
            cfg = load_config()  # 每轮重读，改配置不用重启
            msg = auto_cycle(cfg)
        except SwapError as e:
            msg = f"出错：{e}"
        except Exception as e:  # noqa: BLE001 —— 常驻进程不能因为一次意外就退出
            msg = f"意外错误：{e!r}"
        if msg != last_msg or time.time() - last_at > 3600:  # 没变化就一小时报一次平安
            _log(msg)
            last_msg, last_at = msg, time.time()
        cleanup_stale()
        time.sleep(max(60, int(cfg.get("interval", 300))))


# ---------------------------------------------------------------- 入口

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
    s.add_argument("-y", "--yes", action="store_true", help="不问直接删")
    s.set_defaults(func=cmd_rm)

    s = sub.add_parser("status", help="看 agy 现在登录的是谁、自动切换服务在不在跑")
    s.set_defaults(func=cmd_status)

    s = sub.add_parser("config", help="看或改自动切换的设置：agyswap config [项 [值]]")
    s.add_argument("key", nargs="?")
    s.add_argument("value", nargs="?")
    s.set_defaults(func=cmd_config)

    s = sub.add_parser("auto", help="自动切换（常驻；平时由后台服务 agyswap-auto 跑，不用手动开）")
    s.add_argument("--once", action="store_true", help="只查一轮就退出")
    s.set_defaults(func=cmd_auto)
    return p


def main(argv: list[str] | None = None) -> int:
    parser = build_parser()
    args = parser.parse_args(argv)
    if not getattr(args, "func", None):
        args = parser.parse_args(["list"])
    try:
        return args.func(args)
    except SwapError as e:
        print(f"agyswap：{e}", file=sys.stderr)
        return 1
    except KeyboardInterrupt:
        print("\nagyswap：已中断", file=sys.stderr)
        return 130


if __name__ == "__main__":
    sys.exit(main())
