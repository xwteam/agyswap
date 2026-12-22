"""agyswap 0.5.x 的变异清单（配合 tools/mutate.py 使用）。

每一条是「把一处正确的保护改坏」。名字里的记号：
- 没有记号：从 0.4 的清单沿用下来的（改动点还在，或者重新对准到了 0.5 的写法）。
- [审查M01]～[审查M24]：第三轮审查另挑的 24 处，在 0.5 的代码上各重写了一条。
- [审查4] I01～I26：第四轮审查另挑的 26 处，在当前写法上重新对准。
- [0.5]：0.5 新加的保护（提交点、撤回只动自己的、身份核对、暂停关口、删掉的当前号……）。
- [自查]：第一遍自查（docs/PLAN-0.5.md 第八节）那一批修正里新加的保护，
  集中放在清单的「自查」一段。
- [自查2]：自查第二遍（docs/PLAN-0.5.md 第九节）的变异，按保护类型分组。
- [审查6c]：第六轮审查里原测试漏掉的 B08、C14；回归在 tests/test_r6_d.py。
- [审查5b]：第五轮审查里原套件漏掉的 03、07、08、09、12 五处保护。
- [审查5c]：第五轮审查里原测试集漏过的三个变异。
- [审查6b]：第六轮进程、锁和环境审查漏测的 01、02、03、12。
- [审查6a] P07、P08、P10、P11：第六轮事务审查中原测试漏掉的四条，回归在 tests/test_r6_a.py。
- [审查5a] X13～X15：第五轮事务审查中原测试漏掉的三条，回归在 tests/test_r5_a.py。
- [第四轮]：第四轮修正（docs/PLAN-0.5.md 第十节）新增的保护，列在清单末尾。

0.4 清单里和 undo 标记有关的 3 条删掉了：0.5 没有这个标记，没提交的切换一律由 _rollback 撤回，
已提交的由 journal_committed 认出来。

清单里的每一条都满足：改动点在当前 agyswap.py 里正好出现 count 次、改坏后能编译、任意两条改坏后的结果互不相同。

第一遍自查之后的维护记录：
- 原有 235 条里有 23 条的改动点对不上了，全部重新对准到现在的写法，没有删掉的。大多只是跟着代码换了位置、缩进或
  提示文字，意图没变；有两条的意图跟着规矩变了，按新规矩改写，名字也跟着改了：
  · 「before 时不直接了结」：现在 before 本来就不是直接了结（令牌不动、附属文件逐个看），改成「before 不单独对待、
    当成切了一半逐个撤」。守的还是原来那两件事：原号自己改过的附属文件不卡住，自己换了文件名的不拿旧快照再放一份。
  · [审查M04]「删除切换记录后不同步目录」：落盘失败现在是有意吞掉的（删掉了就算清掉了），光是「不落盘」分量不够了，
    改成「整步包进 suppress(OSError)，也不落盘」：不落盘的原意还在（tests/test_review3.py 丁11 断言的就是这一下落盘），
    又加上了现在真正不许的「删不掉也不吭声」。
- 新加 [自查] 66 条。其中有些和旧条目用同一个改动点、但改坏的方向不同（clear_journal、isolated_home 的留存记号、
  _rollback 认附属文件的那几行、挑候选之后的暂停检查……），所以两两不重复。
- 核对：和上面一样的三项机械核对，外加「没有重名」，301 条全过。另外给重新对准的 23 条和新加的 66 条各配了一个
  一次性的小场景（临时 HOME + tests/fake_agy.py，不在仓库里），原版和改坏后的各跑一遍，结果都确实不同 —— 也就是
  都不是等价变异。这不等于现有测试抓得到，抓不抓得到要由变异检验来回答。
- 当时一共 301 条：没有记号的 124 条、[审查M01]～[审查M24] 24 条、[0.5] 87 条、[自查] 66 条。

第二遍自查之后：40 条原改动点失配，重新对准 39 条，删除 1 条（单独取消 undo 对 skip 的判断，不影响现有调用路径）；
另有 4 条虽然还能匹配，但按新规矩校正了改坏的落点或说明。新增 77 条 [自查2]，现共 377 条。新增项包括正向 step、
撤回 undone、带着目标登录的撤回分支、验证期间的 seen、被打断时的说明、候选冷却及命令行错误处理。
第四轮合并之后：逐条重新对准失配锚点，并为提交点与恢复、进程与锁、隔离与迁移、
认证输出及自动切换增加 [第四轮] 变异。每条仍然独立作用于同一份原始 agyswap.py，
不与其他变异叠加。
"""

# 两条迁移变异共用同一段：只移动备份时机或吞掉读错，保留完整性核对。
_UPGRADE = '''    if pool.get("_migrated"):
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
'''

