#!/usr/bin/env python3
"""测试用的假 agy：只模拟 agyswap 会调用的几个子命令。

登录文件和真 agy 一样放在 $HOME/.gemini/antigravity-cli/ 下：
- 老登录：antigravity-oauth-token
- 新版登录：antigravity-oauth-token-unified（另有一个空的 -unified-session）
两种文件并存时认哪个、各种错误的确切文字，都是假设，真 agy 没核实过 —— 除了下面 real_auth_wording 用的那几句：
它们是北京时间 2026-12-19 在真 agy 1.5.31 上（临时 HOME + 伪造的失效登录）实际跑出来的原文，退出码都是 1、标准输出为空、
文字在标准错误里；而且真 agy 在这两条命令下不删、不改任何登录文件。

基本约定（未设置 FAKE_AGY_BEHAVIOR、为空或文件不存在时的默认行为）：
- 两种登录文件并存时默认认新版（antigravity-oauth-token-unified）。
- access_token 以 "BAD" 开头：login --status 说没登录，usage 回认证错误。
- access_token 以 "REVOKED" 开头：login --status 说已登录，但 usage 的标准输出只有
  {"status":"ERROR"}，真正的原因 invalid_grant 在标准错误里。
- access_token 以 "NET" 开头：login --status 正常，usage 模拟网络错误。
- usage 成功时把 access_token 后面加 "+r"、过期时间往后推，写回文件，模拟 agy 刷新令牌。
- 额度：环境变量 FAKE_AGY_QUOTA 指向一个 JSON {邮箱: {额度id: 剩余比例}}；没写的按默认值；
  值写 null 表示这个额度有、但没给数字；"_reset" 可以指定恢复时间。
- 调用记录：环境变量 FAKE_AGY_LOG 指向一个 JSONL 文件，每次调用先追加一条 {"home", "args"}。
- login --no-browser 从标准输入读一行当作要登录的邮箱：
  空行 = 取消；以 "u" 开头 = 写成新版登录；"ghost@x.com" = 说登录好了但什么都不写。
  每次登录的刷新令牌都不一样（和真的一样：重新登录会拿到新的刷新令牌）。

可选行为配置：环境变量 FAKE_AGY_BEHAVIOR 指向一个 JSON 文件（未设置、为空或文件不存在时
与默认行为完全一致）。JSON 支持以下键（全部可选）：
- real_auth_wording: 默认 false；true 时「没登录 / 登录失效」按真 agy 的原文说（都在标准错误里、退出码 1、标准输出为空）：
  login --status：没有登录文件 → "Error: not signed in; run 'agy login' to sign in"；
                  access_token 以 BAD 开头 → "Error: not signed in (saved credentials are expired or revoked); run 'agy login' to sign in"；
                  以 REVOKED 开头的照旧说已登录（真 agy 在访问令牌没过期时不会去验证刷新令牌，这一条是假设）。
  usage --json：没有登录文件或以 BAD 开头 → "Error: Please sign in to view account usage. Launch the CLI without arguments to sign in."；
                以 REVOKED 开头 → 'Error: Eligibility check failed: Post "https://daily-cloudcode-pa.googleapis.com/v1internal:loadCodeAssist": oauth2: "invalid_grant" "Bad Request"'。
- prefer: "unified"（默认）或 "legacy"，两种令牌文件并存时认哪个。
- refresh_on_usage: 默认 true；false 时 usage 成功也不改写令牌文件。
- write_scope_on_usage: 字符串；usage 成功时把
  $HOME/.config/antigravity/credential-user-scope 写成这个内容（自动创建父目录）。
- migrate_on_usage: 默认 false；true 时若 usage 成功且登录在老文件
  （antigravity-oauth-token）里，就搬到新版文件（antigravity-oauth-token-unified，
  内容里加 "unified": true，refresh_token 不变）并删掉老文件。与 refresh_on_usage: false
  组合时，不改 access_token/expiry，仍完成迁移并删老文件。
- omit_buckets: 字符串数组；usage 回复里整个去掉这些 id 的额度项。
- omit_groups: 默认 false；true 时 usage 回复的 groups 为空数组 []。
- raw_fractions: 对象 {额度id: 字符串}；把该额度的 remaining_fraction 按原样（不带引号）
  写进 JSON，用于 NaN、Infinity、-1、2 等异常数字；即使 quota 表里为 null 也会输出该字段。
- usage_exit_code: 整数；usage 输出照常，但进程用这个退出码退出。
- usage_stdout / usage_stderr: 字符串；只要设了其中任意一个（非 null），就原样输出（不额外
  加换行）、不做别的（不刷新、不写 scope、不迁移、不输出默认 JSON），退出码取
  usage_exit_code，没设则为 1。
- status_stdout / status_stderr / status_exit_code: 同上，针对 login --status。
- sleep_before: 数字（秒）；任何子命令开始前先 time.sleep 这么久（在写 FAKE_AGY_LOG 后、
  执行子命令前，支持 per_email 覆盖）。
- server_status: 针对 `server status`（共享后台服务的状态）。不设 = 服务没起（输出 "Status: inactive"，退出码 0）。
  整数 N = 服务在跑、N 个回合正在进行；"inactive" = 没起；也可以是数组，第 k 次调用用第 k 项、用完重复最后一项，
  数组的项可以是整数、"inactive"，或对象 {"stdout","stderr","exit_code","sleep"}（原样输出）。
  次数记在「FAKE_AGY_BEHAVIOR 的路径 + .server-n」这个文件里（每调一次追加一个字节）。
- server_status_stdout / server_status_stderr / server_status_exit_code: 设了前两个之一就原样输出，
  退出码取 server_status_exit_code，没设则为 1；只设 server_status_exit_code 时输出照常、退出码换掉。
- server_status_sleep: 数字（秒）；只让 `server status` 卡这么久（不影响别的子命令）。
- server_status_touch_login: true 时这条命令顺手把当前令牌的 access_token 加上 "+t" 写回（模拟它改了登录文件）。
  `server` 的其它子命令一律报不支持（退出码 2）。
- per_email: 对象 {邮箱: {上面这些键}}；按当前登录的邮箱覆盖全局设置（若覆写了 prefer 且
  与全局不同，按覆盖后的 prefer 重新选一次当前文件，避免循环）。
"""
import datetime
import json
import os
import sys
import time

