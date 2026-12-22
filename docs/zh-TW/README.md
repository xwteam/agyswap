<div align="center">

<h1>agyswap</h1>
<h3>agy（Antigravity CLI）多帳號切換</h3>
<p>為沒有桌面鑰匙圈的 Linux 上的 <code>agy</code> 切換 Google 帳號。把自己的幾個帳號存進本機的帳號池，可以手動切號，也可以讓背景服務在目前帳號額度快用完時自動換到剩餘最多的帳號。單檔 Python 程式，只用標準函式庫，自己不上網。</p>

<p>
  <img src="https://img.shields.io/badge/Python-3.11%2B-3776AB?style=flat-square&logo=python&logoColor=white" alt="Python 3.11+">
  <img src="https://img.shields.io/badge/platform-Linux-FCC624?style=flat-square&logo=linux&logoColor=black" alt="Linux">
  <img src="https://img.shields.io/badge/systemd-user_service-4E9A06?style=flat-square" alt="systemd">
  <img src="https://img.shields.io/badge/%E4%BE%9D%E8%B3%B4-%E5%83%85%E6%A8%99%E6%BA%96%E5%87%BD%E5%BC%8F%E5%BA%AB-blue?style=flat-square" alt="依賴：僅標準函式庫">
  <img src="https://img.shields.io/badge/License-MIT-green?style=flat-square" alt="授權條款">
  <img src="https://img.shields.io/badge/version-v0.5.3-success?style=flat-square" alt="版本">
</p>

<p>
  <a href="#-最近更新">最近更新</a> &bull;
  <a href="#-核心功能">核心功能</a> &bull;
  <a href="#-工作原理">工作原理</a> &bull;
  <a href="#-系統需求">系統需求</a> &bull;
  <a href="#-快速開始">快速開始</a> &bull;
  <a href="#-指令速查">指令速查</a> &bull;
  <a href="#-設定項">設定項</a> &bull;
  <a href="#-注意事項">注意事項</a> &bull;
  <a href="#-文件">文件</a>
</p>

<p>
  📖 文件語言：<a href="../zh-CN/README.md">简体中文</a> | 繁體中文 | <a href="../en/README.md">English</a> | <a href="../ja/README.md">日本語</a> | <a href="../ko/README.md">한국어</a>
</p>

</div>

---

> agyswap 程式本身的訊息是簡體中文。引用的訊息與中文參數保留簡體原文，並在括號內附上說明。

> [!NOTE]
> `agyswap` 是非官方工具，與 Google / Antigravity 沒有關聯。它只適合在自己的幾個帳號之間切換；頻繁換號有被 Google 風控的風險，後果自負。

> [!IMPORTANT]
> 帳號池和各種備份裡是**明文憑證**，可能含重新整理令牌：`accounts.json`、`accounts.json.before-*`、`replaced-*.json`、`login-*`、`kept-iso-*`、`switch-journal.json` 等。不要上傳、同步到雲端硬碟、放進程式碼儲存庫或傳給別人。

> [!TIP]
> 只適用於 `agy` 把登入存成檔案的環境：沒有桌面鑰匙圈的 Linux，例如經 SSH 登入的伺服器。`agyswap` 只讀寫那幾個登入檔案，登入不在檔案裡的環境用不了。

---

## 📝 最近更新

> 每個版本一行，完整內容見 [CHANGELOG.md](../../CHANGELOG.md)。日期為北京時間（UTC+8）。