MUTATIONS = [
    # ==================================================================== 身份、文件读写、账号池、调 agy、显示
    {
        "name": "[ident] 判断有无登录时误把附属文件也当令牌文件",
        "find": "    present = [rel for rel in TOKEN_FILES if rel in files]\n    if not present:\n        return \"none\", None",
        "replace": "    present = [rel for rel in KNOWN_FILES if rel in files]\n    if not present:\n        return \"none\", None",
    },
    {
        "name": "[ident] 允许无刷新令牌也无访问令牌的 JSON 算作有效登录",
        "find": "    if any(t is None or not t[\"email\"] or not (t[\"refresh\"] or t[\"access\"]) for t in toks):",
        "replace": "    if any(t is None or not t[\"email\"] for t in toks):",
    },
    {
        "name": "[ident] 同邮箱双令牌文件刷新令牌不同时不再判 mixed",
        "find": "    if len({t[\"email\"].lower() for t in toks}) > 1 or len({_secret(files[rel]) for rel in present}) > 1:",
        "replace": "    if len({t[\"email\"].lower() for t in toks}) > 1:",
    },
    {
        "name": "[ident] 不同邮箱共用同一刷新令牌时不再判 mixed",
        "find": "    if len({t[\"email\"].lower() for t in toks}) > 1 or len({_secret(files[rel]) for rel in present}) > 1:",
        "replace": "    if len({_secret(files[rel]) for rel in present}) > 1:",
    },
    {
        "name": "[_tok][0.5] 全空白字符串的令牌也当作有效令牌",
        "find": "    def text(v):  # 令牌得是有内容的字符串；空的、全是空白的都不算\n        return v if isinstance(v, str) and v.strip() else None",
        "replace": "    def text(v):  # 令牌得是有内容的字符串；空的、全是空白的都不算\n        return v if isinstance(v, str) and v else None",
    },
    {
        "name": "[_secret][审查M01] 无刷新令牌时把所有访问令牌都折算成相同登录记号",
        "find": "    if t and t[\"access\"]:\n        return \"a:\" + t[\"access\"]",
        "replace": "    if t and t[\"access\"]:\n        return \"a:same\"",
    },
    {
        "name": "[same_login] 改回要求文件名也相同",
        "find": "    return frozenset(_secret(files[rel]) for rel in TOKEN_FILES if rel in files)",
        "replace": "    return frozenset((rel, _secret(files[rel])) for rel in TOKEN_FILES if rel in files)",
    },
    {
        "name": "[same_login] 两边均无令牌文件时误判为同一次登录",
        "find": "    return bool(ka) and ka == login_key(b)",
        "replace": "    return ka == login_key(b)",
    },
    {
        "name": "[same_login][审查M02] 集合完全相等降级为只要有任意交集就判同一次登录",
        "find": "    return bool(ka) and ka == login_key(b)",
        "replace": "    return bool(ka & login_key(b))",
    },
    {
        "name": "[is_login_of][0.5] 不要求 ident 状态必须为 ok（none/unknown/mixed 认不出邮箱时也放行）",
        "find": "    return state == \"ok\" and who.lower() == email.lower() and (like is None or same_login(files, like))",
        "replace": "    return (who is None or who.lower() == email.lower()) and (like is None or same_login(files, like))",
    },
    {
        "name": "[is_login_of][0.5] 不核对文件里的邮箱与期望邮箱一致",
        "find": "    return state == \"ok\" and who.lower() == email.lower() and (like is None or same_login(files, like))",
        "replace": "    return state == \"ok\" and (like is None or same_login(files, like))",
    },
    {
        "name": "[is_login_of][0.5] 传入 like 时不再核对是否为同一次登录",
        "find": "    return state == \"ok\" and who.lower() == email.lower() and (like is None or same_login(files, like))",
        "replace": "    return state == \"ok\" and who.lower() == email.lower()",
    },
    {
        "name": "[record_ok] 不核对令牌文件里的邮箱与池记录邮箱一致",
        "find": "    files = acc.get(\"files\")\n    return _valid_files(files) and is_login_of(files, acc[\"email\"])",
        "replace": "    files = acc.get(\"files\")\n    return _valid_files(files) and ident(files)[0] == \"ok\"",
    },
    {
        "name": "[record_ok] 放行 mixed 和 unknown 池记录",
        "find": "    files = acc.get(\"files\")\n    return _valid_files(files) and is_login_of(files, acc[\"email\"])",
        "replace": "    files = acc.get(\"files\")\n    return _valid_files(files) and (ident(files)[0] in (\"mixed\", \"unknown\") or is_login_of(files, acc[\"email\"]))",
    },
    {
        "name": "[record_ok][0.5] 跳过 _valid_files 校验（放行超大、格式错误或含未知路径的文件记录）",
        "find": "    files = acc.get(\"files\")\n    return _valid_files(files) and is_login_of(files, acc[\"email\"])",
        "replace": "    files = acc.get(\"files\")\n    return isinstance(files, dict) and is_login_of(files, acc[\"email\"])",
    },
    {
        "name": "[_valid_content][0.5] 去掉 MAX_AUTH_FILE 大小上限检查",
        "find": "    b = _raw_bytes(c)\n    return b is not None and len(b) <= MAX_AUTH_FILE",
        "replace": "    b = _raw_bytes(c)\n    return b is not None",
    },
    {
        "name": "[apply_exact] 跳过 KNOWN_FILES 路径白名单拦截",
        "find": "    for rel in files:\n        if rel not in KNOWN_FILES:\n            raise SwapError(f\"不认识的登录文件路径：{rel}\")",
        "replace": "    for rel in files:\n        if False and rel not in KNOWN_FILES:\n            raise SwapError(f\"不认识的登录文件路径：{rel}\")",
    },
    {
        "name": "[_run_ops] 写入登录文件前跳过 expect 并发核对",
        "find": '        if expect is not None:\n            cur, problem = _read_known(h, rel)\n            if problem or cur != expect.get(rel):\n                raise _Changed(rel, cur)',
        "replace": '        if expect is not None and content is None:\n            cur, problem = _read_known(h, rel)\n            if problem or cur != expect.get(rel):\n                raise _Changed(rel, cur)',
    },
    {
        "name": "[_run_ops] 删除多余旧文件前跳过 expect 并发核对",
        "find": '        if expect is not None:\n            cur, problem = _read_known(h, rel)\n            if problem or cur != expect.get(rel):\n                raise _Changed(rel, cur)',
        "replace": '        if expect is not None and content is not None:\n            cur, problem = _read_known(h, rel)\n            if problem or cur != expect.get(rel):\n                raise _Changed(rel, cur)',
    },
    {
        "name": "[_run_ops][0.5] 完全跳过 expect 并发核对（写入和删除均不校验现场）",
        "find": '        if expect is not None:\n            cur, problem = _read_known(h, rel)\n            if problem or cur != expect.get(rel):\n                raise _Changed(rel, cur)',
        "replace": '        if False and expect is not None:\n            cur, problem = _read_known(h, rel)\n            if problem or cur != expect.get(rel):\n                raise _Changed(rel, cur)',
    },
    {
        "name": "[_run_ops][0.5] expect 并发核对忽略 _read_known 的 problem（如符号链接）",
        "find": '            cur, problem = _read_known(h, rel)\n            if problem or cur != expect.get(rel):\n                raise _Changed(rel, cur)',
        "replace": '            cur, problem = _read_known(h, rel)\n            if cur != expect.get(rel):\n                raise _Changed(rel, cur)',
    },
    {
        "name": "[_run_ops][0.5] 拿走文件后不对所在目录执行 _fsync_dir 落盘",
        "find": "    for d in removed_from:\n        _fsync_dir(d)",
        "replace": "    for d in ():\n        _fsync_dir(d)",
    },
    {
        "name": "[apply_exact] 切换时不删除不在目标集合里的旧登录文件",
        "find": "    ops = [(rel, files[rel]) for rel in TOKEN_FILES if rel in files]\n    ops += [(rel, None) for rel in TOKEN_FILES if rel not in files]\n    ops += [(rel, files.get(rel)) for rel in AUX_FILES]",
        "replace": "    ops = [(rel, files[rel]) for rel in TOKEN_FILES if rel in files]\n    ops += [(rel, files[rel]) for rel in AUX_FILES if rel in files]",
    },
    {
        "name": "[apply_exact][0.5] 把附属文件操作挪到令牌文件之前执行",
        "find": "    ops = [(rel, files[rel]) for rel in TOKEN_FILES if rel in files]\n    ops += [(rel, None) for rel in TOKEN_FILES if rel not in files]\n    ops += [(rel, files.get(rel)) for rel in AUX_FILES]",
        "replace": "    ops = [(rel, files.get(rel)) for rel in AUX_FILES]\n    ops += [(rel, files[rel]) for rel in TOKEN_FILES if rel in files]\n    ops += [(rel, None) for rel in TOKEN_FILES if rel not in files]",
    },
    {
        "name": "[record_check] 查成功后不清除旧的 broken 标记",
        "find": "        acc[\"check_ok\"] = True\n        acc.pop(\"broken\", None)",
        "replace": "        acc[\"check_ok\"] = True",
    },
    {
        "name": "[record_check] 查成功传入最新登录文件时不回写进池",
        "find": "        if files is not None:\n            acc[\"files\"] = dict(files)",
        "replace": "        if False and files is not None:\n            acc[\"files\"] = dict(files)",
    },
    {
        "name": "[record_check][历史#05] 验证/查询失败时不设置 check_ok=False",
        "find": "    else:\n        acc[\"check_ok\"] = False",
        "replace": "    else:\n        pass",
    },
    {
        "name": "[record_check] 非认证错误（如网络超时）也错误地标记 broken=True",
        "find": "        if q.kind == \"auth\":\n            acc[\"broken\"] = True",
        "replace": "        if True:\n            acc[\"broken\"] = True",
    },
    {
        "name": "[record_check] 明确认证错误时不标记 broken=True",
        "find": "        if q.kind == \"auth\":\n            acc[\"broken\"] = True",
        "replace": "        if False:\n            acc[\"broken\"] = True",
    },
    {
        "name": "[record_check][0.5] 去掉收文件前的内部身份与合法性核对",
        "find": "    if files is not None and not (q.usage and _valid_files(files)\n                                  and is_login_of(files, acc[\"email\"], like=acc[\"files\"])):\n        raise SwapError(f\"内部核对没过：要收进池的文件不是 {acc['email']} 的这一次登录，没有记\")",
        "replace": "    if False and files is not None and not (q.usage and _valid_files(files)\n                                            and is_login_of(files, acc[\"email\"], like=acc[\"files\"])):\n        raise SwapError(f\"内部核对没过：要收进池的文件不是 {acc['email']} 的这一次登录，没有记\")",
    },
    {
        "name": "[replace_login] 换新登录时不清除旧的额度和验证状态字段",
        "find": "    for k in STATE_FIELDS:\n        acc.pop(k, None)",
        "replace": "    for k in ():\n        acc.pop(k, None)",
    },
    {
        "name": "[replace_login][0.5] 换新登录时不清除旧登录遗留的 other_files",
        "find": "    acc[\"saved_at\"] = now_iso()\n    acc.pop(\"other_files\", None)",
        "replace": "    acc[\"saved_at\"] = now_iso()",
    },
    {
        "name": "[resolve][0.5] 传入完整邮箱未精确命中时退回子串模糊匹配",
        "find": "    if re.fullmatch(r\"[^@\\s]+@[^@\\s]+\\.[^@\\s.]+\", t):\n        # 写的是一个完整邮箱：只按完整邮箱找，绝不退回去按片段猜成另一个号\n        raise SwapError(f\"池里没有 {t} 这个账号，`agyswap` 看列表\")",
        "replace": "    if False and re.fullmatch(r\"[^@\\s]+@[^@\\s]+\\.[^@\\s.]+\", t):\n        # 写的是一个完整邮箱：只按完整邮箱找，绝不退回去按片段猜成另一个号\n        raise SwapError(f\"池里没有 {t} 这个账号，`agyswap` 看列表\")",
    },
    {
        "name": '[isolated_home][0.5] 改名留存前移除 KEEP_MARK（改名再失败就没有记号保护副本）',
        "find": ('        elif iso.path != kept:\n'
                  '            try:\n'
                  '                os.rename(iso.path, kept)'),
        "replace": ('        elif iso.path != kept:\n'
                     '            with contextlib.suppress(OSError):\n'
                     '                os.unlink(mark)\n'
                     '            try:\n'
                     '                os.rename(iso.path, kept)'),
    },
    {
        "name": '[cleanup_stale][0.5] 清理过期临时目录时不检查 KEEP_MARK（带留存记号的 iso-* 也被删）',
        "find": ('                    try:\n'
                  '                        os.lstat(os.path.join(p, KEEP_MARK))\n'
                  '                    except FileNotFoundError:  # 只有确定没有记号才删；其余读取错误由外层跳过\n'
                  '                        names = os.listdir(p)\n'
                  '                        if (KEEP_MARK not in names and CREATED_MARK in names and not _auth_leftovers(p)\n'
                  '                                and os.path.samestat(st, os.lstat(p)) and not _present(os.path.join(p, KEEP_MARK))):\n'
                  '                            shutil.rmtree(p, ignore_errors=True)'),
        "replace": '                    shutil.rmtree(p, ignore_errors=True)',
    },
    {
        "name": "[query_account] 跳过 record_ok 检查仍隔离查询不合格记录",
        "find": "    if not record_ok(acc):\n        return Q(None, \"池里这条记录不对劲（认不出或混着别的登录）\", \"other\")",
        "replace": "    if False and not record_ok(acc):\n        return Q(None, \"池里这条记录不对劲（认不出或混着别的登录）\", \"other\")",
    },
    {
        "name": '[query_account] 查完忽略临时目录 snap.problems 仍采纳结果',
        "find": ('        got = _iso_same(iso, acc["email"], acc["files"])\n'
                  '        if got is None:\n'
                  '            q = Q(None, "临时目录里的登录文件读不全或变了样，这次结果不算", "other")'),
        "replace": ('        snap = snapshot(iso.path)\n'
                     '        got = snap.files if is_login_of(snap.files, acc["email"], like=acc["files"]) else None\n'
                     '        if got is None:\n'
                     '            q = Q(None, "临时目录里的登录文件读不全或变了样，这次结果不算", "other")'),
    },
    {
        "name": '[query_account] 查完只因读不全而废弃查询，身份变化仍把额度或错误记给池中原账号',
        "find": ('        got = _iso_same(iso, acc["email"], acc["files"])\n'
                  '        if got is None:\n'
                  '            q = Q(None, "临时目录里的登录文件读不全或变了样，这次结果不算", "other")'),
        "replace": ('        snap = snapshot(iso.path)\n'
                     '        got = snap.files if not snap.problems and is_login_of(snap.files, acc["email"], like=acc["files"]) else None\n'
                     '        if snap.problems:\n'
                     '            q = Q(None, "临时目录里的登录文件读不全或变了样，这次结果不算", "other")'),
    },
    {
        "name": '[query_account][0.5] 查询前撤掉 iso.keep（查询或 save_pool 异常时不保留隔离副本）',
        "find": ('    with isolated_home(acc["files"]) as iso:\n'
                  '        iso.protect()  # 从这里起 agy 可能刷新令牌：存好之前出任何事，这个目录都留着'),
        "replace": ('    with isolated_home(acc["files"]) as iso:\n'
                     '        iso.protect()  # 从这里起 agy 可能刷新令牌：存好之前出任何事，这个目录都留着\n'
                     '        iso.keep = False'),
    },
    {
        "name": "[effective_remaining] 某个要求额度缺失时不返回 None 而拿剩下的凑",
        "find": "        if v is None:\n            return None\n        vals.append(v)\n    return min(vals)",
        "replace": "        if v is None:\n            continue\n        vals.append(v)\n    return min(vals) if vals else None",
    },
    {
        "name": "[effective_remaining] 用 max 代替 min 取最大额度而非最小额度",
        "find": "        vals.append(v)\n    return min(vals)",
        "replace": "        vals.append(v)\n    return max(vals)",
    },
    {
        "name": "[reset_passed][0.5] 查的时候恢复时间就已经过去的也误判为已过恢复时间",
        "find": "        if t and t <= now and not (taken and t <= taken):",
        "replace": "        if t and t <= now:",
    },
    {
        "name": "[fmt_bucket][0.5] 查的时候恢复时间就已经过去的也误显示成 ≈100%",
        "find": "    if reset and reset <= now and not (taken and reset <= taken):",
        "replace": "    if reset and reset <= now:",
    },
    {
        "name": "[_number] 不拒绝布尔值 True/False（错当 1.0/0.0）",
        "find": "    if isinstance(v, bool) or not isinstance(v, (int, float)):",
        "replace": "    if not isinstance(v, (int, float)):",
    },
    {
        "name": "[_number] 去掉 0~1 上下界校验，放行负数或大于 1 的比例",
        "find": "    return v if math.isfinite(v) and 0.0 <= v <= 1.0 else None",
        "replace": "    return v if math.isfinite(v) else None",
    },
    {
        "name": "[_number] 0~1 闭区间改坏为开区间（把 0.0 和 1.0 误判为未知）",
        "find": "    return v if math.isfinite(v) and 0.0 <= v <= 1.0 else None",
        "replace": "    return v if math.isfinite(v) and 0.0 < v < 1.0 else None",
    },
    {
        "name": "[_number][0.5] 转 float 时不捕获 OverflowError（超大整数直接抛异常）",
        "find": "    try:\n        v = float(v)\n    except OverflowError:\n        return None",
        "replace": "    v = float(v)",
    },
    {
        "name": '[classify_error] 把「not signed in to …」当成明确主账号错误（另一服务没登录也标主账号失效）',
        "find": '    if _main_auth(lines) or _generic_auth(streams, obj):\n        return "auth"',
        "replace": '    if any(re.search(r"\\bnot signed in\\s+to\\b", line, re.I) for line in lines):\n        return "auth"\n    if _main_auth(lines) or _generic_auth(streams, obj):\n        return "auth"',
    },
    {
        "name": '[classify_error] 永远返回 other 不再识别认证错误',
        "find": '    if _main_auth(lines) or _generic_auth(streams, obj):\n        return "auth"\n    return "error" if warning or _ambiguous_401(streams, obj) else "other"',
        "replace": '    return "other"',
    },
    {
        "name": '[classify_error][0.5] 不看别的服务上下文（其通用认证错误也归到主账号）',
        "find": '    if _main_auth(lines) or _generic_auth(streams, obj):\n        return "auth"',
        "replace": '    if _main_auth(lines) or any(DIRECT_AUTH.fullmatch(line) for line in lines):\n        return "auth"',
    },
    {
        "name": '[classify_error][0.5] 别的服务上下文也掩盖明确点名主账号的认证错误',
        "find": '    if _main_auth(lines) or _generic_auth(streams, obj):\n        return "auth"',
        "replace": '    if (not any(OTHER_SERVICE.search(stream) for stream in streams) and _main_auth(lines)) or _generic_auth(streams, obj):\n        return "auth"',
    },
    {
        "name": '[login_status] 判已登录（in）时忽略非 0 退出码',
        "find": '    if r.returncode == 0 and len(found) == 1 and not (stderr_found - found) and not warning:',
        "replace": '    if len(found) == 1 and not (stderr_found - found) and not warning:',
    },
    {
        "name": '[login_status][0.5] 判已登录（in）时不要求输出里邮箱唯一（多个不同邮箱取第一个）',
        "find": '    if r.returncode == 0 and len(found) == 1 and not (stderr_found - found) and not warning:',
        "replace": '    if r.returncode == 0 and found and not (stderr_found - found) and not warning:',
    },
    {
        "name": '[login_status] 判未登录（out）时忽略错误文本（任意非零退出都判 out）',
        "find": '    if r.returncode != 0 and not (found or stderr_found) and (\n            _main_auth(lines) or _generic_auth((stdout, stderr), _auth_object(stdout), status=True)):',
        "replace": '    if r.returncode != 0:',
    },
    {
        "name": '[login_status] 永远不返回明确 out',
        "find": '    if r.returncode != 0 and not (found or stderr_found) and (\n            _main_auth(lines) or _generic_auth((stdout, stderr), _auth_object(stdout), status=True)):',
        "replace": '    if False and r.returncode != 0 and not (found or stderr_found) and (\n            _main_auth(lines) or _generic_auth((stdout, stderr), _auth_object(stdout), status=True)):',
    },
    {
        "name": '[login_status][0.5] 判未登录（out）时忽略退出码（0 也判 out）',
        "find": '    if r.returncode != 0 and not (found or stderr_found) and (\n            _main_auth(lines) or _generic_auth((stdout, stderr), _auth_object(stdout), status=True)):',
        "replace": '    if not (found or stderr_found) and (\n            _main_auth(lines) or _generic_auth((stdout, stderr), _auth_object(stdout), status=True)):',
    },
    {
        "name": '[login_status][0.5] 判未登录（out）时不排除别的服务（匹配到未登录字样就算主账号退出）',
        "find": '    if r.returncode != 0 and not (found or stderr_found) and (\n            _main_auth(lines) or _generic_auth((stdout, stderr), _auth_object(stdout), status=True)):',
        "replace": '    if r.returncode != 0 and not (found or stderr_found) and any(\n            re.search(r"\\bnot signed in\\b", line, re.I) for line in lines):',
    },
    {
        "name": "[query_usage] 退出码非 0 但 JSON 写 SUCCESS 时仍误判成功",
        "find": "    if not isinstance(d, dict) or d.get(\"status\") != \"SUCCESS\" or r.returncode != 0:",
        "replace": "    if not isinstance(d, dict) or d.get(\"status\") != \"SUCCESS\":",
    },
    {
        "name": "[query_usage] status 不是 SUCCESS 但退出码为 0 时仍误判成功",
        "find": "    if not isinstance(d, dict) or d.get(\"status\") != \"SUCCESS\" or r.returncode != 0:",
        "replace": "    if not isinstance(d, dict) or r.returncode != 0:",
    },
    {
        "name": "[query_usage] 返回空额度桶时跳过拦截算作成功",
        "find": "    if not buckets:\n        return Q(None, \"agy usage 没返回额度\", \"other\")",
        "replace": "    if False and not buckets:\n        return Q(None, \"agy usage 没返回额度\", \"other\")",
    },
    {
        "name": "[query_usage] _fail 在截短后文本上做错误分类，长输出中段认证错误丢失",
        "find": "    q = Q(None, shown or fallback, classify_error(full, stderr))",
        "replace": "    q = Q(None, shown or fallback, classify_error(shown, stderr))",
    },
    {
        "name": "[validate_config] 跳过未知配置项名称拦截",
        "find": "    if key not in CONFIG_DEFAULTS:\n        raise SwapError(f\"没有 {key} 这个配置项，可用的：{'、'.join(CONFIG_DEFAULTS)}\")",
        "replace": "    if False and key not in CONFIG_DEFAULTS:\n        raise SwapError(f\"没有 {key} 这个配置项，可用的：{'、'.join(CONFIG_DEFAULTS)}\")",
    },
    {
        "name": "[validate_config] 跳过 scope 枚举值校验",
        "find": "        if value not in (\"gemini\", \"all\"):\n            raise SwapError(\"scope 只能是 gemini 或 all\")",
        "replace": "        if False and value not in (\"gemini\", \"all\"):\n            raise SwapError(\"scope 只能是 gemini 或 all\")",
    },
    {
        "name": "[validate_config] 不拒绝布尔值 True/False（错当整数 1/0）",
        "find": "    if isinstance(value, bool) or not isinstance(value, int):",
        "replace": "    if not isinstance(value, int):",
    },
    {
        "name": "[validate_config] 数值范围校验闭区间改坏为开区间",
        "find": "    if not lo <= value <= hi:",
        "replace": "    if not lo < value < hi:",
    },
    {
        "name": "[validate_config] 跳过数值上下界范围校验",
        "find": "    if not lo <= value <= hi:\n        raise SwapError(f\"{key} 要在 {lo} 到 {hi} 之间\")",
        "replace": "    if False and not lo <= value <= hi:\n        raise SwapError(f\"{key} 要在 {lo} 到 {hi} 之间\")",
    },
    {
        "name": "[load_pool] 迁移旧池不认识文件时不留进 other_files 直接丢弃",
        "find": "        if strange:  # 旧版本收进来的、现在不认的文件：留着不丢，但永远不放回现场\n            a.setdefault(\"other_files\", {}).update(strange)",
        "replace": "        if strange:  # 旧版本收进来的、现在不认的文件：留着不丢，但永远不放回现场\n            pass",
    },
    {
        "name": "[load_pool] 迁移旧池不认识文件时不从 files 中过滤掉",
        "find": "            a[\"files\"] = {k: v for k, v in files.items() if k in KNOWN_FILES}",
        "replace": "            pass",
    },
    {
        "name": "[load_pool] 跳过池文件内容格式 _raw_bytes 校验",
        "find": "        if not isinstance(files, dict) or not all(isinstance(k, str) and _raw_bytes(v) is not None\n                                                  for k, v in files.items()):",
        "replace": "        if not isinstance(files, dict):",
    },
    {
        "name": '[load_pool][0.5] 不拒绝比当前 POOL_VERSION 更新的账号池格式版本',
        "find": '    if ver > POOL_VERSION:',
        "replace": '    if False and ver > POOL_VERSION:',
    },
    {
        "name": "[load_pool][0.5] 读取账号池时不调用 _clean_usage 清洗异常额度快照",
        "find": "        if \"usage\" in a:\n            a[\"usage\"] = _clean_usage(a[\"usage\"])",
        "replace": "        if False and \"usage\" in a:\n            a[\"usage\"] = _clean_usage(a[\"usage\"])",
    },
    {
        "name": '[save_pool] 覆写迁移后的旧池前不做 accounts.json.before-0.5.0-* 原样备份',
        "find": '    if pool.get("_migrated"):',
        "replace": '    if False and pool.get("_migrated"):',
    },
    {
        "name": "[save_pool] 存盘时不剔除内部下划线字段（把 _migrated 写进磁盘）",
        "find": "    clean = {k: v for k, v in pool.items() if not k.startswith(\"_\")}",
        "replace": "    clean = pool",
    },
    {
        "name": '[save_pool][0.5] 先另存旧池备份再检查新内容能否 JSON 序列化（序列化失败时白留备份）',
        "find": (
            '    try:  # 先确认新内容写得出来，再去另存旧文件，免得存不成还白留一份备份\n'
            '        text = json.dumps(clean, ensure_ascii=False, indent=2, allow_nan=False) + "\\n"\n'
            '        _validate_pool(json.loads(text), pool_path())\n'
            '    except (ValueError, RecursionError) as e:\n'
            '        raise SwapError(f"账号池里有存不了的内容（{e}），没保存") from e\n'
            + _UPGRADE
        ),
        "replace": (
            _UPGRADE +
            '    try:  # 先确认新内容写得出来，再去另存旧文件，免得存不成还白留一份备份\n'
            '        text = json.dumps(clean, ensure_ascii=False, indent=2, allow_nan=False) + "\\n"\n'
            '        _validate_pool(json.loads(text), pool_path())\n'
            '    except (ValueError, RecursionError) as e:\n'
            '        raise SwapError(f"账号池里有存不了的内容（{e}），没保存") from e\n'
        ),
    },
    # ==================================================================== 切换记录、分类、撤回、恢复
    {
        "name": "[clear_journal][审查M04][0.5] 删除切换记录整步包进 suppress(OSError)、也不再把目录落盘（删不掉也不吭声，记录还在却当成清掉了；断电后记录也可能重现）",
        "find": "    try:\n        os.unlink(journal_path())\n    except FileNotFoundError:\n        return\n    with contextlib.suppress(OSError):\n        _fsync_dir(data_dir())",
        "replace": "    with contextlib.suppress(OSError):\n        os.unlink(journal_path())",
    },
    {
        "name": "[load_journal] 切换记录 JSON 损坏时不抛 Unrecovered 而当作无记录",
        "find": '    except (ValueError, RecursionError) as e:\n        raise _BadJournal',
        "replace": '    except (ValueError, RecursionError) as e:\n        return None\n        raise _BadJournal',
    },
    {
        "name": '[load_journal][0.5] 跳过记录版本号 v 校验（放行旧版本或错误版本的切换记录）',
        "find": '    ok = (isinstance(j, dict) and type(j.get("v")) is int and j["v"] == JOURNAL_VERSION',
        "replace": '    ok = (isinstance(j, dict)',
    },
    {
        "name": '[load_journal][0.5] 跳过切换编号 id 校验（放行缺失或不是 16 位小写十六进制的 id）',
        "find": '          and isinstance(j.get("id"), str) and re.fullmatch(r"[0-9a-f]{16}", j["id"])\n',
        "replace": '',
    },
    {
        "name": '[load_journal][0.5] 跳过 started_at 时间校验（开始时间缺失或无效仍接受）',
        "find": '          and _parse_time(j.get("started_at")) is not None and "undo" not in j',
        "replace": '          and "undo" not in j',
    },
    {
        "name": "[load_journal][0.5] 跳过 target_email 字符串类型校验（非字符串或缺失时不再按契约抛 Unrecovered）",
        "find": "          and isinstance(j.get(\"target_email\"), str)\n          and _valid_files(j.get(\"before\")) and _valid_files(j.get(\"target_files\"))",
        "replace": "          and _valid_files(j.get(\"before\")) and _valid_files(j.get(\"target_files\"))",
    },
    {
        "name": "[load_journal][0.5] 跳过 before 的 _valid_files 校验（仅查 dict，放行非法路径、坏内容或超大文件）",
        "find": "          and _valid_files(j.get(\"before\")) and _valid_files(j.get(\"target_files\"))",
        "replace": "          and isinstance(j.get(\"before\"), dict) and _valid_files(j.get(\"target_files\"))",
    },
    {
        "name": "[load_journal][0.5] 跳过 target_files 的 _valid_files 校验（仅查 dict，放行非法路径、坏内容或超大文件）",
        "find": "          and _valid_files(j.get(\"before\")) and _valid_files(j.get(\"target_files\"))",
        "replace": "          and _valid_files(j.get(\"before\")) and isinstance(j.get(\"target_files\"), dict)",
    },
    {
        "name": "[load_journal] 跳过记录路径白名单 k in KNOWN_FILES 校验（放行 before/target_files 中的未知路径）",
        "find": "          and _valid_files(j.get(\"before\")) and _valid_files(j.get(\"target_files\"))",
        "replace": "          and all(isinstance(p, dict) and all(_valid_content(v) for v in p.values()) for p in (j.get(\"before\"), j.get(\"target_files\")))",
    },
    {
        "name": "[load_journal] 跳过记录文件内容格式与大小 _valid_content(v) 校验（放行畸形或超大内容）",
        "find": "          and _valid_files(j.get(\"before\")) and _valid_files(j.get(\"target_files\"))",
        "replace": "          and all(isinstance(p, dict) and all(k in KNOWN_FILES for k in p) for p in (j.get(\"before\"), j.get(\"target_files\")))",
    },
    {
        "name": "[load_journal][0.5] 跳过 target_files 必须是 target_email 单一登录的校验（放行无效、混杂或张冠李戴的目标登录）",
        "find": "              and is_login_of(j[\"target_files\"], j[\"target_email\"])\n",
        "replace": "",
    },
    {
        "name": "[load_journal][0.5] 跳过 before_state 与 before 实际状态一致性校验（放行内部自相矛盾的记录）",
        "find": "              and j.get(\"before_state\") == ident(j[\"before\"])[0]\n",
        "replace": "",
    },
    {
        "name": "[load_journal][审查M03] 强制要求 before 非空（把未登录状态下切换产生的合法记录误判为不合格）",
        "find": "          and _valid_files(j.get(\"before\")) and _valid_files(j.get(\"target_files\"))",
        "replace": "          and _valid_files(j.get(\"before\")) and bool(j[\"before\"]) and _valid_files(j.get(\"target_files\"))",
    },
    {
        "name": '[journal_committed][0.5] 池可确认时一律报已提交（没提交也跳过撤回）',
        "find": '    return pool.get("last_txn") == j["id"]',
        "replace": '    return True',
    },
    {
        "name": '[journal_committed][0.5] 池可确认时一律报未提交（已切成功的号会被撤回）',
        "find": '    return pool.get("last_txn") == j["id"]',
        "replace": '    return False',
    },
    {
        "name": "[live_kind][0.5] 忽略 skip 列表（把已确认被别的程序改过的令牌文件也纳入状态判断）",
        "find": "    present = [rel for rel in TOKEN_FILES if rel in cur and rel not in skip]",
        "replace": "    present = [rel for rel in TOKEN_FILES if rel in cur]",
    },
    {
        "name": "[live_kind] 现场无令牌文件时跳过 none 判定（空集合落入 half 导致撤回强行恢复旧号）",
        "find": "    present = [rel for rel in TOKEN_FILES if rel in cur and rel not in skip]\n    if not present:\n        return \"none\"",
        "replace": "    present = [rel for rel in TOKEN_FILES if rel in cur and rel not in skip]\n    if False and not present:\n        return \"none\"",
    },
    {
        "name": "[live_kind][0.5] 切换前后令牌共用记号时仍按代次分类（绕过碰过的文件必须逐字节比对的分支）",
        "find": "    if b_secrets & t_secrets:\n        return \"unknown\"  # 切换前后是同一个记号：分不清哪个文件算哪边的",
        "replace": "    if False and b_secrets & t_secrets:\n        return \"unknown\"  # 切换前后是同一个记号：分不清哪个文件算哪边的",
    },
    {
        "name": "[live_kind][0.5] 判 other 时不再要求 ident == ok（把解析不了或双号混杂的第三方令牌误判为 other）",
        "find": "        return \"other\" if ident(cur)[0] == \"ok\" else \"unknown\"",
        "replace": "        return \"other\"",
    },
    {
        "name": "[live_kind] 混入单个第三方令牌时不判 unknown 而误判为纯 other（放任半截切换直接清记录）",
        "find": "    if \"x\" in sides:\n        return \"unknown\"",
        "replace": "    if \"x\" in sides:\n        return \"other\"",
    },
    {
        "name": "[live_kind][0.5] 混入第三方令牌时跳过 unknown 保护（落入 half 导致撤回覆盖现场）",
        "find": "    if \"x\" in sides:\n        return \"unknown\"",
        "replace": "    if False and \"x\" in sides:\n        return \"unknown\"",
    },
    {
        "name": "[live_kind] 切了一半（before 与 target 混着）时误判为 before（recover 把混着的令牌说成切换前那次登录）",
        "find": "    return {\"b\": \"before\", \"t\": \"target\"}[sides.pop()] if len(sides) == 1 else \"half\"",
        "replace": "    return \"before\" if \"b\" in sides else \"target\"",
    },
    {
        "name": "[live_kind] 完整目标登录不再判为 target（recover 把完整目标说成切了一半）",
        "find": "    return {\"b\": \"before\", \"t\": \"target\"}[sides.pop()] if len(sides) == 1 else \"half\"",
        "replace": "    return \"before\" if sides == {\"b\"} else \"half\"",
    },
    {
        "name": "[_rollback][0.5] 现场登录文件读不全时仍继续撤回覆盖",
        "find": "    cur = snapshot()\n    if cur.problems:\n        return Out(\"stuck\", f\"现在登录文件读不完整（{'；'.join(cur.problems)}），没敢动；切换记录留在 {journal_path()}\")",
        "replace": "    cur = snapshot()\n    if False and cur.problems:\n        return Out(\"stuck\", f\"现在登录文件读不完整（{'；'.join(cur.problems)}），没敢动；切换记录留在 {journal_path()}\")",
    },
    {
        "name": "[_rollback][0.5] 现场混入认不准的登录（unknown）时不卡住而继续撤回覆盖",
        "find": '    if kind == "unknown":\n        _hold(j, "混着认不准的登录文件", cur.files, KNOWN_FILES)',
        "replace": '    if False and kind == "unknown":\n        _hold(j, "混着认不准的登录文件", cur.files, KNOWN_FILES)',
    },
    {
        "name": "[_rollback][0.5] 现场已退出登录（none）时不直接了结而强行写回切换前旧号",
        "find": "    if kind in (\"none\", \"other\"):",
        "replace": "    if kind == \"other\":",
    },
    {
        "name": "[_rollback][0.5] 现场已换成第三方登录（other）时不直接了结而强行撤回覆盖",
        "find": "    if kind in (\"none\", \"other\"):",
        "replace": "    if kind == \"none\":",
    },
    {
        "name": "[_rollback][0.5] 光凭令牌是切换前那次登录就提前了结（没核对逐文件内容，已经放进去的文件留在现场）",
        "find": '    if cur.files == before:\n        clear_journal()',
        "replace": '    if cur.files == before or (not skip and live_kind(cur.files, before, target) == "before"):\n        clear_journal()',
    },
    {
        "name": "[_rollback][0.5] 目标或一半令牌仍在时，碰过的附属文件既非切换前也非目标或 seen 却照撤覆盖",
        "find": '    for rel in AUX_FILES:\n        if rel not in touched:\n            continue  # 不自动改写；仍由 check_group 检查撤回后会跟着哪个登录。\n        c, old = cur.files.get(rel), before.get(rel)\n        if c == old:\n            continue\n        if ours(rel):\n            ops.append((rel, old))\n        else:\n            unsure.append(rel)\n',
        "replace": '    for rel in AUX_FILES:\n        if rel not in touched:\n            continue  # 不自动改写；仍由 check_group 检查撤回后会跟着哪个登录。\n        c, old = cur.files.get(rel), before.get(rel)\n        if c == old:\n            continue\n        if ours(rel):\n            ops.append((rel, old))\n        elif kind == "before":\n            unsure.append(rel)\n        else:\n            ops.append((rel, old))\n',
    },
    {
        "name": "[_rollback][0.5] 撤回附属文件时不认 seen（目标登录期间 agy 自己改过的附属文件误判为分不清而卡住）",
        "find": '    for rel in AUX_FILES:\n        if rel not in touched:\n            continue  # 不自动改写；仍由 check_group 检查撤回后会跟着哪个登录。\n        c, old = cur.files.get(rel), before.get(rel)\n        if c == old:\n            continue\n        if ours(rel):\n            ops.append((rel, old))\n        else:\n            unsure.append(rel)\n',
        "replace": "    for rel in AUX_FILES:\n        if rel not in touched:\n            continue  # 不自动改写；仍由 check_group 检查撤回后会跟着哪个登录。\n        c, old = cur.files.get(rel), before.get(rel)\n        if c == old:\n            continue\n        if c == target.get(rel):\n            ops.append((rel, old))\n        else:\n            unsure.append(rel)\n",
    },
    {
        "name": "[_rollback][0.5] 撤回令牌时不保留现场的切换前登录（会拿旧快照盖掉或删掉它刚更新的令牌）",
        "find": "        if c is not None and _secret(c) in b_secrets:\n            continue  # 现场这个文件是切换前那次登录的（可能比快照新）：留着",
        "replace": "        if False and c is not None and _secret(c) in b_secrets:\n            continue  # 现场这个文件是切换前那次登录的（可能比快照新）：留着",
    },
    {
        "name": "[_rollback][0.5] 撤回时漏掉 removals（切换前不存在的目标令牌文件不被拿走而残留在现场）",
        "find": "    ops += removals",
        "replace": "    pass",
    },
    {
        "name": "[_rollback][0.5] 撤回顺序颠倒为先令牌后附属文件（中途断掉或并发冲突时会残留目标附属文件）",
        "find": "    ops += removals\n    done = [",
        "replace": "    ops = [op for op in ops if op[0] in TOKEN_FILES] + removals + [op for op in ops if op[0] in AUX_FILES]\n    done = [",
    },
    {
        "name": "[_rollback][0.5] 撤回写入前不带 expect 并发核对（会覆盖并发修改过的现场登录文件）",
        "find": "                _run_ops(home(), [(rel, content)], expect=cur.files)",
        "replace": "                _run_ops(home(), [(rel, content)], expect=None)",
    },
    {
        "name": "[_rollback][历史#02] 恢复后核对由完整文件相等降为只比登录记号（忽略附属文件与令牌内容差异）",
        "find": '        if after.problems or after.files != expected:',
        "replace": '        if after.problems or login_key(after.files) != login_key(expected):',
    },
    {
        "name": "[_rollback] 恢复后核对忽略 after.problems（现场残留不可读文件仍清记录并称已恢复）",
        "find": '        if after.problems or after.files != expected:',
        "replace": '        if after.files != expected:',
    },
    {
        "name": "[_rollback][0.5] 撤回做完完全跳过结果核对（文件不符或读不全也清记录称已恢复）",
        "find": '        if after.problems or after.files != expected:',
        "replace": '        if False and (after.problems or after.files != expected):',
    },
    {
        "name": "[_rollback][审查M05][0.5] 撤回核对成功后不清切换记录（遗留记录阻塞后续切换并触发重复恢复）",
        "find": "    after = run(ops)\n    if isinstance(after, Out):\n        return after\n    clear_journal()",
        "replace": "    after = run(ops)\n    if isinstance(after, Out):\n        return after",
    },
    {
        "name": "[_rollback][0.5] 撤回用了 skip 时仍报 restored 而非 settled（隐瞒存在被别的程序改过而未恢复的文件）",
        "find": "    if skip:\n        return settled(\"已把这次放进去的撤掉\" if ops else \"现场没有这次切换放进去的东西\", after)",
        "replace": "    if skip:\n        return settled(\"已把这次放进去的撤掉\" if ops else \"现场没有这次切换放进去的东西\", after)._replace(kind=\"restored\")",
    },
    {
        "name": '[recover_journal][0.5] 判出已提交也不走收尾分支（可确认的记录一律按未提交撤回）',
        "find": ('    if journal_committed(j):\n'
                  '        _finish_committed(j, say)\n'
                  '        return'),
        "replace": '    journal_committed(j)',
    },
    {
        "name": '[recover_journal][0.5] 已提交分支里仍调用 _rollback 撤回现场（嘴上称已做完、实际把已切成的号撤回旧号）',
        "find": ('    if journal_committed(j):\n'
                  '        _finish_committed(j, say)\n'
                  '        return'),
        "replace": ('    if journal_committed(j):\n'
                     '        _rollback(j)\n'
                     '        _finish_committed(j, say)\n'
                     '        return'),
    },
    {
        "name": "[recover_journal][0.5] 撤回卡住（stuck）时不抛 Unrecovered 而继续往下执行",
        "find": "    if out.kind == \"stuck\":\n        raise Unrecovered(line + \"用 `agyswap recover` 看情况、人工了结\")",
        "replace": "    if False and out.kind == \"stuck\":\n        raise Unrecovered(line + \"用 `agyswap recover` 看情况、人工了结\")",
    },
    {
        "name": "[cmd_recover][0.5] --restore 恢复前不带 expect 并发核对（另存期间现场被改也不拦而强行覆盖）",
        "find": "                apply_exact(home(), before, expect=cur.files)",
        "replace": "                apply_exact(home(), before)",
    },
    {
        "name": "[cmd_recover][审查M06][0.5] --restore 跳过恢复结果核对（文件不符或读不全时仍清记录并称已恢复）",
        "find": '            after = snapshot()\n            if after.problems or after.files != before:',
        "replace": '            after = snapshot()\n            if False and (after.problems or after.files != before):',
    },
    {
        "name": '[cmd_recover][0.5] 忽略已提交结论（对已提交记录用 --restore 仍会覆盖已切成的号）',
        "find": '        if committed:\n            warning = ',
        "replace": '        if False and committed:\n            warning = ',
    },
    {
        "name": "[cmd_recover][_keep_aside][0.5] 坏记录留存改为按秒固定文件名（同一秒内连留两份会互相覆盖）",
        "find": '    kept = _publish_backup(f"{prefix}{stamp}-", raw)',
        "replace": '    kept = os.path.join(data_dir(), f"{prefix}{stamp}")\n    atomic_write(kept, raw)',
    },
    {
        "name": "[cmd_recover][审查M07][0.5] 损坏记录改名留存后立即清空保留文件（丢失故障现场内容）",
        "find": '            kept = _keep_aside(journal_path(), "switch-journal.json.bad-", e.raw)',
        "replace": '            kept = _keep_aside(journal_path(), "switch-journal.json.bad-", e.raw)\n            open(kept, "wb").close()',
    },
    # ==================================================================== 切号主流程
    {
        "name": '[do_switch] 已有未了结切换记录时仍允许启动新切换',
        "find": ('    if load_journal() is not None:\n'
                  '        raise Unrecovered("有一次切换还没了结，先不做新的切换")'),
        "replace": ('    if load_journal() is not None and False:\n'
                     '        raise Unrecovered("有一次切换还没了结，先不做新的切换")'),
    },
    {
        "name": "[do_switch] 跳过目标记录 record_ok 校验直接切换",
        "find": "    if not record_ok(target):\n        raise Rejected(f\"池里 #{idx + 1} {temail}",
        "replace": "    if False and not record_ok(target):\n        raise Rejected(f\"池里 #{idx + 1} {temail}",
    },
    {
        "name": "[do_switch] 切走前安置原号时去掉冲突与记录校验保护（冲突登录或坏记录不再走备份分流，误进查额度与入池分支）",
        "find": "    if state == \"ok\" and not dropped and (\n            cur < 0 or (cur != idx and record_ok(rec) and same_login(rec[\"files\"], before))):",
        "replace": "    if state == \"ok\" and not dropped:",
    },
    {
        'name': '[do_switch] 切走前查额度期间现场变了仍不放弃切换',
        'find': '        if again is None:\n            if rec is not None:',
        'replace': '        again = again or before\n        if again is None:\n            if rec is not None:',
    },
    {
        'name': '[do_switch][历史#17] 切走前验证成功后不把原号最新文件写回池',
        'find': '            record_check(rec, q, files=take, observed=again)',
        'replace': '            record_check(rec, q, observed=again)',
    },
    {
        'name': '[do_switch] 切走前未入池原号无法验证时仍直接收进池而不备份',
        'find': ('        if cur < 0 and q.usage:\n'
         '            acc = new_account(active, {r: again[r] for r in TOKEN_FILES if r in again})\n'
         '            record_check(acc, q, files=acc["files"])'),
        'replace': ('        if cur < 0:\n'
         '            acc = new_account(active, {r: again[r] for r in TOKEN_FILES if r in again})\n'
         '            record_check(acc, q, files=acc["files"] if q.usage else None)'),
    },
    {
        "name": '[do_switch] 切走前忽略 outgoing_check 放弃指令',
        "find": '    if reason:\n        raise Aborted(reason)',
        "replace": '    if False and reason:\n        raise Aborted(reason)',
    },
    {
        "name": "[do_switch] 写切换记录前跳过第一次现场未变检查",
        "find": "            if not unchanged():\n                raise Aborted(\"agy 的登录刚被别的程序改了，这次没切\")\n            write_journal(journal)\n",
        "replace": "            if False and not unchanged():\n                raise Aborted(\"agy 的登录刚被别的程序改了，这次没切\")\n            write_journal(journal)\n",
    },
    {
        "name": '[do_switch][历史#01] 把切换记录首次落盘推迟到所有文件放完后（中途被杀就没有记录可撤回）',
        "find": ('    try:\n'
                 '        # 写记录之前、之后各看一眼现场，变了就不动\n'
                 '        with (gate() if gate else contextlib.nullcontext()):\n'
                 '            if not unchanged():\n'
                 '                raise Aborted("agy 的登录刚被别的程序改了，这次没切")\n'
                 '            write_journal(journal)\n'
                 '        if not unchanged():\n'
                 '            clear_journal()\n'
                 '            raise Aborted("agy 的登录刚被别的程序改了，这次没切")\n'
                 '        for i, op in enumerate(plan):\n'
                 '            # 磁盘先记意图，本进程到写成才前进。replace 成功而目录同步失败时，也要纠正磁盘进度。\n'
                 '            try:\n'
                 '                write_journal(dict(journal, step=i + 1))\n'
                 '            except BaseException:\n'
                 '                with contextlib.suppress(OSError):\n'
                 '                    write_journal(journal)\n'
                 '                raise\n'
                 '            journal["step"] = i + 1\n'
                 '            _run_ops(home(), [op], expect=before)\n'),
        "replace": ('    try:\n'
                    '        # 写记录之前、之后各看一眼现场，变了就不动\n'
                    '        with (gate() if gate else contextlib.nullcontext()):\n'
                    '            if not unchanged():\n'
                    '                raise Aborted("agy 的登录刚被别的程序改了，这次没切")\n'
                    '        if not unchanged():\n'
                    '            raise Aborted("agy 的登录刚被别的程序改了，这次没切")\n'
                    '        for i, op in enumerate(plan):\n'
                    '            journal["step"] = i + 1\n'
                    '            _run_ops(home(), [op], expect=before)\n'),
    },
    {
        "name": "[do_switch] 写切换记录后跳过第二次现场未变检查",
        "find": "            write_journal(journal)\n        if not unchanged():\n            clear_journal()\n            raise Aborted(\"agy 的登录刚被别的程序改了，这次没切\")",
        "replace": "            write_journal(journal)\n        if False and not unchanged():\n            clear_journal()\n            raise Aborted(\"agy 的登录刚被别的程序改了，这次没切\")",
    },
    {
        "name": "[do_switch] 撤回恢复卡住（stuck）时不抛 Unrecovered",
        "find": "        if out.kind == \"stuck\":\n            raise Unrecovered(f\"切到 #{idx + 1} {temail} 没成{because}，而且{out.msg}。\"",
        "replace": "        if False and out.kind == \"stuck\":\n            raise Unrecovered(f\"切到 #{idx + 1} {temail} 没成{because}，而且{out.msg}。\"",
    },
    {
        "name": "[do_switch] 验证并发冲突不再按 Aborted 处理（撤回仍为 restored 时错记到目标头上并抛 Rejected）",
        "find": "        if vf.concurrent or out.kind != \"restored\":\n            raise Aborted(f\"切到 #{idx + 1} {temail} 没成（{vf.reason}），{out.msg}。\") from None",
        "replace": "        if out.kind != \"restored\":\n            raise Aborted(f\"切到 #{idx + 1} {temail} 没成（{vf.reason}），{out.msg}。\") from None",
    },
    {
        "name": "[do_switch] 在 save_pool 提交记账之前就提前清除切换记录",
        "find": "        pool[\"last_switch_at\"] = now_iso()\n        pool[\"last_txn\"] = journal[\"id\"]\n        save_pool(pool)\n    except Aborted:",
        "replace": "        clear_journal()\n        pool[\"last_switch_at\"] = now_iso()\n        pool[\"last_txn\"] = journal[\"id\"]\n        save_pool(pool)\n    except Aborted:",
    },
    {
        "name": '[do_switch][历史#06] 切换成功提交后不清除切换记录',
        "find": ('            try:\n'
                  '                clear_journal()\n'
                  '            except OSError as e:\n'
                  '                say(f"切换记录没清掉（{e.strerror or e}），不影响这次切换，下次运行会清。")'),
        "replace": ('            try:\n'
                     '                pass\n'
                     '            except OSError as e:\n'
                     '                say(f"切换记录没清掉（{e.strerror or e}），不影响这次切换，下次运行会清。")'),
    },
    {
        "name": '[do_switch][历史#03] 目标最终核对只看邮箱，不看登录代次',
        "find": '            final = _same_live(tfiles, temail)\n',
        "replace": '            s_end = snapshot()\n            final = s_end.files if not s_end.problems and (ident(s_end.files)[1] or "").lower() == temail.lower() else None\n',
    },
    {
        'name': '[do_switch][审查M08] 切走前不再把验证成功的未入池原号存进账号池（一律改走备份）',
        'find': '        if cur < 0 and q.usage:\n            acc = new_account',
        'replace': '        if False and cur < 0 and q.usage:\n            acc = new_account',
    },
    {
        'name': '[do_switch][审查M09][0.5] 切走前原号没验证成仍把现场文件覆盖进池',
        'find': ('            if not stable:\n'
         '                save_pool(pool)\n'
         '            elif again != _canonical_files(rec["files"]):'),
        'replace': ('            if not q.usage:\n'
         '                rec["files"] = dict(again)\n'
         '            if not stable:\n'
         '                save_pool(pool)\n'
         '            elif again != _canonical_files(rec["files"]):'),
    },
    {
        'name': '[do_switch][审查M10] 目标验证后仍把切前旧文件 tfiles 记入池，丢弃验证后最新文件 post',
        'find': '        take = _live_files_for_pool(target, tfiles, post, migrate=False) if q.usage else None',
        'replace': '        take = target["files"] if q.usage else None',
    },
    {
        "name": '[do_switch][审查M11] 正向放入遇并发冲突（_Changed）时不撤回已写文件，直接清记录',
        "find": '        out = undo(skip=(c.rel,), why=f"{c.rel} 刚被别的程序改了，这次没切，该文件没动")\n',
        "replace": '        clear_journal()\n        out = Out("settled", "未撤回")\n',
    },
    {
        "name": "[do_switch][审查M12] 目标验证失败撤回后把 Rejected 错抛为 Aborted（阻断后续候选切换）",
        "find": '        hint = "这个号可能要重新 `agyswap add` 登录。" if vf.broken else ""\n        raise Rejected(f"切到 #{idx + 1} {temail} 没成（{vf.reason}），{out.msg}。{hint}", journal) from None',
        "replace": "        hint = \"这个号可能要重新 `agyswap add` 登录。\" if vf.broken else \"\"\n        raise Aborted(f\"切到 #{idx + 1} {temail} 没成（{vf.reason}），{out.msg}。{hint}\") from None",
    },
    {
        "name": "[do_switch][0.5] 忽略 dropped 标记（切走刚被 rm 删出池的号时又顺手收回池）",
        "find": "    dropped = state == \"ok\" and cur < 0 and _mark(before) in pool.get(\"unmanaged\", [])",
        "replace": "    dropped = False",
    },
    {
        "name": "[do_switch][0.5] 切走前原号没验证成且现场与池不同时不留备份",
        "find": '    if unadopted and not reason:',
        "replace": '    if unadopted and not reason and q.usage:',
    },
    {
        "name": '[do_switch][0.5] 安置原号时先输出「已存为」等提示再调用 save_pool 存盘',
        "find": '    save_pool(pool)\n    for m in told:\n        say(m)',
        "replace": '    for m in told:\n        say(m)\n    save_pool(pool)',
    },
    {
        "name": "[do_switch][0.5] 写切换记录时不进入 gate 关口上下文（跳过切前最后暂停拦截）",
        "find": "    with (gate() if gate else contextlib.nullcontext()):",
        "replace": "    with contextlib.nullcontext():",
    },
    {
        "name": "[do_switch][0.5] 提交落盘时不写入 pool['last_txn']（崩溃恢复时无法认出已提交）",
        "find": "        pool[\"last_switch_at\"] = now_iso()\n        pool[\"last_txn\"] = journal[\"id\"]\n        save_pool(pool)",
        "replace": "        pool[\"last_switch_at\"] = now_iso()\n        save_pool(pool)",
    },
    {
        "name": "[do_switch][0.5] 异常收尾时不检查磁盘是否已提交，一律执行撤回",
        "find": "        try:\n            done = journal_committed(journal)\n        except Exception as e2:  # noqa: BLE001",
        "replace": "        try:\n            done = False\n        except Exception as e2:  # noqa: BLE001",
    },
    {
        "name": '[do_switch][0.5] 正向并发冲突（_Changed）撤回时不传 skip=(c.rel,)（可能碰触或误判外部已改文件）',
        "find": '        out = undo(skip=(c.rel,), why=f"{c.rel} 刚被别的程序改了，这次没切，该文件没动")\n',
        "replace": '        out = undo(why=f"{c.rel} 刚被别的程序改了，这次没切，该文件没动")\n',
    },
    {
        "name": "[do_switch][0.5] 验证失败撤回结果非 restored 时不抛 Aborted，仍继续记账并抛 Rejected",
        "find": "        if vf.concurrent or out.kind != \"restored\":\n            raise Aborted(f\"切到 #{idx + 1} {temail} 没成（{vf.reason}），{out.msg}。\") from None",
        "replace": "        if vf.concurrent:\n            raise Aborted(f\"切到 #{idx + 1} {temail} 没成（{vf.reason}），{out.msg}。\") from None",
    },
    {
        "name": '[do_switch][0.5] 目标被拒结果 save_pool 存盘失败时吞掉异常继续抛 Rejected，不抛 Aborted 中止',
        "find": '        except Exception as e:  # noqa: BLE001 —— 已撤回，不再动现场；即便 replace 成了，也可能在目录落盘时报错。\n            try:\n                disk = load_pool()\n            except (OSError, SwapError) as e2:\n                detail = f"读不回账号池（{e2}），不能确认这次的结果有没有记上"\n            except BaseException:\n                _switch_notice.set(None)\n                say(f"切到 #{idx + 1} {temail} 没成（{vf.reason}），{out.msg}；"\n                    "确认拒绝结果有没有记进账号池时被打断。")\n                raise\n            else:\n                j = find_index(disk, temail)\n                if j >= 0 and disk["accounts"][j] == target:\n                    detail = "读回账号池时，这次要记的结果已经在池里，但写入报了错"\n                else:\n                    detail = "没能把这次的结果记进账号池"\n            raise Aborted(f"切到 #{idx + 1} {temail} 没成（{vf.reason}），{out.msg}；"\n                          f"{detail}（{e}），这次到此为止。") from None',
        "replace": ('        except Exception:\n'
                     '            pass'),
    },
    {
        "name": '[do_switch][0.5] 已提交后清理切换记录遇 OSError 时重新抛出异常（把成功切换当失败）',
        "find": ('            try:\n'
                  '                clear_journal()\n'
                  '            except OSError as e:\n'
                  '                say(f"切换记录没清掉（{e.strerror or e}），不影响这次切换，下次运行会清。")'),
        "replace": '            clear_journal()',
    },
    {
        "name": '[do_switch][0.5] 切换收尾完全跳过最后一次现场核对（被改走仍报告成功）',
        "find": '            final = _same_live(tfiles, temail)\n',
        "replace": '            final = post\n',
    },
    {
        "name": '[_verify_target][0.5] login_status 返回后不先核对现场身份（被别的程序改走后仍把结果记到目标头上）',
        "find": '    status = still()\n',
        "replace": '    status = seen["files"]\n',
    },
    {
        "name": "[_verify_target] login_status 返回 out 时不标记目标 broken",
        "find": "    if st == \"out\":\n        raise _VerifyFailed(last or \"agy 说没登录\", broken=True)",
        "replace": "    if st == \"out\":\n        raise _VerifyFailed(last or \"agy 说没登录\", broken=False)",
    },
    {
        "name": "[_verify_target] login_status 返回 error 时跳过拦截继续查额度",
        "find": "    if st != \"in\":\n        raise _VerifyFailed(f\"没法确认 agy 认不认这个登录（{last}）\")",
        "replace": "    if False and st != \"in\":\n        raise _VerifyFailed(f\"没法确认 agy 认不认这个登录（{last}）\")",
    },
    {
        "name": "[_verify_target][历史#04] 完全跳过 login_status 返回邮箱与目标邮箱的比较",
        "find": "    if st_email.lower() != temail.lower():\n        raise _VerifyFailed(f\"agy 认成了 {st_email}\")",
        "replace": "    if False and st_email.lower() != temail.lower():\n        raise _VerifyFailed(f\"agy 认成了 {st_email}\")",
    },
    {
        "name": "[_verify_target] query_usage 返回后不核对现场身份",
        "find": "    q = query_usage()\n    post = still()",
        "replace": "    q = query_usage()\n    post = tfiles",
    },
    {
        "name": "[_verify_target] 目标查额度认证失败时跳过拦截允许切过去",
        "find": "    if q.kind in (\"auth\", \"error\"):\n        raise _VerifyFailed(q.err, broken=q.kind == \"auth\")",
        "replace": "    if q.kind == \"error\":\n        raise _VerifyFailed(q.err, broken=False)",
    },
    {
        "name": "[_verify_target] 跳过 accept 回调验收目标额度",
        "find": "    reason = accept(q) if accept is not None else None\n    if reason:\n        raise _VerifyFailed(reason, q=q)",
        "replace": "    reason = accept(q) if accept is not None else None\n    if False and reason:\n        raise _VerifyFailed(reason, q=q)",
    },
    {
        "name": "[_verify_target][0.5] 核对现场后不更新 seen['files']（撤回时认不出验证期间 agy 自己改过的附属文件）",
        "find": '        if started:\n            seen["files"] = post\n',
        "replace": '        if started:\n            pass\n',
    },
    {
        "name": "[Live][0.5] conflict 判断去掉 record_ok(rec) 校验（池里坏记录仍被当成受管现场）",
        "find": "        self.conflict = rec is not None and not (record_ok(rec) and same_login(rec[\"files\"], self.snap.files))",
        "replace": "        self.conflict = rec is not None and not same_login(rec[\"files\"], self.snap.files)",
    },
    {
        "name": "[Live][0.5] dropped 永远为假（不再识别已被 rm 删出池的当前登录）",
        "find": "        self.dropped = (self.state == \"ok\" and self.idx < 0\n                        and _mark(self.snap.files) in pool.get(\"unmanaged\", []))",
        "replace": "        self.dropped = False",
    },
    # ==================================================================== 各个命令和自动切换
    {
        "name": "[_import_login] 跳过 login_status 返回邮箱与登录文件邮箱核对",
        "find": "        if st != \"in\" or e2.lower() != email.lower():",
        "replace": "        if st != \"in\":",
    },
    {
        "name": "[_import_login] 验证期间临时目录读不全（snap.problems）仍允许入池",
        "find": "            got = _iso_same(iso, email, files)",
        "replace": "            _s = snapshot(iso.path)\n            got = _s.files if is_login_of(_s.files, email, like=files) else None",
    },
    {
        "name": "[_import_login] 验证期间临时目录登录身份变化仍允许入池",
        "find": "            got = _iso_same(iso, email, files)",
        "replace": "            _s = snapshot(iso.path)\n            got = _s.files if not _s.problems else None",
    },
    {
        "name": '[_import_login] 只拦认证失败（网络等未查成时继续走入池流程）',
        "find": ('        if not q.usage:\n'
                  '            iso.keep = got != files  # 明确没验证成，也只能删和来源一样的副本\n'
                  '            if q.kind == "auth":\n'
                  '                raise SwapError(f"新登录查额度被拒（{q.err}），没存进池里")'),
        "replace": ('        if q.kind == "auth":\n'
                     '            iso.keep = got != files  # 明确没验证成，也只能删和来源一样的副本\n'
                     '            if q.kind == "auth":\n'
                     '                raise SwapError(f"新登录查额度被拒（{q.err}），没存进池里")'),
    },
    {
        "name": "[_import_login] 新登录替换已有同邮箱账号时不备份旧登录、不重置状态",
        "find": "                if not (record_ok(acc) and same_login(acc[\"files\"], files)):\n                    bak = backup_account(acc, f\"被新登录替换下来的 {email}\")",
        "replace": "                if False and not (record_ok(acc) and same_login(acc[\"files\"], files)):\n                    bak = backup_account(acc, f\"被新登录替换下来的 {email}\")",
    },
    {
        "name": "[_import_login] 导入入池前跳过 recover_journal 恢复未了结记录",
        "find": "        with pool_lock():\n            recover_journal(print)\n            pool = load_pool()\n            i = find_index(pool, email)",
        "replace": "        with pool_lock():\n            pool = load_pool()\n            i = find_index(pool, email)",
    },
    {
        "name": '[_import_login] 验证前撤掉 iso.keep（入池存盘失败时不保留隔离副本）',
        "find": ('    with contextlib.ExitStack() as notices, isolated_home(files) as iso:\n'
                  '        iso.protect()  # 从这里起 agy 可能刷新令牌：存好之前出任何意外，这个目录都留着'),
        "replace": ('    with contextlib.ExitStack() as notices, isolated_home(files) as iso:\n'
                     '        iso.protect()  # 从这里起 agy 可能刷新令牌：存好之前出任何意外，这个目录都留着\n'
                     '        iso.keep = False'),
    },
    {
        "name": '[cmd_add][历史#14] 导入来源目录时跳过 got.problems 检查',
        "find": ('    if args.from_dir is not None:\n'
                  '        if got.problems:\n'
                  '            raise SwapError(f"{src} 里的登录文件读不完整：" + "；".join(got.problems))'),
        "replace": ('    if args.from_dir is not None:\n'
                     '        if False and got.problems:\n'
                     '            raise SwapError(f"{src} 里的登录文件读不完整：" + "；".join(got.problems))'),
    },
    {
        "name": "[_import_login][审查M15][0.5] 去掉对 login_status 非 in 状态的拒绝，未登录或未知状态仍继续验证",
        "find": "        if st != \"in\" or e2.lower() != email.lower():",
        "replace": "        if e2 is not None and e2.lower() != email.lower():",
    },
    {
        "name": '[_import_login][审查M16] 验证后丢弃隔离目录中刷新过的文件，仍把旧登录文件存进池',
        "find": '        files = got  # 验证时 agy 可能刷新了令牌，存验证过的这一份\n',
        "replace": '',
    },
    {
        "name": '[_import_login][0.5] 去掉 login_status 之后的 same() 核对，临时目录变化时仍直接解读状态',
        "find": ('        st, e2, out = login_status(iso.path)\n'
                  '        got = same()'),
        "replace": ('        st, e2, out = login_status(iso.path)\n'
                     '        got = files'),
    },
    {
        "name": "[_import_login][0.5] 新登录入池时不调 forget_unmanaged，曾被删的同次登录仍残留 unmanaged 记号",
        "find": "            forget_unmanaged(pool, files)\n            save_pool(pool)\n        iso.keep = False",
        "replace": "            save_pool(pool)\n        iso.keep = False",
    },
    {
        "name": "[cmd_save] 现场附属文件读不全（snap.problems）时仍继续保存",
        "find": "        if live.snap.problems or live.state != \"ok\":",
        "replace": "        if live.state != \"ok\":",
    },
    {
        'name': '[cmd_save] 查额度期间现场登录变化仍继续写入账号池',
        'find': '        files = _same_live(live.snap.files, live.email)\n        after_changes',
        'replace': '        files = _same_live(live.snap.files, live.email) or live.snap.files\n        after_changes',
    },
    {
        "name": "[cmd_save] 冲突的失效登录错误地把池里原来的好登录标为 broken",
        "find": "            if live.idx >= 0 and not live.conflict:\n                record_check(pool[\"accounts\"][live.idx], q, observed=files)",
        "replace": "            if live.idx >= 0:\n                record_check(pool[\"accounts\"][live.idx], q)",
    },
    {
        "name": "[cmd_save][历史#16] 冲突登录认证失败时放行覆盖池里记录",
        "find": "        if q.kind == \"auth\":\n            if live.idx >= 0 and not live.conflict:\n                record_check(pool[\"accounts\"][live.idx], q, observed=files)\n                save_pool(pool)\n            raise SwapError(f\"现在这份登录查额度被拒（{q.err}），看起来已经失效，没存。重新登录用 `agyswap add`{skipped}\")\n        if not q.usage:",
        "replace": "        if q.kind == \"auth\" and not live.conflict:\n            if live.idx >= 0:\n                record_check(pool[\"accounts\"][live.idx], q)\n                save_pool(pool)\n            raise SwapError(f\"现在这份登录查额度被拒（{q.err}），看起来已经失效，没存。重新登录用 `agyswap add`{skipped}\")\n        if not q.usage and not live.conflict:",
    },
    {
        "name": "[cmd_save] 网络失败无法验证时仍允许存入账号池",
        "find": "        if not q.usage:\n            raise SwapError(f\"没法确认现在这份登录能用（{q.err}），没存；网络好了再试{skipped}\")",
        "replace": "        if False and not q.usage:\n            raise SwapError(f\"没法确认现在这份登录能用（{q.err}），没存；网络好了再试{skipped}\")",
    },
    {
        "name": "[cmd_save][历史#15] 冲突登录验证通过后跳过 replace_login 与旧登录备份",
        "find": "        elif not live.conflict:\n            acc = pool[\"accounts\"][live.idx]",
        "replace": "        elif True:\n            acc = pool[\"accounts\"][live.idx]",
    },
    {
        "name": "[cmd_save][审查M14] 保存当前号前跳过 recover_journal 恢复未了结的切换记录",
        "find": "def cmd_save(args) -> int:\n    cleanup_stale()\n    with pool_lock():\n        recover_journal(print)\n        pool = load_pool()",
        "replace": "def cmd_save(args) -> int:\n    cleanup_stale()\n    with pool_lock():\n        pool = load_pool()",
    },
    {
        "name": "[cmd_save][0.5] 保存当前号时不调 forget_unmanaged，曾被删的同次登录仍残留 unmanaged 记号",
        "find": "        forget_unmanaged(pool, files)\n        save_pool(pool)\n    print(msg)",
        "replace": "        save_pool(pool)\n    print(msg)",
    },
    {
        "name": "[cmd_rm] -y 模式下不再强制要求编号或完整邮箱（放行模糊匹配）",
        "find": "        idx = resolve(pool, args.target, live.idx, exact_only=args.yes)",
        "replace": "        idx = resolve(pool, args.target, live.idx, exact_only=False)",
    },
    {
        "name": "[cmd_rm][历史#12] 删除确认结束后不按邮箱复核，直接使用原下标",
        "find": "        i = find_index(pool, email)\n        if i < 0:\n            raise SwapError(f\"{email} 已经不在池里了\")",
        "replace": "        i = idx",
    },
    {
        "name": "[cmd_rm] 删除确认结束后不复核 login_key，误删期间重新登录的新号",
        "find": "        if login_key(acc[\"files\"]) != shown:\n            raise SwapError(",
        "replace": "        if False and login_key(acc[\"files\"]) != shown:\n            raise SwapError(",
    },
    {
        "name": "[cmd_rm] 删除前跳过处理未了结的切换记录",
        "find": "def cmd_rm(args) -> int:\n    cleanup_stale()\n    with pool_lock():\n        recover_journal(print)\n        pool = load_pool()\n        live = Live(pool)\n        idx = resolve(pool, args.target, live.idx, exact_only=args.yes)\n        email = pool[\"accounts\"][idx][\"email\"]\n        shown = login_key(pool[\"accounts\"][idx][\"files\"])\n    if not args.yes:  # 等人确认的时候不占着锁，免得卡住自动切换\n        if not _stdin_is_tty() and not os.environ.get(\"AGYSWAP_ALLOW_NO_TTY\"):\n            raise SwapError(\"要确认才删；在脚本里用 -y，并且写编号或完整邮箱\")\n        try:\n            ans = input(f\"从账号池删掉 #{idx + 1} {email}？只删池里存的这份，不动 agy 当前登录 [y/N] \")\n        except (EOFError, RuntimeError):  # 没输入就结束了（Ctrl-D、管道关了、标准输入根本没开）：当成没同意\n            ans = \"\"\n        if ans.strip().lower() not in (\"y\", \"yes\"):\n            raise SwapError(\"没删\")\n    with pool_lock():\n        recover_journal(print)\n        pool = load_pool()\n",
        "replace": "def cmd_rm(args) -> int:\n    cleanup_stale()\n    with pool_lock():\n        pool = load_pool()\n        live = Live(pool)\n        idx = resolve(pool, args.target, live.idx, exact_only=args.yes)\n        email = pool[\"accounts\"][idx][\"email\"]\n        shown = login_key(pool[\"accounts\"][idx][\"files\"])\n    if not args.yes:  # 等人确认的时候不占着锁，免得卡住自动切换\n        if not _stdin_is_tty() and not os.environ.get(\"AGYSWAP_ALLOW_NO_TTY\"):\n            raise SwapError(\"要确认才删；在脚本里用 -y，并且写编号或完整邮箱\")\n        try:\n            ans = input(f\"从账号池删掉 #{idx + 1} {email}？只删池里存的这份，不动 agy 当前登录 [y/N] \")\n        except (EOFError, RuntimeError):  # 没输入就结束了（Ctrl-D、管道关了、标准输入根本没开）：当成没同意\n            ans = \"\"\n        if ans.strip().lower() not in (\"y\", \"yes\"):\n            raise SwapError(\"没删\")\n    with pool_lock():\n        pool = load_pool()\n",
    },
    {
        "name": "[cmd_rm][审查M18][0.5] 第二次拿池锁后跳过 recover_journal，确认期间新产生的未了结切换记录不被恢复",
        "find": "        if ans.strip().lower() not in (\"y\", \"yes\"):\n            raise SwapError(\"没删\")\n    with pool_lock():\n        recover_journal(print)\n        pool = load_pool()\n        i = find_index(pool, email)",
        "replace": "        if ans.strip().lower() not in (\"y\", \"yes\"):\n            raise SwapError(\"没删\")\n    with pool_lock():\n        pool = load_pool()\n        i = find_index(pool, email)",
    },
    {
        "name": "[cmd_rm][审查M24][0.5] 删除任意账号时永远备份池里第一个账号而非被删账号",
        "find": "        bak = backup_account(acc, f\"rm 删掉的 {email}\")  # 连旧版本留下的 other_files 一起另存",
        "replace": "        bak = backup_account(pool[\"accounts\"][0], f\"rm 删掉的 {email}\")  # 连旧版本留下的 other_files 一起另存",
    },
    {
        "name": "[cmd_rm][0.5] 删除前改用 backup_files 仅备份 files，丢掉旧版本遗留的 other_files",
        "find": "        bak = backup_account(acc, f\"rm 删掉的 {email}\")  # 连旧版本留下的 other_files 一起另存",
        "replace": "        bak = backup_files(acc[\"files\"], f\"rm 删掉的 {email}\")  # 连旧版本留下的 other_files 一起另存",
    },
    {
        "name": '[cmd_rm][0.5] 删除当前正登录账号时不记入 unmanaged，后续切走时会重新收进池',
        "find": '        marked = is_live or (uncertain and record_ok(acc))',
        "replace": '        marked = uncertain and record_ok(acc)',
    },
    {
        "name": "[cmd_list] --cached 破坏只读保证（顺手 save_pool 写盘迁移）",
        "find": "    if args.cached:  # 纯只读：不查、不写池、不处理切换记录\n        pool = load_pool()",
        "replace": "    if args.cached:  # 纯只读：不查、不写池、不处理切换记录\n        pool = load_pool()\n        save_pool(pool)",
    },
    {
        'name': '[cmd_list][历史#11] 现场变化提示“没记”，实际仍写入查询结果',
        'find': '                    warn.append("查额度的这几秒里 agy 的登录被别的程序改了，这次的结果没记")',
        'replace': ('                    record_check(acc, q)\n'
         '                    save_pool(pool)\n'
         '                    warn.append("查额度的这几秒里 agy 的登录被别的程序改了，这次的结果没记")'),
    },
    {
        "name": "[cmd_list] 忽略 live.managed 检查，对冲突登录直接查额度并写回池",
        "find": "            if live.managed:\n                acc = pool[\"accounts\"][live.idx]",
        "replace": "            if live.idx >= 0:\n                acc = pool[\"accounts\"][live.idx]",
    },
    {
        "name": "[cmd_list] 查询结束后不按最终现场刷新 live 显示",
        "find": "            live = Live(pool)  # 按最终的现场来显示",
        "replace": "            pass  # 不刷新 live",
    },
    {
        "name": "[cmd_list][历史#20] 默认命令不再支持 -r 和 --refresh",
        "find": "LIST_FLAGS = (\"--cached\", \"-r\", \"--refresh\", \"--json\")",
        "replace": "LIST_FLAGS = (\"--cached\", \"--json\")",
    },
    {
        "name": "[cmd_use][历史#13] use 当前账号时额外执行一次 agy 查询",
        "find": "        if live.managed and live.idx == idx:\n            acc = pool[\"accounts\"][idx]",
        "replace": "        if live.managed and live.idx == idx:\n            query_usage()\n            acc = pool[\"accounts\"][idx]",
    },
    {
        "name": "[cmd_list][审查M13] 默认列表模式跳过 recover_journal，不恢复未了结的切换记录",
        "find": "        with pool_lock():\n            recover_journal(warn.append)\n            pool = load_pool()",
        "replace": "        with pool_lock():\n            pool = load_pool()",
    },
    {
        "name": "[cmd_use][审查M17] 切号前跳过 recover_journal 恢复未了结的切换记录",
        "find": "def cmd_use(args) -> int:\n    cleanup_stale()\n    with pool_lock():\n        recover_journal(print)\n        pool = load_pool()",
        "replace": "def cmd_use(args) -> int:\n    cleanup_stale()\n    with pool_lock():\n        pool = load_pool()",
    },
    {
        "name": '[cmd_use][0.5] use 已失效（broken）的当前号时仍返回退出码 0，调用方误以为可用',
        "find": '                print(f"agy 已经是 #{idx + 1} {acc[\'email\']}，没有切；{why}"\n                      f"（{acc.get(\'last_error\') or \'原因没记\'}）。`agyswap list` 重查，或 `agyswap add` 重新登录这个号。")\n                return 1',
        "replace": '                print(f"agy 已经是 #{idx + 1} {acc[\'email\']}，没有切；{why}"\n                      f"（{acc.get(\'last_error\') or \'原因没记\'}）。`agyswap list` 重查，或 `agyswap add` 重新登录这个号。")\n                return 0',
    },
    {
        "name": "[auto_cycle] 跳过入口暂停检查，暂停期间仍恢复记录并运行",
        "find": "    p = paused_until()\n    if p:  # 暂停时不查额度、不动登录文件和账号池，连上次没做完的切换也留给人处理\n        return \"自动切换\" + _pause_text(p)\n    with pool_lock():\n        with switch_gate():  # 等池锁的这段时间里可能有人按了暂停：拿到锁后、处理上次没做完的切换之前再看一次\n            p = paused_until()\n            if p:\n                return \"自动切换\" + _pause_text(p)",
        "replace": "    p = paused_until()\n    if False and p:  # 暂停时不查额度、不动登录文件和账号池，连上次没做完的切换也留给人处理\n        return \"自动切换\" + _pause_text(p)\n    with pool_lock():\n        with switch_gate():  # 等池锁的这段时间里可能有人按了暂停：拿到锁后、处理上次没做完的切换之前再看一次\n            p = paused_until()\n            if False and p:\n                return \"自动切换\" + _pause_text(p)",
    },
    {
        "name": "[auto_cycle] 忽略 live.managed 保护，自动切走冲突或读不全的现场",
        "find": "        if not live.managed:",
        "replace": "        if live.idx < 0:",
    },
    {
        'name': '[auto_cycle] 查当前号额度期间现场变化仍继续记账并切换',
        'find': ('        files = _same_live(live.snap.files, active)\n'
         '        if files is None:\n'
         '            note_aux(live.snap.files)'),
        'replace': ('        files = _same_live(live.snap.files, active) or live.snap.files\n'
         '        if files is None:\n'
         '            note_aux(live.snap.files)'),
    },
    {
        "name": "[auto_cycle] 当前号查额度遇普通网络错误时错当登录失效去换号",
        "find": "        elif q.kind == \"auth\":\n            rem = 0.0",
        "replace": "        elif True:\n            rem = 0.0",
    },
    {
        "name": "[auto_cycle] 阈值边界改坏（刚好等于阈值时不换号）",
        "find": "        if rem > thr:\n            return f\"{active} 剩 {_pct(rem)}，够用\" + tail()",
        "replace": "        if rem >= thr:\n            return f\"{active} 剩 {_pct(rem)}，够用\" + tail()",
    },
    {
        "name": "[auto_cycle] 跳过 min_dwell 最小停留时间保护",
        "find": "        if dwell is not None and dwell < cfg[\"min_dwell\"]:",
        "replace": "        if False and dwell is not None and dwell < cfg[\"min_dwell\"]:",
    },
    {
        "name": "[auto_cycle] good() 忽略 check_ok=False（查失败候选凭旧缓存被选中）",
        "find": "            if a.get(\"broken\") or not a.get(\"check_ok\"):",
        "replace": "            if a.get(\"broken\"):",
    },
    {
        "name": "[auto_cycle][历史#08] good() 候选不再要求高于阈值，只要求比当前多",
        "find": "            return r if r is not None and r > thr and r > rem else None",
        "replace": "            return r if r is not None and r > rem else None",
    },
    {
        "name": "[auto_cycle] outgoing_check 复查原号额度数字不全时不放弃切换",
        "find": "                if r2 is None:\n                    return f\"换号前复查 {active}，额度数字不全，这轮不换\"",
        "replace": "                if False and r2 is None:\n                    return f\"换号前复查 {active}，额度数字不全，这轮不换\"",
    },
    {
        "name": "[auto_cycle] outgoing_check 复查原号已恢复时不取消切换",
        "find": "                return f\"{active} 已经恢复到 {_pct(r2)}，不换了\" if r2 > thr else None",
        "replace": "                return None",
    },
    {
        "name": '[auto_cycle] outgoing_check 复查原号网络失败时不放弃切换',
        "find": '            return f"换号前复查 {active} 没查成（{q2.err}），这轮不换"',
        "replace": '            return None',
    },
    {
        "name": "[auto_cycle] accept 换过去后查目标额度失败仍接受切换",
        "find": "            if not q2.usage:\n                return f\"换过去后查额度没成（{q2.err}）\"",
        "replace": "            if False and not q2.usage:\n                return f\"换过去后查额度没成（{q2.err}）\"",
    },
    {
        "name": "[auto_cycle] accept 换过去后目标额度数字不全仍接受切换",
        "find": "            if r2 is None:\n                return \"换过去后额度数字不全\"",
        "replace": "            if False and r2 is None:\n                return \"换过去后额度数字不全\"",
    },
    {
        "name": "[auto_cycle] accept 换过去后目标实际额度 <= 阈值仍接受切换",
        "find": "            return f\"换过去后发现它实际只剩 {_pct(r2)}\" if r2 <= thr else None",
        "replace": "            return None",
    },
    {
        "name": "[do_switch] 切前复查原号时不走启动关口（pause 在入口预检后返回，仍启动查询）",
        "find": "        with _auto_query_gate(gate):\n            q = query_usage()\n        again = _same_live(before, active)",
        "replace": "        q = query_usage()\n        again = _same_live(before, active)",
    },
    {
        "name": "[auto_cycle] 候选缓存超过 RECHECK_AGE 时跳过动手前当场再查",
        "find": "            if (age is None or age > RECHECK_AGE) and i not in rechecked:",
        "replace": "            if False and (age is None or age > RECHECK_AGE) and i not in rechecked:",
    },
    {
        "name": "[auto_cycle] 候选当场再查已不合格时不跳过、继续切向该候选",
        "find": "                if good(a) is None:\n                    notes.append(f\"{a['email']} 当场再查，已经不够换了\")\n                continue",
        "replace": "                if good(a) is None:\n                    notes.append(f\"{a['email']} 当场再查，已经不够换了\")\n                else:\n                    continue",
    },
    {
        "name": '[auto_cycle][历史#07] 候选 Rejected 后不刷新核对现场 files 直接试下一个候选',
        "find": '                previous = e.journal["before"] if e.journal else files\n                current = snapshot()\n                files = current.files\n                if current.problems or files != previous:\n                    if e.journal:\n                        # 撤回已清过记录，重新留下本次差异，避免下条命令重新收录。\n                        _hold(e.journal, "候选撤回后现场变了", files, _differences(files, previous) or KNOWN_FILES)\n                    return f"{active} 剩 {_pct(rem)}，想换号但没成，而且现场变了，这轮到此为止" + tail()\n',
        "replace": '',
    },
    {
        "name": "[auto_cycle][审查M20][0.5] 最低驻留时间 min_dwell 翻倍，超过驻留期后仍拒绝换号",
        "find": "        if dwell is not None and dwell < cfg[\"min_dwell\"]:",
        "replace": "        if dwell is not None and dwell < cfg[\"min_dwell\"] * 2:",
    },
    {
        "name": "[auto_cycle][审查M21][0.5] 候选剩余额度相同时下标排序反转，错挑编号更大的号",
        "find": "            i = min(left, key=lambda k: (-good(pool[\"accounts\"][k]), k))",
        "replace": "            i = min(left, key=lambda k: (-good(pool[\"accounts\"][k]), -k))",
    },
    {
        "name": "[auto_cycle][审查M22] accept 边界由 <= 改为 <，目标实际额度恰好等于阈值时仍允许提交",
        "find": "            return f\"换过去后发现它实际只剩 {_pct(r2)}\" if r2 <= thr else None",
        "replace": "            return f\"换过去后发现它实际只剩 {_pct(r2)}\" if r2 < thr else None",
    },
    {
        "name": '[auto_cycle][审查M23] outgoing_check 原号复查仍为认证失效（auth）时错误放弃切换',
        "find": '            if q2.kind == "auth":\n                rem = 0.0',
        "replace": '            if False and q2.kind == "auth":\n                rem = 0.0',
    },
    {
        "name": "[auto_cycle][0.5] 拿到池锁后不再检查暂停，等锁期间暂停后仍继续恢复记录并运行",
        "find": "        with switch_gate():  # 等池锁的这段时间里可能有人按了暂停：拿到锁后、处理上次没做完的切换之前再看一次\n            p = paused_until()\n            if p:\n                return \"自动切换\" + _pause_text(p)\n            recover_journal(notes.append)",
        "replace": "        with switch_gate():  # 等池锁的这段时间里可能有人按了暂停：拿到锁后、处理上次没做完的切换之前再看一次\n            p = paused_until()\n            if False and p:\n                return \"自动切换\" + _pause_text(p)\n            recover_journal(notes.append)",
    },
    {
        "name": '[auto_cycle][0.5] gate 关口不再检查暂停（已暂停仍可能启动查询或写切换记录）',
        "find": ('                if p2:\n'
                  '                    raise _PauseBeforeQuery("自动切换" + _pause_text(p2) + "，这轮不换")'),
        "replace": ('                if False and p2:\n'
                     '                    raise _PauseBeforeQuery("自动切换" + _pause_text(p2) + "，这轮不换")'),
    },
    {
        "name": "[auto_cycle][0.5] 候选当场重查后仍合格但不重新挑，沿用旧排序直接切向该号",
        "find": "                if good(a) is None:\n                    notes.append(f\"{a['email']} 当场再查，已经不够换了\")\n                continue",
        "replace": "                if good(a) is None:\n                    notes.append(f\"{a['email']} 当场再查，已经不够换了\")\n                    continue",
    },
    {
        "name": "[auto_cycle][0.5] 去掉 i not in rechecked 限制，同一候选可被重复无限次当场重查",
        "find": "            if (age is None or age > RECHECK_AGE) and i not in rechecked:",
        "replace": "            if age is None or age > RECHECK_AGE:",
    },
    {
        "name": "[_needs_query] 从未查过的候选（checked_at 缺失）误返回不需要查",
        "find": "    if age is None:\n        return True",
        "replace": "    if age is None:\n        return False",
    },
    {
        "name": "[_needs_query][历史#09] 没有历史成功额度的 broken 账号忽略 broken_retry 每轮重查",
        "find": "    if kind == \"auth\":\n        return age > cfg[\"broken_retry\"]",
        "replace": "    if kind == \"auth\":\n        return (not a.get(\"usage\")) or age > cfg[\"broken_retry\"]",
    },
    {
        "name": "[_needs_query] 查询失败的候选跳过 retry_failed 改等 others_ttl",
        "find": "    if kind == \"other\":\n        return age > cfg[\"retry_failed\"]",
        "replace": "    if False and kind == \"other\":\n        return age > cfg[\"retry_failed\"]",
    },
    {
        "name": "[_needs_query] 忽略相关额度已过恢复时间（reset_passed）不再重查",
        "find": "    return age > cfg[\"others_ttl\"] or reset_passed(a.get(\"usage\"), cfg[\"scope\"], now)",
        "replace": "    return age > cfg[\"others_ttl\"]",
    },
    {
        "name": "[_needs_query][审查M19][0.5] 成功缓存期 others_ttl 翻倍，过期的成功缓存被延迟重查",
        "find": "    return age > cfg[\"others_ttl\"] or reset_passed(a.get(\"usage\"), cfg[\"scope\"], now)",
        "replace": "    return age > cfg[\"others_ttl\"] * 2 or reset_passed(a.get(\"usage\"), cfg[\"scope\"], now)",
    },
    {
        "name": "[_needs_query][0.5] 忽略 last_kind 始终按旧字段推断，标过 broken 的号遇网络错误也错等 broken_retry",
        "find": "    kind = a.get(\"last_kind\")\n    if kind not in (\"ok\", \"auth\", \"other\"):  # 旧版本存的记录没有这一项：按当时的标记推\n        kind = \"ok\" if a.get(\"check_ok\") else \"auth\" if a.get(\"broken\") else \"other\"",
        "replace": "    kind = \"ok\" if a.get(\"check_ok\") else \"auth\" if a.get(\"broken\") else \"other\"",
    },
    {
        "name": "[paused_until] 暂停文件乱码或不可读时误返回未暂停（None）",
        "find": "    except (OSError, UnicodeDecodeError):\n        return \"forever\"",
        "replace": "    except (OSError, UnicodeDecodeError):\n        return None",
    },
    {
        "name": "[paused_until] 暂停文件内容解析不出时间时误返回未暂停（None）",
        "find": "    t = _parse_time(v)\n    if t is None:\n        return \"forever\"",
        "replace": "    t = _parse_time(v)\n    if t is None:\n        return None",
    },
    {
        "name": "[paused_until][历史#10] 忽略暂停到期时间，只要文件存在就永久暂停",
        "find": "    return None if t <= now_utc() else v",
        "replace": "    return v",
    },
    {
        "name": "[cmd_pause][0.5] 写暂停文件时不拿 switch_gate 关口锁，与自动切换写切换记录存在竞态",
        "find": "    with switch_gate():  # 和自动切换「看暂停 + 写切换记录」那一步排队，见 switch_gate",
        "replace": "    with contextlib.nullcontext():  # 和自动切换「看暂停 + 写切换记录」那一步排队，见 switch_gate",
    },
    # ==================================================================== [自查] 第一遍自查那一批修正（docs/PLAN-0.5.md 第八节）新加的保护
    {
        "name": "[自查][_rollback] 现场令牌已回到原号时整段跳过碰过的附属文件（目标附属文件留在现场）",
        "find": '    for rel in AUX_FILES:\n        if rel not in touched:\n            continue  # 不自动改写；仍由 check_group 检查撤回后会跟着哪个登录。\n        c, old = cur.files.get(rel), before.get(rel)\n        if c == old:\n            continue\n        if ours(rel):\n            ops.append((rel, old))\n        else:\n            unsure.append(rel)\n',
        "replace": '    for rel in AUX_FILES:\n        if rel not in touched or kind == "before":\n            continue  # 不自动改写；仍由 check_group 检查撤回后会跟着哪个登录。\n        c, old = cur.files.get(rel), before.get(rel)\n        if c == old:\n            continue\n        if ours(rel):\n            ops.append((rel, old))\n        else:\n            unsure.append(rel)\n',
    },
    {
        "name": "[自查][_rollback] 现场令牌已回到原号时，碰过的附属文件只认 target 不认 seen（验证期间的改写使撤回卡住）",
        "find": '    for rel in AUX_FILES:\n        if rel not in touched:\n            continue  # 不自动改写；仍由 check_group 检查撤回后会跟着哪个登录。\n        c, old = cur.files.get(rel), before.get(rel)\n        if c == old:\n            continue\n        if ours(rel):\n            ops.append((rel, old))\n        else:\n            unsure.append(rel)\n',
        "replace": '    for rel in AUX_FILES:\n        if rel not in touched:\n            continue  # 不自动改写；仍由 check_group 检查撤回后会跟着哪个登录。\n        c, old = cur.files.get(rel), before.get(rel)\n        if c == old:\n            continue\n        if (c == target.get(rel) if kind == "before" else ours(rel)):\n            ops.append((rel, old))\n        else:\n            unsure.append(rel)\n',
    },
    {
        "name": "[自查][_rollback] 现场令牌已回到原号时盲目还原碰过且归属不明的附属文件（本应卡住，却拿旧快照覆盖）",
        "find": '    for rel in AUX_FILES:\n        if rel not in touched:\n            continue  # 不自动改写；仍由 check_group 检查撤回后会跟着哪个登录。\n        c, old = cur.files.get(rel), before.get(rel)\n        if c == old:\n            continue\n        if ours(rel):\n            ops.append((rel, old))\n        else:\n            unsure.append(rel)\n',
        "replace": '    for rel in AUX_FILES:\n        if rel not in touched:\n            continue  # 不自动改写；仍由 check_group 检查撤回后会跟着哪个登录。\n        c, old = cur.files.get(rel), before.get(rel)\n        if c == old:\n            continue\n        if ours(rel):\n            ops.append((rel, old))\n        elif kind == "before":\n            ops.append((rel, old))\n        else:\n            unsure.append(rel)\n',
    },
    {
        "name": "[自查][_rollback] 现场令牌已回到原号时，没碰过的附属文件有改动也算分不清，错误卡住撤回",
        "find": '    for rel in AUX_FILES:\n        if rel not in touched:\n            continue  # 不自动改写；仍由 check_group 检查撤回后会跟着哪个登录。\n        c, old = cur.files.get(rel), before.get(rel)\n        if c == old:\n            continue\n        if ours(rel):\n            ops.append((rel, old))\n        else:\n            unsure.append(rel)\n',
        "replace": '    for rel in AUX_FILES:\n        if rel not in touched:\n            if kind == "before" and cur.files.get(rel) != before.get(rel):\n                unsure.append(rel)\n            continue\n        c, old = cur.files.get(rel), before.get(rel)\n        if c == old:\n            continue\n        if ours(rel):\n            ops.append((rel, old))\n        else:\n            unsure.append(rel)\n',
    },
    {
        "name": '[自查][_rollback] 现场令牌全属切换前时漏放回被本次切换拿走且没换文件名的令牌（丢掉切换前混合登录中剩下的那一次）',
        "find": ('        if old is not None:\n'
                  '            if c is None and _secret(old) in live_secrets:'),
        "replace": ('        if old is not None:\n'
                     '            if kind == "before" and c is None and _secret(old) not in live_secrets:\n'
                     '                continue\n'
                     '            if c is None and _secret(old) in live_secrets:'),
    },
    {
        "name": '[自查][_rollback] 现场令牌全属切换前时不查那次登录是否已换文件名（又把旧快照放回老文件名）',
        "find": ('        if old is not None:\n'
                  '            if c is None and _secret(old) in live_secrets:'),
        "replace": ('        if old is not None:\n'
                     '            if c is None and kind != "before" and _secret(old) in live_secrets:'),
    },
    {
        "name": "[自查][_rollback] restored 判定放宽成「现场令牌是切换前那次登录就算」（现场并不是逐字节的切换前，自动切换却当成没人插手、接着试下一个号）",
        "find": "    if after == before:\n        return Out(\"restored\", f\"已恢复到{back}\")",
        "replace": "    if after == before or live_kind(after, before, target) == \"before\":\n        return Out(\"restored\", f\"已恢复到{back}\")",
    },
    {
        "name": "[自查][_rollback] 切换前带着目标那次登录时不比逐字节就改回碰过的文件（归属不明的内容也被覆盖）",
        "find": '        for rel in AUX_FILES + TOKEN_FILES:\n            if rel not in touched:\n                continue\n            c, old = cur.files.get(rel), before.get(rel)\n            if c == old:\n                continue\n            if ours(rel):\n                (removals if old is None and rel in TOKEN_FILES else ops).append((rel, old))\n            else:\n                unsure.append(rel)\n',
        "replace": "        for rel in AUX_FILES + TOKEN_FILES:\n            if rel not in touched:\n                continue\n            c, old = cur.files.get(rel), before.get(rel)\n            if c == old:\n                continue\n            if True:\n                (removals if old is None and rel in TOKEN_FILES else ops).append((rel, old))\n            else:\n                unsure.append(rel)\n",
    },
    {
        "name": "[自查][_rollback] 切换前带着目标那次登录时，发现 skip 却仍试图自动了结（本应留下记录交给人）",
        "find": '        if skip:\n            _hold(j, "同一次登录放入时发生冲突", cur.files, skip)',
        "replace": '        if False and skip:\n            _hold(j, "同一次登录放入时发生冲突", cur.files, skip)',
    },
    {
        "name": "[自查][_rollback] 切换前带着目标那次登录时逐字节只认 target 不认 seen（验证期间 agy 自己改过附属文件就卡住）",
        "find": '        for rel in AUX_FILES + TOKEN_FILES:\n            if rel not in touched:\n                continue\n            c, old = cur.files.get(rel), before.get(rel)\n            if c == old:\n                continue\n            if ours(rel):\n                (removals if old is None and rel in TOKEN_FILES else ops).append((rel, old))\n            else:\n                unsure.append(rel)\n',
        "replace": "        for rel in AUX_FILES + TOKEN_FILES:\n            if rel not in touched:\n                continue\n            c, old = cur.files.get(rel), before.get(rel)\n            if c == old:\n                continue\n            if c == target.get(rel):\n                (removals if old is None and rel in TOKEN_FILES else ops).append((rel, old))\n            else:\n                unsure.append(rel)\n",
    },
    {
        "name": "[自查][_rollback] 切换前带着目标那次登录时跳过逐文件核对分支、直接卡住（本来可以自动撤回也得人工 recover）",
        "find": "    if kind == \"unknown\" and _shares_login(before, target):\n        # 切换前的现场里本来就带着目标那次登录：按「哪一次登录」分不出文件归谁，碰过的文件只认逐字节\n",
        "replace": "    if False and kind == \"unknown\" and _shares_login(before, target):\n        # 切换前的现场里本来就带着目标那次登录：按「哪一次登录」分不出文件归谁，碰过的文件只认逐字节\n",
    },
    {
        "name": "[自查][_rollback] 切换前带着目标那次登录时了结后不清记录（遗留记录阻塞后续切换）",
        "find": "        after = run(ops + removals)\n        if isinstance(after, Out):\n            return after\n        clear_journal()\n        if after == before:\n            return Out(\"restored\", f\"已恢复到{back}\")\n        return Out(\"settled\", \"已把这次放进去的撤掉；这次切换没碰过的文件后来被改过，保持现场的样子没动\")\n",
        "replace": "        after = run(ops + removals)\n        if isinstance(after, Out):\n            return after\n        if after == before:\n            return Out(\"restored\", f\"已恢复到{back}\")\n        return Out(\"settled\", \"已把这次放进去的撤掉；这次切换没碰过的文件后来被改过，保持现场的样子没动\")\n",
    },
    {
        "name": "[自查][_rollback] 带 skip 的说明把被点名的文件剔掉再认人、不按完整现场说（别的程序写进去的登录被说成「没登录」或「就是切换前的号」）",
        "find": "        # 放入途中有文件被别的程序改了：照实说现场现在是什么样，不替它下结论\n",
        "replace": "        # 放入途中有文件被别的程序改了：照实说现场现在是什么样，不替它下结论\n        files = {k: v for k, v in files.items() if k not in skip}\n",
    },
    {
        "name": "[自查][_rollback] 现场没有这次切换的令牌而带 skip 时仍用不带 skip 的说法（被点名的令牌文件里明明有别人的登录，却说「现在是没登录的状态」）",
        "find": "        if skip:\n            return settled(\"现场没有这次切换放进去的令牌\", cur.files)",
        "replace": "        if False and skip:\n            return settled(\"现场没有这次切换放进去的令牌\", cur.files)",
    },
    {
        "name": "[自查][do_switch] undo 只在 seen 还等于目标快照时补看（上次 agy 调用已更新 seen、下次调用中断时拿过期的 seen 撤回）",
        "find": "            if seen[\"unchecked\"] and not skip:",
        "replace": "            if seen[\"unchecked\"] and not skip and seen[\"files\"] == tfiles:",
    },
    {
        "name": "[自查][do_switch] undo 补看时不管现场还是不是目标这一次登录都拿来当 seen（别的程序写的附属文件被当成自己放的、盖掉）",
        "find": "                now = _same_live(tfiles, temail)\n                if now is not None:\n                    seen[\"files\"], seen[\"unchecked\"] = now, False",
        "replace": "                now = snapshot().files\n                if now is not None:\n                    seen[\"files\"], seen[\"unchecked\"] = now, False",
    },
    {
        "name": "[自查][do_switch] stop 在被打断时也换成 Unrecovered、不原样抛（SIGTERM 变成 SwapError，常驻的自动切换接住之后不退出）",
        "find": '            if not interrupted:\n                raise Unrecovered(msg) from e\n            _switch_notice.set(None)\n            say(msg)\n            raise e',
        "replace": '            if True:\n                raise Unrecovered(msg) from e\n            _switch_notice.set(None)\n            say(msg)\n            raise e',
    },
    {
        "name": "[自查][do_switch] stop 在被打断时不把话说出来就往外抛（为什么没了结、切换记录留在哪都没人知道）",
        "find": '            if not interrupted:\n                raise Unrecovered(msg) from e\n            _switch_notice.set(None)\n            say(msg)\n            raise e',
        "replace": '            if not interrupted:\n                raise Unrecovered(msg) from e\n            _switch_notice.set(None)\n            raise e',
    },
    {
        "name": "[自查][do_switch] 被打断又读不了账号池时直接抛 Unrecovered、不走 stop（打断被换成别的异常，常驻进程不退出）",
        "find": "            stop(f\"切到 #{idx + 1} {temail} 时{'被打断' if interrupted else f'出错（{e}）'}，而且读不了账号池（{e2}），\"",
        "replace": "            raise Unrecovered(f\"切到 #{idx + 1} {temail} 时{'被打断' if interrupted else f'出错（{e}）'}，而且读不了账号池（{e2}），\"",
    },
    {
        "name": "[自查][do_switch] 被打断又撤回卡住时 Unrecovered 直接往外抛、不走 stop（打断被换成别的异常，常驻进程不退出）",
        "find": "        except Unrecovered as u:\n            stop(str(u))",
        "replace": "        except Unrecovered as u:\n            raise",
    },
    {
        "name": "[自查][do_switch] 被打断时发现其实已经提交，却抛 SwapError 而不是原样抛（常驻进程不退出）",
        "find": "            if not interrupted:\n                raise SwapError(note) from e",
        "replace": "            if True:\n                raise SwapError(note) from e",
    },
    {
        "name": "[自查][do_switch] 被打断、撤回成功之后抛 SwapError 而不是原样抛（常驻进程不退出）",
        "find": "        if not interrupted:\n            raise SwapError(f\"切到 #{idx + 1} {temail} 时出错（{e}），{out.msg}。\") from e",
        "replace": "        if True:\n            raise SwapError(f\"切到 #{idx + 1} {temail} 时出错（{e}），{out.msg}。\") from e",
    },
    {
        "name": "[自查][do_switch] 提交后收尾被打断时不说「已切换到」（只剩一句「已中断」，看不出其实切成了、账也记了）",
        "find": '        if isinstance(e, Exception):\n            raise SwapError(note) from e\n        _switch_notice.set(None)\n        say(note)\n        raise',
        "replace": '        if isinstance(e, Exception):\n            raise SwapError(note) from e\n        _switch_notice.set(None)\n        raise',
    },
    {
        "name": "[自查][do_switch] 提交后收尾出错时原样往外抛、不说「已切换到」（已经提交的切换被报成读写出错、可能只做了一半）",
        "find": '        if isinstance(e, Exception):\n            raise SwapError(note) from e\n        _switch_notice.set(None)\n        say(note)\n        raise',
        "replace": '        if isinstance(e, Exception):\n            raise\n        _switch_notice.set(None)\n        say(note)\n        raise',
    },
    {
        "name": "[自查][do_switch] 提交后收尾被打断时换成 SwapError、不原样抛（常驻的自动切换接住之后不退出）",
        "find": '        if isinstance(e, Exception):\n            raise SwapError(note) from e\n        _switch_notice.set(None)\n        say(note)\n        raise',
        "replace": '        if True:\n            raise SwapError(note) from e\n        _switch_notice.set(None)\n        say(note)\n        raise',
    },
    {
        "name": "[自查][do_switch] 验证没过又撤回卡住时 Unrecovered 的提示不带失败原因",
        "find": "        out = undo(why=vf.reason)",
        "replace": "        out = undo()",
    },
    {
        "name": "[自查][do_switch] 出错或被打断又撤回卡住时 Unrecovered 的提示不带失败原因",
        "find": "            out = undo(why=\"被打断\" if interrupted else f\"出错：{e}\")",
        "replace": "            out = undo()",
    },
    {
        "name": "[自查][clear_journal] 切换记录删不掉（unlink 报错）时也吞掉（记录还在却当成清掉了，下一次切换被它挡住）",
        "find": "        os.unlink(journal_path())\n    except FileNotFoundError:\n        return",
        "replace": "        os.unlink(journal_path())\n    except OSError:\n        return",
    },
    {
        "name": "[自查][clear_journal] 记录删掉之后目录落盘失败往外抛（已经了结的切换被报成「没清掉」「没了结」）",
        "find": "    with contextlib.suppress(OSError):\n        _fsync_dir(data_dir())",
        "replace": "    _fsync_dir(data_dir())",
    },
    {
        "name": "[自查][load_journal] 不接 RecursionError（嵌套极深的坏记录让所有命令报意外错误，recover --discard 也了结不了）",
        "find": '    except (ValueError, RecursionError) as e:\n        raise _BadJournal',
        "replace": '    except ValueError as e:\n        raise _BadJournal',
    },
    {
        "name": '[自查][load_journal] before 不统一成 snapshot 的写法（b64 里其实是文本时，现场明明就是切换前却认不出，recover --restore 做对了也报核对不上）',
        "find": '        j["before"] = _canonical_files(j["before"])\n',
        "replace": '',
    },
    {
        "name": '[自查][load_journal] target_files 不统一成 snapshot 的写法（b64 里其实是文本时，认不出现场那份附属文件是这次切换放的，撤回卡住）',
        "find": '        j["target_files"] = _canonical_files(j["target_files"])\n',
        "replace": '',
    },
    {
        "name": "[自查][_canonical] 不是 UTF-8 的内容也硬转成字符串（坏字节变成替代符，和现场比不上，恢复时还会把改坏的内容写回登录文件）",
        "find": "    data = _raw_bytes(c)\n    try:\n        return data.decode(\"utf-8\")\n    except UnicodeDecodeError:\n        return {\"b64\": base64.b64encode(data).decode(\"ascii\")}",
        "replace": "    data = _raw_bytes(c)\n    return data.decode(\"utf-8\", errors=\"replace\")",
    },
    {
        "name": "[自查][cmd_recover] 切换前是 mixed / unknown 时 who 退回说成「没登录」",
        "find": "        who = ident(before)[1] or {\"mixed\": \"两次登录混在一起的状态\",\n                                   \"unknown\": \"认不出是谁的登录文件\"}.get(j[\"before_state\"], \"没登录\")",
        "replace": "        who = ident(before)[1] or \"没登录\"",
    },
    {
        "name": "[自查][cmd_recover] 记录不合格时跳过 _bad_journal_hint（不说记录里写的切到谁、什么时候开始、现场现在是谁）",
        "find": '                hint = _bad_journal_hint(e.raw)',
        "replace": "                hint = \"\"",
    },
    {
        "name": "[自查][_bad_journal_hint] 不接 RecursionError（嵌套极深的坏记录让 recover 报意外错误，连「加 --discard」的提示都看不到）",
        "find": "    except (OSError, ValueError, RecursionError):\n        return \"\"",
        "replace": "    except (OSError, ValueError):\n        return \"\"",
    },
    {
        "name": "[自查][cmd_recover] 切换前后带同一次登录时现场仍说成「混着认不准的登录文件」（不说现在登录的是谁、为什么分不清）",
        "find": "            if kind == \"unknown\" and _shares_login(before, target):\n                kind = \"同一次\"",
        "replace": "            if False and kind == \"unknown\" and _shares_login(before, target):\n                kind = \"同一次\"",
    },
    {
        "name": '[自查][_run_agy] 输出改回 text=True、按运行环境的编码严格解码（agy 输出里夹一个非 UTF-8 字节就抛错，整轮自动切换报意外错误作废）',
        "find": '    result.stdout = result.stdout.decode("utf-8", errors="replace")\n    result.stderr = result.stderr.decode("utf-8", errors="replace")',
        "replace": '    result.stdout = result.stdout.decode()\n    result.stderr = result.stderr.decode()',
    },
    {
        "name": '[自查][_run_agy] 输出按 UTF-8 读但 errors 改成 strict（坏字节不换成替代符而是抛 UnicodeDecodeError）',
        "find": '    result.stdout = result.stdout.decode("utf-8", errors="replace")\n    result.stderr = result.stderr.decode("utf-8", errors="replace")',
        "replace": '    result.stdout = result.stdout.decode("utf-8", errors="strict")\n    result.stderr = result.stderr.decode("utf-8", errors="strict")',
    },
    {
        "name": "[自查][_tok] 解析令牌文件不接 RecursionError（嵌套极深的令牌文件让所有命令报意外错误，而不是当成认不出）",
        "find": "        c = json.loads(content)\n    except (ValueError, RecursionError):",
        "replace": "        c = json.loads(content)\n    except ValueError:",
    },
    {
        "name": '[自查][_tok] 解析 id_token 的载荷不接 RecursionError（载荷嵌套极深时报意外错误，而不是跳过这个 id_token）',
        "find": '            except (ValueError, TypeError, RecursionError):',
        "replace": '            except (ValueError, TypeError):',
    },
    {
        "name": "[自查][load_pool] 不接 RecursionError（嵌套极深的账号池文件报成意外错误，而不是说「坏了，先别动它」）",
        "find": "    except (ValueError, RecursionError) as e:\n        raise SwapError(f\"账号池文件 {p} 坏了（{e}），先别动它\") from e",
        "replace": "    except ValueError as e:\n        raise SwapError(f\"账号池文件 {p} 坏了（{e}），先别动它\") from e",
    },
    {
        "name": "[自查][load_config] 不接 RecursionError（嵌套极深的配置文件让自动切换每一轮都报意外错误，而不是明确报告读不了）",
        "find": "    except (ValueError, OSError, RecursionError) as e:\n        raise SwapError(f\"配置文件读不了（{e}）\") from e",
        "replace": "    except (ValueError, OSError) as e:\n        raise SwapError(f\"配置文件读不了（{e}）\") from e",
    },
    {
        "name": "[自查][query_usage] 不接 RecursionError（agy 输出嵌套极深的 JSON 时报意外错误，而不是记一次查询失败）",
        "find": "        d = json.loads(r.stdout)\n    except (ValueError, RecursionError):",
        "replace": "        d = json.loads(r.stdout)\n    except ValueError:",
    },
    {
        "name": "[自查][cmd_config] 读不出旧配置时误用空配置覆盖原件",
        "find": '            raise SwapError(f"{e}，没保存；请先核对原配置") from e',
        "replace": '            user = {}',
    },
    {
        "name": '[自查][_Iso.protect] 留存记号写不成也不先改名（硬退出后未入池的副本会被例行清理）',
        "find": ('            os.rename(self.path, kept)  # 两条退路都失败：不启动 agy，此时副本还没刷新\n'
                  '            self.path = kept'),
        "replace": '            pass  # 没有记号也照常启动 agy',
    },
    {
        "name": '[自查][isolated_home] 改名没成时两句提示互换（记号在却说会被清理；记号也没放成却说「目录还在原处，别删」）',
        "find": (
            '                except FileNotFoundError:\n'
            '                    print(f"agyswap：临时目录 {iso.path} 里有还没存好的登录副本，改名留存和放记号都没成（{e}）；"\n'
            '                          f"它过 30 分钟可能被例行清理删掉，要留的话请现在把它改个名或者拷走。", file=sys.stderr)\n'
            '                except OSError as err:\n'
            '                    print(f"agyswap：临时目录 {iso.path} 改名没成（{e}），也没法确认留存记号（{err}），"\n'
            '                          "请现在把登录副本拷走。", file=sys.stderr)\n'
            '                else:\n'
            '                    print(f"agyswap：临时目录 {iso.path} 里有还没存好的登录副本，改名留存没成（{e}），"\n'
            '                          f"目录还在原处，别删。", file=sys.stderr)'
        ),
        "replace": (
            '                except FileNotFoundError:\n'
            '                    print(f"agyswap：临时目录 {iso.path} 里有还没存好的登录副本，改名留存没成（{e}），"\n'
            '                          f"目录还在原处，别删。", file=sys.stderr)\n'
            '                except OSError as err:\n'
            '                    print(f"agyswap：临时目录 {iso.path} 改名没成（{e}），也没法确认留存记号（{err}），"\n'
            '                          "请现在把登录副本拷走。", file=sys.stderr)\n'
            '                else:\n'
            '                    print(f"agyswap：临时目录 {iso.path} 里有还没存好的登录副本，改名留存和放记号都没成（{e}）；"\n'
            '                          f"它过 30 分钟可能被例行清理删掉，要留的话请现在把它改个名或者拷走。", file=sys.stderr)'
        ),
    },
    {
        "name": "[自查][auto_cycle] 这一轮以 SwapError 收场时不把攒下的话带在消息里（比如「上次切换已撤回」跟着丢了）",
        "find": "        if notes:  # 这一轮已经攒下的话（比如「上次切换已撤回」）不能跟着丢",
        "replace": "        if False and notes:  # 这一轮已经攒下的话（比如「上次切换已撤回」）不能跟着丢",
    },
    {
        "name": "[自查][auto_cycle] 被停掉或意外出错时不把攒下的话打印出来（「切换被打断，已恢复到…」没人看得到）",
        "find": '        if not isinstance(_switch_notice.get(), str) and notes:',
        "replace": '        if False and notes:',
    },
    {
        "name": "[自查][_auto_cycle] 逐个查别的号之前不看暂停（pause 返回之后这一轮还接着查别的号）",
        "find": "                p = paused_until()  # 一轮里要查好几个号，每查一个之前都看一眼暂停\n                if p:",
        "replace": "                p = paused_until()  # 一轮里要查好几个号，每查一个之前都看一眼暂停\n                if False and p:",
    },
    {
        "name": '[自查][_auto_cycle] 候选暂停预检挪到当场重查之后（已暂停仍准备隔离副本，启动关口才拦下）',
        "find": ('            p = paused_until()  # 先看一眼暂停，省得白白再查一遍；真正算数的那一次在 gate 里\n'
                  '            if p:\n'
                  '                return f"{active} 剩 {_pct(rem)}，但自动切换" + _pause_text(p) + "，这轮不换" + tail()\n'
                  '            age = _age(a.get("checked_at"), now_utc())\n'
                  '            if (age is None or age > RECHECK_AGE) and i not in rechecked:\n'
                  '                rechecked.add(i)  # 不是这一轮刚查的：动手前当场再查一次（每个号最多一次），然后重新挑\n'
                  '                try:\n'
                  '                    query_other(i)\n'
                  '                except _PauseBeforeQuery as e:\n'
                  '                    return str(e) + tail()\n'
                  '                if good(a) is None:\n'
                  '                    notes.append(f"{a[\'email\']} 当场再查，已经不够换了")\n'
                  '                continue\n'
                  '            left.remove(i)'),
        "replace": ('            age = _age(a.get("checked_at"), now_utc())\n'
                     '            if (age is None or age > RECHECK_AGE) and i not in rechecked:\n'
                     '                rechecked.add(i)  # 不是这一轮刚查的：动手前当场再查一次（每个号最多一次），然后重新挑\n'
                     '                try:\n'
                     '                    query_other(i)\n'
                     '                except _PauseBeforeQuery as e:\n'
                     '                    return str(e) + tail()\n'
                     '                if good(a) is None:\n'
                     '                    notes.append(f"{a[\'email\']} 当场再查，已经不够换了")\n'
                     '                continue\n'
                     '            left.remove(i)\n'
                     '            p = paused_until()  # 先看一眼暂停，省得白白再查一遍；真正算数的那一次在 gate 里\n'
                     '            if p:\n'
                     '                return f"{active} 剩 {_pct(rem)}，但自动切换" + _pause_text(p) + "，这轮不换" + tail()'),
    },
    {
        "name": '[自查][cmd_status] 问 agy login --status 时不拿账号池的锁（agy 顺手刷新令牌时可能和别的进程正在做的切号撞上）',
        "find": ('        with pool_lock(wait=5):\n'
                  '            pool = load_pool()'),
        "replace": ('        with contextlib.nullcontext():\n'
                     '            pool = load_pool()'),
    },
    {
        "name": '[自查][cmd_status] 拿不到账号池的锁时照样去问 agy（正好撞上别的进程在切号）',
        "find": ('    except LockBusy:\n'
                  '        pool = load_pool()\n'
                  '        live = Live(pool)\n'
                  '        note = pending_journal_note()\n'
                  '        st, out = "busy", "别的 agyswap 或它启动的 agy 正占着账号池，这次没去问 agy；过一会儿再看"\n'
                  '        print("以下是未拿到锁时读到的现场，可能正在变动。")'),
        "replace": ('    except LockBusy:\n'
                     '        pool = load_pool()\n'
                     '        live = Live(pool)\n'
                     '        note = pending_journal_note()\n'
                     '        st, out = "busy", "别的 agyswap 或它启动的 agy 正占着账号池，这次没去问 agy；过一会儿再看"\n'
                     '        print("以下是未拿到锁时读到的现场，可能正在变动。")\n'
                     '        st, _email, out = login_status()'),
    },
    {
        "name": '[自查][cmd_status] 拿不到账号池的锁、没去问 agy 时退出码按 1 算（只是没问成，却报成登录有问题）',
        "find": ('    return 0 if st in ("in", "busy", "pending") or (\n'
                  '        live.state == "none" and st not in ("incomplete", "changed", "journal-unknown")) else 1'),
        "replace": ('    if st == "busy":\n'
                     '        return 1\n'
                     '    return 0 if st in ("in", "busy", "pending") or (\n'
                     '        live.state == "none" and st not in ("incomplete", "changed", "journal-unknown")) else 1'),
    },
    {
        "name": "[自查][check_env] 不查 XDG_CONFIG_HOME（指到别处时照常工作，可能去动不是 agy 实际在用的那份登录文件）",
        "find": "    if xdg and (not os.path.isabs(xdg)  # 相对路径指到哪儿取决于在哪个目录运行，我们起 agy 时的目录又不一样\n                or os.path.realpath(xdg) != os.path.realpath(os.path.join(home(), \".config\"))):\n",
        "replace": "    if False and xdg:\n",
    },
    {
        "name": "[自查][check_env] XDG_CONFIG_HOME 就是 ~/.config 时也拒绝（显式设了默认值的正常环境也用不了）",
        "find": "    if xdg and (not os.path.isabs(xdg)  # 相对路径指到哪儿取决于在哪个目录运行，我们起 agy 时的目录又不一样\n                or os.path.realpath(xdg) != os.path.realpath(os.path.join(home(), \".config\"))):\n",
        "replace": "    if xdg:\n",
    },
    {
        "name": "[自查][resolve] 编号不查 isascii（`use ②`、`use ²` 落到 int() 报错，成了意外错误）",
        "find": "        if not (t.isascii() and len(t) <= 9):",
        "replace": "        if not (len(t) <= 9):",
    },
    {
        "name": "[自查][resolve] 编号不限位数（超长数字串落到 int() 报错，成了意外错误）",
        "find": "        if not (t.isascii() and len(t) <= 9):",
        "replace": "        if not t.isascii():",
    },
    {
        "name": "[自查][cmd_rm] 确认时不接 EOFError（Ctrl-D 报成意外错误，而不是「没删」）",
        "find": "        except (EOFError, RuntimeError):  # 没输入就结束了（Ctrl-D、管道关了、标准输入根本没开）：当成没同意\n            ans = \"\"",
        "replace": "        except RuntimeError:  # 没输入就结束了（Ctrl-D、管道关了、标准输入根本没开）：当成没同意\n            ans = \"\"",
    },
    {
        "name": "[自查][cmd_rm] 确认时 EOF 当成同意（没输入就把号删了）",
        "find": "        except (EOFError, RuntimeError):  # 没输入就结束了（Ctrl-D、管道关了、标准输入根本没开）：当成没同意\n            ans = \"\"",
        "replace": "        except EOFError:\n            ans = \"y\"\n        except RuntimeError:\n            ans = \"\"",
    },
    {
        "name": "[自查][cmd_rm] 开头不清过期临时目录（崩溃留下的登录副本只要一直用 rm 就没人清）",
        "find": "def cmd_rm(args) -> int:\n    cleanup_stale()\n",
        "replace": "def cmd_rm(args) -> int:\n",
    },
    {
        "name": "[自查][cmd_add] --from 空串不报错（空串被当成当前目录去导入）",
        "find": "    if args.from_dir is not None and not args.from_dir.strip():",
        "replace": "    if False and args.from_dir is not None and not args.from_dir.strip():",
    },
    {
        "name": "[自查][cmd_add] 开始之前不先处理没做完的切换（让人白登录一遍，存的时候才卡住）",
        "find": "    with pool_lock():\n        recover_journal(print)  # 有没做完的切换先了结；了结不了就停在这里，别让人白登录一遍\n",
        "replace": "",
    },
    {
        "name": "[自查][cmd_save] 开头不清过期临时目录（崩溃留下的登录副本只要一直用 save 就没人清）",
        "find": "def cmd_save(args) -> int:\n    cleanup_stale()\n",
        "replace": "def cmd_save(args) -> int:\n",
    },
    {
        "name": "[自查][_bj] 换算北京时间时不接溢出（9999 年这类顶到头的时间让 status / recover / pause 报意外错误）",
        "find": "    try:\n        return label + t.astimezone(BJT).strftime(fmt)\n    except (OverflowError, ValueError):\n        return f\"{t.isoformat()}（换算不了北京时间，照原样显示）\"",
        "replace": "    return label + t.astimezone(BJT).strftime(fmt)",
    },

    # ==================================================================== 自查第二遍（docs/PLAN-0.5.md 第九节）
    # 切换单子、正向放入与记录校验
    {
        "name": "[自查2][switch_plan] 把两边内容相同且存在的文件也放进单子（重写了本不该碰的文件）",
        "find": "    ops = [(rel, target[rel]) for rel in TOKEN_FILES if rel in target and before.get(rel) != target[rel]]\n    ops += [(rel, None) for rel in TOKEN_FILES if rel not in target and rel in before]\n    ops += [(rel, target.get(rel)) for rel in AUX_FILES if before.get(rel) != target.get(rel)]\n",
        "replace": "    ops = [(rel, target[rel]) for rel in TOKEN_FILES if rel in target]\n    ops += [(rel, None) for rel in TOKEN_FILES if rel not in target and rel in before]\n    ops += [(rel, target.get(rel)) for rel in AUX_FILES if rel in before or rel in target]\n",
    },
    {
        "name": "[自查2][switch_plan] 先动附属文件、再动令牌文件（切换半途可留下目标附属文件和原令牌）",
        "find": "    ops = [(rel, target[rel]) for rel in TOKEN_FILES if rel in target and before.get(rel) != target[rel]]\n    ops += [(rel, None) for rel in TOKEN_FILES if rel not in target and rel in before]\n    ops += [(rel, target.get(rel)) for rel in AUX_FILES if before.get(rel) != target.get(rel)]\n",
        "replace": "    ops = [(rel, target.get(rel)) for rel in AUX_FILES if before.get(rel) != target.get(rel)]\n    ops += [(rel, target[rel]) for rel in TOKEN_FILES if rel in target and before.get(rel) != target[rel]]\n    ops += [(rel, None) for rel in TOKEN_FILES if rel not in target and rel in before]\n",
    },
    {
        "name": "[自查2][switch_plan] 先拿走多余令牌再放入目标令牌（只剩一个旧文件时中途会变成没登录）",
        "find": "    ops = [(rel, target[rel]) for rel in TOKEN_FILES if rel in target and before.get(rel) != target[rel]]\n    ops += [(rel, None) for rel in TOKEN_FILES if rel not in target and rel in before]\n    ops += [(rel, target.get(rel)) for rel in AUX_FILES if before.get(rel) != target.get(rel)]\n",
        "replace": "    ops = [(rel, None) for rel in TOKEN_FILES if rel not in target and rel in before]\n    ops += [(rel, target[rel]) for rel in TOKEN_FILES if rel in target and before.get(rel) != target[rel]]\n    ops += [(rel, target.get(rel)) for rel in AUX_FILES if before.get(rel) != target.get(rel)]\n",
    },
    {
        "name": "[自查2][new_journal] 初始 step 错记为整张单子（还没动手就把没碰过的文件算成碰过）",
        "find": "            \"target_email\": temail, \"target_files\": tfiles, \"step\": 0}",
        "replace": "            \"target_email\": temail, \"target_files\": tfiles, \"step\": len(switch_plan(before, tfiles))}",
    },
    {
        "name": '[自查2][do_switch] 先放文件再记 step 并落盘（中断后撤回不知道已动了文件）',
        "find": ('        for i, op in enumerate(plan):\n'
                 '            # 磁盘先记意图，本进程到写成才前进。replace 成功而目录同步失败时，也要纠正磁盘进度。\n'
                 '            try:\n'
                 '                write_journal(dict(journal, step=i + 1))\n'
                 '            except BaseException:\n'
                 '                with contextlib.suppress(OSError):\n'
                 '                    write_journal(journal)\n'
                 '                raise\n'
                 '            journal["step"] = i + 1\n'
                 '            _run_ops(home(), [op], expect=before)\n'),
        "replace": ('        for i, op in enumerate(plan):\n'
                    '            _run_ops(home(), [op], expect=before)\n'
                    '            # 磁盘先记意图，本进程到写成才前进。replace 成功而目录同步失败时，也要纠正磁盘进度。\n'
                    '            try:\n'
                    '                write_journal(dict(journal, step=i + 1))\n'
                    '            except BaseException:\n'
                    '                with contextlib.suppress(OSError):\n'
                    '                    write_journal(journal)\n'
                    '                raise\n'
                    '            journal["step"] = i + 1\n'),
    },
    {
        "name": '[自查2][do_switch] 放入前只改内存中的 step 不落盘（进程被杀时记录仍是零步）',
        "find": ('        for i, op in enumerate(plan):\n'
                 '            # 磁盘先记意图，本进程到写成才前进。replace 成功而目录同步失败时，也要纠正磁盘进度。\n'
                 '            try:\n'
                 '                write_journal(dict(journal, step=i + 1))\n'
                 '            except BaseException:\n'
                 '                with contextlib.suppress(OSError):\n'
                 '                    write_journal(journal)\n'
                 '                raise\n'
                 '            journal["step"] = i + 1\n'
                 '            _run_ops(home(), [op], expect=before)\n'),
        "replace": ('        for i, op in enumerate(plan):\n'
                    '            journal["step"] = i + 1\n'
                    '            _run_ops(home(), [op], expect=before)\n'),
    },
    {
        "name": '[自查2][do_switch] 放入前 step 少记一步（撤回漏掉最后动过的文件）',
        "find": ('        for i, op in enumerate(plan):\n'
                 '            # 磁盘先记意图，本进程到写成才前进。replace 成功而目录同步失败时，也要纠正磁盘进度。\n'
                 '            try:\n'
                 '                write_journal(dict(journal, step=i + 1))\n'
                 '            except BaseException:\n'
                 '                with contextlib.suppress(OSError):\n'
                 '                    write_journal(journal)\n'
                 '                raise\n'
                 '            journal["step"] = i + 1\n'
                 '            _run_ops(home(), [op], expect=before)\n'),
        "replace": ('        for i, op in enumerate(plan):\n'
                    '            # 磁盘先记意图，本进程到写成才前进。replace 成功而目录同步失败时，也要纠正磁盘进度。\n'
                    '            try:\n'
                    '                write_journal(dict(journal, step=i))\n'
                    '            except BaseException:\n'
                    '                with contextlib.suppress(OSError):\n'
                    '                    write_journal(journal)\n'
                    '                raise\n'
                    '            journal["step"] = i\n'
                    '            _run_ops(home(), [op], expect=before)\n'),
    },
    {
        "name": '[自查2][do_switch] 放入每个文件前不核对它还是切换前的内容（覆盖最后一次现场检查之后的外部改动）',
        "find": '            _run_ops(home(), [op], expect=before)\n',
        "replace": '            _run_ops(home(), [op], expect=None)\n',
    },
    {
        "name": '[自查2][load_journal] 完全不验 step（步数类型错误或越界也允许指挥恢复）',
        "find": '              and ("step" not in j or (type(step) is int and 0 <= step <= len(plan)))\n',
        "replace": '',
    },
    {
        "name": '[自查2][load_journal] 把布尔值当合法的 step（True 和 False 被当成一步和零步）',
        "find": '              and ("step" not in j or (type(step) is int and 0 <= step <= len(plan)))\n',
        "replace": '              and ("step" not in j or (isinstance(step, int) and 0 <= step <= len(plan)))\n',
    },
    {
        "name": '[自查2][load_journal] 不验 step 上界（比计划还长的步数被接受）',
        "find": '              and ("step" not in j or (type(step) is int and 0 <= step <= len(plan)))\n',
        "replace": '              and ("step" not in j or (type(step) is int and step >= 0))\n',
    },
    {
        "name": '[自查2][load_journal] 先验身份再统一写法（可读文本以 b64 存入时错判身份）',
        "find": ('        j["before"] = _canonical_files(j["before"])\n'
                 '        j["target_files"] = _canonical_files(j["target_files"])\n'
                 '        for k in ("status_aux", "verified_aux"):\n'
                 '            if k in j:\n'
                 '                j[k] = _canonical_files(j[k])\n'
                 '        step = j.get("step")  # 没有这一项的（手写的记录）按「每个文件都可能碰过」算，见 _rollback\n'
                 '        undone = j.get("undone", [])\n'
                 '        plan = switch_plan(j["before"], j["target_files"])\n'
                 '        ok = (isinstance(undone, list) and all(isinstance(r, str) and r in KNOWN_FILES for r in undone)\n'
                 '              and len(set(undone)) == len(undone)\n'
                 '              and is_login_of(j["target_files"], j["target_email"])\n'
                 '              and j.get("before_state") == ident(j["before"])[0]\n'),
        "replace": ('        identity_ok = (is_login_of(j["target_files"], j["target_email"])\n'
                    '                       and j.get("before_state") == ident(j["before"])[0])\n'
                    '        j["before"] = _canonical_files(j["before"])\n'
                    '        j["target_files"] = _canonical_files(j["target_files"])\n'
                    '        for k in ("status_aux", "verified_aux"):\n'
                    '            if k in j:\n'
                    '                j[k] = _canonical_files(j[k])\n'
                    '        step = j.get("step")  # 没有这一项的（手写的记录）按「每个文件都可能碰过」算，见 _rollback\n'
                    '        undone = j.get("undone", [])\n'
                    '        plan = switch_plan(j["before"], j["target_files"])\n'
                    '        ok = (isinstance(undone, list) and all(isinstance(r, str) and r in KNOWN_FILES for r in undone)\n'
                    '              and len(set(undone)) == len(undone)\n'
                    '              and identity_ok\n'),
    },
    # 撤回范围与文件归属
    {
        "name": "[自查2][_rollback] 不管 touched，连计划之外的文件也拿来撤回（没碰过的文件可能被覆盖或使撤回卡住）",
        "find": "    touched = {rel for rel, _c in plan[:step]} - set(skip) - already",
        "replace": "    touched = set(KNOWN_FILES) - set(skip) - already",
    },
    {
        "name": "[自查2][_rollback] touched 不去掉 skip（明确知道是外部改过的文件也按碰过处理）",
        "find": "    touched = {rel for rel, _c in plan[:step]} - set(skip) - already",
        "replace": "    touched = {rel for rel, _c in plan[:step]} - already",
    },
    {
        "name": "[自查2][_rollback] 撤回把未执行的后续步骤也算成碰过（内容像目标就撤掉）",
        "find": "    touched = {rel for rel, _c in plan[:step]} - set(skip) - already",
        "replace": "    touched = {rel for rel, _c in plan} - set(skip) - already",
    },
    {
        "name": "[自查2][_rollback] 手写记录没有 step 时按零步处理（已放入的文件留在现场）",
        "find": "        step = len(plan)  # 记录里没写做到第几步：按每个文件都可能碰过算",
        "replace": "        step = 0  # 记录里没写做到第几步：按每个文件都可能碰过算",
    },
    {
        "name": "[自查2][_rollback] 碰过的附属文件归属不明时跳过它继续了结（应当卡住留记录）",
        "find": '    for rel in AUX_FILES:\n        if rel not in touched:\n            continue  # 不自动改写；仍由 check_group 检查撤回后会跟着哪个登录。\n        c, old = cur.files.get(rel), before.get(rel)\n        if c == old:\n            continue\n        if ours(rel):\n            ops.append((rel, old))\n        else:\n            unsure.append(rel)\n',
        "replace": '    for rel in AUX_FILES:\n        if rel not in touched:\n            continue  # 不自动改写；仍由 check_group 检查撤回后会跟着哪个登录。\n        c, old = cur.files.get(rel), before.get(rel)\n        if c == old:\n            continue\n        if ours(rel):\n            ops.append((rel, old))\n        else:\n            continue\n',
    },
    {
        "name": "[自查2][_rollback] 碰过的附属文件归属不明时直接拿旧快照盖回（应当卡住不动）",
        "find": '    for rel in AUX_FILES:\n        if rel not in touched:\n            continue  # 不自动改写；仍由 check_group 检查撤回后会跟着哪个登录。\n        c, old = cur.files.get(rel), before.get(rel)\n        if c == old:\n            continue\n        if ours(rel):\n            ops.append((rel, old))\n        else:\n            unsure.append(rel)\n',
        "replace": '    for rel in AUX_FILES:\n        if rel not in touched:\n            continue  # 不自动改写；仍由 check_group 检查撤回后会跟着哪个登录。\n        c, old = cur.files.get(rel), before.get(rel)\n        if c == old:\n            continue\n        if ours(rel):\n            ops.append((rel, old))\n        else:\n            ops.append((rel, old))\n',
    },
    {
        "name": "[自查2][_rollback] 不查被拿走的登录是否已经在别的文件名下（又把旧快照放回去）",
        "find": "            if c is None and _secret(old) in live_secrets:",
        "replace": "            if False and c is None and _secret(old) in live_secrets:",
    },
    # 撤回进度 undone
    {
        "name": "[自查2][_rollback] 先撤文件、再记 undone 并落盘（中断后不能判断前一步已经撤好）",
        "find": "                j[\"undone\"] = [r for r in (j.get(\"undone\") or []) if r != rel] + [rel]\n                write_journal(j)\n                _run_ops(home(), [(rel, content)], expect=cur.files)\n",
        "replace": "                _run_ops(home(), [(rel, content)], expect=cur.files)\n                j[\"undone\"] = [r for r in (j.get(\"undone\") or []) if r != rel] + [rel]\n                write_journal(j)\n",
    },
    {
        "name": "[自查2][_rollback] 撤文件前只更新内存的 undone 不落盘（重启后忘记已经撤过哪些）",
        "find": "                j[\"undone\"] = [r for r in (j.get(\"undone\") or []) if r != rel] + [rel]\n                write_journal(j)\n                _run_ops(home(), [(rel, content)], expect=cur.files)\n",
        "replace": "                j[\"undone\"] = [r for r in (j.get(\"undone\") or []) if r != rel] + [rel]\n                _run_ops(home(), [(rel, content)], expect=cur.files)\n",
    },
    {
        "name": "[自查2][_rollback] 撤回重试时只追加 undone 不移除同路径的旧条目（重复路径使记录判坏）",
        "find": "                j[\"undone\"] = [r for r in (j.get(\"undone\") or []) if r != rel] + [rel]\n",
        "replace": "                j[\"undone\"] = (j.get(\"undone\") or []) + [rel]\n",
    },
    {
        "name": "[自查2][_rollback] 忽略前次撤回已经撤好的文件（把别人之后的改动重新算成目标留下的）",
        "find": "    already = set(undone[:-1]) - set(skip)",
        "replace": "    already = set() - set(skip)",
    },
    {
        "name": "[自查2][_rollback] 把 undone 最后一个文件也算成肯定已经撤好（其实还没动时就不能接着撤）",
        "find": "    already = set(undone[:-1]) - set(skip)",
        "replace": "    already = set(undone) - set(skip)",
    },
    {
        "name": "[自查2][_rollback] 已撤好的文件又变样时不检查（一般分支直接清记录）",
        "find": "    unsure += changed_since_undone()  # 上次已经撤回成切换前的了，之后又被改了：谁改的、要不要再撤，分不清",
        "replace": "",
    },
    {
        "name": "[自查2][_rollback] 已撤好的原号令牌自行刷新也算外来改动（不必要地卡住撤回）",
        "find": "            if c == before.get(rel) or (rel in TOKEN_FILES and c is not None and _secret(c) in b_secrets):",
        "replace": "            if c == before.get(rel):",
    },
    {
        "name": '[自查2][load_journal] 不查 undone 是否有重复路径（歧义的撤回进度也被接受）',
        "find": '              and len(set(undone)) == len(undone)\n',
        "replace": '',
    },
    {
        "name": '[自查2][load_journal] undone 放行未知路径和非字符串元素（坏记录仍可指挥撤回）',
        "find": ('        ok = (isinstance(undone, list) and all(isinstance(r, str) and r in KNOWN_FILES for r in undone)\n'
                  '              and len(set(undone)) == len(undone)'),
        "replace": '        ok = (isinstance(undone, list) and len(set(map(repr, undone))) == len(undone)',
    },
    # 切换前已经带着目标登录的撤回分支
    {
        "name": "[自查2][_rollback] 带着目标登录时不看碰过的范围（整组逐文件比较，无关文件改动也会卡住或被覆盖）",
        "find": '        for rel in AUX_FILES + TOKEN_FILES:\n            if rel not in touched:\n                continue\n            c, old = cur.files.get(rel), before.get(rel)\n            if c == old:\n                continue\n            if ours(rel):\n                (removals if old is None and rel in TOKEN_FILES else ops).append((rel, old))\n            else:\n                unsure.append(rel)\n',
        "replace": '        for rel in AUX_FILES + TOKEN_FILES:\n            if rel in already:\n                continue\n            c, old = cur.files.get(rel), before.get(rel)\n            if c == old:\n                continue\n            if ours(rel):\n                (removals if old is None and rel in TOKEN_FILES else ops).append((rel, old))\n            else:\n                unsure.append(rel)\n',
    },
    {
        "name": "[自查2][_rollback] 带着目标登录时把「同次登录」冒充逐字节相等（碰过的令牌内容不是目标或 seen 也覆盖）",
        "find": '        for rel in AUX_FILES + TOKEN_FILES:\n            if rel not in touched:\n                continue\n            c, old = cur.files.get(rel), before.get(rel)\n            if c == old:\n                continue\n            if ours(rel):\n                (removals if old is None and rel in TOKEN_FILES else ops).append((rel, old))\n            else:\n                unsure.append(rel)\n',
        "replace": '        for rel in AUX_FILES + TOKEN_FILES:\n            if rel not in touched:\n                continue\n            c, old = cur.files.get(rel), before.get(rel)\n            if c == old:\n                continue\n            if ours(rel) or (rel in TOKEN_FILES and c is not None and _secret(c) in t_secrets):\n                (removals if old is None and rel in TOKEN_FILES else ops).append((rel, old))\n            else:\n                unsure.append(rel)\n',
    },
    {
        "name": "[自查2][_rollback] 带着目标登录时有第三者令牌就直接了结（混着或认不出的第三者令牌本应卡住）",
        "find": "            if not live & (b_secrets | t_secrets) and ident(cur.files)[0] == \"ok\":",
        "replace": "            if True:",
    },
    {
        "name": "[自查2][_rollback] 带着目标登录时把完整第三者登录也当成不明现场（本应保持现场并清记录）",
        "find": "            if not live & (b_secrets | t_secrets) and ident(cur.files)[0] == \"ok\":",
        "replace": "            if False:",
    },
    {
        "name": "[自查2][_rollback] 带着目标登录时不检查上次已撤好的文件是否又变样（本应留下记录）",
        "find": "        unsure += changed_since_undone()\n        if unsure:\n            return stuck_unsure(unsure)",
        "replace": "        if unsure:\n            return stuck_unsure(unsure)",
    },
    {
        "name": "[自查2][_rollback] 带着目标登录时即使最终没有逐字节恢复也报 restored（有没碰过的文件被改动却接着试下一个号）",
        "find": "        after = run(ops + removals)\n        if isinstance(after, Out):\n            return after\n        clear_journal()\n        if after == before:\n            return Out(\"restored\", f\"已恢复到{back}\")\n        return Out(\"settled\", \"已把这次放进去的撤掉；这次切换没碰过的文件后来被改过，保持现场的样子没动\")\n",
        "replace": "        after = run(ops + removals)\n        if isinstance(after, Out):\n            return after\n        clear_journal()\n        if True:\n            return Out(\"restored\", f\"已恢复到{back}\")\n        return Out(\"settled\", \"已把这次放进去的撤掉；这次切换没碰过的文件后来被改过，保持现场的样子没动\")\n",
    },
    # 验证、补看 seen 与打断时说明
    {
        "name": "[自查2][do_switch] 没有尚待核对的 agy 调用也补看 seen（把验证之外的外部改动算成目标留下的）",
        "find": "            if seen[\"unchecked\"] and not skip:",
        "replace": "            if not skip:",
    },
    {
        "name": "[自查2][do_switch] 有尚待核对的 agy 调用也不补看 seen（中断时拿过期快照撤回）",
        "find": "            if seen[\"unchecked\"] and not skip:",
        "replace": "            if False:",
    },
    {
        "name": '[自查2][_verify_target] 启动目标身份的 agy 后不设 unchecked（中断后不知道需要补看）',
        "find": '        seen["unchecked"] = True\n',
        "replace": '',
    },
    {
        "name": '[自查2][_verify_target] 开始核对时 still 不清 unchecked（验证之后出了事又补看，误认外部改动）',
        "find": '        seen["unchecked"] = False\n',
        "replace": '',
    },
    {
        "name": "[自查2][do_switch] 不说切换被打断后的撤回结果（记录刚写下就中断时不说登录没有变）",
        "find": "        say(f\"切换被打断，{out.msg}。\")\n        raise",
        "replace": "        raise",
    },
    {
        "name": '[自查2][do_switch] 撤回再次被打断时不说记录留着供下次续撤',
        "find": '            say(f"切到 #{idx + 1} {temail} 没成{because}，撤回又被打断；{status}。")\n',
        "replace": '',
    },
    {
        "name": "[自查2][do_switch] 撤回已完成但记被拒结果时中断，不说账号池结果还没写完",
        "find": '            say(f"切到 #{idx + 1} {temail} 没成（{vf.reason}），{out.msg}；正要把这次的结果记进账号池时被打断。"\n                + interrupted_notice())\n',
        "replace": "",
    },
    {
        "name": "[自查2][do_switch] 把首次写切换记录和紧接的现场核对移到 try 外（还没放文件就中断时无人收尾）",
        "find": "    try:\n        # 写记录之前、之后各看一眼现场，变了就不动\n        with (gate() if gate else contextlib.nullcontext()):\n            if not unchanged():\n                raise Aborted(\"agy 的登录刚被别的程序改了，这次没切\")\n            write_journal(journal)\n        if not unchanged():\n            clear_journal()\n            raise Aborted(\"agy 的登录刚被别的程序改了，这次没切\")\n",
        "replace": "    # 写记录之前、之后各看一眼现场，变了就不动\n    with (gate() if gate else contextlib.nullcontext()):\n        if not unchanged():\n            raise Aborted(\"agy 的登录刚被别的程序改了，这次没切\")\n        write_journal(journal)\n    if not unchanged():\n        clear_journal()\n        raise Aborted(\"agy 的登录刚被别的程序改了，这次没切\")\n    try:\n",
    },
    # 候选冷却与登录状态重置
    {
        "name": "[自查2][do_switch] 每次被拒都记成 1（连着被拒的候选永远达不到冷却门槛）",
        "find": "        target[\"live_rejects\"] = (n if isinstance(n, int) and not isinstance(n, bool) and n > 0 else 0) + 1",
        "replace": "        target[\"live_rejects\"] = 1",
    },
    {
        "name": '[自查2][do_switch] 记了被拒次数却不更新最近被拒时间（不能按本次被拒计算冷却期）',
        "find": '            target["live_rejected_at"] = now_iso()\n',
        "replace": '',
    },
    {
        "name": "[自查2][do_switch] 验证成功不清 live_rejects 和 live_rejected_at（旧失败仍影响自动切换）",
        "find": "\n        target.pop(\"live_rejects\", None)\n        target.pop(\"live_rejected_at\", None)",
        "replace": "",
    },
    {
        "name": "[自查2][cmd_save] 验证成功不清 live_rejects 和 live_rejected_at（旧失败仍影响自动切换）",
        "find": "\n        acc.pop(\"live_rejects\", None)\n        acc.pop(\"live_rejected_at\", None)",
        "replace": "",
    },
    {
        "name": "[自查2][_import_login] 验证成功不清 live_rejects 和 live_rejected_at（旧失败仍影响自动切换）",
        "find": "\n            acc.pop(\"live_rejects\", None)\n            acc.pop(\"live_rejected_at\", None)",
        "replace": "",
    },
    {
        "name": "[自查2][_cooling] 次数门槛多等一次（连着被拒两次还不冷却）",
        "find": "    if isinstance(n, bool) or not isinstance(n, int) or n < LIVE_REJECT_LIMIT:",
        "replace": "    if isinstance(n, bool) or not isinstance(n, int) or n <= LIVE_REJECT_LIMIT:",
    },
    {
        "name": "[自查2][_cooling] 用短的 retry_failed 代替 broken_retry 冷却（不够间隔就再试）",
        "find": "    return age < cfg[\"broken_retry\"]",
        "replace": "    return age < cfg[\"retry_failed\"]",
    },
    {
        "name": "[自查2][_cooling] 到了冷却截止时间仍不让试（边界应可重试）",
        "find": "    return age < cfg[\"broken_retry\"]",
        "replace": "    return age <= cfg[\"broken_retry\"]",
    },
    {
        "name": "[自查2][_cooling] 冷却没有可用的时间戳时不再保守跳过",
        "find": '        return _parse_time(at) is None  # 格式坏时仍限频；未来日期不无限冷却',
        "replace": '        return False',
    },
    {
        "name": '[自查2][_auto_cycle] 冷却中的号仍进候选名单并可被选中（两处候选检查都忽略冷却）',
        "find": ('\n'
                  '            if cooling(a):'),
        "replace": ('\n'
                     '            if False and cooling(a):'),
        "count": 2,
    },
    {
        "name": "[自查2][_auto_cycle] 冷却候选虽然不会被选中，仍然去临时目录查额度（应直接跳过）",
        "find": "            if cooling(a):\n                notes.append(f\"{a['email']} 连着 {a['live_rejects']} 次换过去都没验证过，先不试它\")\n                continue\n",
        "replace": "            if cooling(a):\n                notes.append(f\"{a['email']} 连着 {a['live_rejects']} 次换过去都没验证过，先不试它\")\n",
    },
    {
        "name": "[自查2][_auto_cycle] 跳过冷却候选却不说已经连着被拒几次",
        "find": "            if cooling(a):\n                notes.append(f\"{a['email']} 连着 {a['live_rejects']} 次换过去都没验证过，先不试它\")\n                continue\n",
        "replace": "            if cooling(a):\n                continue\n",
    },
    {
        "name": '[自查2][replace_login] 换成另一次登录时仍继承旧登录的冷却字段',
        "find": '                "live_rejects", "live_rejected_at", "auto_recheck")',
        "replace": '                "auto_recheck")',
    },
    {
        "name": "[自查2][cmd_use] 手动换号也受自动冷却限制（显式点名的候选不应被冷却挡住）",
        "find": "        res = do_switch(pool, idx, live.snap.files, say=print)",
        "replace": "        if _cooling(pool[\"accounts\"][idx], load_config()[0]):\n            raise SwapError(\"该账号正在冷却，暂不能切换\")\n        res = do_switch(pool, idx, live.snap.files, say=print)",
    },
    {
        "name": '[自查2][query_account] 在临时目录查额度成功也清冷却（没有在现场验证成功却能再被自动选中）',
       "find": '        record_check(acc, q, files=take if q.usage else None, isolated=True)\n',
        "replace": ('        record_check(acc, q, files=take if q.usage else None, isolated=True)\n'
                     '        if q.usage:\n'
                     '            acc.pop("live_rejects", None)\n'
                     '            acc.pop("live_rejected_at", None)\n'),
    },
    # 命令行错误、提示与隔离目录
    {
        "name": "[自查2][pool_lock] 锁等超时又抛通用 SwapError（status 无法区分池被占和普通错误）",
        "find": "                    raise LockBusy(f\"别的 agyswap",
        "replace": "                    raise SwapError(f\"别的 agyswap",
    },
    {
        "name": '[自查2][cmd_status] 把所有 SwapError 都说成账号池被占（找不到 agy 也报忙并成功退出）',
        "find": ('    except LockBusy:\n'
                  '        pool = load_pool()'),
        "replace": ('    except SwapError:\n'
                     '        pool = load_pool()'),
    },
    {
        "name": "[自查2][check_env] 只比较解析后的路径，不先拒绝相对 XDG_CONFIG_HOME（当前目录下恰好解析成默认目录也应拒绝）",
        "find": "    if xdg and (not os.path.isabs(xdg)  # 相对路径指到哪儿取决于在哪个目录运行，我们起 agy 时的目录又不一样\n                or os.path.realpath(xdg) != os.path.realpath(os.path.join(home(), \".config\"))):\n",
        "replace": "    if xdg and os.path.realpath(xdg) != os.path.realpath(os.path.join(home(), \".config\")):\n",
    },
    {
        "name": "[自查2][save_pool] 写 JSON 不接 RecursionError（写不了的嵌套数据报成意外错误）",
        "find": "    except (ValueError, RecursionError) as e:\n        raise SwapError(f\"账号池里有存不了的内容",
        "replace": "    except ValueError as e:\n        raise SwapError(f\"账号池里有存不了的内容",
    },
    {
        "name": "[自查2][cmd_config] 写 JSON 不接 RecursionError（写不了的嵌套数据报成意外错误）",
        "find": "        except (ValueError, RecursionError) as e:\n            raise SwapError(f\"配置文件 {config_path()} 里有存不了的内容",
        "replace": "        except ValueError as e:\n            raise SwapError(f\"配置文件 {config_path()} 里有存不了的内容",
    },
    {
        "name": '[自查2][classify_error] 判断认证错误前不去 ANSI（颜色插进服务名或错误关键词就认不出）',
        "find": '    stdout = ANSI_RE.sub("", stdout or "")\n    streams = (stdout, *(ANSI_RE.sub("", stream or "") for stream in other_streams))',
        "replace": '    stdout = stdout or ""\n    streams = (stdout, *(stream or "" for stream in other_streams))',
    },
    {
        "name": "[自查2][_bad_journal_hint] 不清洗坏记录里的目标字段（把控制字符和令牌样的串都直接打印）",
        "find": "        shown = _redact(\"\".join(ch if ch.isprintable() else \"?\" for ch in to.strip()))[:80]",
        "replace": "        shown = to.strip()[:80]",
    },
    {
        "name": "[自查2][_bad_journal_hint] 坏记录里只遮令牌不清控制字符",
        "find": "        shown = _redact(\"\".join(ch if ch.isprintable() else \"?\" for ch in to.strip()))[:80]",
        "replace": "        shown = _redact(to.strip())[:80]",
    },
    {
        "name": "[自查2][_bad_journal_hint] 坏记录里只清控制字符不遮令牌",
        "find": "        shown = _redact(\"\".join(ch if ch.isprintable() else \"?\" for ch in to.strip()))[:80]",
        "replace": "        shown = \"\".join(ch if ch.isprintable() else \"?\" for ch in to.strip())[:80]",
    },
    {
        "name": "[自查2][_bj] 换算溢出后把未换算的时间仍标作北京时间",
        "find": "        return f\"{t.isoformat()}（换算不了北京时间，照原样显示）\"",
        "replace": "        return f\"北京时间 {t.strftime(fmt)}\"",
    },
    {
        "name": "[自查2][cmd_recover] 自动办法卡住时不带出原话（看不出哪个文件、为什么没了结）",
        "find": "            print(f\"自动的办法没能了结：{out.msg}。\")",
        "replace": "            print(\"自动的办法没能了结。\")",
    },
    {
        "name": "[自查2][cmd_recover] 自动办法可能只撤了一部分却一律说没有动它",
        "find": "            print(f\"自动的办法没能了结：{out.msg}。\")",
        "replace": "            print(f\"自动的办法没能了结：{out.msg}。没有动它。\")",
    },
    {
        "name": "[自查2][cmd_list] 被打断或出错时不把攒下的提示先写到标准错误",
        "find": "        for w in warn:\n            print(w, file=sys.stderr)\n        raise",
        "replace": "        raise",
    },
    {
        "name": "[自查2][cmd_list] 正常显示在标准输出打了一次，又把同一批提示重复打到标准错误",
        "find": "    shown, warn[:] = list(warn), []  # 这几句马上就打印了，清空，免得打印途中出错又在上一层重说一遍\n    for w in shown:\n        print(w)\n    return 0\n",
        "replace": "    shown, warn[:] = list(warn), []  # 这几句马上就打印了，清空，免得打印途中出错又在上一层重说一遍\n    for w in shown:\n        print(w)\n        print(w, file=sys.stderr)\n    return 0\n",
    },
    {
        "name": "[自查2][cmd_list] 正常输出前不清空待报提示（输出途中出错，已经说过的提示再说一遍）",
        "find": "    shown, warn[:] = list(warn), []  # 这几句马上就打印了，清空，免得打印途中出错又在上一层重说一遍\n    for w in shown:\n        print(w)\n    return 0\n",
        "replace": "    shown = list(warn)  # 这几句马上就打印了，清空，免得打印途中出错又在上一层重说一遍\n    for w in shown:\n        print(w)\n    return 0\n",
    },
    {
        "name": "[自查2][cmd_add] 先建 login-* 再找 agy（找不到程序时留空目录）",
        "find": "        agy = agy_bin()  # 找不到 agy 就在建临时目录之前报出来\n        tmp = tempfile.mkdtemp(prefix=\"login-\", dir=data_dir())",
        "replace": "        tmp = tempfile.mkdtemp(prefix=\"login-\", dir=data_dir())\n        agy = agy_bin()  # 找不到 agy 就在建临时目录之前报出来",
    },
    {
        "name": '[自查2][cmd_add] 启动 agy 抛 OSError 时没标记清理（没有执行权限也留下无用的 login-*）',
        "find": '                keep = _auth_leftovers(tmp, known=True)\n                note =',
        "replace": '                keep = True\n                note =',
    },
    {
        "name": "[自查2][_stdin_is_tty] 直接问 sys.stdin.isatty（标准输入没开时 add / rm 报意外错误）",
        "find": "    try:\n        return bool(sys.stdin) and sys.stdin.isatty()\n    except (AttributeError, ValueError, OSError):\n        return False",
        "replace": "    return sys.stdin.isatty()",
    },
    {
        "name": "[自查2][cmd_rm] 确认时不接关闭标准输入引起的 RuntimeError（应当按没同意处理）",
        "find": "        except (EOFError, RuntimeError):  # 没输入就结束了（Ctrl-D、管道关了、标准输入根本没开）：当成没同意",
        "replace": "        except EOFError:  # 没输入就结束了（Ctrl-D、管道关了、标准输入根本没开）：当成没同意",
    },

    # ==================================================================== 第四轮审查（I01–I26）
    {
        "name": '[审查4] I01 升级旧池备份只 flush、不 fsync 文件',
        "find": '            os.fsync(out.fileno())',
        "replace": (
            '            if prefix.startswith("replaced-"):\n'
            '                os.fsync(out.fileno())'
        ),
    },
    {
        "name": '[审查4] I02 普通 replaced 备份只 flush、不 fsync 文件',
        "find": '            os.fsync(out.fileno())',
        "replace": (
            '            if prefix.startswith("accounts.json.before-"):\n'
            '                os.fsync(out.fileno())'
        ),
    },
    {
        "name": '[审查4] I03 unmanaged 只保留最后一个被删登录的指纹',
        "find": '            pool["unmanaged"] = marks[-UNMANAGED_KEEP:]',
        "replace": '            pool["unmanaged"] = marks[-1:]',
    },
    {
        "name": '[审查4] I04 rm 仅凭当前索引记 unmanaged，不检查读取完整性和登录冲突',
        "find": '        is_live = not uncertain and live.managed and live.idx == i',
        "replace": '        is_live = live.idx == i',
    },
    {
        "name": '[审查4] I05 add --from 跳过读取来源之前的旧事务恢复',
        "find": '    with pool_lock():\n        recover_journal(print)  # 有没做完的切换先了结；了结不了就停在这里，别让人白登录一遍',
        "replace": '    if args.from_dir is None:\n        with pool_lock():\n            recover_journal(print)',
    },
    {
        "name": '[审查4] I06 交互式 rm 也只接受完整邮箱或编号',
        "find": 'idx = resolve(pool, args.target, live.idx, exact_only=args.yes)',
        "replace": 'idx = resolve(pool, args.target, live.idx, exact_only=True)',
    },
    {
        "name": '[审查4] I07 status 调 agy 时不再持池锁',
        "find": (
            '            else:\n'
            '                st, reported, out = login_status(diagnostic=True)\n'
            '                after = Live(pool)\n'
            '                if (after.snap.problems or after.state != live.state or after.email != live.email\n'
            '                        or (live.state == "ok" and not same_login(after.snap.files, live.snap.files))):\n'
            '                    st, out = "changed", "查询时登录变了或读不全，这次结果不算"\n'
            '                if st == "in" and (after.state != "ok" or not reported or reported.lower() != after.email.lower()):\n'
            '                    st, out = "mismatch", f"{out}（与本地登录身份不一致，无法确认认证来源）"\n'
            '                live = after\n'
        ),
        "replace": (
            '            else:\n'
            '                st = "awaiting-query"\n'
            '        if st == "awaiting-query":\n'
            '            st, reported, out = login_status(diagnostic=True)\n'
            '            after = Live(pool)\n'
            '            if (after.snap.problems or after.state != live.state or after.email != live.email\n'
            '                    or (live.state == "ok" and not same_login(after.snap.files, live.snap.files))):\n'
            '                st, out = "changed", "查询时登录变了或读不全，这次结果不算"\n'
            '            if st == "in" and (after.state != "ok" or not reported or reported.lower() != after.email.lower()):\n'
            '                st, out = "mismatch", f"{out}（与本地登录身份不一致，无法确认认证来源）"\n'
            '            live = after\n'
        ),
    },
    {
        "name": '[审查4] I08 XDG_CONFIG_HOME 指向另一绝对路径也放行（仍拒绝相对路径）',
        "find": ('    if xdg and (not os.path.isabs(xdg)  # 相对路径指到哪儿取决于在哪个目录运行，我们起 agy 时的目录又不一样\n'
                  '                or os.path.realpath(xdg) != os.path.realpath(os.path.join(home(), ".config"))):'),
        "replace": '    if xdg and not os.path.isabs(xdg):',
    },
    {
        "name": '[审查4] I09 共享登录时不逐字节核对碰过的文件是否等于 target 或 seen',
        "find": '            if ours(rel):\n                (removals if old is None and rel in TOKEN_FILES else ops).append((rel, old))',
        "replace": ('            if c != old:\n'
                  '                (removals if old is None and rel in TOKEN_FILES else ops).append((rel, old))'),
    },
    {
        "name": '[审查4] I10 before 分支漏补被本次拿走且已完全消失的新版登录文件',
        "find": '            if c is None and _secret(old) in live_secrets:',
        "replace": ('            if c is None and ((kind == "before" and rel == TOKEN_FILES[1]) or _secret(old) in '
                  'live_secrets):'),
    },
    {
        "name": '[审查4] I11 同次登录迁移文件名时也补回不在现场的旧文件',
        "find": ('                if not twins:\n'
                  '                    continue  # 原来只有一份，后来自己搬了文件名：不再放一份旧的'),
        "replace": ('                if not twins:\n'
                     '                    ops.append((rel, old))\n'
                     '                    continue'),
    },
    {
        "name": '[审查4] I12 half 现场遇陌生附件仍继续回滚',
        "find": '        if ours(rel):\n            ops.append((rel, old))\n        else:\n            unsure.append(rel)',
        "replace": '        if ours(rel):\n            ops.append((rel, old))\n        elif kind != "half":\n            unsure.append(rel)',
    },
    {
        "name": '[审查4] I13 目标调用尚未核对时撤回也不更新 seen',
        "find": '                    seen["files"], seen["unchecked"] = now, False',
        "replace": '                    seen["unchecked"] = False',
    },
    {
        "name": '[审查4] I14 before 的令牌 b64 不规范化（附件仍规范化）',
        "find": '        j["before"] = _canonical_files(j["before"])',
        "replace": '        j["before"] = {rel: c if rel in TOKEN_FILES else _canonical(c)\n                       for rel, c in j["before"].items()}',
    },
    {
        "name": '[审查4] I15 池里任意非空 last_txn 即视为本次已提交',
        "find": '    return pool.get("last_txn") == j["id"]',
        "replace": '    return bool(pool.get("last_txn"))',
    },
    {
        "name": '[审查4] I16 清 journal 后目录 fsync 的 EIO 外抛',
        "find": '    with contextlib.suppress(OSError):\n        _fsync_dir(data_dir())',
        "replace": ('    try:\n'
                  '        _fsync_dir(data_dir())\n'
                  '    except OSError as e:\n'
                  '        if e.errno == 5:  # EIO\n'
                  '            raise'),
    },
    {
        "name": '[审查4] I17 受中断的 stop 用 Unrecovered 替换原异常（仍保留说明）',
        "find": '            say(msg)\n            raise e',
        "replace": '            say(msg)\n            raise Unrecovered(msg) from e',
    },
    {
        "name": '[审查4] I18 提交落盘后同步目录时被打断，不说已经提交',
        "find": '                raise SwapError(note) from e\n            _switch_notice.set(None)\n            say(note)\n            raise\n        try:\n            out = undo',
        "replace": '                raise SwapError(note) from e\n            _switch_notice.set(None)\n            raise\n        try:\n            out = undo',
    },
    {
        "name": '[审查4] I19 候选扫描每次查号之前不再检查暂停',
        "find": ('                p = paused_until()  # 一轮里要查好几个号，每查一个之前都看一眼暂停\n'
                  '                if p:\n'
                  '                    return f"{active} 剩 {_pct(rem)}，但自动切换" + _pause_text(p) + "，这轮到此为止" + tail()\n'),
        "replace": '',
    },
    {
        "name": '[审查4] I20 候选缓存恰好 60 秒也重查',
        "find": 'age > RECHECK_AGE',
        "replace": 'age >= RECHECK_AGE',
    },
    {
        "name": '[审查4] I21 切换前复查原号恰好达阈值也算恢复',
        "find": '不换了" if r2 > thr else None',
        "replace": '不换了" if r2 >= thr else None',
    },
    {
        "name": '[审查4] I22 broken_retry 恰到边界就重试',
        "find": '        return age > cfg["broken_retry"]',
        "replace": '        return age >= cfg["broken_retry"]',
    },
    {
        "name": '[审查4] I23 候选可用性忽略 broken 标志',
        "find": '            if a.get("broken") or not a.get("check_ok"):',
        "replace": '            if not a.get("check_ok"):',
    },
    {
        "name": '[审查4] I24 任意包含 403 的行一律归 auth',
        "find": '    stdout = ANSI_RE.sub("", stdout or "")\n    streams = (stdout, *(ANSI_RE.sub("", stream or "") for stream in other_streams))',
        "replace": '    stdout = ANSI_RE.sub("", stdout or "")\n    streams = (stdout, *(ANSI_RE.sub("", stream or "") for stream in other_streams))\n    if "403" in stdout:\n        return "auth"',
    },
    {
        "name": '[审查4] I25 被拒目标查到的实际低额度一律记查询失败',
        "find": ('        record_check(target, vf.q if (vf.q and vf.q.usage)\n'
                  '                     else Q(None, vf.reason, "auth" if vf.broken else "other"))'),
        "replace": '        record_check(target, Q(None, vf.reason, "auth" if vf.broken else "other"))',
    },
    {
        "name": '[审查4] I26 逐文件操作只在动手前预检首项，其余边做边验',
        "find": ('    for rel, content in ops:\n'
                  '        if rel not in KNOWN_FILES:\n'
                  '            raise SwapError(f"不认识的登录文件路径：{rel}")\n'
                  '        if content is not None:\n'
                  '            _content_bytes(content)  # 先把所有内容验一遍，别写到一半才发现格式不对、或者大得读不回来\n'
                  '    removed_from = []\n'
                  '    for rel, content in ops:'),
        "replace": ('    for rel, content in ops[:1]:\n'
                  '        if rel not in KNOWN_FILES:\n'
                  '            raise SwapError(f"不认识的登录文件路径：{rel}")\n'
                  '        if content is not None:\n'
                  '            _content_bytes(content)\n'
                  '    removed_from = []\n'
                  '    for rel, content in ops:\n'
                  '        if rel not in KNOWN_FILES:\n'
                  '            raise SwapError(f"不认识的登录文件路径：{rel}")'),
    },

    # ==================================================================== 第四轮合并后新增
    # W1：提交点、切换记录与恢复
    {
        "name": '[第四轮][load_pool] 缺池时不理 required（提交点核对用空池，把未知当未提交）',
        "find": ('    except FileNotFoundError as e:\n'
                  '        if not required:'),
        "replace": ('    except FileNotFoundError as e:\n'
                     '        if True:'),
    },
    {
        "name": '[第四轮][load_pool] 普通读池时把打开返回的 ENOENT 当真缺池（悬空链接或假 ENOENT 会被当新池）',
        "find": ('    except FileNotFoundError as e:\n'
                  '        if not required:\n'
                  '            try:\n'
                  '                os.lstat(p)  # 也防打开时一次假的 ENOENT、悬空链接\n'
                  '            except FileNotFoundError:\n'
                  '                return {"version": POOL_VERSION, "accounts": []}'),
        "replace": ('    except FileNotFoundError as e:\n'
                     '        if not required:\n'
                     '            return {"version": POOL_VERSION, "accounts": []}'),
    },
    {
        "name": '[第四轮][journal_committed] 核对提交点时用普通读池（池缺失返回空池，已提交现场也可能被撤回）',
        "find": '        pool = load_pool(required=True)',
        "replace": '        pool = load_pool()',
    },
    {
        "name": '[第四轮][journal_committed] 池读不动或损坏时返回未提交（不知道提交结果也撤回）',
        "find": ('    except (OSError, SwapError) as e:\n'
                  '        raise Unrecovered(f"读不了账号池（{e}），没法确认切换是否提交；现场和切换记录留着，"\n'
                  '                          "请先找回或修好账号池，再运行 `agyswap recover`") from e'),
        "replace": ('    except (OSError, SwapError):\n'
                     '        return False'),
    },
    {
        "name": '[第四轮][journal_committed] 放过格式异常的 last_txn（用无效提交编号判未提交）',
        "find": '    _check_last_txn(pool)\n    return pool.get("last_txn") == j["id"]',
        "replace": '    return pool.get("last_txn") == j["id"]',
    },
    {
        "name": '[第四轮][cmd_recover] 池读不了时仍放行 --discard，暴露半切换现场',
        "find": '            raise SwapError(f"{e}。不能用 --discard 清掉保护。请先找回或修好账号池：数据目录 {data_dir()} 里的 "',
        "replace": '            clear_journal()\n            return 0\n            raise SwapError(f"{e}。不能用 --discard 清掉保护。请先找回或修好账号池：数据目录 {data_dir()} 里的 "',
    },
    {
        "name": '[第四轮][do_switch] 不把 skip 写盘（本次撤回又断了，重启后把没做成的那步当成可能动过）',
        "find": ('                journal["skip"] = skip[0]  # 已知这一步没做成；撤回再断也不能按「可能碰过」补回\n'
                  '                write_journal(journal)'),
        "replace": '                pass  # 只把 skip 参数交给本次 _rollback',
    },
    {
        "name": '[第四轮][load_journal] skip 只要是已知文件就接受（记录可跳过与当前步骤无关的文件）',
        "find": '              and ("skip" not in j or (step and j["skip"] == plan[step - 1][0])))',
        "replace": '              and ("skip" not in j or j["skip"] in KNOWN_FILES))',
    },
    {
        "name": '[第四轮][_rollback] 重入时不读已落盘的 skip（把有冲突的未执行步骤误认成自己的写入）',
        "find": ('    if "skip" in j:\n'
                  '        skip = (j["skip"],)\n'),
        "replace": '',
    },
    {
        "name": '[第四轮][_rollback] 跳过现场仍在的冲突主文件时照样撤附件（可能把原号附件补给第三号）',
        "find": '        if any(r in TOKEN_FILES and r in cur.files for r in skip) and any(r in AUX_FILES for r, _ in ops):\n            _hold(j, "令牌被改过，附属文件归属不明", cur.files, KNOWN_FILES)\n            return Out("stuck", f"令牌被别的程序改过，分不清附属文件归谁，没敢动；切换记录留在 {journal_path()}")\n',
        "replace": '',
    },
    {
        "name": '[第四轮][cmd_recover] 人工恢复先动文件、不落盘 restoring（中断后按旧 step 误判现场）',
        "find": ('            j["restoring"] = True  # 人工恢复可能动到正向 step 之外的文件；中断后不能仅凭旧进度清记录\n'
                  '            write_journal(j)\n'),
        "replace": '',
    },
    {
        "name": '[第四轮][load_journal] 不验 restoring 是布尔值（歧义标记也能改变恢复分支）',
        "find": '          and type(j.get("restoring", False)) is bool\n',
        "replace": '',
    },
    {
        "name": '[第四轮][_rollback] 人工恢复中断后忽略旧进度外的陌生附件（误清记录，附件归属仍不明）',
        "find": '        if pending_aux or skip or not login_key(before) or any(cur.files.get(r) != before.get(r) for r in TOKEN_FILES):',
        "replace": '        if skip or not login_key(before) or any(cur.files.get(r) != before.get(r) for r in TOKEN_FILES):',
    },
    {
        "name": '[第四轮][_finish_committed] 自动收尾也走 discard 分支（已提交但附件可疑仍清记录）',
        "find": '    if not discard:\n        held = _held_note(j)',
        "replace": '    if False and not discard:\n        held = _held_note(j)',
    },
    {
        "name": '[第四轮][_finish_committed] 清已提交记录之后不复查（清理窗口内发生的附件冲突不再留记录）',
        "find": '        for cleared in (False, True):',
        "replace": '        for cleared in (False,):',
    },
    {
        "name": '[第四轮][do_switch] 刚提交就清记录，不理清理前的附件冲突（下条命令可能收错附件）',
        "find": ('        problem = _committed_conflict(journal, snapshot())\n'
                  '        if not problem:'),
        "replace": ('        problem = _committed_conflict(journal, snapshot())\n'
                     '        if True:'),
    },
    {
        "name": '[第四轮][do_switch] 清记录时撞上附件冲突也不重留记录（下条命令可能把混杂附件收进池）',
        "find": '                _hold(journal, problem, final, [r for r in AUX_FILES if final.get(r) != post.get(r)])',
        "replace": '                problem = None',
    },
    {
        "name": '[第四轮][_rollback] 原有两份同记号也一律当作单份迁移（漏恢复另一份却清记录）',
        "find": ('                if not twins:\n'
                  '                    continue  # 原来只有一份，后来自己搬了文件名：不再放一份旧的'),
        "replace": '                continue  # 只看记号，原来两份也按迁移处理',
    },
    {
        "name": '[第四轮][_rollback] 双份同记号只看撤回进度、不查另一份还是原件（歧义现场也补旧文件）',
        "find": '                if not any(r in undone and cur.files.get(r) == before[r] for r in twins):',
        "replace": '                if not any(r in undone for r in twins):',
    },
    {
        "name": '[第四轮][live_kind] 同记号不用核对邮箱（身份矛盾也被当成目标刷新，撤回仍换主文件）',
        "find": '        if not _known_token(rel, c, orig):\n            return "unknown"\n',
        "replace": '',
    },
    {
        "name": '[第四轮][pending_journal_note] 存在性检查读错就报没有记录（status 可能继续调用 agy）',
        "find": ('    except OSError as e:\n'
                  '        return f"{JOURNAL_UNKNOWN}（{e}），请用 `agyswap recover` 检查。"'),
        "replace": ('    except OSError:\n'
                     '        return None'),
    },
    {
        "name": '[第四轮][cmd_recover] 入口先用 exists 判断有无记录（检查读错也提示没有并退出 0）',
        "find": ('    with pool_lock():\n'
                  '        try:\n'
                  '            j = load_journal()\n'
                  '            if j is None:'),
        "replace": ('    with pool_lock():\n'
                     '        try:\n'
                     '            j = load_journal() if os.path.exists(journal_path()) else None\n'
                     '            if j is None:'),
    },
    {
        "name": '[第四轮][load_journal] 打开返回 ENOENT 就当没有记录（假 ENOENT 或悬空链接使恢复被跳过）',
        "find": ('        except FileNotFoundError:\n'
                  '            try:\n'
                  '                os.lstat(journal_path())\n'
                  '            except FileNotFoundError:\n'
                  '                return None\n'
                  '            raise\n'
                  '    except'),
        "replace": ('        except FileNotFoundError:\n'
                     '            return None\n'
                     '    except'),
    },
    {
        "name": '[第四轮][_rollback] 重试不补同步上次写入目录（字节已恢复就清记录，目录可能还没落盘）',
        "find": '    pending = KNOWN_FILES if j.get("restoring") else j.get("undone", [])',
        "replace": '    pending = ()',
    },
    {
        "name": '[第四轮][_rollback] 空 seen 也用作目标现场证据（误把缺失的附件当作这次切换留下的）',
        "find": '    seen = seen or target  # 空字典不是一次能核对成的目标登录，按没有 seen 算',
        "replace": '    seen = target if seen is None else seen',
    },
    {
        "name": '[第四轮][_rollback] 普通异常撤回提示不说可能已写了一部分（操作者无法判断现场是否曾改动）',
        "find": ('            return Out("stuck", f"恢复{back}也没成，停在半路，可能已改动部分文件（{e}）；"\n'
                  '                                f"切换记录留在 {journal_path()}，下次运行会再试")\n'
                  '        if after.problems'),
        "replace": ('            return Out("stuck", f"恢复{back}也没成（{e}）；"\n'
                     '                                f"切换记录留在 {journal_path()}，下次运行会再试")\n'
                     '        if after.problems'),
    },
    {
        "name": '[第四轮][cmd_use] 已提交后打印结果被打断时不补报提交（只看到中断，误以为没有切成）',
        "find": '    with _defer_interrupts():\n        print(res["msg"])',
        "replace": '    _switch_notice.set(None)\n    with _defer_interrupts():\n        print(res["msg"])',
    },
    {
        "name": '[第四轮][load_pool] 小于 1 的池版本也按旧版本迁移（无效版本可能覆盖成现行格式）',
        "find": 'if type(ver) is not int or ver < 1:',
        "replace": 'if type(ver) is not int:',
    },
    {
        "name": '[第四轮][load_pool] 畸形 other_files 也接受（坏的历史附件记录可随池继续保存）',
        "find": ('        if not isinstance(a.get("other_files", {}), dict):\n'
                  '            raise SwapError(f"账号池里 {a[\'email\']} 的 other_files 格式不对，先别动它")\n'),
        "replace": '',
    },
    # W2：现场进程、HOME 锁与绑定、隔离目录、导入和迁移
    {
        "name": '[第四轮][_run_agy] 现场 agy 不继承两把锁（父进程退出后，恢复可能抢在子进程写回之前）',
        "find": '                   pass_fds=_live_fds.get() if h is None else ())',
        "replace": '                   pass_fds=())',
    },
    {
        "name": '[第四轮][_run_agy] 隔离 agy 也继承现场锁（仅隔离查询尚在运行也阻塞其他现场命令）',
        "find": '                   pass_fds=_live_fds.get() if h is None else ())',
        "replace": '                   pass_fds=_live_fds.get())',
    },
    {
        "name": '[第四轮][pool_lock] 只锁池、不锁 HOME（现场锁不再序列化使用同一 HOME 的命令）',
        "find": '        for path in (os.path.join(home(), ".agyswap.lock"), os.path.join(data_dir(), ".lock")):',
        "replace": '        for path in (os.path.join(data_dir(), ".lock"),):',
    },
    {
        "name": '[第四轮][pool_lock] 父进程退出锁上下文时显式解锁（子进程仍持描述符也拦不住其他命令）',
        "find": '            stack.callback(os.close, fd)  # 不显式 LOCK_UN，继承该描述符的 agy 可能还在跑',
        "replace": ('            stack.callback(os.close, fd)\n'
                     '            stack.callback(fcntl.flock, fd, fcntl.LOCK_UN)'),
    },
    {
        "name": '[第四轮][_check_binding] 允许已有绑定指向别处（另一套数据目录看不到这一 HOME 的记录及暂停）',
        "find": '    elif bound != directory:',
        "replace": '    elif False and bound != directory:',
    },
    {
        "name": '[第四轮][_check_binding] 首次绑定时跳过默认目录的旧记录和暂停（可另建数据目录绕过它们）',
        "find": '        if directory != default_dir:',
        "replace": '        if False and directory != default_dir:',
    },
    {
        "name": '[第四轮][cmd_add] add --from 在释放池锁后取快照（来源是现场或别名时可能读到一半切换）',
        "find": (
            '        if args.from_dir is not None:\n'
            '            # 来源可能就是现场（包括符号链接、同一目录的不同路径），恢复和取整组快照不能分两次拿锁。\n'
            '            src = os.path.realpath(args.from_dir, strict=True)\n'
            '            if not os.path.isdir(src):\n'
            '                raise SwapError(f"{src} 不是目录")\n'
            '            got = snapshot(src)\n'
            '            pool = load_pool()\n'
            '            i = find_index(pool, ident(got.files)[1])\n'
            '            sample = _Import(got.files, pool["accounts"][i] if i >= 0 else None)\n'
        ),
        "replace": (
            '    if args.from_dir is not None:\n'
            '        # 来源可能就是现场（包括符号链接、同一目录的不同路径），恢复和取整组快照不能分两次拿锁。\n'
            '        src = os.path.realpath(args.from_dir, strict=True)\n'
            '        if not os.path.isdir(src):\n'
            '            raise SwapError(f"{src} 不是目录")\n'
            '        got = snapshot(src)\n'
            '        pool = load_pool()\n'
            '        i = find_index(pool, ident(got.files)[1])\n'
            '        sample = _Import(got.files, pool["accounts"][i] if i >= 0 else None)\n'
        ),
    },
    {
        "name": '[第四轮][query_account] 查完不管核对结果都删隔离副本（读不全、身份变化或未入池的刷新文件会丢）',
        "find": '        iso.keep = not ((q.usage and take is not None) or unchanged)',
        "replace": '        iso.keep = False',
    },
    {
        "name": '[第四轮][_import_login] 核对失败仍清隔离副本（导入验证后唯一的刷新副本可能丢失）',
        "find": ('            if got is None:\n'
                  '                raise SwapError("验证时临时目录里的登录文件读不全或变了样，没存进池里")'),
        "replace": ('            if got is None:\n'
                     '                iso.keep = False\n'
                     '                raise SwapError("验证时临时目录里的登录文件读不全或变了样，没存进池里")'),
    },
    {
        "name": '[第四轮][cleanup_stale] 留存记号读错也当不存在（读不清的隔离目录照样被清理）',
        "find": '                    except FileNotFoundError:  # 只有确定没有记号才删；其余读取错误由外层跳过',
        "replace": '                    except OSError:',
    },
    {
        "name": '[第四轮][isolated_home] 不在启动 agy 前预置保护记号（只能先改名，改名失败时无记号退路）',
        "find": ('        # 进程被硬杀不会执行 finally，调用 agy 之前就要让清理程序看见记号。\n'
                  '        # 记号写不成还有改名这条退路，见 protect。\n'
                  '        with contextlib.suppress(OSError):\n'
                  '            with open(mark, "x", encoding="utf-8") as f:\n'
                  '                f.write("里面可能有还没存进账号池的登录副本\\n")\n'
                  '        yield iso'),
        "replace": '        yield iso',
    },
    {
        'name': '[第四轮][cmd_status] 池、现场和记录先在锁外读（之后拿锁查询仍会混用切换前的快照）',
        'find': ('        with pool_lock(wait=5):\n'
         '            pool = load_pool()\n'
         '            live = first = Live(pool)\n'
         '            note = pending_journal_note()'),
        'replace': ('        pool = load_pool()\n'
         '        live = first = Live(pool)\n'
         '        note = pending_journal_note()\n'
         '        with pool_lock(wait=5):'),
    },
    {
        "name": '[第四轮][cmd_status] 记录读不清时对无登录现场返回 0（把状态未知报成成功）',
        "find": (
            '    if st == "mismatch" or (note and note.startswith(JOURNAL_UNKNOWN)):\n'
            '        return 1\n'
            '    return 0 if st in ("in", "busy", "pending") or (\n'
            '        live.state == "none" and st not in ("incomplete", "changed", "journal-unknown")) else 1'
        ),
        "replace": (
            '    if st == "mismatch" or (live.state != "none" and note and note.startswith(JOURNAL_UNKNOWN)):\n'
            '        return 1\n'
            '    return 0 if st in ("in", "busy", "pending") or (\n'
            '        live.state == "none" and st not in ("incomplete", "changed")) else 1'
        ),
    },
    {
        "name": '[第四轮][save_pool] 首次升级读不出旧池就跳过备份、照样覆盖（丢失旧池原件）',
        "find": _UPGRADE,
        "replace": ('    with contextlib.suppress(OSError):\n'
                    + ''.join('    ' + line for line in _UPGRADE.splitlines(keepends=True))),
    },
    {
        "name": '[第四轮][cmd_status] 不废弃查询期间现场已变的 agy 结果（显示当前号时沿用旧登录的查询状态）',
        "find": ('                if (after.snap.problems or after.state != live.state or after.email != live.email\n'
                  '                        or (live.state == "ok" and not same_login(after.snap.files, live.snap.files))):\n'
                  '                    st, out = "changed", "查询时登录变了或读不全，这次结果不算"\n'),
        "replace": '',
    },
    # W3：删号指纹、认证分类、自动复查与暂停、孤立附件
    {
        "name": '[第四轮][cmd_rm] 现场读不全时不记合法被删登录的指纹（后来切走时可能把它重新收进池）',
        "find": '        marked = is_live or (uncertain and record_ok(acc))',
        "replace": '        marked = is_live or (not live.snap.problems and uncertain and record_ok(acc))',
    },
    {
        "name": '[第四轮][query_usage] 失败时只用 stderr 分类（stdout 的第三方上下文丢失，泛用错误误标主账号失效）',
        "find": 'classify_error(full, stderr)',
        "replace": 'classify_error(stderr)',
    },
    {
        "name": '[第四轮][do_switch] 切入前不存 auto_recheck（拒绝结果又写不成时，下轮仍可凭旧缓存选目标）',
        "find": '    if not reason:\n        target["auto_recheck"] = True\n',
        "replace": '',
    },
    {
        "name": '[第四轮][record_check] 新核对后不清 auto_recheck（已记结果的候选仍被要求每轮重查）',
        "find": '    acc.pop("auto_recheck", None)  # 这条记录已有一次新核对（或已记下切入的拒绝结果）\n',
        "replace": '',
    },
    {
        "name": '[第四轮][_needs_query] 不看 auto_recheck（候选仍用旧缓存，可能重复换入已被拒的目标）',
        "find": ('    if a.get("auto_recheck") is True:\n'
                  '        return True\n'),
        "replace": '',
    },
    {
        "name": '[第四轮][_auto_query_gate] 不给自动查询传启动关口（pause 返回后仍可能启动新查询）',
        "find": '    token = _before_auto_spawn.set(gate)',
        "replace": '    token = _before_auto_spawn.set(None)',
    },
    {
        "name": '[第四轮][_run_agy] 启动 Popen 时不进 gate（已有启动上下文仍与 pause 竞态）',
        "find": '            with gate() if gate else contextlib.nullcontext():',
        "replace": '            with contextlib.nullcontext():',
    },
    {
        "name": '[第四轮][login_status] 忽略已登录与可能未登录的矛盾（退出 0 带邮箱就误判 in）',
        "find": '    if r.returncode == 0 and len(found) == 1 and not (stderr_found - found) and not warning:',
        "replace": '    if r.returncode == 0 and len(found) == 1 and not (stderr_found - found):',
    },
    {
        "name": '[第四轮][do_switch] 现场只有孤立附件时切走前不备份（换入时覆盖或删除原附件，无可用另存）',
        "find": ('    elif state == "none" and before:\n'
                  '        bak = backup_files(before, "切换前没有主登录，另存现场遗留的附属文件")\n'
                  '        say(f"agy 现在没有主登录；现场遗留的附属文件已另存到 {bak}。")\n'),
        "replace": '',
    },
    # 第五轮 B
    {
        "name": '[审查5b] 03 仅 status 的两把锁改为共享锁',
        "find": '                    fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)',
        "replace": '                    fcntl.flock(fd, (fcntl.LOCK_SH if wait == 5 else fcntl.LOCK_EX) | fcntl.LOCK_NB)',
    },
    {
        "name": '[审查5b] 07 现场 agy 只继承池锁，不继承 HOME 锁',
        "find": 'pass_fds=_live_fds.get() if h is None else ())',
        "replace": 'pass_fds=_live_fds.get()[1:] if h is None else ())',
    },
    {
        "name": '[审查5b] 08 首次换目录不查默认暂停文件',
        "find": 'for name in ("switch-journal.json", "paused", "accounts.json"):',
        "replace": 'for name in ("switch-journal.json", "accounts.json"):',
    },
    {
        "name": '[审查5b] 09 漏认原位置替换的 ELF 进程',
        "find": (
            '        if exe.endswith(" (deleted)"):\n'
            '            exe = exe[: -len(" (deleted)")]\n'
        ),
        "replace": '',
    },
    {
        "name": '[审查5b] 12 无主令牌而有切换记录时仍问 agy',
        "find": (
            '            elif note:\n'
            '                st, out = "pending",'
        ),
        "replace": (
            '            elif note and live.state != "none":\n'
            '                st, out = "pending",'
        ),
    },
    {
        "name": "[审查5c] R5-01 删除指纹只看邮箱，不分登录代次",
        "find": r'    return hashlib.sha256("\n".join(sorted(login_key(files))).encode("utf-8")).hexdigest()[:32]',
        "replace": '    return (ident(files)[1] or "").lower()',
    },
    {
        "name": "[审查5c] R5-03 完整邮箱精确匹配区分大小写",
        "find": '    exact = [i for i, a in enumerate(accounts) if a["email"].lower() == tl]',
        "replace": '    exact = [i for i, a in enumerate(accounts) if a["email"] == t]',
    },
    {
        'name': '[审查5c] R5-05 原号查询失败时只比主令牌，漏备份仅附件变化的现场',
        'find': '            elif again != _canonical_files(rec["files"]):',
        'replace': ('            elif again != _canonical_files(rec["files"]) and (q.usage or any(\n'
         '                    again.get(rel) != _canonical_files(rec["files"]).get(rel) for rel in '
         'TOKEN_FILES)):'),
    },
    {
        "name": '[审查5a] X13 池读不了时仍允许 discard 清除有效记录',
        "find": '            raise SwapError(f"{e}。不能用 --discard 清掉保护。请先找回或修好账号池：数据目录 {data_dir()} 里的 "\n                            "accounts.json.before-* 是升级前的旧池，replaced-*.json 是被换下来的登录。"\n                            "确实找不回时，可以自己把 switch-journal.json 挪走留存；挪走后现场可能混着两份登录，"\n                            "要自己确认整组文件无误再运行普通命令。") from e\n',
        "replace": '            clear_journal()\n            return 0\n',
    },
    {
        "name": '[审查5a] X14 重试普通撤回只同步最后一项所在目录',
        "find": '    pending = KNOWN_FILES if j.get("restoring") else j.get("undone", [])\n',
        "replace": '    pending = KNOWN_FILES if j.get("restoring") else j.get("undone", [])[-1:]\n',
    },
    {
        "name": '[审查5a] X15 已提交第三号接管时不查遗留附件',
        "find": '        suspect = [r for r in AUX_FILES if r in cur.files and\n                   cur.files[r] in (before.get(r), target.get(r), j.get("status_aux", {}).get(r), verified.get(r))]\n',
        "replace": '        suspect = []\n',
    },
    {
       "name": "[审查6c] B10 删除指纹仅保留最近 21 个",
        "find": "UNMANAGED_KEEP = 200",
        "replace": "UNMANAGED_KEEP = 21",
    },
    {
        "name": "[审查6c] C11 删除确认前后只比较文件名，漏记被删除的记录",
        "find": "        changed = initial.snap.files != live.snap.files",
        "replace": "        changed = initial.snap.files.keys() != live.snap.files.keys()",
    },
    {
        "name": '[审查6b] 01 仅启动和登记期间不推迟信号',
        "find": '    waiting = False\n\n    def interrupt(n, frame):',
        "replace": '    waiting = True\n\n    def interrupt(n, frame):',
    },
    {
        "name": '[审查6b] 02 现场登录状态子进程不继承双锁',
        "find": 'pass_fds=_live_fds.get() if h is None else ())',
        "replace": 'pass_fds=_live_fds.get() if h is None and args[0] == "usage" else ())',
    },
    {
        "name": '[审查6b] 03 忘记将占用标准错误的锁描述符提升到 3 以上',
        "find": '            if fd < 3:',
        "replace": '            if fd < 2:',
    },
    {
        "name": '[审查6b] 12 入口漏掉配置相对目录重定向',
        "find": '    hit = [v for v in REDIRECT_VARS if os.environ.get(v)]',
        "replace": '    hit = [v for v in REDIRECT_VARS if os.environ.get(v) and v != "ANTIGRAVITY_CONFIG_REL_DIR"]',
    },
    {
        "name": '[审查6a] P07 验证期忽略计划外文件消失',
        "find": 'unknown = [r for r in changed if cur.files.get(r) != seen.get(r)]',
        "replace": 'unknown = [r for r in changed if r in cur.files and cur.files.get(r) != seen.get(r)]',
    },
    {
        "name": '[审查6a] P08 旧 conflict 只保护主令牌',
        "find": '    if "conflict" in j:',
        "replace": '    if j.get("conflict") in TOKEN_FILES:',
    },
    {
        "name": '[审查6a] P10 第二次目标调用前不记同代主文件冲突',
        "find": '        if is_login_of(files, temail, like=tfiles):\n            changed = _differences(files, seen["files"])',
        "replace": '        if "status_aux" not in seen and is_login_of(files, temail, like=tfiles):\n            changed = _differences(files, seen["files"])',
    },
    {
        "name": '[审查6a] P11 还差最后一步也允许开始验证',
        "find": 'and (not verifying or (step == len(plan) and "skip" not in j))',
        "replace": 'and (not verifying or (step >= len(plan) - 1 and "skip" not in j))',
    },
]

