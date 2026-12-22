#!/usr/bin/env python3
"""agyswap：给 agy（Antigravity CLI）切换 Google 账号，额度快用完时可以自动换号。

原理：在没有桌面钥匙串的 Linux 上，agy 把登录存成文件（见 KNOWN_FILES）。agyswap 把每个
账号的这组文件原样存进账号池，切号就是把选中账号的那组文件放回去、把别的号的拿走。

agyswap 自己不访问网络。额度数字来自 agy 自带的 `agy usage --json`（查询不耗额度）；
查「没在用的号」时，把它的登录放进一个临时目录、让 agy 在那里查，不碰当前登录。
加新号也是在临时目录里跑 `agy login --no-browser`，所以不用 /logout。

贯穿全文的规矩（都是三轮审查里踩出来的，改代码前先读）：

1. 「同一个邮箱」不等于「同一次登录」。刷新令牌相同才算同一次登录（same_login）。
   但「同一次登录」还不够拿来记账：要往池里收文件、记额度、标失效、说「切过去了」，必须是
   「读得全 + 认得出是一次登录 + 邮箱就是那个号 + 同一次登录」四样都对（is_login_of）。
2. 池里某个号的登录文件只在「刚刚验证成功」时才更新：在某个 HOME 里 `agy usage` 查成功、
   查完那里仍满足上面四样，才把那里的整组文件收进池。别的时候一概不同步。
   换成另一次登录时，额度和验证状态全部清零，不继承。
3. agy 和别的会话随时可能改登录文件，而我们锁不住它们。所以每次调用 agy 之后都先核对
   现场，再解读结果；变了就放弃，不记账、不覆盖。这只能把出事的空隙缩到很小，做不到绝对。
4. 现场的登录文件读不全（读失败、太大、不是普通文件）时，不动现场的任何登录文件，也不把
   现场收进池。（查别的号、从别的目录导入、删池里的记录不碰现场，不受这条限制。）
5. 切号先写切换记录再动文件：放入 → 验证 → 记账落盘 → 清记录。「记账落盘」是唯一的提交点
   （账号池里写上这次切换的编号 last_txn）。提交之前不管出什么事 —— 验证没过、出错、被打断、
   进程被杀 —— 这次切换都不算数，要把放进去的东西撤掉；提交之后出事，切换算数，只补收尾。
6. 撤的时候只动「这次切换自己放进去的东西」，而且动每个文件前都核对它还是刚才看到的样子。
   放入看步数；开始验证后 agy 可能改整组，计划外的变化还要有本进程核对过的证据。
   别的程序后来写的登录（另一个号、重新登录、退出登录、切换前那个号自己刷新过）一律不覆盖；
   分不清归谁的，不动、切换记录留着，交给人用 `agyswap recover` 处理。
"""
from __future__ import annotations

import argparse
import base64
import binascii
import collections
import contextlib
import contextvars
import datetime as dt
import fcntl
import hashlib
import io
import json
import math
import os
import re
import shutil
import signal
import stat
import subprocess
import sys
import tempfile
import threading
import time
import unicodedata

VERSION = "0.5.2"
POOL_VERSION = 5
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
# 认证来源或存储布局可能改变。除 ADC 外不假定具体语义；非空一律不支持。
AUTH_VARS = ("AGY_ADC_AUTH", "AGY_ACCOUNT", "AGY_CLI_FORCE_FILE_TOKEN_STORAGE", "AGY_CLI_TOKEN_SEEDED",
             "AGY_UNIFIED_LOGIN", "ANTIGRAVITY_CREDENTIAL_SCOPE")
REDIRECT_VARS = ("GEMINI_HOME", "ANTIGRAVITY_APP_DATA_DIR", "ANTIGRAVITY_CONFIG_REL_DIR",
                 "ANTIGRAVITY_GEMINI_DIR") + AUTH_VARS
BUCKETS = [
    ("gemini-5h", "Gemini 5h"),
    ("gemini-weekly", "Gemini 周"),
    ("3p-5h", "Claude/GPT 5h"),
    ("3p-weekly", "Claude/GPT 周"),
]
SCOPE_BUCKETS = {"gemini": ("gemini-5h", "gemini-weekly"),
                 "all": ("gemini-5h", "gemini-weekly", "3p-5h", "3p-weekly")}
# 直接行才可能证明失效；诊断反证只从原文查关键词，不猜 JSON 内消息的归属。
OTHER_SERVICE = re.compile(r"(?<![a-z])(mcp|github|gitlab|git|https credentials|remotes?|repositor(?:y|ies)|"
                           r"extensions?|plugins?)(?![a-z])", re.I)
ANSI_RE = re.compile(r"\x1b\[[0-9;?]*[ -/]*[@-~]")
SIGNED_IN = re.compile(r"Signed in as ([^\s@()<>\[\]{}\"\\,;:]+@[^\s@()<>\[\]{}\"\\,;:]+?)"
                       r"(?: \(Google OAuth\))?\.?")
MAIN_AUTH = re.compile(r"^(?:(?:you are )?not logged into antigravity(?:[.!](?:\s|$)|$)|"
                       r"not signed in to antigravity(?:[.!](?:\s|$)|$)|"
                       r"please sign in to view account usage\b|"
                       r"not signed in(?:\s+\(saved credentials are expired or revoked\)|"
                       r";\s*(?:run|launch)\s*['\"]?agy\s+login(?=['\"\s.]|$))|"
                       r"eligibility check failed:\s*post\s+[\"']https://(?:daily-)?cloudcode-pa\.googleapis\.com/"
                       r"v1internal:loadCodeAssist[\"']:\s*oauth2:\s*[\"']?invalid_grant\b)", re.I)
STATUS_OUT = re.compile(r"^not signed in(?:[.!](?:\s|$)|$)", re.I)
AUTH_401 = r"(?:401[ \t:()\"-]{0,12}unauthorized|unauthorized(?:[ \t]*\(?http)?[ \t:()\"-]{0,12}401\)?)"
# 通用文案必须整行匹配；只接受已知后缀，不能把任意同一行的续文当作可信诊断。
DIRECT_AUTH = re.compile(r'(?:not signed in|(?:oauth2:[ \t]*"?)?invalid_grant(?:"(?:[ \t]+'
                         r'"(?:Token has been expired or revoked\.|Bad Request)")?)?|'
                         r'unauthenticated(?::[ \t]+please sign in)?|unauthorized|(?:http[ \t]+)?' + AUTH_401 + r'|'
                         r'token (?:has been |is )?expired or revoked)[.!]?', re.I)
AUTH_FIELDS = {"status", "error", "message", "reason", "detail", "code"}
AUTH_CONTEXT_FIELDS = {"service", "provider", "component"}
# splitlines() 识别的非 LF 控制字符不能在一行的两端被 strip() 抹掉，也不能参与正证匹配。
NON_TERMINAL_LINE = re.compile(r"[\x00-\x08\x0b-\x1f\x7f-\x9f\u2028\u2029]")
BARE_401 = re.compile(r'(?:http[ \t]+)?401[.!]?', re.I)
STRUCTURED_OUTPUT = re.compile(r'\{|\[\s*(?:[\[\]{"]|\d+(?=\s*[,\]]))')
ESCAPED_DIAGNOSTIC = re.compile(r'\\(u[0-9a-fA-F]{4}|["\\/bfnrt])')
# 只豁免同一短语里明确点名的少数第三方。未知域名或动作（如 to continue）仍算反证。
FOREIGN_SIGN_IN = (r"\b(?:not\s+signed\s+in|(?:please\s+)?sign\s+in)\s+to\s+"
                   r"(?:(?:https?://)?(?:[a-z\d-]+\.)*(?:github\.com|gitlab\.com|slack\.com)"
                   r"|github|gitlab|slack|discord|google cloud|mcp(?:\s+server)?)"
                   r"(?!\.[\w.-])(?=[\s'\".,;!?/|)\]}]|$)")
AUTH_WARNING = re.compile(r"(?P<foreign>" + FOREIGN_SIGN_IN + r")|"
                          r"\b(?:not\s+signed\s+in|not\s+logged\s+into\s+antigravity|please\s+sign\s+in|"
                          r"sign\s+in\s+to|unauthenticated|invalid_grant|eligibility\s+check\s+failed|"
                          r"expired\s+or\s+revoked|run\s+['\"]?agy\s+login|unauthorized)\b", re.I)
SECRET_RE = re.compile(r"(ya29\.[\w.\-]+|1//[\w\-]+|eyJ[\w\-]+\.[\w\-]+\.[\w\-]+)")
CONFIG_DEFAULTS = {"threshold": 5, "interval": 300, "others_ttl": 900, "retry_failed": 120,
                   "min_dwell": 600, "broken_retry": 21600, "scope": "gemini", "turn_wait": 600}
CONFIG_RANGES = {"threshold": (0, 99), "interval": (60, 86400), "others_ttl": (0, 604800),
                 "retry_failed": (0, 604800), "min_dwell": (0, 604800), "broken_retry": (60, 604800),
                 "turn_wait": (0, 3600)}
CONFIG_HELP = {
    "threshold": "当前号剩余额度低于等于这个百分比就换号（0-99）",
    "interval": "每隔多少秒查一次当前号额度（至少 60）",
    "others_ttl": "别的号查成功后，多少秒内不重查",
    "retry_failed": "别的号查失败后，隔多少秒再试",
    "min_dwell": "换号后至少过多少秒才允许再换",
    "broken_retry": "登录失效的号每隔多少秒再试一次",
    "scope": "看哪些额度：gemini（只看 Gemini）或 all（连 Claude/GPT 一起看）",
    "turn_wait": "后台自动换号时，界面里有回合在跑就先等它跑完，最多等多少秒（0 = 不等；当前号剩 1% 以下也不等）",
}
LOCK_WAIT = 180          # 等账号池的锁最多等多少秒
RECHECK_AGE = 60         # 自动切换动手前，候选的检查结果超过这么多秒就当场再查
TURN_POLL = 5            # 等界面里的回合跑完时，多久问一次共享后台服务
TURN_ROUND = 60          # 等回合期间，最多隔这么久照常跑一轮（重查额度、重读配置、看暂停）
TURN_REARM = 30          # 回合刚停又接上时，至少隔这么久才再提前跑一轮
TURN_FLOOR = 0.01        # 当前号剩余不高于这个比例就不等回合了（见底了，回合自己也跑不下去）
TURN_STATUS_TIMEOUT = 10  # 问一次共享后台服务最多等多少秒
STATE_FIELDS = ("usage", "checked_at", "check_ok", "verified_at", "broken", "last_error", "last_kind",
                "live_rejects", "live_rejected_at", "auto_recheck")
LIVE_REJECT_LIMIT = 2    # 同一个号连着这么多次「换过去验证没过又撤回」，自动切换就按失效重试的间隔才再试它
JOURNAL_VERSION = 2
UNMANAGED_KEEP = 200     # 「被 rm 删掉的当前登录」最多记多少个

Q = collections.namedtuple("Q", "usage err kind")  # 一次查额度的结果；kind：ok / auth / other / error（矛盾）


class SwapError(Exception):
    pass


class LockBusy(SwapError):
    """等账号池的锁等超时了。"""


class Aborted(SwapError):
    """这次切换到此为止，自动切换这一轮不再试别的号。现场和记账情况以提示为准；
    已提交的切换也可能还留着记录（比如清记录没成、或发现附属文件归属不明）。"""


class Rejected(SwapError):
    """这个候选不能用，自动切换可以再核对现场、尝试下一个。要么记录本来就不合格、没动手，
    要么验证没过、撤回后与切换前逐字节相同且拒绝结果已记账。"""

    def __init__(self, message, journal=None):
        super().__init__(message)
        self.journal = journal  # 给自动循环传回切前复查之后的精确基准，不能用复查前的旧文件


class Unrecovered(SwapError):
    """这一次没能了结，先不切换；下次运行仍先尝试恢复，仍有疑问就留给人处理。"""


class _PauseBeforeQuery(Aborted):
    """在进程启动前看到暂停；这次调用肯定没有用过登录文件。"""


class _VerifyFailed(Exception):
    def __init__(self, reason: str, broken: bool = False, concurrent: bool = False, q=None):
        super().__init__(reason)
        self.reason, self.broken, self.concurrent = reason, broken, concurrent
        self.q = q  # 目标的额度其实查到了、只是不合要求时，带上这次真实的结果


class _Changed(Exception):
    """要动某个登录文件时，发现它已经不是预期的内容。"""

    def __init__(self, rel: str, observed=None):
        super().__init__(rel)
        self.rel = rel
        self.files = {} if observed is None else {rel: observed}  # 核对当场的字节，不另拍一次可能已变的快照


Out = collections.namedtuple("Out", "kind msg")  # 撤回的结果；kind：restored / settled / stuck


# ---------------------------------------------------------------- 路径

_paths = contextvars.ContextVar("paths", default=None)


def _raw_paths() -> tuple[str, str]:
    h = os.environ.get("HOME", "")
    if not os.path.isabs(h):
        raise SwapError("HOME 必须明确设置为非空的绝对路径，agyswap 不敢动")
    base = os.environ.get("XDG_DATA_HOME") or os.path.join(h, ".local", "share")
    return h, os.environ.get("AGYSWAP_DIR") or os.path.join(base, "agyswap")


def _directory(path: str) -> str:
    # 数据目录可以尚未创建；不能让 abspath 在解析符号链接前折叠 ..。
    if hasattr(os.path, "ALLOW_MISSING"):
        return os.path.realpath(path, strict=os.path.ALLOW_MISSING)
    try:
        return os.path.realpath(path, strict=True)
    except FileNotFoundError:
        return os.path.realpath(path)


def home() -> str:
    paths = _paths.get()
    return paths[0] if paths else os.path.realpath(_raw_paths()[0], strict=True)


def data_dir() -> str:
    paths = _paths.get()
    return paths[1] if paths else _directory(_raw_paths()[1])


@contextlib.contextmanager
def _command_paths():
    # 每条命令只解析一次；临时目录、备份、绑定和子进程必须使用相同的路径。
    raw = _raw_paths()
    token = _paths.set(raw)
    try:
        _paths.set((os.path.realpath(raw[0], strict=True), _directory(raw[1])))
        yield
    finally:
        _paths.reset(token)


def pool_path() -> str:
    return os.path.join(data_dir(), "accounts.json")


def config_path() -> str:
    return os.path.join(data_dir(), "config.json")


def journal_path() -> str:
    return os.path.join(data_dir(), "switch-journal.json")


def pause_path() -> str:
    return os.path.join(data_dir(), "paused")


def gate_path() -> str:
    return os.path.join(data_dir(), "gate.lock")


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


def _read_binding(link: str) -> str | None:
    try:
        return os.readlink(link)
    except FileNotFoundError:
        try:
            os.lstat(link)
        except FileNotFoundError:
            return None
        raise


def _bind(link: str, target: str) -> None:
    try:
        os.symlink(target, link)
    except FileExistsError:  # 另一条命令可能先绑定了，不覆盖它
        if os.readlink(link) != target:
            raise SwapError(f"绑定冲突：{link} 已指向别处，不能绑定到 {target}") from None
    else:
        _fsync_dir(os.path.dirname(link))


def _present(path: str) -> bool:
    try:
        os.lstat(path)
    except FileNotFoundError:
        try:
            os.lstat(path)
        except FileNotFoundError:
            return False
    return True


def _check_binding(*, create=False) -> None:
    """先查全所有方向，再占 HOME。半途退出，原 HOME 能看见要补哪一套。"""
    h, directory = home(), data_dir()
    link = os.path.join(h, ".agyswap.data")
    reverse = os.path.join(directory, ".agyswap.home")
    bound = _read_binding(link)
    owner = _read_binding(reverse)
    if owner is not None and owner != h:
        raise SwapError(f"数据目录 {directory} 已绑定 HOME {owner}，不能用于 {h}")
    if bound is None:
        default = os.path.join(h, ".local", "share", "agyswap")
        default_dir = _directory(default)
        if directory != default_dir:
            for name in ("switch-journal.json", "paused", "accounts.json"):
                path = os.path.join(default, name)
                if not _present(path):
                    continue
                raise SwapError(f"默认目录里有 {path}，请先确认原数据目录、暂停状态和账号池，"
                                "如有未了结的切换请在那里运行 agyswap recover")
        if owner is None and (directory != default_dir or os.path.commonpath((h, directory)) != h):
            for path in (journal_path(), pause_path(), pool_path()):
                if _present(path):
                    raise SwapError(f"{path} 是未绑定的历史状态，无法确认所属 HOME；请核实后手动建立绑定，"
                                    "如有未了结的切换再 recover")
    elif bound != directory:
        raise SwapError(f"这个 HOME 已绑定数据目录 {bound}，不能改用 {directory}；"
                        "请检查 AGYSWAP_DIR、XDG_DATA_HOME 和自动切换服务的设置")
    # 反向指到 HOME 锁的路径而不是 HOME 目录本身，避免在认证树里造出目录循环。
    claims = []
    for rel, tag in ((AUTH_DIR, "auth"), (CONF_DIR, "config")):
        path = os.path.join(h, rel)
        root = _directory(path)
        forward = os.path.join(h, ".agyswap." + tag)
        previous = _read_binding(forward)
        if previous is not None and previous != root:
            raise SwapError(f"{path} 已绑定 {previous}，真实目录变成了 {root}，请先核实归属")
        try:
            info = os.stat(path)
        except FileNotFoundError:
            # 不创建悬空链接的目标；普通缺失目录在首次管理时也要占住。
            if root != path and not os.path.isdir(os.path.dirname(path)):
                raise SwapError(f"无法确认 {path} 的绑定，请先核实目录链接") from None
            if os.path.islink(path):
                raise SwapError(f"无法确认 {path} 的绑定，请先核实目录链接") from None
        else:
            if not stat.S_ISDIR(info.st_mode):
                continue  # 没有可绑定的目录，现场快照按读不完整处理
        marker = os.path.join(root, ".agyswap.owner")
        target = os.path.join(h, ".agyswap.lock")
        existing = _read_binding(marker)
        if existing is not None and existing != target:
            raise SwapError(f"{root} 已绑定另一 HOME（{existing}），不能共用登录或配置目录")
        claims.append((root, marker, target, forward, existing, previous))
    if create:
        if bound is None:
            _bind(link, directory)
        if owner is None:
            _bind(reverse, h)
        for root, marker, target, forward, existing, previous in claims:
            if existing is None:
                os.makedirs(root, mode=0o700, exist_ok=True)
                _bind(marker, target)
            if previous is None:
                _bind(forward, root)


def check_env() -> None:
    hit = [v for v in REDIRECT_VARS if os.environ.get(v)]
    if not os.path.isabs(os.environ.get("HOME", "")):
        hit.append("HOME")
    xdg = os.environ.get("XDG_CONFIG_HOME")
    if xdg and (not os.path.isabs(xdg)  # 相对路径指到哪儿取决于在哪个目录运行，我们起 agy 时的目录又不一样
                or os.path.realpath(xdg) != os.path.realpath(os.path.join(home(), ".config"))):
        hit.append("XDG_CONFIG_HOME")  # 指到了别处：agy 放在配置目录下的那个登录文件可能跟着换地方
    if hit:
        raise SwapError(f"环境里设了 {'、'.join(hit)}，agy 的登录可能不在默认位置，agyswap 不敢动")
    _check_binding()


# ---------------------------------------------------------------- 文件

def ensure_private_dir(path: str) -> None:
    os.makedirs(path, mode=0o700, exist_ok=True)
    os.chmod(path, 0o700)


def _fsync_dir(d: str) -> None:
    dfd = os.open(d, os.O_RDONLY)
    try:
        os.fsync(dfd)
    finally:
        os.close(dfd)


def _temp_prefix() -> str:
    # 限定到本数据目录；旧版只有随机后缀，无法核实归属，不清。
    key = hashlib.sha256(os.fsencode(data_dir())).hexdigest()[:24]
    return f".agyswap-tmp-{key}-"


def atomic_write(path: str, data: str | bytes) -> None:
    """同目录临时文件写好、落盘，再一次性换上去；权限固定 0600。"""
    if isinstance(data, str):
        data = data.encode("utf-8")
    d = os.path.dirname(path)
    os.makedirs(d, mode=0o700, exist_ok=True)
    fd, tmp = tempfile.mkstemp(prefix=_temp_prefix(), dir=d)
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
    _fsync_dir(d)


# 只把当前调用持有的锁传给操作现场的 agy，不影响并发的隔离查询。
_live_fds = contextvars.ContextVar("live_fds", default=())


@contextlib.contextmanager
def pool_lock(wait: float | None = None):
    """先锁登录现场，再锁池；两把锁合用同一个等待期限。"""
    ensure_private_dir(data_dir())
    _check_binding(create=True)
    wait = LOCK_WAIT if wait is None else wait
    deadline = time.monotonic() + wait
    with contextlib.ExitStack() as stack:
        fds = []
        for path in (os.path.join(home(), ".agyswap.lock"), os.path.join(data_dir(), ".lock")):
            fd = os.open(path, os.O_RDWR | os.O_CREAT | os.O_NOFOLLOW, 0o600)
            if fd < 3:  # 子进程的标准流重定向会覆盖 0/1/2，pass_fds 也保不住
                low = fd
                try:
                    fd = fcntl.fcntl(low, fcntl.F_DUPFD_CLOEXEC, 3)
                finally:
                    os.close(low)
            stack.callback(os.close, fd)  # 不显式 LOCK_UN，继承该描述符的 agy 可能还在跑
            fds.append(fd)
            while True:
                try:
                    fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
                    break
                except BlockingIOError:
                    if time.monotonic() >= deadline:
                        raise LockBusy(f"别的 agyswap 或它启动的 agy 正占着账号池，等了 {int(wait)} 秒还没放开；"
                                       f"过一会儿再试") from None
                    time.sleep(0.2)
        stack.callback(_live_fds.reset, _live_fds.set(tuple(fds)))
        yield


@contextlib.contextmanager
def switch_gate():
    """一把只拿一瞬间的小锁，管「自动切换开始动手」和「pause」谁先谁后：
    自动切换在这把锁里看有没有暂停、再写下切换记录；pause 在这把锁里写暂停文件。
    所以 pause 一返回，自动切换要么还没开始（之后会看到暂停），要么切换记录已经写下（那一次会做完）。"""
    ensure_private_dir(data_dir())
    _check_binding(create=True)
    fd = os.open(gate_path(), os.O_RDWR | os.O_CREAT, 0o600)
    try:
        fcntl.flock(fd, fcntl.LOCK_EX)
        yield
    finally:
        os.close(fd)


def _raw_bytes(c) -> bytes | None:
    """登录文件内容（字符串，或 {"b64": …}）对应的字节；格式不对返回 None。"""
    if isinstance(c, str):
        try:
            return c.encode("utf-8")
        except UnicodeEncodeError:
            return None
    if isinstance(c, dict) and set(c) == {"b64"} and isinstance(c["b64"], str):
        try:
            return base64.b64decode(c["b64"], validate=True)
        except (binascii.Error, ValueError):
            return None
    return None


def _canonical(c):
    """同样的字节只用一种写法：能按 UTF-8 读成文字的写成字符串，读不成的写成 {"b64": …}（和 _read_known 一致）。
    调用前要先确认过 _valid_content。"""
    data = _raw_bytes(c)
    try:
        return data.decode("utf-8")
    except UnicodeDecodeError:
        return {"b64": base64.b64encode(data).decode("ascii")}


def _valid_content(c) -> bool:
    """格式对，而且没大到我们自己都读不回来（snapshot 不读超过 MAX_AUTH_FILE 的文件）。"""
    b = _raw_bytes(c)
    return b is not None and len(b) <= MAX_AUTH_FILE


def _content_bytes(c) -> bytes:
    if not _valid_content(c):
        raise SwapError("登录文件内容的格式不对，或者大得不正常")
    return _raw_bytes(c)


def _valid_files(files) -> bool:
    return isinstance(files, dict) and all(k in KNOWN_FILES and _valid_content(v) for k, v in files.items())


def _number(v) -> float | None:
    """额度比例：必须是 0~1 之间的正常数字，否则当没有。"""
    if isinstance(v, bool) or not isinstance(v, (int, float)):
        return None
    try:
        v = float(v)
    except OverflowError:
        return None
    return v if math.isfinite(v) and 0.0 <= v <= 1.0 else None


def _clean_usage(u):
    """池里存的额度快照：数字不合法的（旧版本可能存进了 NaN、无穷大）洗成「没有数字」，
    整个结构不对就当没有快照。登录文件是好的，不能让一份坏的额度缓存卡住所有命令。"""
    if not isinstance(u, dict) or not isinstance(u.get("buckets"), dict):
        return None
    buckets = {}
    for k, b in u["buckets"].items():
        if isinstance(k, str) and isinstance(b, dict):
            buckets[k] = {"remaining": _number(b.get("remaining")),
                          "reset": b.get("reset") if isinstance(b.get("reset"), str) else None}
    return {"at": u.get("at") if isinstance(u.get("at"), str) else None, "buckets": buckets}


def load_pool(*, required: bool = False) -> dict:
    """只在内存里迁移旧格式。首次启动可以没有池；判断事务是否提交时绝不能拿空池代替。"""
    p = pool_path()
    try:
        with open(p, encoding="utf-8") as f:
            data = json.load(f)
    except FileNotFoundError as e:
        if not required:
            try:
                os.lstat(p)  # 也防打开时一次假的 ENOENT、悬空链接
            except FileNotFoundError:
                return {"version": POOL_VERSION, "accounts": []}
        raise SwapError(f"找不到或打不开账号池文件 {p}，不能当成空池") from e
    except (ValueError, RecursionError) as e:
        raise SwapError(f"账号池文件 {p} 坏了（{e}），先别动它") from e
    return _validate_pool(data, p)


def _validate_pool(data, p: str) -> dict:
    """只处理私有的 JSON 解码结果。加载和发布前共用，不能原地迁移调用者的对象。"""
    if not isinstance(data, dict) or not isinstance(data.get("accounts"), list):
        raise SwapError(f"账号池文件 {p} 格式不对")
    ver = data.get("version")
    if type(ver) is not int or ver < 1:
        raise SwapError(f"账号池文件 {p} 格式版本不对，不能按旧版本迁移")
    if ver > POOL_VERSION:
        raise SwapError(f"账号池文件 {p} 是更新版本的 agyswap 写的（格式 {ver}，这个版本只认到 {POOL_VERSION}），"
                        f"不敢动它；请用新版本的 agyswap")
    migrated = ver != POOL_VERSION
    emails = set()
    for a in data["accounts"]:
        if not isinstance(a, dict) or not isinstance(a.get("email"), str):
            raise SwapError(f"账号池文件 {p} 里有一条看不懂的记录")
        # 不擅自合并异常记录；进入查找环节的邮箱一律没有首尾空白。
        if not a["email"] or a["email"] != a["email"].strip():
            raise SwapError(f"账号池文件 {p} 里有空邮箱或邮箱带首尾空白，请先核对并修好账号池")
        key = a["email"].lower()
        if key in emails:
            raise SwapError(f"账号池文件 {p} 里有重复邮箱（不分大小写），请先核对并修好账号池")
        emails.add(key)
        if "files" not in a and "credential" in a:  # 0.1 的格式：只有一个 credential 字符串
            a["files"] = {TOKEN_FILES[0]: a.pop("credential")}
        files = a.get("files")
        if not isinstance(files, dict) or not all(isinstance(k, str) and _raw_bytes(v) is not None
                                                  for k, v in files.items()):
            raise SwapError(f"账号池里 {a['email']} 的登录文件记录不对，先别动它")
        # 0.1 只存主令牌；0.2 枚举附件但会静默跳过读不到的文件。0.3 起已要求快照完整。
        if ver <= 2 and any(rel not in files for rel in AUX_FILES):
            a["legacy_aux_pending"] = True
        if not isinstance(a.get("other_files", {}), dict):
            raise SwapError(f"账号池里 {a['email']} 的 other_files 格式不对，先别动它")
        strange = {k: v for k, v in files.items() if k not in KNOWN_FILES}
        if strange:  # 旧版本收进来的、现在不认的文件：留着不丢，但永远不放回现场
            a.setdefault("other_files", {}).update(strange)
            a["files"] = {k: v for k, v in files.items() if k in KNOWN_FILES}
            migrated = True
        if "usage" in a:
            a["usage"] = _clean_usage(a["usage"])
    if not isinstance(data.get("unmanaged"), list):
        data.pop("unmanaged", None)
    data["version"] = POOL_VERSION
    if migrated:
        data["_migrated"] = True
    return data