| 日期 | 更新內容 |
|------|----------|
| 2026-12-22 | v0.5.3 - `agyswap backups` 的兩處細節修正：收回時，不再用正規表示式在轉來的提示裡搜尋過長的信箱（刻意寫得極長的內容會拖慢指令，這段期間指令仍佔著帳號池的鎖）；清理時先重讀留底，再決定如何在錯誤訊息裡顯示該留底的檔名。 |
| 2026-12-22 | v0.5.2 - **新增 `agyswap backups`：看、收回、清理留底。** 留底是刪號、重新登入、換號時視需要另存下來的登入（資料目錄裡的 `replaced-*`）。不帶參數時唯讀地列出每一份：什麼時候留的、哪個帳號、為什麼留、和帳號池裡現存的那份是什麼關係；`backups restore` 把留底裡的登入放進暫存目錄驗證，能用才收回帳號池；`backups rm` 按編號、檔名、`--older 天數` 或 `--all` 清理，預設先列出來確認。 |
| 2026-12-21 | v0.5.1 - **背景自動換號會等介面裡這一輪跑完再換**：新設定項 `turn_wait`（預設 600 秒，`0` = 不等）。**開著的互動介面也跟著換號**：新增 `systemd/agy-server.service`、`serverfollow.py`、`shell/agy.bash` 三個零件。修正：systemd 啟動的 agy 認不出新版登入檔案，儲存庫裡的 `agyswap-auto.service` 和 `agy-server.service` 現在都帶 `SSH_CONNECTION`。 |
| 2026-12-20 | v0.5.0 - **切號是一次交易，只有一個提交點**：動登入檔案前先寫切換記錄，提交之前出任何事都嘗試撤回；撤回只動這次切換自己放進去的東西。新增 `agyswap recover`、HOME 與資料目錄互相綁定、連著被拒的候選帳號先冷卻、兩種輪替留底（覆蓋或切走前另存的一份，每個帳號各留最近一份）。帳號池格式升到 5，舊格式首次寫回前先完整備份。 |
| 2026-12-19 | v0.4.0 - 開發版本，沒有單獨發布，內容併入 0.5.0：切換核心重寫，`agyswap recover` 指令的第一版。 |
| 2026-12-19 | v0.3.0 - 切號改成有記錄、可恢復的交易；重新整理令牌相同才算同一次登入；每次呼叫 agy 前後都核對現場（agy 目前的登入檔案）；自動切換只憑真查到的額度數字做決定。 |
| 2026-12-19 | v0.2.0 - 認舊登入和新版登入兩種登入檔案；隔離查額度，不碰目前登入；背景服務 `agyswap-auto` 自動切換。 |

---

## 🌟 核心功能

> 日常用法見[使用手冊](USAGE.md)，每個指令確切會做什麼見[行為參考](REFERENCE.md)。

### 帳號池與隔離加號

