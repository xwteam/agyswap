<div align="center">

<h1>agyswap</h1>
<h3>Multi-Account Switcher for agy (Antigravity CLI)</h3>
<p>Switch Google accounts for <code>agy</code> on Linux without a desktop keyring. Store a few of your own accounts in a local account pool to switch accounts manually, or let a background service auto-switch to the account with the most remaining quota when the current account's quota is running low. A single-file Python program using only the standard library, with no network access of its own.</p>

<p>
  <img src="https://img.shields.io/badge/Python-3.11%2B-3776AB?style=flat-square&logo=python&logoColor=white" alt="Python 3.11+">
  <img src="https://img.shields.io/badge/platform-Linux-FCC624?style=flat-square&logo=linux&logoColor=black" alt="Linux">
  <img src="https://img.shields.io/badge/systemd-user_service-4E9A06?style=flat-square" alt="systemd">
  <img src="https://img.shields.io/badge/deps-stdlib_only-blue?style=flat-square" alt="Dependencies: standard library only">
  <img src="https://img.shields.io/badge/License-MIT-green?style=flat-square" alt="License">
  <img src="https://img.shields.io/badge/version-v0.5.3-success?style=flat-square" alt="Version">
</p>

<p>
  <a href="#-recent-updates">Recent Updates</a> &bull;
  <a href="#-core-features">Core Features</a> &bull;
  <a href="#-how-it-works">How It Works</a> &bull;
  <a href="#-system-requirements">System Requirements</a> &bull;
  <a href="#-quick-start">Quick Start</a> &bull;
  <a href="#-command-quick-reference">Command Quick Reference</a> &bull;
  <a href="#-configuration-settings">Configuration Settings</a> &bull;
  <a href="#-important-notes">Important Notes</a> &bull;
  <a href="#-documentation">Documentation</a>
</p>

<p>
  📖 Languages: <a href="../zh-CN/README.md">简体中文</a> | <a href="../zh-TW/README.md">繁體中文</a> | English | <a href="../ja/README.md">日本語</a> | <a href="../ko/README.md">한국어</a>
</p>

</div>

---

> agyswap's own messages are in Simplified Chinese. Quoted messages and Chinese arguments are kept verbatim, with a translation in parentheses.

> [!NOTE]
> `agyswap` is an unofficial tool and is not affiliated with Google / Antigravity. It is intended only for switching among a few of your own accounts; frequent account switching carries a risk of triggering Google's risk controls, at your own risk.

> [!IMPORTANT]
> The account pool and various backups contain **plaintext credentials** and may include refresh tokens: `accounts.json`, `accounts.json.before-*`, `replaced-*.json`, `login-*`, `kept-iso-*`, `switch-journal.json`, etc. Do not upload them, sync them to cloud storage, put them in a code repository, or send them to others.

> [!TIP]
> Applies only to environments where `agy` stores login information as files: Linux without a desktop keyring, such as servers accessed over SSH. `agyswap` only reads and writes those login files, so it cannot be used in environments where logins are not stored in files.

---

## 📝 Recent Updates

> One row per release; see [CHANGELOG.md](../../CHANGELOG.md) for full details. Dates are in Beijing time (UTC+8).

