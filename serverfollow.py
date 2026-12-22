#!/usr/bin/env python3
"""agy 共享后台服务的跟班：agyswap 换号以后重启后台服务，让开着的交互界面改用新号。

背景：agy 把登录读进内存就不再看登录文件，所以换号以后，已经开着的界面还在用旧号。
agy 自带一个「共享后台服务」（agy server）：界面用 `agy --server` 挂在它上面，
服务重启以后界面会自己重连、接着原来的对话——登录是在服务进程里的，重启服务就等于换号。

这个脚本不改 agyswap、不碰登录文件，只做三件事：
  record      后台服务启动前，记下「这一次启动」时 agyswap 认定的当前账号（记不清就不留记录）。
  wait-ready  后台服务启动后，等它能接界面了再返回，并核对刚才记的账号还作数。
  watch       常驻：当前账号和「这一次启动时的账号」不一样了，就重启服务；没有界面挂着就把服务停掉。

只通过公开命令看状态：`agyswap list --cached --json`（纯只读）、`agy server status`、
`systemctl --user show / try-restart / stop`。看不清、或者有一次换号还没做完，就不动。
"""
import fcntl
import json
import os
import re
import subprocess
import sys
import time
from datetime import datetime, timedelta, timezone
from pathlib import Path

HOME = Path.home()
AGY = os.environ.get("AGY_FOLLOW_AGY") or str(HOME / ".local/bin/agy")
# 默认用和本文件放在一起的 agyswap.py；想换成别的入口就设这个环境变量（一个可执行文件的路径）
AGYSWAP = ([os.environ["AGY_FOLLOW_AGYSWAP"]] if os.environ.get("AGY_FOLLOW_AGYSWAP")
           else [sys.executable, str(Path(__file__).resolve().parent / "agyswap.py")])
SYSTEMCTL = os.environ.get("AGY_FOLLOW_SYSTEMCTL") or "systemctl"
UNIT = os.environ.get("AGY_FOLLOW_UNIT") or "agy-server.service"
PROC = os.environ.get("AGY_FOLLOW_PROC") or "/proc"
# agyswap 在「有一次换号没做完」「没法确认有没有没做完的」时给的提示，开头是这两句（tests 里拿真的 agyswap 核对过）
PENDING_MARKS = ("有一次切换没做完", "没法确认有没有没做完的切换")


def _num(name, default, low):
    """读一个秒数设置；没设、不是数、比下限小，都用默认值。"""
    try:
        v = float(os.environ.get(name, ""))
    except ValueError:
        return float(default)
    return v if v == v and low <= v < float("inf") else float(default)


POLL = _num("AGY_FOLLOW_POLL", 5, 1)                 # 多久看一次
SETTLE = _num("AGY_FOLLOW_SETTLE", 10, 0)            # 新账号要连续看到这么久才动
MAX_WAIT = _num("AGY_FOLLOW_MAX_WAIT", 120, 0)       # 从看到新账号起，最多等正在跑的回合多久
IDLE_STOP = _num("AGY_FOLLOW_IDLE_STOP", 600, 0)     # 没有界面挂着多久就把服务停掉；0 = 不自动停
MIN_GAP = _num("AGY_FOLLOW_MIN_GAP", 30, 0)          # 两次重启至少隔多久（连续不顺会翻倍，最多 32 倍）
READY_WAIT = _num("AGY_FOLLOW_READY_WAIT", 20, 1)    # 启动后最多等服务就绪多久
RECORD_WAIT = _num("AGY_FOLLOW_RECORD_WAIT", 20, 0)  # 启动前碰上换号没做完，最多等它多久；到点这次就不启动


def _now():
    return time.monotonic()


def _sleep(seconds):
    time.sleep(seconds)


def log(msg):
    now = datetime.now(timezone(timedelta(hours=8)))
    print(f"[{now:%m-%d %H:%M:%S} 北京时间] {msg}", flush=True)


def _runtime_dir():
    return Path(os.environ.get("XDG_RUNTIME_DIR") or f"/run/user/{os.getuid()}")


def state_file():
    return Path(os.environ.get("AGY_FOLLOW_STATE") or _runtime_dir() / "agy-server.account")


def lock_file():
    """界面挂着的时候一直拿着这把锁（共享）；跟班要停服务前先独占它。和 shell/agy.bash 里是同一个路径。"""
    return Path(os.environ.get("AGY_FOLLOW_LOCK") or _runtime_dir() / "agy-server.attach.lock")


