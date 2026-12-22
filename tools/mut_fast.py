#!/usr/bin/env python3
"""变异快跑：每条变异拷一份工程、改一处，先单独跑「上一遍抓到它的那条测试」（tools/mut_killmap.json，几秒一条），
没抓到再按「和它相关的测试在前、宽而快的在前、慢的在后」的顺序跑一遍 pytest -x。不先跑基线；
结果一条一行 JSON 追加到输出文件，已有结果的跳过，可以续跑。

用法：MUT_KILLMAP=tools/mut_killmap.json python3 tools/mut_fast.py <工程目录> <输出文件> [并发数]
环境变量：MUT_MOD / MUT_SEL 按序号取模分片；MUT_REVERSE=1 从后往前做（分两处同时跑时一头一尾）；MUT_ONLY=名字片段 只跑匹配的；
PYTEST_ADDOPTS 原样传给 pytest。

注意：tests/test_r5_b.py 的 Processes 那几条用真实进程和时序，**同一台机器上同时跑好几份测试时会互相干扰而失败**，
在这里就成了「误抓」。结果里凡是被它们抓到的，要单独、串行地用针对性的测试复核一遍（对照表里已经不收它们）。
"""
import concurrent.futures
import importlib.util
import json
import os
import re
import shutil
import subprocess
import sys
import tempfile
import time

root = os.path.abspath(sys.argv[1])
out = sys.argv[2]
jobs = int(sys.argv[3]) if len(sys.argv) > 3 else 4

spec = importlib.util.spec_from_file_location("_m", os.path.join(root, "tools", "mutations.py"))
mod_ = importlib.util.module_from_spec(spec)
spec.loader.exec_module(mod_)
MUTS = mod_.MUTATIONS

USERBASE = subprocess.run([sys.executable, "-m", "site", "--user-base"], capture_output=True, text=True).stdout.strip()

KILLMAP = {}
if os.environ.get("MUT_KILLMAP") and os.path.exists(os.environ["MUT_KILLMAP"]):
    with open(os.environ["MUT_KILLMAP"], encoding="utf-8") as _f:
        KILLMAP = json.load(_f)

SKIP = {"test_mutate_tool.py", "test_fake_agy.py", "test_crashkit.py"}
ALL = sorted(f for f in os.listdir(os.path.join(root, "tests"))
             if f.startswith("test_") and f.endswith(".py") and f not in SKIP)
GENERAL = ["test_mutation_gaps.py", "test_agyswap.py", "test_selfcheck_txn.py", "test_selfcheck_auto.py",
           "test_selfcheck_cli.py", "test_selfcheck_misc.py", "test_round3.py", "test_review2.py",
           "test_review3.py", "test_r4_w1.py", "test_r4_w2.py", "test_r4_w3.py", "test_r4_main.py",
           "test_r5_a.py", "test_r5_b.py", "test_r5_c.py", "test_r6_a.py", "test_r6_c.py", "test_r6_d.py",
           "test_r6_gap.py", "test_r7_merge.py", "test_r6_b.py", "test_rollback_fuzz.py", "test_crash.py"]
FUNC_AREA = {}
for t in ("do_switch _rollback load_journal live_kind _verify_target _run_ops cmd_recover recover_journal "
          "journal_committed clear_journal apply_exact write_journal new_journal switch_plan _finish_committed").split():
    FUNC_AREA[t] = "txn"
for t in ("auto_cycle _needs_query validate_config effective_remaining reset_passed paused_until cmd_pause "
          "classify_error login_status query_usage _number fmt_bucket _cooling cmd_auto load_config cmd_config "
          "_age cmd_resume").split():
    FUNC_AREA[t] = "auto"
for t in ("_import_login query_account isolated_home cleanup_stale cmd_add save_pool load_pool cmd_status "
          "cmd_rm cmd_save cmd_list cmd_use record_check ident same_login is_login_of record_ok replace_login "
          "Live resolve _tok _secret _valid_content pool_lock _run_agy check_env agy_env").split():
    FUNC_AREA[t] = "iso"