def save_pool(pool: dict) -> None:
    ensure_private_dir(data_dir())
    clean = {k: v for k, v in pool.items() if not k.startswith("_")}
    try:  # 先确认新内容写得出来，再去另存旧文件，免得存不成还白留一份备份
        text = json.dumps(clean, ensure_ascii=False, indent=2, allow_nan=False) + "\n"
        _validate_pool(json.loads(text), pool_path())
    except (ValueError, RecursionError) as e:
        raise SwapError(f"账号池里有存不了的内容（{e}），没保存") from e
    if pool.get("_migrated"):
        # 既然读过旧池，它就必须能再读出来；不能把 stat / 读取失败当成新建。
        path = pool_path()
        before = os.lstat(path)
        if not stat.S_ISREG(before.st_mode):
            raise SwapError("旧池不是普通文件，未升级")
        with open(path, "rb", opener=_open_known) as src:
            stamp = _file_stamp(before)
            if _file_stamp(os.fstat(src.fileno())) != stamp:
                raise SwapError("旧池打开时已变化，未升级")
            original = src.read()
            if (len(original) != before.st_size or _file_stamp(os.fstat(src.fileno())) != stamp
                    or _file_stamp(os.lstat(path)) != stamp):
                raise SwapError("旧池读取不全或读取期间已变化，未升级")
        _publish_backup(f"accounts.json.before-{VERSION}-", original)
    atomic_write(pool_path(), text)
    pool.pop("_migrated", None)


def validate_config(key: str, value):
    if key not in CONFIG_DEFAULTS:
        raise SwapError(f"没有 {key} 这个配置项，可用的：{'、'.join(CONFIG_DEFAULTS)}")
    if key == "scope":
        if value not in ("gemini", "all"):
            raise SwapError("scope 只能是 gemini 或 all")
        return value
    if isinstance(value, str) and re.fullmatch(r"-?\d{1,12}", value.strip()):
        value = int(value.strip())
    if isinstance(value, bool) or not isinstance(value, int):
        raise SwapError(f"{key} 要填整数")
    lo, hi = CONFIG_RANGES[key]
    if not lo <= value <= hi:
        raise SwapError(f"{key} 要在 {lo} 到 {hi} 之间")
    return value


def _config_bytes() -> bytes | None:
    """只有打开和路径检查均报不存在，才允许从默认配置开始。"""
    p = config_path()
    try:
        f = open(p, "rb")
    except FileNotFoundError:
        try:
            os.lstat(p)
        except FileNotFoundError:
            return None
        raise OSError("配置文件仍在，但打不开") from None
    with f:
        before = os.fstat(f.fileno())
        raw = f.read()
        after = os.fstat(f.fileno())
    if (len(raw) != before.st_size or len(raw) != after.st_size
            or before.st_mtime_ns != after.st_mtime_ns):
        raise OSError("配置文件没读全或读取期间有变化")
    return raw


def _config_object(pairs: list[tuple[str, object]]) -> dict:
    obj = dict(pairs)
    if len(obj) != len(pairs):
        raise ValueError("JSON 对象含重复键")
    return obj


def _read_config(*, confirm=False) -> dict:
    try:
        raw = _config_bytes()
        if confirm and raw != _config_bytes():
            raise OSError("两次读到的配置不一致")
        user = {} if raw is None else json.loads(raw.decode("utf-8"), object_pairs_hook=_config_object)
    except (ValueError, OSError, RecursionError) as e:
        raise SwapError(f"配置文件读不了（{e}）") from e
    if not isinstance(user, dict):
        raise SwapError("配置文件格式不对，应当是 JSON 对象")
    return user


def load_config() -> tuple[dict, list[str]]:
    """有问题时，默认值只用于展示和决定下次轮询间隔，不代替用户配置执行。"""
    cfg = dict(CONFIG_DEFAULTS)
    problems = []
    try:
        user = _read_config()
    except SwapError as e:
        return cfg, [f"{e}，默认值仅供参考"]
    for k, v in user.items():
        if k not in CONFIG_DEFAULTS:
            continue
        try:
            cfg[k] = validate_config(k, v)
        except SwapError as e:
            problems.append(f"配置 {k}={v!r} 不合法（{e}），默认值 {CONFIG_DEFAULTS[k]} 仅供参考")
    return cfg, problems


# ---------------------------------------------------------------- 登录文件

class Snap:
    """某个 HOME 里 agy 登录文件的一次快照。"""
    __slots__ = ("files", "problems", "strangers")

    def __init__(self):
        self.files: dict = {}      # {相对路径: 内容}
        self.problems: list = []   # 读不全的文件；非空时不能做任何会改动的事
        self.strangers: list = []  # 名字像登录文件、但 agyswap 不认识的；只提醒，不碰


def _file_stamp(st):
    return (st.st_dev, st.st_ino, st.st_mode, st.st_size, st.st_mtime_ns, st.st_ctime_ns)


def _open_known(path, flags):
    # lstat 之后路径还可能被换成链接或管道；不能跟着读，也不能堵在 open。
    return os.open(path, flags | os.O_NOFOLLOW | os.O_NONBLOCK)


def _read_known(h: str, rel: str):
    """单文件取样；(None, None) 是尚待整组快照确认的缺失，不是删除证据。"""
    p = os.path.join(h, rel)
    try:
        st = os.lstat(p)
    except FileNotFoundError:
        return None, None
    except OSError as e:
        return None, f"{rel}（{e.strerror or e}）"
    if not stat.S_ISREG(st.st_mode):
        return None, f"{rel}（不是普通文件）"
    if st.st_size > MAX_AUTH_FILE:
        return None, f"{rel}（大得不正常）"
    changed = f"{rel}（读取时文件变了或长度不符）"
    try:
        with open(p, "rb", opener=_open_known) as f:
            if _file_stamp(os.fstat(f.fileno())) != _file_stamp(st):
                return None, changed
            data = f.read(MAX_AUTH_FILE + 1)
            if len(data) != st.st_size or _file_stamp(os.fstat(f.fileno())) != _file_stamp(st):
                return None, changed
    except OSError as e:
        return None, f"{rel}（{e.strerror or e}）"
    try:
        return data.decode("utf-8"), None
    except UnicodeDecodeError:
        return {"b64": base64.b64encode(data).decode("ascii")}, None


def _login_names(h: str, directory: str) -> list[str]:
    # 从上往下看，才能区分确实没建目录与路径中某一级是悬空链接。
    path = h
    for part in directory.split("/"):
        path = os.path.join(path, part)
        try:
            st = os.lstat(path)
        except FileNotFoundError:
            return []
        if stat.S_ISLNK(st.st_mode):
            st = os.stat(path)  # 悬空、循环或无权限都不能算不存在
        if not stat.S_ISDIR(st.st_mode):
            raise NotADirectoryError(f"{part} 不是目录")
    return os.listdir(path)  # 已发现目录，枚举又说它不存在也是读不全


def _read_snapshot(h: str) -> Snap:
    s = Snap()
    dirs = {}
    for d in (AUTH_DIR, CONF_DIR):
        try:
            dirs[d] = set(_login_names(h, d))
        except OSError as e:
            s.problems.append(f"{d}（{e.strerror or e}）")
    for rel in KNOWN_FILES:
        content, problem = _read_known(h, rel)
        d, name = os.path.split(rel)
        if problem:
            s.problems.append(problem)
        elif d in dirs and (name in dirs[d]) != (content is not None):
            s.problems.append(f"{rel}（文件读取与目录枚举不一致）")
        if content is not None:
            s.files[rel] = content
    known = {os.path.basename(r) for r in KNOWN_FILES if r.startswith(AUTH_DIR + "/")}
    for n in sorted(dirs.get(AUTH_DIR, ())):
        if "oauth-token" in n and n not in known and not n.startswith(("mcp-", ".agyswap-")):
            s.strangers.append(n)
    return s


def snapshot(h: str | None = None) -> Snap:
    """连续两遍整组逐文件相同才算完整；明确读错或矛盾不以重试掩盖。"""
    h = h or home()
    first = _read_snapshot(h)
    for _ in range(3):
        if first.problems:
            return first
        second = _read_snapshot(h)
        if second.problems or (first.files == second.files and first.strangers == second.strangers):
            return second
        first = second
    first.problems.append("登录文件连续读取不一致")
    return first


def _run_ops(h: str, ops: list, expect: dict | None) -> None:
    """按顺序执行 [(相对路径, 新内容；None 表示拿走)]，只碰 KNOWN_FILES。
    给了 expect（动之前每个文件应有的内容）时，动每个文件之前先核对它还是那个内容，
    不是就抛 _Changed —— 说明有别的程序刚改过，不能覆盖。拿走文件后把所在目录也落盘。"""
    for rel, content in ops:
        if rel not in KNOWN_FILES:
            raise SwapError(f"不认识的登录文件路径：{rel}")
        if content is not None:
            _content_bytes(content)  # 先把所有内容验一遍，别写到一半才发现格式不对、或者大得读不回来
    removed_from = []
    for rel, content in ops:
        if expect is not None:
            cur, problem = _read_known(h, rel)
            if problem or cur != expect.get(rel):
                raise _Changed(rel, cur)
        path = os.path.join(h, rel)
        if content is not None:
            atomic_write(path, _content_bytes(content))
            continue
        try:
            os.unlink(path)
        except (FileNotFoundError, NotADirectoryError):
            continue
        if os.path.dirname(path) not in removed_from:
            removed_from.append(os.path.dirname(path))
    for d in removed_from:
        _fsync_dir(d)


def apply_exact(h: str, files: dict, expect: dict | None = None) -> None:
    """让 h 里的登录文件正好等于 files。顺序固定：先放令牌文件、再拿走多余的令牌文件，最后才动附属文件。
    （切号不走这里：切号要一步一步记进切换记录，见 do_switch 和 switch_plan。这里用在临时目录和 recover --restore。）"""
    for rel in files:
        if rel not in KNOWN_FILES:
            raise SwapError(f"不认识的登录文件路径：{rel}")
    ops = [(rel, files[rel]) for rel in TOKEN_FILES if rel in files]
    ops += [(rel, None) for rel in TOKEN_FILES if rel not in files]
    ops += [(rel, files.get(rel)) for rel in AUX_FILES]
    _run_ops(h, ops, expect)


def _parse_time(s) -> dt.datetime | None:
    if not isinstance(s, str) or not s or s.startswith("0001-"):
        return None
    try:
        # agy 写的时间带 9 位小数，Python 只认 6 位
        t = dt.datetime.fromisoformat(re.sub(r"(\.\d{6})\d+", r"\1", s.replace("Z", "+00:00")))
    except ValueError:
        return None
    return t if t.tzinfo else t.replace(tzinfo=dt.timezone.utc)


def _bj(t: dt.datetime, fmt: str, label: str = "北京时间 ") -> str:
    """按北京时间显示（前面带上「北京时间」几个字）。年份顶到头的时间（比如手改的 9999 年）换时区会溢出，
    那就把原来的时间连同它的时区照原样显示，并且不标成北京时间。"""
    try:
        return label + t.astimezone(BJT).strftime(fmt)
    except (OverflowError, ValueError):
        return f"{t.isoformat()}（换算不了北京时间，照原样显示）"


def _tok(content) -> dict | None:
    """解析一个令牌文件；解析不了返回 None。"""
    if not isinstance(content, str):
        return None
    try:
        c = json.loads(content)
    except (ValueError, RecursionError):
        return None
    if not isinstance(c, dict):
        return None
    tok = c.get("token") if isinstance(c.get("token"), dict) else {}
    # JWT 只作身份线索，不验证签名，也不让某一处邮箱覆盖相互矛盾的线索。
    emails = [c.get("id_token_email")]
    for idt in (c.get("id_token"), tok.get("id_token")):
        if isinstance(idt, str) and idt.count(".") == 2:
            payload = idt.split(".")[1]
            try:
                claims = json.loads(base64.urlsafe_b64decode(payload + "=" * (-len(payload) % 4)))
            except (ValueError, TypeError, RecursionError):
                continue
            if isinstance(claims, dict):
                emails.append(claims.get("email"))
    emails = [e.strip() for e in emails if isinstance(e, str) and e.strip()]
    conflict = len({e.lower() for e in emails}) > 1
    email = emails[0] if emails and not conflict else None
    if email and not re.fullmatch(r"[^@\s]+@[^@\s.]+(?:\.[^@\s.]+)+", email):
        email = None

    def text(v):  # 令牌得是有内容的字符串；空的、全是空白的都不算
        return v if isinstance(v, str) and v.strip() else None

    return {"email": email, "email_conflict": conflict,
            "refresh": text(tok.get("refresh_token")), "access": text(tok.get("access_token"))}


def _secret(content) -> str:
    """一个令牌文件「是哪一次登录」的记号：刷新令牌，没有就用访问令牌，都没有就用内容摘要。"""
    t = _tok(content)
    if t and t["refresh"]:
        return "r:" + t["refresh"]
    if t and t["access"]:
        return "a:" + t["access"]
    return "raw:" + hashlib.sha256(json.dumps(content, sort_keys=True).encode("utf-8")).hexdigest()


def ident(files: dict) -> tuple[str, str | None]:
    """这组文件是什么状态：
    none 没登录 / ok 一次登录 / unknown 认不出 / mixed 两个号、或同一个号的两次登录混在一起。"""
    present = [rel for rel in TOKEN_FILES if rel in files]
    if not present:
        return "none", None
    toks = [_tok(files[rel]) for rel in present]
    if any(t is None or not t["email"] or not (t["refresh"] or t["access"]) for t in toks):
        return "unknown", None
    if len({t["email"].lower() for t in toks}) > 1 or len({_secret(files[rel]) for rel in present}) > 1:
        return "mixed", None
    return "ok", toks[0]["email"]


def login_key(files: dict) -> frozenset:
    """这组文件是「哪一次登录」：各令牌文件的登录记号的集合。只看记号，不看它放在哪个文件名下
    —— agy 自己可能把同一次登录从老文件名搬到新版文件名，那仍然是同一次登录。"""
    return frozenset(_secret(files[rel]) for rel in TOKEN_FILES if rel in files)


def same_login(a: dict, b: dict) -> bool:
    """是不是同一次登录（刷新令牌相同；访问令牌、过期时间、所在的文件名可以不同）。
    这只是比「登录记号」。要拿来记账、收文件，用 is_login_of。"""
    ka = login_key(a)
    return bool(ka) and ka == login_key(b)


def is_login_of(files: dict, email: str, like: dict | None = None) -> bool:
    """这组文件能不能算作 email 这个号的登录：认得出是一次登录、邮箱就是它；
    给了 like 时，还得和 like 是同一次登录。往池里收文件、记额度之前都要过这一关。"""
    state, who = ident(files)
    return state == "ok" and who.lower() == email.lower() and (like is None or same_login(files, like))


def record_ok(acc: dict) -> bool:
    """池里这条记录本身像不像样：文件格式对、大小正常，是一次认得出的登录，而且邮箱和记录写的一致。"""
    files = acc.get("files")
    return _valid_files(files) and is_login_of(files, acc["email"])


def _mark(files: dict) -> str:
    """一次登录的指纹（不含令牌本身），用来记「这次登录被用户从池里删掉了」。"""
    return hashlib.sha256("\n".join(sorted(login_key(files))).encode("utf-8")).hexdigest()[:32]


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
    return (now - t).total_seconds() if t is not None and t <= now else None


def _publish_backup(prefix: str, data: bytes, suffix: str = "") -> str:
    """内容落盘后才发布正式名。用硬链接保证即使重名也不替换旧备份。"""
    d = data_dir()
    fd, tmp = tempfile.mkstemp(prefix=_temp_prefix(), dir=d)
    try:
        with os.fdopen(fd, "wb") as out:
            out.write(data)
            out.flush()
            os.fsync(out.fileno())
        path = os.path.join(d, prefix + os.path.basename(tmp)[len(_temp_prefix()):] + suffix)
        os.link(tmp, path)
    finally:
        os.unlink(tmp)
    _fsync_dir(d)
    return path


ISOLATED_BACKUP = "replaced-isolated-"
UNADOPTED_BACKUP = "replaced-unadopted-"


def backup_files(files: dict, why: str, *, rotating: str | None = None, **extra) -> str:
    """默认无覆盖另存；现场不同版本的恢复材料可按邮箱轮替，只留最近一份。"""
    ensure_private_dir(data_dir())
    text = json.dumps({"why": why, "saved_at": now_iso(), "files": files, **extra}, ensure_ascii=False, indent=2)
    if rotating:
        key = hashlib.sha256(extra["email"].lower().encode("utf-8")).hexdigest()[:16]
        path = os.path.join(data_dir(), f"{rotating}{key}.json")
        atomic_write(path, text)
        return path
    stamp = dt.datetime.now(BJT).strftime("%Y%m%d-%H%M%S")
    return _publish_backup(f"replaced-{stamp}-", text.encode("utf-8"), ".json")


def backup_account(acc: dict, why: str, *, rotating: str | None = None) -> str:
    """另存池里一条记录的全部登录材料：登录文件，加上旧版本收进来、现在不认的那些（other_files）。"""
    extra = {"email": acc["email"]}
    if acc.get("other_files"):
        extra["other_files"] = acc["other_files"]
    return backup_files(acc["files"], why, rotating=rotating, **extra)


def _live_aux_changes(pool: dict, acc: dict, files: dict, *, saved: dict | None = None) -> dict:
    """列出这一份现场与池中附件的差异；其他号的同名内容只供提示。"""
    saved = acc["files"] if saved is None else saved
    changes = {}
    for rel in AUX_FILES:
        content = _raw_bytes(files.get(rel))
        if content == _raw_bytes(saved.get(rel)):  # 空文件 b'' 不是不存在 None
            continue
        kind = "缺少" if rel not in files else "新增" if rel not in saved else "内容变了"
        owners = [a["email"] for a in pool["accounts"] if a is not acc
                  and _raw_bytes(a["files"].get(rel)) == content] if rel in files else []
        changes[rel] = (kind, owners)
    return changes


def _aux_change_label(rel, kind, owners) -> str:
    match = f"，疑似 {'、'.join(owners)} 的旧会话写回来的" if owners else ""
    return f"{rel}（{kind}{match}）"


def _aux_change_notes(email: str, *samples: dict) -> list[str]:
    labels = dict.fromkeys(_aux_change_label(rel, kind, owners)
                           for changes in samples for rel, (kind, owners) in changes.items())
    return [f"查验 {email} 时看到附件 {label} 与池里不同，没收进池；"
            f"如需处理，先用 `agyswap status` 核对，只有现场仍是 {email} 且差异仍在才处理；"
            f"确认整组都属于 {email} 才用 `agyswap save`，否则先找回正确的一组。不要据此改其他号的附件。"
            for label in labels]


def _live_files_for_pool(acc: dict, before: dict, after: dict, *, migrate: bool = True) -> dict:
    """现场只信核对过的令牌；旧池只补查询前就有、且再次读到相同内容的缺记附件。"""
    saved = acc["files"]
    files = {r: after[r] for r in TOKEN_FILES if r in after}
    files.update({r: saved[r] for r in AUX_FILES if r in saved})
    if migrate and acc.get("legacy_aux_pending") is True:
        files.update({r: after[r] for r in AUX_FILES
                      if r in after and r not in saved and before.get(r) == after[r]})
    return files


def _same_token_names(before: dict, after: dict) -> bool:
    return all((r in before) == (r in after) for r in TOKEN_FILES)


def _live_aux_notes(pool: dict, acc: dict, before: dict, after: dict, *, saved: dict | None = None) -> list[str]:
    return _aux_change_notes(acc["email"], _live_aux_changes(pool, acc, before, saved=saved),
                             _live_aux_changes(pool, acc, after, saved=saved))


def new_account(email: str, files: dict) -> dict:
    return {"email": email, "files": dict(files), "saved_at": now_iso()}


def replace_login(acc: dict, files: dict) -> None:
    """把这条记录换成另一次登录：额度和验证状态都是上一次登录的，全部清掉，不继承。
    旧版本留下的 other_files 也是上一次登录的，跟着旧登录走（调用方先用 backup_account 另存）。"""
    acc["files"] = dict(files)
    acc["saved_at"] = now_iso()
    acc.pop("other_files", None)
    acc.pop("legacy_aux_pending", None)
    for k in STATE_FIELDS:
        acc.pop(k, None)


def record_check(acc: dict, q: Q, files: dict | None = None, *, isolated=False,
                 observed: dict | None = None, explicit_aux=False) -> str | None:
    """记下一次查额度的结果。查成功才算验证过；给了 files 时顺便把刚验证过的这组文件收进池。
    只有明确的认证错误才标登录失效。
    收文件、或显式提供观察所得的文件时，再核对它确实是这个号的这一次登录。
    save 明确认领变动的现场附件时，另存池里原组并返回备份路径。"""
    if observed is not None and not is_login_of(observed, acc["email"], like=acc["files"]):
        raise SwapError(f"内部核对没过：查询现场不是 {acc['email']} 的这一次登录，没有记")
    if files is not None and not (q.usage and _valid_files(files)
                                  and is_login_of(files, acc["email"], like=acc["files"])):
        raise SwapError(f"内部核对没过：要收进池的文件不是 {acc['email']} 的这一次登录，没有记")
    bak = None
    if files is not None and not isolated:
        # 即使摆上去的是池里那一份，也不能证明同代现场的后继来源。只看到相同的组，不算实际替换。
        if explicit_aux:
            bak = backup_account(acc, f"save 明确认领现场附件前的 {acc['email']}")
        if files != acc["files"]:
            if acc.get("isolated_update") and not explicit_aux:
                backup_account(acc, f"现场回写前保留隔离更新的 {acc['email']}", rotating=ISOLATED_BACKUP)
            acc.pop("isolated_update", None)
    acc.pop("auto_recheck", None)  # 这条记录已有一次新核对（或已记下切入的拒绝结果）
    acc["checked_at"] = now_iso()
    acc["last_kind"] = "other" if q.kind == "error" else q.kind
    if q.usage:
        acc["usage"] = q.usage
        acc["verified_at"] = q.usage["at"]
        acc["check_ok"] = True
        acc.pop("broken", None)
        acc.pop("last_error", None)
        if files is not None:
            acc["files"] = dict(files)
            acc.pop("legacy_aux_pending", None)
    else:
        acc["check_ok"] = False
        acc["last_error"] = (q.err or "")[:200]
        if q.kind == "auth":
            acc["broken"] = True
    return bak


def forget_unmanaged(pool: dict, files: dict) -> None:
    """这次登录被明确存进池了（save / add）：把「被删掉、不归池管」的记号去掉。"""
    marks = [m for m in pool.get("unmanaged", []) if m != _mark(files)]
    if marks:
        pool["unmanaged"] = marks
    else:
        pool.pop("unmanaged", None)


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
        # isdigit 对 ②、² 这类字符也是真，int() 却不认；超长的数字串 int() 也会报错
        if not (t.isascii() and len(t) <= 9):
            raise SwapError(f"没有「{t[:20]}」这个编号，池里一共 {n} 个；编号写普通数字")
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
    if re.fullmatch(r"[^@\s]+@[^@\s]+\.[^@\s.]+", t):
        # 写的是一个完整邮箱：只按完整邮箱找，绝不退回去按片段猜成另一个号
        raise SwapError(f"池里没有 {t} 这个账号，`agyswap` 看列表")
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
    env["HOME"] = h or home()
    if h:
        for k in ("XDG_CONFIG_HOME", "XDG_DATA_HOME", "XDG_CACHE_HOME", "XDG_STATE_HOME") + REDIRECT_VARS:
            env.pop(k, None)
    return env


def _redact(msg: str) -> str:
    return SECRET_RE.sub("[已隐藏]", msg or "")


_before_auto_spawn = contextvars.ContextVar("_before_auto_spawn", default=None)


@contextlib.contextmanager
def _auto_query_gate(gate):
    """仅在事务前的自动查询里设置子进程启动关口；等待输出和核对结果都不占关口锁。"""
    token = _before_auto_spawn.set(gate)
    try:
        yield
    finally:
        _before_auto_spawn.reset(token)


@contextlib.contextmanager
def _defer_interrupts():
    """只推迟 Python 会抛异常的信号；不用阻塞掩码启动，以免 agy 也一直屏蔽中断。
    默认动作的 SIGTERM 仍然是硬退出，靠继承锁和留存记号保护。"""
    # 只在正常等待时交付一次，交付前即关门：第二次信号不能打断进入 finally 的第一条语句。
    saved, pending = {}, []
    waiting = False

    def interrupt(n, frame):
        nonlocal waiting
        if waiting:
            waiting = False
            saved[n](n, frame)
        else:
            pending.append(n)

    def wait(proc, timeout):
        nonlocal waiting
        try:
            waiting = True
            if pending:
                interrupt(pending.pop(0), None)
            return proc.communicate(timeout=timeout)
        finally:
            waiting = False

    if threading.current_thread() is not threading.main_thread():
        yield wait
        return
    try:
        for sig in (signal.SIGINT, signal.SIGTERM):
            handler = signal.getsignal(sig)
            if callable(handler):
                saved[sig] = handler
                signal.signal(sig, interrupt)
        yield wait
    finally:
        for sig, handler in saved.items():
            signal.signal(sig, handler)
        if pending:
            signal.raise_signal(pending[0])


def _stop_unconfirmed(pid):
    # 不得展开任何外层上下文，包括隔离目录的 finally。
    try:
        reason = ("启动 agy 时未取得 PID，可能是系统资源不足，无法确认是否已启动" if pid is None else
                  f"无法确认 agy 子进程已退出（PID {pid}）")
        print(f"agyswap：{reason}，保留现场和记录。不要先删除临时目录或切换记录。"
              "请先确认相关进程已结束，再运行 agyswap status；如有未完成的切换，再运行 agyswap recover。",
              file=sys.stderr, flush=True)
    finally:
        os._exit(1)


def _reap_child(proc):
    if proc.pid is None:
        _stop_unconfirmed(proc.pid)
    if proc.returncode is None:
        try:
            proc.kill()
        finally:
            proc.wait(timeout=5)


def _run_child(argv, *, timeout=None, gate=None, **options):
    """构造期间就持有 Popen 对象。即使读启动错误管道失败，也能找到已经派生的 pid。"""
    proc = None
    with contextlib.ExitStack() as stack, _defer_interrupts() as wait:
        try:
            with gate() if gate else contextlib.nullcontext():
                cls = subprocess.Popen
                proc = cls.__new__(cls)
                proc.pid = proc.returncode = None
                try:
                    proc.__init__(argv, **options)
                except OSError as e:
                    if proc.pid is not None and proc.returncode is None:
                        # 这不是普通的额度查询错误；不能让上层把它作为可提交的结果。
                        raise SwapError(f"agy 派生后启动出错（{e}）") from e
                    raise
                stack.enter_context(proc)
            stdout, stderr = wait(proc, timeout)
            return subprocess.CompletedProcess(argv, proc.returncode, stdout, stderr)
        finally:
            try:
                if proc is not None:
                    _reap_child(proc)
            finally:
                if proc is not None and proc.returncode is None:
                    _stop_unconfirmed(proc.pid)


def _run_agy(args: list[str], h: str | None = None, timeout: int = 90) -> subprocess.CompletedProcess:
    ensure_private_dir(data_dir())
    argv = [agy_bin(), *args]
    # 输出固定按 UTF-8 读（不看运行环境的语言设置）；夹着读不出来的字节也不报错，换成替代符
    # flock 跟着打开的文件走。即使本进程被 SIGKILL，下一条命令也得等现场 agy
    # 关掉最后一份描述符，不能抢在它刷新写回之前撤回。隔离 HOME 不需要这两把锁。
    options = dict(env=agy_env(h), cwd=h or data_dir(), stdin=subprocess.DEVNULL,
                   pass_fds=_live_fds.get() if h is None else ())
    # 文本模式会把裸 CR 也改成 LF。先收字节，再解码，保留原始记录边界。
    result = _run_child(argv, gate=_before_auto_spawn.get(), timeout=timeout,
                        stdout=subprocess.PIPE, stderr=subprocess.PIPE, **options)
    result.stdout = result.stdout.decode("utf-8", errors="replace")
    result.stderr = result.stderr.decode("utf-8", errors="replace")
    return result


def _terminal_lines(stream: str) -> list[str]:
    return stream.replace("\r\n", "\n").split("\n")