# 第六轮审查
MUTATIONS.extend([
    {
        "name": "[审查6c] B08 scope=all 忽略第三方周额度",
        "find": '"all": ("gemini-5h", "gemini-weekly", "3p-5h", "3p-weekly")',
        "replace": '"all": ("gemini-5h", "gemini-weekly", "3p-5h")',
    },
    {
        "name": "[审查6c] C14 候选拒绝后忽略原号附件集合变化",
        "find": '                if current.problems or files != previous:',
        "replace": ('                if current.problems or any('
                    'files.get(r) != previous.get(r) for r in TOKEN_FILES):'),
    },
])

MUTATIONS.extend([
    {
        "name": "[复核7b] 02 认证目录 owner 已存在时重试不补 HOME.auth",
        "find": '            if previous is None:\n                _bind(forward, root)',
        "replace": ('            if previous is None and (existing is None or not forward.endswith(".agyswap.auth")):\n'
                    '                _bind(forward, root)'),
    },
    {
        "name": "[复核7b] 06 清理过期专用临时文件时不检查硬链接数",
        "find": 'stat.S_ISREG(st.st_mode) and st.st_uid == os.geteuid() and st.st_nlink == 1',
        "replace": 'stat.S_ISREG(st.st_mode) and st.st_uid == os.geteuid()',
    },
])