HOME = os.environ["HOME"]
DIR = os.path.join(HOME, ".gemini", "antigravity-cli")
LEGACY = os.path.join(DIR, "antigravity-oauth-token")
UNIFIED = os.path.join(DIR, "antigravity-oauth-token-unified")
SCOPE = os.path.join(HOME, ".config", "antigravity", "credential-user-scope")
CALLS = os.environ.get("FAKE_AGY_LOG")


def log(args):
    if CALLS:
        with open(CALLS, "a", encoding="utf-8") as f:
            f.write(json.dumps({"home": HOME, "args": args}) + "\n")


def load_behavior():
    path = os.environ.get("FAKE_AGY_BEHAVIOR")
    if not path or not os.path.exists(path):
        return {}
    with open(path, encoding="utf-8") as f:
        data = json.load(f)
    return data if isinstance(data, dict) else {}


def read(prefer="unified"):
    order = (LEGACY, UNIFIED) if prefer == "legacy" else (UNIFIED, LEGACY)
    for p in order:
        try:
            with open(p, encoding="utf-8") as f:
                return p, json.load(f)
        except FileNotFoundError:
            continue
    return None, None


def write(path, cred):
    os.makedirs(DIR, exist_ok=True)
    with open(path, "w", encoding="utf-8") as f:
        json.dump(cred, f)
    os.chmod(path, 0o600)


def write_scope(content):
    os.makedirs(os.path.dirname(SCOPE), exist_ok=True)
    with open(SCOPE, "w", encoding="utf-8") as f:
        f.write(content)
    os.chmod(SCOPE, 0o600)


def later():
    t = datetime.datetime.now(datetime.timezone.utc) + datetime.timedelta(hours=1)
    return t.isoformat().replace("+00:00", "Z")


def make_cred(email, access="ok", unified=False):
    c = {
        "token": {"access_token": access, "token_type": "Bearer",
                  "refresh_token": f"rt-{email}-{os.urandom(4).hex()}", "expiry": later()},
        "auth_method": "consumer",
        "id_token_email": email,
    }
    if unified:
        c["unified"] = True
    return c


