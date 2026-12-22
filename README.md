<div align="center">

<h1>agyswap</h1>
<h3>agy（Antigravity CLI）多账号切换</h3>
<p>给没有桌面钥匙串的 Linux 上的 <code>agy</code> 切换 Google 账号。把自己的几个号存进本机的账号池，可以手动切号，也可以让后台服务在当前号额度快用完时自动换到剩余最多的号。单文件 Python 程序，只用标准库，自己不上网。</p>

<p>
  <img src="https://img.shields.io/badge/Python-3.11%2B-3776AB?style=flat-square&logo=python&logoColor=white" alt="Python 3.11+">
  <img src="https://img.shields.io/badge/platform-Linux-FCC624?style=flat-square&logo=linux&logoColor=black" alt="Linux">
  <img src="https://img.shields.io/badge/systemd-user_service-4E9A06?style=flat-square" alt="systemd">
  <img src="https://img.shields.io/badge/%E4%BE%9D%E8%B5%96-%E4%BB%85%E6%A0%87%E5%87%86%E5%BA%93-blue?style=flat-square" alt="依赖：仅标准库">
  <img src="https://img.shields.io/badge/License-MIT-green?style=flat-square" alt="License">
  <img src="https://img.shields.io/badge/version-v0.5.3-success?style=flat-square" alt="Version">
</p>

<p>
  <a href="#-最近更新">最近更新</a> &bull;
  <a href="#-核心功能">核心功能</a> &bull;
  <a href="#-工作原理">工作原理</a> &bull;
  <a href="#-系统要求">系统要求</a> &bull;
  <a href="#-快速开始">快速开始</a> &bull;
  <a href="#-命令速查">命令速查</a> &bull;
  <a href="#-设置项">设置项</a> &bull;
  <a href="#-注意事项">注意事项</a> &bull;
  <a href="#-文档">文档</a>
</p>

<p>
  📖 文档语言：<a href="docs/zh-CN/README.md">简体中文</a> | <a href="docs/zh-TW/README.md">繁體中文</a> | <a href="docs/en/README.md">English</a> | <a href="docs/ja/README.md">日本語</a> | <a href="docs/ko/README.md">한국어</a>
</p>

</div>

---

> [!NOTE]
> `agyswap` 是非官方工具，与 Google / Antigravity 没有关联。它只适合在自己的几个账号之间切换；频繁换号有被 Google 风控的风险，后果自担。

> [!IMPORTANT]
> 账号池和各种备份里是**明文凭证**，可能含刷新令牌：`accounts.json`、`accounts.json.before-*`、`replaced-*.json`、`login-*`、`kept-iso-*`、`switch-journal.json` 等。不要上传、同步到网盘、放进代码仓库或发给别人。

> [!TIP]
> 只适用于 `agy` 把登录存成文件的环境：没有桌面钥匙串的 Linux，比如经 SSH 登录的服务器。`agyswap` 只读写那几个登录文件，登录不在文件里的环境用不了。

---

## 📝 最近更新

> 每个版本一行，完整内容见 [CHANGELOG.md](CHANGELOG.md)。日期为北京时间（UTC+8）。

