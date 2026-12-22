# agyswap Usage Guide

📖 [简体中文](../zh-CN/USAGE.md) | [繁體中文](../zh-TW/USAGE.md) | [English](USAGE.md) | [日本語](../ja/USAGE.md) | [한국어](../ko/USAGE.md)

> agyswap's own messages are in Simplified Chinese. Quoted messages and Chinese arguments are kept verbatim, with a translation in parentheses.

This guide is organized around "I want to do X": how to do it, what you will see, and common pitfalls. For **exactly** what each command does in each situation, the [Behavior Reference](REFERENCE.md) is authoritative; for how to install and start the background service, see [Installation and Deployment](DEPLOY.md).

[Basic Concepts](#basic-concepts) · [First-Time Setup](#first-time-setup) · [Viewing Accounts and Quotas](#viewing-accounts-and-quotas) · [Switching Accounts Manually](#switching-accounts-manually) · [Removing an Account](#removing-an-account) · [Auto-Switch](#auto-switch) · [Waiting for a Running Turn in the UI](#waiting-for-a-running-turn-in-the-ui) · [Keeping Open Sessions Following Account Switches](#keeping-open-sessions-following-account-switches) · [Checking Status](#checking-status) · [What to Do When a Switch Gets Stuck](#what-to-do-when-a-switch-gets-stuck) · [FAQ](#faq)

## Basic Concepts

- **Account pool**: where `agyswap` stores each account, by default `~/.local/share/agyswap/accounts.json`. Each account stores a set of login files, along with the last queried quota and check results. The directory containing it is called the data directory, and various backups are stored there as well.
- **Live login / live files**: the set of login files that `agy` is currently using, located in `~/.gemini/antigravity-cli/` and `~/.config/antigravity/`. Switching accounts consists of placing the selected set of files from the pool back into the live files and removing any extra old files.
- **The same email does not mean the same login**: signing in to the same account again may yield a new refresh token. `agyswap` uses the refresh token to determine whether two logins are "the same login", rather than checking only the email; when the live files and the pool have the same email but are not the same login, whichever copy is about to be replaced is first saved separately as `replaced-*.json`.
- **Auxiliary files**: the two login files other than the tokens (`antigravity-oauth-token-unified-session` and `credential-user-scope`). Their presence alone does not count as a login, and they cannot by themselves identify which account they belong to, so routine auto-sync collects only verified tokens and does not collect auxiliary files. For the full paths and handling rules of all four login files, see [Behavior Reference · How It Works](REFERENCE.md#how-it-works).
- **Switch journal**: a record written before modifying the first login file during a switch (`switch-journal.json`). If a switch is interrupted partway through, the next run follows it to finalize: if the switch does not count yet, it tries to roll back (restoring the live files to their pre-switch state); if it cannot roll back, it leaves it for manual resolution.

> [!WARNING]
> The account pool and various backups contain **plaintext credentials**: `accounts.json`, `replaced-*.json`, `login-*`, `kept-iso-*`, `switch-journal.json`, and similar files may all contain refresh tokens. Do not upload them, sync them to cloud storage, put them in a code repository, or send them to others.
> `agyswap` is intended only for switching among a few of your own accounts; frequent account switching carries a risk of triggering Google's risk controls. This project is not affiliated with Google / Antigravity.

## First-Time Setup

Prerequisites: `agy` is already installed and signed in to an account, and `agyswap` is installed following [Installation and Deployment](DEPLOY.md). Running `agyswap` at this point shows "账号池还是空的。" ("The account pool is still empty.") and a prompt telling you to run `agyswap save`.

### Saving the Currently Signed-In Account to the Pool

```sh
agyswap save
```

It checks quota once first and saves the login to the pool only after confirming that the current login works and is still the same login after the check. On success, you will see `已加入 #1 you@example.com` ("added #1 you@example.com").

- If verification is rejected or the network is unreachable, it is not saved. Try again once the network recovers.
- Running `save` means you are explicitly claiming this entire set of live files, including auxiliary files. Stop old `agy` sessions beforehand so an old session does not write login files back during the few seconds it takes to check quota.
- If it warns that this login has no refresh token, it may expire in about an hour; it is recommended to sign in to this account again with `agyswap add`.

### Adding a Second Account with an Isolated Login

Adding an account runs in an isolated temp directory; neither signing in nor verification touches the current login, and you do not need to run `/logout` inside `agy` (logging out may invalidate the old account's token). At the start of the command, it first handles any unfinished switch from before; only that step may modify the current login.

1. Run `agyswap add` in a terminal (this also works inside `tmux`); a Google sign-in URL will appear on screen.
2. Open the URL in a browser and sign in to the Google account you want to add.
3. Once the page displays the authorization code, paste the authorization code (or the entire callback URL) back into the terminal and press Enter.
4. When you see "已加入 邮箱" ("added <email>") or "已更新 邮箱" ("updated <email>"), the account is in the pool, and it will then tell you its number in the pool.

```text
已加入 second@example.com
它在池里是 #2。
agy 现在登录的是 you@example.com；要换过去运行 `agyswap use 2`。
```

> Translation:  
> added second@example.com  
> It is #2 in the pool.  
> agy is currently signed in as you@example.com; run `agyswap use 2` to switch to it.

- Adding an account does not switch accounts. To use the new account, run `agyswap use N`.
- The new login must pass two verification checks before entering the pool: `agy login --status` recognizes this account with a matching email, and `agy usage --json` succeeds in querying quota. If either fails, it is not added to the pool; there is no flag to skip verification.
- If login files have already been written but verification or adding to the pool fails, the temp directory `login-*` is kept, and the error message usually gives the path. Once the network recovers, retry with `agyswap add --from <that-dir>` without signing in again.
- If this email is already in the pool and this is a new login, `add` replaces the old entry with the new login, first saving the previous copy from the pool separately as `replaced-*.json`. This is also how you sign in again to an account whose login expired or was revoked.
- For the exact behavior of each step, see [Behavior Reference · Adding an Account](REFERENCE.md#adding-an-account).

### Importing from Another HOME Directory

If an account is already signed in elsewhere (such as a `login-*` directory left from the previous step), you can import it directly without signing in:

```sh
agyswap add --from /path/to/other-home    # Pass the HOME directory itself, not the .gemini directory inside it
```

- Importing does not modify the login files in the source directory. It likewise must pass those same two verification checks on a copy before entering the pool.
- If the source is another HOME that is still in use, stop programs from writing login files there first.
- The same login can also have two different sets of files. When the imported set differs from the set in the pool, the previous copy in the pool is saved separately first, and the command prints the backup path.

## Viewing Accounts and Quotas

All of these use the same `list` command; the difference is whether it queries or writes:

| Usage | What It Does |
|---|---|
| `agyswap` (same as `agyswap list`) | First cleans up expired temp files and processes any unfinished switch journal; if the current login is managed by the pool, runs a live quota check for the current account and records it, and shows the last saved results for other accounts |
| `agyswap list -r` (`--refresh`) | On top of the default behavior, places each other account with a valid record in the pool into a temp directory one by one to re-check it. Checks for other accounts run in a temp directory and do not switch accounts; the program's help gives a reference of about 6 seconds per account |
| `agyswap list --cached` | Shows only the last saved results, strictly read-only: does not invoke `agy`, does not acquire the pool lock, does not write to the account pool, and does not process any switch journal (only warns if one exists) |
| `agyswap list --json` | Outputs JSON for scripts, without login files. Can be combined with the default mode, `-r`, or `--cached`; when both `--cached` and `-r` are passed, only cached data is read. For the list of fields, see [Behavior Reference · Commands](REFERENCE.md#commands) |

Each row of the table is one account: index, email, four remaining quota items (Gemini's 5-hour and weekly quotas, and third-party models' 5-hour and weekly quotas, with the column headers for the latter two written as `Claude/GPT 5h` and `Claude/GPT 周` ("Claude/GPT weekly")), and the quota update time. A few markers:

- `*`: the login that `agy` is currently using.
- Percentages are **remaining** quota; the trailing "…后满" ("full in …") shows how long until full recovery.
- `≈100%`: this quota was checked before its reset time, and the reset time has now passed. This is an estimate that has not been re-checked yet; the actual queried figure is shown only after a successful re-check (use `agyswap` for the current account, or `agyswap list -r` for other accounts).
- "（登录失效）" ("(login expired or revoked)") after an email: the last check determined that this account's login expired or was revoked, so auto-switch will not select it; if a re-check still shows this, sign in to it again with `agyswap add`. "（记录有问题）" ("(record has a problem)"): this record in the pool is unrecognized or mixed with another login; likewise run `add` again.

> [!IMPORTANT]
> **Regular `list` is not a read-only command.** It checks the current account's quota and may cause `agy` to refresh login files; it may also update the account pool or handle an unfinished switch. To only view without changing anything, use `agyswap list --cached`.

## Switching Accounts Manually

```sh
agyswap use 2                     # By index
agyswap use second@example.com    # By full email
agyswap use second                # By an email fragment; must match uniquely
agyswap use next                  # Next account in index order, wrapping back to #1 after the last; or "下一个" ("next one")
```

- When you specify a full email (of the form `name@domain.tld`), it matches only by exact full email and reports an error if it is not in the pool, never falling back to a fragment match that guesses another similarly named account.
- If a fragment matches multiple accounts, it reports an error and lists them. Be more specific, or use an index.

Switching accounts roughly takes three steps:

1. **Handle the login being switched away from.** If it is in the pool, it runs a quota check once and, if the check succeeds, updates the verified tokens in the pool; if it is not in the pool, it saves it into the pool first if verification passes; if it cannot be verified, is unrecognized, or has two logins mixed together, it saves it verbatim as `replaced-*.json` without overwriting anything in the pool.
2. **Place the target login.** Before touching the first file, it writes a switch journal (`switch-journal.json`, recording the pre-switch files and the target files); if interrupted partway through, the next run can follow it to try to roll back, and if it cannot roll back, leaves it for manual resolution.
3. **Verify the target.** It runs `agy login --status` first, then `agy usage --json`. Only after both pass and the result is recorded into the account pool does the switch count.

On success, you will see `已切换到 #2 second@example.com` ("switched to #2 second@example.com") along with its quotas, followed by a notice: either how many `agy` processes were found still running (sessions started before the switch may still be using the old account), or "新开的 agy 会话就用这个号了" ("new agy sessions will use this account"). It always ends with a note: the listed process count is not proof of account ownership, and a count of 0 does not guarantee that no old sessions exist.

**Failed verification triggers a rollback.** If the target is unrecognized, the email does not match, or authentication is rejected, `agyswap` tries to restore the live files to their pre-switch state, reports "切到 #N … 没成" ("failed to switch to #N …"), and exits with code 1; an account with a definitive authentication failure is also marked as login expired or revoked after the full rollback completes and the result is recorded in the account pool. There is only one exception: the login status check passed, the quota check hit only an ordinary failure such as a network error or timeout, and the live login is still the target login—in that case the account has already been switched, and it only notes that the quota check failed. If it cannot roll back, it leaves a switch journal behind; see [What to Do When a Switch Gets Stuck](#what-to-do-when-a-switch-gets-stuck).

- When the target is already the same login currently in use, `use` neither re-checks nor switches, and simply reports the last check result recorded in the pool; if the pool records its login as expired or revoked, it exits with code 1.
- Manual `use` is not affected by [pausing](#pausing-and-resuming), nor does it wait for a running turn in the UI (the round currently executing in the UI) to finish. If the UI is attached to `agy`'s shared background server (`agy server`) and a turn is currently running in it, that turn will be interrupted; for why, see [Waiting for a Running Turn in the UI](#waiting-for-a-running-turn-in-the-ui).
- `agy` sessions that were already open before the switch do not switch accounts automatically, and may write the old login back. Reopen them, or configure the setup in [Keeping Open Sessions Following Account Switches](#keeping-open-sessions-following-account-switches).

For how each case is handled before switching away and the exact rollback rules, see [Behavior Reference · Commands](REFERENCE.md#commands) and [Guarantees During Account Switching](REFERENCE.md#guarantees-during-account-switching).

## Removing an Account

```sh
agyswap rm 2                        # Prompts for confirmation; deletes only if you reply y
agyswap rm -y second@example.com    # Deletes directly without prompting, for scripts
```

- By default, it asks for confirmation in the terminal and deletes only if you reply `y` or `yes`. Pressing Enter directly or pressing Ctrl-D will not delete.
- When skipping confirmation with `-y` (`--yes`), the target must be specified as an index or full email; an email fragment or `next` is not allowed.
- Before deleting, it saves this account's login files separately as `replaced-*.json`, and the command prints the path. If you deleted it by mistake, you can restore it with `agyswap backups restore`; once confirmed no longer needed, delete it with `agyswap backups rm` (see [Viewing, Restoring, and Cleaning Up Safekeeping Copies](#viewing-restoring-and-cleaning-up-safekeeping-copies)).
- `rm` deletes only the copy stored in the pool; deletion itself does not touch the current `agy` login.

**If the deleted account is the exact login that `agy` is currently using**: `agy` continues to work normally, but auto-switch no longer manages it; later, when `use` switches to another account, it will not collect it back into the pool either (it only keeps a backup). To bring it back under management, run `agyswap save` on it (or `add` it again). The program remembers only the most recent 200 logins deleted this way; for details, see [Behavior Reference · Commands](REFERENCE.md#commands).

## Viewing, Restoring, and Cleaning Up Safekeeping Copies

The pool entry saved before removing an account, the copy replaced when signing in again, and logins that need to be preserved separately during a switch (such as ones not yet in the pool or differing from what is in the pool) are all saved aside in the data directory with filenames starting with `replaced-`, referred to below as "safekeeping copies". Normally switching back and forth between two accounts already in the pool does not create an extra copy each time. Regular safekeeping copies have no count limit, and the program does not delete them automatically.

```sh
agyswap backups                  # List all safekeeping copies (read-only)
agyswap backups restore 2        # Verify copy #2 and restore it to the account pool
agyswap backups rm 1 3           # Delete copies #1 and #3; lists them and asks first
agyswap backups rm --older 30    # Delete copies kept for 30 days or more
agyswap backups rm --all         # Delete all safekeeping copies
```

When **listing**, each safekeeping copy takes one row: index, saved time (Beijing time, UTC+8), account, "和池里比" ("compared with pool"), reason it was kept, and filename. Token contents are not displayed in the table.

- Indices are ordered from oldest to newest by saved time and are valid only for the listing just printed: once a rotating safekeeping copy is overwritten it moves toward the end, and whenever safekeeping copies are added or removed, indices shift accordingly. That is why any action by index first lists the selected safekeeping copies for you to confirm. Regular safekeeping copies can be targeted by exact full filename; rotating safekeeping copies reuse the same filename, so operating by filename acts on whatever content that filename holds at the moment the command runs, with no guarantee it is still the same copy you saw in your last listing.
- The "和池里比" ("compared with pool") column only indicates how this safekeeping copy relates to the existing entry in the pool and cannot tell which one is newer or older. "池里没有这个号" ("this account is not in the pool") means this account is not stored in the pool. "池里 #N 是另一次登录" ("pool #N is a different login") means the pool holds a different login for this account: the safekeeping copy may be older, or it may be newer—for example, if you signed in again directly with `agy`, the copy saved aside when switching accounts is the newer one. "和池里 #N 是同一次登录，文件有差异" ("same login as pool #N, files differ") and "和池里 #N 一字不差" ("identical to pool #N") mean the pool holds the same login. If you are unsure which copy still works, try `restore` first: it enters the pool only if it works, and if the existing copy in the pool differs from it, that previous copy is saved aside first.
- Entries with `〔轮替〕` ("[rotating]") after the reason are rotating safekeeping copies: there are two kinds, each keeping only the latest copy per account per kind, overwritten automatically by the program so they do not keep piling up.
- Unreadable files and safekeeping copies that do not hold a single login are also listed with an explanation; they cannot be restored, but they can be deleted.

**Restoring** (`restore`) goes through the same verification flow as `agyswap add --from`: it places the login from the safekeeping copy into a temp directory, lets `agy` confirm there that it still works, and saves it into the account pool only if it passes. Restoring itself does not place anything into `agy`'s current login.

- Specify the target as an index, filename, or full path under the data directory. When given an index, it lists that copy first and restores it only if you reply `y` or `yes`; if, while it waits for your confirmation, this safekeeping copy changes or the pool entry for this account is added, removed, or replaced with a different login, it does not restore—inspect the list again. Specifying a filename or path does not prompt, so use filenames in scripts; the full filename must be given verbatim.
- If there is an unfinished switch, just like `agyswap add --from`, it finalizes it first (uncommitted switches are rolled back); if it cannot be finalized, it stops without restoring.
- If the pool already holds a different login for this account, the pool entry is replaced with the safekeeping copy, and the previous copy is saved aside as a new safekeeping copy.
- The safekeeping copy file itself is left untouched; once you confirm you no longer need it after restoring, delete it with `agyswap backups rm`.
- A safekeeping copy whose login is no longer valid fails verification and cannot be restored.

**Cleaning up** (`rm`):

- There are three ways to select targets, and only one may be used at a time: indices or filenames (multiple allowed), `--older <days>` (may be specified only once), or `--all`. Flags must be spelled out in full; abbreviations are not accepted.
- By default, it asks for confirmation in the terminal: it lists the safekeeping copies to delete first and deletes them only if you reply `y` or `yes`. Pressing Enter directly or pressing Ctrl-D will not delete.
- After confirmation and before deleting, it re-verifies each copy one by one: if a safekeeping copy has changed, or the category of its relationship to the pool has changed (for example, the entry in the pool was just deleted), that copy is not deleted.
- When skipping confirmation with `-y` (`--yes`), indices are not allowed; you can only specify full filenames, or use `--older <days>` or `--all`.
- Safekeeping copies contain plaintext login credentials and cannot be recovered once deleted. Think carefully before deleting a copy marked "池里没有这个号" ("this account is not in the pool").
- `rm` deletes only the safekeeping copy files; it touches neither the account pool nor `agy`'s current login.
- It refuses to clean up while there is an unfinished switch (safekeeping copies may still be needed then): run `agyswap` first to finalize it—or `agyswap recover` if it cannot be finalized automatically—and then clean up.

Retained directories (`login-*`, `kept-iso-*`) are not managed by `backups`: to restore one, use `agyswap add --from <dir>`; if no longer needed, verify and delete it manually.

## Auto-Switch

The background service `agyswap-auto` (a systemd user service) handles automatic account switching; for installation, starting, and stopping, see [Installation and Deployment](DEPLOY.md). It runs a cycle periodically:

1. Checks whether auto-switch is paused. If not paused, it first handles any unfinished switch journal, then confirms that the current login is managed by the account pool and that the pool has at least 2 accounts.
2. Checks the current account's quota live and takes the item with the lowest remaining quota within the configured scope (`scope`).
3. If the remaining quota is above the threshold (default 5%), it does not switch. Only when it is at or below the threshold (a confirmed expired or revoked login counts as 0%) and outside the post-switch minimum dwell period `min_dwell` (default 600 seconds) does it look at other accounts in the pool.
4. If no more suitable account is available, it waits in place and checks again on the next cycle.

**Which account it switches to**: a candidate must have more remaining quota than the current account and must also be above the threshold; it tries the one with the most remaining quota first, and tries the lower-numbered one first on a tie. Before taking action, it checks the original account once more (if it has already recovered, it does not switch); after switching in, the target must pass verification with remaining quota above the threshold, otherwise it tries to roll back; only after confirming a complete rollback and recording the result does it move on to try the next candidate.

**When it takes no action**: no account is currently signed in, the current account is not in the pool, it has the same email as a pool entry but is not the same login, or the login files cannot be read completely or are mixed together; the quota check fails (except for a confirmed expired or revoked login, which counts as 0%) or the quota numbers are incomplete; or an unfinished switch cannot be handled automatically. The reason is written to the log. For the full rules, see [Behavior Reference · Decision and Safety Rules](REFERENCE.md#decision-and-safety-rules).

### Configuration Settings

```sh
agyswap config                  # View all settings
agyswap config threshold        # View a single setting
agyswap config threshold 10     # Consider switching when remaining quota ≤ 10%
agyswap config interval 120     # Wait 120 seconds after each cycle ends before checking again
agyswap config scope all        # Include third-party models' quotas as well
agyswap config turn_wait 1800   # Wait up to 30 minutes for a running turn in the UI
```

| Setting | Default | Valid Range / Values | Meaning |
|---|---|---|---|
| `threshold` | `5` | `0`–`99` (integer) | Switching accounts is considered only when the current account's remaining quota is ≤ this percentage |
| `interval` | `300` | `60`–`86400` (integer, seconds) | How many seconds auto-switch waits after each cycle ends before starting the next cycle |
| `others_ttl` | `900` | `0`–`604800` (integer, seconds) | Regular re-check interval for other accounts after a successful check; may be re-checked earlier when a quota reaches its reset time, and may also be checked again before switching |
| `retry_failed` | `120` | `0`–`604800` (integer, seconds) | How many seconds to wait before retrying another account after a failed check |
| `min_dwell` | `600` | `0`–`604800` (integer, seconds) | Minimum number of seconds auto-switch waits after the last switch before considering switching again |
| `broken_retry` | `21600` | `60`–`604800` (integer, seconds) | Retry interval for candidates whose login expired or was revoked; also used as the cooldown duration after consecutive rejections |
| `scope` | `gemini` | `gemini` or `all` | `gemini` checks only Gemini's 5-hour and weekly quotas; `all` checks both Gemini's and third-party models' 5-hour and weekly quotas |
| `turn_wait` | `600` | `0`–`3600` (integer, seconds) | During background auto-switch, wait for any running turn in the UI to finish first, up to this many seconds; `0` = do not wait |

Changes take effect on the next auto-switch cycle without restarting the service. Numeric settings accept integers only, and out-of-range values are rejected. If the configuration file cannot be read cleanly, is malformed, contains duplicate keys, or has an invalid value for a known setting, auto-switch skips the entire cycle without checking quota or switching accounts; unrecognized keys in the configuration file are ignored, so use `agyswap config` to change settings and do not edit the file by hand. For details, see [Behavior Reference · Configuration Settings](REFERENCE.md#configuration-settings).

### Pausing and Resuming

```sh
agyswap pause        # Stay paused until resume
agyswap pause 60     # Pause for 60 minutes and resume automatically when time is up (1–43200 allowed, up to 30 days)
agyswap resume       # Resume
```

Once pause takes effect, no new auto-switches are started, and new cycles do not check quota either. Manual `agyswap use` is not affected. When pausing for a number of minutes, the expiration time is displayed in Beijing time (UTC+8).

When stopping old sessions that may still be writing login files, run `agyswap pause` first, and switch accounts or run `agyswap resume` afterward. For how a cycle that was already running at the moment `pause` was run is handled and what still runs while paused, see [Behavior Reference · Exact Meaning of Pause](REFERENCE.md#exact-meaning-of-pause).

### Viewing Logs

```sh
journalctl --user -u agyswap-auto -n 30                     # Last 30 lines
TZ=Asia/Shanghai journalctl --user -u agyswap-auto -n 30    # Also display timestamps in Beijing time (UTC+8) without changing the system time zone
```

The outcome of each cycle is a single line, for example:

```text
[12-22 11:11:38 北京时间] you@example.com 剩 62%，够用
[12-22 14:26:05 北京时间] you@example.com 剩 4%，别的号也没有更多的，等恢复
[12-22 15:01:12 北京时间] you@example.com 剩 3% → 已切换到 #2 second@example.com（它实际剩 95%）
```

> Translation:  
> [12-22 11:11:38 Beijing time] you@example.com has 62% remaining, enough  
> [12-22 14:26:05 Beijing time] you@example.com has 4% remaining, no other account has more, waiting for recovery  
> [12-22 15:01:12 Beijing time] you@example.com has 3% remaining → switched to #2 second@example.com (actual remaining: 95%)

The time in the log message body is in Beijing time (UTC+8); the timestamps added by `journalctl` itself depend on the time zone used when viewing them. When the status has not changed, it reports again roughly once per hour rather than logging every cycle. Only one `agyswap auto` instance can run per data directory; while the background service is running, you neither need to nor can start another one manually.

## Waiting for a Running Turn in the UI

As soon as the login files are replaced, `agy`'s shared background server (`agy server`, to which interactive sessions can attach) cancels any turn currently in progress—that is, the round currently executing in the UI—and the UI displays `Interrupted`. Therefore, starting in 0.5.1, when background auto-switch decides to switch and has not yet taken action, it first queries `agy server status` once: if a turn is running, it holds off on switching for this cycle.

- **How long it waits**: while waiting, it queries roughly every 5 seconds, and as soon as the turn stops it runs through the full flow again (re-checking quota and re-selecting an account) before switching. It waits at most `turn_wait` seconds, default 600. Once the limit is reached, it proceeds without waiting and switches directly, logging "等界面里的回合已到上限…不再等" ("turn wait limit reached… proceeding without waiting") once.
- **When it does not wait**: `turn_wait` is set to 0; the current account's remaining quota is at or below 1% (it has bottomed out, so the turn cannot continue on its own anyway); the current account's login is expired or revoked; the shared background server is not running; `agy server status` fails, times out, or produces unintelligible output. Manual `agyswap use` and `agyswap auto --once` also do not wait.
- **What if this feature itself hits an error**: this feature only tries to avoid interruptions. If it cannot get an answer from the query, it does not wait and proceeds under the usual switching rules; only if the login files changed during that query does it skip switching for this cycle and stop querying afterward.
- **If a turn is still interrupted**: if the wait limit is reached, you switch manually, or a turn happens to start after the final query right before taking action, that turn will still be interrupted. Once the UI reconnects, simply send "continue"—all conversation content is still there.

While waiting, the log records "…该换号了；界面里有回合在跑，等它跑完再换（最多等到 北京时间 时:分:秒）" ("…time to switch; a turn is running in the UI, waiting for it to finish before switching (waiting until Beijing time HH:MM:SS at most)"). If you do not want to wait, run `agyswap config turn_wait 0`; if you want to wait longer, raise the value, up to 3600 seconds. For the complete list of cases where waiting is skipped and when waiting is allowed again after reaching the limit, see the last bullet under [Behavior Reference · Decision and Safety Rules](REFERENCE.md#decision-and-safety-rules).

## Keeping Open Sessions Following Account Switches

`agy` reads the login into memory and does not check the login files again, so after switching accounts, already-open interactive sessions stay on the old account. The repository includes three components to handle this: the UI attaches to the shared background server, and after an account switch the follower (`serverfollow.py`, a small always-running service) restarts that server; the UI reconnects on its own, continues the existing conversation, and switches to the new account. For installation steps, see [Installation and Deployment](DEPLOY.md).

### Day-to-Day Usage

Once installed, just run `agy` as usual:

```sh
agy                    # Automatically attaches to the shared background server
agy -c                 # Common startup flags also attach
AGY_NO_SERVER=1 agy    # Do not attach this time; run standalone
command agy            # Bypass the agy() function and run the agy binary directly: neither attaches nor passes any arguments added by the function
```

- The `agy()` function in `~/.bashrc` starts the server first (`systemctl --user start agy-server`) and then attaches with `agy --server`. If the server fails to start or cannot connect within a few seconds, it falls back to running standalone as usual, so it will not stop `agy` from opening.
- Only common invocations attach: `agy`, `agy -c`, `agy --model X`, and similar. Invocations with flags outside the allowlist (`-p`, `--add-dir`, `--sandbox`, …) run standalone as usual; management subcommands such as `agy models` and `agy update` are passed through verbatim (other subcommands, such as `agy login`, are handled as standalone runs).
- When used as-is, `shell/agy.bash` passes `--dangerously-skip-permissions` (automatically approving tool permission requests) to `agy`; the default installation method in [Installation and Deployment](DEPLOY.md) already removes it.
- Once no UI has been attached for 10 full minutes, the follower stops the server; it starts again the next time you run `agy`.

### What You Will See During a Switch

- **Switching accounts while the UI is idle is seamless**: normally, about 20 seconds after the switch, the server restarts, the UI reconnects on its own and continues the existing conversation, and subsequent requests draw from the new account's quota. Check the follower's logs to see whether the server restarted successfully.
- **If a turn is currently running in the UI**: background auto-switch waits for it to finish first (see the previous section); if the account is switched before the turn finishes (for example, by a manual switch or after the wait limit is reached), that turn is interrupted and the UI displays `Interrupted`. Before restarting the server, the follower also waits for a turn to finish, up to 120 seconds from when it sees the new account; if the turn is still unfinished when time is up, it restarts immediately and that turn is likewise interrupted. After an interruption, simply send "continue" in the UI.
- **Quota figures may still show the old account's values**: after the server has restarted and the UI has reconnected, the `/usage` panel and status-bar quota figures in the UI may still be old numbers cached by the UI process; the display becomes accurate only after reopening the UI.

### A Few Things to Know

- **Which sessions will not follow account switches**: those started with `command agy`, `AGY_NO_SERVER=1 agy`, or flags outside the allowlist, those that failed to attach and fell back to running standalone, and standalone sessions already opened before the switch. They keep using the old account and need to be reopened.
- Do not run `agy server start/restart/stop` manually: the server is managed by systemd, and one started manually is invisible to the follower. To restart it, use `systemctl --user restart agy-server`. If you stop the server yourself with `systemctl --user stop agy-server`, the follower will not bring it back up.
- When `agyswap` cannot clearly determine the current account (the live files are mixed, in conflict, or not signed in), or when an account switch is unfinished, the follower will not restart the server.
- Refreshing a token for the same account does not interrupt a turn, nor do `agyswap-auto`'s per-cycle quota checks or login status checks. Only switching accounts does.
- The follower can only shorten the time during which an old-account process stays alive; it cannot guarantee that window is zero. If an old process happens to write the old login back during that window, follow the "两次登录的文件混在一起" ("files from two logins are mixed together") entry in the [FAQ](#faq).
- Checking status and logs: `systemctl --user status agy-server agy-server-follow`, `journalctl --user -u agy-server-follow -n 20`.

For when the follower acts, configurable environment variables, and how to turn the whole setup off, see [Behavior Reference · Keeping Open Interactive Sessions Following Account Switches](REFERENCE.md#keeping-open-interactive-sessions-following-account-switches-shared-background-server).

## Checking Status

```sh
agyswap status
```

It reports, in order:

- Who is currently signed in and what index they have in the pool. If there is a problem with the live files, it states which kind: not signed in, cannot identify which account it is, not in the pool, not the same login as in the pool, files from two logins are mixed together, or login files cannot be read completely. It also notes here if live auxiliary files differ from those in the pool.
- The output of `agy login --status`. If it did not query this time (for example, an unhandled switch journal exists, the account pool is currently locked by another command, or the login files cannot be read completely), it explains why.
- The count and PIDs of running `agy` processes. This only indicates that matching processes were found and cannot prove which account they are using; a count of 0 does not guarantee that no old sessions exist either.
- Whether the auto-switch service is running, whether it is paused, and the current threshold and interval.
- The last switch time (Beijing time, UTC+8), how many accounts are in the pool, and where the pool is stored.
- Whether an unfinished switch journal exists; how many retained directories (`login-*`, `kept-iso-*`, etc.) and backups of each kind are present.

Roughly speaking, the exit code is: 0 when the login is confirmed or when only local state is shown (a switch journal is pending, or the account pool is busy with another command); 1 when the live files cannot be read completely, the live files changed during the query, it cannot be determined whether a switch journal exists, or a token is present while `agy` does not confirm a login. **Exit code 0 does not mean the login is verified**; for exact rules, see [Behavior Reference · Commands](REFERENCE.md#commands). `status` does not modify the account pool or process switch journals, but it does query `agy login --status`, which may cause `agy` to refresh and write back tokens, so it is not strictly read-only.

## What to Do When a Switch Gets Stuck

A switch journal left behind after an interrupted switch (for example, a hard kill or power loss) is handled automatically the next time a normal command or auto-switch runs: if uncommitted, it tries to roll back; if already committed, it only clears the journal. A switch gets stuck only when it cannot be handled automatically—for example, when files have been modified by another program or their ownership cannot be determined. In that case the journal is kept, no new switch is started, and commands prompt you to use `agyswap recover`.

First run `agyswap recover` without arguments. It tries automatic handling first: only after confirming the switch was not committed (the result has not yet been recorded in the account pool) does it attempt rollback, and if it resolves the switch it tells you directly. If it cannot resolve it, it reports which account the switch was from and to, when it started (Beijing time, UTC+8), what the live files currently look like, and why it could not be resolved, and lists the two options below. It acquires locks and takes action, so it is not a read-only command.

| Usage | What It Does | When to Choose It |
|---|---|---|
| `agyswap recover --restore` | Runs only when confirmed uncommitted: first saves the existing live login files separately as `replaced-*.json`, then restores the pre-switch state. Refuses if the live files cannot be read completely; checks file by file and stops if any further change is detected | You want to return to the pre-switch account |
| `agyswap recover --discard` | Leaves the login files as they are, only clearing the journal and removing the protection. When confirmed uncommitted, saves both sets of login files from the journal separately before clearing; when already committed, clears directly **without saving** | You have already verified that the entire set of live files belongs to the same account and decided to keep them as they are |

Read these points carefully before choosing:

- **`--discard` only removes the protection; it does not repair login files.** Confirm first that the entire set of files belongs to the same account rather than checking only the email. Once the protection is removed, the next normal command may write the verified live tokens into the account pool, or save the entire live set separately and replace it when switching away. Do not choose it just to clear the journal.
- **When the switch has already been committed but the live files are suspect**, neither the no-argument form nor `--restore` will undo the commit or rashly clear the journal. After inspecting the entire set of live files and confirming you want to keep the current state, only `--discard` can be used.
- **When the account pool is missing, unreadable, or the commit ID cannot be verified**, as long as the switch journal itself is valid, all three forms refuse to resolve the switch. Recover or repair the account pool first, then try again.
- **When the switch journal is temporarily unreadable** (for example, insufficient permissions or a disk read error), none of the three forms clears the journal. Fix the read problem first.
- **When the journal contents are invalid** (for example, an old format left behind by 0.4), automatic recovery is not possible; the only option is to use `--discard`, which preserves the journal verbatim as `switch-journal.json.bad-*`. This does not restore the login, and the live files may still be mid-switch; inspect them carefully with `agyswap status` first.

If you are unsure, do not choose yet: inspect the live files with `agyswap status` and stop any old sessions that may still be writing login files. For the full rules, see "Resolving a stuck switch manually with `agyswap recover`" in [Behavior Reference · Guarantees During Account Switching](REFERENCE.md#guarantees-during-account-switching).

## FAQ

### In a background service, an account with a new-format login shows not signed in

`agy` reads the new-format login file `antigravity-oauth-token-unified` only in an environment that looks like an SSH session (any of `SSH_CONNECTION`, `SSH_CLIENT`, or `SSH_TTY` is non-empty, or `AGY_CLI_FORCE_FILE_TOKEN_STORAGE=1` is set; `agyswap` does not accept the latter, so use `SSH_CONNECTION` consistently). Services started by systemd do not have these variables, so accounts with a new-format login always show "not signed in" there, while accounts using the legacy filename are unaffected. The repository's `agyswap-auto.service` and `agy-server.service` already include `Environment="SSH_CONNECTION=…"`; add the same line to any other long-running service of yours that invokes `agy`.

### `status` reports "两次登录的文件混在一起" ("files from two logins are mixed together")

This may happen when an old session opened before a switch writes the old account's login back (or it may simply revert directly to the old account without being mixed together), and auto-switch will stop taking action when it occurs. Stop the old sessions first, then run `agyswap use <target-account>`; this usually sorts it out in one go (the mixed live files are first saved separately as `replaced-*.json`). If it still reports an unfinished switch, follow the prompt and use `agyswap recover`.

### After switching accounts, the quota shown in the UI is still the old account's

If the UI really is attached to the shared background server, the server has restarted successfully with the new account, and this UI has reconnected, the old figures in the panel and status bar are only cached by the UI process; the display becomes accurate only after reopening the UI. If the follower log says that the account was not recorded for this start, or that the accounts do not match or cannot be determined, you cannot conclude from it that the switch has taken effect. `agyswap status` reports who the current login files belong to and cannot prove which account a particular already-open UI is using; if you are unsure, close and reopen the UI.

### A turn was interrupted (the UI displays `Interrupted`)

This is `agy`'s own behavior: as soon as the login files are replaced, the shared background server immediately cancels any running turn. Once the UI reconnects, simply send "continue"—all conversation content is still there. Background auto-switch tries to wait for the turn to finish, but it will still be interrupted on a manual `agyswap use`, when `turn_wait` is reached, or if a turn happens to start right after the final check before taking action.

### Backups in the data directory keep piling up

Regular `replaced-*.json` backups and retained directories (`login-*`, `kept-iso-*`) have no automatic count limit, and the program does not delete retained ones automatically; only the two types of rotating safekeeping copies (`replaced-isolated-*` and `replaced-unadopted-*`, which keep only the latest copy of each type per account) do not keep accumulating. For safekeeping copies (`replaced-*`), use `agyswap backups` to see what each one is and `agyswap backups rm` to clean them up (see [Viewing, Restoring, and Cleaning Up Safekeeping Copies](#viewing-restoring-and-cleaning-up-safekeeping-copies)); for retained directories, check how many there are with `agyswap status` and clean them up manually after verifying. Both categories may contain logins newer than what is in the pool, and both contain plaintext credentials. For the purpose of each file, see [Behavior Reference · Files in the Data Directory](REFERENCE.md#files-in-the-data-directory).

### I only want to look without touching anything

Use `agyswap list --cached`: it does not invoke `agy`, does not acquire the pool lock, and neither queries nor writes. `agyswap config` without a value also only reads settings. Regular `list`, `status`, and `recover` without arguments are not read-only.

### Auto-switch keeps not switching accounts

Check the reason it reports in the log first. Common ones: the current account's remaining quota is still above the threshold (default 5%); auto-switch is paused; there is only one account in the pool; the current login is not in the pool, or is not the same login as in the pool (follow the prompts from `agyswap status`); a switch happened recently and it is still within `min_dwell`; no other account has more remaining quota than the current account. If the configuration file cannot be read cleanly, is malformed, has duplicate keys, or a known setting has an invalid value, it skips the entire cycle and `agyswap config` will warn you; unrecognized keys are ignored, which neither stops it nor produces a warning. If abnormal behavior started only after upgrading `agy`, run `agyswap pause` first, then run `agyswap status` to see what it reports; for more precautions, see [Behavior Reference · Notes](REFERENCE.md#notes).

## Getting Help

- See [DEPLOY.md](DEPLOY.md) for installation and deployment
- See [REFERENCE.md](REFERENCE.md) for the exact behavior of each command
- See [README.md](README.md) for a project overview
- Open an issue: [GitHub Issues](https://github.com/xwteam/agyswap/issues)
