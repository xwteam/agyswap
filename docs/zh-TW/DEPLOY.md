# agyswap 安裝與部署

📖 [简体中文](../zh-CN/DEPLOY.md) | [繁體中文](DEPLOY.md) | [English](../en/DEPLOY.md) | [日本語](../ja/DEPLOY.md) | [한국어](../ko/DEPLOY.md)

> agyswap 程式本身的訊息是簡體中文。引用的訊息與中文參數保留簡體原文，並在括號內附上說明。

這份文件說明怎麼裝 `agyswap`、怎麼啟動背景自動切換服務、怎麼讓開著的介面跟著換號，以及怎麼升級和解除安裝。裝好以後平時怎麼用，看[使用手冊](USAGE.md)；每個指令**確切**會做什麼，以[行為參考](REFERENCE.md)為準。

[前提](#前提) · [安裝 agyswap](#安裝-agyswap) · [建立帳號池](#建立帳號池) · [自動切換服務](#自動切換服務) · [介面跟著換號（可選）](#介面跟著換號可選) · [其他會呼叫 agy 的常駐服務](#其他會呼叫-agy-的常駐服務) · [升級](#升級) · [解除安裝](#解除安裝) · [資料放在哪](#資料放在哪)

> [!WARNING]
> 帳號池（`agyswap` 存各個帳號登入檔案的地方）和各種備份裡是**明文憑證**，可能有重新整理令牌。資料目錄（預設 `~/.local/share/agyswap/`）不要上傳、同步到雲端硬碟、放進程式碼儲存庫或傳給別人。
> `agyswap` 只適合在自己的幾個帳號之間切換，頻繁換號有被 Google 風控的風險。本專案與 Google / Antigravity 沒有關聯。

## 前提

| 依賴 | 要求 | 說明 |
|------|------|------|
| 作業系統 | Linux | 沒有桌面鑰匙圈、`agy` 把登入存成檔案的環境，例如經 SSH 登入的伺服器 |
| Python | 3.11 及以上 | 只用標準函式庫，不用安裝第三方套件。服務檔案裡按 `/usr/bin/python3` 寫 |
| agy（Antigravity CLI） | 已安裝並登入過 | 服務檔案裡按 `~/.local/bin/agy` 寫。核實過的版本和範圍見[行為參考](REFERENCE.md#測試與核實範圍) |
| git | — | 複製和升級儲存庫用 |
| systemd 使用者服務 | — | 跑背景自動切換和「介面跟著換號」那一套用；只手動切號可以不要。`agy-server.service` 裡讓重試間隔逐步拉長的 `RestartSteps`、`RestartMaxDelaySec` 要 systemd 254 及以上，更舊的版本會忽略這兩行，按固定 3 秒重試 |
| bash | — | 只有「介面跟著換號」那一套需要：`agy-server.service` 用 `/bin/bash -lc` 啟動，`shell/agy.bash` 裡還用到 `flock` 和 `timeout` |

動手前確認兩件事：

- **`agy` 已經裝好，並且登入了一個帳號。** 執行 `agy login --status`，直接印出 `Signed in as 信箱` 就是登入著。
- **`agy` 把登入存成了檔案。** `agyswap` 只把 `~/.gemini/antigravity-cli/` 和 `~/.config/antigravity/` 下的四個檔案當作登入檔案來讀寫（清單見[行為參考 · 原理](REFERENCE.md#原理)）。登入以後 `~/.gemini/antigravity-cli/` 裡有 `antigravity-oauth-token` 或 `antigravity-oauth-token-unified`，就是這種環境；登入不在檔案裡的環境用不了。

```bash
python3 --version                # 要 3.11 及以上
agy login --status               # 看到 Signed in as 信箱
ls ~/.gemini/antigravity-cli/    # 裡面有上面說的令牌檔案
```

> [!NOTE]
> `agyswap` 只支援預設的檔案認證和預設的設定位置。`HOME` 必須是非空的絕對路徑；環境裡設了換認證方式或換設定目錄的變數（例如 `AGY_ADC_AUTH`、`GEMINI_HOME`）時，它拒絕執行。完整清單見[行為參考 · 注意](REFERENCE.md#注意)裡「認證環境限制」和「設定路徑重新導向保護」兩條。

## 安裝 agyswap

```bash
git clone https://github.com/xwteam/agyswap.git ~/agyswap
mkdir -p ~/.local/bin
ln -s ~/agyswap/agyswap.py ~/.local/bin/agyswap
agyswap -V        # 顯示版本號，能顯示就是裝好了
```

- **儲存庫複製到 `~/agyswap` 是約定的位置**，三個服務檔案都按這個路徑寫。放到別處也行，後面裝服務時要改服務檔案裡的路徑。
- **`~/.local/bin` 要在 `PATH` 裡。** `agyswap -V` 提示找不到指令，就把 `export PATH="$HOME/.local/bin:$PATH"` 加進 `~/.bashrc`，新開一個終端機再試。
- **`agyswap` 怎麼找 `agy`**：先看環境變數 `AGYSWAP_AGY`，再找 `PATH` 裡的 `agy`，最後試 `~/.local/bin/agy`；都沒有就報「找不到 agy 程序」（找不到 agy 程式）。
- 不用裝別的東西：`agyswap.py` 是單檔程式，只用標準函式庫。

## 建立帳號池

```bash
agyswap save      # 把 agy 目前登入的帳號存進帳號池（會先查一次額度確認它能用）
agyswap add       # 隔離登入第二個帳號，不影響目前帳號
agyswap list      # 列出帳號池和額度，* 表示 agy 目前正在用的那一份登入
```

執行 `save` 之前，先結束已經開著的 `agy` 工作階段。`add` 會給出一個 Google 登入網址，在瀏覽器裡登入後把授權碼貼回終端機。自動切換要池裡至少有 2 個帳號才會工作。每一步會看到什麼、怎麼從別的 HOME 目錄匯入，見[使用手冊 · 第一次使用](USAGE.md#第一次使用)。

## 自動切換服務

背景服務 `agyswap-auto` 是一個 systemd 使用者服務，跑的是 `agyswap auto`：每隔一段時間查目前帳號額度，快用完時換到剩餘最多的帳號。只手動切號可以跳過這一節。讓它長期無人值守地跑之前，先讀[行為參考](REFERENCE.md#切號時保證的幾件事)裡的「能力邊界」和[注意](REFERENCE.md#注意)一節，尤其是：換號前就開著的舊工作階段可能把舊登入寫回來。

### 安裝並啟動

儲存庫不在 `~/agyswap`，或者 `agy` 不在 `~/.local/bin/agy` 的，先看下面的[路徑不一樣時改哪兩處](#路徑不一樣時改哪兩處)：複製以後先改服務檔案，再執行後兩行。

```bash
mkdir -p ~/.config/systemd/user
cp ~/agyswap/systemd/agyswap-auto.service ~/.config/systemd/user/
systemctl --user daemon-reload
systemctl --user enable --now agyswap-auto      # 設為隨使用者服務啟動，並立刻啟動
```

閾值、間隔等設定用 `agyswap config` 改，下一輪生效，不用重新啟動服務。有哪些設定項見[行為參考 · 設定項](REFERENCE.md#設定項)。

### 路徑不一樣時改哪兩處

服務檔案預設程式在 `~/agyswap/agyswap.py`、`agy` 在 `~/.local/bin/agy`。實際路徑不同的話，複製後先改 `~/.config/systemd/user/agyswap-auto.service` 裡的這兩行，再執行 `daemon-reload`：

```ini
# agy 在哪
Environment=AGYSWAP_AGY=%h/.local/bin/agy
# 用哪個 Python、程式在哪
ExecStart=/usr/bin/python3 %h/agyswap/agyswap.py auto
```

`%h` 是 systemd 的寫法，代表你的 HOME 目錄。

### 看日誌、停止

```bash
TZ=Asia/Shanghai journalctl --user -u agyswap-auto -n 30   # 最近 30 行；時間戳記按北京時間（UTC+8）顯示，不改系統時區
agyswap status                                             # 其中一行以「自动切换服务：在运行」（自動切換服務：在執行）開頭
systemctl --user stop agyswap-auto                         # 停掉
systemctl --user disable --now agyswap-auto                # 停掉，並且以後不再隨使用者服務啟動
```

- **日誌內文裡的時間是北京時間（UTC+8）**，例如 `[12-22 11:11:38 北京时间] you@example.com 剩 62%，够用`（[12-22 11:11:38 北京時間] you@example.com 剩 62%，夠用）。`journalctl` 自己加在行首的時間戳記取決於查看時的時區，所以指令前面加了 `TZ=Asia/Shanghai`。
- 啟動時會寫一行 `agyswap <版本号> auto 启动`（agyswap <版本號> auto 啟動）。之後狀態沒變化時約每小時再報一次，不是每輪都寫。每一輪的日誌怎麼讀，見[使用手冊 · 看日誌](USAGE.md#看日誌)。
- 只是想讓它暫時別換號，用 `agyswap pause` 和 `agyswap resume`，不用停服務。
- **同一資料目錄只能跑一個 `agyswap auto`。** 服務在跑的時候再手動執行 `agyswap auto`（包括 `--once`），會報「已经有一个 agyswap auto 在跑了」（已經有一個 agyswap auto 在跑了）。

### 沒人登入時也要常駐

systemd 使用者服務預設跟著登入工作階段走：這個使用者的最後一個工作階段結束後，使用者服務會被停掉；機器重新啟動後，也要等這個使用者登入才會啟動。伺服器上要讓 `agyswap-auto` 在沒人登入時照常跑，給這個使用者打開 linger：

```bash
loginctl enable-linger "$USER"          # 提示沒有權限就在前面加 sudo
loginctl show-user "$USER" -p Linger    # 顯示 Linger=yes 就是開了
```

### 服務檔案裡的 SSH_CONNECTION

`agyswap-auto.service` 裡有這樣一行（`agy-server.service` 裡也有），不要刪：

```ini
Environment="SSH_CONNECTION=127.0.0.1 0 127.0.0.1 22"
```

`agy` 只有在像 SSH 工作階段的環境裡（`SSH_CONNECTION`、`SSH_CLIENT`、`SSH_TTY` 任一非空，或者設了 `AGY_CLI_FORCE_FILE_TOKEN_STORAGE=1`）才讀新版登入檔案 `antigravity-oauth-token-unified`。systemd 啟動的服務沒有這些變數，新版登入的帳號在服務裡會被當成沒登入（「not signed in」），自動切換就換不到它；舊檔名的帳號不受影響。這一行給服務補上同樣的環境，服務裡的 `agy` 和終端機裡經 SSH 進來的 `agy` 才看到同一份登入。不要換成 `AGY_CLI_FORCE_FILE_TOKEN_STORAGE`：這個變數非空時 `agyswap` 拒絕執行。

## 介面跟著換號（可選）

`agy` 把登入讀進記憶體就不再看登入檔案，所以換號以後，已經開著的介面還在用舊帳號。儲存庫附帶三個零件解決這件事：讓介面掛在 agy 內建的共用背景服務（`agy server`）上，換號後重新啟動這個服務，介面自己重新連線、接著原來的對話、改用新帳號。用不著的話整節跳過，不影響切號和自動切換。

| 零件 | 是什麼 |
|------|--------|
| `systemd/agy-server.service` | 共用背景服務：用 systemd 跑 `agy server run`。平時不常駐，開介面時才啟動，所以不用 `enable` |
| `systemd/agy-server-follow.service` | 跟班：常駐執行 `serverfollow.py watch`，發現換號了就重新啟動上面的服務；沒有介面掛著滿 10 分鐘，把它停掉 |
| `shell/agy.bash` | `agy()` 函式，放進 `~/.bashrc`：終端機裡用常見方式啟動 `agy`（`agy`、`agy -c`、`agy --model X` 這類）時先啟動服務，再用 `agy --server` 掛上去；掛不上，或者用了白名單以外的參數（`-p`、`--add-dir`、`--sandbox`…），就照舊單獨執行 |

### 安裝

> [!WARNING]
> **`shell/agy.bash` 裡的函式原樣使用時會給 `agy` 加 `--dangerously-skip-permissions`：所有工具權限請求自動核准。** 下面的安裝指令預設把這個參數去掉；確實想要全權限，再照後面說的換一行。

```bash
mkdir -p ~/.config/systemd/user
cp ~/agyswap/systemd/agy-server.service ~/agyswap/systemd/agy-server-follow.service ~/.config/systemd/user/
systemctl --user daemon-reload
systemctl --user enable --now agy-server-follow.service
sed '/^ *command agy/s/ --dangerously-skip-permissions//' ~/agyswap/shell/agy.bash >> ~/.bashrc   # 把函式放進 ~/.bashrc（去掉全權限參數），新開的終端機生效
```

最後一行的 `sed` 只去掉兩處 `command agy …` 裡的全權限參數，別的不動（函式開頭的註解仍寫著「默认全权限」（預設全權限），以實際指令為準）。確實想要全權限（所有工具權限請求自動核准）的話，把最後一行換成下面這一行：

```bash
cat ~/agyswap/shell/agy.bash >> ~/.bashrc
```

- `~/.bashrc` 裡原來已經有 `agy()` 函式的，把它換成這一份，不要留兩個。
- 儲存庫或 `agy` 不在預設位置時，複製完服務檔案先別往下執行，照實際路徑改好這幾處再繼續：`agy-server.service` 的 `ExecStartPre`、`ExecStartPost` 和 `agy-server-follow.service` 的 `ExecStart` 按 `~/agyswap/serverfollow.py` 寫；`agy-server.service` 的 `ExecStart`、`ExecStop` 按 `~/.local/bin/agy` 寫。跟班自己呼叫 `agy` 預設也用 `~/.local/bin/agy`，要換就在這兩個服務檔案裡都加一行 `Environment=AGY_FOLLOW_AGY=實際路徑`。

### 驗證

```bash
systemctl --user status agy-server agy-server-follow
TZ=Asia/Shanghai journalctl --user -u agy-server-follow -n 20
```

- 跟班（`agy-server-follow`）應該是 `active (running)`。剛裝好時，日誌裡有一行形如 `[12-22 11:11:38 北京时间] 跟班启动：每 5 秒看一次，…`（[12-22 11:11:38 北京時間] 跟班啟動：每 5 秒看一次，…）；日誌內文裡的時間同樣是北京時間（UTC+8）。
- `agy-server` 沒開介面時是 `inactive`，這是正常的。新開一個終端機輸入 `agy`，再看它就是 `active (running)` 了。
- 有介面掛著的時候換號，跟班日誌裡會依序出現「账号换了…」（帳號換了…）和「后台服务已重启，开着的界面会自动重连并改用 …」（背景服務已重新啟動，開著的介面會自動重新連線並改用 …）。介面空著時，正常情況下從換號到服務重新啟動大約 20 秒。

### 暫時不掛、整個關掉

```bash
AGY_NO_SERVER=1 agy     # 這一次不掛共用背景服務，單獨執行（裝的時候保留了全權限參數的話照加）
command agy             # 繞過 agy() 函式直接執行 agy 本體：不掛，也不帶函式裡加的任何參數
systemctl --user disable --now agy-server-follow agy-server   # 整個關掉；再把 ~/.bashrc 裡那段函式刪掉（新開的終端機生效）
```

- **不要手動跑 `agy server start` / `stop` / `restart`。** 服務歸 systemd 管，手動啟動的那個跟班看不見。要重新啟動請用 `systemctl --user restart agy-server`；你自己用 `systemctl --user stop agy-server` 停掉的，跟班不會把它啟動起來。
- 只有用 `agy()` 函式掛上背景服務的介面才跟著換號。日常怎麼用、換號時介面裡會看到什麼，見[使用手冊](USAGE.md#開著的介面跟著換號)；跟班什麼時候動手，見[行為參考](REFERENCE.md#開著的互動介面也跟著換號共用背景服務)。

### 環境變數

跟班的設定都在環境變數裡，寫在服務檔案的 `Environment=` 裡。下表前七項是秒數：沒設、不是數字、比下限小（沒註明下限的是 0），都用預設值。最後兩項是路徑。

| 環境變數 | 預設值 | 含義 |
|----------|--------|------|
| `AGY_FOLLOW_POLL` | `5` | 多久看一次（下限 1） |
| `AGY_FOLLOW_SETTLE` | `10` | 新帳號要連續看到這麼久才動 |
| `AGY_FOLLOW_MAX_WAIT` | `120` | 從看到新帳號起，最多等正在跑的回合（介面裡正在執行的那一輪）多久 |
| `AGY_FOLLOW_IDLE_STOP` | `600` | 沒有介面掛著多久就把服務停掉；`0` = 不自動停 |
| `AGY_FOLLOW_MIN_GAP` | `30` | 兩次重新啟動至少隔多久；連續不順會翻倍，最多 32 倍（預設值下是 16 分鐘） |
| `AGY_FOLLOW_READY_WAIT` | `20` | 啟動後最多等服務就緒多久（下限 1） |
| `AGY_FOLLOW_RECORD_WAIT` | `20` | 啟動前碰上換號沒做完，最多等它多久；時間到了這次就不啟動 |
| `AGY_FOLLOW_AGY` | `~/.local/bin/agy` | 跟班呼叫哪個 `agy`（用來問 `agy server status`） |
| `AGY_FOLLOW_AGYSWAP` | 和 `serverfollow.py` 放在一起的 `agyswap.py` | 跟班呼叫哪個 `agyswap`；要換入口，設成一個可執行檔的路徑 |

前五項是 `serverfollow.py watch` 用的，寫在 `agy-server-follow.service`；`AGY_FOLLOW_READY_WAIT`、`AGY_FOLLOW_RECORD_WAIT` 是服務啟動前後那兩步用的，寫在 `agy-server.service`；`AGY_FOLLOW_AGY`、`AGY_FOLLOW_AGYSWAP` 兩個檔案都要寫。改完執行 `systemctl --user daemon-reload`，再 `systemctl --user restart agy-server-follow`；寫在 `agy-server.service` 裡的，等它下次啟動時生效。

## 其他會呼叫 agy 的常駐服務

你自己其他會呼叫 `agy` 的常駐服務，也要加[同樣一行](#服務檔案裡的-ssh_connection)，否則換到新版登入的帳號以後它們會無法使用。用 systemd 的 drop-in（放在 `服務名.service.d/` 目錄裡的補充設定）加，不用改原來的服務檔案：

```bash
mkdir -p ~/.config/systemd/user/你的服務名.service.d
cat > ~/.config/systemd/user/你的服務名.service.d/ssh-connection.conf <<'EOF'
[Service]
Environment="SSH_CONNECTION=127.0.0.1 0 127.0.0.1 22"
EOF
systemctl --user daemon-reload
systemctl --user restart 你的服務名.service
```

- 也可以執行 `systemctl --user edit 你的服務名.service`，在開啟的編輯器裡寫上面 `[Service]` 那兩行。系統層級的服務（不帶 `--user` 的）同理，drop-in 目錄是 `/etc/systemd/system/你的服務名.service.d/`。
- 統一用 `SSH_CONNECTION`。`AGY_CLI_FORCE_FILE_TOKEN_STORAGE=1` 對 `agy` 也有同樣的效果，但這個變數非空時 `agyswap` 拒絕執行。

## 升級

升級前先做完下面四件事，再動儲存庫：

1. **讀[更新日誌](../../CHANGELOG.md)裡新版本的說明，和[行為參考 · 注意](REFERENCE.md#注意)裡的升級條目**：「從上一版 0.5 升級也要核對兩份登入」「從 0.3 / 0.4 升級」「一套登入只交給一套 agyswap 管理」（新舊版本不要混著跑）。
2. **停掉正在跑的自動切換**（裝了才需要），並結束可能寫登入檔案的舊 `agy` 工作階段：`systemctl --user stop agyswap-auto`。
3. **用現在裝著的舊版本執行 `agyswap status`，看它的輸出**：提示有沒做完的切換，就先用舊版本自己的辦法了結（有 `recover` 指令的版本用 `agyswap recover`）。只看結束碼不夠，有沒做完的切換時結束碼也可能是 0。查不清就先不要升級。
4. **備份資料目錄**（預設 `~/.local/share/agyswap/`）。備份裡是明文憑證，同樣要當憑證保管。

然後更新儲存庫：

```bash
git -C ~/agyswap pull
agyswap -V        # 確認版本
```

- **`git pull` 只更新儲存庫裡的檔案。** `~/.config/systemd/user/` 下的服務檔案和 `~/.bashrc` 裡的 `agy()` 函式是當初複製過去的，不會跟著變。更新日誌提到它們有改動時，把改動合併進你裝的那一份。服務檔案：你裝的那一份從沒改動過才可以直接重新複製，改過的（路徑、`Environment=` 或其他地方）要對照著合併，別把自己的設定覆蓋掉，改完執行 `systemctl --user daemon-reload`。`agy()` 函式：先把 `~/.bashrc` 裡舊的那段刪掉，再用當初安裝時的同一種方式放進去（預設的安裝方式是去掉全權限參數的那一行 `sed`），以免權限設定跟著變。例如 0.5.1 起儲存庫裡的服務檔案才帶 `SSH_CONNECTION` 那一行，從更早的版本升上來要更新 `agyswap-auto.service`。沒裝過服務的不用裝。
- **最後只把原來在跑的服務啟動回來**：升級前在跑自動切換的，執行 `systemctl --user start agyswap-auto`；裝了「介面跟著換號」的，再執行 `systemctl --user try-restart agy-server-follow`（它原來沒在跑就不會被啟動）。
- **帳號池需要移轉的話**（格式版本變了，或是池裡有新版需要移到其他位置的內容），新版第一次寫回前會先把舊池備份成資料目錄裡的 `accounts.json.before-<版本>-*`，確認升級無誤後再手動刪。不能指望一定會有這份自動備份，所以第 4 步的備份不能省。
- `agy` 自己升級以後如果自動切換表現異常，先 `agyswap pause`，再執行 `agyswap status` 看它怎麼說。

## 解除安裝

先停服務，再核對，再刪東西。一步一步來，不要整段複製執行。

```bash
# 1. 停止並停用服務（只寫裝過的；沒裝「介面跟著換號」的，這一行只寫 agyswap-auto）
systemctl --user disable --now agyswap-auto agy-server-follow agy-server

# 2. 服務停了以後看一眼狀態
agyswap status
```

看第 2 步的輸出，確認兩件事再往下做：沒有沒做完的切換（有就先用 `agyswap recover` 了結）；現在登入的就是你想留下的那個帳號（不是就先 `agyswap use N` 切過去）。先停服務再看，免得看完以後自動切換又換了帳號。

```bash
# 3. 刪服務檔案：只刪當初從本儲存庫複製過去的那幾份。沒裝過的不要刪；同名但是你自己寫的也不要刪
rm -f ~/.config/systemd/user/agyswap-auto.service          # 裝過自動切換服務的
rm -f ~/.config/systemd/user/agy-server.service \
      ~/.config/systemd/user/agy-server-follow.service     # 裝過「介面跟著換號」的
systemctl --user daemon-reload

# 4. 用編輯器把 ~/.bashrc 裡那段函式刪掉（從「# agy 启动函数」（# agy 啟動函式）那行註解到 agy() 函式結尾）

# 5. 刪符號連結（先執行 ls -l ~/.local/bin/agyswap 看一眼，確認它還是指向儲存庫裡 agyswap.py 的那個符號連結）
rm ~/.local/bin/agyswap
```

第 1、3、4、5 步本身不會登出 `agy`，也不會刪除登入檔案和資料目錄。第 2 步之後你自己執行的 `agyswap recover`、`agyswap use` 會依照各自的規則改動登入檔案。

**儲存庫目錄、資料目錄這類目錄，要不要整個刪掉由你自己決定；`agyswap` 沒有替你刪除這些目錄的指令，這裡也不提供現成的刪除指令。動手之前逐項確認，有一項拿不準就先留著：**

- **要刪的目錄是 `agyswap` 專用的，裡面沒有別的要留的東西。** 預設配置下，儲存庫目錄是 `~/agyswap`，資料目錄是 `~/.local/share/agyswap/`，兩者都只放 `agyswap` 的東西；如果用過 `AGYSWAP_DIR` 或 `XDG_DATA_HOME`，資料目錄可能和其他程式共用，或是就在儲存庫目錄裡面。
- **資料目錄和兩個登入目錄的真實位置，都不是要刪的那個目錄，也不在它裡面。** `readlink -e ~/.agyswap.data`、`readlink -e ~/.agyswap.auth`、`readlink -e ~/.agyswap.config` 各執行一次，對照輸出的路徑；哪一條指令回報錯誤或沒有輸出，就當作沒確認。
- **通往登入檔案和資料目錄的路徑不經過要刪的目錄。** 如果 `~/.gemini/antigravity-cli`、`~/.config/antigravity` 或資料目錄要經過符號連結才到真實位置，中間的連結也不能在要刪的目錄裡。
- **資料目錄裡是明文憑證。** 留著，以後重裝可以接著用，但要一直當憑證保管；刪掉，池裡其他帳號的登入和所有備份就都沒了，以後要用得重新登入。

下面這些是 `agyswap` 留在別處的東西，移除服務、函式和指令入口（第 1、3、4、5 步）不會動到它們：

- **`agyswap` 在資料目錄以外建的管理檔案**，都是符號連結或鎖檔案，不是登入檔案：
  - HOME 下：`~/.agyswap.data`（指向資料目錄）、`~/.agyswap.auth` 和 `~/.agyswap.config`（指向 `~/.gemini/antigravity-cli`、`~/.config/antigravity` 的真實目錄）、`~/.agyswap.lock`（鎖檔案）；
  - 認證目錄和設定目錄裡：`~/.gemini/antigravity-cli/.agyswap.owner`、`~/.config/antigravity/.agyswap.owner`（指向 `~/.agyswap.lock`）；
  - 資料目錄裡還有一個 `.agyswap.home`（指回 HOME），隨資料目錄一起處理。

  確定以後不再用 `agyswap` 才刪它們；還要接著用就別動，[行為參考](REFERENCE.md#資料目錄裡的檔案)寫明了不要為了讓錯誤訊息消失而刪除這些標記。程式異常結束過的話，認證目錄和設定目錄裡還可能留下 `.agyswap-tmp-*` 暫存檔案，當明文憑證對待。
- **`agy` 的登入。** 移除服務、函式和指令入口本身不會登出 `agy`，也不會刪除登入檔案；如果登入檔案和通往這些檔案的路徑都沒有被你刪掉，`agy` 就會繼續使用解除安裝那一刻登入的帳號。

## 資料放在哪

預設資料目錄是 `~/.local/share/agyswap/`（目錄權限 `0700`），帳號池、切換記錄（切號時動登入檔案之前寫下的記錄）、暫停標記、設定和各種備份都在裡面。設了 `AGYSWAP_DIR` 就用它；沒設 `AGYSWAP_DIR` 但設了 `XDG_DATA_HOME`，就用它下面的 `agyswap/`。

- 指令列和背景服務必須用同一個資料目錄，對不上會被拒絕。用了自訂目錄的話，裝了的每個服務檔案裡也要加同樣的 `Environment=`（例如 `Environment=AGYSWAP_DIR=你的目錄`）。
- 同一個 HOME 只能用一個資料目錄，一個資料目錄也只能屬於一個 HOME；沒有自動遷移目錄的指令。
- 每個檔案的用途、誰來清理、怎麼遷移，見[行為參考 · 資料目錄裡的檔案](REFERENCE.md#資料目錄裡的檔案)。

## 取得協助

- 查看 [USAGE.md](USAGE.md) 了解日常用法
- 查看 [REFERENCE.md](REFERENCE.md) 了解每個指令的確切行為
- 查看 [README.md](../../README.md) 了解專案概況
- 提交 Issue：[GitHub Issues](https://github.com/xwteam/agyswap/issues)