| Date | Changes |
|------|---------|
| 2026-12-22 | v0.5.3 - Two edge-case fixes for `agyswap backups`: when restoring, the command no longer uses a regular expression to look for overlong email addresses in forwarded notices (deliberately crafted, extremely long content could slow it down while it held the account pool lock); when cleaning up, it re-reads the safekeeping copy before deciding how to show its filename in error messages. |
| 2026-12-22 | v0.5.2 - **Added `agyswap backups`: view, restore, and clean up safekeeping copies.** Safekeeping copies are logins saved aside as needed when removing accounts, signing in again, or switching accounts (the `replaced-*` entries in the data directory). Without arguments, it lists each one read-only: when it was saved, which account it belongs to, why it was kept, and how it relates to the current entry in the account pool; `backups restore` puts the login from a safekeeping copy into a temp directory for verification and restores it to the account pool only if it works; `backups rm` cleans them up by index, filename, `--older <days>`, or `--all`, listing them for confirmation first by default. |
| 2026-12-21 | v0.5.1 - **Background auto-switch waits for the running turn in the UI to finish before switching**: new setting `turn_wait` (default 600 seconds, `0` = do not wait). **Open interactive sessions also follow account switches**: added three components—`systemd/agy-server.service`, `serverfollow.py`, and `shell/agy.bash`. Fix: agy started by systemd did not recognize new-format login files; `agyswap-auto.service` and `agy-server.service` in the repository now both set `SSH_CONNECTION`. |
| 2026-12-20 | v0.5.0 - **Switching accounts is a transaction with a single commit point**: writes a switch journal before touching login files, and tries to roll back if anything happens before commit; rollback touches only what this switch itself put in place. Added `agyswap recover`, mutual binding between HOME and the data directory, cooldown for consecutively rejected candidates, and two rotating safekeeping copies (copies saved aside before overwriting or switching away, keeping only the latest copy per account). Account pool format bumped to 5, with a full backup taken before an older format is written back for the first time. |
| 2026-12-19 | v0.4.0 - Development release, not published separately, merged into 0.5.0: rewrite of the switching core and the first version of the `agyswap recover` command. |
| 2026-12-19 | v0.3.0 - Turned account switching into a journaled, recoverable transaction; only logins with the same refresh token count as the same login; inspects the live login (agy's current login files) before and after every call to agy; auto-switch decides solely on actually queried quota figures. |
| 2026-12-19 | v0.2.0 - Recognizes both legacy login and new-format login files; checks quotas in an isolated temp directory without touching the current login; background service `agyswap-auto` handles auto-switch. |

---

## 🌟 Core Features

> For day-to-day usage, see the [Usage Guide](USAGE.md); for exactly what each command does, see the [Behavior Reference](REFERENCE.md).

### Account Pool and Isolated Account Addition

- The account pool is where login files for each account are stored locally: each account stores a set of tokens and adopted auxiliary files (see [How It Works](#-how-it-works) for which files), by default at `~/.local/share/agyswap/accounts.json` (data directory permissions `0700`, file permissions `0600`).
- `agyswap add` runs `agy login --no-browser` in a separate temp directory without touching the current login and without needing to run `/logout` first (logging out may invalidate the old account's token).
- A new account must pass two verification checks before entering the pool: `agy login --status` recognizes this account with a matching email, and `agy usage --json` succeeds in querying quota. If verification does not pass (whether authentication is rejected or the network is unreachable), it is not added to the pool.
- `agyswap save` saves the account currently signed in to `agy` into the pool, checking quota once first to confirm it works; `agyswap add --from <dir>` imports from a HOME directory that is already signed in, and likewise must pass the two verification checks above.

### Manual Account Switching

- `agyswap use <target>`: the target can be an index, a full email, an email fragment that matches uniquely, or `next` / `下一个` ("next one").
- When a full email is specified, it matches only by exact full email and reports an error if it is not in the pool, never falling back to a fragment match to guess another similarly named account.
- Handles the current login before switching away: if verification passes, saves the verified tokens into the pool. Logins that are not in the pool and cannot be verified, are unrecognized or mismatched, or are the same login previously removed from the pool with `rm` are not collected into the pool and are saved separately as `replaced-*.json`.
- After placing the target login, runs `agy login --status` first and rolls back if the target is not recognized or the email does not match; once that passes, runs `agy usage --json`, likewise rolling back on a definitive authentication failure.

### Auto-Switch

- The background service `agyswap-auto` (a systemd user service) checks in rounds: it checks the current account's quota live and takes the item with the lowest remaining quota within `scope`; after each round ends, it waits `interval` seconds (default 300) before starting the next round.
- Does not switch if remaining quota is above `threshold` (default 5%). Only when it is at or below the threshold and past the minimum post-switch dwell period `min_dwell` (default 600 seconds) does it look at other accounts in the pool: a candidate must have more remaining quota than the current account and must also be above the threshold, trying the one with the most remaining quota first.
- For the current account, decides whether to switch based solely on actually queried results from the current round: network errors, timeouts, or incomplete numbers never trigger a switch; a confirmed expired or revoked login counts as 0%. Candidates are selected using their last results that have not yet expired, and the selected one is re-checked on the spot when necessary. Re-checks the original account before modifying files, and strictly verifies the target after placing it, trying to roll back if verification fails.
- Pause with `agyswap pause [minutes]` and resume with `agyswap resume`; manual `agyswap use` is not affected by pause.

### Waiting for the Current Turn to Finish Before Switching

- As soon as the login files are replaced, agy's shared background server (`agy server`, to which interactive sessions can attach) cancels any turn currently running in the UI. A turn refers to the active interaction cycle running in the UI; when canceled, the UI displays `Interrupted`.
- Starting in 0.5.1, the long-running auto-switch service queries `agy server status` once after deciding to switch and before taking action: if a turn is running, it holds off on switching for this round and checks again roughly every 5 seconds; as soon as the turn stops, it runs through the full flow again before switching.
- Waits at most `turn_wait` seconds (default 600, `0` = do not wait), and proceeds as usual once the limit is reached. Does not wait in cases such as the current account having remaining quota at or below 1% or its login being expired or revoked.
- Manual `agyswap use` and `agyswap auto --once` do not wait. This feature only tries to avoid interruptions; problems with the feature itself will not block account switching.

### Open Sessions Following Account Switches

- `agy` reads the login into memory and does not check the login files again, so after switching accounts, already-open sessions stay on the old account.
- Interactive sessions attach to agy's built-in shared background server with `agy --server`, keeping the login in the server process. Restarting this server after an account switch makes the UI reconnect on its own, continue the existing conversation, and switch to the new account.
- The repository includes three components to do this: `systemd/agy-server.service`, `serverfollow.py` (the follower), and `shell/agy.bash`, none of which modify `agyswap.py`. See [Keeping Open Sessions Following Account Switches](#-keeping-open-sessions-following-account-switches) below for details.

### Account Switching as a Rollback-Capable Transaction

- Before touching the first login file, it writes a switch journal `switch-journal.json`, then proceeds in the order "place target → verify → commit to the pool file → clear the switch journal".
- "Committing to the pool file" is the only commit point. If anything happens before commit (verification fails, an error occurs, or it is interrupted), the switch does not count and the program tries to roll back—reverting what this switch placed back to its pre-switch state; if something happens after commit, the switch counts and only finalization is completed.
- Rollback touches only what this switch itself put in place, verifying before touching each file that it still matches what was just seen. If it recognizes a login written afterward by another program, it does not overwrite it; if ownership cannot be determined, it stops, keeps the journal, and leaves it to manual handling. There are several time windows where external changes cannot be detected; see "Limits of protection" under [Behavior Reference](REFERENCE.md#guarantees-during-account-switching).
- When stuck, use `agyswap recover` to inspect and resolve it manually: `--restore` restores the pre-switch state (done only when this switch is confirmed uncommitted, saving the current login aside first), and `--discard` keeps the current state and only removes the protection.

---

## 🏗 How It Works

On Linux without a desktop keyring, `agy` stores login information as files. `agyswap` reads and writes only the following four files as login files, which this documentation collectively calls "the live login" (or "live files"), meaning `agy`'s current login files:

- Token files (a valid login must have at least one of these): `~/.gemini/antigravity-cli/antigravity-oauth-token` (legacy login), `~/.gemini/antigravity-cli/antigravity-oauth-token-unified` (new-format login)
- Auxiliary files (their presence alone does not count as a login): `~/.gemini/antigravity-cli/antigravity-oauth-token-unified-session`, `~/.config/antigravity/credential-user-scope`

Switching accounts consists of placing the selected account's set of files back into the live files and removing any extra old files. Adding new accounts and checking quotas of unused accounts are performed by `agy` in an isolated temp directory without touching the live files. `agyswap` itself does not access the network; quota figures come from `agy usage --json`.

```
┌────────────────────────────────────────────────────────────────────────────────────┐
│  Terminal commands                     Background service agyswap-auto             │
│  agyswap save / add / use / list       (systemd user service)                      │
│        |                               Checks current quota each round;            │
│        v                               switches when running low                   │
│                                                  v                                 │
│  +------------------------------------------------------------------------------+  │
│  |                                  agyswap.py                                  |  │
│  |   write journal -> place target -> verify -> commit (roll back on failure)   |  │
│  +------------------------------------------------------------------------------+  │
│        ^                         ^                       |                         │
│        | place / remove          | store / load          | add & check others      │
│        v                         v                       v                         │
│  +--------------------+   +---------------------+   +---------------------------+  │
│  | Live login         |   | Account pool        |   | Isolated temp directory   |  │
│  | agy's current      |   | accounts.json       |   | agy logs in & checks      |  │
│  | login files        |   | one set per account |   | quota; live untouched     |  │
│  +--------------------+   +---------------------+   +---------------------------+  │
│        ^ reads login (loaded into memory; login files not checked again)           │
│  +-----------------------------------+   restart   +----------------------------+  │
│  | Shared background server          | <---------- | Follower: serverfollow.py  |  │
│  | agy-server (agy server run)       |             | Restarts on account change |  │
│  +-----------------------------------+             +----------------------------+  │
│        ^ agy --server (the agy() function in shell/agy.bash)                       │
│  Open interactive sessions: reconnect automatically after server restart,          │
│  continue the existing conversation, and use the new account                       │
└────────────────────────────────────────────────────────────────────────────────────┘
```

---

## 📋 System Requirements

| Dependency | Version | Notes |
|------------|---------|-------|
| Operating System | Linux | Environments without a desktop keyring where `agy` stores login information as files, such as servers accessed over SSH |
| Python | 3.11 or higher | Standard library only; no third-party packages required |
| agy (Antigravity CLI) | — | Installed and signed in. For verified versions and scope, see [Behavior Reference](REFERENCE.md#testing-and-verification-scope) |
| systemd user service | — | Used for background auto-switch and the shared background server; optional if you only switch accounts manually |
| bash | — | Required only for keeping open sessions following account switches: `agy-server.service` launches via `/bin/bash -lc`; `shell/agy.bash` attaches terminal `agy` commands to the shared background server and also uses `flock` and `timeout` |
| pytest | — | Required only for running tests |

---

## ⚡ Quick Start

> For complete installation steps, see [Installation and Deployment](DEPLOY.md); for day-to-day usage, see the [Usage Guide](USAGE.md). Prerequisite: `agy` is already installed and signed in to an account.

### 1. Installation

```bash
git clone https://github.com/xwteam/agyswap.git ~/agyswap
mkdir -p ~/.local/bin
ln -s ~/agyswap/agyswap.py ~/.local/bin/agyswap
agyswap -V        # Show version number; if it prints, installation succeeded
```

Cloning the repository to `~/agyswap` is the expected location, and the service files use this path. `~/.local/bin` must be in `PATH`.

### 2. Save the Current Account, Add a Second Account, and Switch

```bash
agyswap save      # Save the account currently signed in to agy into the account pool (checks quota once first to confirm it works)
agyswap add       # Log in to a second account in isolation without affecting the current account
agyswap list      # List the account pool and quotas; * marks the login that agy is currently using
agyswap use 2     # Switch to account 2; you can also specify a full email, an email fragment, or next
```

`agyswap add` displays a Google sign-in URL: open it in a browser, sign in to the account you want to add, paste the authorization code shown on the page (or the entire callback URL) back into the terminal and press Enter; when you see "已加入 邮箱" ("added <email>") or "已更新 邮箱" ("updated <email>"), it is in the pool. Before running `save` or switching accounts, close any already-open `agy` sessions: old sessions do not switch accounts automatically and may write the old account's login files back.

### 3. Install and Start the Auto-Switch Service, and View Logs

```bash
mkdir -p ~/.config/systemd/user
cp ~/agyswap/systemd/agyswap-auto.service ~/.config/systemd/user/
systemctl --user daemon-reload
systemctl --user enable --now agyswap-auto                 # Enable on user service startup and start immediately
TZ=Asia/Shanghai journalctl --user -u agyswap-auto -n 30   # View logs; displays timestamps in Beijing time (UTC+8) without changing the system time zone
```

The service file assumes the program is at `~/agyswap/agyswap.py` and `agy` is at `~/.local/bin/agy`. If your actual paths differ, edit `ExecStart` and `AGYSWAP_AGY` after copying, then run `daemon-reload`. To stop the service, run `systemctl --user stop agyswap-auto`.

---

## 🧭 Command Quick Reference

Running `agyswap` directly (or directly with `--cached`, `-r`, `--refresh`, or `--json`) is equivalent to `agyswap list`.

| Command | Alias | Arguments | Description |
|---|---|---|---|
| `agyswap -V` | `--version` | None | Show version number |
| `agyswap list` | `ls` | None / `-r` (`--refresh`) / `--cached` / `--json` | List the account pool and quotas |
| `agyswap save` | None | None | Verify that the current login works, then save it into the account pool |
| `agyswap add` | `login` | None / `--from <dir>` | Log in to a new account in isolation and add it to the pool, or import from an existing HOME directory |
| `agyswap use <target>` | `switch` | Index / full email / email fragment / `next` / `下一个` ("next one") | Switch to the specified account in the pool |
| `agyswap rm <target>` | `remove` | `-y` (`--yes`) | Remove an account from the pool; deletion itself does not touch the current `agy` login |
| `agyswap status` | None | None | View the current login, running `agy` processes, auto-switch status, and backups |
| `agyswap backups` | `backup` | None / `restore <target>` / `rm <target…>`, `rm --older <days>`, `rm --all` (optionally with `-y`, in which case indices are not allowed) | List, restore, and clean up logins saved aside (safekeeping copies, `replaced-*`) |
| `agyswap recover` | None | None / `--restore` / `--discard` | Inspect and finalize an incomplete switch |
| `agyswap pause` | None | `[minutes]` (1–43200) | Pause auto-switch; if minutes are omitted, remain paused until `resume` |
| `agyswap resume` | None | None | Resume auto-switch |
| `agyswap config` | None | `[key [value]]` | View all settings, view a single setting, or change a setting |
| `agyswap auto` | None | `[--once]` | Run the auto-switch loop (normally run by the background service); `--once` checks once only |

`save`, `add`, and `use` when actually switching accounts all verify the login and provide no flag to skip verification. To only view without checking or writing, use `agyswap list --cached`; `config` without a value also only reads settings, and `backups` without arguments only lists safekeeping copies and is likewise read-only. For the exact behavior and exit codes of each command, see [Behavior Reference](REFERENCE.md#commands).

---

## ⚙ Configuration Settings

View the current settings with `agyswap config`, and modify them with `agyswap config threshold 10`. Changes take effect on the next auto-switch cycle without restarting the service. Numeric settings accept integers only, and modified settings are stored in `config.json` in the data directory. If the configuration file cannot be read reliably, is malformed, contains duplicate keys, or has an invalid value for a known setting, auto-switch skips the cycle instead of falling back to default values. Unrecognized keys in the configuration file are ignored, so use `agyswap config` to change settings and do not edit the file by hand.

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

---

## 🖥 Keeping Open Sessions Following Account Switches

`agy` reads the login into memory and does not check the login files again, so after switching accounts, already-open sessions stay on the old account. The approach is to attach interactive sessions to agy's built-in shared background server (`agy server`) and restart this server after switching accounts. Each of the three components handles one part; see [Installation and Deployment](DEPLOY.md) for installation steps, and [Behavior Reference](REFERENCE.md#keeping-open-interactive-sessions-following-account-switches-shared-background-server) for when the follower acts and which environment variables can be tuned:

| Component | Role |
|---|---|
| `systemd/agy-server.service` | Runs `agy server run` under systemd. Records the account for this startup before launching, and waits until it is ready after startup. Not kept running all the time; starts only when an interactive session is opened. |
| `serverfollow.py watch` (the follower, kept running by `systemd/agy-server-follow.service`) | Checks every 5 seconds: when the current account reported by `agyswap list --cached --json` differs from the one recorded at this startup, restarts the server. Stops the server once no interactive session has been attached for 10 full minutes. |
| The `agy()` function in `shell/agy.bash` (added to `~/.bashrc`) | When you run common invocations in the terminal such as `agy`, `agy -c`, or `agy --model X`, starts the server first and then attaches with `agy --server`; if the server fails to start, fails to connect within a few seconds, or you pass arguments outside the allowlist, falls back to running standalone as usual. |

What happens to the UI when switching accounts:

- **Switching accounts while the UI is idle is seamless.** Normally, about 20 seconds after the switch, the server restarts, the UI reconnects on its own and continues the existing conversation, and subsequent requests draw from the new account's quota. Check the follower's logs to see whether the server restarted successfully.
- **If a turn happens to be running in the UI.** Background auto-switch waits for the turn to finish before switching, up to `turn_wait` seconds. On a manual `agyswap use`, when the wait limit is reached, or if a turn happens to start right after the final pre-switch check, that turn will still be interrupted (the UI displays `Interrupted`); after the server restarts, simply send "continue" in the UI, and the conversation content is all still there.
- **The follower also waits before restarting the server.** If a turn is running, it waits for it to finish, up to 120 seconds from when the new account is seen; if it is still unfinished when time is up, it restarts immediately.
- **Applies only to sessions attached to the background server via the `agy()` function.** Sessions started directly with `command agy`, or standalone sessions opened before the switch, keep using the old account and must be reopened. To temporarily bypass the background server, run `AGY_NO_SERVER=1 agy`.
- **When used as-is, `shell/agy.bash` passes `--dangerously-skip-permissions` to agy**, automatically approving all tool permission prompts. The installation command in [Installation and Deployment](DEPLOY.md) removes it by default; if you want full permissions, replace that line as explained there.

---

## ⚠ Important Notes

1. **Plaintext credentials.** `accounts.json`, `accounts.json.before-*`, `replaced-*.json`, `login-*`, `kept-iso-*`, `switch-journal.json`, `switch-journal.json.bad-*`, and isolated temporary directories may all contain refresh tokens. Do not upload them, sync them to cloud storage, put them in a code repository, or send them to others.
2. **Scope of use.** Intended only for switching among a few of your own accounts. Frequent account switching carries a risk of triggering Google's risk controls; by default, auto-switch waits 5 minutes after each round finishes before checking again, and waits at least 10 minutes after the last switch before considering another automatic switch.
3. **Old sessions do not switch accounts automatically.** An agy instance opened before a switch may continue using the old account and write back old files. Pause auto-switch first with `agyswap pause`, stop old sessions that may write login files, and then switch accounts or resume auto-switch with `agyswap resume`.
4. **Regular `list` is not a read-only command.** It queries the quota of the current managed account, and may refresh login files, update the account pool, or handle an unfinished switch. To view only cached data, use `agyswap list --cached`.
5. **agy started by systemd must have `SSH_CONNECTION` set.** agy only reads the new-format login file `antigravity-oauth-token-unified` in an environment that looks like an SSH session (with variables such as `SSH_CONNECTION`); without it, accounts with a new-format login always show "not signed in", while accounts using the legacy filename are unaffected. The repository's `agyswap-auto.service` and `agy-server.service` already include it; other long-running services that invoke agy must also add the same line.
6. **An interrupted switch may require manual resolution.** When it receives and handles a termination signal normally, the program tries to roll back an uncommitted switch; after a hard kill, power loss, or full system reboot, automatic rollback may not be possible. Run `agyswap recover` as prompted to inspect the situation, then after verifying choose `--restore` or `--discard`.
7. **Manage one set of login files with only one agyswap setup.** Do not let different HOME directories, different data directories, or older versions that do not honor the same lock manage it at the same time.
8. **Only verbatim messages printed directly by agy are recognized.** For both successful login and login expired or revoked, only the specific lines printed directly by agy 1.6.1 are recognized. If auto-switch behaves abnormally after an agy upgrade, run `agyswap pause` first, then run `agyswap status` to see what it reports.

For authentication environment restrictions, items to verify before upgrading, how to clean up backups, and other items, see [Behavior Reference](REFERENCE.md#notes).

---

## 🗂 Project Structure

```
agyswap/
├── agyswap.py                      # Main program (single file, standard library only)
├── serverfollow.py                 # Follower: record / wait-ready / watch subcommands
├── systemd/
│   ├── agyswap-auto.service        #   Background auto-switch (runs agyswap.py auto)
│   ├── agy-server.service          #   Shared background server (runs agy server run)
│   └── agy-server-follow.service   #   Follower (runs serverfollow.py watch)
├── shell/
│   └── agy.bash                    # agy() function, added to ~/.bashrc
├── tests/                          # pytest tests; fake_agy.py is the fake agy, fixtures/ holds historical versions of agyswap.py (test fixtures)
├── tools/                          # Mutation testing: mutate.py is the runner, mutations.py is the mutation list, plus an example list, sharding and fast-run scripts (including lookup table mut_killmap.json)
├── docs/
│   ├── PLAN-0.5.md                 # Design specification
│   └── zh-CN/ zh-TW/ en/ ja/ ko/   # Documentation in five languages (README / USAGE / REFERENCE / DEPLOY), with Simplified Chinese as the source of truth
├── .github/workflows/ci.yml        # CI: runs tests on Python 3.11, 3.12 and 3.13
└── CHANGELOG.md / LICENSE / README.md
```

---

## 🧪 Development and Testing

```bash
python3 -m pip install pytest
python3 -m pytest -q tests   # Runs with the fake agy in temporary directories without touching the live login
```

- **`tests/fake_agy.py`** is the fake `agy` used for tests, simulating only the few subcommands that `agyswap` invokes. Its precedence order when legacy and new-format login files coexist and the exact wording of some error outputs are assumptions that have not been individually verified against real `agy`.
- **`tools/mutate.py`** is the mutation testing runner: it breaks the target file one site at a time according to a list to verify whether tests catch it. Each mutation runs in a separate temporary copy that is deleted afterward. See `tools/mutations_example.py` for the list format; `tools/mutations.py` is agyswap's own list.
- The **Design Specification** is in [`docs/PLAN-0.5.md`](../PLAN-0.5.md): the switch journal format, the rollback decision table, and inherent limitations. Before modifying code, read the six rules listed in the file header of `agyswap.py`.

---

## 📚 Documentation

| Document | Contents |
|----------|----------|
| [Usage Guide](USAGE.md) | Day-to-day usage |
| [Behavior Reference](REFERENCE.md) | Exactly what it does and does not do for each command and in each situation |
| [Installation and Deployment](DEPLOY.md) | How to install, and how to install, start, and stop the background services |
| [Design Specification](../PLAN-0.5.md) | Internal design: the switch journal format and rollback decision table (Simplified Chinese only) |
| [Changelog](../../CHANGELOG.md) | Version history (Simplified Chinese only) |

---

## 📄 License

This project uses the [MIT License](../../LICENSE):

- **Allowed**: personal study, research, self-use, and derivative works
- **Required**: retain the copyright and license notice

This project is not affiliated with Google / Antigravity. Users assume all risks and must comply with the relevant terms of service.

---

## ⚠ Disclaimer

1. **Technical nature**: agyswap is a tool for switching `agy` login files locally. It is intended only for switching among a few of your own accounts; frequent account switching carries a risk of triggering Google's risk controls, and any resulting account risks and all consequences are solely the user's responsibility.
2. **No warranty**: This project is provided "as is", without any express or implied warranties, including but not limited to merchantability or fitness for a particular purpose. The developers are not responsible for account restrictions, login expiration or revocation, data loss, or any other damages arising from the use of this project.
3. **Data and privacy**: agyswap runs entirely locally, does not access the network itself, and does not collect or upload any data; signing in and checking quotas are both performed by invoking the local `agy`. Credentials are stored in plaintext in the local data directory; keep them safe and never disclose them.
4. **Compliance responsibility**: Users must ensure that their use complies with the laws and regulations of their jurisdiction and the relevant terms of service.
5. **Third-party services**: This project has no affiliation with or authorization from Google / Antigravity. The availability and behavior of `agy` and its services are the responsibility of its provider and are unrelated to this project.

---

<div align="center">
  <sub>Single-file Python program, standard library only | Account switcher for agy (Antigravity CLI)</sub>
</div>