# 第七轮复核 C：守门与隔离保护的测试缺口。
MUTATIONS.extend([
    {
        "name": "[复核7c] M3 只守成功结果的现场身份，失败结果允许记到别号",
        "find": '    if observed is not None and not is_login_of(observed, acc["email"], like=acc["files"]):',
        "replace": '    if q.usage and observed is not None and not is_login_of(observed, acc["email"], like=acc["files"]):',
    },
    {
        "name": "[复核7c] M9 失败查询没收文件时也清隔离保护",
        "find": '    if files is not None and not isolated:',
        "replace": ('    if not isolated and files is None:\n'
                    '        acc.pop("isolated_update", None)\n'
                    '    if files is not None and not isolated:'),
    },
])

# 第七轮 C3、C5 手动宽限、C6 邮箱及 C8；端到端回归在 tests/test_r7_p.py。
# 7d 删除了 C4 的拆包/归属逻辑及对应两条变异；C5 的 SUCCESS 反证改由 7d 验证。
MUTATIONS.extend([
    {
        'name': '[复核7d] 其他号的隔离更新一旦消除内容匹配，就不再提示未入池的附件',
        'find': '        changes[rel] = (kind, owners)',
        'replace': '        if owners:\n            changes[rel] = (kind, owners)',
    },
    {
        "name": "[复核7d] 目标恰好保留可疑附件时，不留切走前已刷新的整组现场",
        "find": '    if unadopted and not reason:',
        "replace": ('    if unadopted and not reason and any(\n'
                    '            before.get(rel) != tfiles.get(rel) for rel in AUX_FILES):'),
    },
    {
        "name": "[复核7d] 迁移旧池后成功收文件仍不消耗补录附件的资格",
        "find": '            acc["files"] = dict(files)\n            acc.pop("legacy_aux_pending", None)',
        "replace": '            acc["files"] = dict(files)',
    },
    {
        'name': '[复核7d] 现场查询自动收未知附件',
        'find': '    return files\n\n\ndef _same_token_names',
        'replace': '    return after if migrate else files\n\n\ndef _same_token_names',
    },
    {
        'name': '[复核7d] 目标提交自动收现场附件',
        'find': '        take = _live_files_for_pool(target, tfiles, post, migrate=False) if q.usage else None',
        'replace': '        take = post if q.usage else None',
    },
    {
        'name': '[复核7d] 现场附件不同就丢弃已验证的令牌刷新',
        'find': '    return files\n\n\ndef _same_token_names',
        'replace': ('    if migrate and any(before.get(r) != saved.get(r) or after.get(r) != saved.get(r) for r in '
         'AUX_FILES):\n'
         '        return saved\n'
         '    return files\n'
         '\n'
         '\n'
         'def _same_token_names'),
    },
    {
        'name': '[复核7d] 隔离查询误用现场规则丢掉自己的附件',
        'find': '        record_check(acc, q, files=take if q.usage else None, isolated=True)',
        'replace': ('        record_check(acc, q, files=_live_files_for_pool(acc, take, take, migrate=False) if q.usage '
         'else None, isolated=True)'),
    },
    {
        'name': '[复核7d] 明确保存漏做原整组普通备份',
        'find': '        if explicit_aux:\n            bak = backup_account(acc, f"save 明确认领现场附件前的 {acc[\'email\']}")',
        'replace': '        if explicit_aux:\n            pass',
    },
    {
        'name': '[复核7d] 旧池把调用窗口新写入的附件也补录',
        'find': 'if r in after and r not in saved and before.get(r) == after[r]',
        'replace': 'if r in after and r not in saved',
    },
    {
        'name': '[复核7d] 切走的现场和隔离更新写同一留底槽',
        'find': 'rotating=UNADOPTED_BACKUP, email=active',
        'replace': 'rotating=ISOLATED_BACKUP, email=active',
    },
    {
        'name': '[复核7d] 提示仍让用户删除切换后的正确附件',
        'find': 'f"确认整组都属于 {email} 才用 `agyswap save`，否则先找回正确的一组。不要据此改其他号的附件。"',
        'replace': 'f"删掉不该在的现场附件，或运行 `agyswap save`。"',
    },
    {
        'name': '[复核7d] status 不显示附件差异',
        'find': '    for n in aux_notes:\n        print(n)',
        'replace': '    for n in ():\n        print(n)',
    },
    {
        'name': '[复核7d] 目标提交用池里的附件代替验证现场证据',
        'find': '    verified = j.get("verified_aux", target)',
        'replace': '    verified = target',
    },
    {
        'name': '[复核7d] 无附件差异也不收现场刷新令牌',
        'find': '    return files\n\n\ndef _same_token_names',
        'replace': '    return saved\n\n\ndef _same_token_names',
    },
    {
        "name": '[复核7c] C3 从 JSON 历史字段确认当前登录',
        "find": '    if r.returncode == 0 and len(found) == 1 and not (stderr_found - found) and not warning:',
        "replace": '    if \'"history"\' in stdout:\n        found |= {email.lower().rstrip(".") for email in\n                  re.findall(r\'Signed in as ([^\\s"<>]+@[^\\s"<>]+)\', stdout)}\n    if r.returncode == 0 and len(found) == 1 and not (stderr_found - found) and not warning:',
    },
    {
        "name": "[复核7c] C5 手动切换把矛盾的额度结果当成普通失败放行",
        "find": '    if q.kind in ("auth", "error"):',
        "replace": '    if q.kind == "auth":',
    },
    {
        "name": '[复核7c] C6 只差大小写的状态邮箱被当成不同邮箱',
        "find": '    return {match[1].lower() for line in _direct_lines(ANSI_RE.sub("", stdout or ""))',
        "replace": '    return {match[1] for line in _direct_lines(ANSI_RE.sub("", stdout or ""))',
    },
    {
        "name": "[复核7c] C8 重复配置键继续以后一个为准",
        "find": 'json.loads(raw.decode("utf-8"), object_pairs_hook=_config_object)',
        "replace": 'json.loads(raw.decode("utf-8"))',
    },
])