def quota_for(email):
    q = {"gemini-5h": 1, "gemini-weekly": 0.25 if email.startswith("a") else 0.75, "3p-5h": 1, "3p-weekly": 1}
    path = os.environ.get("FAKE_AGY_QUOTA")
    if path and os.path.exists(path):
        with open(path, encoding="utf-8") as f:
            q.update(json.load(f).get(email, {}))
    return q


def bucket(q, bid, reset, raw_fractions=None, placeholders=None):
    b = {"id": bid}
    if raw_fractions and bid in raw_fractions:
        token = f"__FAKE_AGY_RAW_{os.urandom(8).hex()}_{len(placeholders)}__"
        placeholders.append((token, raw_fractions[bid]))
        b["remaining_fraction"] = token
    elif q[bid] is not None:
        b["remaining_fraction"] = q[bid]
    if reset:
        b["reset_time"] = reset
    return b


def resolve_state():
    base_cfg = load_behavior()
    prefer = base_cfg.get("prefer") or "unified"
    path, cred = read(prefer)
    cfg = {k: v for k, v in base_cfg.items() if k != "per_email"}
    per_email = base_cfg.get("per_email")
    if cred and isinstance(per_email, dict):
        email = cred.get("id_token_email")
        override = per_email.get(email)
        if isinstance(override, dict):
            cfg.update(override)
            new_prefer = cfg.get("prefer") or "unified"
            if new_prefer != prefer:
                path, cred = read(new_prefer)
    return path, cred, cfg


def main(argv):
    log(argv)
    path, cred, cfg = resolve_state()
    sleep_before = cfg.get("sleep_before")
    if sleep_before is not None and sleep_before > 0:
        time.sleep(sleep_before)
    access = cred["token"]["access_token"] if cred else ""
    if argv[:2] == ["login", "--status"]:
        status_stdout = cfg.get("status_stdout")
        status_stderr = cfg.get("status_stderr")
        status_rc = cfg.get("status_exit_code")
        if status_stdout is not None or status_stderr is not None:
            if status_stdout is not None:
                sys.stdout.write(status_stdout)
            if status_stderr is not None:
                sys.stderr.write(status_stderr)
            return status_rc if status_rc is not None else 1
        if cfg.get("real_auth_wording") and (not cred or access.startswith("BAD")):
            print("Error: not signed in (saved credentials are expired or revoked); run 'agy login' to sign in" if cred
                  else "Error: not signed in; run 'agy login' to sign in", file=sys.stderr)
            rc = 1
        elif not cred or access.startswith("BAD"):
            print("Not signed in.")
            rc = 1
        else:
            print(f"Signed in as {cred['id_token_email']} (Google OAuth).")
            rc = 0
        return status_rc if status_rc is not None else rc
    if argv[:2] == ["usage", "--json"]:
        usage_stdout = cfg.get("usage_stdout")
        usage_stderr = cfg.get("usage_stderr")
        usage_rc = cfg.get("usage_exit_code")
        if usage_stdout is not None or usage_stderr is not None:
            if usage_stdout is not None:
                sys.stdout.write(usage_stdout)
            if usage_stderr is not None:
                sys.stderr.write(usage_stderr)
            return usage_rc if usage_rc is not None else 1
        if cfg.get("real_auth_wording") and (not cred or access.startswith(("BAD", "REVOKED"))):
            print("Error: Please sign in to view account usage. Launch the CLI without arguments to sign in."
                  if not cred or access.startswith("BAD") else
                  'Error: Eligibility check failed: Post "https://daily-cloudcode-pa.googleapis.com/v1internal:'
                  'loadCodeAssist": oauth2: "invalid_grant" "Bad Request"', file=sys.stderr)
            return usage_rc if usage_rc is not None else 1
        if not cred or access.startswith("BAD"):
            print(json.dumps({"status": "ERROR", "error": "UNAUTHENTICATED: please sign in"}))
            return usage_rc if usage_rc is not None else 1
        if access.startswith("REVOKED"):
            print(json.dumps({"status": "ERROR"}))
            print('oauth2: "invalid_grant" "Token has been expired or revoked."', file=sys.stderr)
            return usage_rc if usage_rc is not None else 1
        if access.startswith("NET"):
            print("dial tcp 127.0.0.1:40123: i/o timeout", file=sys.stderr)
            return usage_rc if usage_rc is not None else 1
        refresh = True if cfg.get("refresh_on_usage") is None else bool(cfg["refresh_on_usage"])
        migrate = bool(cfg.get("migrate_on_usage", False))
        if refresh:
            cred["token"]["access_token"] += "+r"
            cred["token"]["expiry"] = later()
        if migrate and path == LEGACY:
            cred["unified"] = True
            write(UNIFIED, cred)
            os.unlink(LEGACY)
        elif refresh:
            write(path, cred)
        scope = cfg.get("write_scope_on_usage")
        if scope is not None:
            write_scope(scope)
        q = quota_for(cred["id_token_email"])
        far = q.get("_reset") or "2099-01-01T00:00:00Z"
        omit_buckets = set(cfg.get("omit_buckets") or ())
        omit_groups = bool(cfg.get("omit_groups", False))
        raw_fractions = cfg.get("raw_fractions") or {}
        placeholders = []
        if omit_groups:
            groups = []
        else:
            specs = [
                ("Gemini Models", [("gemini-weekly", far), ("gemini-5h", far)]),
                ("Claude and GPT models", [("3p-weekly", None), ("3p-5h", None)]),
            ]
            groups = [
                {
                    "name": gname,
                    "buckets": [
                        bucket(q, bid, reset, raw_fractions, placeholders)
                        for bid, reset in items
                        if bid not in omit_buckets
                    ],
                }
                for gname, items in specs
            ]
        out = json.dumps({
            "status": "SUCCESS",
            "command": {"name": "usage", "data": {"groups": groups}},
        })
        for token, raw in placeholders:
            out = out.replace(json.dumps(token), str(raw), 1)
        print(out)
        return usage_rc if usage_rc is not None else 0
    if argv[:2] == ["login", "--no-browser"]:
        print("Open this URL in a browser to sign in with Google:\n  https://example.invalid/auth")
        print("Paste the authorization code (or full callback URL) and press Enter: ", end="", flush=True)
        line = sys.stdin.readline().strip()
        if not line:
            print("Error: login cancelled")
            return 1
        if line == "ghost@x.com":
            print(f"Signed in as {line} (Google OAuth).")
            return 0
        if line.startswith("u"):
            write(UNIFIED, make_cred(line, unified=True))
            open(UNIFIED + "-session", "w").close()
            os.chmod(UNIFIED + "-session", 0o600)
        else:
            write(LEGACY, make_cred(line))
        print(f"Signed in as {line} (Google OAuth).")
        return 0
    if argv[:2] == ["server", "status"] and len(argv) == 2:
        return server_status(path, cred, cfg)
    print("fake agy: unsupported " + " ".join(argv), file=sys.stderr)
    return 2