- 帳號池是本機存各個帳號登入檔案的地方：每個帳號存一組令牌和已認領的附屬檔案（哪些檔案見[工作原理](#-工作原理)），預設在 `~/.local/share/agyswap/accounts.json`（資料目錄權限 `0700`，檔案權限 `0600`）。
- `agyswap add` 在獨立的暫存目錄裡執行 `agy login --no-browser`，不碰目前登入，不用先執行 `/logout`（登出可能把舊帳號的令牌作廢）。
- 新帳號要過兩道驗證才入池：`agy login --status` 認得出這個帳號且信箱一致，`agy usage --json` 查額度成功。驗證沒過（不管是認證被拒還是網路不通）都不入池。
- `agyswap save` 把 `agy` 目前登入的帳號存進池，存之前先查一次額度確認它能用；`agyswap add --from 目錄` 從一個已經登入過的 HOME 目錄匯入，同樣要過上面兩道驗證。

### 手動切號

- `agyswap use <目標>`：目標可以寫編號、完整信箱、能唯一符合的信箱片段，或 `next` / `下一个`（下一個）。
- 寫的是完整信箱時只按完整信箱找，池裡沒有就報錯，不會按片段猜成名稱相近的另一個帳號。
- 切走前先安置目前登入：驗證通過的，把核對過的令牌存進池。不在池裡又沒法驗證的、認不出或對不上的，以及之前用 `rm` 從池裡刪掉的那次登入，不收進池，另存為 `replaced-*.json`。
- 放入目標後先執行 `agy login --status`，認不出目標或信箱對不上就撤回；通過後再執行 `agy usage --json`，明確的認證失敗同樣撤回。

### 自動切換

- 背景服務 `agyswap-auto`（systemd 使用者服務）一輪一輪地查：即時查一次目前帳號額度，取 `scope` 範圍裡剩餘最少的那一項；每輪結束後等 `interval` 秒（預設 300）再開始下一輪。
- 剩餘高於閾值 `threshold`（預設 5%）不換。低於或等於閾值、且過了換號後的最短等待期 `min_dwell`（預設 600 秒），才看池裡其他帳號：候選帳號要比目前帳號剩得多，也要高於閾值，先試剩餘最多的。
- 目前帳號只憑這一輪真查到的結果決定要不要換：網路錯誤、逾時、數字不全都不換；明確登入失效按 0% 算。候選帳號用還沒過期的上次結果來挑，選中的必要時當場補查。動檔案前再查一次原帳號，目標放進去後嚴格驗收，不過就嘗試撤回。
- `agyswap pause [分鐘]` 暫停，`agyswap resume` 恢復；手動 `agyswap use` 不受暫停影響。

### 等這一輪跑完再換

- 登入檔案一被替換，agy 的共用背景服務（`agy server`，介面可以掛在它上面）就會取消介面裡正在跑的回合。回合指介面裡正在跑的那一輪，被取消時介面顯示 `Interrupted`。
- 0.5.1 起，常駐的自動切換在決定要換、還沒動手時先問一次 `agy server status`：有回合在跑就這一輪先不換，之後約每 5 秒再看一次，回合一停就重新走一遍完整流程再換。
- 最多等 `turn_wait` 秒（預設 600，`0` = 不等），等滿後照常換。目前帳號剩餘不高於 1%、目前帳號登入失效等情況不等。
- 手動 `agyswap use` 和 `agyswap auto --once` 不等。這個功能只是盡量不打斷，它自己出問題不會攔住換號。

### 開著的介面跟著換號

- `agy` 把登入讀進記憶體就不再看登入檔案，所以換號以後，已經開著的介面還在用舊帳號。
- 介面用 `agy --server` 掛在 agy 內建的共用背景服務上，登入在服務行程裡。換號後重新啟動這個服務，介面自己重新連線、接著原來的對話、改用新帳號。
- 儲存庫附帶三個零件來做這件事：`systemd/agy-server.service`、`serverfollow.py`（跟班）、`shell/agy.bash`，都不改 `agyswap.py`。細節見下文[開著的介面也跟著換號](#-開著的介面也跟著換號)。

### 切號是可撤回的交易

- 動第一個登入檔案之前先寫切換記錄 `switch-journal.json`，然後按「放入目標 → 驗證 → 記帳落盤 → 清除切換記錄」的順序做。
- 「記帳落盤」是唯一的提交點。提交之前出任何事（驗證沒過、出錯、被打斷）都不算數，程式嘗試撤回，也就是把這次放進去的東西改回切換前的樣子；提交之後出事，切換算數，只補收尾。
- 撤回只動這次切換自己放進去的東西，動每個檔案前核對它還是剛才看到的樣子。認出是別的程式後來寫的登入就不覆蓋；分不清歸誰的就停下、留記錄，交給人處理。有幾種時間視窗裡認不出外部改動，見[行為參考](REFERENCE.md#切號時保證的幾件事)的「能力邊界」。
- 卡住時用 `agyswap recover` 查看並人工了結：`--restore` 恢復到切換前（只在確認這次切換沒提交時才做，現在的登入先另存），`--discard` 維持現狀、只解除保護。

---

## 🏗 工作原理

在沒有桌面鑰匙圈的 Linux 上，`agy` 把登入資訊存成檔案。`agyswap` 只把下面四個檔案當作登入檔案來讀寫，文件裡把它們合稱「現場」，也就是 `agy` 目前的登入檔案：

- 令牌檔案（一次有效登入至少要有其中一個）：`~/.gemini/antigravity-cli/antigravity-oauth-token`（舊登入）、`~/.gemini/antigravity-cli/antigravity-oauth-token-unified`（新版登入）
- 附屬檔案（單獨存在不算登入）：`~/.gemini/antigravity-cli/antigravity-oauth-token-unified-session`、`~/.config/antigravity/credential-user-scope`

切號就是把選中帳號的那組檔案放回現場，並拿走多出來的舊檔案。加新帳號、查沒在用的帳號的額度，都在隔離的暫存目錄裡讓 `agy` 去做，不碰現場。`agyswap` 自己不上網，額度數字來自 `agy usage --json`。

```
┌──────────────────────────────────────────────────────────────────────────┐
│  終端機裡的指令                          背景服務 agyswap-auto           │
│  agyswap save / add / use / list         （systemd 使用者服務）          │
│        |                                 每輪查目前號額度，快用完就換號  │
│        v                                        v                        │
│  +------------------------------------------------------------------+    │
│  |                           agyswap.py                             |    │
│  |   寫切換記錄 -> 放入目標 -> 驗證 -> 記帳落盤（沒過就撤回）       |    │
│  +------------------------------------------------------------------+    │
│        ^                      ^                        |                 │
│        | 放回 / 拿走          | 存入 / 取出            | 加號、查別的號  │
│        v                      v                        v                 │
│  +------------------+   +------------------+   +--------------------+    │
│  | 現場             |   | 帳號池           |   | 隔離的暫存目錄     |    │
│  | agy 目前的       |   | accounts.json    |   | agy 在這裡登入、   |    │
│  | 登入檔案         |   | 每個帳號一組檔案 |   | 查額度，不碰現場   |    │
│  +------------------+   +------------------+   +--------------------+    │
│        ^ 讀登入（讀進記憶體就不再看登入檔案）                            │
│  +-----------------------------+        +---------------------------+    │
│  | 共用背景服務 agy-server     |  重啟  | 跟班 serverfollow.py      |    │
│  | （agy server run）          | <----- | 目前帳號變了就重啟服務    |    │
│  +-----------------------------+        +---------------------------+    │
│        ^ agy --server（shell/agy.bash 裡的 agy() 函式）                  │
│  開著的互動介面：服務重新啟動後自己重新連線，接著原來的對話，改用新帳號  │
└──────────────────────────────────────────────────────────────────────────┘
```

---

## 📋 系統需求

| 依賴 | 版本 | 說明 |
|------|------|------|
| 作業系統 | Linux | 沒有桌面鑰匙圈、`agy` 把登入存成檔案的環境，例如經 SSH 登入的伺服器 |
| Python | 3.11 及以上 | 只用標準函式庫，不用安裝第三方套件 |
| agy（Antigravity CLI） | — | 已安裝並登入過。核實過的版本和範圍見[行為參考](REFERENCE.md#測試與核實範圍) |
| systemd 使用者服務 | — | 跑背景自動切換和共用背景服務用；只手動切號可以不要 |
| bash | — | 只有「開著的介面跟著換號」那一套需要：`agy-server.service` 用 `/bin/bash -lc` 啟動；`shell/agy.bash` 讓終端機裡輸入的 `agy` 掛到共用背景服務上，裡面還用到 `flock` 和 `timeout` |
| pytest | — | 只有跑測試時需要 |

---

## ⚡ 快速開始

> 完整的安裝步驟見[安裝與部署](DEPLOY.md)，日常用法見[使用手冊](USAGE.md)。前置條件：`agy` 已經裝好，並且登入了一個帳號。

### 1. 安裝

```bash
git clone https://github.com/xwteam/agyswap.git ~/agyswap
mkdir -p ~/.local/bin
ln -s ~/agyswap/agyswap.py ~/.local/bin/agyswap
agyswap -V        # 顯示版本號，能顯示就是裝好了
```

儲存庫複製到 `~/agyswap` 是約定的位置，服務檔案按這個路徑寫。`~/.local/bin` 要在 `PATH` 裡。

### 2. 存入目前帳號，加第二個帳號，切號

```bash
agyswap save      # 把 agy 目前登入的帳號存進帳號池（先查一次額度確認它能用）
agyswap add       # 隔離登入第二個帳號，不影響目前帳號
agyswap list      # 列出帳號池和額度，* 表示 agy 目前正在用的那一份登入
agyswap use 2     # 切到 2 號；也可以寫完整信箱、信箱片段或 next
```

`agyswap add` 會給出一個 Google 登入網址：用瀏覽器開啟，登入要加入的帳號，把頁面顯示的授權碼（或整個回呼網址）貼回終端機並按 Enter，看到「已加入 邮箱」（已加入 <信箱>）或「已更新 邮箱」（已更新 <信箱>）就入池了。執行 `save` 和切號之前，先結束已經開著的 `agy` 工作階段：舊工作階段不會自動換號，還可能把舊帳號的登入檔案寫回來。

### 3. 裝上並啟動自動切換服務，看日誌

```bash
mkdir -p ~/.config/systemd/user
cp ~/agyswap/systemd/agyswap-auto.service ~/.config/systemd/user/
systemctl --user daemon-reload
systemctl --user enable --now agyswap-auto                 # 設為隨使用者服務啟動，並立刻啟動
TZ=Asia/Shanghai journalctl --user -u agyswap-auto -n 30   # 看日誌；時間戳記按北京時間（UTC+8）顯示，不改系統時區
```

服務檔案預設程式在 `~/agyswap/agyswap.py`、`agy` 在 `~/.local/bin/agy`。實際路徑不同的話，複製後先改 `ExecStart` 和 `AGYSWAP_AGY`，再執行 `daemon-reload`。停掉服務用 `systemctl --user stop agyswap-auto`。

---

## 🧭 指令速查

直接執行 `agyswap`（或直接帶 `--cached`、`-r`、`--refresh`、`--json`）等價於 `agyswap list`。

| 指令 | 別名 | 參數 | 作用 |
|---|---|---|---|
| `agyswap -V` | `--version` | 無 | 顯示版本號 |
| `agyswap list` | `ls` | 無 / `-r`（`--refresh`） / `--cached` / `--json` | 列出帳號池和額度 |
| `agyswap save` | 無 | 無 | 驗證目前登入可用後，存進帳號池 |
| `agyswap add` | `login` | 無 / `--from 目錄` | 隔離登入新帳號並入池，或從已有 HOME 目錄匯入 |
| `agyswap use <目標>` | `switch` | 編號 / 完整信箱 / 信箱片段 / `next` / `下一个`（下一個） | 切換到池裡的指定帳號 |
| `agyswap rm <目標>` | `remove` | `-y`（`--yes`） | 從池裡刪掉一個帳號；刪除本身不動 `agy` 目前登入 |
| `agyswap status` | 無 | 無 | 看目前登入、執行中的 `agy` 行程、自動切換狀態和備份 |
| `agyswap backups` | `backup` | 無 / `restore <目標>` / `rm <目標…>`、`rm --older 天數`、`rm --all`（可加 `-y`，這時不能寫編號） | 列出、收回、清理另存下來的登入（留底，`replaced-*`） |
| `agyswap recover` | 無 | 無 / `--restore` / `--discard` | 查看並了結一次未完成的切換 |
| `agyswap pause` | 無 | `[分鐘]`（1～43200） | 暫停自動切換；不寫分鐘則一直停到 `resume` |
| `agyswap resume` | 無 | 無 | 恢復自動切換 |
| `agyswap config` | 無 | `[項目 [值]]` | 查看全部設定、查看單個設定項或修改設定 |
| `agyswap auto` | 無 | `[--once]` | 執行自動切換迴圈（平時由背景服務執行）；`--once` 只查一輪 |

`save`、`add` 和實際換號的 `use` 都會驗證登入，不提供跳過驗證的參數。只想看、不查也不寫，用 `agyswap list --cached`；不帶值的 `config` 也只讀取設定，不帶參數的 `backups` 只列出留底、同樣唯讀。每個指令確切的行為和結束碼見[行為參考](REFERENCE.md#指令)。

---

## ⚙ 設定項

用 `agyswap config` 查看目前設定，用 `agyswap config threshold 10` 修改。改完下一輪自動切換即生效，不用重新啟動服務。數值設定項只接受整數，改過的項目存在資料目錄的 `config.json` 裡。設定檔讀不清、格式錯誤、有重複鍵，或已知設定項的值不合法時，自動切換跳過這一輪，不用預設值代跑。設定檔裡不認識的鍵會被忽略，所以改設定請用 `agyswap config`，不要手改檔案。

| 設定項 | 預設值 | 合法範圍 / 取值 | 含義 |
|---|---|---|---|
| `threshold` | `5` | `0`～`99`（整數） | 目前帳號剩餘額度 ≤ 這個百分比時，才考慮換號 |
| `interval` | `300` | `60`～`86400`（整數，秒） | 自動切換每輪結束後等多少秒再開始下一輪 |
| `others_ttl` | `900` | `0`～`604800`（整數，秒） | 別的帳號查成功後的常規重查間隔；額度到恢復時間可提前重查，切換前也可能再查 |
| `retry_failed` | `120` | `0`～`604800`（整數，秒） | 別的帳號查失敗後，隔多少秒再試 |
| `min_dwell` | `600` | `0`～`604800`（整數，秒） | 上次換號後，自動切換至少等多少秒才考慮再換 |
| `broken_retry` | `21600` | `60`～`604800`（整數，秒） | 登入失效的候選帳號重試間隔，也用作連續被拒後的冷卻時間 |
| `scope` | `gemini` | `gemini` 或 `all` | `gemini` 只看 Gemini 的 5 小時和週額度；`all` 同時看 Gemini 和第三方模型的 5 小時與週額度 |
| `turn_wait` | `600` | `0`～`3600`（整數，秒） | 背景自動換號時，介面裡有回合在跑就先等它跑完，最多等這麼久；`0` = 不等 |

---

## 🖥 開著的介面也跟著換號

`agy` 把登入讀進記憶體就不再看登入檔案，所以換號以後，已經開著的介面還在用舊帳號。辦法是讓介面掛在 agy 內建的共用背景服務（`agy server`）上，換號後重新啟動這個服務。三個零件各管一段，安裝步驟見[安裝與部署](DEPLOY.md)，跟班什麼時候動手、可調的環境變數見[行為參考](REFERENCE.md#開著的互動介面也跟著換號共用背景服務)：

| 零件 | 作用 |
|---|---|
| `systemd/agy-server.service` | 用 systemd 跑 `agy server run`。啟動前記下這一次啟動時的帳號，啟動後等它就緒。平時不常駐，開介面時才啟動。 |
| `serverfollow.py watch`（跟班，由 `systemd/agy-server-follow.service` 常駐執行） | 每 5 秒看一次：`agyswap list --cached --json` 認定的目前帳號和這一次啟動時記下的不一樣了，就重新啟動服務。沒有介面掛著滿 10 分鐘，把服務停掉。 |
| `shell/agy.bash` 裡的 `agy()` 函式（放進 `~/.bashrc`） | 終端機裡輸入 `agy`、`agy -c`、`agy --model X` 這類常見啟動方式時，先啟動服務，再用 `agy --server` 掛上去；服務啟動不了、幾秒內沒連上、或用了白名單以外的參數，照舊單獨執行。 |

換號時介面會怎樣：

- **介面空著的時候換號，是無感的。** 正常情況下換號後大約 20 秒服務重新啟動，介面自己重新連線，接著原來的對話，之後的請求扣的是新帳號的額度。服務有沒有重新啟動成功，看跟班的日誌。
- **介面裡正好有回合在跑。** 背景自動換號會先等回合跑完再換，最多等 `turn_wait` 秒。手動 `agyswap use`、等滿上限、或回合恰好在動手前最後那一下之後才開始時，這一輪仍會被打斷（介面顯示 `Interrupted`）；服務重新啟動後在介面裡發一句「繼續」即可，對話內容都在。
- **跟班重新啟動服務前也會等。** 有回合在跑就等它跑完，從看到新帳號起最多等 120 秒，時間到了還沒完就直接重新啟動。
- **只管用 `agy()` 函式掛上背景服務的介面。** 直接輸入 `command agy`、或者換號前就單獨開著的介面，繼續用舊帳號，要重開。暫時不掛背景服務用 `AGY_NO_SERVER=1 agy`。
- **`shell/agy.bash` 原樣使用時會給 agy 加 `--dangerously-skip-permissions`**，所有工具權限請求自動核准。[安裝與部署](DEPLOY.md)裡的安裝指令預設去掉它，想要全權限再照那裡的說明換一行。

---

## ⚠ 注意事項

1. **明文憑證。** `accounts.json`、`accounts.json.before-*`、`replaced-*.json`、`login-*`、`kept-iso-*`、`switch-journal.json`、`switch-journal.json.bad-*` 和隔離暫存目錄裡都可能有重新整理令牌。不要上傳、同步到雲端硬碟、放進程式碼儲存庫或傳給別人。
2. **使用範圍。** 只適合在自己的幾個帳號之間切換。頻繁換號有被 Google 風控的風險；預設自動切換每輪結束後等 5 分鐘再查，上次換號後至少 10 分鐘才考慮自動再換。
3. **舊工作階段不會自動換號。** 切換前開啟的 agy 可能繼續用舊帳號、寫回舊檔案。先用 `agyswap pause` 暫停自動切換，結束可能寫入登入檔案的舊工作階段，再切號或用 `agyswap resume` 恢復自動切換。
4. **普通 `list` 不是唯讀指令。** 它會查詢目前受管帳號的額度，可能重新整理登入檔案、更新帳號池或處理未完成的切換。只想看快取用 `agyswap list --cached`。
5. **由 systemd 啟動的 agy 要帶上 `SSH_CONNECTION`。** agy 只有在像 SSH 工作階段的環境裡（有 `SSH_CONNECTION` 之類的變數）才讀取新版登入檔案 `antigravity-oauth-token-unified`；沒有時，新版登入的帳號一律是「not signed in」，舊檔名的帳號不受影響。儲存庫裡的 `agyswap-auto.service`、`agy-server.service` 已經帶了；其他會呼叫 agy 的常駐服務也要加同樣一行。
6. **切換中斷後可能需要人工了結。** 正常收到並處理終止訊號時，程式會盡量撤回未提交的切換；強制終止、斷電或整機重新啟動後可能無法自動撤回。按提示執行 `agyswap recover` 查看情況，核實後再選 `--restore` 或 `--discard`。
7. **一套登入只交給一套 agyswap 管理。** 不要讓不同 HOME、不同資料目錄或不遵守同一把鎖的舊版同時管理它。
8. **只認 agy 直接印出的原文。** 登入成功、登入失效都只認 agy 1.6.1 直接印出的那幾句話。agy 升級後如果自動切換表現異常，先 `agyswap pause`，再執行 `agyswap status` 看它怎麼說。

認證環境限制、升級前要核對的事、備份怎麼清理等其餘條目見[行為參考](REFERENCE.md#注意)。

---

## 🗂 專案結構

```
agyswap/
├── agyswap.py                      # 主程式（單檔，只用標準函式庫）
├── serverfollow.py                 # 跟班：record / wait-ready / watch 三個子指令
├── systemd/
│   ├── agyswap-auto.service        #   背景自動切換（執行 agyswap.py auto）
│   ├── agy-server.service          #   共用背景服務（執行 agy server run）
│   └── agy-server-follow.service   #   跟班（執行 serverfollow.py watch）
├── shell/
│   └── agy.bash                    # agy() 函式，放進 ~/.bashrc
├── tests/                          # pytest 測試；fake_agy.py 是假 agy，fixtures/ 是歷史版本的 agyswap.py（測試素材）
├── tools/                          # 變異測試：mutate.py 是執行工具，mutations.py 是變異清單，另有範例清單、分片和快跑腳本（含對照表 mut_killmap.json）
├── docs/
│   ├── PLAN-0.5.md                 # 設計規格
│   └── zh-CN/ zh-TW/ en/ ja/ ko/   # 五種語言的文件（README / USAGE / REFERENCE / DEPLOY），以簡體中文為準
├── .github/workflows/ci.yml        # CI：在 Python 3.11、3.12、3.13 上跑測試
└── CHANGELOG.md / LICENSE / README.md
```

---

## 🧪 開發與測試

```bash
python3 -m pip install pytest
python3 -m pytest -q tests   # 在暫存目錄裡用假 agy 跑，不碰真實登入
```

- **`tests/fake_agy.py`** 是測試用的假 `agy`，只模擬 `agyswap` 會呼叫的幾個子指令。其中舊登入與新版登入檔案並存時的優先順序、部分錯誤輸出的確切文字是假設，未在真 `agy` 上逐一核實。
- **`tools/mutate.py`** 是變異測試執行工具：按清單逐處改壞目標檔案，驗證測試能否抓到。每條變異在獨立的暫存副本裡跑，跑完就刪。清單格式見 `tools/mutations_example.py`，`tools/mutations.py` 是 agyswap 自己的清單。
- **設計規格**在 [`docs/PLAN-0.5.md`](../PLAN-0.5.md)：切換記錄的格式、撤回的判定表、固有限制。改程式碼前先讀 `agyswap.py` 檔案頭列的六條規矩。

---

## 📚 文件

| 文件 | 內容 |
|------|------|
| [使用手冊](USAGE.md) | 平時怎麼用 |
| [行為參考](REFERENCE.md) | 每個指令、每種情況下確切會做什麼、不會做什麼 |
| [安裝與部署](DEPLOY.md) | 怎麼裝，背景服務怎麼安裝、啟動和停止 |
| [設計規格](../PLAN-0.5.md) | 內部設計：切換記錄的格式、撤回的判定表 |
| [更新日誌](../../CHANGELOG.md) | 版本歷史 |

---

## 📄 授權條款

本專案採用 [MIT 授權條款](../../LICENSE)：

- **允許**：個人學習、研究、自用、二次開發
- **要求**：保留版權與授權聲明

本專案與 Google / Antigravity 沒有關聯。使用者需自行承擔風險並遵守相關服務條款。

---

## ⚠ 免責聲明

1. **技術性質**：agyswap 是在本機切換 `agy` 登入檔案的工具。它只適合在自己的幾個帳號之間切換；頻繁換號有被 Google 風控的風險，由此產生的帳號風險和一切後果由使用者自行承擔。
2. **無擔保聲明**：本專案按「原樣」提供，不作任何明示或暗示的保證，包括但不限於適銷性、特定用途適用性。開發者不對因使用本專案導致的帳號受限、登入失效、資料遺失或其他任何損失承擔責任。
3. **資料與隱私**：agyswap 完全在本機執行，自己不上網，不收集、不上傳任何資料；登入和查額度都是呼叫本機的 `agy` 去做。憑證以明文存在本機的資料目錄裡，請妥善保管，切勿洩露。
4. **合規責任**：使用者應確保其使用行為符合所在地區的法律法規和相關服務條款。
5. **第三方服務**：本專案與 Google / Antigravity 無任何關聯或授權關係。`agy` 及其服務的可用性和行為由其提供方負責，與本專案無關。

---

<div align="center">
  <sub>單檔 Python 程式，只用標準函式庫 | 為 agy（Antigravity CLI）切換帳號</sub>
</div>