# 第七轮复核 7d：包装只可否决，不可作为失效证据或换号依据。
MUTATIONS.extend([
    {
        "name": '[复核7d] 去掉 [INFO]: 后把包装诊断升级成失效证据',
        "find": '    return re.sub(r"^Error:[ \\t]+", "", line, count=1, flags=re.I)',
        "replace": '    return re.sub(r"^(?:Error:|\\[INFO\\]:)[ \\t]+", "", line, count=1, flags=re.I)',
    },
    {
        "name": '[复核7d] 嵌套 error 对象里的字符串也当直接证据',
        "find": '    return [_auth_field_text(val) for key, val in obj.items() if key in AUTH_FIELDS]',
        "replace": '    if isinstance(obj.get("error"), dict):\n        obj = obj["error"]\n    return [_auth_field_text(val) for key, val in obj.items() if key in AUTH_FIELDS]',
    },
    {
        "name": '[复核7d] SUCCESS 忽略包装过的认证反证',
        "find": '    if classify_error(r.stdout, r.stderr, usage_success=True) == "error":',
        "replace": '    if classify_error(r.stdout, r.stderr) == "auth":',
    },
    {
        "name": '[复核7d] 失败但只有反证时降成可手动宽限的 other',
        "find": '    return "error" if warning or _ambiguous_401(streams, obj) else "other"',
        "replace": '    return "other"',
    },
])