def running_text(turns):
    return ("Status: running\nPID: 4242\nAddress: http://127.0.0.1:41725\nMode: local\nVersion: 1.6.1\n"
            f"Auth: ok\nActive turns: {turns}\n")


def server_status(path, cred, cfg):
    sleep = cfg.get("server_status_sleep")
    item = cfg.get("server_status")
    if isinstance(item, list):
        counter = os.environ.get("FAKE_AGY_BEHAVIOR", "") + ".server-n"
        fd = os.open(counter, os.O_WRONLY | os.O_CREAT | os.O_APPEND, 0o600)
        try:
            k = os.fstat(fd).st_size
            os.write(fd, b".")
        finally:
            os.close(fd)
        item = item[min(k, len(item) - 1)] if item else None
    out, err, rc = cfg.get("server_status_stdout"), cfg.get("server_status_stderr"), cfg.get("server_status_exit_code")
    if isinstance(item, dict):
        out, err = item.get("stdout"), item.get("stderr")
        rc = item.get("exit_code", rc)
        sleep = item.get("sleep", sleep)
        raw = True
    else:
        raw = out is not None or err is not None
    if sleep:
        time.sleep(sleep)
    if cfg.get("server_status_touch_login") and cred and path:
        cred["token"]["access_token"] += "+t"
        write(path, cred)
    if raw:
        sys.stdout.write(out or "")
        sys.stderr.write(err or "")
        return rc if rc is not None else 1
    if item is None or item == "inactive":
        sys.stdout.write("Status: inactive\n")
    else:
        sys.stdout.write(running_text(int(item)))
    return rc if rc is not None else 0


if __name__ == "__main__":
    sys.exit(main(sys.argv[1:]))