def _direct_lines(stream: str) -> list[str]:
    # 完整 JSON 容器或字符串（包括看似日志标签的数组），以及貌似混入结构片段的流，都不取直接行。
    if STRUCTURED_OUTPUT.search(stream):
        return []
    if stream.lstrip(" \t\r\n").startswith(('[', '"')):
        try:
            json.loads(stream)
        except (ValueError, RecursionError):
            pass
        else:
            return []
    return [line.strip(" \t") for line in _terminal_lines(stream) if not NON_TERMINAL_LINE.search(line)]


def _error_text(line: str) -> str:
    return re.sub(r"^Error:[ \t]+", "", line, count=1, flags=re.I)


def _auth_object(stream: str) -> dict | None:
    if not stream.lstrip(" \t\r\n").startswith("{"):
        return None

    def unique_keys(pairs):
        obj = {key.casefold(): val for key, val in pairs}
        if len(obj) != len(pairs):
            raise ValueError("认证输出含重复字段")
        return obj

    try:
        return json.loads(stream, object_pairs_hook=unique_keys)
    except (ValueError, RecursionError):
        return None


def _auth_field_text(value: object) -> str:
    if not isinstance(value, str) or "\n" in value:
        return ""
    return next((_error_text(line) for line in _direct_lines(value)), "")


def _stdout_auth_fields(obj: dict | None) -> list[str]:
    # 不能凭字段推断归属；有服务元数据时不取此对象的失效证据。
    if obj is None or AUTH_CONTEXT_FIELDS.intersection(obj):
        return []
    return [_auth_field_text(val) for key, val in obj.items() if key in AUTH_FIELDS]


def _known_auth_context(key: str, value: object) -> bool:
    """只接受空字段、固定状态或简单错误码，不尝试理解附带说明。"""
    if key not in AUTH_FIELDS:
        return False
    if value is None or value == "":
        return True
    if key == "status":
        return isinstance(value, str) and value.upper() in {"ERROR", "FAILED", "FAILURE"}
    return key == "code" and (type(value) is int or (
        isinstance(value, str) and value.isascii() and value.isdecimal()))


def _generic_auth(streams: tuple[str, ...], obj: dict | None, *, status: bool = False) -> bool:
    generic = STATUS_OUT if status else DIRECT_AUTH
    count = 0
    for idx, stream in enumerate(streams):
        if not stream.replace("\r\n", "\n").strip(" \t\n"):
            continue
        fields = obj if idx == 0 else _auth_object(stream)
        if fields is not None:
            for key, value in fields.items():
                if not status and idx == 0 and key in AUTH_FIELDS and generic.fullmatch(_auth_field_text(value)):
                    count += 1
                elif not _known_auth_context(key, value):
                    return False
        else:
            lines = [line.strip(" \t") for line in _terminal_lines(stream) if line.strip(" \t")]
            if len(lines) != 1 or not _direct_lines(lines[0]) or not generic.fullmatch(_error_text(lines[0])):
                return False
            count += 1
    return count == 1


def _ambiguous_401(streams: tuple[str, ...], stdout_obj: dict | None) -> bool:
    """裸 401 单独不是认证文案；它和无法归属的其它输出并存时，不给网络宽限。"""
    lines = [line.strip(" \t") for stream in streams for line in _terminal_lines(stream) if line.strip(" \t")]
    if len(lines) > 1 and any(BARE_401.fullmatch(_error_text(line)) for line in lines):
        return True
    # 允许字段里的字符串也可能是裸诊断；纯数字 code 不等于一条报错。
    if stdout_obj is None:
        return False
    markers = {key for key, value in stdout_obj.items() if key in AUTH_FIELDS - {"code"}
               and BARE_401.fullmatch(_auth_field_text(value))}
    return bool(markers) and (any(not _known_auth_context(key, val) for key, val in stdout_obj.items()
                                 if key not in markers) or any(stream.strip() for stream in streams[1:]))


def _main_auth(lines: list[str]) -> bool:
    # 独立且明确的主账号文案不依赖其它流的元数据。
    return any(not OTHER_SERVICE.search(line) and MAIN_AUTH.match(line) for line in lines)


def _auth_warnings(*streams: str) -> bool:
    def unescape(match):
        return chr(int(match[1][1:], 16)) if match[1].startswith("u") else json.loads('"' + match[0] + '"')

    decoded = []
    for stream in streams:
        for _ in range(2):
            stream = ESCAPED_DIAGNOSTIC.sub(unescape, stream)
        decoded.append(ANSI_RE.sub("", stream))
    # 除了各自的全文，还检查跨流断开的短语。不能靠另一流的文字取消本流已有的反证。
    return any(not hit['foreign'] for text in (*decoded, "\n".join(decoded)) for hit in AUTH_WARNING.finditer(text))


def _signed_in_emails(stdout: str | None) -> set[str]:
    """只有 stdout 中完整、直接的状态行能提供正面身份证据。"""
    return {match[1].lower() for line in _direct_lines(ANSI_RE.sub("", stdout or ""))
            if (match := SIGNED_IN.fullmatch(line))}


def classify_error(stdout: str | None, *other_streams: str | None, usage_success=False) -> str:
    """包装里的提示只用来否决，绝不作为登录失效的证据。"""
    stdout = ANSI_RE.sub("", stdout or "")
    streams = (stdout, *(ANSI_RE.sub("", stream or "") for stream in other_streams))
    warning = _auth_warnings(*streams)
    if usage_success or (warning and any(_signed_in_emails(stream) for stream in streams)):
        return "error" if warning else "other"
    obj = _auth_object(stdout)
    lines = [_error_text(line) for stream in streams for line in _direct_lines(stream)] + _stdout_auth_fields(obj)
    if _main_auth(lines) or _generic_auth(streams, obj):
        return "auth"
    return "error" if warning or _ambiguous_401(streams, obj) else "other"


def _fail(full: str | None, fallback: str, *, stderr: str | None = None) -> Q:
    """失败结果：先在完整输出上判断是不是认证错误，再截短用于显示。"""
    shown = _redact(f"{full or ''}\n{stderr or ''}".strip())
    if len(shown) > 300:
        shown = shown[:140] + " … " + shown[-150:]
    q = Q(None, shown or fallback, classify_error(full, stderr))
    return q._replace(err=f"主账号状态互相矛盾或含糊：{q.err}") if q.kind == "error" else q


def query_usage(h: str | None = None) -> Q:
    """查 h 这个 HOME 里登录着的号的额度。"""
    try:
        r = _run_agy(["usage", "--json"], h)
    except subprocess.TimeoutExpired:
        return Q(None, "agy usage 超时", "other")
    except OSError as e:
        return Q(None, f"运行 agy 失败：{e}", "other")
    try:
        d = json.loads(r.stdout)
    except (ValueError, RecursionError):
        return _fail(r.stdout, f"agy usage 退出码 {r.returncode}", stderr=r.stderr)
    if not isinstance(d, dict) or d.get("status") != "SUCCESS" or r.returncode != 0:
        return _fail(r.stdout, f"agy usage 没成功（退出码 {r.returncode}）", stderr=r.stderr)
    if classify_error(r.stdout, r.stderr, usage_success=True) == "error":
        return Q(None, "主账号状态互相矛盾或输出无法核实，没能确认额度", "error")
    buckets = {}
    try:
        for g in d["command"]["data"]["groups"]:
            for b in g.get("buckets") or []:
                if isinstance(b.get("id"), str):
                    if b["id"] in buckets:
                        # 同一桶报了多次，剩余和恢复时间都不能靠数组顺序挑一个。
                        buckets[b["id"]] = {"remaining": None, "reset": None}
                        continue
                    reset = b.get("reset_time")
                    buckets[b["id"]] = {"remaining": _number(b.get("remaining_fraction")),
                                        "reset": reset if isinstance(reset, str) else None}
    except (KeyError, TypeError, AttributeError):
        return Q(None, "agy usage 返回的格式看不懂", "other")
    if not buckets:
        return Q(None, "agy usage 没返回额度", "other")
    return Q({"at": now_iso(), "buckets": buckets}, None, "ok")


def login_status(h: str | None = None, *, diagnostic=False) -> tuple[str, str | None, str]:
    """返回 (状态, 邮箱, 原始输出)。状态：in 已登录 / out 明确没登录 / error 没查成。"""
    try:
        r = _run_agy(["login", "--status"], h, timeout=60)
    except subprocess.TimeoutExpired:
        return "error", None, "agy login --status 超时"
    except OSError as e:
        return "error", None, f"运行 agy 失败：{e}"
    stdout, stderr = (ANSI_RE.sub("", stream or "") for stream in (r.stdout, r.stderr))
    out = _redact(f"{stdout}\n{stderr}".strip())
    found = _signed_in_emails(stdout)
    stderr_found = _signed_in_emails(stderr)
    warning = _auth_warnings(stdout, stderr)
    if r.returncode == 0 and len(found) == 1 and not (stderr_found - found) and not warning:
        return "in", next(iter(found)), out
    lines = [_error_text(line) for stream in (stdout, stderr) for line in _direct_lines(stream)]
    if r.returncode != 0 and not (found or stderr_found) and (
            _main_auth(lines) or _generic_auth((stdout, stderr), _auth_object(stdout), status=True)):
        return "out", None, out
    if warning and (r.returncode == 0 or found or stderr_found):
        return "error", None, f"{out}\n主账号状态互相矛盾或含糊"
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


KEEP_MARK = ".agyswap-keep"
CREATED_MARK = ".agyswap-created"


def _creation_id(path: str) -> bytes:
    st = os.lstat(path)
    return f"agyswap 0.5 {st.st_dev}:{st.st_ino}\n".encode("ascii")


def _created_here(path: str) -> bool:
    """目录名和年龄不是归属证明。旧版、复制来的目录、读不清的记号都不算。"""
    try:
        mark = os.path.join(path, CREATED_MARK)
        if not stat.S_ISREG(os.lstat(mark).st_mode):
            return False
        with open(mark, "rb") as f:
            return f.read(128) == _creation_id(path)
    except OSError:
        return False


def _can_clean(path: str) -> bool:
    if not _created_here(path):
        return False
    h = home()
    if (_read_binding(os.path.join(data_dir(), ".agyswap.home")) != h
            or _read_binding(os.path.join(h, ".agyswap.data")) != data_dir()):
        return False
    for root in (h, os.path.join(h, AUTH_DIR), os.path.join(h, CONF_DIR)):
        if os.path.commonpath((path, _directory(root))) == path:
            return False
    return True


def _auth_leftovers(path: str, *, known=False) -> bool:
    """只核对文件名，不读陌生材料。目录读不清也不能以整目录删除收尾。"""
    try:
        pending = [path]
        while pending:
            root = pending.pop()
            for name in os.listdir(root):
                entry = os.path.join(root, name)
                if os.path.relpath(entry, path) in KNOWN_FILES:
                    if known:
                        return True
                elif re.search(r"oauth[-_]?token|credential", name, re.I):
                    return True
                elif stat.S_ISDIR(os.lstat(entry).st_mode):
                    pending.append(entry)  # 不穿过指向外部目录的链接
    except OSError:
        return True
    return False


class _Iso:
    def __init__(self, path: str):
        self.path = path
        self.keep = False  # 设成 True：里面有（或可能有）还没存好的东西，退出时不删

    def protect(self):
        """真正要调 agy 之前，必须有即使硬退出也能保住副本的记号或名字。"""
        try:
            os.lstat(os.path.join(self.path, KEEP_MARK))
        except FileNotFoundError:
            kept = os.path.join(data_dir(), "kept-" + os.path.basename(self.path))
            os.rename(self.path, kept)  # 两条退路都失败：不启动 agy，此时副本还没刷新
            self.path = kept
        self.keep = True


@contextlib.contextmanager
def isolated_home(files: dict):
    """一个放着这组登录文件的临时 HOME。让 agy 在里面跑之前调用 iso.protect()，
    确认已经存好、或者确认没有要存的东西之后再把 keep 设回 False。退出时 keep 还是 True 的话，
    目录会改名成 kept-iso-* 留下来（里面先放一个记号，就算改名没成，清理时也不会删它）。"""
    ensure_private_dir(data_dir())
    _check_binding(create=True)
    iso = _Iso(tempfile.mkdtemp(prefix="iso-", dir=data_dir()))
    mark = os.path.join(iso.path, KEEP_MARK)
    kept = os.path.join(data_dir(), "kept-" + os.path.basename(iso.path))
    try:
        with open(os.path.join(iso.path, CREATED_MARK), "xb") as f:
            f.write(_creation_id(iso.path))
        _seed_install_id(iso.path)
        apply_exact(iso.path, files)
        # 进程被硬杀不会执行 finally，调用 agy 之前就要让清理程序看见记号。
        # 记号写不成还有改名这条退路，见 protect。
        with contextlib.suppress(OSError):
            with open(mark, "x", encoding="utf-8") as f:
                f.write("里面可能有还没存进账号池的登录副本\n")
        yield iso
    finally:
        unknown = _auth_leftovers(iso.path)
        if not iso.keep and not unknown:
            shutil.rmtree(iso.path, ignore_errors=True)
        elif iso.path != kept:
            try:
                os.rename(iso.path, kept)
                iso.path = kept
            except OSError as e:
                try:
                    os.lstat(mark)
                except FileNotFoundError:
                    print(f"agyswap：临时目录 {iso.path} 里有还没存好的登录副本，改名留存和放记号都没成（{e}）；"
                          f"它过 30 分钟可能被例行清理删掉，要留的话请现在把它改个名或者拷走。", file=sys.stderr)
                except OSError as err:
                    print(f"agyswap：临时目录 {iso.path} 改名没成（{e}），也没法确认留存记号（{err}），"
                          "请现在把登录副本拷走。", file=sys.stderr)
                else:
                    print(f"agyswap：临时目录 {iso.path} 里有还没存好的登录副本，改名留存没成（{e}），"
                          f"目录还在原处，别删。", file=sys.stderr)
        if unknown:
            print(f"agyswap：有陌生认证文件或目录读不清，已保留 {iso.path}，请人工核实。", file=sys.stderr)


def cleanup_stale(max_age: int = 1800) -> None:
    """旧名字不构成创建证明。任一检查读不清就跳过该项，不追随链接。"""
    now = time.time()
    pattern = re.compile(re.escape(_temp_prefix()) + r"[a-z0-9_]{8}")
    for d in (data_dir(), os.path.join(home(), AUTH_DIR), os.path.join(home(), CONF_DIR)):
        with contextlib.suppress(OSError):
            for n in os.listdir(d):
                p = os.path.join(d, n)
                with contextlib.suppress(OSError):
                    if pattern.fullmatch(n):
                        st = os.lstat(p)
                        if (stat.S_ISREG(st.st_mode) and st.st_uid == os.geteuid() and st.st_nlink == 1
                                and stat.S_IMODE(st.st_mode) == 0o600 and now - st.st_mtime > max_age):
                            os.unlink(p)
                        continue
                    if d != data_dir() or not n.startswith(("iso-", "probe-")):
                        continue
                    st = os.lstat(p)
                    if not stat.S_ISDIR(st.st_mode) or now - st.st_mtime <= max_age or not _can_clean(p):
                        continue
                    try:
                        os.lstat(os.path.join(p, KEEP_MARK))
                    except FileNotFoundError:  # 只有确定没有记号才删；其余读取错误由外层跳过
                        names = os.listdir(p)
                        if (KEEP_MARK not in names and CREATED_MARK in names and not _auth_leftovers(p)
                                and os.path.samestat(st, os.lstat(p)) and not _present(os.path.join(p, KEEP_MARK))):
                            shutil.rmtree(p, ignore_errors=True)


def _iso_same(iso: _Iso, email: str, files: dict) -> dict | None:
    """临时目录里是不是还是 email 的这一次登录、读得全。是就返回那里最新的文件，不是返回 None。"""
    snap = snapshot(iso.path)
    if snap.problems or not is_login_of(snap.files, email, like=files):
        return None
    return snap.files


def query_account(pool: dict, i: int) -> Q:
    """不切号，查池里第 i 个号的额度：把它的登录放进临时目录让 agy 在那里查。
    查完先核对临时目录里还是不是这个号的这次登录；结果当场写进池文件，没写成就把临时目录留着。"""
    acc = pool["accounts"][i]
    if not record_ok(acc):
        return Q(None, "池里这条记录不对劲（认不出或混着别的登录）", "other")
    with isolated_home(acc["files"]) as iso:
        iso.protect()  # 从这里起 agy 可能刷新令牌：存好之前出任何事，这个目录都留着
        try:
            q = query_usage(iso.path)
        except _PauseBeforeQuery:
            iso.keep = False  # 确定没有启动 agy，这份临时登录没变，不用留
            raise
        got = _iso_same(iso, acc["email"], acc["files"])
        if got is None:
            q = Q(None, "临时目录里的登录文件读不全或变了样，这次结果不算", "other")
        take = got
        if got is not None and set(got) != set(acc["files"]):
            # 文件组的形状和池里不一样（多了或少了一个文件）：再读一次确认。一次假的「不存在」之类的读错
            # 不能让池里那个号的附属文件就此消失；两次读到的不一样，这次只记额度结果，不收文件。
            if _iso_same(iso, acc["email"], acc["files"]) != got:
                take = None
        unchanged = got == acc["files"]
        record_check(acc, q, files=take if q.usage else None, isolated=True)
        if q.usage and take is not None and not unchanged:
            acc["isolated_update"] = True
        save_pool(pool)
        # 没查成不等于没刷新；读不全、身份变化或有未入池的改动都留给人。
        iso.keep = not ((q.usage and take is not None) or unchanged)
    if iso.keep and not q.usage:
        # 退出隔离目录之后才知道实际留存路径。只用于这一次提示，不写进池里。
        q = q._replace(err=f"{q.err}；隔离登录副本留在 {iso.path}，请先核实，别直接删除。")
    return q


def running_agy_pids() -> tuple[list[int] | None, bool]:
    """返回认出的 PID 和是否有读不清的进程；整个列表不可用时 PID 列表为 None。"""
    try:
        target = os.path.realpath(agy_bin())
        names = os.listdir("/proc")
    except (SwapError, OSError):
        return None, True
    me = os.getpid()
    pids = []
    unknown = False
    for name in names:
        if not name.isdigit() or int(name) == me:
            continue
        try:
            exe = os.readlink(f"/proc/{name}/exe")
        except FileNotFoundError:
            continue  # 进程刚结束，或内核线程（没有可执行文件）
        except OSError:
            # 读不了 exe 是常态：别的用户的进程，还有自己名下受保护的进程（systemd --user、sshd 之类）。
            # 属主不是自己的不是这个 HOME 的 agy 会话；是自己的就看进程名，明显不是 agy 的不算。
            # 只有名字就是 agy、或者连属主 / 名字都查不出的，才算「状态未知」，免得每次都提醒。
            try:
                if os.stat(f"/proc/{name}").st_uid != os.geteuid():
                    continue
            except OSError:
                unknown = True
                continue
            try:
                with open(f"/proc/{name}/comm", encoding="utf-8", errors="replace") as f:
                    comm = f.read().strip()
            except FileNotFoundError:
                continue  # 这会儿已经结束了
            except OSError:
                unknown = True
                continue
            if comm == os.path.basename(target)[:15]:
                unknown = True
            continue
        if exe.endswith(" (deleted)"):
            exe = exe[: -len(" (deleted)")]
        if exe == target or os.path.realpath(exe) == target:
            pids.append(int(name))
    return sorted(pids), unknown


_PROC_NOTE = "列出的进程数不是账号归属证明，数量为 0 也不保证没有旧会话。"


# ---------------------------------------------------------------- 额度与显示

def effective_remaining(usage: dict | None, scope: str) -> float | None:
    """一个号「还能用多少」= 这个范围要求的几个额度里最少的那个（0~1）。
    要求的额度缺一个、或者哪个没有正常的数字，就算不出来（返回 None），不拿剩下的凑。"""
    if not usage:
        return None
    buckets = usage.get("buckets") or {}
    vals = []
    for i in SCOPE_BUCKETS[scope]:
        v = _number((buckets.get(i) or {}).get("remaining"))
        if v is None:
            return None
        vals.append(v)
    return min(vals)


def reset_passed(usage: dict | None, scope: str, now: dt.datetime) -> bool:
    """这份额度快照里，有没有哪个相关额度在「查到之后」过了恢复时间（过了就该重查，不能再信旧数字）。
    查的那一刻恢复时间就已经过去的不算：那是服务器给的时间不准，为它每轮重查没有用。"""
    taken = _parse_time((usage or {}).get("at"))
    if taken is not None and taken > now:
        return True  # 快照来自未来，不该继续拿它作缓存
    buckets = (usage or {}).get("buckets") or {}
    for i in SCOPE_BUCKETS[scope]:
        t = _parse_time((buckets.get(i) or {}).get("reset"))
        if t and t <= now and not (taken and t <= taken):
            return True
    return False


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


def fmt_bucket(b: dict | None, now: dt.datetime, at: str | None = None) -> str:
    """只用于显示。at 是这份快照查到的时间：快照之后才过恢复时间的，标成「≈100%」表示是推算、
    没重查；要是查的时候恢复时间就已经过了，那是服务器给的时间不准，照实显示查到的数字。"""
    if b is None:
        return "-"
    reset = _parse_time(b.get("reset"))
    rem = _number(b.get("remaining"))
    taken = _parse_time(at)
    if reset and reset <= now and not (taken and reset <= taken):
        return "≈100%"
    if rem is None:
        return "?"
    s = _pct(rem)
    if rem < 1 and reset and reset > now:
        s += f" {_dur((reset - now).total_seconds())}后满"
    return s


def fmt_age(at: str | None, now: dt.datetime) -> str:
    sec = _age(at, now)
    if sec is None:
        return "时间异常" if _parse_time(at) is not None else "-"
    if sec < 90:
        return "刚刚"
    if sec < 3600:
        return f"{int(sec // 60)}分钟前"
    if sec < 86400:
        return f"{int(sec // 3600)}小时前"
    return _bj(_parse_time(at), "%m-%d %H:%M")


def _pct(v: float | None) -> str:
    if v is None:
        return "?"
    text = f"{v * 100:.2f}".rstrip("0").rstrip(".")
    # 若显示精度把数字舍入到了整数阈值，保留它究竟在哪一边。
    if text.isdigit() and v != int(text) / 100:
        text = (">" if v > int(text) / 100 else "<") + text
    return text + "%"


def _acc_tag(a: dict) -> str:
    if not record_ok(a):
        return "（记录有问题）"
    return "（登录失效）" if a.get("broken") else ""


def print_table(pool: dict, active_idx: int) -> None:
    now = now_utc()
    head = ["", "#", "账号"] + [name for _, name in BUCKETS] + ["额度更新"]
    rows = []
    for i, a in enumerate(pool["accounts"]):
        u = a.get("usage") or {}
        bk = u.get("buckets") or {}
        rows.append(["*" if i == active_idx else "", str(i + 1), a["email"] + _acc_tag(a)]
                    + [fmt_bucket(bk.get(k), now, u.get("at")) for k, _ in BUCKETS] + [fmt_age(u.get("at"), now)])
    widths = [max(_w(r[c]) for r in [head] + rows) for c in range(len(head))]
    for r in [head] + rows:
        print("  ".join(_pad(cell, widths[c]) for c, cell in enumerate(r)).rstrip())
    print("百分比是剩余额度，「后满」是离完全恢复还有多久；≈ 是按恢复时间推算、没重查；* 是 agy 现在用的这一份登录。")


# ---------------------------------------------------------------- 切换记录与恢复

def write_journal(j: dict) -> None:
    atomic_write(journal_path(), json.dumps(j, ensure_ascii=False))


def clear_journal() -> None:
    """删掉切换记录。删不掉才抛错；删掉之后目录没能落盘不算失败 —— 万一断电后记录又冒出来，
    下次运行照样认得出它是已经提交的、还是已经撤回的，再清一次就是了。"""
    try:
        os.unlink(journal_path())
    except FileNotFoundError:
        return
    with contextlib.suppress(OSError):
        _fsync_dir(data_dir())


def _canonical_files(files: dict) -> dict:
    return {rel: _canonical(c) for rel, c in files.items()}


def switch_plan(before: dict, target: dict) -> list:
    """把现场从 before 变成 target 要动哪些文件、按什么顺序：先放令牌文件、再拿走多余的令牌文件，最后才动
    附属文件。两边字节相同就不放入（但验证时 agy 可能改写）。
    这张单子完全由 before 和 target 决定，所以切换记录里只要记「做到第几步」，就知道放入阶段可能碰过哪些文件。"""
    before, target = _canonical_files(before), _canonical_files(target)
    ops = [(rel, target[rel]) for rel in TOKEN_FILES if rel in target and before.get(rel) != target[rel]]
    ops += [(rel, None) for rel in TOKEN_FILES if rel not in target and rel in before]
    ops += [(rel, target.get(rel)) for rel in AUX_FILES if before.get(rel) != target.get(rel)]
    return ops


def new_journal(before: dict, temail: str, tfiles: dict) -> dict:
    before, tfiles = _canonical_files(before), _canonical_files(tfiles)
    # step：放入阶段 switch_plan 里已经「开始动」的步数。每动一个文件之前先把它加一并落盘，所以：
    # 第 step 步之后的文件肯定没碰过；第 step 步那个文件可能碰了、也可能还没来得及；之前的肯定碰过。
    return {"v": JOURNAL_VERSION, "id": os.urandom(8).hex(), "started_at": now_iso(),
            "before": before, "before_state": ident(before)[0],
            "target_email": temail, "target_files": tfiles, "step": 0}


class _BadJournal(Unrecovered):
    """只有完整读出、但格式不合格的记录才能由 --discard 留存。"""

    def __init__(self, message: str, raw: bytes):
        super().__init__(message)
        self.raw = raw


def _digest(files, rel):
    return hashlib.sha256(_content_bytes(files[rel])).hexdigest() if rel in files else None


def _valid_digests(values, paths):
    return (isinstance(values, dict) and bool(values) and set(values) <= set(paths)
            and all(v is None or (isinstance(v, str) and re.fullmatch(r"[0-9a-f]{64}", v))
                    for v in values.values()))


def _hold(j, reason, files, rels):
    """一旦看到冲突，不能靠下次重新分类消除。只存路径、原因和摘要，不另存现场明文。"""
    j["hold"] = {"reason": reason, "files": {r: _digest(files, r) for r in sorted(rels)}}
    write_journal(j)


def _held_note(j):
    hold = j.get("hold")
    if hold:
        reason = _redact("".join(c if c.isprintable() else "?" for c in hold["reason"]))[:120]
        return f"{reason}（{'、'.join(hold['files'])}），归属分不清，切换记录留在 {journal_path()}，需人工了结"
    return None


def _differences(files, expected):
    return [r for r in KNOWN_FILES if files.get(r) != expected.get(r)]