# 进程扫描的提醒不能变成噪音。
MUTATIONS.extend([
    {
        "name": "[合并7] 别的用户的进程读不了也算状态未知（每次都提醒）",
        "find": '                if os.stat(f"/proc/{name}").st_uid != os.geteuid():\n                    continue',
        "replace": '                os.stat(f"/proc/{name}")',
    },
    {
        "name": "[合并7] 自己名下受保护的进程不看名字一律算状态未知",
        "find": '            if comm == os.path.basename(target)[:15]:\n                unknown = True',
        "replace": '            unknown = True',
    },
    {
        "name": "[合并7] 自己名下名字就是 agy 的读不清也不算状态未知",
        "find": '            if comm == os.path.basename(target)[:15]:\n                unknown = True',
        "replace": '            pass',
    },
])

# 第七轮事务复核：留存后不能凭长度认回坏记录原件。
MUTATIONS.append({
    "name": "[复核7a] G09 坏记录留存后只比原件长度，误清等长替换的新记录",
    "find": "        if f.read() != raw:",
    "replace": "        if len(f.read()) != len(raw):",
})


# 第七轮收口复核：旧式上下文标签推断的变异由 D4 的全流上下文检查替代。
MUTATIONS.extend([
    {
        "name": '[复核7收口] D3 把 Unicode 等非 LF 字符当作直接行分隔符',
        "find": '    return stream.replace("\\r\\n", "\\n").split("\\n")',
        "replace": '    return stream.splitlines()',
    },
    {
        "name": '[复核7收口] D3 子进程输出把单独 CR 当成换行',
        "find": '    result.stdout = result.stdout.decode("utf-8", errors="replace")\n    result.stderr = result.stderr.decode("utf-8", errors="replace")',
        "replace": '    result.stdout = result.stdout.decode("utf-8", errors="replace").replace("\\r\\n", "\\n").replace("\\r", "\\n")\n    result.stderr = result.stderr.decode("utf-8", errors="replace").replace("\\r\\n", "\\n").replace("\\r", "\\n")',
    },
    {
        "name": '[复核7收口] D4 忽略未知结构化字段，泛用 401 就能标坏',
        "find": '                elif not _known_auth_context(key, value):\n                    return False',
        "replace": '                elif not _known_auth_context(key, value):\n                    continue',
    },
    {
        "name": '[复核7收口] D5 组件字段错误豁免认证反证',
        "find": '    for stream in streams:\n        for _ in range(2):',
        "replace": '    for stream in streams:\n        if \'"component"\' in stream and \'"service"\' in stream:\n            continue\n        for _ in range(2):',
    },
    {
        "name": '[复核7收口] N3 忽略 [INFO]: 和 [WARN]: 后的警告',
        "find": '        decoded.append(ANSI_RE.sub("", stream))',
        "replace": '        decoded.append(re.sub(r"(?im)^\\[(?:INFO|WARN)\\]:[^\\n]*", "", ANSI_RE.sub("", stream)))',
    },
])