def run(cmd, timeout):
    """跑一条命令，返回 (退出码, 标准输出)；起不来、超时、任何意外都返回 (None, '')。"""
    try:
        r = subprocess.run(cmd, stdin=subprocess.DEVNULL, stdout=subprocess.PIPE, stderr=subprocess.DEVNULL,
                           encoding="utf-8", errors="replace", timeout=timeout)
    except Exception:
        return None, ""
    return r.returncode, r.stdout or ""


def sample(timeout=30):
    """问 agyswap 当前是哪个号。返回 (小写邮箱或 None, 原因)：
    ok = 看清了；pending = 有一次换号没做完（或没法确认）；unknown = 没登录、现场混着、有冲突；error = 问不到。"""
    rc, out = run(AGYSWAP + ["list", "--cached", "--json"], timeout)
    if rc != 0:
        return None, "error"
    try:
        d = json.loads(out)
    except (ValueError, RecursionError):
        return None, "error"
    if not isinstance(d, dict) or not isinstance(d.get("warnings"), list):
        return None, "error"
    if any(not isinstance(w, str) or w.startswith(PENDING_MARKS) for w in d["warnings"]):
        return None, "pending"
    a = d.get("active")
    if d.get("state") != "ok" or d.get("conflict") is not False or not isinstance(a, str):
        return None, "unknown"
    if "@" not in a or a.strip() != a or "\n" in a:
        return None, "unknown"
    return a.lower(), "ok"


def unit_state():
    """(ActiveState, InvocationID)；问不到返回 None。InvocationID 每次启动都不一样，用来认「这一次启动」。"""
    rc, out = run([SYSTEMCTL, "--user", "show", UNIT, "-p", "ActiveState", "-p", "InvocationID"], 15)
    if rc != 0:
        return None
    d = dict(line.split("=", 1) for line in out.splitlines() if "=" in line)
    if not d.get("ActiveState"):
        return None
    return d["ActiveState"], d.get("InvocationID", "")


def server_status(timeout=30):
    """(是否就绪, 正在跑的回合数或 None, 进程号或 None)。就绪 = 在运行，而且没说认证有问题。"""
    rc, out = run([AGY, "server", "status"], timeout)
    if rc != 0:
        return False, None, None
    running = re.search(r"^Status:\s*running\s*$", out, re.M) is not None
    auth = re.search(r"^Auth:\s*(.*?)\s*$", out, re.M)
    turns = re.search(r"^Active turns:\s*(\d+)\s*$", out, re.M)
    pid = re.search(r"^PID:\s*(\d+)\s*$", out, re.M)
    ready = running and (auth is None or auth.group(1) == "ok")
    return ready, (int(turns.group(1)) if running and turns else None), (int(pid.group(1)) if pid else None)


def clients():
    """自己名下、命令行里带 --server 的 agy 进程有几个（挂在后台服务上的界面）；排除不了就返回 None。"""
    try:
        names = os.listdir(PROC)
    except OSError:
        return None
    me = os.getuid()
    n = 0
    for name in names:
        if not name.isdigit():
            continue
        base = os.path.join(PROC, name)
        try:
            if os.stat(base).st_uid != me:
                continue
            argv = Path(base, "cmdline").read_bytes().split(b"\0")
        except OSError:
            continue  # 进程刚好退出
        if b"--server" not in argv:
            continue
        if os.path.basename(argv[0]) == b"agy":
            n += 1
            continue
        try:
            exe = os.readlink(os.path.join(base, "exe"))
        except FileNotFoundError:
            continue  # 进程刚好退出
        except OSError:
            return None  # 带 --server、又看不了是什么程序：不能当它不是界面
        # agy 升级时会把旧程序改名成 agy.<数字>.old，或者显示成「agy (deleted)」；都算
        if os.path.basename(exe).startswith("agy"):
            n += 1
    return n


def lock_idle():
    """打开锁文件并尝试独占：拿到了返回文件描述符（说明没有界面拿着共享锁），拿不到或出错返回 None。"""
    try:
        fd = os.open(lock_file(), os.O_RDWR | os.O_CREAT, 0o600)
    except OSError:
        return None
    try:
        fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
    except OSError:
        os.close(fd)
        return None
    return fd


def read_record(invocation):
    """这一次启动（invocation）记下的账号；没有、对不上这次启动、内容不像样，都返回 None。"""
    try:
        d = json.loads(state_file().read_text(encoding="utf-8"))
    except (OSError, ValueError, RecursionError):
        return None
    if not isinstance(d, dict) or not invocation or d.get("invocation") != invocation:
        return None
    e = d.get("email")
    return e if isinstance(e, str) and "@" in e and "\n" not in e and e.strip() == e else None