SELF = {"txn": "test_selfcheck_txn.py", "auto": "test_selfcheck_auto.py", "iso": "test_selfcheck_cli.py"}
R4 = {"txn": "test_r4_w1.py", "iso": "test_r4_w2.py", "auto": "test_r4_w3.py"}
R5 = {"txn": "test_r5_a.py", "iso": "test_r5_b.py", "auto": "test_r5_c.py"}
OLD = {"txn": ["test_round3.py", "test_selfcheck_txn.py"], "auto": ["test_selfcheck_auto.py", "test_review2.py"],
       "iso": ["test_agyswap.py", "test_review2.py", "test_review3.py", "test_selfcheck_cli.py"]}
SELF_ALL = ["test_selfcheck_txn.py", "test_selfcheck_auto.py", "test_selfcheck_cli.py", "test_selfcheck_misc.py"]
R4_ALL = ["test_r4_w1.py", "test_r4_w2.py", "test_r4_w3.py", "test_r4_main.py"]


def order(name: str) -> list[str]:
    """最可能抓到这条变异的测试文件排前面：先看它属于哪一批（标签第一段），再看它改的是哪一块函数。"""
    tags = re.findall(r"\[([^\]]+)\]", name[:80])
    lane = tags[0] if tags else ""
    area = next((FUNC_AREA[t] for t in tags if t in FUNC_AREA), None)
    first: list[str] = []
    if lane in ("自查", "自查2"):
        first = ([SELF[area]] if area else []) + SELF_ALL
    elif lane == "第四轮":
        first = ([R4[area]] if area else []) + R4_ALL
    elif lane == "审查4":
        first = R4_ALL + ["test_mutation_gaps.py"]
    elif lane == "审查5a":
        first = ["test_r5_a.py"]
    elif lane == "审查5b":
        first = ["test_r5_b.py"]
    elif lane == "审查5c":
        first = ["test_r5_c.py"]
    elif lane == "审查6a":
        first = ["test_r6_a.py"]
    elif lane == "审查6b":
        first = ["test_r6_b.py"]
    elif lane == "审查6c":
        first = ["test_r6_c.py", "test_r6_d.py", "test_r6_gap.py"]
    elif lane == "合并7":
        first = ["test_r7_merge.py"]
    else:
        first = ["test_mutation_gaps.py"] + OLD.get(area, [])
    if area:
        first += [SELF[area], R4[area], R5[area]]
    seq = []
    for f in [*first, *GENERAL, *ALL]:
        if f in ALL and f not in seq:
            seq.append(f)
    return seq