| 日期 | 更新内容 |
|------|----------|
| 2026-12-22 | v0.5.3 - `agyswap backups` 的两处边角修正：收回时转来的提示不再用正则去找超长邮箱（刻意构造的超长内容会把命令拖慢，其间还占着账号池的锁）；清理时先重读留底，再决定报错里怎么显示它的文件名。 |
| 2026-12-22 | v0.5.2 - **新增 `agyswap backups`：看、收回、清理留底。** 留底是删号、重新登录、换号时按需另存下来的登录（数据目录里的 `replaced-*`）。不带参数时只读地列出每一份：什么时候留的、哪个号、为什么留、和账号池里现存的那份是什么关系；`backups restore` 把留底里的登录放进临时目录验证，能用才收回账号池；`backups rm` 按编号、文件名、`--older 天数` 或 `--all` 清理，默认先列出来确认。 |
| 2026-12-21 | v0.5.1 - **后台自动换号会等界面里这一轮跑完再换**：新设置项 `turn_wait`（默认 600 秒，`0` = 不等）。**开着的交互界面也跟着换号**：新增 `systemd/agy-server.service`、`serverfollow.py`、`shell/agy.bash` 三个零件。修复：systemd 起的 agy 认不出新版登录文件，仓库里的 `agyswap-auto.service` 和 `agy-server.service` 现在都带 `SSH_CONNECTION`。 |
| 2026-12-20 | v0.5.0 - **切号是一次事务，只有一个提交点**：动登录文件前先写切换记录，提交之前出任何事都尝试撤回；撤回只动这次切换自己放进去的东西。新增 `agyswap recover`、HOME 与数据目录互相绑定、连着被拒的候选先冷却、两种轮替留底（覆盖或切走前另存的一份，每个号各留最近一份）。账号池格式升到 5，旧格式首次写回前先完整备份。 |
| 2026-12-19 | v0.4.0 - 开发版本，没有单独发布，内容并入 0.5.0：切换核心重写，`agyswap recover` 命令的第一版。 |
| 2026-12-19 | v0.3.0 - 切号改成有记录、可恢复的事务；刷新令牌相同才算同一次登录；每次调用 agy 前后都核对现场（agy 当前的登录文件）；自动切换只凭真查到的额度数字做决定。 |
| 2026-12-19 | v0.2.0 - 认老登录和新版登录两种登录文件；隔离查额度，不碰当前登录；后台服务 `agyswap-auto` 自动切换。 |

---

## 🌟 核心功能

> 日常用法见[使用手册](docs/zh-CN/USAGE.md)，每个命令确切会做什么见[行为参考](docs/zh-CN/REFERENCE.md)。

### 账号池与隔离加号