def write_record(invocation, email):
    path = state_file()
    tmp = path.with_name(f".{path.name}.{os.getpid()}.tmp")
    try:
        fd = os.open(tmp, os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o600)
        with os.fdopen(fd, "w", encoding="utf-8") as f:
            json.dump({"invocation": invocation, "email": email}, f)
        os.replace(tmp, path)
        return True
    except OSError:
        try:
            os.unlink(tmp)
        except OSError:
            pass
        return False


def clear_record():
    try:
        state_file().unlink()
    except OSError:
        pass


class Follower:
    def __init__(self, clock=None):
        self.clock = clock or _now
        self.cand = None         # 看到的新账号（和这次启动记的不一样）
        self.cand_since = None   # 从什么时候起连续看到它
        self.last_try = None     # 上次请求重启的时刻
        self.trouble = 0         # 连续几次重启不顺（没起来，或起来了但没记上账号）：用来拉长重试间隔
        self.idle_since = None   # 从什么时候起确定没有界面挂着
        self.assumed = None      # (invocation, 邮箱)：记录文件写不上时，在内存里记这次启动的账号
        self.err_streak = 0      # 连续几次问不到 agyswap

    def _forget(self):
        self.cand = self.cand_since = None

    def _recorded(self, invocation):
        rec = read_record(invocation)
        if rec is None and self.assumed and invocation and self.assumed[0] == invocation:
            rec = self.assumed[1]
        return rec

    def _gap(self):
        return MIN_GAP * 2 ** min(self.trouble, 5)

    def _idle_step(self):
        """没有界面挂着满 IDLE_STOP 秒就停掉服务。返回 'stopped' / 'stop-failed' / None（没到要停的时候）。"""
        if IDLE_STOP <= 0 or clients() != 0:
            self.idle_since = None
            return None
        fd = lock_idle()
        if fd is None:
            self.idle_since = None   # 有界面拿着锁（可能正在挂上来）
            return None
        try:
            t = self.clock()
            if self.idle_since is None:
                self.idle_since = t
            if t - self.idle_since < IDLE_STOP:
                return None
            # 独占着锁再数一遍：这时新界面挂不进来，数出来没有才停
            if clients() != 0:
                self.idle_since = None
                return None
            rc, _ = run([SYSTEMCTL, "--user", "stop", UNIT], 90)
            self.idle_since = None
            self._forget()
            log("没有界面挂着了，后台服务已停掉，下次开界面时再起" if rc == 0
                else "没有界面挂着了，想停掉后台服务但没停成")
            return "stopped" if rc == 0 else "stop-failed"
        finally:
            os.close(fd)

    def step(self):
        """看一眼、该动就动一次；返回这一轮做了什么（给日志和测试用）。"""
        u = unit_state()
        if u is None:
            return "no-unit-state"
        state, inv = u
        if state in ("inactive", "failed"):   # 没在跑，也没有排着队的自动重试：没什么可管的
            self.idle_since = None
            self._forget()
            return state
        # 在跑，或者起不来、systemd 正一遍遍重试（activating）：没人挂着满 IDLE_STOP 秒都要停掉，
        # 不然没人用的时候它会一直重试下去
        r = self._idle_step()
        if r:
            return r
        if state != "active":
            self._forget()
            return state   # 正在起 / 正在停：换号的事等它稳定了再说

        cur, why = sample()
        if cur is None:
            self._forget()   # 看不清：之前等了多久都不算，看清以后重新等
            self.err_streak = self.err_streak + 1 if why == "error" else 0
            if self.err_streak == 12:
                log(f"连续问不到 agyswap（{' '.join(AGYSWAP)} list --cached --json），换号后没法跟着重启后台服务")
            return why if why == "pending" else "unknown"
        self.err_streak = 0

        rec = self._recorded(inv)
        if rec == cur:
            self._forget()
            self.trouble = 0
            return "same"

        t = self.clock()
        if self.cand != cur:
            self.cand, self.cand_since = cur, t
            log(f"账号换了（这次启动时是 {rec or '没记录'}，现在是 {cur}），"
                f"等界面里正在跑的回合结束就重启后台服务，最多等 {MAX_WAIT:.0f} 秒")
        if t - self.cand_since < SETTLE:
            return "settling"
        if self.last_try is not None and t - self.last_try < self._gap():
            return "cooldown"

        _, turns, _ = server_status()
        if turns != 0 and self.clock() - self.cand_since < MAX_WAIT:
            return "waiting"   # 有回合在跑，或者问不出来：等到期限

        if sample()[0] != cur:   # 动手前再看一眼：又变了、或者又有换号在做，就下一轮重新来
            self._forget()
            return "changed-again"

        self.last_try = self.clock()
        rc, _ = run([SYSTEMCTL, "--user", "try-restart", UNIT], 180)
        after = unit_state()
        if rc != 0 or after is None or after[0] != "active":
            self.trouble += 1
            log(f"重启后台服务没成功，{self._gap():.0f} 秒后再试")
            return "restart-failed"
        self._forget()
        new_inv = after[1]
        now_rec = read_record(new_inv)
        cut = "" if turns == 0 else "（没等到回合结束，界面里那一轮可能被打断，接着发一句「继续」就行）"
        if now_rec is not None:
            self.trouble = 0
            log(f"后台服务已重启，开着的界面会自动重连并改用 {now_rec}{cut}")
            return "restarted"
        # 这次启动没留下记录。只有重启前后看到的都是同一个号，才能断定服务读到的就是它（多半是记录文件
        # 写不进去），在内存里记一笔；前后对不上或看不清，就不记，拉长间隔后按「没记录」重新来一遍
        self.trouble += 1
        same = sample()[0] == cur
        self.assumed = (new_inv, cur) if same else None
        log(f"后台服务已重启{cut}，但这次启动没记上账号"
            + (f"；重启前后都是 {cur}，先记在内存里（记录文件 {state_file()}）" if same
               else f"，重启前后看到的账号对不上或看不清，{self._gap():.0f} 秒后重新确认"))
        return "restarted-unrecorded"