# 0.5.1：后台自动换号「等界面里这一轮跑完再换」（turn_wait）。回归在 tests/test_turnwait.py。
MUTATIONS.extend([
    {
        "name": '[0.5.1 等回合] 暂停关口的中止被 server_turns 吞掉',
        "find": '    except _PauseBeforeQuery:\n        raise\n    except (subprocess.TimeoutExpired, OSError, SwapError):',
        "replace": '    except (subprocess.TimeoutExpired, OSError, SwapError):',
    },
    {
        "name": '[0.5.1 等回合] server_turns 不看退出码',
        "find": '    if r.returncode != 0:\n        return None\n    out = ANSI_RE',
        "replace": '    out = ANSI_RE',
    },
    {
        "name": '[0.5.1 等回合] server_turns 不去颜色码',
        "find": 'out = ANSI_RE.sub("", r.stdout.decode("utf-8", errors="replace"))',
        "replace": 'out = r.stdout.decode("utf-8", errors="replace")',
    },
    {
        "name": '[0.5.1 等回合] 没起的服务不算 0',
        "find": '    if state == "inactive":\n        return 0',
        "replace": '    if state == "inactive":\n        return None',
    },
    {
        "name": '[0.5.1 等回合] 没见过的状态也读回合数',
        "find": '    if state != "running":\n        return None\n',
        "replace": '',
    },
    {
        "name": '[0.5.1 等回合] 回合数不要求是纯数字',
        "find": 'return int(turns) if turns is not None and re.fullmatch(r"\\d{1,6}", turns) else None',
        "replace": 'return int(re.match(r"\\d+", turns).group()) if turns is not None and re.match(r"\\d+", turns) else None',
    },
    {
        "name": '[0.5.1 等回合] 问后台服务不设超时',
        "find": 'timeout=TURN_STATUS_TIMEOUT if timeout is None else timeout,',
        "replace": 'timeout=None,',
    },
    {
        "name": '[0.5.1 等回合] 调用方给的超时不生效',
        "find": 'timeout=TURN_STATUS_TIMEOUT if timeout is None else timeout,',
        "replace": 'timeout=TURN_STATUS_TIMEOUT,',
    },
    {
        "name": '[0.5.1 等回合] 把现场锁交给 server status',
        "find": 'env=agy_env(), cwd=data_dir(), stdin=subprocess.DEVNULL)',
        "replace": 'env=agy_env(), cwd=data_dir(), stdin=subprocess.DEVNULL, pass_fds=_live_fds.get())',
    },
    {
        "name": '[0.5.1 等回合] 问后台服务不过暂停关口',
        "find": '[agy_bin(), "server", "status"], gate=_before_auto_spawn.get(),',
        "replace": '[agy_bin(), "server", "status"], gate=None,',
    },
    {
        "name": '[0.5.1 等回合] 轮询关口不看暂停',
        "find": '        if paused_until():\n            raise _PauseBeforeQuery("自动切换已暂停")\n        yield',
        "replace": '        yield',
    },
    {
        "name": '[0.5.1 等回合] _turn_done 不看条件就了结',
        "find": '    if yes and tw is not None:\n        tw.settled = True',
        "replace": '    if tw is not None:\n        tw.settled = True',
    },
    {
        "name": '[0.5.1 等回合] turn_wait=0 也等',
        "find": '            if (not turn_cap or tw.off or tw.freed or auth_note is not None or rem <= TURN_FLOOR\n                    or clock_rechecked):',
        "replace": '            if (tw.off or tw.freed or auth_note is not None or rem <= TURN_FLOOR\n                    or clock_rechecked):',
    },
    {
        "name": '[0.5.1 等回合] 出过事（off）以后还问',
        "find": '            if (not turn_cap or tw.off or tw.freed or auth_note is not None or rem <= TURN_FLOOR\n                    or clock_rechecked):',
        "replace": '            if (not turn_cap or tw.freed or auth_note is not None or rem <= TURN_FLOOR\n                    or clock_rechecked):',
    },
    {
        "name": '[0.5.1 等回合] 登录失效也等',
        "find": '            if (not turn_cap or tw.off or tw.freed or auth_note is not None or rem <= TURN_FLOOR\n                    or clock_rechecked):',
        "replace": '            if (not turn_cap or tw.off or tw.freed or rem < 0\n                    or clock_rechecked):',
    },
    {
        "name": '[0.5.1 等回合] 正好在底线上也等',
        "find": '            if (not turn_cap or tw.off or tw.freed or auth_note is not None or rem <= TURN_FLOOR\n                    or clock_rechecked):',
        "replace": '            if (not turn_cap or tw.off or tw.freed or auth_note is not None or rem < TURN_FLOOR\n                    or clock_rechecked):',
    },
    {
        "name": '[0.5.1 等回合] 破例重查过候选的那一轮也等',
        "find": '            if (not turn_cap or tw.off or tw.freed or auth_note is not None or rem <= TURN_FLOOR\n                    or clock_rechecked):',
        "replace": '            if (not turn_cap or tw.off or tw.freed or auth_note is not None or rem <= TURN_FLOOR\n                    or False):',
    },
    {
        "name": '[0.5.1 等回合] 换了当前号还沿用旧起点',
        "find": '            if tw.email != active:\n                tw.email, tw.since, tw.released_at = active, None, None\n',
        "replace": '            tw.email = active\n',
    },
    {
        "name": '[0.5.1 等回合] 看回合不过暂停关口',
        "find": '                with _auto_query_gate(gate):\n                    n = server_turns(budget)',
        "replace": '                if True:\n                    n = server_turns(budget)',
    },
    {
        "name": '[0.5.1 等回合] 探测出意外就整轮作废',
        "find": '            except Exception:  # noqa: BLE001 —— 探测本身出意外：当成问不出来，照常往下（现场照样要核对）\n                n = None',
        "replace": '            except ZeroDivisionError:\n                n = None',
    },
    {
        "name": '[0.5.1 等回合] 问完不核对登录文件有没有变',
        "find": '            if look.problems or now_live.problems or now_live.files != look.files:',
        "replace": '            if False:',
    },
    {
        "name": '[0.5.1 等回合] 登录文件变了以后不停用',
        "find": '                tw.off = True   # 不管是谁动的',
        "replace": '                pass   # 不管是谁动的',
    },
    {
        "name": '[0.5.1 等回合] 回合数 0 也当成在跑',
        "find": '            if not (type(n) is int and n > 0):\n                return None\n            if tw.since is None:',
        "replace": '            if n is None:\n                return None\n            if tw.since is None:',
    },
    {
        "name": '[0.5.1 等回合] 每轮都重算截止时刻',
        "find": '            if tw.cap != turn_cap:   # 刚开始等',
        "replace": '            if True:   # 刚开始等',
    },
    {
        "name": '[0.5.1 等回合] 截止时刻按现在算而不是按起点算',
        "find": 'end = now_utc() + dt.timedelta(seconds=max(0.0, tw.since + turn_cap - _tick()))',
        "replace": 'end = now_utc() + dt.timedelta(seconds=turn_cap)',
    },
    {
        "name": '[0.5.1 等回合] 等的时候不记 pending',
        "find": '            tw.pending = True\n',
        "replace": '',
    },
    {
        "name": '[0.5.1 等回合] 去掉动手前的第二眼',
        "find": '            if reason is None:\n                return turns_busy()',
        "replace": '            if reason is None:\n                return None',
    },
    {
        "name": '[0.5.1 等回合] 去掉第一眼',
        "find": '        wait_msg = turns_busy()\n',
        "replace": '        wait_msg = None\n',
    },
    {
        "name": '[0.5.1 等回合] 够用不算了结',
        "find": '        _turn_done(rem > thr)\n',
        "replace": '',
    },
    {
        "name": '[0.5.1 等回合] 换成了不算了结',
        "find": '            _turn_done()\n            try:\n                real = effective_remaining',
        "replace": '            try:\n                real = effective_remaining',
    },
    {
        "name": '[0.5.1 等回合] 原号恢复了不算了结',
        "find": '            _turn_done(bool(q2.usage) and rem > thr)   # 原号自己恢复了',
        "replace": '            pass   # 原号自己恢复了',
    },
    {
        "name": '[0.5.1 等回合] 原号复查没成也当成了结',
        "find": '            _turn_done(bool(q2.usage) and rem > thr)   # 原号自己恢复了',
        "replace": '            _turn_done()   # 原号自己恢复了',
    },
    {
        "name": '[0.5.1 等回合] 没有常驻记号也读 turn_wait 去等',
        "find": 'turn_cap = cfg["turn_wait"] if tw is not None else 0\n\n        def turns_busy',
        "replace": 'turn_cap = cfg["turn_wait"]\n\n        def turns_busy',
    },
    {
        "name": '[0.5.1 等回合] 配置没读成当成关掉',
        "find": '    if cap is None or not cap or not tw.pending or tw.since is None:\n        try:\n            if tw.settled or cap == 0 or',
        "replace": '    if cap is None or not cap or not tw.pending or tw.since is None:\n        try:\n            if tw.settled or not cap or',
    },
    {
        "name": '[0.5.1 等回合] 没在等也短睡',
        "find": '    if cap is None or not cap or not tw.pending or tw.since is None:',
        "replace": '    if cap is None or not cap or tw.since is None:',
    },
    {
        "name": '[0.5.1 等回合] 了结不清起点',
        "find": 'if tw.settled or cap == 0 or (not tw.pending and paused_until()):',
        "replace": 'if cap == 0 or (not tw.pending and paused_until()):',
    },
    {
        "name": '[0.5.1 等回合] 关掉不清起点',
        "find": 'if tw.settled or cap == 0 or (not tw.pending and paused_until()):',
        "replace": 'if tw.settled or (not tw.pending and paused_until()):',
    },
    {
        "name": '[0.5.1 等回合] 暂停不清起点',
        "find": 'if tw.settled or cap == 0 or (not tw.pending and paused_until()):',
        "replace": 'if tw.settled or cap == 0:',
    },
    {
        "name": '[0.5.1 等回合] 没判断成的轮次也清起点',
        "find": 'if tw.settled or cap == 0 or (not tw.pending and paused_until()):',
        "replace": 'if True:',
    },
    {
        "name": '[0.5.1 等回合] 清起点那句不干活',
        "find": '                tw.since = tw.rearm_at = tw.released_at = None   # 这一回了结了',
        "replace": '                pass   # 这一回了结了',
    },
    {
        "name": '[0.5.1 等回合] 提前醒又落空也不防抖',
        "find": 'tw.rearm_at = now + TURN_REARM if tw.early else None',
        "replace": 'tw.rearm_at = None',
    },
    {
        "name": '[0.5.1 等回合] 每次都防抖',
        "find": 'tw.rearm_at = now + TURN_REARM if tw.early else None',
        "replace": 'tw.rearm_at = now + TURN_REARM',
    },
    {
        "name": '[0.5.1 等回合] 短睡不受上限约束',
        "find": 'until = min(tw.since + cap, now + min(interval, TURN_ROUND))',
        "replace": 'until = now + min(interval, TURN_ROUND)',
    },
    {
        "name": '[0.5.1 等回合] 短睡不封顶一轮',
        "find": 'until = min(tw.since + cap, now + min(interval, TURN_ROUND))',
        "replace": 'until = tw.since + cap',
    },
    {
        "name": '[0.5.1 等回合] 短睡封顶不跟 interval',
        "find": 'until = min(tw.since + cap, now + min(interval, TURN_ROUND))',
        "replace": 'until = min(tw.since + cap, now + TURN_ROUND)',
    },
    {
        "name": '[0.5.1 等回合] 最后一拍睡过头',
        "find": '            _nap(min(TURN_POLL, left))   # 先睡再问',
        "replace": '            _nap(TURN_POLL)   # 先睡再问',
    },
    {
        "name": '[0.5.1 等回合] 到点了还问',
        "find": '            _nap(min(TURN_POLL, left))   # 先睡再问：相邻两轮之间至少隔一拍\n            left = until - _tick()\n            if left <= 0:\n                break\n',
        "replace": '            _nap(min(TURN_POLL, left))   # 先睡再问：相邻两轮之间至少隔一拍\n            left = max(0.01, until - _tick())\n',
    },
    {
        "name": '[0.5.1 等回合] 防抖期间照样问',
        "find": '            if tw.rearm_at is not None and _tick() < tw.rearm_at:\n                continue\n',
        "replace": '',
    },
    {
        "name": '[0.5.1 等回合] 轮询不过暂停关口',
        "find": '                with _auto_query_gate(_poll_gate):   # 问一次最多等到这一段结束',
        "replace": '                if True:   # 问一次最多等到这一段结束',
    },
    {
        "name": '[0.5.1 等回合] 轮询的超时不看还剩多久',
        "find": 'n = server_turns(min(TURN_STATUS_TIMEOUT, left))',
        "replace": 'n = server_turns(TURN_STATUS_TIMEOUT)',
    },
    {
        "name": '[0.5.1 等回合] 问不出来不醒',
        "find": '            if not (type(n) is int and n > 0):\n                tw.early = True',
        "replace": '            if n == 0:\n                tw.early = True',
    },
    {
        "name": '[0.5.1 等回合] 提前醒不记账',
        "find": '                tw.early = True\n                break\n        return True',
        "replace": '                break\n        return True',
    },
    {
        "name": '[0.5.1 等回合] 等完不直接跑下一轮',
        "find": '                break\n        return True\n    except Exception as e:',
        "replace": '                break\n        return False\n    except Exception as e:',
    },
    {
        "name": '[0.5.1 等回合] 被停掉也吞掉',
        "find": '    except Exception as e:  # noqa: BLE001 —— 等回合只是「尽量不打断」',
        "replace": '    except BaseException as e:  # noqa: BLE001 —— 等回合只是「尽量不打断」',
    },
    {
        "name": '[0.5.1 等回合] 等的时候出错不停用',
        "find": '        tw.off = True\n        _log(f"等界面里的回合时出了意外',
        "replace": '        _log(f"等界面里的回合时出了意外',
    },
    {
        "name": '[0.5.1 等回合] 等的时候出错拖到下一个 interval',
        "find": '照常换号")\n        return True',
        "replace": '照常换号")\n        return False',
    },
    {
        "name": '[0.5.1 等回合] 常驻记号不收回',
        "find": '            _turn_wait.reset(token)',
        "replace": '            pass',
    },
    {
        "name": '[0.5.1 等回合] 每轮不清 pending',
        "find": '        turn.pending = turn.settled = turn.freed = False\n',
        "replace": '        turn.freed = False\n',
    },
    {
        "name": '[0.5.1 等回合] 等完还睡 interval',
        "find": '        if _turn_pause(turn, turn_cap, interval):  # 界面里有回合在跑：短睡、早醒，然后直接跑下一轮\n            continue',
        "replace": '        if _turn_pause(turn, turn_cap, interval):  # 界面里有回合在跑：短睡、早醒，然后直接跑下一轮\n            pass',
    },
    {
        "name": '[0.5.1 等回合] 常驻循环不带记号',
        "find": '            msg = resident_round(cfg, problems)',
        "replace": '            msg = check_round(cfg, problems)',
    },
    {
        "name": '[0.5.1 等回合] 配置有问题时当成关掉',
        "find": '            turn_cap = None if problems else cfg["turn_wait"]',
        "replace": '            turn_cap = 0 if problems else cfg["turn_wait"]',
    },
    {
        "name": '[0.5.1 等回合] 常驻循环拿到的上限恒为 0',
        "find": '            turn_cap = None if problems else cfg["turn_wait"]',
        "replace": '            turn_cap = 0',
    },
    {
        "name": '[0.5.1 等回合] turn_wait 上限放宽',
        "find": '"turn_wait": (0, 3600)}',
        "replace": '"turn_wait": (0, 86400)}',
    },
    {
        "name": '[0.5.1 等回合] turn_wait 默认值改了',
        "find": '"scope": "gemini", "turn_wait": 600}',
        "replace": '"scope": "gemini", "turn_wait": 300}',
    },
    {
        "name": '[0.5.1 等回合] status 关了也提',
        "find": 'if cfg["turn_wait"] else "") + "）")',
        "replace": 'if True else "") + "）")',
    },
    {
        "name": '[0.5.1 等回合] 同名字段出现多次时挑第一个',
        "find": '    if len(rows) != 1 or rows[0][0] != name:',
        "replace": '    if not rows or rows[0][0] != name:',
    },
    {
        "name": '[0.5.1 等回合] 唯一的字段行写得不规矩也认',
        "find": '    if len(rows) != 1 or rows[0][0] != name:',
        "replace": '    if len(rows) != 1:',
    },
    {
        "name": '[0.5.1 等回合] 冒号前带空格的不算同名字段',
        "find": 'rows = re.findall(rf"^([ \\t]*{re.escape(name)}[ \\t]*):(.*)$", out, re.M)',
        "replace": 'rows = re.findall(rf"^([ \\t]*{re.escape(name)}):(.*)$", out, re.M)',
    },
    {
        "name": '[0.5.1 等回合] 字段行不要求在行首',
        "find": 'rows = re.findall(rf"^([ \\t]*{re.escape(name)}[ \\t]*):(.*)$", out, re.M)',
        "replace": 'rows = re.findall(rf"([ \\t]*{re.escape(name)}[ \\t]*):(.*)$", out, re.M)',
    },
    {
        "name": '[0.5.1 等回合] 等满上限那一刻还等',
        "find": '                elif waited >= turn_cap:',
        "replace": '                elif waited > turn_cap:',
    },
    {
        "name": '[0.5.1 等回合] 到上限了还去问',
        "find": '                elif waited >= turn_cap:',
        "replace": '                elif False:',
    },
    {
        "name": '[0.5.1 等回合] 等满不说一声',
        "find": '                    if not tw.noted and note not in notes:\n                        notes.append(note)\n',
        "replace": '',
    },
    {
        "name": '[0.5.1 等回合] 到上限那句话每轮都说',
        "find": '                    if not tw.noted and note not in notes:',
        "replace": '                    if note not in notes:',
    },
    {
        "name": '[0.5.1 等回合] 探测超时不看还剩多久',
        "find": '                    budget = min(budget, turn_cap - waited)   # 问一次也不许把上限拖过去',
        "replace": '                    pass   # 问一次也不许把上限拖过去',
    },
    {
        "name": '[0.5.1 等回合] 探测不用给定的超时',
        "find": '                    n = server_turns(budget)',
        "replace": '                    n = server_turns()',
    },
    {
        "name": '[0.5.1 等回合] 每轮都重置起点',
        "find": '            if tw.since is None:\n                tw.since, tw.cap, tw.noted, tw.released_at = _tick(), None, False, None',
        "replace": '            if True:\n                tw.since, tw.cap, tw.noted, tw.released_at = _tick(), None, False, None',
    },
    {
        "name": '[0.5.1 等回合] 重新等的时候不清「说过了」',
        "find": 'tw.since, tw.cap, tw.noted, tw.released_at = _tick(), None, False, None',
        "replace": 'tw.since, tw.cap, tw.released_at = _tick(), None, None',
    },
    {
        "name": '[0.5.1 等回合] 同一轮里放行后又改主意',
        "find": '                    tw.freed = True   # 这一轮后面再看回合',
        "replace": '                    pass   # 这一轮后面再看回合',
    },
    {
        "name": '[0.5.1 等回合] 每轮不清「已放行」',
        "find": '        turn.pending = turn.settled = turn.freed = False\n',
        "replace": '        turn.pending = turn.settled = False\n',
    },
    {
        "name": '[0.5.1 等回合] 没放行过、光凭时间过去就重新等',
        "find": '                if (waited >= turn_cap and tw.released_at is not None\n                        and now - tw.released_at >= max(turn_cap, cfg["interval"])):',
        "replace": '                if (waited >= turn_cap + max(turn_cap, cfg["interval"])):',
    },
    {
        "name": '[0.5.1 等回合] 放行以后永远不许重新等',
        "find": '                if (waited >= turn_cap and tw.released_at is not None\n                        and now - tw.released_at >= max(turn_cap, cfg["interval"])):',
        "replace": '                if False:',
    },
    {
        "name": '[0.5.1 等回合] 放行以后不等的那段时间不看 interval',
        "find": '                if (waited >= turn_cap and tw.released_at is not None\n                        and now - tw.released_at >= max(turn_cap, cfg["interval"])):',
        "replace": '                if (waited >= turn_cap and tw.released_at is not None\n                        and now - tw.released_at >= turn_cap):',
    },
    {
        "name": '[0.5.1 等回合] 放行以后不等的那段时间不看 turn_wait',
        "find": '                if (waited >= turn_cap and tw.released_at is not None\n                        and now - tw.released_at >= max(turn_cap, cfg["interval"])):',
        "replace": '                if (waited >= turn_cap and tw.released_at is not None\n                        and now - tw.released_at >= cfg["interval"]):',
    },
    {
        "name": '[0.5.1 等回合] 一放行就允许重新等',
        "find": '                if (waited >= turn_cap and tw.released_at is not None\n                        and now - tw.released_at >= max(turn_cap, cfg["interval"])):',
        "replace": '                if (waited >= turn_cap and tw.released_at is not None\n                        and now - tw.released_at >= 0):',
    },
    {
        "name": '[0.5.1 等回合] 动手了也不记放行时间',
        "find": '            if tw is not None and tw.freed and tw.released_at is None:\n                tw.released_at = _tick()   # 等满放行以后，头一次真的有候选（过了补查）走到动手这一步\n',
        "replace": '',
    },
    {
        "name": '[0.5.1 等回合] 没等满的轮次动手也记成放行',
        "find": '            if tw is not None and tw.freed and tw.released_at is None:',
        "replace": '            if tw is not None and tw.released_at is None:',
    },
    {
        "name": '[0.5.1 等回合] 每次动手都重记放行时间',
        "find": '            if tw is not None and tw.freed and tw.released_at is None:',
        "replace": '            if tw is not None and tw.freed:',
    },
    {
        "name": '[0.5.1 等回合] 候选没走到动手也算放行过',
        "find": '                    tw.freed = True   # 这一轮后面再看回合',
        "replace": '                    tw.freed = True; tw.released_at = tw.released_at or now   # 这一轮后面再看回合',
    },
])