def load_journal() -> dict | None:
    """读切换记录并完整校验。没有返回 None；读不了或不合格抛 Unrecovered（不动任何文件）。
    合格 = 格式是这个版本的、每份内容格式对而且大小正常、目标确实是 target_email 的一次登录、
    记下的「切换前是什么状态」和 before 的内容对得上。内部自相矛盾的记录没有资格指挥恢复。"""
    try:
        try:
            with open(journal_path(), "rb") as f:
                raw = f.read()
        except FileNotFoundError:
            try:
                os.lstat(journal_path())
            except FileNotFoundError:
                return None
            raise
    except OSError as e:
        raise Unrecovered(f"有一份没做完的切换记录，但读不了（{e}）：{journal_path()}。"
                          "没动任何登录文件；请先修好读取问题，再用 `agyswap recover` 处理") from e
    try:
        j = json.loads(raw.decode("utf-8"))
    except (ValueError, RecursionError) as e:
        raise _BadJournal(f"切换记录读不了（内容不合格）：{journal_path()}。没动任何登录文件；"
                          "用 `agyswap recover` 处理", raw) from e
    ok = (isinstance(j, dict) and type(j.get("v")) is int and j["v"] == JOURNAL_VERSION
          and isinstance(j.get("id"), str) and re.fullmatch(r"[0-9a-f]{16}", j["id"])
          and _parse_time(j.get("started_at")) is not None and "undo" not in j
          and type(j.get("restoring", False)) is bool
          and type(j.get("verifying", False)) is bool
          and all(_valid_files(j[k]) and set(j[k]) <= set(AUX_FILES)
                  for k in ("status_aux", "verified_aux") if k in j)
          and isinstance(j.get("target_email"), str)
          and _valid_files(j.get("before")) and _valid_files(j.get("target_files")))
    if ok:
        # 同样的字节只留一种写法（和 snapshot 读出来的一致）：先统一，再验身份，后面才好和现场逐字节比
        j["before"] = _canonical_files(j["before"])
        j["target_files"] = _canonical_files(j["target_files"])
        for k in ("status_aux", "verified_aux"):
            if k in j:
                j[k] = _canonical_files(j[k])
        step = j.get("step")  # 没有这一项的（手写的记录）按「每个文件都可能碰过」算，见 _rollback
        undone = j.get("undone", [])
        plan = switch_plan(j["before"], j["target_files"])
        ok = (isinstance(undone, list) and all(isinstance(r, str) and r in KNOWN_FILES for r in undone)
              and len(set(undone)) == len(undone)
              and is_login_of(j["target_files"], j["target_email"])
              and j.get("before_state") == ident(j["before"])[0]
              and ("step" not in j or (type(step) is int and 0 <= step <= len(plan)))
              and ("skip" not in j or (step and j["skip"] == plan[step - 1][0])))
        if ok:
            verifying = j.get("verifying", False)
            allowed = set(KNOWN_FILES) if verifying else {r for r, _ in plan[:step]}
            ok = (set(undone) <= allowed and j.get("skip") not in undone
                  and (not verifying or (step == len(plan) and "skip" not in j))
                  and (verifying or "verified_aux" not in j)
                  and ("status_aux" not in j or "verified_aux" in j)
                  and ("conflict" not in j or (undone and j["conflict"] == undone[-1])
                       or (verifying and not undone and j["conflict"] in KNOWN_FILES)))
    if ok and "hold" in j:
        hold = j["hold"]
        ok = (isinstance(hold, dict) and set(hold) == {"reason", "files"}
              and isinstance(hold["reason"], str) and bool(hold["reason"].strip())
              and _valid_digests(hold["files"], KNOWN_FILES))
    if ok and "checked" in j:
        ok = (verifying and _valid_digests(j["checked"], KNOWN_FILES)
              and set(j["checked"]) == set(KNOWN_FILES))
    if not ok:
        raise _BadJournal(f"有一份没做完的切换记录，但内容不合格（可能是旧版本写的，或者坏了）：{journal_path()}。"
                          "没动任何登录文件；用 `agyswap recover` 处理", raw)
    return j


def _check_last_txn(pool):
    if "last_txn" in pool and not (isinstance(pool["last_txn"], str) and re.fullmatch(r"[0-9a-f]{16}", pool["last_txn"])):
        raise Unrecovered("账号池里的 last_txn 格式不对，没法确认切换是否提交；请先从可靠备份找回或修好账号池"
                          "（提交编号应为 16 位小写十六进制，不要猜填），现场和切换记录留着")


def journal_committed(j: dict) -> bool:
    """这次切换提交了没有：以磁盘上的账号池为准（池里记的 last_txn 就是这次切换的编号）。"""
    try:
        pool = load_pool(required=True)
    except (OSError, SwapError) as e:
        raise Unrecovered(f"读不了账号池（{e}），没法确认切换是否提交；现场和切换记录留着，"
                          "请先找回或修好账号池，再运行 `agyswap recover`") from e
    _check_last_txn(pool)
    return pool.get("last_txn") == j["id"]


def live_kind(cur: dict, before: dict, target: dict, skip=()) -> str:
    """现场的令牌文件相对这次切换是什么样（只看「是哪一次登录」，不看放在哪个文件名下）：
    before 全是切换前那次登录 / target 全是目标那次登录 / half 两边混着（切了一半）/
    none 没登录 / other 是另外一个完整的、认得出的登录 / unknown 其余一切认不准的情况。
    skip 里的文件不看（已经确认是别的程序改的，归它）。"""
    present = [rel for rel in TOKEN_FILES if rel in cur and rel not in skip]
    if not present:
        return "none"
    b_secrets = {_secret(before[r]) for r in TOKEN_FILES if r in before}
    t_secrets = {_secret(target[r]) for r in TOKEN_FILES if r in target}
    if b_secrets & t_secrets:
        return "unknown"  # 切换前后是同一个记号：分不清哪个文件算哪边的
    sides = set()
    for rel in present:
        c = cur[rel]
        key = _secret(c)
        if key not in b_secrets | t_secrets:
            sides.add("x")
            continue
        orig, side = (before, "b") if key in b_secrets else (target, "t")
        # 同记号但邮箱变了或认不出，不能当作刷新。切换前本来就认不出的原件仍可逐字节认回。
        if not _known_token(rel, c, orig):
            return "unknown"
        sides.add(side)
    if sides == {"x"}:
        # 全不是这两边的：得是一个完整的、认得出的登录才算「别的登录」；解析不了、两个号混着的都不算
        return "other" if ident(cur)[0] == "ok" else "unknown"
    if "x" in sides:
        return "unknown"
    return {"b": "before", "t": "target"}[sides.pop()] if len(sides) == 1 else "half"


def _live_words(files: dict) -> str:
    """一句话说现场现在是什么样（给提示用）。"""
    state, email = ident(files)
    return {"ok": f"现在登录的是 {email}", "none": "现在是没登录的状态",
            "mixed": "现在现场是两次登录的文件混在一起", "unknown": "现在的登录文件认不出是谁的"}[state]


def _known_token(rel: str, c, orig: dict) -> bool:
    return any(c == orig[r] or is_login_of({rel: c}, ident({r: orig[r]})[1] or "", like={r: orig[r]})
               for r in TOKEN_FILES if r in orig)


def _shares_login(before: dict, target: dict) -> bool:
    """切换前的现场里本来就带着目标那次登录（比如现场两次登录混着，其中一份就是目标）。"""
    return bool(login_key(before) & login_key(target))


def _rollback(j: dict, skip=(), seen: dict | None = None) -> Out:
    """把一次没提交的切换撤掉。调用方要拿着 pool_lock。只撤「这次切换自己放进去的东西」。

    放入只看 step 前缀；验证开始后，agy 可能改写任一已知文件。计划外的变化必须和本进程在
    目标身份下核对过的 seen 一样才可撤。先算出撤后整组文件，不能确认令牌和附件归属就不动。
    否则先撤附件，再补原令牌，最后移除目标令牌；每步先记进度、再核对，发现外部改动也要记住。
    skip：放入时已经确认被别的程序改了的文件（那一步没做成），不撤它，但核对整组结果时仍要看它。
    返回 Out(kind, 一句说明)。restored = 做完之后现场和切换前逐字节一样；settled = 记录了结了，
    但现场不是（或不全是）切换前的样子 —— 别的程序动过，或者切换前那次登录自己更新过；
    stuck = 没敢动（或停在半路），记录留着。"""
    note = _held_note(j)
    if note:
        return Out("stuck", note)
    # 上次可能断在 replace/unlink 之后、目录同步之前。先补齐持久化，再看现场是否可清记录。
    pending = KNOWN_FILES if j.get("restoring") else j.get("undone", [])
    try:
        for d in sorted({os.path.dirname(os.path.join(home(), r)) for r in pending}):
            try:
                _fsync_dir(d)
            except FileNotFoundError:
                # 这一步也可能根本没开始，目录尚未创建。
                try:
                    os.lstat(d)
                except FileNotFoundError:
                    continue
                raise
    except OSError as e:
        return Out("stuck", f"恢复前同步登录目录失败（{e}），切换记录留在 {journal_path()}")
    cur = snapshot()
    if cur.problems:
        return Out("stuck", f"现在登录文件读不完整（{'；'.join(cur.problems)}），没敢动；切换记录留在 {journal_path()}")
    before, target = j["before"], j["target_files"]
    if "skip" in j:
        skip = (j["skip"],)
    verifying = j.get("verifying", False)
    local = bool(seen)
    seen = seen or target  # 空字典不是一次能核对成的目标登录，按没有 seen 算
    who = ident(before)[1]
    back = f"切换前的 {who}" if who else "切换前的状态"
    plan = switch_plan(before, target)
    step = j.get("step")
    if not (isinstance(step, int) and not isinstance(step, bool) and 0 <= step <= len(plan)):
        step = len(plan)  # 记录里没写做到第几步：按每个文件都可能碰过算
    # undone：上一次撤回做到哪儿了（撤每个文件之前先记）。除了最后一个，前面的肯定已经撤成切换前的内容了；
    # 最后一个可能撤了、也可能还没来得及。肯定撤过的文件之后再有变化，那是别人的事，不能当成我们放的再撤一遍。
    undone = j.get("undone") if isinstance(j.get("undone"), list) else []
    already = set(undone[:-1]) - set(skip)
    touched = {rel for rel, _c in plan[:step]} - set(skip) - already

    def uncertain(rels) -> Out:
        _hold(j, "撤回时文件归属不明", cur.files, rels)
        return Out("stuck", f"{'、'.join(sorted(rels))} 的归属分不清，没敢动；切换记录留在 {journal_path()}")

    def check_group(files: dict) -> Out | None:
        # 在执行之前检查预计的整组结果（执行后还要逐字节核对）。不能一面清记录，一面留下
        # 未提交的目标登录，或让下一次 list/save 把已知不匹配的附件收给另一方。
        if files == before or (not step and not verifying):
            return None
        keys, original = login_key(files), login_key(before)
        if (login_key(target) - original) & keys:
            return uncertain([r for r in TOKEN_FILES if r in files])
        if is_login_of(files, j["target_email"]) and not has_refresh_token(target) and verifying:
            return uncertain([r for r in TOKEN_FILES if r in files])
        if keys - original or not keys:
            bad = [r for r in AUX_FILES if r in files and
                   (verifying or files[r] in (before.get(r), target.get(r), seen.get(r)))]
        else:
            # 令牌回到原号，不能把目标在场时出现的、尚未轮到放入的附件也交给原号。
            other_present = bool(login_key(cur.files) - original)
            bad = [r for r in AUX_FILES if files.get(r) != before.get(r) and
                   (verifying or other_present or r in skip)]
        return uncertain(bad) if bad else None

    def settled(what: str, files: dict) -> Out:
        # 放入途中有文件被别的程序改了：照实说现场现在是什么样，不替它下结论
        return Out("settled", f"{what}；被别的程序改过的 {'、'.join(sorted(skip))} 保持它改后的样子没动，"
                              f"{_live_words(files)}")

    def run(ops: list) -> Out | dict:
        """执行并逐字节核对。成了返回做完之后的现场，没成返回 stuck。"""
        if any(r in TOKEN_FILES and r in cur.files for r in skip) and any(r in AUX_FILES for r, _ in ops):
            _hold(j, "令牌被改过，附属文件归属不明", cur.files, KNOWN_FILES)
            return Out("stuck", f"令牌被别的程序改过，分不清附属文件归谁，没敢动；切换记录留在 {journal_path()}")
        expected = dict(cur.files)
        for rel, content in ops:
            if content is None:
                expected.pop(rel, None)
            else:
                expected[rel] = content
        conflict = check_group(expected)
        if conflict:
            return conflict
        if not ops:
            return expected
        try:
            for rel, content in ops:
                # 先记下「要撤这个文件了」并落盘，再撤：撤回做到一半断掉，下次就知道哪些已经撤过
                j["undone"] = [r for r in (j.get("undone") or []) if r != rel] + [rel]
                write_journal(j)
                _run_ops(home(), [(rel, content)], expect=cur.files)
            after = snapshot()
        except _Changed as c:
            j["conflict"] = c.rel
            _hold(j, "撤回途中又被改写", c.files, [c.rel])
            return Out("stuck", f"恢复{back}的途中 {c.rel} 又被别的程序改了，停在半路没再动；"
                                f"切换记录留在 {journal_path()}")
        except Exception as e:  # noqa: BLE001
            return Out("stuck", f"恢复{back}也没成，停在半路，可能已改动部分文件（{e}）；"
                                f"切换记录留在 {journal_path()}，下次运行会再试")
        if after.problems or after.files != expected:
            _hold(j, "撤回后核对不上", after.files, _differences(after.files, expected) or KNOWN_FILES)
            return Out("stuck", f"恢复后核对不上；切换记录留在 {journal_path()}，请人工了结")
        return after.files

    if "conflict" in j:  # 兼容只有路径的旧记录，不能因主令牌换了就忘记冲突
        return uncertain([j["conflict"]])

    if cur.files == before:
        clear_journal()
        if local and verifying and seen != before:
            return Out("settled", "现场已由别的程序恢复到切换前，这轮到此为止")
        return Out("restored" if not skip else "settled", "登录没有变")

    if j.get("restoring"):
        # 人工恢复会动整组文件，原来的 step 并不覆盖它。只有原撤回协议能处理的前缀才自动接手。
        pending_aux = [r for r in AUX_FILES if r not in touched and cur.files.get(r) != before.get(r)]
        if pending_aux or skip or not login_key(before) or any(cur.files.get(r) != before.get(r) for r in TOKEN_FILES):
            _hold(j, "人工恢复中断", cur.files, _differences(cur.files, before))
            return Out("stuck", f"人工恢复中断，{'、'.join(pending_aux) or '登录文件'} 的归属分不清；"
                                f"切换记录留在 {journal_path()}，请重新确认后用 `agyswap recover --restore` 或 --discard")

    if verifying:
        # 未列入计划的附件、令牌新建/迁移，以及原计划要拿走、却又出现目标令牌的路径。
        # 只有本进程实际核对过的目标期字节才是证据；重启不拿记录里的附件快照授权覆盖。
        extra = set(KNOWN_FILES) - {r for r, _ in plan} - already - set(skip)
        moved = {r for r in TOKEN_FILES if r not in target and r in cur.files
                 and _secret(cur.files[r]) in login_key(target)}
        changed = {r for r in extra | moved if cur.files.get(r) != before.get(r)}
        unknown = [r for r in changed if cur.files.get(r) != seen.get(r)]
        if unknown:
            return uncertain(unknown)
        touched.update(changed - already - set(skip))

    b_secrets = {_secret(before[r]) for r in TOKEN_FILES if r in before}

    def changed_since_undone() -> list:
        """上一次撤回已经撤好的文件，之后又变了样的（令牌是切换前那次登录自己刷新的不算）。"""
        bad = []
        for rel in sorted(already):
            c = cur.files.get(rel)
            if c == before.get(rel) or (rel in TOKEN_FILES and c is not None and _secret(c) in b_secrets):
                continue
            bad.append(rel)
        return bad

    def stuck_unsure(rels: list) -> Out:
        _hold(j, "撤回时内容与最后确认的版本不符", cur.files, rels)
        return Out("stuck", f"这次切换动过的 {'、'.join(rels)} 现在既不是切换前的内容、也不是放进去的内容，"
                            f"分不清是 agy 以目标的身份改的、还是别的程序改的，没敢动；切换记录留在 {journal_path()}")

    def ours(rel):
        # 归属和写权限不同：同一登录的新访问版本也可能由外部写入。计划内主文件可凭
        # 实际调用后核对过的摘要认回；计划外路径和 agy 改写的附件仍须本进程证据。
        if not local and "checked" in j:
            if _digest(cur.files, rel) != j["checked"][rel]:
                return False
            if rel in target and rel in TOKEN_FILES:
                return True
        return cur.files.get(rel) == seen.get(rel)

    kind = live_kind(cur.files, before, target, skip)
    if kind == "unknown" and _shares_login(before, target):
        # 切换前的现场里本来就带着目标那次登录：按「哪一次登录」分不出文件归谁，碰过的文件只认逐字节
        t_secrets = {_secret(target[r]) for r in TOKEN_FILES if r in target}
        live = {_secret(cur.files[r]) for r in TOKEN_FILES if r in cur.files and r not in skip}
        if live - b_secrets - t_secrets:  # 现场有既不是切换前、也不是目标的令牌：和别的分支一样处理
            if not live & (b_secrets | t_secrets) and ident(cur.files)[0] == "ok":
                conflict = check_group(cur.files)
                if conflict:
                    return conflict
                clear_journal()
                return Out("settled", f"agy 的登录已经被别的程序换成了 {ident(cur.files)[1]}，没有去动它")
            _hold(j, "混着认不准的登录文件", cur.files, KNOWN_FILES)
            return Out("stuck", f"现场混着认不准的登录文件，没敢动；切换记录留在 {journal_path()}")
        if skip:
            _hold(j, "同一次登录放入时发生冲突", cur.files, skip)
            return Out("stuck", f"切换前的现场里本来就带着目标这一次登录，放入时又撞上了别的程序，"
                                f"自动的办法分不清哪个文件归谁，没敢动；切换记录留在 {journal_path()}")
        for rel in TOKEN_FILES:
            if rel in cur.files and not any(_known_token(rel, cur.files[rel], side) for side in (before, target)):
                return uncertain([rel])
        ops, removals, unsure = [], [], []
        for rel in AUX_FILES + TOKEN_FILES:
            if rel not in touched:
                continue
            c, old = cur.files.get(rel), before.get(rel)
            if c == old:
                continue
            if ours(rel):
                (removals if old is None and rel in TOKEN_FILES else ops).append((rel, old))
            else:
                unsure.append(rel)
        unsure += changed_since_undone()
        if unsure:
            return stuck_unsure(unsure)
        after = run(ops + removals)
        if isinstance(after, Out):
            return after
        clear_journal()
        if after == before:
            return Out("restored", f"已恢复到{back}")
        return Out("settled", "已把这次放进去的撤掉；这次切换没碰过的文件后来被改过，保持现场的样子没动")
    if kind == "unknown":
        _hold(j, "混着认不准的登录文件", cur.files, KNOWN_FILES)
        return Out("stuck", f"现场混着认不准的登录文件，没敢动；切换记录留在 {journal_path()}")
    if kind in ("none", "other"):
        conflict = check_group(cur.files)
        if conflict:
            return conflict
        clear_journal()
        if skip:
            return settled("现场没有这次切换放进去的令牌", cur.files)
        if kind == "none":
            return Out("settled", "现在是没登录的状态，没有去动它")
        return Out("settled", f"agy 的登录已经被别的程序换成了 {ident(cur.files)[1]}，没有去动它")

    live_secrets = {_secret(cur.files[r]) for r in TOKEN_FILES if r in cur.files and r not in skip}
    ops, unsure = [], []
    for rel in AUX_FILES:
        if rel not in touched:
            continue  # 不自动改写；仍由 check_group 检查撤回后会跟着哪个登录。
        c, old = cur.files.get(rel), before.get(rel)
        if c == old:
            continue
        if ours(rel):
            ops.append((rel, old))
        else:
            unsure.append(rel)
    unsure += changed_since_undone()  # 上次已经撤回成切换前的了，之后又被改了：谁改的、要不要再撤，分不清
    if unsure:
        return stuck_unsure(unsure)
    removals = []
    for rel in TOKEN_FILES:
        if rel not in touched:
            continue
        c, old = cur.files.get(rel), before.get(rel)
        if c is not None and _secret(c) in b_secrets:
            continue  # 现场这个文件是切换前那次登录的（可能比快照新）：留着
        if c is not None and not ours(rel):
            return stuck_unsure([rel])
        if old is not None:
            if c is None and _secret(old) in live_secrets:
                twins = [r for r in TOKEN_FILES if r != rel and r in before and _secret(before[r]) == _secret(old)]
                if not twins:
                    continue  # 原来只有一份，后来自己搬了文件名：不再放一份旧的
                # 原来两份可能有不同的访问版本。另一份是刚刚撤回的原件，不能当成迁移。
                if not any(r in undone and cur.files.get(r) == before[r] for r in twins):
                    _hold(j, "分不清原令牌是否迁移", cur.files, [rel])
                    return Out("stuck", f"切换前同一次登录有两份令牌，现在少了 {rel}，分不清是否迁移；"
                                        f"切换记录留在 {journal_path()}")
            ops.append((rel, old))
        elif c is not None:
            removals.append((rel, None))
    ops += removals
    done = [os.path.basename(rel) for rel, _c in ops]
    after = run(ops)
    if isinstance(after, Out):
        return after
    clear_journal()
    if skip:
        return settled("已把这次放进去的撤掉" if ops else "现场没有这次切换放进去的东西", after)
    if after == before:
        return Out("restored", f"已恢复到{back}")
    # 做完了，但现场不是逐字节的切换前：切换前那次登录自己有更新的文件留在现场（没拿旧快照去盖）
    if kind == "before":
        fixed = f"；这次切换动过的 {'、'.join(done)} 已改回切换前的样子" if done else ""
        return Out("settled", f"现在登录的就是{back}（它自己的文件比切换时新），没有去动它{fixed}")
    return Out("settled", f"已把这次放进去的撤掉；{back}那一份登录文件比切换时新，保持现场的样子没动")


def _committed_conflict(j: dict, cur: Snap) -> str | None:
    """区分提交时见过的现场和提交后新出现的冲突。验证快照不是池中附件。"""
    before, target = j["before"], j["target_files"]
    if cur.problems:
        return "登录文件读不完整，没法确认附属文件归属"
    verified = j.get("verified_aux", target)
    if is_login_of(cur.files, j["target_email"], like=target):
        suspect = [r for r in AUX_FILES if cur.files.get(r) != verified.get(r)]
    elif is_login_of(cur.files, ident(before)[1] or "", like=before):
        suspect = [r for r in AUX_FILES if cur.files.get(r) != before.get(r)]
    else:
        suspect = [r for r in AUX_FILES if r in cur.files and
                   cur.files[r] in (before.get(r), target.get(r), j.get("status_aux", {}).get(r), verified.get(r))]
    if suspect:
        _hold(j, "已提交后附属文件归属不明", cur.files, suspect)
        return f"登录文件已变，附属文件（{'、'.join(suspect)}）的归属分不清"
    return None


def _finish_committed(j: dict, say, discard=False) -> None:
    note = f"上次切换到 {j['target_email']} 其实已经做完，验证过、也记好账了"
    if not discard:
        held = _held_note(j)
        if held or "conflict" in j:
            raise Unrecovered(f"{note}；但{held or '已有冲突'}。确认保留现状后用 `agyswap recover --discard` 清记录")
        for cleared in (False, True):
            problem = _committed_conflict(j, snapshot())
            if problem:
                if cleared and "hold" not in j:
                    write_journal(j)
                raise Unrecovered(f"{note}；但{problem}。没有撤回，切换记录留着。请先核对现场，"
                                  "确认保留现状后用 `agyswap recover --discard` 清记录")
            if not cleared:
                clear_journal()
    else:
        clear_journal()
    say(f"{note}，现在只清了切换记录。")


def recover_journal(say) -> None:
    """上次切换要是中途断了（进程被杀、断电、收尾出错），在这里了结。调用方要拿着 pool_lock。
    已经提交的（账号池里记着这次切换的编号）：切换算数，只把记录清掉。
    没提交的：不算数，把当时放进去的东西撤掉（见 _rollback）。没了结就抛 Unrecovered。"""
    j = load_journal()
    if j is None:
        return
    if journal_committed(j):
        _finish_committed(j, say)
        return
    out = _rollback(j)
    line = f"上次切换到 {j['target_email']} 时中途断了，尚未提交，不算数；{out.msg}。"
    if out.kind == "stuck":
        raise Unrecovered(line + "用 `agyswap recover` 看情况、人工了结")
    say(line + ("要切过去请重新 `agyswap use`。" if out.kind == "restored" else ""))


JOURNAL_UNKNOWN = "没法确认有没有没做完的切换"


def _confirmed_absent(path: str) -> bool:
    """两次查不到才算没有。悬空链接算在，其他错误交给调用方报告。"""
    for _ in range(2):
        try:
            os.lstat(path)
        except FileNotFoundError:
            continue
        return False
    return True


def pending_journal_note() -> str | None:
    try:
        if _confirmed_absent(journal_path()):
            return None
    except OSError as e:
        return f"{JOURNAL_UNKNOWN}（{e}），请用 `agyswap recover` 检查。"
    return ("有一次切换没做完，下次运行会改动的命令（或自动切换）时会先处理；"
            "处理不了的话用 `agyswap recover` 看情况、人工了结。")


def _keep_aside(path: str, prefix: str, raw: bytes) -> str:
    """只发布已经完整落盘的坏记录；发布失败时原件仍在。"""
    stamp = dt.datetime.now(BJT).strftime("%Y%m%d-%H%M%S")
    kept = _publish_backup(f"{prefix}{stamp}-", raw)
    with open(path, "rb") as f:
        if f.read() != raw:
            raise Unrecovered("切换记录又变了，没清记录；请重新核对")
    clear_journal()
    return kept


def _bad_journal_hint(raw: bytes | None = None) -> str:
    """切换记录不合格时，尽量说明记录写了什么、现在现场是什么样。只读。"""
    try:
        if raw is None:
            with open(journal_path(), "rb") as f:
                raw = f.read()
        j = json.loads(raw.decode("utf-8"))
    except (OSError, ValueError, RecursionError):
        return ""
    if not isinstance(j, dict):
        return ""
    parts = []
    to = j.get("target_email")
    if isinstance(to, str) and to.strip():
        shown = _redact("".join(ch if ch.isprintable() else "?" for ch in to.strip()))[:80]
        parts.append(f"记录里写的是切到 {shown}")
    started = _parse_time(j.get("started_at"))
    if started:
        parts.append(f"开始于{_bj(started, '%m-%d %H:%M:%S')}")
    cur = snapshot()
    parts.append("现在登录文件读不完整" if cur.problems else _live_words(cur.files))
    return ("；".join(parts) + "。现场可能停在那次切换的中途，先用 `agyswap status` 看清楚。") if parts else ""


_DISCARD_WARNING = ("--discard 只解除保护，不修复登录文件。请确认整组文件属于同一个账号，不要只看邮箱。"
                    "解除后，下一条普通命令可能把当前现场写入账号池。")


def cmd_recover(args) -> int:
    """人工了结一次卡住的切换。先让自动的办法试一次；它没把握的，留给人在这里决定。"""
    with pool_lock():
        try:
            j = load_journal()
            if j is None:
                print("没有没做完的切换。")
                return 0
        except _BadJournal as e:
            if not args.discard:
                hint = _bad_journal_hint(e.raw)
                raise SwapError(f"{e}。{hint}确定要了结时加 --discard（记录原样留存）。{_DISCARD_WARNING}") from None
            kept = _keep_aside(journal_path(), "switch-journal.json.bad-", e.raw)
            print(f"切换记录不合格，已原样留在 {kept}；agy 的登录文件没动。{_DISCARD_WARNING}")
            return 0
        before, target = j["before"], j["target_files"]
        who = ident(before)[1] or {"mixed": "两次登录混在一起的状态",
                                   "unknown": "认不出是谁的登录文件"}.get(j["before_state"], "没登录")
        try:
            committed = journal_committed(j)
        except Unrecovered as e:
            if not args.discard:
                raise
            raise SwapError(f"{e}。不能用 --discard 清掉保护。请先找回或修好账号池：数据目录 {data_dir()} 里的 "
                            "accounts.json.before-* 是升级前的旧池，replaced-*.json 是被换下来的登录。"
                            "确实找不回时，可以自己把 switch-journal.json 挪走留存；挪走后现场可能混着两份登录，"
                            "要自己确认整组文件无误再运行普通命令。") from e
        if committed:
            warning = f"{_DISCARD_WARNING} 已提交的切换不会另存切换记录里的两组文件。"
            try:
                _finish_committed(j, print, discard=args.discard)  # 已提交的切换绝不撤回
            except Unrecovered as e:
                raise Unrecovered(f"{e}。{warning}") from e
            if args.discard:
                print(warning)
            return 0
        if not (args.restore or args.discard):
            out = _rollback(j)  # 先让自动的办法试一次
            if out.kind != "stuck":
                print(f"上次切换到 {j['target_email']} 时中途断了，尚未提交，不算数；{out.msg}。"
                      + ("要切过去请重新 `agyswap use`。" if out.kind == "restored" else ""))
                return 0
            cur = snapshot()  # 自动的办法没了结（它可能已经动过一部分文件）：按现在的样子把情况摆出来
            kind = "读不全" if cur.problems else live_kind(cur.files, before, target)
            if kind == "unknown" and _shares_login(before, target):
                kind = "同一次"
            st_now, who_now = ident(cur.files)
            now_is = {"ok": f"是 {who_now}", "none": "没登录", "mixed": "两次登录的文件混在一起",
                      "unknown": "认不出是谁的"}[st_now]
            names = {"before": "就是切换前那次登录", "target": "就是目标那次登录", "none": "没登录",
                     "other": "是另外一个登录", "half": "切了一半（两边的文件混着）",
                     "unknown": "混着认不准的登录文件", "读不全": "登录文件读不完整",
                     "同一次": f"{now_is}（切换前的现场里本来就带着目标这一次登录，分不清哪个文件是这次切换放的）"}
            started = _parse_time(j["started_at"])
            when = _bj(started, '%m-%d %H:%M:%S') if started else "不清楚什么时候"
            print(f"有一次没做完的切换：从 {who} 切到 {j['target_email']}，开始于{when}，尚未提交。")
            print(f"现在 agy 的登录：{names[kind]}。")
            print(f"自动的办法没能了结：{out.msg}。")
            for n in (cur.problems or []):
                print(f"  读不了：{n}")
            print("两种了结办法：")
            print(f"  agyswap recover --restore   把登录恢复成切换前的 {who}（现在的登录文件先另存一份）")
            print("  agyswap recover --discard   保留当前现场，另存记录里的两组登录后清记录")
            print(f"  {_DISCARD_WARNING}")
            return 1
        if args.restore:
            cur = snapshot()
            if cur.problems:
                raise SwapError("现在登录文件读不完整（" + "；".join(cur.problems) + "），没法先另存再恢复；"
                                "先把这些文件处理好，或者用 --discard。" + _DISCARD_WARNING)
            bak = backup_files(cur.files, "recover --restore 之前的现场") if cur.files else None
            saved = f"刚才另存的现场在 {bak}" if bak else "当时现场没有登录文件"
            j["restoring"] = True  # 人工恢复可能动到正向 step 之外的文件；中断后不能仅凭旧进度清记录
            write_journal(j)
            try:  # 另存花了点时间：动每个文件前都核对它还是另存时看到的样子
                apply_exact(home(), before, expect=cur.files)
            except _Changed as c:
                _hold(j, "人工恢复途中又被改写", c.files, [c.rel])
                raise SwapError(f"正要恢复时 {c.rel} 又被别的程序改了，停下没再动，切换记录留着；{saved}。"
                                f"重新运行 `agyswap recover` 看现在的情况") from None
            after = snapshot()
            if after.problems or after.files != before:
                _hold(j, "人工恢复后核对不上", after.files, _differences(after.files, before) or KNOWN_FILES)
                raise SwapError(f"恢复后核对不上，切换记录留着没动；{saved}")
            clear_journal()
            print(f"已恢复成切换前的 {who}。" + (f"之前的现场另存在 {bak}。" if bak else ""))
            return 0
        bak = backup_files({"before": before, "target_files": target}, "recover --discard 了结的切换记录")
        clear_journal()
        print(f"这次切换已了结，agy 的登录文件没动。记录里的两组登录另存在 {bak}。{_DISCARD_WARNING}")
        return 0