- 账号池是本机存各个号登录文件的地方：每个号存一组令牌和已认领的附属文件（哪些文件见[工作原理](#-工作原理)），默认在 `~/.local/share/agyswap/accounts.json`（数据目录权限 `0700`，文件权限 `0600`）。
- `agyswap add` 在独立的临时目录里跑 `agy login --no-browser`，不碰当前登录，不用先执行 `/logout`（登出可能把旧号的令牌作废）。
- 新号要过两道验证才入池：`agy login --status` 认得出这个号且邮箱一致，`agy usage --json` 查额度成功。验证没过（不管是认证被拒还是网络不通）都不入池。
- `agyswap save` 把 `agy` 当前登录的号存进池，存之前先查一次额度确认它能用；`agyswap add --from 目录` 从一个已经登录过的 HOME 目录导入，同样要过上面两道验证。

### 手动切号

- `agyswap use <目标>`：目标可以写编号、完整邮箱、能唯一匹配的邮箱片段，或 `next` / `下一个`。
- 写的是完整邮箱时只按完整邮箱找，池里没有就报错，不会按片段猜成名字相近的另一个号。
- 切走前先安置当前登录：验证通过的，把核对过的令牌存进池。不在池里又没法验证的、认不出或对不上的，以及之前用 `rm` 从池里删掉的那次登录，不收进池，另存为 `replaced-*.json`。
- 放入目标后先跑 `agy login --status`，认不出目标或邮箱对不上就撤回；通过后再跑 `agy usage --json`，明确的认证失败同样撤回。

### 自动切换

- 后台服务 `agyswap-auto`（systemd 用户服务）一轮一轮地查：实时查一次当前号额度，取 `scope` 范围里剩余最少的那一项；每轮结束后等 `interval` 秒（默认 300）再开始下一轮。
- 剩余高于阈值 `threshold`（默认 5%）不换。低于等于阈值、且过了换号后的最短等待期 `min_dwell`（默认 600 秒），才看池里其他号：候选要比当前号剩得多，也要高于阈值，先试剩余最多的。
- 当前号只凭这一轮真查到的结果决定要不要换：网络错误、超时、数字不全都不换；明确登录失效按 0% 算。候选用还没过期的上次结果来挑，选中的必要时当场补查。动文件前再查一次原号，目标放进去后严格验收，不过就尝试撤回。
- `agyswap pause [分钟]` 暂停，`agyswap resume` 恢复；手动 `agyswap use` 不受暂停影响。

### 等这一轮跑完再换

- 登录文件一被替换，agy 的共享后台服务（`agy server`，界面可以挂在它上面）就会取消界面里正在跑的回合。回合指界面里正在跑的那一轮，被取消时界面显示 `Interrupted`。
- 0.5.1 起，常驻的自动切换在决定要换、还没动手时先问一次 `agy server status`：有回合在跑就这一轮先不换，之后约每 5 秒再看一次，回合一停就重新走一遍完整流程再换。
- 最多等 `turn_wait` 秒（默认 600，`0` = 不等），等满后照常换。当前号剩余不高于 1%、当前号登录失效等情况不等。
- 手动 `agyswap use` 和 `agyswap auto --once` 不等。这个功能只是尽量不打断，它自己出问题不会拦住换号。

### 开着的界面跟着换号

- `agy` 把登录读进内存就不再看登录文件，所以换号以后，已经开着的界面还在用旧号。
- 界面用 `agy --server` 挂在 agy 自带的共享后台服务上，登录在服务进程里。换号后重启这个服务，界面自己重连、接着原来的对话、改用新号。
- 仓库附带三个零件来做这件事：`systemd/agy-server.service`、`serverfollow.py`（跟班）、`shell/agy.bash`，都不改 `agyswap.py`。细节见下文[开着的界面也跟着换号](#-开着的界面也跟着换号)。

### 切号是可撤回的事务

- 动第一个登录文件之前先写切换记录 `switch-journal.json`，然后按「放入目标 → 验证 → 记账落盘 → 清除切换记录」的顺序做。
- 「记账落盘」是唯一的提交点。提交之前出任何事（验证没过、出错、被打断）都不算数，程序尝试撤回，也就是把这次放进去的东西改回切换前的样子；提交之后出事，切换算数，只补收尾。
- 撤回只动这次切换自己放进去的东西，动每个文件前核对它还是刚才看到的样子。认出是别的程序后来写的登录就不覆盖；分不清归谁的就停下、留记录，交给人处理。有几种时间窗口里认不出外部改动，见[行为参考](docs/zh-CN/REFERENCE.md#切号时保证的几件事)的「能力边界」。
- 卡住时用 `agyswap recover` 查看并人工了结：`--restore` 恢复到切换前（只在确认这次切换没提交时才做，现在的登录先另存），`--discard` 保持现状、只解除保护。

---

## 🏗 工作原理

在没有桌面钥匙串的 Linux 上，`agy` 把登录信息存成文件。`agyswap` 只把下面四个文件当作登录文件来读写，文档里把它们合称「现场」，也就是 `agy` 当前的登录文件：

- 令牌文件（一次有效登录至少要有其中一个）：`~/.gemini/antigravity-cli/antigravity-oauth-token`（老登录）、`~/.gemini/antigravity-cli/antigravity-oauth-token-unified`（新版登录）
- 附属文件（单独存在不算登录）：`~/.gemini/antigravity-cli/antigravity-oauth-token-unified-session`、`~/.config/antigravity/credential-user-scope`

切号就是把选中账号的那组文件放回现场，并拿走多出来的旧文件。加新号、查没在用的号的额度，都在隔离的临时目录里让 `agy` 去做，不碰现场。`agyswap` 自己不上网，额度数字来自 `agy usage --json`。

```
┌──────────────────────────────────────────────────────────────────────────┐
│  终端里的命令                            后台服务 agyswap-auto           │
│  agyswap save / add / use / list         （systemd 用户服务）            │
│        |                                 每轮查当前号额度，快用完就换号  │
│        v                                        v                        │
│  +------------------------------------------------------------------+    │
│  |                           agyswap.py                             |    │
│  |   写切换记录 -> 放入目标 -> 验证 -> 记账落盘（没过就撤回）       |    │
│  +------------------------------------------------------------------+    │
│        ^                      ^                        |                 │
│        | 放回 / 拿走          | 存入 / 取出            | 加号、查别的号  │
│        v                      v                        v                 │
│  +------------------+   +------------------+   +--------------------+    │
│  | 现场             |   | 账号池           |   | 隔离的临时目录     |    │
│  | agy 当前的       |   | accounts.json    |   | agy 在这里登录、   |    │
│  | 登录文件         |   | 每个号一组文件   |   | 查额度，不碰现场   |    │
│  +------------------+   +------------------+   +--------------------+    │
│        ^ 读登录（读进内存就不再看登录文件）                              │
│  +-----------------------------+        +---------------------------+    │
│  | 共享后台服务 agy-server     |  重启  | 跟班 serverfollow.py      |    │
│  | （agy server run）          | <----- | 当前账号变了就重启服务    |    │
│  +-----------------------------+        +---------------------------+    │
│        ^ agy --server（shell/agy.bash 里的 agy() 函数）                  │
│  开着的交互界面：服务重启后自己重连，接着原来的对话，改用新号            │
└──────────────────────────────────────────────────────────────────────────┘
```

---

## 📋 系统要求

| 依赖 | 版本 | 说明 |
|------|------|------|
| 操作系统 | Linux | 没有桌面钥匙串、`agy` 把登录存成文件的环境，比如经 SSH 登录的服务器 |
| Python | 3.11 及以上 | 只用标准库，不用装第三方包 |
| agy（Antigravity CLI） | — | 已安装并登录过。核实过的版本和范围见[行为参考](docs/zh-CN/REFERENCE.md#测试与核实范围) |
| systemd 用户服务 | — | 跑后台自动切换和共享后台服务用；只手动切号可以不要 |
| bash | — | 只有「开着的界面跟着换号」那一套需要：`agy-server.service` 用 `/bin/bash -lc` 启动；`shell/agy.bash` 让终端里敲的 `agy` 挂到共享后台服务上，里面还用到 `flock` 和 `timeout` |
| pytest | — | 只有跑测试时需要 |

---

## ⚡ 快速开始

> 完整的安装步骤见[安装与部署](docs/zh-CN/DEPLOY.md)，日常用法见[使用手册](docs/zh-CN/USAGE.md)。前置条件：`agy` 已经装好，并且登录了一个号。

### 1. 安装

```bash
git clone https://github.com/xwteam/agyswap.git ~/agyswap
mkdir -p ~/.local/bin
ln -s ~/agyswap/agyswap.py ~/.local/bin/agyswap
agyswap -V        # 显示版本号，能显示就是装好了
```

仓库克隆到 `~/agyswap` 是约定的位置，服务文件按这个路径写。`~/.local/bin` 要在 `PATH` 里。

### 2. 存入当前号，加第二个号，切号

```bash
agyswap save      # 把 agy 当前登录的号存进账号池（先查一次额度确认它能用）
agyswap add       # 隔离登录第二个号，不影响当前号
agyswap list      # 列出账号池和额度，* 表示 agy 当前正在用的那一份登录
agyswap use 2     # 切到 2 号；也可以写完整邮箱、邮箱片段或 next
```

`agyswap add` 会给出一个 Google 登录网址：用浏览器打开，登录要加入的账号，把页面显示的授权码（或整个回调网址）粘回终端并回车，看到「已加入 邮箱」或「已更新 邮箱」就入池了。运行 `save` 和切号之前，先结束已经开着的 `agy` 会话：旧会话不会自动换号，还可能把旧号的登录文件写回来。

### 3. 装上并启动自动切换服务，看日志

```bash
mkdir -p ~/.config/systemd/user
cp ~/agyswap/systemd/agyswap-auto.service ~/.config/systemd/user/
systemctl --user daemon-reload
systemctl --user enable --now agyswap-auto                 # 设为随用户服务启动，并立刻启动
TZ=Asia/Shanghai journalctl --user -u agyswap-auto -n 30   # 看日志；时间戳按北京时间（UTC+8）显示，不改系统时区
```

服务文件默认程序在 `~/agyswap/agyswap.py`、`agy` 在 `~/.local/bin/agy`。实际路径不同的话，复制后先改 `ExecStart` 和 `AGYSWAP_AGY`，再执行 `daemon-reload`。停掉服务用 `systemctl --user stop agyswap-auto`。

---

## 🧭 命令速查

直接运行 `agyswap`（或直接带 `--cached`、`-r`、`--refresh`、`--json`）等价于 `agyswap list`。

| 命令 | 别名 | 参数 | 作用 |
|---|---|---|---|
| `agyswap -V` | `--version` | 无 | 显示版本号 |
| `agyswap list` | `ls` | 无 / `-r`（`--refresh`） / `--cached` / `--json` | 列出账号池和额度 |
| `agyswap save` | 无 | 无 | 验证当前登录可用后，存进账号池 |
| `agyswap add` | `login` | 无 / `--from 目录` | 隔离登录新号并入池，或从已有 HOME 目录导入 |
| `agyswap use <目标>` | `switch` | 编号 / 完整邮箱 / 邮箱片段 / `next` / `下一个` | 切换到池里的指定账号 |
| `agyswap rm <目标>` | `remove` | `-y`（`--yes`） | 从池里删掉一个号；删除本身不动 `agy` 当前登录 |
| `agyswap status` | 无 | 无 | 看当前登录、运行中的 `agy` 进程、自动切换状态和备份 |
| `agyswap backups` | `backup` | 无 / `restore <目标>` / `rm <目标…>`、`rm --older 天数`、`rm --all`（可加 `-y`，这时不能写编号） | 列出、收回、清理另存下来的登录（留底，`replaced-*`） |
| `agyswap recover` | 无 | 无 / `--restore` / `--discard` | 查看并了结一次未完成的切换 |
| `agyswap pause` | 无 | `[分钟]`（1～43200） | 暂停自动切换；不写分钟则一直停到 `resume` |
| `agyswap resume` | 无 | 无 | 恢复自动切换 |
| `agyswap config` | 无 | `[项 [值]]` | 查看全部设置、查看单个设置项或修改设置 |
| `agyswap auto` | 无 | `[--once]` | 运行自动切换循环（平时由后台服务跑）；`--once` 只查一轮 |

`save`、`add` 和实际换号的 `use` 都会验证登录，不提供跳过验证的参数。只想看、不查也不写，用 `agyswap list --cached`；不带值的 `config` 也只读设置，不带参数的 `backups` 只列出留底、同样只读。每个命令确切的行为和退出码见[行为参考](docs/zh-CN/REFERENCE.md#命令)。

---

## ⚙ 设置项

用 `agyswap config` 查看当前设置，用 `agyswap config threshold 10` 修改。改完下一轮自动切换即生效，不用重启服务。数值配置项只接受整数，改过的项存在数据目录的 `config.json` 里。配置文件读不清、格式错误、有重复键，或已知设置项的值不合法时，自动切换跳过这一轮，不用默认值代跑。配置文件里不认识的键会被忽略，所以改设置请用 `agyswap config`，不要手改文件。

| 配置项 | 默认值 | 合法范围 / 取值 | 含义 |
|---|---|---|---|
| `threshold` | `5` | `0`～`99`（整数） | 当前号剩余额度 ≤ 这个百分比时，才考虑换号 |
| `interval` | `300` | `60`～`86400`（整数，秒） | 自动切换每轮结束后等多少秒再开始下一轮 |
| `others_ttl` | `900` | `0`～`604800`（整数，秒） | 别的号查成功后的常规重查间隔；额度到恢复时间可提前重查，切换前也可能再查 |
| `retry_failed` | `120` | `0`～`604800`（整数，秒） | 别的号查失败后，隔多少秒再试 |
| `min_dwell` | `600` | `0`～`604800`（整数，秒） | 上次换号后，自动切换至少等多少秒才考虑再换 |
| `broken_retry` | `21600` | `60`～`604800`（整数，秒） | 登录失效的候选重试间隔，也用作连续被拒后的冷却时间 |
| `scope` | `gemini` | `gemini` 或 `all` | `gemini` 只看 Gemini 的 5 小时和周额度；`all` 同时看 Gemini 和第三方模型的 5 小时与周额度 |
| `turn_wait` | `600` | `0`～`3600`（整数，秒） | 后台自动换号时，界面里有回合在跑就先等它跑完，最多等这么久；`0` = 不等 |

---

## 🖥 开着的界面也跟着换号

`agy` 把登录读进内存就不再看登录文件，所以换号以后，已经开着的界面还在用旧号。办法是让界面挂在 agy 自带的共享后台服务（`agy server`）上，换号后重启这个服务。三个零件各管一段，安装步骤见[安装与部署](docs/zh-CN/DEPLOY.md)，跟班什么时候动手、可调的环境变量见[行为参考](docs/zh-CN/REFERENCE.md#开着的交互界面也跟着换号共享后台服务)：

| 零件 | 作用 |
|---|---|
| `systemd/agy-server.service` | 用 systemd 跑 `agy server run`。启动前记下这一次启动时的账号，启动后等它就绪。平时不常驻，开界面时才起。 |
| `serverfollow.py watch`（跟班，由 `systemd/agy-server-follow.service` 常驻运行） | 每 5 秒看一次：`agyswap list --cached --json` 认定的当前账号和这一次启动时记下的不一样了，就重启服务。没有界面挂着满 10 分钟，把服务停掉。 |
| `shell/agy.bash` 里的 `agy()` 函数（放进 `~/.bashrc`） | 终端里敲 `agy`、`agy -c`、`agy --model X` 这类常见启动方式时，先启动服务，再用 `agy --server` 挂上去；服务起不来、几秒内没连上、或用了白名单以外的参数，照旧单独运行。 |

换号时界面会怎样：

- **界面空着的时候换号，是无感的。** 正常情况下换号后大约 20 秒服务重启，界面自己重连，接着原来的对话，之后的请求扣的是新号的额度。服务有没有重启成，看跟班的日志。
- **界面里正好有回合在跑。** 后台自动换号会先等回合跑完再换，最多等 `turn_wait` 秒。手动 `agyswap use`、等满上限、或回合恰好在动手前最后那一下之后才开始时，这一轮仍会被打断（界面显示 `Interrupted`）；服务重启后在界面里发一句「继续」即可，对话内容都在。
- **跟班重启服务前也会等。** 有回合在跑就等它跑完，从看到新账号起最多等 120 秒，到点还没完就直接重启。
- **只管用 `agy()` 函数挂上后台服务的界面。** 直接敲 `command agy`、或者换号前就单独开着的界面，继续用旧号，要重开。临时不挂后台服务用 `AGY_NO_SERVER=1 agy`。
- **`shell/agy.bash` 原样使用时会给 agy 加 `--dangerously-skip-permissions`**，所有工具权限请求自动批准。[安装与部署](docs/zh-CN/DEPLOY.md)里的安装命令默认去掉它，想要全权限再照那里的说明换一行。

---

## ⚠ 注意事项

1. **明文凭证。** `accounts.json`、`accounts.json.before-*`、`replaced-*.json`、`login-*`、`kept-iso-*`、`switch-journal.json`、`switch-journal.json.bad-*` 和隔离临时目录里都可能有刷新令牌。不要上传、同步到网盘、放进代码仓库或发给别人。
2. **使用范围。** 只适合在自己的几个账号之间切换。频繁换号有被 Google 风控的风险；默认自动切换每轮结束后等 5 分钟再查，上次换号后至少 10 分钟才考虑自动再换。
3. **旧会话不会自动换号。** 切换前打开的 agy 可能继续用旧号、写回旧文件。先用 `agyswap pause` 暂停自动切换，结束可能写登录文件的旧会话，再切号或用 `agyswap resume` 恢复自动切换。
4. **普通 `list` 不是只读命令。** 它会查询当前受管账号的额度，可能刷新登录文件、更新账号池或处理未完成的切换。只想看缓存用 `agyswap list --cached`。
5. **由 systemd 起的 agy 要带上 `SSH_CONNECTION`。** agy 只有在像 SSH 会话的环境里（有 `SSH_CONNECTION` 之类的变量）才读新版登录文件 `antigravity-oauth-token-unified`；没有时，新版登录的号一律是「not signed in」，老文件名的号不受影响。仓库里的 `agyswap-auto.service`、`agy-server.service` 已经带了；别的会调用 agy 的常驻服务也要加同样一行。
6. **切换中断后可能需要人工了结。** 正常收到并处理终止信号时，程序会尽量撤回未提交的切换；强杀、断电或整机重启后可能无法自动撤回。按提示运行 `agyswap recover` 查看情况，核实后再选 `--restore` 或 `--discard`。
7. **一套登录只交给一套 agyswap 管理。** 不要让不同 HOME、不同数据目录或不遵守同一把锁的旧版同时管理它。
8. **只认 agy 直接打印的原文。** 登录成功、登录失效都只认 agy 1.6.1 直接打印的那几句话。agy 升级后如果自动切换表现异常，先 `agyswap pause`，再运行 `agyswap status` 看它怎么说。

认证环境限制、升级前要核对的事、备份怎么清理等其余条目见[行为参考](docs/zh-CN/REFERENCE.md#注意)。

---

## 🗂 项目结构

```
agyswap/
├── agyswap.py                      # 主程序（单文件，只用标准库）
├── serverfollow.py                 # 跟班：record / wait-ready / watch 三个子命令
├── systemd/
│   ├── agyswap-auto.service        #   后台自动切换（跑 agyswap.py auto）
│   ├── agy-server.service          #   共享后台服务（跑 agy server run）
│   └── agy-server-follow.service   #   跟班（跑 serverfollow.py watch）
├── shell/
│   └── agy.bash                    # agy() 函数，放进 ~/.bashrc
├── tests/                          # pytest 测试；fake_agy.py 是假 agy，fixtures/ 是历史版本的 agyswap.py（测试素材）
├── tools/                          # 变异测试：mutate.py 是运行工具，mutations.py 是变异清单，另有示例清单、分片和快跑脚本（含对照表 mut_killmap.json）
├── docs/
│   ├── PLAN-0.5.md                 # 设计规格
│   └── zh-CN/ zh-TW/ en/ ja/ ko/   # 五种语言的文档（README / USAGE / REFERENCE / DEPLOY），以简体中文为准
├── .github/workflows/ci.yml        # CI：在 Python 3.11、3.12、3.13 上跑测试
└── CHANGELOG.md / LICENSE / README.md
```

---

## 🧪 开发与测试

```bash
python3 -m pip install pytest
python3 -m pytest -q tests   # 在临时目录里用假 agy 跑，不碰真实登录
```

- **`tests/fake_agy.py`** 是测试用的假 `agy`，只模拟 `agyswap` 会调用的几个子命令。其中老登录与新版登录文件并存时的优先顺序、部分错误输出的确切文字是假设，未在真 `agy` 上逐一核实。
- **`tools/mutate.py`** 是变异测试运行工具：按清单逐处改坏目标文件，验证测试能否抓到。每条变异在独立的临时副本里跑，跑完就删。清单格式见 `tools/mutations_example.py`，`tools/mutations.py` 是 agyswap 自己的清单。
- **设计规格**在 [`docs/PLAN-0.5.md`](docs/PLAN-0.5.md)：切换记录的格式、撤回的判定表、固有限制。改代码前先读 `agyswap.py` 文件头列的六条规矩。

---

## 📚 文档

| 文档 | 内容 |
|------|------|
| [使用手册](docs/zh-CN/USAGE.md) | 平时怎么用 |
| [行为参考](docs/zh-CN/REFERENCE.md) | 每个命令、每种情况下确切会做什么、不会做什么 |
| [安装与部署](docs/zh-CN/DEPLOY.md) | 怎么装，后台服务怎么安装、启动和停止 |
| [设计规格](docs/PLAN-0.5.md) | 内部设计：切换记录的格式、撤回的判定表 |
| [更新日志](CHANGELOG.md) | 版本历史 |

---

## 📄 许可协议

本项目采用 [MIT 许可](LICENSE)：

- **允许**：个人学习、研究、自用、二次开发
- **要求**：保留版权与许可声明

本项目与 Google / Antigravity 没有关联。使用者需自行承担风险并遵守相关服务条款。

---

## ⚠ 免责声明

1. **技术性质**：agyswap 是在本机切换 `agy` 登录文件的工具。它只适合在自己的几个账号之间切换；频繁换号有被 Google 风控的风险，由此产生的账号风险和一切后果由使用者自行承担。
2. **无担保声明**：本项目按「原样」提供，不作任何明示或暗示的保证，包括但不限于适销性、特定用途适用性。开发者不对因使用本项目导致的账号受限、登录失效、数据丢失或其他任何损失承担责任。
3. **数据与隐私**：agyswap 完全在本机运行，自己不上网，不收集、不上传任何数据；登录和查额度都是调用本机的 `agy` 去做。凭证以明文存在本机的数据目录里，请妥善保管，切勿泄露。
4. **合规责任**：使用者应确保其使用行为符合所在地区的法律法规和相关服务条款。
5. **第三方服务**：本项目与 Google / Antigravity 无任何关联或授权关系。`agy` 及其服务的可用性和行为由其提供方负责，与本项目无关。

---

<div align="center">
  <sub>单文件 Python 程序，只用标准库 | 为 agy（Antigravity CLI）切换账号</sub>
</div>