def run(i: int, m: dict) -> dict:
    t0 = time.time()
    res = {"i": i, "name": m["name"]}
    d = tempfile.mkdtemp(prefix="mutf-")
    try:
        w = os.path.join(d, "w")
        shutil.copytree(root, w, ignore=shutil.ignore_patterns(".git", "__pycache__", "*.pyc"))
        p = os.path.join(w, "agyswap.py")
        with open(p, encoding="utf-8", newline="") as f:
            s = f.read()
        if s.count(m["find"]) != m.get("count", 1):
            return {**res, "status": "not_found"}
        s2 = s.replace(m["find"], m["replace"])
        try:
            compile(s2, p, "exec")
        except SyntaxError as e:
            return {**res, "status": "invalid", "by": str(e)[:120]}
        with open(p, "w", encoding="utf-8", newline="") as f:
            f.write(s2)
        tmp = os.path.join(d, "tmp")
        fake_home = os.path.join(d, "home")
        os.mkdir(tmp)
        os.mkdir(fake_home)
        env = {"PATH": os.environ.get("PATH", "/usr/bin:/bin"), "HOME": fake_home, "TMPDIR": tmp,
               "PYTHONDONTWRITEBYTECODE": "1", "LANG": "C.UTF-8", "PYTHONUSERBASE": USERBASE}
        if os.environ.get("PYTEST_ADDOPTS"):
            env["PYTEST_ADDOPTS"] = os.environ["PYTEST_ADDOPTS"]   # 比如排掉对负载敏感、会误判的那条测试
        files = ["tests/" + f for f in order(m["name"])]
        killer = KILLMAP.get(m["name"])   # 上一遍里抓到它的那条测试：先单独跑它，多数几秒就有结果
        if killer and os.path.exists(os.path.join(w, killer.split("::")[0])):
            files = [killer, killer.split("::")[0], *[f for f in files if f != killer.split("::")[0]]]
        r = None
        if killer and os.path.exists(os.path.join(w, killer.split("::")[0])):
            # 第一趟只跑上一遍抓到它的那一条（只收集一个文件，几秒就完）；没抓到再跑完整顺序
            try:
                r1 = subprocess.run([sys.executable, "-m", "pytest", "-q", "-x", "-p", "no:cacheprovider", "--tb=line",
                                     killer], cwd=w, env=env, capture_output=True, text=True, timeout=900)
                if r1.returncode == 1 and re.search(r"^(?:FAILED|ERROR|SUBFAILED)", r1.stdout, re.M):
                    r = r1
            except subprocess.TimeoutExpired:
                pass
        if r is None:
            try:
                r = subprocess.run([sys.executable, "-m", "pytest", "-q", "-x", "-p", "no:cacheprovider", "--tb=line",
                                    *files], cwd=w, env=env, capture_output=True, text=True, timeout=2700)
            except subprocess.TimeoutExpired:
                return {**res, "status": "timeout", "secs": round(time.time() - t0)}
        hit = (re.search(r"^(?:FAILED|ERROR) (tests/\S+)", r.stdout, re.M)
               or re.search(r"^SUBFAILED.*?\s(tests/\S+)", r.stdout, re.M)
               or re.search(r"^(?:FAILED|ERROR|SUBFAILED\S*) (\S+)", r.stdout, re.M))
        why = re.search(r"^(?:/|\w)[^\n]*?: (\w+(?:Error|Exception|Exit|Interrupt))", r.stdout, re.M)
        last = (r.stdout.strip().splitlines() or [""])[-1]
        ran = re.search(r"\d+ (passed|failed|error)", last) is not None
        if r.returncode == 0 and ran and "failed" not in last and "error" not in last:
            status = "survived"
        elif r.returncode == 1 and ran and hit:
            status = "killed"   # 真有测试失败（断言或被测代码抛错）
        else:
            status = "broken"   # pytest 自己没跑起来 / 收集出错 / 别的退出码：不算抓到，要人看
        res.update(status=status, by=hit.group(1) if hit else None, why=why.group(1) if why else None,
                   secs=round(time.time() - t0))
        if status == "broken":
            res["tail"] = f"rc={r.returncode} " + (r.stdout[-400:] + r.stderr[-400:])
        return res
    except Exception as e:  # noqa: BLE001
        return {**res, "status": "driver_error", "by": repr(e)[:200]}
    finally:
        shutil.rmtree(d, ignore_errors=True)


def main() -> int:
    n = int(os.environ.get("MUT_MOD", "1"))
    sel = {int(x) for x in os.environ.get("MUT_SEL", "0").split(",")}
    todo = [(i, m) for i, m in enumerate(MUTS) if i % n in sel]
    done = set()
    if os.path.exists(out):
        with open(out, encoding="utf-8") as f:
            for line in f:
                with_ = line.strip()
                if with_:
                    done.add(json.loads(with_)["i"])
    todo = [(i, m) for i, m in todo if i not in done]
    if os.environ.get("MUT_REVERSE"):
        todo.reverse()
    only = os.environ.get("MUT_ONLY")
    if only:
        todo = [(i, m) for i, m in todo if only in m["name"]]
    print(f"共 {len(MUTS)} 条，本片待跑 {len(todo)} 条，并发 {jobs}", flush=True)
    with concurrent.futures.ThreadPoolExecutor(max_workers=jobs) as ex, open(out, "a", encoding="utf-8") as f:
        futs = [ex.submit(run, i, m) for i, m in todo]
        for fut in concurrent.futures.as_completed(futs):
            r = fut.result()
            r.setdefault("secs", 0)
            f.write(json.dumps(r, ensure_ascii=False) + "\n")
            f.flush()
    print("DONE", flush=True)
    return 0


if __name__ == "__main__":
    sys.exit(main())