# ---------------------------------------------------------------- 切号

def _same_live(files: dict, email: str) -> dict | None:
    """现场是不是还是 email 的 files 这一次登录、读得全。是就返回现场最新的文件，不是返回 None。"""
    s = snapshot()
    if s.problems or not is_login_of(s.files, email, like=files):
        return None
    return s.files


def _verify_target(temail: str, tfiles: dict, accept, seen: dict) -> tuple[Q, dict]:
    """刚放进去的登录 agy 认不认、能不能用。每次调用 agy 之后都先核对现场还是目标登录，
    再解读结果 —— 现场变了的话，agy 说的是别人的事，不能记到目标头上。
    seen["files"] 随时记着最近一次核对时现场的样子（撤回时用它认出「目标登录期间 agy 自己改的文件」）。"""
    def preflight(files: dict) -> None:
        if files == seen["files"]:
            return
        # 还没调用就变了，哪怕仍是目标的记号，也不能按「目标自己刷新」撤掉新版。
        if is_login_of(files, temail, like=tfiles):
            changed = _differences(files, seen["files"])
            j = seen["journal"]
            j["conflict"] = changed[0]
            _hold(j, "验证启动前目标文件已变", files, changed)
        raise _VerifyFailed("验证前登录文件刚被别的程序改了", concurrent=True)

    @contextlib.contextmanager
    def spawn():
        # 复用 _run_agy 的启动关口。yield 只包住 Popen；构造失败时不会执行 yield 之后的语句。
        cur = snapshot()
        if cur.problems:
            raise _VerifyFailed("验证前登录文件读不完整", concurrent=True)
        preflight(cur.files)
        yield
        seen["unchecked"] = True

    def still() -> dict:
        # 从开始核对起，即使发现第三号后马上又换回，undo 也不能重新采样认领它。
        started = seen["unchecked"]
        seen["unchecked"] = False
        post = _same_live(tfiles, temail)
        if post is None:
            raise _VerifyFailed("验证的这几秒里登录又被别的程序改了", concurrent=True)
        if started:
            seen["files"] = post
            j = seen["journal"]
            if post != tfiles or "checked" in j:
                j["checked"] = {r: _digest(post, r) for r in KNOWN_FILES}
                write_journal(j)
        else:
            preflight(post)
        return post

    # unchecked：agy 正以目标的身份在跑（它可能改写附属文件），而这次调用之后的现场还没核对成。
    # 这期间要是出了事，现场的附属文件就分不清是 agy 以目标身份写的、还是别的程序写的（见 _rollback）。
    with _auto_query_gate(spawn):
        st, st_email, out = login_status()
    status = still()
    seen["status_aux"] = {r: status[r] for r in AUX_FILES if r in status}
    last = out.splitlines()[-1][:160] if out else ""
    if st == "out":
        raise _VerifyFailed(last or "agy 说没登录", broken=True)
    if st != "in":
        raise _VerifyFailed(f"没法确认 agy 认不认这个登录（{last}）")
    if st_email.lower() != temail.lower():
        raise _VerifyFailed(f"agy 认成了 {st_email}")
    with _auto_query_gate(spawn):
        q = query_usage()
    post = still()
    if q.kind in ("auth", "error"):
        raise _VerifyFailed(q.err, broken=q.kind == "auth")
    reason = accept(q) if accept is not None else None
    if reason:
        raise _VerifyFailed(reason, q=q)
    return q, post


# 命令入口只有一份补报责任：事务中是按磁盘补判的函数，整轮交出后是摘要字符串。
# None 表示入口不用报（尚无结果、由 auto_cycle 的 notes 负责，或已经输出）。
_switch_notice = contextvars.ContextVar("_switch_notice", default=None)


def _note_switch(notes, message):
    """把本次结果交给本轮。信号只能在交接前或交接后抛出，不能让两边都报。"""
    with _defer_interrupts():
        notes.append(message)
        _switch_notice.set(None)


def do_switch(pool: dict, idx: int, before: dict, *, say, outgoing_check=None, accept=None, gate=None) -> dict:
    """把 agy 的登录换成池里第 idx 个号。调用方要拿着 pool_lock，并且已经确认 before 读全了。
    outgoing_check(Q)：切走前复查原号后调用，返回一句理由就放弃（Aborted）。
    accept(Q)：切过去查完目标后调用，返回一句理由就撤回（Rejected）。自动切换用它们做严格把关。
    gate：一个上下文管理器的工厂，包住「最后看一眼现场 + 写下切换记录」这一步；自动切换用它在
    真正动手前再查一次暂停（查到就抛 Aborted）。
    成功返回 {"msg", "q"}。"""
    if load_journal() is not None:
        raise Unrecovered("有一次切换还没了结，先不做新的切换")
    _check_last_txn(pool)
    target = pool["accounts"][idx]
    temail = target["email"]
    if not record_ok(target):
        raise Rejected(f"池里 #{idx + 1} {temail} 这条记录不对劲（认不出、混着别的登录，或文件大得不正常），没切；"
                       f"重新 `agyswap add` 这个号")
    tfiles = dict(target["files"])
    state, active = ident(before)
    cur = find_index(pool, active) if state == "ok" else -1
    rec = pool["accounts"][cur] if cur >= 0 else None
    # 用户之前用 rm 把正登录着的这个号删出了池：切走时不能顺手把它再收回来
    dropped = state == "ok" and cur < 0 and _mark(before) in pool.get("unmanaged", [])

    # 0. 自动切换：真正去查、去动之前先过一下关口（看暂停）。这里只看一眼不写东西，
    #    真正算数的那一次在第 2 步写切换记录的时候。
    if gate:
        with gate():
            pass
    # 1. 安置要切走的登录。只有刚验证成功的才收进池；别的情况另存备份，不覆盖池里的。
    reason = None
    unadopted = None
    told = []  # 存盘之后才说
    if state == "ok" and not dropped and (
            cur < 0 or (cur != idx and record_ok(rec) and same_login(rec["files"], before))):
        current = snapshot()
        if current.problems or current.files != before:
            raise Aborted("查额度前 agy 的登录刚被别的程序改了或读不全，这次没切")
        with _auto_query_gate(gate):
            q = query_usage()
        again = _same_live(before, active)
        if again is None:
            if rec is not None:
                for note in _live_aux_notes(pool, rec, before, before):
                    say(note)
            raise Aborted("查额度的这几秒里 agy 的登录被别的程序改了，这次没切")
        stable = _same_token_names(before, again)
        if rec is not None:
            take = _live_files_for_pool(rec, before, again) if q.usage and stable else None
            for note in _live_aux_notes(pool, rec, before, again, saved=take):
                say(note)
            record_check(rec, q, files=take, observed=again)
            if not stable:
                save_pool(pool)
            elif again != _canonical_files(rec["files"]):
                unadopted = "附件与池里不同" if q.usage else f"没能验证（{q.err}）"
        if not stable:
            raise Aborted("查额度前后登录文件集合不一致，没收文件，这次没切")
        if cur < 0 and q.usage:
            acc = new_account(active, {r: again[r] for r in TOKEN_FILES if r in again})
            record_check(acc, q, files=acc["files"])
            pool["accounts"].append(acc)
            told.append(f"agy 现在登录的 {active} 原来不在池里，已先存为 #{len(pool['accounts'])}。")
            for note in _live_aux_notes(pool, acc, before, again):
                say(note)
            if again != acc["files"]:
                unadopted = "附件未明确认领"
        elif cur < 0:
            bak = backup_files(again, f"切走时还没入池、也没法验证的 {active}")
            told.append(f"agy 现在登录的 {active} 不在池里，又没法验证（{q.err}），已另存到 {bak}。")
        before = again
        reason = outgoing_check(q) if outgoing_check else None
    elif state == "none" and before:
        bak = backup_files(before, "切换前没有主登录，另存现场遗留的附属文件")
        say(f"agy 现在没有主登录；现场遗留的附属文件已另存到 {bak}。")
    elif state != "none":
        why = {"unknown": "认不出是哪个号", "mixed": "是两次登录的文件混在一起",
               "ok": f"和池里存的 {active} 不是同一次登录"}[state]
        if dropped:
            why = f"是你之前从池里删掉的 {active}（没有重新收进池；要收回来用 `agyswap save`）"
        bak = backup_files(before, why)
        say(f"agy 现在的登录{why}，已另存到 {bak}（没有覆盖池里的）。")

    if unadopted and not reason:
        # 即使目标恰好保留同一附件，也要保留有争议的整组现场。
        bak = backup_files(before, f"切走 {active} 前未收录的现场：{unadopted}",
                           rotating=UNADOPTED_BACKUP, email=active)
        told.append(f"切走前 {active} {unadopted}，现场整组与池里不同，另存到 {bak}。")
    # 手动、自动都在放入目标前留记号，即使没有原号可查也一样。与原号结果一起写，
    # 拒绝结果没存上时，下轮自动必须先隔离重查；正常记账由 record_check 清掉。
    if not reason:
        target["auto_recheck"] = True
    save_pool(pool)
    for m in told:
        say(m)
    if reason:
        raise Aborted(reason)

    # 2～3. 写切换记录 → 逐个文件放入目标登录 → 验证 → 记账落盘（提交点）。
    # 提交之前任何一步出事（包括被打断），都把放进去的撤掉，并且把话说到。
    def unchanged() -> bool:
        s = snapshot()
        return not s.problems and s.files == before

    journal = new_journal(before, temail, tfiles)
    tfiles = journal["target_files"]
    plan = switch_plan(before, tfiles)
    seen = {"files": tfiles, "unchecked": False, "journal": journal}

    def interrupted_notice():
        # 中断也可能落在 except 匹配、undo 返回、save_pool 返回或收尾 try 本身。
        # 不能依赖接下来的那条赋值已执行；只在通知尚未交给调用方时从磁盘补判。
        label = f"#{idx + 1} {temail}"
        try:
            disk = load_pool(required=True)
            _check_last_txn(disk)
            committed = disk.get("last_txn") == journal["id"]
            try:
                pending = load_journal() is not None
            except Unrecovered:
                pending = True  # 记录读不回也不改变磁盘上的提交事实
            if committed:
                detail = "收尾尚未完成，请用 `agyswap recover` 检查" if pending else "切换记录已清，请核对现场"
                return f"已切换到 {label}，账也记好了；{detail}。"
            if pending:
                return f"切到 {label} 未提交，目标文件可能还在现场；请用 `agyswap recover` 检查。"
            if unchanged():
                saved = not target.get("auto_recheck") and disk["accounts"][idx] == target
                detail = "拒绝结果已记账" if saved else "拒绝结果尚未记账"
                return f"切到 {label} 未提交，现场已恢复，{detail}。"
            return f"切到 {label} 未提交，记录已清，现场已变，请核对。"
        except (OSError, SwapError, IndexError):
            return f"切到 {label} 时被打断，无法确认结果；请用 `agyswap recover` 检查。"

    def undo(skip=(), why: str = "") -> Out:
        because = f"（{why}）" if why else ""
        try:
            if skip:
                journal["skip"] = skip[0]  # 已知这一步没做成；撤回再断也不能按「可能碰过」补回
                write_journal(journal)
            if seen["unchecked"] and not skip:
                # 被打断在某次以目标身份运行的 agy 调用里，seen 还停在那次调用之前：补看一眼（agy 子进程这时已经
                # 结束）。现场仍是目标这一次登录时，它现在的样子就算目标登录期间的样子，和每次调完 agy 的核对同一个口径。
                # 没有这种「调了还没核对」的调用时不补看 —— 那时现场多出来的改动只能是别的程序的。
                now = _same_live(tfiles, temail)
                if now is not None:
                    seen["files"], seen["unchecked"] = now, False
            out = _rollback(journal, skip=skip, seen=seen["files"])
        except Exception as e:  # noqa: BLE001
            out = Out("stuck", f"撤回时出错（{e}）；切换记录留在 {journal_path()}")
        except BaseException:  # 撤到一半又被打断（Ctrl-C、SIGTERM）：话说到，原样往外抛；下次运行接着撤
            try:
                os.lstat(journal_path())
            except FileNotFoundError:
                status = "切换记录已清除，请用 `agyswap status` 确认现场"
            except OSError:
                status = "不确定切换记录是否还在，请用 `agyswap recover` 检查"
            else:
                status = f"切换记录留在 {journal_path()}，下次运行会接着处理"
            _switch_notice.set(None)
            say(f"切到 #{idx + 1} {temail} 没成{because}，撤回又被打断；{status}。")
            raise
        if out.kind == "stuck":
            raise Unrecovered(f"切到 #{idx + 1} {temail} 没成{because}，而且{out.msg}。"
                              f"用 `agyswap recover` 看情况、人工了结")
        return out

    _switch_notice.set(interrupted_notice)
    try:
        # 写记录之前、之后各看一眼现场，变了就不动
        with (gate() if gate else contextlib.nullcontext()):
            if not unchanged():
                raise Aborted("agy 的登录刚被别的程序改了，这次没切")
            write_journal(journal)
        if not unchanged():
            clear_journal()
            raise Aborted("agy 的登录刚被别的程序改了，这次没切")
        for i, op in enumerate(plan):
            # 磁盘先记意图，本进程到写成才前进。replace 成功而目录同步失败时，也要纠正磁盘进度。
            try:
                write_journal(dict(journal, step=i + 1))
            except BaseException:
                with contextlib.suppress(OSError):
                    write_journal(journal)
                raise
            journal["step"] = i + 1
            _run_ops(home(), [op], expect=before)
        journal["verifying"] = True
        write_journal(journal)
        q, post = _verify_target(temail, tfiles, accept, seen)
        # 提交后要认得验证期间更新/新建的附件，但它不授予重启后的自动撤回权限。
        aux = {r: post[r] for r in AUX_FILES if r in post}
        initial = {r: tfiles[r] for r in AUX_FILES if r in tfiles}
        status_aux = seen.get("status_aux", initial)
        if status_aux not in (initial, aux):
            journal["status_aux"] = status_aux
        if aux != initial or "status_aux" in journal:
            journal["verified_aux"] = aux
            write_journal(journal)
        target_aux_notes = _live_aux_notes(pool, target, status_aux, post)
        take = _live_files_for_pool(target, tfiles, post, migrate=False) if q.usage else None
        record_check(target, q, files=take, observed=post)
        target.pop("live_rejects", None)
        target.pop("live_rejected_at", None)
        pool["last_switch_at"] = now_iso()
        pool["last_txn"] = journal["id"]
        save_pool(pool)
    except Aborted:
        raise
    except _Changed as c:
        out = undo(skip=(c.rel,), why=f"{c.rel} 刚被别的程序改了，这次没切，该文件没动")
        raise Aborted(f"正要放入 {temail} 的登录时，发现 {c.rel} 刚被别的程序改了，这次没切；{out.msg}。") from None
    except _VerifyFailed as vf:
        out = undo(why=vf.reason)
        if vf.concurrent or out.kind != "restored":
            raise Aborted(f"切到 #{idx + 1} {temail} 没成（{vf.reason}），{out.msg}。") from None
        # 查到了真实额度（只是不合要求）就照实记下，下一轮不会再凭旧数字选它；否则记一次失败
        record_check(target, vf.q if (vf.q and vf.q.usage)
                     else Q(None, vf.reason, "auth" if vf.broken else "other"))
        # 「放进现场 → 验证没过 → 撤回」本身记一笔：它在临时目录里可能一直查得成，光看额度拦不住每轮都来这么一下。
        # 认证错误不算这一种：那是登录失效（broken），有自己的重试间隔
        if not vf.broken:
            n = target.get("live_rejects")
            target["live_rejects"] = (n if isinstance(n, int) and not isinstance(n, bool) and n > 0 else 0) + 1
            target["live_rejected_at"] = now_iso()
        try:
            save_pool(pool)
        except Exception as e:  # noqa: BLE001 —— 已撤回，不再动现场；即便 replace 成了，也可能在目录落盘时报错。
            try:
                disk = load_pool()
            except (OSError, SwapError) as e2:
                detail = f"读不回账号池（{e2}），不能确认这次的结果有没有记上"
            except BaseException:
                _switch_notice.set(None)
                say(f"切到 #{idx + 1} {temail} 没成（{vf.reason}），{out.msg}；"
                    "确认拒绝结果有没有记进账号池时被打断。")
                raise
            else:
                j = find_index(disk, temail)
                if j >= 0 and disk["accounts"][j] == target:
                    detail = "读回账号池时，这次要记的结果已经在池里，但写入报了错"
                else:
                    detail = "没能把这次的结果记进账号池"
            raise Aborted(f"切到 #{idx + 1} {temail} 没成（{vf.reason}），{out.msg}；"
                          f"{detail}（{e}），这次到此为止。") from None
        except BaseException:  # 撤回已经做完，记这次结果时被打断：话说到，原样往外抛
            _switch_notice.set(None)
            say(f"切到 #{idx + 1} {temail} 没成（{vf.reason}），{out.msg}；正要把这次的结果记进账号池时被打断。"
                + interrupted_notice())
            raise
        hint = "这个号可能要重新 `agyswap add` 登录。" if vf.broken else ""
        raise Rejected(f"切到 #{idx + 1} {temail} 没成（{vf.reason}），{out.msg}。{hint}", journal) from None
    except BaseException as e:
        interrupted = not isinstance(e, Exception)  # Ctrl-C、SIGTERM：话说到之后照原样往外抛，不换成别的异常

        def stop(msg: str):
            if not interrupted:
                raise Unrecovered(msg) from e
            _switch_notice.set(None)
            say(msg)
            raise e

        # 也可能是记账落盘落到一半出的事：以磁盘上的账号池为准，记上了就是切成了，不能再撤
        try:
            done = journal_committed(journal)
        except Exception as e2:  # noqa: BLE001
            stop(f"切到 #{idx + 1} {temail} 时{'被打断' if interrupted else f'出错（{e}）'}，而且读不了账号池（{e2}），"
                 f"没法确认这次切换记上账没有；登录文件没再动，切换记录留在 {journal_path()}。"
                 f"用 `agyswap recover` 看情况、人工了结")
        if done:
            note = (f"已切换到 #{idx + 1} {temail}，账也记好了，只是收尾时"
                    + ("被打断" if interrupted else f"出错（{e}）") + "；切换记录下次运行会清掉。")
            if not interrupted:
                raise SwapError(note) from e
            _switch_notice.set(None)
            say(note)
            raise
        try:
            out = undo(why="被打断" if interrupted else f"出错：{e}")
        except Unrecovered as u:
            stop(str(u))
        if not interrupted:
            raise SwapError(f"切到 #{idx + 1} {temail} 时出错（{e}），{out.msg}。") from e
        _switch_notice.set(None)
        say(f"切换被打断，{out.msg}。")
        raise
    # 4. 提交后绝不撤。清记录前先看有没有附件归属疑问；清完再看，覆盖清理期间的变化。
    try:  # 收尾
        for note in target_aux_notes:
            say(note)
        problem = _committed_conflict(journal, snapshot())
        if not problem:
            try:
                clear_journal()
            except OSError as e:
                say(f"切换记录没清掉（{e.strerror or e}），不影响这次切换，下次运行会清。")
            final = _same_live(tfiles, temail)
            if final is None:
                # 上次也可能只是读不全；用重读的同一份快照检查身份和附件。
                retry = snapshot()
                problem = _committed_conflict(journal, retry)
                if not problem and is_login_of(retry.files, temail, like=tfiles):
                    final = retry.files
            elif any(final.get(r) != post.get(r) for r in AUX_FILES):
                problem = "目标登录的附属文件已变，归属分不清"
                _hold(journal, problem, final, [r for r in AUX_FILES if final.get(r) != post.get(r)])
            if not problem and final is not None:
                note = "" if q.usage else f"（查额度失败：{q.err}，可能只是网络问题，号已经切过去了）"
                return {"msg": f"已切换到 #{idx + 1} {temail}{note}", "q": q}
            if problem and "hold" not in journal:
                write_journal(journal)  # 仍持有池锁；让下次运行按已提交的异常现场处理
        detail = (f"{problem}，切换记录留着，请用 `agyswap recover` 检查" if problem else
                  "登录随即又被别的程序改了；现在用的不是它，`agyswap status` 看一下")
        raise Aborted(f"刚切到 #{idx + 1} {temail}（已经记了账），{detail}")
    except Aborted:
        raise
    except BaseException as e:
        note = (f"已切换到 #{idx + 1} {temail}，账也记好了，只是收尾时"
                + (f"出错（{e}）" if isinstance(e, Exception) else "被打断") + "。")
        if isinstance(e, Exception):
            raise SwapError(note) from e
        _switch_notice.set(None)
        say(note)
        raise


class Live:
    """现场和账号池对照的结果。"""
    __slots__ = ("snap", "state", "email", "idx", "conflict", "dropped")

    def __init__(self, pool: dict, snap: Snap | None = None):
        self.snap = snap or snapshot()
        self.state, self.email = ident(self.snap.files)
        self.idx = find_index(pool, self.email) if self.state == "ok" else -1
        rec = pool["accounts"][self.idx] if self.idx >= 0 else None
        # 邮箱对得上，但池里那条记录本身不像样、或者和现场不是同一次登录
        self.conflict = rec is not None and not (record_ok(rec) and same_login(rec["files"], self.snap.files))
        # 现场这次登录是用户用 rm 从池里删掉的
        self.dropped = (self.state == "ok" and self.idx < 0
                        and _mark(self.snap.files) in pool.get("unmanaged", []))

    @property
    def managed(self) -> bool:
        """现场读得全，而且就是池里某个号（记录像样）的那一次登录。"""
        return not self.snap.problems and self.idx >= 0 and not self.conflict

    def notes(self, *, local_only=False) -> list[str]:
        if self.snap.problems:
            return ["agy 的登录文件读不完整：" + "；".join(self.snap.problems)]
        out = []
        who = "本地登录文件显示：" if local_only else "agy 现在登录的 "
        if self.state == "none":
            out.append("agy 现在没登录任何账号。")
        elif self.state == "unknown":
            if any((_tok(self.snap.files[r]) or {}).get("email_conflict") for r in TOKEN_FILES if r in self.snap.files):
                out.append("agy 现在的登录文件里邮箱信息冲突，认不出是哪个号。")
            else:
                out.append("agy 现在的登录文件认不出是哪个号。")
        elif self.state == "mixed":
            emails = sorted({(_tok(self.snap.files[r]) or {}).get("email") or "?"
                             for r in TOKEN_FILES if r in self.snap.files})
            out.append(f"agy 的登录目录里是两次登录的文件混在一起（{'、'.join(emails)}）。")
        elif self.dropped:
            out.append(f"{who}{self.email} 是你从池里删掉的，自动切换不管它；"
                       f"要重新收进池运行 `agyswap save`。")
        elif self.idx < 0:
            out.append(f"{who}{self.email} 还不在池里，运行 `agyswap save` 存进来。")
        elif self.conflict:
            out.append(f"{who}{self.email} 和池里存的不是同一次登录："
                       f"`agyswap save` 用现在这份替换池里的，或 `agyswap use {self.idx + 1}` 换回池里那份。")
        if self.snap.strangers:
            out.append("登录目录里有 agyswap 不认识的文件（没碰）：" + "、".join(self.snap.strangers))
        return out


# ---------------------------------------------------------------- 命令

def cmd_list(args) -> int:
    warn: list[str] = []
    try:
        return _cmd_list(args, warn)
    except BaseException:
        # 被打断或出错：这条命令已经做过的事（比如把上次没做完的切换撤回了）不能跟着丢，先说出来
        for w in warn:
            print(w, file=sys.stderr)
        raise


def _cmd_list(args, warn: list) -> int:
    fresh: set[str] = set()
    if args.cached:  # 纯只读：不查、不写池、不处理切换记录
        pool = load_pool()
        live = Live(pool)
        note = pending_journal_note()
        if note:
            warn.append(note)
    else:
        cleanup_stale()
        with pool_lock():
            recover_journal(warn.append)
            pool = load_pool()
            live = Live(pool)
            if live.snap.problems:
                warn.extend(live.notes())  # 最后若读成功，也不能抹掉本次跳过现场查询的原因
            if live.managed:
                acc = pool["accounts"][live.idx]
                q = query_usage()
                again = _same_live(live.snap.files, live.email)
                if again is None:
                    warn.extend(_live_aux_notes(pool, acc, live.snap.files, live.snap.files))
                    warn.append("查额度的这几秒里 agy 的登录被别的程序改了，这次的结果没记")
                else:
                    stable = _same_token_names(live.snap.files, again)
                    take = _live_files_for_pool(acc, live.snap.files, again) if q.usage and stable else None
                    warn.extend(_live_aux_notes(pool, acc, live.snap.files, again, saved=take))
                    record_check(acc, q, files=take, observed=again)
                    if not stable:
                        warn.append("查额度前后登录文件集合不一致，这次只记查询结果，没收文件")
                    if q.usage:
                        fresh.add(acc["email"])
                    else:
                        warn.append(f"查当前号额度失败：{q.err}")
                    save_pool(pool)
            if args.refresh:
                incomplete = live.snap.problems
                aux_only = live.state == "ok" and all(p.startswith(AUX_FILES) for p in incomplete)
                for i, a in enumerate(pool["accounts"]):
                    if incomplete and (not aux_only or i == live.idx):
                        continue  # 主令牌有读错，即使另一份可读也无法排除混登
                    if live.managed and i == live.idx:
                        continue
                    q = query_account(pool, i)
                    if q.usage:
                        fresh.add(a["email"])
                    else:
                        warn.append(f"查 #{i + 1} {a['email']} 额度失败：{q.err}")
            live = Live(pool)  # 按最终的现场来显示
    if not args.cached and live.managed:
        acc = pool["accounts"][live.idx]
        warn.extend(n for n in _live_aux_notes(pool, acc, live.snap.files, live.snap.files) if n not in warn)
    warn.extend(n for n in live.notes() if n not in warn)
    active_idx = live.idx if live.managed else -1
    if args.json:
        out = {"active": live.email if live.managed else None, "state": live.state,
               "conflict": live.conflict, "live_email": live.email, "warnings": warn, "accounts": [
                   {"index": i + 1, "email": a["email"], "active": i == active_idx,
                    "broken": bool(a.get("broken")), "record_ok": record_ok(a), "fresh": a["email"] in fresh,
                    "last_error": a.get("last_error"), "checked_at": a.get("checked_at"), "usage": a.get("usage")}
                   for i, a in enumerate(pool["accounts"])]}
        print(json.dumps(out, ensure_ascii=False, indent=2, allow_nan=False))
        return 0
    if pool["accounts"]:
        print_table(pool, active_idx)
    else:
        print("账号池还是空的。")
    shown, warn[:] = list(warn), []  # 这几句马上就打印了，清空，免得打印途中出错又在上一层重说一遍
    for w in shown:
        print(w)
    return 0


