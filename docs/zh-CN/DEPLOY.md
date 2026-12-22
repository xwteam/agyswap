# agyswap 安装与部署

📖 [简体中文](DEPLOY.md) | [繁體中文](../zh-TW/DEPLOY.md) | [English](../en/DEPLOY.md) | [日本語](../ja/DEPLOY.md) | [한국어](../ko/DEPLOY.md)

这份文档说明怎么装 `agyswap`、怎么起后台自动切换服务、怎么让开着的界面跟着换号，以及怎么升级和卸载。装好以后平时怎么用，看[使用手册](USAGE.md)；每个命令**确切**会做什么，以[行为参考](REFERENCE.md)为准。

[前提](#前提) · [安装 agyswap](#安装-agyswap) · [建账号池](#建账号池) · [自动切换服务](#自动切换服务) · [界面跟着换号（可选）](#界面跟着换号可选) · [别的会调用 agy 的常驻服务](#别的会调用-agy-的常驻服务) · [升级](#升级) · [卸载](#卸载) · [数据放在哪](#数据放在哪)

> [!WARNING]
> 账号池（`agyswap` 存各个号登录文件的地方）和各种备份里是**明文凭证**，可能有刷新令牌。数据目录（默认 `~/.local/share/agyswap/`）不要上传、同步到网盘、放进代码仓库或发给别人。
> `agyswap` 只适合在自己的几个账号之间切换，频繁换号有被 Google 风控的风险。本项目与 Google / Antigravity 没有关联。

## 前提

| 依赖 | 要求 | 说明 |
|------|------|------|
| 操作系统 | Linux | 没有桌面钥匙串、`agy` 把登录存成文件的环境，比如经 SSH 登录的服务器 |
| Python | 3.11 及以上 | 只用标准库，不用装第三方包。服务文件里按 `/usr/bin/python3` 写 |
| agy（Antigravity CLI） | 已安装并登录过 | 服务文件里按 `~/.local/bin/agy` 写。核实过的版本和范围见[行为参考](REFERENCE.md#测试与核实范围) |
| git | — | 克隆和升级仓库用 |
| systemd 用户服务 | — | 跑后台自动切换和「界面跟着换号」那一套用；只手动切号可以不要。`agy-server.service` 里让重试间隔逐步拉长的 `RestartSteps`、`RestartMaxDelaySec` 要 systemd 254 及以上，更旧的版本会忽略这两行，按固定 3 秒重试 |
| bash | — | 只有「界面跟着换号」那一套需要：`agy-server.service` 用 `/bin/bash -lc` 启动，`shell/agy.bash` 里还用到 `flock` 和 `timeout` |

动手前确认两件事：

- **`agy` 已经装好，并且登录了一个号。** 运行 `agy login --status`，直接打印出 `Signed in as 邮箱` 就是登录着。
- **`agy` 把登录存成了文件。** `agyswap` 只把 `~/.gemini/antigravity-cli/` 和 `~/.config/antigravity/` 下的四个文件当作登录文件来读写（清单见[行为参考 · 原理](REFERENCE.md#原理)）。登录以后 `~/.gemini/antigravity-cli/` 里有 `antigravity-oauth-token` 或 `antigravity-oauth-token-unified`，就是这种环境；登录不在文件里的环境用不了。

```bash
python3 --version                # 要 3.11 及以上
agy login --status               # 看到 Signed in as 邮箱
ls ~/.gemini/antigravity-cli/    # 里面有上面说的令牌文件
```

> [!NOTE]
> `agyswap` 只支持默认的文件认证和默认的配置位置。`HOME` 必须是非空的绝对路径；环境里设了换认证方式或换配置目录的变量（比如 `AGY_ADC_AUTH`、`GEMINI_HOME`）时，它拒绝运行。完整清单见[行为参考 · 注意](REFERENCE.md#注意)里「认证环境限制」和「配置路径重定向保护」两条。

## 安装 agyswap

```bash
git clone https://github.com/xwteam/agyswap.git ~/agyswap
mkdir -p ~/.local/bin
ln -s ~/agyswap/agyswap.py ~/.local/bin/agyswap
agyswap -V        # 显示版本号，能显示就是装好了
```

- **仓库克隆到 `~/agyswap` 是约定的位置**，三个服务文件都按这个路径写。放到别处也行，后面装服务时要改服务文件里的路径。
- **`~/.local/bin` 要在 `PATH` 里。** `agyswap -V` 提示找不到命令，就把 `export PATH="$HOME/.local/bin:$PATH"` 加进 `~/.bashrc`，新开一个终端再试。
- **`agyswap` 怎么找 `agy`**：先看环境变量 `AGYSWAP_AGY`，再找 `PATH` 里的 `agy`，最后试 `~/.local/bin/agy`；都没有就报「找不到 agy 程序」。
- 不用装别的东西：`agyswap.py` 是单文件程序，只用标准库。

## 建账号池

```bash
agyswap save      # 把 agy 当前登录的号存进账号池（会先查一次额度确认它能用）
agyswap add       # 隔离登录第二个号，不影响当前号
agyswap list      # 列出账号池和额度，* 表示 agy 当前正在用的那一份登录
```

运行 `save` 之前，先结束已经开着的 `agy` 会话。`add` 会给出一个 Google 登录网址，在浏览器里登录后把授权码粘回终端。自动切换要池里至少有 2 个号才会工作。每一步会看到什么、怎么从别的 HOME 目录导入，见[使用手册 · 第一次使用](USAGE.md#第一次使用)。

## 自动切换服务

后台服务 `agyswap-auto` 是一个 systemd 用户服务，跑的是 `agyswap auto`：每隔一段时间查当前号额度，快用完时换到剩余最多的号。只手动切号可以跳过这一节。让它长期无人值守地跑之前，先读[行为参考](REFERENCE.md#切号时保证的几件事)里的「能力边界」和[注意](REFERENCE.md#注意)一节，尤其是：换号前就开着的旧会话可能把旧登录写回来。

### 安装并启动

仓库不在 `~/agyswap`，或者 `agy` 不在 `~/.local/bin/agy` 的，先看下面的[路径不一样时改哪两处](#路径不一样时改哪两处)：复制以后先改服务文件，再执行后两行。

```bash
mkdir -p ~/.config/systemd/user
cp ~/agyswap/systemd/agyswap-auto.service ~/.config/systemd/user/
systemctl --user daemon-reload
systemctl --user enable --now agyswap-auto      # 设为随用户服务启动，并立刻启动
```

阈值、间隔等设置用 `agyswap config` 改，下一轮生效，不用重启服务。有哪些设置项见[行为参考 · 设置项](REFERENCE.md#设置项)。

### 路径不一样时改哪两处

服务文件默认程序在 `~/agyswap/agyswap.py`、`agy` 在 `~/.local/bin/agy`。实际路径不同的话，复制后先改 `~/.config/systemd/user/agyswap-auto.service` 里的这两行，再执行 `daemon-reload`：

```ini
# agy 在哪
Environment=AGYSWAP_AGY=%h/.local/bin/agy
# 用哪个 Python、程序在哪
ExecStart=/usr/bin/python3 %h/agyswap/agyswap.py auto
```

`%h` 是 systemd 的写法，代表你的 HOME 目录。

### 看日志、停止

```bash
TZ=Asia/Shanghai journalctl --user -u agyswap-auto -n 30   # 最近 30 行；时间戳按北京时间（UTC+8）显示，不改系统时区
agyswap status                                             # 其中一行以「自动切换服务：在运行」开头
systemctl --user stop agyswap-auto                         # 停掉
systemctl --user disable --now agyswap-auto                # 停掉，并且以后不再随用户服务启动
```

- **日志正文里的时间是北京时间（UTC+8）**，比如 `[12-22 11:11:38 北京时间] you@example.com 剩 62%，够用`。`journalctl` 自己加在行首的时间戳取决于查看时的时区，所以命令前面加了 `TZ=Asia/Shanghai`。
- 启动时会写一行 `agyswap <版本号> auto 启动`。之后状态没变化时约每小时再报一次，不是每轮都写。每一轮的日志怎么读，见[使用手册 · 看日志](USAGE.md#看日志)。
- 只是想让它暂时别换号，用 `agyswap pause` 和 `agyswap resume`，不用停服务。
- **同一数据目录只能跑一个 `agyswap auto`。** 服务在跑的时候再手动运行 `agyswap auto`（包括 `--once`），会报「已经有一个 agyswap auto 在跑了」。

### 没人登录时也要常驻

systemd 用户服务默认跟着登录会话走：这个用户的最后一个会话退出后，用户服务会被停掉；机器重启后，也要等这个用户登录才会起来。服务器上要让 `agyswap-auto` 在没人登录时照常跑，给这个用户打开 linger：

```bash
loginctl enable-linger "$USER"          # 提示没有权限就在前面加 sudo
loginctl show-user "$USER" -p Linger    # 显示 Linger=yes 就是开了
```

### 服务文件里的 SSH_CONNECTION

`agyswap-auto.service` 里有这样一行（`agy-server.service` 里也有），不要删：

```ini
Environment="SSH_CONNECTION=127.0.0.1 0 127.0.0.1 22"
```

`agy` 只有在像 SSH 会话的环境里（`SSH_CONNECTION`、`SSH_CLIENT`、`SSH_TTY` 任一非空，或者设了 `AGY_CLI_FORCE_FILE_TOKEN_STORAGE=1`）才读新版登录文件 `antigravity-oauth-token-unified`。systemd 起的服务没有这些变量，新版登录的号在服务里会被当成没登录（「not signed in」），自动切换就换不到它；老文件名的号不受影响。这一行给服务补上同样的环境，服务里的 `agy` 和终端里经 SSH 进来的 `agy` 才看到同一份登录。不要换成 `AGY_CLI_FORCE_FILE_TOKEN_STORAGE`：这个变量非空时 `agyswap` 拒绝运行。

## 界面跟着换号（可选）

`agy` 把登录读进内存就不再看登录文件，所以换号以后，已经开着的界面还在用旧号。仓库附带三个零件解决这件事：让界面挂在 agy 自带的共享后台服务（`agy server`）上，换号后重启这个服务，界面自己重连、接着原来的对话、改用新号。用不着的话整节跳过，不影响切号和自动切换。

| 零件 | 是什么 |
|------|--------|
| `systemd/agy-server.service` | 共享后台服务：用 systemd 跑 `agy server run`。平时不常驻，开界面时才起，所以不用 `enable` |
| `systemd/agy-server-follow.service` | 跟班：常驻运行 `serverfollow.py watch`，发现换号了就重启上面的服务；没有界面挂着满 10 分钟，把它停掉 |
| `shell/agy.bash` | `agy()` 函数，放进 `~/.bashrc`：终端里用常见方式启动 `agy`（`agy`、`agy -c`、`agy --model X` 这类）时先起服务，再用 `agy --server` 挂上去；挂不上，或者用了白名单以外的参数（`-p`、`--add-dir`、`--sandbox`…），就照旧单独运行 |

### 安装

> [!WARNING]
> **`shell/agy.bash` 里的函数原样使用时会给 `agy` 加 `--dangerously-skip-permissions`：所有工具权限请求自动批准。** 下面的安装命令默认把这个参数去掉；确实想要全权限，再照后面说的换一行。

```bash
mkdir -p ~/.config/systemd/user
cp ~/agyswap/systemd/agy-server.service ~/agyswap/systemd/agy-server-follow.service ~/.config/systemd/user/
systemctl --user daemon-reload
systemctl --user enable --now agy-server-follow.service
sed '/^ *command agy/s/ --dangerously-skip-permissions//' ~/agyswap/shell/agy.bash >> ~/.bashrc   # 把函数放进 ~/.bashrc（去掉全权限参数），新开的终端生效
```

最后一行的 `sed` 只去掉两处 `command agy …` 里的全权限参数，别的不动（函数开头的注释仍写着「默认全权限」，以实际命令为准）。确实想要全权限（所有工具权限请求自动批准）的话，把最后一行换成下面这一行：

```bash
cat ~/agyswap/shell/agy.bash >> ~/.bashrc
```

- `~/.bashrc` 里原来已经有 `agy()` 函数的，把它换成这一份，不要留两个。
- 仓库或 `agy` 不在默认位置时，复制完服务文件先别往下执行，照实际路径改好这几处再继续：`agy-server.service` 的 `ExecStartPre`、`ExecStartPost` 和 `agy-server-follow.service` 的 `ExecStart` 按 `~/agyswap/serverfollow.py` 写；`agy-server.service` 的 `ExecStart`、`ExecStop` 按 `~/.local/bin/agy` 写。跟班自己调 `agy` 默认也用 `~/.local/bin/agy`，要换就在这两个服务文件里都加一行 `Environment=AGY_FOLLOW_AGY=实际路径`。

### 验证

```bash
systemctl --user status agy-server agy-server-follow
TZ=Asia/Shanghai journalctl --user -u agy-server-follow -n 20
```

- 跟班（`agy-server-follow`）应该是 `active (running)`。刚装好时，日志里有一行形如 `[12-22 11:11:38 北京时间] 跟班启动：每 5 秒看一次，…`；日志正文里的时间同样是北京时间（UTC+8）。
- `agy-server` 没开界面时是 `inactive`，这是正常的。新开一个终端敲 `agy`，再看它就是 `active (running)` 了。
- 有界面挂着的时候换号，跟班日志里会依次出现「账号换了…」和「后台服务已重启，开着的界面会自动重连并改用 …」。界面空着时，正常情况下从换号到服务重启大约 20 秒。

### 临时不挂、整个关掉

```bash
AGY_NO_SERVER=1 agy     # 这一次不挂共享后台服务，单独运行（装的时候保留了全权限参数的话照加）
command agy             # 绕过 agy() 函数直接运行 agy 本体：不挂，也不带函数里加的任何参数
systemctl --user disable --now agy-server-follow agy-server   # 整个关掉；再把 ~/.bashrc 里那段函数删掉（新开的终端生效）
```

- **不要手动跑 `agy server start` / `stop` / `restart`。** 服务归 systemd 管，手动起的那个跟班看不见。要重启用 `systemctl --user restart agy-server`；你自己用 `systemctl --user stop agy-server` 停掉的，跟班不会把它拉起来。
- 只有用 `agy()` 函数挂上后台服务的界面才跟着换号。日常怎么用、换号时界面里会看到什么，见[使用手册](USAGE.md#开着的界面跟着换号)；跟班什么时候动手，见[行为参考](REFERENCE.md#开着的交互界面也跟着换号共享后台服务)。

### 环境变量

跟班的设置都在环境变量里，写在服务文件的 `Environment=` 里。下表前七项是秒数：没设、不是数、比下限小（没注明下限的是 0），都用默认值。最后两项是路径。

| 环境变量 | 默认值 | 含义 |
|----------|--------|------|
| `AGY_FOLLOW_POLL` | `5` | 多久看一次（下限 1） |
| `AGY_FOLLOW_SETTLE` | `10` | 新账号要连续看到这么久才动 |
| `AGY_FOLLOW_MAX_WAIT` | `120` | 从看到新账号起，最多等正在跑的回合（界面里正在执行的那一轮）多久 |
| `AGY_FOLLOW_IDLE_STOP` | `600` | 没有界面挂着多久就把服务停掉；`0` = 不自动停 |
| `AGY_FOLLOW_MIN_GAP` | `30` | 两次重启至少隔多久；连续不顺会翻倍，最多 32 倍（默认值下是 16 分钟） |
| `AGY_FOLLOW_READY_WAIT` | `20` | 启动后最多等服务就绪多久（下限 1） |
| `AGY_FOLLOW_RECORD_WAIT` | `20` | 启动前碰上换号没做完，最多等它多久；到点这次就不启动 |
| `AGY_FOLLOW_AGY` | `~/.local/bin/agy` | 跟班调用哪个 `agy`（用来问 `agy server status`） |
| `AGY_FOLLOW_AGYSWAP` | 和 `serverfollow.py` 放在一起的 `agyswap.py` | 跟班调用哪个 `agyswap`；要换入口，设成一个可执行文件的路径 |

前五项是 `serverfollow.py watch` 用的，写在 `agy-server-follow.service`；`AGY_FOLLOW_READY_WAIT`、`AGY_FOLLOW_RECORD_WAIT` 是服务启动前后那两步用的，写在 `agy-server.service`；`AGY_FOLLOW_AGY`、`AGY_FOLLOW_AGYSWAP` 两个文件都要写。改完执行 `systemctl --user daemon-reload`，再 `systemctl --user restart agy-server-follow`；写在 `agy-server.service` 里的，等它下次启动时生效。

## 别的会调用 agy 的常驻服务

你自己别的会调用 `agy` 的常驻服务，也要加[同样一行](#服务文件里的-ssh_connection)，否则换到新版登录的号以后它们会用不了。用 systemd 的 drop-in（放在 `服务名.service.d/` 目录里的补充配置）加，不用改原来的服务文件：

```bash
mkdir -p ~/.config/systemd/user/你的服务名.service.d
cat > ~/.config/systemd/user/你的服务名.service.d/ssh-connection.conf <<'EOF'
[Service]
Environment="SSH_CONNECTION=127.0.0.1 0 127.0.0.1 22"
EOF
systemctl --user daemon-reload
systemctl --user restart 你的服务名.service
```

- 也可以运行 `systemctl --user edit 你的服务名.service`，在打开的编辑器里写上面 `[Service]` 那两行。系统级的服务（不带 `--user` 的）同理，drop-in 目录是 `/etc/systemd/system/你的服务名.service.d/`。
- 统一用 `SSH_CONNECTION`。`AGY_CLI_FORCE_FILE_TOKEN_STORAGE=1` 对 `agy` 也有同样的效果，但这个变量非空时 `agyswap` 拒绝运行。

## 升级

升级前先做完下面四件事，再动仓库：

1. **读[更新日志](../../CHANGELOG.md)里新版本的说明，和[行为参考 · 注意](REFERENCE.md#注意)里的升级条目**：「从上一版 0.5 升级也要核对两份登录」「从 0.3 / 0.4 升级」「一套登录只交给一套 agyswap 管理」（新旧版本不要混着跑）。
2. **停掉正在跑的自动切换**（装了才需要），并结束可能写登录文件的旧 `agy` 会话：`systemctl --user stop agyswap-auto`。
3. **用现在装着的旧版本运行 `agyswap status`，看它的输出**：提示有没做完的切换，就先用旧版本自己的办法了结（有 `recover` 命令的版本用 `agyswap recover`）。只看退出码不够，有没做完的切换时退出码也可能是 0。查不清就先不要升级。
4. **备份数据目录**（默认 `~/.local/share/agyswap/`）。备份里是明文凭证，同样要当凭证保管。

然后更新仓库：

```bash
git -C ~/agyswap pull
agyswap -V        # 确认版本
```

- **`git pull` 只更新仓库里的文件。** `~/.config/systemd/user/` 下的服务文件和 `~/.bashrc` 里的 `agy()` 函数是当初复制过去的，不会跟着变。更新日志提到它们有改动时，把改动合进你装的那一份。服务文件：你装的那份从没改动过才可以直接重新复制，改过的（路径、`Environment=` 或别的）要对照着合并，别把自己的设置冲掉，改完执行 `systemctl --user daemon-reload`。`agy()` 函数：先把 `~/.bashrc` 里旧的那段删掉，再照当初安装时的同一种装法放进去（默认装法是去掉全权限参数的那一行 `sed`），免得权限设置跟着变。比如 0.5.1 起仓库里的服务文件才带 `SSH_CONNECTION` 那一行，从更早的版本升上来要更新 `agyswap-auto.service`。没装过服务的不用装。
- **最后只把原来在跑的服务启动回来**：升级前在跑自动切换的，执行 `systemctl --user start agyswap-auto`；装了「界面跟着换号」的，再执行 `systemctl --user try-restart agy-server-follow`（它原来没在跑就不会被启动）。
- **账号池需要迁移的话**（格式版本变了，或者池里有新版要挪位置的内容），新版第一次写回前会先把旧池备份成数据目录里的 `accounts.json.before-<版本>-*`，确认升级无误后再手动删。不能指望一定有这份自动备份，所以第 4 步的备份不能省。
- `agy` 自己升级以后如果自动切换表现异常，先 `agyswap pause`，再运行 `agyswap status` 看它怎么说。

## 卸载

先停服务，再核对，再删东西。一步一步来，不要整段复制执行。

```bash
# 1. 停掉并禁用服务（只写装过的；没装「界面跟着换号」的，这一行只写 agyswap-auto）
systemctl --user disable --now agyswap-auto agy-server-follow agy-server

# 2. 服务停了以后看一眼状态
agyswap status
```

看第 2 步的输出，确认两件事再往下做：没有没做完的切换（有就先用 `agyswap recover` 了结）；现在登录的就是你想留下的那个号（不是就先 `agyswap use N` 切过去）。先停服务再看，免得看完以后自动切换又换了号。

```bash
# 3. 删服务文件：只删当初从本仓库复制过去的那几份。没装过的不要删；同名但是你自己写的也不要删
rm -f ~/.config/systemd/user/agyswap-auto.service          # 装过自动切换服务的
rm -f ~/.config/systemd/user/agy-server.service \
      ~/.config/systemd/user/agy-server-follow.service     # 装过「界面跟着换号」的
systemctl --user daemon-reload

# 4. 用编辑器把 ~/.bashrc 里那段函数删掉（从「# agy 启动函数」那行注释到 agy() 函数结尾）

# 5. 删软链（先运行 ls -l ~/.local/bin/agyswap 看一眼，确认它还是指向仓库里 agyswap.py 的那个软链）
rm ~/.local/bin/agyswap
```

第 1、3、4、5 步本身不会登出 `agy`，也不删登录文件和数据目录。第 2 步之后你自己运行的 `agyswap recover`、`agyswap use` 会按它们的规矩改动登录文件。

**仓库目录、数据目录这些整个目录，要不要删由你自己决定；`agyswap` 没有替你删它们的命令，这里也不给现成的删除命令。动手之前逐项确认，有一项拿不准就先留着：**

- **要删的目录是 `agyswap` 专用的，里面没有别的要留的东西。** 默认布局下仓库目录是 `~/agyswap`，数据目录是 `~/.local/share/agyswap/`，都只放 `agyswap` 的东西；用过 `AGYSWAP_DIR` 或 `XDG_DATA_HOME` 的，数据目录可能和别的程序共用，或者就在仓库目录里面。
- **数据目录和两个登录目录的真实位置，既不是要删的那个目录，也不在它里面。** `readlink -e ~/.agyswap.data`、`readlink -e ~/.agyswap.auth`、`readlink -e ~/.agyswap.config` 各运行一次，对照输出的路径；哪一条报错或没有输出，就当作没确认。
- **通往登录文件和数据目录的路径不经过要删的目录。** `~/.gemini/antigravity-cli`、`~/.config/antigravity` 或数据目录要是经过符号链接才到真实位置，中间的链接也不能在要删的目录里。
- **数据目录里是明文凭证。** 留着，以后重装可以接着用，但要一直当凭证保管；删掉，池里其它号的登录和所有备份就都没了，以后要用得重新登录。

下面这些是 `agyswap` 留在别处的东西，移除服务、函数和命令入口（第 1、3、4、5 步）不会动它们：

- **`agyswap` 在数据目录以外建的管理文件**，都是符号链接或锁文件，不是登录文件：
  - HOME 下：`~/.agyswap.data`（指向数据目录）、`~/.agyswap.auth` 和 `~/.agyswap.config`（指向 `~/.gemini/antigravity-cli`、`~/.config/antigravity` 的真实目录）、`~/.agyswap.lock`（锁文件）；
  - 认证目录和配置目录里：`~/.gemini/antigravity-cli/.agyswap.owner`、`~/.config/antigravity/.agyswap.owner`（指向 `~/.agyswap.lock`）；
  - 数据目录里还有一个 `.agyswap.home`（指回 HOME），随数据目录一起处理。

  确定以后不再用 `agyswap` 才删它们；还要接着用就别动，[行为参考](REFERENCE.md#数据目录里的文件)写明了不要为了消除报错去删这些标记。程序异常退出过的话，认证目录和配置目录里还可能留下 `.agyswap-tmp-*` 临时文件，当明文凭证对待。
- **`agy` 的登录。** 移除服务、函数和命令入口本身不会登出 `agy`，也不删登录文件；登录文件和通往它们的路径都没被你删掉的话，`agy` 接着用卸载那一刻登录的号。

## 数据放在哪

默认数据目录是 `~/.local/share/agyswap/`（目录权限 `0700`），账号池、切换记录（切号时动登录文件之前写下的记录）、暂停标记、设置和各种备份都在里面。设了 `AGYSWAP_DIR` 就用它；没设 `AGYSWAP_DIR` 但设了 `XDG_DATA_HOME`，就用它下面的 `agyswap/`。

- 命令行和后台服务必须用同一个数据目录，对不上会被拒绝。用了自定义目录的话，装了的每个服务文件里也要加同样的 `Environment=`（比如 `Environment=AGYSWAP_DIR=你的目录`）。
- 同一个 HOME 只能用一个数据目录，一个数据目录也只能属于一个 HOME；没有自动迁移目录的命令。
- 每个文件的用途、谁来清理、怎么迁移，见[行为参考 · 数据目录里的文件](REFERENCE.md#数据目录里的文件)。

## 获取帮助

- 查看 [USAGE.md](USAGE.md) 了解日常用法
- 查看 [REFERENCE.md](REFERENCE.md) 了解每个命令的确切行为
- 查看 [README.md](../../README.md) 了解项目概况
- 提交 Issue：[GitHub Issues](https://github.com/xwteam/agyswap/issues)
