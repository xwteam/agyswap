"""撤回（_rollback）的随机测试：随机摆出「切了若干步 + 别的程序插了一手」的现场，核对几条不变式。

和手写用例不同，这里按「谁最后写的这个文件」记账，而不是按内容猜：
    orig    这次切换没碰过它，别人也没碰过
    us      最后一次写它的是这次切换的放入（或者目标登录期间 agy 自己的刷新）
    undone  这次切换放进去过，但已经撤回成切换前的内容了（模拟撤回做到一半）
    other   最后一次写它的是别的程序

不变式（规矩见 agyswap.py 顶部第 6 条和 docs/PLAN-0.5.md 第一节「撤回」）：

1. 结果是 stuck：现场一个字节都没动，切换记录还在。
2. 结果不是 stuck：切换记录清掉了。
3. **不是这次切换最后写的文件（orig / undone / other），撤回前后一个字节不差** —— 不管它的内容碰巧像谁的。
4. 结果是 restored：现场和切换前一模一样（逐字节）。别的了结方式都是 settled。
5. 没有别的程序插手时：结果一定是 restored，而且和切换前一模一样（不管放入做到第几步、撤回是不是做到一半、
   记录里的步数是「刚做完这一步」还是「已经记了下一步但还没动」）。
6. 撤回前现场没有任何令牌文件（有人退出了登录）：整个现场不动。
7. 撤回前现场有「既不是切换前的、也不是目标的」令牌，而且整个现场认不出是一次完整的登录：结果一定是 stuck。
8. 结果不是 stuck、而且撤回后现场的令牌全是切换前那次登录的：这次切换最后写的文件（us）都回到了切换前的内容。
9. 结果不是 stuck、撤回前现场有令牌而且没有第三者的令牌：撤回后现场不再有目标那次登录的令牌。
10. 已撤完的文件不再归本次切换。
11. 归属冲突一经发现，原地重试和换主令牌后再试都不得写现场或清记录。
"""
import json
import os
import random

from test_agyswap import A, B, C, LEGACY, SCOPE, SESSION, UNIFIED, Base, S, cred

U = "u@new.com"
EMAIL = {"a": A, "b": B, "u": U, "u2": U}


def layouts():
    return {
        "a": {LEGACY: json.dumps(cred(A)), SCOPE: "A-scope"},
        "b": {LEGACY: json.dumps(cred(B)), SCOPE: "B-scope"},
        "u": {UNIFIED: json.dumps(cred(U, unified=True)), SESSION: ""},
        "u2": {UNIFIED: json.dumps(cred(U, unified=True)), SESSION: "", SCOPE: "U-scope"},
        "a-bare": {LEGACY: json.dumps(cred(A))},
        "a-unified": {UNIFIED: json.dumps(cred(A, unified=True)), SESSION: "", SCOPE: "A-scope"},
        "ac": {LEGACY: json.dumps(cred(A)), UNIFIED: json.dumps(cred(C, unified=True)), SCOPE: "AC-scope"},
        "none": {},
        "aux-only": {SCOPE: "orphan"},
    }


def refreshed(content):
    c = json.loads(content)
    c["token"]["access_token"] += "+r"
    return json.dumps(c)


def generation(content):
    # 本生成器只写 cred、它的刷新/迁移版或固定的坏 JSON。参考模型不问生产代码认成了谁。
    if content == "{not json":
        return None
    return json.loads(content)["token"]["refresh_token"]