def _stdin_is_tty() -> bool:
    """标准输入是不是终端。标准输入根本没开（<&-）时 sys.stdin 是 None，也算不是。"""
    try:
        return bool(sys.stdin) and sys.stdin.isatty()
    except (AttributeError, ValueError, OSError):
        return False


def cmd_save(args) -> int:
    cleanup_stale()
    with pool_lock():
        recover_journal(print)
        pool = load_pool()
        live = Live(pool)
        if live.snap.problems or live.state != "ok":
            raise SwapError(live.notes()[0].rstrip("。") + "，没存")
        existing = pool["accounts"][live.idx] if live.idx >= 0 else None
        changes = _live_aux_changes(pool, existing, live.snap.files) if existing is not None else {}
        # 存之前先确认这份登录现在能用
        q = query_usage()
        files = _same_live(live.snap.files, live.email)
        after_changes = _live_aux_changes(pool, existing, files) if existing is not None and files is not None else {}
        skipped = "".join(f"；{note}" for note in _aux_change_notes(live.email, changes, after_changes))
        if files is None:
            raise Aborted(f"查额度的这几秒里 agy 的登录被别的程序改了，没存{skipped}")
        if live.snap.files.keys() != files.keys():
            if live.managed:
                record_check(pool["accounts"][live.idx], q, observed=files)
                save_pool(pool)
            raise Aborted(f"查额度前后登录文件集合不一致，没存登录文件，请核对后再试{skipped}")
        if q.kind == "auth":
            if live.idx >= 0 and not live.conflict:
                record_check(pool["accounts"][live.idx], q, observed=files)
                save_pool(pool)
            raise SwapError(f"现在这份登录查额度被拒（{q.err}），看起来已经失效，没存。重新登录用 `agyswap add`{skipped}")
        if not q.usage:
            raise SwapError(f"没法确认现在这份登录能用（{q.err}），没存；网络好了再试{skipped}")
        if live.idx < 0:
            acc = new_account(live.email, files)
            pool["accounts"].append(acc)
            msg = f"已加入 #{len(pool['accounts'])} {live.email}"
        elif not live.conflict:
            acc = pool["accounts"][live.idx]
            msg = f"#{live.idx + 1} {live.email} 已经在池里，刚验证过，令牌更新到了最新"
        else:
            acc = pool["accounts"][live.idx]
            bak = backup_account(acc, f"被 save 替换下来的 {live.email}")
            replace_login(acc, files)
            msg = f"已用现在这份登录替换 #{live.idx + 1} {live.email}；池里原来那份另存到 {bak}"
        bak = record_check(acc, q, files=files, explicit_aux=bool(after_changes and not live.conflict))
        if after_changes:
            details = "；".join(_aux_change_label(rel, kind, owners) for rel, (kind, owners) in after_changes.items())
            msg += f"；按本次 save 明确收下现场（{details}）"
            if bak:
                msg += f"；池里原来那组另存到 {bak}"
        elif changes:
            details = "；".join(_aux_change_label(rel, kind, owners) for rel, (kind, owners) in changes.items())
            msg += f"；查前看到附件差异（{details}），查后已与池里相同，没有替换池里的附件"
        acc.pop("live_rejects", None)
        acc.pop("live_rejected_at", None)
        forget_unmanaged(pool, files)
        save_pool(pool)
    print(msg)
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


_Import = collections.namedtuple("_Import", "files previous")


def _import_login(files: dict | _Import) -> tuple[str, str]:
    """把一组刚登录得到的文件验证后存进池里。验证全在另一个临时目录里做，不碰来源目录。
    必须验证成功才存。返回 (邮箱, 一句结果)。没存成抛 SwapError。"""
    sample = files if isinstance(files, _Import) else None
    if sample is not None:
        files = sample.files
    state, email = ident(files)
    if state == "none":
        raise SwapError("没找到 agy 写下的登录文件")
    if state != "ok":
        raise SwapError("登录文件里看不出是哪一个号" if state == "unknown" else "登录目录里是两次登录的文件混在一起")
    with contextlib.ExitStack() as notices, isolated_home(files) as iso:
        iso.protect()  # 从这里起 agy 可能刷新令牌：存好之前出任何意外，这个目录都留着

        @notices.callback
        def report_copy():
            # isolated_home 收尾后再报实际路径；改名失败时它自己会说明原位置。
            if iso.keep and os.path.basename(iso.path).startswith("kept-iso-"):
                print(f"agyswap：隔离登录副本留在 {iso.path}，请先核实，别直接删除。", file=sys.stderr)

        def same() -> dict:
            got = _iso_same(iso, email, files)
            if got is None:
                raise SwapError("验证时临时目录里的登录文件读不全或变了样，没存进池里")
            return got

        # 每次调用 agy 之后都先核对临时目录里还是这一次登录，再解读它说了什么
        st, e2, out = login_status(iso.path)
        got = same()
        if st != "in" or e2.lower() != email.lower():
            iso.keep = got != files
            raise SwapError(f"取到的登录文件换个目录后 agy 认不出（{(out or '无输出')[-160:]}），没存进池里")
        q = query_usage(iso.path)
        got = same()
        if not q.usage:
            iso.keep = got != files  # 明确没验证成，也只能删和来源一样的副本
            if q.kind == "auth":
                raise SwapError(f"新登录查额度被拒（{q.err}），没存进池里")
            raise SwapError(f"没法确认新登录能用（{q.err}），没存进池里")
        files = got  # 验证时 agy 可能刷新了令牌，存验证过的这一份
        with pool_lock():
            recover_journal(print)
            pool = load_pool()
            i = find_index(pool, email)
            current = pool["accounts"][i] if i >= 0 else None
            if sample is not None and current != sample.previous:
                raise SwapError(f"验证期间池里的 {email} 记录已变化，没覆盖；请核实来源后重新导入")
            if i < 0:
                acc = new_account(email, files)
                pool["accounts"].append(acc)
                msg = f"已加入 {email}"
            else:
                acc = pool["accounts"][i]
                msg = f"已更新 {email}"
                if not (record_ok(acc) and same_login(acc["files"], files)):
                    bak = backup_account(acc, f"被新登录替换下来的 {email}")
                    replace_login(acc, files)
                    msg += f"（换成了这次新登录；池里原来那份另存到 {bak}）"
                elif acc["files"] != files:
                    bak = backup_account(acc, f"同一次登录重新导入前的 {email}")
                    msg += f"（同一次登录但文件不同，无法判断哪份更新；池里原来那份另存到 {bak}）"
            # 同代现场下次验证成功也会整组回写。现在就保护导入副本，不能等它被覆盖后再猜。
            live = snapshot()
            if live.problems or (is_login_of(live.files, email, like=files) and live.files != files):
                bak = backup_files(files, f"与现场不同或现场读不全，保留导入的 {email}", email=email)
                msg += f"（现场读不全或同一次登录的文件不同；导入副本另存到 {bak}）"
            acc.pop("isolated_update", None)  # 上面已单独保护有差异的旧记录
            record_check(acc, q, files=files)
            acc.pop("live_rejects", None)
            acc.pop("live_rejected_at", None)
            forget_unmanaged(pool, files)
            save_pool(pool)
        iso.keep = False
    return email, msg


def cmd_add(args) -> int:
    ensure_private_dir(data_dir())
    if args.from_dir is not None and not args.from_dir.strip():
        raise SwapError("--from 后面要写一个目录（现在是空的）")
    with pool_lock():
        recover_journal(print)  # 有没做完的切换先了结；了结不了就停在这里，别让人白登录一遍
        if args.from_dir is not None:
            # 来源可能就是现场（包括符号链接、同一目录的不同路径），恢复和取整组快照不能分两次拿锁。
            src = os.path.realpath(args.from_dir, strict=True)
            if not os.path.isdir(src):
                raise SwapError(f"{src} 不是目录")
            got = snapshot(src)
            pool = load_pool()
            i = find_index(pool, ident(got.files)[1])
            sample = _Import(got.files, pool["accounts"][i] if i >= 0 else None)
    if args.from_dir is not None:
        if got.problems:
            raise SwapError(f"{src} 里的登录文件读不完整：" + "；".join(got.problems))
        if ident(got.files)[0] == "none":
            raise SwapError(f"{src} 里没找到 agy 的登录文件。目录里有：{_listing(src)}")
        email, msg = _import_login(sample)
        print(f"{msg}（从 {src} 导入，验证只在副本上做）")
    else:
        cleanup_stale()
        if not _stdin_is_tty() and not os.environ.get("AGYSWAP_ALLOW_NO_TTY"):
            raise SwapError("登录要粘授权码，请在终端（或 tmux）里运行 `agyswap add`")
        agy = agy_bin()  # 找不到 agy 就在建临时目录之前报出来
        tmp = tempfile.mkdtemp(prefix="login-", dir=data_dir())
        keep = True  # 没确认存进池里之前，这个目录不删：里面是刚登录的号
        try:
            _seed_install_id(tmp)
            print("在隔离目录里登录新账号，不会动 agy 当前的登录。")
            print("下面会给出一个网址：用浏览器打开，登录要加的 Google 账号，"
                  "把页面上的授权码（或整个网址）粘回来回车。\n", flush=True)
            try:
                r = _run_child([agy, "login", "--no-browser"], env=agy_env(tmp), cwd=tmp)
            except OSError as e:  # 也可能在启动之后出错，不能仅凭一次快照认定没写过登录
                keep = _auth_leftovers(tmp, known=True)
                note = f"登录目录留在 {tmp}" if keep else "没有登录"
                raise SwapError(f"运行 agy 失败（{e.strerror or e}），{note}，账号池没变") from e
            got = snapshot(tmp)
            if ident(got.files)[0] == "none" and not got.problems:
                if r.returncode != 0:
                    keep = _auth_leftovers(tmp, known=True)
                    raise SwapError("没有登录成功，账号池没变")
                raise SwapError(f"agy 说登录好了，但没找到它写下的登录文件。目录先留着没删：{tmp}，"
                                f"里面有：{_listing(tmp)}")
            try:
                if got.problems:
                    raise SwapError("登录文件读不完整：" + "；".join(got.problems))
                email, msg = _import_login(got.files)
            except SwapError as e:
                raise SwapError(f"{e}。登录目录先留着没删：{tmp}（之后可以 `agyswap add --from {tmp}` 再试）") from e
            keep = False
        except KeyboardInterrupt:
            keep = _auth_leftovers(tmp, known=True)
            raise
        finally:
            # 即使正常取消或入池成功，也不能连同未知文件一起删。异常路径再独立核对目录项。
            if _auth_leftovers(tmp, known=sys.exc_info()[0] is not None):
                print(f"agyswap：有登录材料或目录读不清，已保留 {tmp}，请人工核实。", file=sys.stderr)
            elif not keep:
                shutil.rmtree(tmp, ignore_errors=True)
        print(f"\n{msg}")
    pool = load_pool()  # 编号按现在的池给（刚才存完到现在，池可能又被别的命令改过）
    i, live = find_index(pool, email), Live(pool)
    if i < 0:
        print(f"（{email} 刚存进去就又被别的命令从池里删掉了。）")
        return 0
    # _import_login 保证入池的是来源快照的同一次登录；不要把后来同邮箱的另一代说成这一份。
    acc = pool["accounts"][i]
    if not record_ok(acc) or not same_login(acc["files"], got.files):
        print(f"刚存入的 {email} 登录已被替换或无法核实，请重新查看账号池。")
        return 0
    print(f"它在池里是 #{i + 1}。")
    if live.snap.problems:
        print(live.notes()[0] + "，不能确认 agy 当前用的是哪份登录。")
        return 0
    if live.state == "ok" and live.idx == i and live.conflict:
        print(f"agy 现在登录的也是 {email}，但不是刚才这一次登录；运行 `agyswap use {i + 1}` 换成刚登录的这份。")
    elif live.managed and live.idx == i:
        if live.snap.files != pool["accounts"][i]["files"]:
            print("agy 现场与池里是同一次登录，但文件不同，不能确认哪份更新。")
        else:
            print("当前现场与池中记录一致，属于同一次登录；不代表刚导入的文件没有再变过。")
    else:
        who = live.email if live.state == "ok" else "（没登录或认不出）"
        print(f"agy 现在登录的是 {who}；要换过去运行 `agyswap use {i + 1}`。")
    return 0


def cmd_use(args) -> int:
    cleanup_stale()
    with pool_lock():
        recover_journal(print)
        pool = load_pool()
        live = Live(pool)
        if live.snap.problems:
            raise SwapError(live.notes()[0] + "；没切")
        idx = resolve(pool, args.target, live.idx)
        if live.managed and live.idx == idx:
            acc = pool["accounts"][idx]
            # 「现在就是这个号」和「这个号验证过能用」是两回事：这里不查也不写，只照实说上次检查的结果
            if acc.get("broken"):
                why = ("上次记入池的检查显示登录失效" if acc.get("last_kind") == "auth" else
                       "此前登录曾被判失效，尚未复验成功；记入池的最近一次检查没成功")
                print(f"agy 已经是 #{idx + 1} {acc['email']}，没有切；{why}"
                      f"（{acc.get('last_error') or '原因没记'}）。`agyswap list` 重查，或 `agyswap add` 重新登录这个号。")
                return 1
            print(f"agy 已经是 #{idx + 1} {acc['email']}，不用切。本次未验证，只看记入池的检查结果。")
            if not acc.get("check_ok"):
                print("提醒：这个号记入池的最近一次检查没成功，或者还没验证过；`agyswap list` 查一下。")
            return 0
        res = do_switch(pool, idx, live.snap.files, say=print)
    with _defer_interrupts():
        print(res["msg"])
        _switch_notice.set(None)
    if res["q"].usage:
        now = now_utc()
        bk = res["q"].usage.get("buckets") or {}
        at = res["q"].usage.get("at")
        print("  " + "  ".join(f"{name} {fmt_bucket(bk.get(k), now, at)}" for k, name in BUCKETS))
    pids, unknown = running_agy_pids()
    if pids is None:
        print("提醒：agy 进程状态未知，无法列出进程，请自行核实旧会话。")
    elif pids:
        print(f"提醒：发现 {len(pids)} 个 agy 进程还在跑（PID {', '.join(map(str, pids))}），"
              "切换前启动的会话可能仍使用旧号并刷新写回，请核实后重开。")
    else:
        print("新开的 agy 会话就用这个号了。")
    if pids is not None and unknown:
        print("提醒：有进程状态未知，无法判断是否为 agy。")
    print(_PROC_NOTE)
    return 0


def cmd_rm(args) -> int:
    cleanup_stale()
    with pool_lock():
        recover_journal(print)
        pool = load_pool()
        live = Live(pool)
        idx = resolve(pool, args.target, live.idx, exact_only=args.yes)
        email = pool["accounts"][idx]["email"]
        shown = login_key(pool["accounts"][idx]["files"])
    if not args.yes:  # 等人确认的时候不占着锁，免得卡住自动切换
        if not _stdin_is_tty() and not os.environ.get("AGYSWAP_ALLOW_NO_TTY"):
            raise SwapError("要确认才删；在脚本里用 -y，并且写编号或完整邮箱")
        try:
            ans = input(f"从账号池删掉 #{idx + 1} {email}？只删池里存的这份，不动 agy 当前登录 [y/N] ")
        except (EOFError, RuntimeError):  # 没输入就结束了（Ctrl-D、管道关了、标准输入根本没开）：当成没同意
            ans = ""
        if ans.strip().lower() not in ("y", "yes"):
            raise SwapError("没删")
    with pool_lock():
        recover_journal(print)
        pool = load_pool()
        i = find_index(pool, email)
        if i < 0:
            raise SwapError(f"{email} 已经不在池里了")
        acc = pool["accounts"][i]
        if login_key(acc["files"]) != shown:
            raise SwapError(f"等你确认的这会儿，池里的 {email} 被换成了另一次登录，没删；确定要删请重新运行")
        bak = backup_account(acc, f"rm 删掉的 {email}")  # 连旧版本留下的 other_files 一起另存
        initial, live = live, Live(pool)
        changed = initial.snap.files != live.snap.files
        uncertain = (changed or bool(initial.snap.problems or live.snap.problems)
                     or live.state in ("unknown", "mixed"))
        is_live = not uncertain and live.managed and live.idx == i
        marked = is_live or (uncertain and record_ok(acc))
        if marked:
            # 现场不确定时不能断言它不在现场。记的是被明确删除的那份池登录，不是残缺现场的指纹。
            mark = _mark(acc["files"])
            marks = [m for m in pool.get("unmanaged", []) if m != mark] + [mark]
            pool["unmanaged"] = marks[-UNMANAGED_KEEP:]
        del pool["accounts"][i]
        save_pool(pool)
    print(f"已从池里删掉 {email}（删掉的这份另存在 {bak}，确认不要了再删这个文件）")
    if is_live:
        print("它就是 agy 现在登录的号：agy 照常能用，只是池里没存了，自动切换不再管它，"
              "之后切到别的号时也不会把它再收进池（要收回来用 `agyswap save`）。")
    elif marked:
        why = ("现场登录文件读不全" if initial.snap.problems or live.snap.problems else
               "前后两次读到的现场不一致" if changed else "现场不是一次认得出的登录")
        print(f"{why}，不能确认它是否正在使用；已记下被删除的这一次登录，"
              "之后如果遇到它，不会自动收回池（要收回来用 `agyswap save`）。")
    if marked:
        print(f"池里只记最近 {UNMANAGED_KEEP} 份删除指纹；更早的登录再出现时可能重新入池。")
    return 0


def _service_state() -> str:
    if not shutil.which("systemctl"):
        return "（这台机器没有 systemctl）"
    try:
        r = subprocess.run(["systemctl", "--user", "is-active", "agyswap-auto"],
                           capture_output=True, text=True, timeout=10)
    except (OSError, subprocess.TimeoutExpired):
        return "查不到"
    s = r.stdout.strip()
    return {"active": "在运行", "inactive": "没运行", "failed": "出错停了"}.get(s, s or "没安装")


def paused_until() -> str | None:
    """返回 None（没暂停）、"forever" 或到期时间。只读，不改文件；读不懂就按一直暂停算。"""
    try:
        with open(pause_path(), "rb") as f:
            v = f.read().decode("utf-8").strip()
    except FileNotFoundError:
        try:
            os.lstat(pause_path())
        except FileNotFoundError:
            return None
        except OSError:
            pass
        return "forever"
    except (OSError, UnicodeDecodeError):
        return "forever"
    if v == "forever":
        return v
    t = _parse_time(v)
    if t is None:
        return "forever"
    return None if t <= now_utc() else v


def _pause_text(v: str) -> str:
    if v == "forever":
        return "已暂停（`agyswap resume` 恢复）"
    return f"已暂停到{_bj(_parse_time(v), '%m-%d %H:%M')}（`agyswap resume` 提前恢复）"


def cmd_pause(args) -> int:
    ensure_private_dir(data_dir())
    if args.minutes is not None and not 1 <= args.minutes <= 60 * 24 * 30:
        raise SwapError("暂停的分钟数要在 1 到 43200 之间")
    with switch_gate():  # 和自动切换「看暂停 + 写切换记录」那一步排队，见 switch_gate
        if args.minutes is None:
            atomic_write(pause_path(), "forever")
        else:
            atomic_write(pause_path(),
                         (now_utc() + dt.timedelta(minutes=args.minutes)).isoformat(timespec="seconds"))
    print("自动切换" + _pause_text(paused_until() or "forever") + "。这一刻要是已经有一次切换写下了切换记录"
          "（已经开始），那一次会做完；除此之外不再自动换号。手动 `agyswap use` 不受影响。")
    return 0


def cmd_resume(args) -> int:
    with switch_gate():
        path = pause_path()
        try:
            with contextlib.suppress(FileNotFoundError):
                os.unlink(path)
            if not _confirmed_absent(path):
                raise SwapError("暂停文件仍在，自动切换未恢复，请检查后重试")
        except OSError as e:
            raise SwapError(f"无法确认暂停文件已删除（{e}），请检查暂停状态") from e
    print("自动切换已恢复。")
    return 0


def cmd_status(args) -> int:
    first = None
    try:
        # 快照和询问在同一把锁里；读不全或有事务时，不能让 agy 顺手刷新。
        with pool_lock(wait=5):
            pool = load_pool()
            live = first = Live(pool)
            note = pending_journal_note()
            if live.snap.problems:
                st, out = "incomplete", "登录文件读不完整，这次没去问 agy"
            elif note and note.startswith(JOURNAL_UNKNOWN):
                st, out = "journal-unknown", "切换记录读不清，这次没去问 agy"
            elif note:
                st, out = "pending", "有切换记录没处理，这次没去问 agy"
            else:
                st, reported, out = login_status(diagnostic=True)
                after = Live(pool)
                if (after.snap.problems or after.state != live.state or after.email != live.email
                        or (live.state == "ok" and not same_login(after.snap.files, live.snap.files))):
                    st, out = "changed", "查询时登录变了或读不全，这次结果不算"
                if st == "in" and (after.state != "ok" or not reported or reported.lower() != after.email.lower()):
                    st, out = "mismatch", f"{out}（与本地登录身份不一致，无法确认认证来源）"
                live = after
    except LockBusy:
        pool = load_pool()
        live = Live(pool)
        note = pending_journal_note()
        st, out = "busy", "别的 agyswap 或它启动的 agy 正占着账号池，这次没去问 agy；过一会儿再看"
        print("以下是未拿到锁时读到的现场，可能正在变动。")
    if live.managed and st != "in":
        print(f"本地登录文件显示：{live.email}（池里 #{live.idx + 1}）")
    elif live.managed:
        print(f"agy 登录的是：{live.email}（池里 #{live.idx + 1}）")
    for n in live.notes(local_only=st != "in"):
        print(n)
    aux_notes = dict.fromkeys(n for sample in (first, live) if sample is not None and sample.managed
                              for n in _live_aux_notes(pool, pool["accounts"][sample.idx],
                                                       sample.snap.files, sample.snap.files))
    for n in aux_notes:
        print(n)
    print(f"agy login --status：{out or '无输出'}")
    pids, unknown = running_agy_pids()
    if pids is None:
        print("agy 进程状态未知，无法列出进程。")
    else:
        print(f"正在运行的 agy 进程：{len(pids)} 个" + (f"（PID {', '.join(map(str, pids))}）" if pids else ""))
        if unknown:
            print("有进程状态未知，无法判断是否为 agy。")
    print(_PROC_NOTE)
    cfg, problems = load_config()
    p = paused_until()
    policy = ("（配置有问题，自动检查将跳过本轮）" if problems else
              f"（剩余 ≤{cfg['threshold']}% 换号，每 {cfg['interval']} 秒查一次"
              + (f"；界面里有回合在跑时最多等 {cfg['turn_wait']} 秒再换" if cfg["turn_wait"] else "") + "）")
    print(f"自动切换服务：{_service_state()}" + (f"，{_pause_text(p)}" if p else "") + policy)
    for m in problems:
        print(m)
    last = _parse_time(pool.get("last_switch_at"))
    if last:
        print(f"上次换号：{_bj(last, '%m-%d %H:%M')}")
    bad = [f"#{i + 1} {a['email']}" for i, a in enumerate(pool["accounts"]) if not record_ok(a)]
    print(f"账号池：{len(pool['accounts'])} 个号，存在 {pool_path()}"
          + (f"；记录有问题的：{'、'.join(bad)}" if bad else ""))
    if note:
        print(note)
    with contextlib.suppress(FileNotFoundError):
        names = sorted(os.listdir(data_dir()))
        kept = [n for n in names if n.startswith(("login-", "kept-iso-"))]
        for n in names:
            if n.startswith(("iso-", "probe-")):
                path = os.path.join(data_dir(), n)
                if not _created_here(path):
                    print(f"没有可核实创建记号的目录：{n}（可能有旧登录副本，不自动删除，请人工检查）")
                with contextlib.suppress(FileNotFoundError, NotADirectoryError):
                    os.lstat(os.path.join(path, KEEP_MARK))
                    print(f"带留存记号的隔离目录：{n}（可能还在使用，先别删）")
        isolated = [n for n in names if n.startswith(ISOLATED_BACKUP)]
        unadopted = [n for n in names if n.startswith(UNADOPTED_BACKUP)]
        repl = [n for n in names if n.startswith("replaced-") and n not in isolated and n not in unadopted]
        old = []
        for n in names:
            if n.startswith("accounts.json.before-"):
                entry = os.lstat(os.path.join(data_dir(), n))
                if stat.S_ISREG(entry.st_mode) and entry.st_size:
                    old.append(n)
                else:
                    print(f"疑似未完成的旧池备份：{n}（请检查，不要直接用于恢复）")
        if kept:
            print("留着没删的登录目录（里面有登录，确认不要了再删）：" + "、".join(kept))
        if repl:
            print(f"被换下来另存的登录：{len(repl)} 份（{data_dir()}/replaced-*，不含轮替留底，确认不要了再删）")
        if isolated:
            print(f"隔离更新的轮替留底：{len(isolated)} 份（{data_dir()}/{ISOLATED_BACKUP}*，每个号只留最近一份）")
        if unadopted:
            print(f"未收录现场的轮替留底：{len(unadopted)} 份（{data_dir()}/{UNADOPTED_BACKUP}*，每个号只留最近一份）")
        if old:
            print(f"升级前的旧账号池备份：{'、'.join(old)}（未验证内容，恢复前请核实完整性）")
    if live.snap.problems:  # 未拿到锁也不能把不完整的本地状态报成成功
        return 1
    if st == "mismatch" or (note and note.startswith(JOURNAL_UNKNOWN)):
        return 1
    return 0 if st in ("in", "busy", "pending") or (
        live.state == "none" and st not in ("incomplete", "changed", "journal-unknown")) else 1


def cmd_config(args) -> int:
    if args.key and args.key not in CONFIG_DEFAULTS:
        raise SwapError(f"没有 {args.key} 这个配置项，可用的：{'、'.join(CONFIG_DEFAULTS)}")
    if args.value is None:
        cfg, problems = load_config()
        if args.key:
            if problems:
                raise SwapError("；".join(problems))
            print(cfg[args.key])
        else:
            for k in CONFIG_DEFAULTS:
                print(f"{k} = {cfg[k]}    # {CONFIG_HELP[k]}")
            for m in problems:
                print(m)
        return 0
    val = validate_config(args.key, args.value)
    with pool_lock():
        try:
            user = _read_config(confirm=True)
        except SwapError as e:
            raise SwapError(f"{e}，没保存；请先核对原配置") from e
        user[args.key] = val
        try:
            text = json.dumps(user, ensure_ascii=False, indent=2) + "\n"
        except (ValueError, RecursionError) as e:
            raise SwapError(f"配置文件 {config_path()} 里有存不了的内容（{e}），没保存；先把它改好或删掉") from e
        atomic_write(config_path(), text)
    print(f"{args.key} = {val}（自动切换服务下一轮就按新值来，不用重启）")
    return 0


# ---------------------------------------------------------------- 自动切换

def _cooling(a: dict, cfg: dict) -> bool:
    """这个号是不是连着几次「换过去验证没过又撤回」、还在冷却里：是的话自动切换先不选它。
    头一次被拒不算（可能只是网络抖了一下）；连着 LIVE_REJECT_LIMIT 次起，隔 broken_retry 才再试。
    手动 use 不受影响；换成功一次、或者重新 add / save 这个号，计数清零。"""
    n = a.get("live_rejects")
    if isinstance(n, bool) or not isinstance(n, int) or n < LIVE_REJECT_LIMIT:
        return False
    at = a.get("live_rejected_at")
    age = _age(at, now_utc())
    if age is None:
        return _parse_time(at) is None  # 格式坏时仍限频；未来日期不无限冷却
    return age < cfg["broken_retry"]