def cmd_record():
    """服务启动前（ExecStartPre）：记下这次启动时的账号；记不清就不留记录，但不拦着启动（跟班下一轮补救）。
    只有一种情况不让启动：有一次换号没做完。服务一启动就会刷新登录文件，会搅乱还在进行的核对或撤回，
    所以看到过「没做完」，就要等到明确做完；到点还没完，返回 75，这次不启动，由 systemd 过一会儿再试。"""
    inv = os.environ.get("INVOCATION_ID") or ""
    deadline = _now() + RECORD_WAIT
    seen_pending = False
    while True:
        # 已经在等了：每次查询、每次休眠都不超过剩下的时间，免得一次卡住的查询把期限拖过去
        left = deadline - _now()
        cur, why = sample(max(1.0, min(30.0, left)) if seen_pending else 30)
        seen_pending = seen_pending or why == "pending"
        if not (why == "pending" or (seen_pending and why == "error")):
            break   # 明确不是「没做完」了（哪怕刚好过点才问到）：放行
        left = deadline - _now()
        if left <= 0:
            clear_record()
            print("有一次换号还没做完，这次先不启动后台服务", file=sys.stderr)
            return 75
        _sleep(min(1.0, left))
    if cur is None or not inv or not write_record(inv, cur):
        clear_record()
    return 0


def cmd_wait_ready():
    """服务启动后（ExecStartPost）：等它就绪；再核对一遍账号，和启动前记的对不上就把记录作废。"""
    deadline = _now() + READY_WAIT
    want = os.environ.get("MAINPID") or ""
    while True:
        left = deadline - _now()
        if left <= 0:
            return 1
        ready, _, pid = server_status(max(1.0, min(30.0, left)))
        if ready and (not want.isdigit() or pid is None or pid == int(want)):
            break
        _sleep(min(0.5, max(0.0, deadline - _now())))
    inv = os.environ.get("INVOCATION_ID") or ""
    rec = read_record(inv)
    if rec is not None and sample()[0] != rec:
        clear_record()   # 启动前后账号不一样（正好撞上换号）：说不清服务读到的是哪个，交给跟班重启一次
    return 0


def cmd_watch():
    f = Follower()
    log(f"跟班启动：每 {POLL:.0f} 秒看一次，新账号连续看到 {SETTLE:.0f} 秒后动手，最多等正在跑的回合 {MAX_WAIT:.0f} 秒，"
        + (f"没有界面挂着 {IDLE_STOP:.0f} 秒就停掉后台服务" if IDLE_STOP > 0 else "不自动停后台服务"))
    if sample()[1] == "error":
        log(f"注意：现在问不到 agyswap（{' '.join(AGYSWAP)} list --cached --json）")
    while True:
        try:
            f.step()
        except Exception as e:  # 一轮出错不该让跟班退出
            log(f"这一轮出错了：{e!r}")
        _sleep(POLL)


def main(argv):
    cmds = {"record": cmd_record, "wait-ready": cmd_wait_ready, "watch": cmd_watch}
    if len(argv) != 2 or argv[1] not in cmds:
        print("用法：serverfollow.py record | wait-ready | watch", file=sys.stderr)
        return 2
    return cmds[argv[1]]()


if __name__ == "__main__":
    try:
        sys.exit(main(sys.argv))
    except KeyboardInterrupt:
        sys.exit(130)