class RollbackFuzzTest(Base):
    def secrets(self, files):
        return {generation(files[r]) for r in S.TOKEN_FILES if r in files}

    def rollback(self, j, **kw):
        with S.pool_lock():
            return S._rollback(j, **kw)

    def meddle(self, rng, before, target, owner, untouched, done_undone=()):
        """别的程序插的一手，同时更新「谁最后写的」。返回说明；"" 表示没人插手。
        untouched：这次切换肯定没碰过的文件（单子上第 step 步之后的，和根本不在单子上的）。"""
        live = self.live_files()
        t_secrets = self.secrets(target) - self.secrets(before)
        kind = rng.choice(["", "", "", "logout", "third", "third-unified", "refresh", "aux", "aux-gone", "junk",
                           "old-back", "old-back", "mimic", "mimic", "migrate", "migrate"]
                          + (["undone-poke"] * 6 if done_undone else []))
        if kind == "logout":
            for rel in S.TOKEN_FILES:
                if rel in live:
                    os.unlink(self.path(rel))
                    owner[rel] = "other"
        elif kind == "third":
            self.put(LEGACY, json.dumps(cred("d@w.com")))
            owner[LEGACY] = "other"
        elif kind == "third-unified":
            self.put(UNIFIED, json.dumps(cred("d@w.com", unified=True)))
            owner[UNIFIED] = "other"
        elif kind == "refresh":
            toks = [r for r in S.TOKEN_FILES if r in live]
            if not toks:
                return ""
            rel = rng.choice(toks)
            self.put(rel, refreshed(live[rel]))
            if generation(live[rel]) not in t_secrets:
                owner[rel] = "other"  # 切换前那次登录自己刷新的；目标的令牌刷新算目标登录期间的事，还是 us
        elif kind == "aux":
            rel = rng.choice(S.AUX_FILES)
            self.put(rel, "someone-else")
            owner[rel] = "other"
        elif kind == "aux-gone":
            present = [r for r in S.AUX_FILES if r in live]
            if not present:
                return ""
            rel = rng.choice(present)
            os.unlink(self.path(rel))
            owner[rel] = "other"
        elif kind == "junk":
            rel = rng.choice(S.TOKEN_FILES)
            self.put(rel, "{not json")
            owner[rel] = "other"
        elif kind == "old-back":
            # 还开着的旧会话把切换前那个号的令牌写了回来（只写令牌文件，附属文件不管），目标的令牌被它盖掉 / 拿走
            if not any(r in before for r in S.TOKEN_FILES):
                return ""
            for rel in S.TOKEN_FILES:
                if rel in before:
                    self.put(rel, refreshed(before[rel]) if rng.random() < 0.5 else before[rel])
                    owner[rel] = "other"
                elif rel in live:
                    os.unlink(self.path(rel))
                    owner[rel] = "other"
        elif kind == "migrate":
            # 切换前那个号自己的 agy 把登录搬到了另一个令牌文件名下（原来的文件名拿走）
            toks = [r for r in S.TOKEN_FILES if r in before]
            if len(toks) != 1:
                return ""
            src = toks[0]
            dst = next(r for r in S.TOKEN_FILES if r != src)
            c = json.loads(before[src])
            c["token"]["access_token"] += "+moved"
            self.put(dst, json.dumps(c))
            owner[dst] = "other"
            if os.path.lexists(self.path(src)):
                os.unlink(self.path(src))
            owner[src] = "other"
        elif kind == "undone-poke":
            # 上一次撤回已经撤好的文件，之后又被别人弄成了和目标一模一样的样子：不能当成我们放的再撤一遍
            rel = rng.choice(sorted(done_undone))
            if rel in target:
                self.put(rel, target[rel])
            elif os.path.lexists(self.path(rel)):
                os.unlink(self.path(rel))
            else:
                return ""
            owner[rel] = "other"
        elif kind == "mimic":
            # 别的程序在一个「这次切换肯定没碰过」的文件上，弄出了和目标那份一模一样的样子
            # （内容相同，或者同样不在）：撤回不能因为它「像我们放的」就去动它
            cands = [r for r in S.AUX_FILES if r in untouched and live.get(r) != target.get(r)]
            if not cands:
                return ""
            rel = rng.choice(cands)
            if rel in target:
                self.put(rel, target[rel])
            else:
                os.unlink(self.path(rel))
            owner[rel] = "other"
        return kind

    def test_random_states(self):
        rng = random.Random(20261220)
        names = list(layouts())
        seen_kinds, shared_trials, mimic_trials, poke_trials, migrate_trials = set(), 0, 0, 0, 0
        changed_after_undo = 0
        for trial in range(1500):
            lay = layouts()
            bname, tname = rng.choice(names), rng.choice(["a", "b", "u", "u2"])
            before, target = lay[bname], lay[tname]
            if self.secrets(before) == self.secrets(target):
                continue  # 现场就是目标这一次登录时不会发起切换
            shared = bool(self.secrets(before) & self.secrets(target))  # 切换前的现场里本来就带着目标那次登录
            plan = S.switch_plan(before, target)
            S.apply_exact(self.home, before)
            owner = {rel: "orig" for rel in S.KNOWN_FILES}
            done = rng.randint(0, len(plan))
            for rel, content in plan[:done]:
                S._run_ops(self.home, [(rel, content)], None)
                owner[rel] = "us"
            # 记录里的步数：要么正好是做完的步数，要么已经记了下一步、但那个文件还没来得及动
            step = done + 1 if done < len(plan) and rng.random() < 0.3 else done
            # 一部分用例再模拟「撤回也做到一半」（倒着撤掉最后几步），并像程序一样把撤回进度记进 undone：
            # 撤每个文件之前先记；有时记下了最后一个、还没来得及撤就断了
            half_undone, undone, half_last_done = False, [], False
            if done and rng.random() < 0.25:
                back = list(reversed(plan[:done]))
                k = rng.randint(1, len(back))
                for rel, _c in back[:k]:
                    undone.append(rel)
                    S._run_ops(self.home, [(rel, before.get(rel))], None)
                    owner[rel] = "undone"
                half_last_done = True
                if k < len(back) and rng.random() < 0.4:
                    undone.append(back[k][0])  # 记下了、还没撤
                    half_last_done = False
                half_undone = True
            untouched = set(S.KNOWN_FILES) - {rel for rel, _c in plan[:step]}
            done_undone = set(undone) - ({undone[-1]} if undone and not half_last_done else set())
            who = self.meddle(rng, before, target, owner, untouched, done_undone)
            j = self.make_journal(before, EMAIL[tname], target, step=step, undone=undone)
            pre = self.live_files()
            t_only, b_secrets = self.secrets(target) - self.secrets(before), self.secrets(before)
            out = self.rollback(j)
            post = self.live_files()
            seen_kinds.add(out.kind)
            shared_trials += shared
            mimic_trials += who == "mimic"
            poke_trials += who == "undone-poke"
            migrate_trials += who == "migrate"
            ctx = (f"第 {trial} 次：{bname}→{tname}，单子 {len(plan)} 步、做了 {done} 步、记录写 step={step}，"
                   f"半撤={half_undone}，插手={who or '无'}，结果={out}")
            # 1、2
            if out.kind == "stuck":
                self.assertEqual(post, pre, "卡住时一个字节都不能动｜" + ctx)
                self.assertTrue(self.journal_exists(), ctx)
                # 11. 用独立随机源，不改变原状态矩阵；每次从磁盘重新读，不靠同一个 j。
                saved = S.load_journal()
                self.assertIn("hold", saved, ctx)
                self.assertEqual(self.rollback(S.load_journal()).kind, "stuck", ctx)
                self.assertEqual(self.live_files(), pre, ctx)
                self.assertEqual(S.load_journal(), saved, ctx)
                foreign = random.Random(trial).choice([before, target, lay["ac"], {}])
                altered = {r: v for r, v in pre.items() if r in S.AUX_FILES}
                altered.update({r: v for r, v in foreign.items() if r in S.TOKEN_FILES})
                S.apply_exact(self.home, altered)
                self.assertEqual(self.rollback(S.load_journal()).kind, "stuck", ctx)
                self.assertEqual(self.live_files(), altered, ctx)
                self.assertEqual(S.load_journal(), saved, ctx)
                os.unlink(S.journal_path())
            else:
                self.assertFalse(self.journal_exists(), ctx)
            # 3（两种分不出来的情况除外，PLAN 第六节写明的限制：「可能碰了也可能还没来得及」的那一个文件——
            #    放入记了步数还没动的那一个、撤回记了进度的最后一个——被别人弄成了和目标一模一样的样子）
            maybe = set()
            if step > done:
                maybe.add(plan[step - 1][0])
            if undone:
                maybe.add(undone[-1])
            for rel in S.KNOWN_FILES:
                if owner[rel] != "us":
                    if rel in maybe and pre.get(rel) == target.get(rel):
                        continue
                    self.assertEqual(post.get(rel), pre.get(rel),
                                     f"{rel} 不是这次切换最后写的（{owner[rel]}），不能动｜{ctx}")
            # 4
            if out.kind == "restored":
                self.assertEqual(post, before, "restored 只能是逐字节回到切换前｜" + ctx)
            # 5
            if not who:
                if shared and 0 < done < len(plan) or (shared and half_undone and post != before):
                    pass  # 带着目标登录的切换只认「和放进去的逐字节一样」，做到一半的留给人，允许卡住
                else:
                    self.assertEqual(out.kind, "restored", "没人插手就该干干净净地回到切换前｜" + ctx)
                    self.assertEqual(post, before, ctx)
            # 6
            if not self.secrets(pre):
                self.assertEqual(post, pre, "现场没登录：整个不动｜" + ctx)
            # 7
            pre_keys = self.secrets(pre)
            foreign = pre_keys - b_secrets - self.secrets(target)
            if foreign and (None in pre_keys or len(pre_keys) != 1):
                self.assertEqual(out.kind, "stuck", "认不准的现场只能留给人｜" + ctx)
            # 8
            if out.kind != "stuck" and self.secrets(post) and self.secrets(post) <= b_secrets and not foreign:
                for rel in S.KNOWN_FILES:
                    if owner[rel] == "us":
                        self.assertEqual(post.get(rel), before.get(rel),
                                         f"{rel} 是这次切换放进去（或拿走）的，令牌都回到切换前了它却没归位｜{ctx}")
            # 9
            if out.kind != "stuck" and self.secrets(pre) and not foreign:
                self.assertFalse(self.secrets(post) & t_only, "不该还留着目标的令牌｜" + ctx)
            # 10. 上一次撤回肯定已经撤好的文件（记录里 undone 除了最后一个），之后又变了样（令牌是切换前那次登录自己
            #     刷新的除外）：分不清是谁、要不要再撤，只能卡住交给人
            if pre_keys and not foreign and not shared:
                for rel in set(undone[:-1]):
                    c = pre.get(rel)
                    if c == before.get(rel) or (rel in S.TOKEN_FILES and c is not None and generation(c) in b_secrets):
                        continue
                    self.assertEqual(out.kind, "stuck", f"{rel} 上次已经撤好、之后又被改了，只能卡住｜{ctx}")
                    changed_after_undo += 1
        self.assertEqual(seen_kinds, {"restored", "settled", "stuck"}, "三种结果都该出现过，否则这个测试没测到东西")
        self.assertGreater(changed_after_undo, 0, "已撤好的文件又被改写的断言必须真跑到")
        self.assertGreater(shared_trials, 20, "「切换前带着目标那次登录」的组合太少，没测到")
        self.assertGreater(mimic_trials, 20, "「没碰过的文件被别人弄得像目标那份」的现场太少，没测到")
        self.assertGreater(poke_trials, 20, "「已撤好的文件又被弄得像目标那份」的现场太少，没测到")
        self.assertGreater(migrate_trials, 20, "「原号自己换了文件名」的现场太少，没测到")

    def test_seen_is_what_agy_wrote_as_the_target(self):
        """seen（本进程验证期间核对过的现场）里的内容算目标登录期间的样子：随机挑一个附属文件改成 agy 写的内容，
        带着 seen 撤回 → 逐字节回到切换前；不带 seen（进程没了）→ 分不清，卡住、不动。"""
        rng = random.Random(7)
        for trial in range(120):
            lay = layouts()
            bname, tname = rng.choice(["a", "b", "u", "u2", "a-bare", "none"]), rng.choice(["a", "b", "u", "u2"])
            before, target = lay[bname], lay[tname]
            if self.secrets(before) & self.secrets(target):
                continue
            plan = S.switch_plan(before, target)
            S.apply_exact(self.home, target)
            rel = rng.choice(S.AUX_FILES)
            touched = rel in {r for r, _c in plan}
            self.put(rel, f"agy 以目标身份写的 {trial}")
            live = self.live_files()
            ctx = f"第 {trial} 次：{bname}→{tname}，agy 改写了 {rel}（这次切换{'碰过' if touched else '没碰过'}它）"
            j = self.make_journal(before, EMAIL[tname], target, verifying=True)
            self.assertEqual(self.rollback(j).kind, "stuck", ctx)
            self.assertEqual(self.live_files(), live, ctx)
            self.assertTrue(self.journal_exists(), ctx)
            # 独立对照：这一次从一开始就有 seen，不是给已卡住的记录补授权。
            j = self.make_journal(before, EMAIL[tname], target, verifying=True)
            self.assertEqual(self.rollback(j, seen=live).kind, "restored", ctx)
            self.assertEqual(self.live_files(), before, ctx)
            self.assertFalse(self.journal_exists(), ctx)

    def test_verification_migration_and_creation(self):
        """目标可以迁移或复制主令牌，同时改写计划外附件。无证据不动，有证据撤净。"""
        rng = random.Random(51)
        for trial in range(100):
            before = layouts()[rng.choice(["a", "a-bare", "none", "aux-only"])]
            target = layouts()["b"]
            rel = rng.choice(S.AUX_FILES)
            if rel in before:
                target[rel] = before[rel]
            else:
                target.pop(rel, None)
            live = {**target, UNIFIED: refreshed(target[LEGACY])}
            if rng.choice([True, False]):
                del live[LEGACY]
            if rng.choice([True, False]):
                live[rel] = rng.choice(["", "new"])
            S.apply_exact(self.home, live)
            for seen in (None, {**live, UNIFIED: refreshed(live[UNIFIED])}):
                j = self.make_journal(before, B, target, verifying=True)
                self.assertEqual(self.rollback(j, seen=seen).kind, "stuck", trial)
                self.assertEqual(self.live_files(), live, trial)
                self.assertTrue(self.journal_exists(), trial)
            j = self.make_journal(before, B, target, verifying=True)
            self.assertEqual(self.rollback(j, seen=live).kind, "restored", trial)
            self.assertEqual(self.live_files(), before, trial)
            self.assertFalse(self.journal_exists(), trial)
            self.assertFalse(self.secrets(self.live_files()) & self.secrets(target), trial)

    def test_skip_names_a_file_that_was_never_ours(self):
        """放入时撞上别的程序：被点名的那个文件（那一步没做成）不撤、也不拿来判断；别的照撤；结果最多是 settled。"""
        rng = random.Random(11)
        kinds = set()
        for trial in range(200):
            lay = layouts()
            bname, tname = rng.choice(["a", "b", "u", "u2", "a-bare", "none"]), rng.choice(["a", "b", "u", "u2"])
            before, target = lay[bname], lay[tname]
            if self.secrets(before) & self.secrets(target):
                continue
            plan = S.switch_plan(before, target)
            S.apply_exact(self.home, before)
            k = rng.randrange(len(plan))  # 第 k+1 步撞车：前 k 步做了，这一步没做，记录里已经写着 k+1
            for rel, content in plan[:k]:
                S._run_ops(self.home, [(rel, content)], None)
            rel = plan[k][0]
            theirs = (json.dumps(cred("d@w.com", unified=rel == UNIFIED)) if rel in S.TOKEN_FILES
                      else f"别的程序写的 {trial}")
            self.put(rel, theirs)
            j = self.make_journal(before, EMAIL[tname], target, step=k + 1)
            out = self.rollback(j, skip=(rel,))
            post = self.live_files()
            kinds.add(out.kind)
            ctx = f"第 {trial} 次：{bname}→{tname}，第 {k + 1} 步（{rel}）撞车，结果={out}"
            self.assertNotEqual(out.kind, "restored", "用了 skip 的撤回不能说「已恢复」｜" + ctx)
            self.assertEqual(post.get(rel), theirs, "被点名的文件保持别的程序改后的样子｜" + ctx)
            if out.kind == "settled":
                self.assertFalse(self.journal_exists(), ctx)
                for r in S.KNOWN_FILES:
                    if r != rel:
                        self.assertEqual(post.get(r), before.get(r), f"{r} 该回到切换前｜{ctx}")
                self.assertIn(os.path.basename(rel), out.msg, ctx)
            else:
                self.assertTrue(self.journal_exists(), ctx)
                os.unlink(os.path.join(self.data_dir, "switch-journal.json"))
        self.assertIn("settled", kinds)