def _needs_query(a: dict, cfg: dict, now: dt.datetime) -> bool:
    """别的号现在要不要重查。隔多久看的是「最近这一次检查是什么结果」：
    查成功的按缓存期（缓存里相关额度在查到之后过了恢复时间，就提前重查）；这次是明确的登录失效，
    按失效重试的间隔；别的失败（网络之类）按失败重试的间隔 —— 哪怕这个号以前标过失效，
    也不因为一次网络错误再等一整个失效周期。"""
    if a.get("auto_recheck") is True:
        return True
    age = _age(a.get("checked_at"), now)
    if age is None:
        return True
    kind = a.get("last_kind")
    if kind not in ("ok", "auth", "other"):  # 旧版本存的记录没有这一项：按当时的标记推
        kind = "ok" if a.get("check_ok") else "auth" if a.get("broken") else "other"
    if kind == "auth":
        return age > cfg["broken_retry"]
    if kind == "other":
        return age > cfg["retry_failed"]
    return age > cfg["others_ttl"] or reset_passed(a.get("usage"), cfg["scope"], now)


class _TurnWait:
    """常驻的自动切换专用：记着「这一回等界面里的回合跑完」等到哪了。
    只有 cmd_auto 的常驻循环会建它；`auto --once`、手动 use、直接调 auto_cycle() 时没有，也就完全不等。"""

    def __init__(self):
        self.email = None       # 是在等哪个号的换号
        self.since = None       # 这一回从什么时候开始等（_tick() 的读数）；None = 没在等
        self.cap = None         # 开始等的时候 turn_wait 是多少（中途改了要重算截止时刻）
        self.until = ""         # 给人看的截止时刻；同一回里不变，日志才不会每轮多一行
        self.pending = False    # 这一轮是不是因为有回合在跑才没换
        self.settled = False    # 这一轮是不是明确了结了：当前号够用了，或者换成了
        self.noted = False      # 这一回「到上限、不再等」那句话说过没有
        self.released_at = None  # 这一回等满以后，第一次真的有候选走到「动手换」那一步是什么时候
        self.freed = False      # 这一轮是不是已经因为等满而放行过（同一轮里不再改主意）
        self.off = False        # 问回合数的那一下里登录文件变了：这次运行不再等
        self.early = False      # 上一次是不是因为「回合停了」而提前醒的
        self.rearm_at = None    # 这个时刻之前不再因为「回合停了」提前醒（回合刚停又接上时防抖）


_turn_wait = contextvars.ContextVar("_turn_wait", default=None)


def _tick() -> float:
    return time.monotonic()


def _nap(seconds: float) -> None:
    time.sleep(seconds)


def _turn_done(yes: bool = True) -> None:
    """这一轮明确了结了（当前号查出来够用，或者换成了）：常驻循环据此结束这一回的等待。
    别的结局（没处可换、没查成、换了又被拒……）都不在这里分辨：一回等待最多 turn_wait 秒，
    等满以后必须真的有候选走到「动手换」那一步，再过一段时间，才允许重新等（见 turns_busy）。"""
    tw = _turn_wait.get()
    if yes and tw is not None:
        tw.settled = True


def _status_field(out: str, name: str) -> str | None:
    """`名字: 值` 这样的行在输出里正好出现一次才算数，返回它的值；没有、或者出现了不止一次（不管
    哪一次写得规不规矩），都返回 None——互相矛盾或含糊的输出不能拿来当「明确」的答案。"""
    rows = re.findall(rf"^([ \t]*{re.escape(name)}[ \t]*):(.*)$", out, re.M)
    if len(rows) != 1 or rows[0][0] != name:   # 多于一行，或者唯一的那行写得不规矩（缩进、冒号前有空格）
        return None
    return rows[0][1].strip()


def server_turns(timeout: float | None = None) -> int | None:
    """共享后台服务（agy server）里正在跑的回合数。明确在运行并报了数字就返回它；明确没在运行返回 0；
    命令失败、超时、输出看不懂，一律返回 None。调用方只在「明确大于 0」时才等，0 和 None 都不拦换号。
    这条命令只读、不碰登录文件，所以不把现场锁的描述符交给它：万一它留下不退出的后代进程，
    也不会一直占着账号池的锁。"""
    try:
        ensure_private_dir(data_dir())
        r = _run_child([agy_bin(), "server", "status"], gate=_before_auto_spawn.get(),
                       timeout=TURN_STATUS_TIMEOUT if timeout is None else timeout,
                       stdout=subprocess.PIPE, stderr=subprocess.PIPE,
                       env=agy_env(), cwd=data_dir(), stdin=subprocess.DEVNULL)
    except _PauseBeforeQuery:
        raise
    except (subprocess.TimeoutExpired, OSError, SwapError):
        return None
    if r.returncode != 0:
        return None
    out = ANSI_RE.sub("", r.stdout.decode("utf-8", errors="replace"))
    state = _status_field(out, "Status")
    if state == "inactive":
        return 0
    if state != "running":
        return None
    turns = _status_field(out, "Active turns")
    return int(turns) if turns is not None and re.fullmatch(r"\d{1,6}", turns) else None


@contextlib.contextmanager
def _poll_gate():
    """等回合的轮询起 agy 之前也过暂停关口（和 pause 排队）：暂停先到就不起。只管启动这一下，不管等它跑完。"""
    with switch_gate():
        if paused_until():
            raise _PauseBeforeQuery("自动切换已暂停")
        yield


def _turn_pause(tw: _TurnWait, cap: int | None, interval: int) -> bool:
    """常驻循环一轮结束后调用。这一轮是因为界面里有回合在跑才没换的话：短睡、早醒（回合停了、
    到上限了、被暂停了），最多 TURN_ROUND 秒，然后返回 True，让循环立刻照常再跑一轮（重查额度、
    重读配置、重新决定）。其它情况返回 False，循环照旧睡 interval。等的这段时间不拿账号池的锁。
    cap 是这一轮读到的 turn_wait；None = 这一轮没读成配置（不知道，起点先留着）。
    等的时候出任何意外：这次运行不再等回合，并且马上回去重新决定（不能因此拖到下一个 interval）。
    只有被停掉（SystemExit）照常往外走。"""
    if cap is None or not cap or not tw.pending or tw.since is None:
        try:
            if tw.settled or cap == 0 or (not tw.pending and paused_until()):
                tw.since = tw.rearm_at = tw.released_at = None   # 这一回了结了：下次再碰上回合在跑，重新给足时间
        except Exception:  # noqa: BLE001 —— 看一眼暂停都出错：起点留着，照旧睡
            pass
        tw.early = False
        return False
    try:
        now = _tick()
        tw.rearm_at = now + TURN_REARM if tw.early else None   # 上次提前醒来却又接着等：隔一会儿再提前
        tw.early = False
        until = min(tw.since + cap, now + min(interval, TURN_ROUND))
        while True:
            left = until - _tick()
            if left <= 0:
                break
            _nap(min(TURN_POLL, left))   # 先睡再问：相邻两轮之间至少隔一拍
            left = until - _tick()
            if left <= 0:
                break
            if tw.rearm_at is not None and _tick() < tw.rearm_at:
                continue
            try:
                with _auto_query_gate(_poll_gate):   # 问一次最多等到这一段结束，不把期限拖过去
                    n = server_turns(min(TURN_STATUS_TIMEOUT, left))
            except _PauseBeforeQuery:
                break
            if not (type(n) is int and n > 0):
                tw.early = True
                break
        return True
    except Exception as e:  # noqa: BLE001 —— 等回合只是「尽量不打断」，出什么错都不能耽误换号
        tw.off = True
        _log(f"等界面里的回合时出了意外（{e!r}）；这次运行不再等回合，照常换号")
        return True


def auto_cycle(cfg: dict) -> str:
    """查一次当前号额度，够低就换到别的号。返回一句话说明这一轮做了什么。"""
    notes: list[str] = []
    _switch_notice.set(None)
    try:
        msg = _auto_cycle(cfg, notes)
        _switch_notice.set(msg)  # 离开本轮的异常保护之前，先让入口能补报完整摘要
    except SwapError as e:
        if notes:  # 这一轮已经攒下的话（比如「上次切换已撤回」）不能跟着丢
            raise type(e)(f"{e}；这一轮此前：{'；'.join(notes)}") from e
        raise
    except BaseException:  # 被停掉（SIGTERM）或意外错误：攒下的话（比如「切换被打断，已恢复到…」）先说出来
        if not isinstance(_switch_notice.get(), str) and notes:
            print("；".join(notes), flush=True)
        raise
    return msg


def _auto_cycle(cfg: dict, notes: list) -> str:
    thr = cfg["threshold"] / 100.0
    scope = cfg["scope"]

    def tail() -> str:
        return ("；" + "；".join(notes)) if notes else ""

    p = paused_until()
    if p:  # 暂停时不查额度、不动登录文件和账号池，连上次没做完的切换也留给人处理
        return "自动切换" + _pause_text(p)
    with pool_lock():
        with switch_gate():  # 等池锁的这段时间里可能有人按了暂停：拿到锁后、处理上次没做完的切换之前再看一次
            p = paused_until()
            if p:
                return "自动切换" + _pause_text(p)
            recover_journal(notes.append)
        pool = load_pool()
        live = Live(pool)
        if not live.managed:
            why = live.notes()[0].rstrip("。") if live.notes() else "现场不归池管"
            return f"{why}；不动" + tail()
        active, cur = live.email, live.idx

        @contextlib.contextmanager
        def gate():
            """与 pause 排队：这个锁只保护启动查询或写切换记录，不等查询结束。"""
            with switch_gate():
                p2 = paused_until()
                if p2:
                    raise _PauseBeforeQuery("自动切换" + _pause_text(p2) + "，这轮不换")
                yield

        def query_other(i: int) -> Q:
            with _auto_query_gate(gate):
                return query_account(pool, i)

        acc = pool["accounts"][cur]
        def note_aux(after, saved=None):
            notes.extend(n for n in _live_aux_notes(pool, acc, live.snap.files, after, saved=saved)
                         if n not in notes)

        if len(pool["accounts"]) < 2:
            note_aux(live.snap.files)
            return f"池里只有 {active} 一个号，没处可换" + tail()
        p = paused_until()  # 处理旧记录到这里要不了多久，但还是在动用 agy 之前再看一眼暂停
        if p:
            note_aux(live.snap.files)
            return "自动切换" + _pause_text(p) + tail()
        try:
            with _auto_query_gate(gate):
                q = query_usage()
        except _PauseBeforeQuery as e:
            note_aux(live.snap.files)
            return str(e) + tail()
        files = _same_live(live.snap.files, active)
        if files is None:
            note_aux(live.snap.files)
            return "查额度的这几秒里 agy 的登录被别的程序改了，这轮不动" + tail()
        stable = _same_token_names(live.snap.files, files)
        take = _live_files_for_pool(acc, live.snap.files, files) if q.usage and stable else None
        note_aux(files, take)
        record_check(acc, q, files=take, observed=files)
        save_pool(pool)
        if not stable:
            return "查额度前后登录文件集合不一致，这次只记查询结果，没收文件，这轮不动" + tail()
        # 只按这一次查到的结果判断，不看以前标过什么。原号诊断在复查时替换，不叠加。
        auth_note = None
        if q.usage:
            rem = effective_remaining(q.usage, scope)
            if rem is None:
                return f"{active} 的额度数字不全，没法判断，不动" + tail()
        elif q.kind == "auth":
            rem = 0.0
            auth_note = f"{active} 登录失效（{q.err}）"
            notes.append(auth_note)
        else:
            return f"查 {active} 额度失败（{q.err}），这轮不动" + tail()
        _turn_done(rem > thr)
        if rem > thr:
            return f"{active} 剩 {_pct(rem)}，够用" + tail()
        dwell = _age(pool.get("last_switch_at"), now_utc())
        if dwell is not None and dwell < cfg["min_dwell"]:
            return f"{active} 剩 {_pct(rem)}，但刚换过号，先不换" + tail()

        clock_rechecked = set()

        def cooling(a: dict) -> bool:
            return a["email"] not in clock_rechecked and _cooling(a, cfg)

        def good(a: dict) -> float | None:
            """这个号的最近一次检查成功、数字齐全、高于阈值而且比当前号多，就返回它的剩余。"""
            if a.get("broken") or not a.get("check_ok"):
                return None
            if cooling(a):
                return None
            r = effective_remaining(a.get("usage"), scope)
            return r if r is not None and r > thr and r > rem else None

        # 当前号不够了：看别的号
        left = []
        for i, a in enumerate(pool["accounts"]):
            if i == cur:
                continue
            if not record_ok(a):
                notes.append(f"{a['email']} 的记录不对劲，跳过")
                continue
            if cooling(a):
                notes.append(f"{a['email']} 连着 {a['live_rejects']} 次换过去都没验证过，先不试它")
                continue
            now = now_utc()
            rejected = _parse_time(a.get("live_rejected_at"))
            count = a.get("live_rejects")
            future_reject = type(count) is int and count >= LIVE_REJECT_LIMIT and rejected is not None and rejected > now
            if future_reject or _needs_query(a, cfg, now):
                p = paused_until()  # 一轮里要查好几个号，每查一个之前都看一眼暂停
                if p:
                    return f"{active} 剩 {_pct(rem)}，但自动切换" + _pause_text(p) + "，这轮到此为止" + tail()
                try:
                    if future_reject:
                        # 重定一个可用的限频起点，和这次隔离结果一起落盘。只有本轮查成才允许破例试一次。
                        a["live_rejected_at"] = now.isoformat()
                    q2 = query_other(i)
                    if future_reject and q2.usage:
                        clock_rechecked.add(a["email"])
                except _PauseBeforeQuery as e:
                    return str(e) + tail()
                if not q2.usage:
                    notes.append(f"查 {a['email']} 失败：{q2.err}")
            if good(a) is not None:
                left.append(i)
        if not left:
            return f"{active} 剩 {_pct(rem)}，别的号也没有更多的，等恢复" + tail()

        def outgoing_check(q2: Q) -> str | None:
            """换号前对原号的复查：恢复了就不换；复查没成、数字不全，保守起见也不换。"""
            nonlocal rem, auth_note
            if auth_note is not None:
                notes.remove(auth_note)
                auth_note = None
            if q2.usage:
                r2 = effective_remaining(q2.usage, scope)
                if r2 is None:
                    return f"换号前复查 {active}，额度数字不全，这轮不换"
                rem = r2
                return f"{active} 已经恢复到 {_pct(r2)}，不换了" if r2 > thr else None
            if q2.kind == "auth":
                rem = 0.0
                auth_note = f"{active} 登录失效（{q2.err}）"
                notes.append(auth_note)
                return None
            return f"换号前复查 {active} 没查成（{q2.err}），这轮不换"

        def accept(q2: Q) -> str | None:
            """自动切换对目标的要求：换过去后必须查成功、数字齐全、高于阈值。"""
            if not q2.usage:
                return f"换过去后查额度没成（{q2.err}）"
            r2 = effective_remaining(q2.usage, scope)
            if r2 is None:
                return "换过去后额度数字不全"
            return f"换过去后发现它实际只剩 {_pct(r2)}" if r2 <= thr else None

        tw = _turn_wait.get()
        turn_cap = cfg["turn_wait"] if tw is not None else 0

        def turns_busy() -> str | None:
            """界面里有回合在跑、而且这一回还没等到上限：返回「先不换」的那句话；否则返回 None（照常换）。
            登录文件一被替换，agy 的共享后台服务就会取消正在跑的回合，所以尽量等它跑完再换。
            只有常驻的自动切换会等；当前号见底、登录失效、问不出来，都不等。"""
            if (not turn_cap or tw.off or tw.freed or auth_note is not None or rem <= TURN_FLOOR
                    or clock_rechecked):
                return None
            if tw.email != active:
                tw.email, tw.since, tw.released_at = active, None, None
            budget = TURN_STATUS_TIMEOUT
            if tw.since is not None:
                now = _tick()
                waited = now - tw.since
                if (waited >= turn_cap and tw.released_at is not None
                        and now - tw.released_at >= max(turn_cap, cfg["interval"])):
                    # 这一回等满以后已经真的动手换过，而且那之后又过了一段时间：旧起点作废，可以重新等
                    tw.since = tw.released_at = None
                elif waited >= turn_cap:
                    # 这一回已经等满：不问了，直接去换（不能因为再问一次又多拖）。等满以后必须真的有候选走到
                    # 「动手换」那一步（见下面 do_switch 之前记 released_at 的地方），再过一段时间，才谈得上
                    # 重新等；光是时间过去了、或者放行了却没有候选可换，都不算。
                    note = f"等界面里的回合已到上限（{turn_cap} 秒），不再等"
                    if not tw.noted and note not in notes:
                        notes.append(note)
                    tw.noted = True
                    tw.freed = True   # 这一轮后面再看回合（动手前那一眼、换下一个候选）都不再改主意
                    return None
                else:
                    budget = min(budget, turn_cap - waited)   # 问一次也不许把上限拖过去
            look = snapshot()
            try:
                with _auto_query_gate(gate):
                    n = server_turns(budget)
            except _PauseBeforeQuery as e:
                return str(e)
            except Exception:  # noqa: BLE001 —— 探测本身出意外：当成问不出来，照常往下（现场照样要核对）
                n = None
            now_live = snapshot()
            if look.problems or now_live.problems or now_live.files != look.files:
                tw.off = True   # 不管是谁动的：以后不问了，免得因为这一问反复换不成
                return "问后台服务有没有回合在跑的这一下里 agy 的登录文件变了，这轮不换；这次运行之后不再等回合"
            if not (type(n) is int and n > 0):
                return None
            if tw.since is None:
                tw.since, tw.cap, tw.noted, tw.released_at = _tick(), None, False, None
            if tw.cap != turn_cap:   # 刚开始等，或者中途改了 turn_wait：截止时刻只在这时算一次
                end = now_utc() + dt.timedelta(seconds=max(0.0, tw.since + turn_cap - _tick()))
                tw.cap, tw.until = turn_cap, _bj(end, "%H:%M:%S")
            tw.pending = True
            return f"{active} 该换号了；界面里有回合在跑，等它跑完再换（最多等到 {tw.until}）"

        def outgoing_and_turns(q2: Q) -> str | None:
            """原号复查过关以后、真正动手之前，再看一眼回合：从这里到替换登录文件只剩写切换记录这一步。"""
            reason = outgoing_check(q2)
            if reason is None:
                return turns_busy()
            _turn_done(bool(q2.usage) and rem > thr)   # 原号自己恢复了：这一回等待也就了结了
            return reason

        wait_msg = turns_busy()
        if wait_msg:
            return wait_msg + tail()
        rechecked = set()
        while left:
            # 每次都按「现在知道的」剩余额度挑最多的（一样多挑编号小的）：某个号当场重查后变少了，就该排到后面
            left = [i for i in left if good(pool["accounts"][i]) is not None]
            if not left:
                break
            i = min(left, key=lambda k: (-good(pool["accounts"][k]), k))
            a = pool["accounts"][i]
            p = paused_until()  # 先看一眼暂停，省得白白再查一遍；真正算数的那一次在 gate 里
            if p:
                return f"{active} 剩 {_pct(rem)}，但自动切换" + _pause_text(p) + "，这轮不换" + tail()
            age = _age(a.get("checked_at"), now_utc())
            if (age is None or age > RECHECK_AGE) and i not in rechecked:
                rechecked.add(i)  # 不是这一轮刚查的：动手前当场再查一次（每个号最多一次），然后重新挑
                try:
                    query_other(i)
                except _PauseBeforeQuery as e:
                    return str(e) + tail()
                if good(a) is None:
                    notes.append(f"{a['email']} 当场再查，已经不够换了")
                continue
            left.remove(i)
            if tw is not None and tw.freed and tw.released_at is None:
                tw.released_at = _tick()   # 等满放行以后，头一次真的有候选（过了补查）走到动手这一步
            try:
                def tell(note):
                    if note not in notes:
                        notes.append(note)

                res = do_switch(pool, i, files, say=tell,
                                outgoing_check=outgoing_and_turns, accept=accept, gate=gate)
            except Rejected as e:
                _note_switch(notes, str(e))
                previous = e.journal["before"] if e.journal else files
                current = snapshot()
                files = current.files
                if current.problems or files != previous:
                    if e.journal:
                        # 撤回已清过记录，重新留下本次差异，避免下条命令重新收录。
                        _hold(e.journal, "候选撤回后现场变了", files, _differences(files, previous) or KNOWN_FILES)
                    return f"{active} 剩 {_pct(rem)}，想换号但没成，而且现场变了，这轮到此为止" + tail()
                continue
            except Aborted as e:
                # 复查结果可能已写入，文件集合变化使切换提前停止，未经过 outgoing_check。
                if auth_note is not None and acc.get("last_kind") != "auth":
                    notes.remove(auth_note)
                return str(e) + tail()
            _turn_done()
            try:
                real = effective_remaining(res["q"].usage, scope)
                return f"{active} 剩 {_pct(rem)} → {res['msg']}（它实际剩 {_pct(real)}）" + tail()
            except BaseException:
                _note_switch(notes, res["msg"])  # 已提交，只是还没来得及把结果交给上一层
                raise
        return f"{active} 剩 {_pct(rem)}，想换号但都没换成" + tail()


def _log(msg: str) -> None:
    print(f"[{dt.datetime.now(BJT).strftime('%m-%d %H:%M:%S')} 北京时间] {msg}", flush=True)


def cmd_auto(args) -> int:
    ensure_private_dir(data_dir())
    cleanup_stale()
    lock_fd = os.open(os.path.join(data_dir(), "auto.lock"), os.O_RDWR | os.O_CREAT, 0o600)
    try:
        fcntl.flock(lock_fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
    except BlockingIOError:
        raise SwapError("已经有一个 agyswap auto 在跑了（多半是后台服务），不用再开") from None

    def _term(_sig, _frm):  # 被停掉时走正常的异常路径，让切到一半的切换先恢复
        raise SystemExit(0)

    signal.signal(signal.SIGTERM, _term)

    def check_round(cfg, problems):
        if problems:
            return "配置有问题，本轮跳过，不查也不换；" + "；".join(problems)
        return auto_cycle(cfg)

    if args.once:
        msg = check_round(*load_config())
        with _defer_interrupts():
            print(msg)
            _switch_notice.set(None)
        return 0
    turn = _TurnWait()

    def resident_round(cfg, problems):
        token = _turn_wait.set(turn)  # 只有常驻循环的这一轮看得到；出了这一轮就收回，不漏给别的调用
        try:
            return check_round(cfg, problems)
        finally:
            _turn_wait.reset(token)

    _log(f"agyswap {VERSION} auto 启动")
    last_msg, last_at = None, 0.0
    while True:
        interval = CONFIG_DEFAULTS["interval"]
        turn.pending = turn.settled = turn.freed = False
        turn_cap = None  # 这一轮还没读到 turn_wait；配置读不成就一直是 None（不知道，不等于关掉）
        try:
            cfg, problems = load_config()  # 每轮重读，改配置不用重启
            interval = cfg["interval"]
            turn_cap = None if problems else cfg["turn_wait"]
            msg = resident_round(cfg, problems)
        except SwapError as e:
            msg = f"没法继续：{e}"
        except Exception as e:  # noqa: BLE001 —— 常驻进程不能因为一次意外就退出
            msg = f"意外错误：{e!r}"
        _switch_notice.set(msg)  # 配置和异常提示也按同一办法交接
        with _defer_interrupts():
            log_now = msg != last_msg or time.time() - last_at > 3600  # 没变化就一小时报一次平安
            if log_now:
                _log(msg)
            _switch_notice.set(None)  # 本轮已报告或按约定静默，不带到下一轮
        if log_now:
            last_msg, last_at = msg, time.time()
        with contextlib.suppress(Exception):
            cleanup_stale()
        if _turn_pause(turn, turn_cap, interval):  # 界面里有回合在跑：短睡、早醒，然后直接跑下一轮
            continue
        time.sleep(interval)


# ---------------------------------------------------------------- 入口

# ---------------------------------------------------------------- 留底：看、收回、清理

BACKUP_PREFIX = "replaced-"
MAX_BACKUP_FILE = 8 * 1024 * 1024  # 一份留底最多读这么大：几个登录文件（各不超过 MAX_AUTH_FILE）加旧版本的 other_files
MAX_SHOWN = 4096    # 一段要显示的字最多这么多个字符：再长的原因不显示原文（正常的原因只有几十个字，也免得被正则拖慢）
MAX_EMAIL = 254     # 邮箱最长也就这么长；再长的不显示原文
_EPOCH = dt.datetime(1970, 1, 1, tzinfo=dt.timezone.utc)


class _Bak:
    """数据目录里的一份留底（replaced-*）。只读取样；stamp 和 digest 用来在删之前核对它还是看到的那一份。"""
    __slots__ = ("name", "stamp", "digest", "when", "why", "files", "extra", "problem", "secrets", "missing")

    def __init__(self, name: str):
        self.name = name
        self.stamp = None    # lstat 取到的文件记号；取不到是 None
        self.digest = None   # 内容的 sha256；没读成是 None
        self.when = None     # 留底时间：文件里写的 saved_at，没有就用文件修改时间
        self.why = ""        # 当时写下的原因
        self.files = None    # 一组格式合格的登录文件；存的不是登录就是 None
        self.extra = None    # 旧版本留下、现在不认的文件（other_files）
        self.problem = None  # 读不出的原因
        self.secrets = ()    # 这份留底里出现过的令牌值，显示时要遮掉
        self.missing = False  # 确实没有这个目录项（别的读不到不算：那是「没法核实」，不是「不在了」）

    @property
    def rotating(self) -> bool:
        return self.name.startswith((ISOLATED_BACKUP, UNADOPTED_BACKUP))

    @property
    def token(self) -> tuple:
        return self.stamp, self.digest


def _no_json_constant(name: str):
    raise ValueError(f"不是标准 JSON：{name}")


def _token_values(data) -> tuple:
    """留底里出现过的全部令牌值：任何位置的 access_token / refresh_token / id_token（8 个字符以上），
    包括套在字符串或 {"b64": …} 里的令牌文件。只用来在显示时把它们遮掉。不用递归，层数再深也走得完。"""
    found, todo = set(), [data]
    while todo:
        node = todo.pop()
        if isinstance(node, dict):
            if set(node) == {"b64"}:
                raw = _raw_bytes(node)
                if raw is not None:
                    with contextlib.suppress(UnicodeDecodeError):
                        todo.append(raw.decode("utf-8"))
                continue
            for k, v in node.items():
                if k in ("access_token", "refresh_token", "id_token") and isinstance(v, str) and len(v.strip()) >= 8:
                    found.add(v.strip())
                todo.append(v)
        elif isinstance(node, list):
            todo.extend(node)
        elif isinstance(node, str) and node.lstrip()[:1] in ("{", "["):
            with contextlib.suppress(ValueError, RecursionError):
                todo.append(json.loads(node))
    return tuple(sorted(found, key=len, reverse=True))  # 长的先遮，免得被它的一段先替换掉


def _read_backup(name: str) -> _Bak:
    """读一份留底。任何读不出、看不懂都记在 problem 里，不抛错：坏的留底也要能列出来、能删。"""
    b = _Bak(name)
    path = os.path.join(data_dir(), name)
    try:
        st = os.lstat(path)
    except OSError as e:
        b.problem = f"读不到（{e.strerror or e}）"
        b.missing = isinstance(e, FileNotFoundError)
        return b
    b.stamp = _file_stamp(st)
    with contextlib.suppress(OverflowError, OSError, ValueError):
        b.when = dt.datetime.fromtimestamp(st.st_mtime, dt.timezone.utc)
    if not stat.S_ISREG(st.st_mode):
        b.problem = "不是普通文件"
        return b
    if st.st_size > MAX_BACKUP_FILE:
        b.problem = "大得不正常"
        return b
    try:
        with open(path, "rb", opener=_open_known) as f:
            raw = f.read(MAX_BACKUP_FILE + 1)
            if len(raw) != st.st_size or _file_stamp(os.fstat(f.fileno())) != b.stamp:
                b.problem = "读取时文件变了"
                return b
    except OSError as e:
        b.problem = f"读不到（{e.strerror or e}）"
        return b
    b.digest = hashlib.sha256(raw).hexdigest()
    try:
        data = json.loads(raw.decode("utf-8"), parse_constant=_no_json_constant)
    except (ValueError, RecursionError):
        b.problem = "不是合格的 JSON"
        return b
    b.secrets = _token_values(data)
    if not isinstance(data, dict):
        b.problem = "格式不对"
        return b
    if isinstance(data.get("why"), str):
        b.why = data["why"]
    saved = _parse_time(data.get("saved_at"))
    if saved is not None:
        b.when = saved
    files = data.get("files")
    if files and _valid_files(files):
        b.files = {k: _canonical(v) for k, v in files.items()}
    extra = data.get("other_files")
    if extra:  # 非空就记下。不是「文件名 → 内容」这种样子的也记：比较时它不会被当成「池里都有」
        b.extra = extra
    return b


def _any_backup() -> bool:
    """数据目录里有没有留底。只看名字，不读内容。"""
    try:
        return any(n.startswith(BACKUP_PREFIX) for n in os.listdir(data_dir()))
    except FileNotFoundError:
        return False


def _list_backups() -> list[_Bak]:
    """数据目录里全部留底，旧的在前，编号就是这个顺序。
    编号只对刚列出的这一次有效：轮替留底被覆盖后时间变新、会排到后面；同一秒写下的按文件名排；删掉一份，后面的往前挪。"""
    try:
        names = os.listdir(data_dir())
    except FileNotFoundError:
        return []
    out = [_read_backup(n) for n in names if n.startswith(BACKUP_PREFIX)]
    out.sort(key=lambda b: (b.when or _EPOCH, b.name))
    return out


def _same_bytes(a, b) -> bool:
    """两组文件逐个字节相同（写法可以不同：字符串或 {"b64": …}）。"""
    return (isinstance(a, dict) and isinstance(b, dict) and a.keys() == b.keys()
            and all(_raw_bytes(a[k]) is not None and _raw_bytes(a[k]) == _raw_bytes(b[k]) for k in a))


def _within(part, whole) -> bool:
    """part 里的每个文件，whole 里都有逐字节相同的一份。"""
    return (isinstance(part, dict) and isinstance(whole, dict)
            and all(k in whole and _raw_bytes(part[k]) is not None and _raw_bytes(part[k]) == _raw_bytes(whole[k])
                    for k in part))


def _backup_vs_pool(b: _Bak, pool: dict | None) -> tuple[str, str, str | None]:
    """这份留底和账号池的关系：(代号, 给人看的话, 邮箱)。
    same = 登录文件两边逐字节相同，留底带的 other_files 池里那条记录也都有相同的一份。"""
    if b.problem:
        return "bad", f"读不出：{b.problem}", None
    if b.files is None:
        return "other", "存的不是一份登录", None
    state, email = ident(b.files)
    if state != "ok":
        return "other", {"none": "只有附属文件，没有主登录", "mixed": "两次登录混在一起"}.get(state, "认不出是哪个号"), None
    if pool is None:
        return "unknown", "账号池读不出，没法比", email
    i = find_index(pool, email)
    if i < 0:
        return "absent", "池里没有这个号", email
    acc = pool["accounts"][i]
    if not record_ok(acc):
        return "unknown", f"池里 #{i + 1} 的记录有问题，没法比", email
    if _same_bytes(acc["files"], b.files) and _within(b.extra or {}, acc.get("other_files") or {}):
        return "same", f"和池里 #{i + 1} 一字不差", email
    if same_login(acc["files"], b.files):
        return "samelogin", f"和池里 #{i + 1} 是同一次登录，文件有差异", email
    return "different", f"池里 #{i + 1} 是另一次登录", email


def _hide(s: str, secrets: tuple) -> str:
    """把 secrets 里的令牌值从一段字里遮掉。"""
    for secret in secrets:
        s = s.replace(secret, "[已隐藏]")
    return s


def _shown_why(b: _Bak) -> str:
    """表里「为什么留的」一栏。长得不正常的原因不显示原文：截断处可能正好切在一个令牌值中间，遮不干净。"""
    if len(b.why) > MAX_SHOWN:
        return "（原因长得不正常，不显示）"
    return _plain(b.why or "（没写）", 60, b.secrets)


def _shown_email(b: _Bak, email: str | None) -> str:
    if not email:
        return "—"
    if len(email) > MAX_EMAIL or _w(email) > MAX_EMAIL:
        return "（邮箱长得不正常，不显示）"
    return _plain(email, None, b.secrets, redact=False)


def _plain(s: str, limit: int | None = None, hide: tuple = (), *, redact: bool = True) -> str:
    """给终端看的一小段字：hide 里的令牌值遮掉，不可见字符换成 ?，给了 limit 就按显示宽度截断。
    redact 为真时把令牌样的串也遮掉；邮箱不这么做（正常邮箱里可能碰巧有 ya29. 这样的片段）。"""
    s = "".join(ch if ch.isprintable() else "?" for ch in _hide(s, hide)[:MAX_SHOWN])
    if redact:
        s = _redact(s)
    if limit is None or _w(s) <= limit:
        return s
    out = ""
    for ch in s:
        if _w(out + ch) > limit - 1:
            break
        out += ch
    return out + "…"


def _print_backups(numbered: list, pool: dict | None) -> None:
    rows = [("#", "时间（北京时间）", "账号", "和池里比", "为什么留的", "文件")]
    for n, b in numbered:
        _code, text, email = _backup_vs_pool(b, pool)
        when = _bj(b.when, "%Y-%m-%d %H:%M", label="") if b.when else "—"
        why = _shown_why(b) + ("〔轮替〕" if b.rotating else "")
        rows.append((str(n), when, _shown_email(b, email), _plain(text, 80), why, _plain(b.name, None, b.secrets)))
    widths = [max(_w(r[c]) for r in rows) for c in range(5)]
    for r in rows:
        print("  ".join(_pad(r[c], widths[c]) for c in range(5)) + "  " + r[5])


def _pool_or_note() -> tuple[dict | None, str | None]:
    """只为对照用的账号池：读不出不该拦住列出和删除，返回 (None, 原因)。
    不用 load_pool：它是阻塞式打开，账号池要是被换成管道之类的东西，会一直等下去。"""
    p = pool_path()
    try:
        fd = os.open(p, os.O_RDONLY | os.O_NONBLOCK)
    except FileNotFoundError:
        try:
            os.lstat(p)  # 悬空链接不是「还没有账号池」
        except FileNotFoundError:
            return {"version": POOL_VERSION, "accounts": []}, None
        except OSError as e:
            return None, e.strerror or str(e)
        return None, f"打不开账号池文件 {p}"
    except OSError as e:
        return None, e.strerror or str(e)
    try:
        try:
            if not stat.S_ISREG(os.fstat(fd).st_mode):
                return None, f"账号池文件 {p} 不是普通文件"
            chunks = []
            while chunk := os.read(fd, 1 << 20):
                chunks.append(chunk)
        finally:
            os.close(fd)
        return _validate_pool(json.loads(b"".join(chunks).decode("utf-8")), p), None
    except SwapError:
        # 校验的报错里带那条记录的邮箱原文；这里只为对照，给一句不带账号的原因就够了
        return None, f"账号池文件 {p} 里有不合格的记录，`agyswap status` 看详情"
    except (ValueError, RecursionError):
        return None, f"账号池文件 {p} 坏了"
    except OSError as e:
        return None, e.strerror or str(e)


def _pool_login_key(pool: dict | None, email: str | None):
    """池里这个邮箱现在存的是哪一次登录；没有这个号是 None。等人确认的前后各取一次，用来发现池里换了。"""
    i = find_index(pool, email) if pool is not None else -1
    return login_key(pool["accounts"][i]["files"]) if i >= 0 else None


def _relation(b: _Bak, pool: dict | None) -> str:
    """留底和池的关系粗分几类。等人确认的前后各算一次：类别变了就不删
    （比如池里那一份刚被别的命令删掉，这份留底成了仅有的一份）。同一次登录里文件刷新不算变。"""
    code = _backup_vs_pool(b, pool)[0]
    return "held" if code in ("same", "samelogin") else code


def _backup_number(target: str) -> int | None:
    """目标写的是不是编号。位数多得不正常的也算编号（当然不会有这一份），不拿去转整数。"""
    t = target.strip()
    if not (t.isascii() and t.isdigit()):
        return None
    return int(t) if len(t) <= 9 else 10 ** 9


def _confirm(question: str, refusal: str) -> None:
    """问一句；只有回 y / yes 才算同意。没输入就结束了、输入读不懂，都当没同意。"""
    try:
        ans = input(question)
    except (EOFError, RuntimeError, UnicodeError):
        ans = ""
    if ans.strip().lower() not in ("y", "yes"):
        raise SwapError(refusal)


def _no_such_backup(name: str) -> SwapError:
    return SwapError(f"没有叫 {_plain(name, 120)} 的留底（`agyswap backups` 看编号和文件名）")


def _backup_name(target: str) -> str:
    """把写成文件名或路径的目标变成数据目录里的一个文件名。只认原样写的名字，不猜：
    不去首尾空白，不退回相近的名字；带目录的，那个目录得真的存在、而且就是数据目录。"""
    where, name = os.path.split(target)
    if where:
        try:
            inside = os.path.samefile(where, data_dir())
        except OSError:
            inside = False
        if not inside:
            raise SwapError(f"这个路径不在数据目录 {data_dir()} 里；这里只处理数据目录里的留底")
    if not name.startswith(BACKUP_PREFIX):
        raise _no_such_backup(name)
    return name


def _resolve_backup(entries: list, target: str) -> tuple[int, _Bak]:
    """编号，或文件名（可以带数据目录的路径）。返回 (编号, 留底)。"""
    n = _backup_number(target)
    if n is not None:
        if not 1 <= n <= len(entries):
            shown = target.strip() if n < 10 ** 9 else target.strip()[:9] + "…"
            raise SwapError(f"没有第 {shown} 份留底（现在共 {len(entries)} 份，`agyswap backups` 看编号）")
        return n, entries[n - 1]
    name = _backup_name(target)
    for n, b in enumerate(entries, 1):
        if b.name == name:
            return n, b
    raise _no_such_backup(name)


def _backups_list() -> int:
    entries = _list_backups()
    if not entries:
        print(f"没有留底（{data_dir()} 里没有 {BACKUP_PREFIX}* 文件）。")
    else:
        pool, note = _pool_or_note()
        _print_backups(list(enumerate(entries, 1)), pool)
        print(f"共 {len(entries)} 份留底，在 {data_dir()}。里面是明文登录凭证。")
        if note:
            print(f"账号池读不出（{_plain(note, 300)}），「和池里比」一栏没法填。")
        print("收回账号池：`agyswap backups restore 编号`（先在副本上验证，能用才收）。")
        print("清理：`agyswap backups rm 编号 …`，或用 --older 天数、--all；删之前会列出来让你确认。")
    with contextlib.suppress(OSError):
        dirs = [n for n in os.listdir(data_dir()) if n.startswith(("login-", "kept-iso-"))]
        if dirs:
            print(f"另有 {len(dirs)} 个留着没删的登录目录（`agyswap status` 会列出；"
                  f"要收回用 `agyswap add --from 目录`）。")
    return 0


def _restorable(b: _Bak, label: str) -> str:
    """这份留底能不能收回：读得出、是一份认得出的登录。能就返回邮箱，不能就说明原因。"""
    if b.problem:
        raise SwapError(f"{label} 读不出（{b.problem}），没法收回")
    if b.files is None:
        raise SwapError(f"{label} 里存的不是一份登录（{_shown_why(b)}），没法收回")
    state, email = ident(b.files)
    if state != "ok":
        raise SwapError(f"{label} " + {"none": "里只有附属文件，没有主登录",
                                       "mixed": "里是两次登录的文件混在一起"}.get(state, "里看不出是哪一个号")
                        + "，没法收回")
    return email


# 一段话里像邮箱的片段。前面是空白（或开头）的，@ 前面可以有中日韩文字（宽字符的邮箱）；
# 紧挨着中文正文的，@ 前面只认非中日韩文字，免得把正文吞进去。@ 后面到空白或中日韩文字为止。
_EMAIL_RUN = re.compile(r"(?:(?<!\S)[^\s@]+|[^\s@\u2e80-\u9fff\uff00-\uffef]+)@[^\s@\u2e80-\u9fff\uff00-\uffef]+")


def _long_emails_out(text: str) -> str:
    """一段话里长得不正常的邮箱（超过 MAX_EMAIL 个字符或显示宽度）换成占位，正常的不动。"""
    def fix(m):
        e = m.group(0)
        return "（邮箱长得不正常，不显示）" if len(e) > MAX_EMAIL or _w(e) > MAX_EMAIL else e
    return _EMAIL_RUN.sub(fix, text)


@contextlib.contextmanager
def _stdout_through(say):
    """这一段里打印到标准输出的话，先过一遍 say 再放出去。
    _import_login 里了结切换的通知是直接 print 的，话里带账号；等这一段结束（或出错）时一并放出。"""
    buf = io.StringIO()
    try:
        with contextlib.redirect_stdout(buf):
            yield
    finally:
        text = buf.getvalue()
        if text:
            sys.stdout.write(say(text))
            sys.stdout.flush()


@contextlib.contextmanager
def _reworded(say):
    """里面抛出的 SwapError，话先过一遍 say 再往外报（遮令牌值、换掉长得不正常的邮箱）。"""
    try:
        yield
    except SwapError as e:
        if e.args and isinstance(e.args[0], str):
            e.args = (say(e.args[0]), *e.args[1:])
        raise


def _backups_restore(args) -> int:
    first = seen = shown = None
    if _backup_number(args.target) is not None:
        # 编号只对刚列出的那一次有效：先把这一份亮出来，问过再动；等确认时不占锁
        n, first = _resolve_backup(_list_backups(), args.target)
        pool, note = _pool_or_note()
        _print_backups([(n, first)], pool)
        email = _restorable(first, _plain(first.name, None, first.secrets))  # 收不了的不用问
        if pool is None:  # 没法记下「确认时池里是什么样」，确认之后也就没法核对：不往下走
            raise SwapError(f"账号池读不出（{_plain(note or '', 300)}），没法核对这份留底和池里的关系，没收回；"
                            f"先用 `agyswap status` 看看账号池")
        if not _stdin_is_tty() and not os.environ.get("AGYSWAP_ALLOW_NO_TTY"):
            raise SwapError("按编号收回要先确认；在脚本里请写完整的文件名")
        _confirm("收回这一份？[y/N] ", "没收回")
        name, seen = first.name, first.token
        shown = (_pool_login_key(pool, email),)  # 包一层：None（池里没有这个号）也是一种看到的结果
    else:
        name = _backup_name(args.target)
    with pool_lock():
        b = _read_backup(name)  # 只重读点名的这一份
        label = _plain(name, None, b.secrets or (first.secrets if first else ()))
        if b.stamp is None and not b.missing:
            raise SwapError(f"{label} {b.problem}，没法核实它，没收回")
        if seen is not None:
            if b.stamp is None or b.token != seen:
                raise SwapError(f"{label} 在等你确认的这会儿变了，没收回；重新运行 `agyswap backups` 看一遍")
        elif b.stamp is None:
            raise _no_such_backup(name)
        email = _restorable(b, label)
        who = _shown_email(b, email)

        def say(text: str) -> str:
            """别处来的话里带邮箱：夹着这份留底自己的令牌值、或者长得不正常的邮箱，换成表里显示的样子。"""
            if who != email:
                text = text.replace(email, who)
            return _long_emails_out(_hide(text, b.secrets))

        with _reworded(say):
            recover_journal(lambda text: print(say(text)))  # 留底核对过了，再了结没做完的切换；了结不了就停在这里
            pool = load_pool()
        if shown is not None and shown[0] != _pool_login_key(pool, email):
            raise SwapError(f"等你确认的这会儿，池里 {who} 的记录变了（换成了另一次登录，或者刚被加进来、被删掉），"
                            f"没收回；重新运行 `agyswap backups` 看一遍")
        i = find_index(pool, email)
        sample = _Import(b.files, pool["accounts"][i] if i >= 0 else None)
    with _reworded(say), _stdout_through(say):
        email, msg = _import_login(sample)
    print(f"{say(msg)}（从留底 {label} 收回，验证只在副本上做；留底文件没动）")
    if b.extra:
        known = isinstance(b.extra, dict) and all(isinstance(k, str) and _raw_bytes(v) is not None
                                                  for k, v in b.extra.items())
        count = f" {len(b.extra)} 个" if known else "（格式认不出）"
        print(f"这份留底里还有旧版本留下、现在不认的文件{count}，没有收进池里。")
    with _reworded(say):
        pool = load_pool()  # 编号按现在的池给（刚才存完到现在，池可能又被别的命令改过）
    i, live = find_index(pool, email), Live(pool)
    if i < 0:
        print(f"（{who} 刚收回就又被别的命令从池里删掉了。）")
        return 0
    acc = pool["accounts"][i]
    if not record_ok(acc) or not same_login(acc["files"], b.files):
        print(f"刚收回的 {who} 登录已被替换或无法核实，请重新查看账号池。")
        return 0
    print(f"它在池里是 #{i + 1}。")
    if live.snap.problems:
        print(say(live.notes()[0]) + "，不能确认 agy 当前用的是哪份登录。")
    elif live.state == "ok" and live.idx == i and live.conflict:
        print(f"agy 现在登录的也是 {who}，但不是刚收回的这一次登录；运行 `agyswap use {i + 1}` 换成刚收回的这份。")
    elif live.managed and live.idx == i:
        if live.snap.files != acc["files"]:
            print("agy 现场与池里是同一次登录，但文件不同，不能确认哪份更新。")
        else:
            print("当前现场与池中记录一致，属于同一次登录。")
    else:
        cur = _shown_email(b, live.email) if live.state == "ok" else "（没登录或认不出）"
        print(f"agy 现在登录的是 {cur}；要换过去运行 `agyswap use {i + 1}`。")
    return 0


def _no_pending_switch() -> None:
    """清理留底只删留底。有没做完的切换时留底可能还用得上，而且这里不该顺手去撤回或了结它：拒绝，什么都不动。"""
    note = pending_journal_note()
    if note is None:
        return
    if note.startswith(JOURNAL_UNKNOWN):
        raise SwapError(note + "这会儿不清理留底。")
    raise SwapError("有一次切换没做完，留底可能还用得上，这会儿不清理；先运行 `agyswap` 把它了结"
                    "（了结不了用 `agyswap recover`），再来清理")


def _backups_rm(args) -> int:
    older = args.older or []
    if len(older) > 1:  # argparse 只留最后一个值：前面写错的天数不能被后面的悄悄盖掉
        raise SwapError("--older 只能写一次")
    days = older[0] if older else None
    if sum((bool(args.targets), days is not None, args.all)) != 1:
        raise SwapError("要删哪些：写编号或文件名，或者在 --older 天数、--all 里选一个（不能混着用）")
    if days is not None and days < 1:
        raise SwapError("--older 后面写天数，至少是 1")
    if args.yes and any(_backup_number(t) is not None for t in args.targets):
        raise SwapError("带 -y 时要写完整的文件名，不能写编号（留底一增减，编号就变）")
    try:
        cutoff = now_utc() - dt.timedelta(days=days) if days is not None else None
    except OverflowError:
        raise SwapError("--older 后面的天数大得不正常") from None
    # 点名的文件名和路径在取锁之前就按原样查好、换成数据目录里的名字：
    # 首次取锁会新建管理目录和链接，不能让它把一条原本不存在的路径变成有效的
    targets = [t if _backup_number(t) is not None else _backup_name(t) for t in args.targets]
    _no_pending_switch()  # 只读地先看一眼：有没做完的切换，哪怕这会儿没有留底可删，也照实拒绝
    if not _any_backup():  # 一份留底都没有：不拿锁，也就不会顺带建数据目录和管理文件
        for t in targets:
            _resolve_backup([], t)  # 点了名的要照实说没有
        print("没有符合条件的留底，什么都没删。")
        return 0
    with pool_lock():
        _no_pending_switch()
        entries = _list_backups()
        pool, note = _pool_or_note()  # 对照用：填「和池里比」一栏、记下每份和池里的关系；读不出也照样能删
        if targets:
            picked = dict(_resolve_backup(entries, t) for t in targets)
        else:
            picked = {n: b for n, b in enumerate(entries, 1)
                      if args.all or (cutoff is not None and b.when is not None and b.when <= cutoff)}
        basis = {n: _relation(b, pool) for n, b in picked.items()}
    if not picked:
        print("没有符合条件的留底，什么都没删。")
        return 0
    _print_backups(sorted(picked.items()), pool)
    if note:
        print(f"账号池读不出（{_plain(note, 300)}），「和池里比」一栏没法填。")
    print("留底里是明文登录凭证；删掉就找不回来了。")
    if not args.yes:  # 等人确认的时候不占着锁，免得卡住自动切换
        if not _stdin_is_tty() and not os.environ.get("AGYSWAP_ALLOW_NO_TTY"):
            raise SwapError("要确认才删；在脚本里用 -y，并且写完整的文件名（或 --older 天数、--all）")
        _confirm(f"删掉这 {len(picked)} 份留底？[y/N] ", "没删")
    removed = []
    try:
        return _remove_backups(picked, basis, removed)
    except BaseException:
        if removed:  # 删到一半出错或被打断：已经删掉的照实说，目录尽量落盘
            with contextlib.suppress(OSError):
                _fsync_dir(data_dir())
            print(f"agyswap：没有正常结束；已经删掉 {len(removed)} 份留底：{'、'.join(removed)}",
                  file=sys.stderr)
        raise


def _remove_backups(picked: dict, basis: dict, removed: list) -> int:
    kept = 0
    with pool_lock():
        _no_pending_switch()
        pool, _note = _pool_or_note()
        for n, b in sorted(picked.items()):
            name = _plain(b.name, None, b.secrets)
            now = _read_backup(b.name)
            unread = now if now.stamp is None and not now.missing else b if b.stamp is None and not b.missing else None
            if unread is not None:  # 文件在，只是（当时或现在）读不到它的信息：不是「变了」
                print(f"agyswap：没删 {name}：{unread.problem}，没法核实它", file=sys.stderr)
                kept += 1
                continue
            if now.stamp is None or now.token != b.token:
                print(f"agyswap：没删 {name}：它在这会儿变了，或者已经不在了", file=sys.stderr)
                kept += 1
                continue
            if _relation(now, pool) != basis[n]:
                print(f"agyswap：没删 {name}：池里的记录在这会儿变了，它和池里的关系跟刚才列出的不一样；"
                      f"重新运行 `agyswap backups` 看一遍", file=sys.stderr)
                kept += 1
                continue
            with _defer_interrupts():  # 删掉和记下「已删」之间不能被打断，否则汇报会漏掉这一份
                try:
                    os.unlink(os.path.join(data_dir(), b.name))
                except OSError as e:
                    print(f"agyswap：没删成 {name}（{e.strerror or e}）", file=sys.stderr)
                    kept += 1
                    continue
                removed.append(name)
        if removed:
            _fsync_dir(data_dir())
    done = f"已删掉 {len(removed)} 份留底" + (f"：{'、'.join(removed)}" if removed else "")
    print(done + (f"；有 {kept} 份没删（原因见上）" if kept else ""))
    if kept and removed:  # 只删成了一部分：只看标准错误的人也要知道哪几份已经没了
        print(f"agyswap：{done}；另有 {kept} 份没删", file=sys.stderr)
    return 1 if kept else 0


def cmd_backups(args) -> int:
    action = getattr(args, "action", None) or "list"
    if action == "restore":
        return _backups_restore(args)
    if action == "rm":
        return _backups_rm(args)
    return _backups_list()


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
    s.add_argument("--cached", action="store_true", help="只看，不查也不改任何东西")
    s.add_argument("-r", "--refresh", action="store_true", help="把别的号的额度也重新查一遍（不切号，每个号约 6 秒）")
    s.add_argument("--json", action="store_true", help="输出 JSON（不含令牌）")
    s.set_defaults(func=cmd_list)

    s = sub.add_parser("save", help="把 agy 当前登录的号存进账号池（会先查一次额度确认它能用）")
    s.set_defaults(func=cmd_save)

    s = sub.add_parser("add", aliases=["login"], help="隔离登录一个新号加进池里（不影响当前号）")
    s.add_argument("--from", dest="from_dir", metavar="目录", help="不登录，从一个已经登录过的 HOME 目录导入")
    s.set_defaults(func=cmd_add)

    s = sub.add_parser("use", aliases=["switch"], help="切到池里的某个号：编号 / 邮箱片段 / next")
    s.add_argument("target")
    s.set_defaults(func=cmd_use)

    s = sub.add_parser("rm", aliases=["remove"], help="从池里删掉一个号（不动 agy 当前登录）")
    s.add_argument("target")
    s.add_argument("-y", "--yes", action="store_true", help="不问直接删（要写编号或完整邮箱）")
    s.set_defaults(func=cmd_rm)

    s = sub.add_parser("status", help="看 agy 现在登录的是谁、自动切换服务在不在跑")
    s.set_defaults(func=cmd_status)

    s = sub.add_parser("backups", aliases=["backup"],
                       help="看、收回、清理另存下来的登录（留底）：agyswap backups [restore 目标 | rm 目标…]")
    s.set_defaults(func=cmd_backups)
    acts = s.add_subparsers(dest="action")
    acts.add_parser("list", help="列出留底（默认）")
    # 收回和清理不接受长选项的缩写：--al、--ye 这种写法不能悄悄生效
    a = acts.add_parser("restore", allow_abbrev=False, help="把一份留底验证后收回账号池（验证只在副本上做）")
    a.add_argument("target", metavar="目标", help="编号、文件名，或数据目录下的完整路径；写编号会先列出这一份、问一句")
    a = acts.add_parser("rm", allow_abbrev=False, help="删掉留底：写编号或文件名，或者用 --older 天数 / --all")
    a.add_argument("targets", nargs="*", metavar="目标", help="编号或文件名，可以写多个")
    a.add_argument("--older", type=int, action="append", metavar="天数", help="删掉留了这么多天及以上的（只能写一次）")
    a.add_argument("--all", action="store_true", help="全部留底")
    a.add_argument("-y", "--yes", action="store_true", help="不问直接删（这时不能写编号，要写完整文件名）")

    s = sub.add_parser("config", help="看或改自动切换的设置：agyswap config [项 [值]]")
    s.add_argument("key", nargs="?")
    s.add_argument("value", nargs="?")
    s.set_defaults(func=cmd_config)

    s = sub.add_parser("recover", help="看、并人工了结一次没做完的切换")
    g = s.add_mutually_exclusive_group()
    g.add_argument("--restore", action="store_true", help="把登录恢复成切换前的样子（现在的登录先另存）")
    g.add_argument("--discard", action="store_true", help="登录保持现在这样，只把记录了结（记录内容另存）")
    s.set_defaults(func=cmd_recover)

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
    notice = _switch_notice.set(None)
    try:
        with _command_paths():
            check_env()
            try:
                try:
                    return args.func(args)
                except Rejected as e:  # 手动拒绝：错误输出也在入口补报保护之内
                    rejection = f"agyswap：{e}"
                with _defer_interrupts():
                    print(rejection, file=sys.stderr)
                    _switch_notice.set(None)
                    return 1
            except (KeyboardInterrupt, SystemExit):
                report = _switch_notice.get()
                if isinstance(report, str):
                    print(report, flush=True)
                elif report is not None:
                    print(report(), file=sys.stderr)
                raise
    except SwapError as e:
        print(f"agyswap：{e}", file=sys.stderr)
        return 1
    except KeyboardInterrupt:
        print("\nagyswap：已中断", file=sys.stderr)
        return 130
    except OSError as e:
        print(f"agyswap：读写文件时出错（{e.strerror or e}）。这一步可能只做了一半，"
              f"运行 `agyswap status` 看现在的状态。", file=sys.stderr)
        return 1
    except Exception as e:  # noqa: BLE001 —— 没料到的错也说人话、给非 0 退出码；要看调用栈设 AGYSWAP_DEBUG=1
        if os.environ.get("AGYSWAP_DEBUG"):
            raise
        print(f"agyswap：意外错误（{type(e).__name__}：{e}）。这一步可能只做了一半，"
              f"运行 `agyswap status` 看现在的状态。", file=sys.stderr)
        return 1
    finally:
        _switch_notice.reset(notice)


if __name__ == "__main__":
    sys.exit(main())
