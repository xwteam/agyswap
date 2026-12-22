# agyswap Installation and Deployment

📖 [简体中文](../zh-CN/DEPLOY.md) | [繁體中文](../zh-TW/DEPLOY.md) | [English](DEPLOY.md) | [日本語](../ja/DEPLOY.md) | [한국어](../ko/DEPLOY.md)

> agyswap's own messages are in Simplified Chinese. Quoted messages and Chinese arguments are kept verbatim, with a translation in parentheses.

This document explains how to install `agyswap`, how to start the background auto-switch service, how to keep open sessions following account switches, and how to upgrade and uninstall. For day-to-day usage after installation, see the [Usage Guide](USAGE.md); for **exactly** what each command does, the [Behavior Reference](REFERENCE.md) is authoritative.

[Prerequisites](#prerequisites) · [Installing agyswap](#installing-agyswap) · [Building the Account Pool](#building-the-account-pool) · [Auto-Switch Service](#auto-switch-service) · [Keeping Open Sessions Following Account Switches (Optional)](#keeping-open-sessions-following-account-switches-optional) · [Other Long-Running Services That Invoke agy](#other-long-running-services-that-invoke-agy) · [Upgrading](#upgrading) · [Uninstalling](#uninstalling) · [Where Data Is Stored](#where-data-is-stored)

> [!WARNING]
> The account pool (where `agyswap` stores each account's login files) and various backups contain **plaintext credentials** and may include refresh tokens. Do not upload the data directory (default `~/.local/share/agyswap/`), sync it to cloud storage, put it in a code repository, or send it to others.
> `agyswap` is intended only for switching among a few of your own accounts; frequent account switching carries a risk of triggering Google's risk controls. This project is not affiliated with Google / Antigravity.

## Prerequisites

| Dependency | Requirement | Notes |
|------|------|------|
| Operating System | Linux | Environments without a desktop keyring where `agy` stores login information as files, such as servers accessed over SSH |
| Python | 3.11 or higher | Standard library only; no third-party packages required. Service files use `/usr/bin/python3` |
| agy (Antigravity CLI) | Installed and signed in | Service files use `~/.local/bin/agy`. For verified versions and scope, see [Behavior Reference](REFERENCE.md#testing-and-verification-scope) |
| git | — | Used for cloning and upgrading the repository |
| systemd user service | — | Used for background auto-switch and the "keeping open sessions following account switches" setup; optional if you only switch accounts manually. `RestartSteps` and `RestartMaxDelaySec` in `agy-server.service`, which gradually lengthen retry intervals, require systemd 254 or higher; older versions ignore those two lines and retry at a fixed 3-second interval |
| bash | — | Required only for the "keeping open sessions following account switches" setup: `agy-server.service` launches via `/bin/bash -lc`, and `shell/agy.bash` also uses `flock` and `timeout` |

Confirm two things before getting started:

- **`agy` is already installed and signed in to an account.** Run `agy login --status`; if it directly prints `Signed in as <email>`, it is signed in.
- **`agy` stores login information as files.** `agyswap` reads and writes only four files under `~/.gemini/antigravity-cli/` and `~/.config/antigravity/` as login files (for the full list, see [Behavior Reference · How It Works](REFERENCE.md#how-it-works)). If `~/.gemini/antigravity-cli/` contains `antigravity-oauth-token` or `antigravity-oauth-token-unified` after signing in, you are in this kind of environment; environments where logins are not stored in files cannot be used.

```bash
python3 --version                # Requires 3.11 or higher
agy login --status               # Should show Signed in as <email>
ls ~/.gemini/antigravity-cli/    # Should contain the token file mentioned above
```

> [!NOTE]
> `agyswap` supports only default file authentication and default configuration locations. `HOME` must be a non-empty absolute path; if the environment sets variables that change the authentication method or redirect configuration directories (such as `AGY_ADC_AUTH` or `GEMINI_HOME`), it refuses to run. For the complete list, see "Authentication environment restrictions" and "Configuration path redirection protection" under [Behavior Reference · Notes](REFERENCE.md#notes).

## Installing agyswap

```bash
git clone https://github.com/xwteam/agyswap.git ~/agyswap
mkdir -p ~/.local/bin
ln -s ~/agyswap/agyswap.py ~/.local/bin/agyswap
agyswap -V        # Show version number; if it prints, installation succeeded
```

- **Cloning the repository to `~/agyswap` is the expected location**, and all three service files use this path. You can place it elsewhere, in which case you will need to update the paths in the service files when installing the services later.
- **`~/.local/bin` must be in `PATH`.** If `agyswap -V` reports command not found, add `export PATH="$HOME/.local/bin:$PATH"` to `~/.bashrc`, open a new terminal, and try again.
- **How `agyswap` finds `agy`**: it checks the `AGYSWAP_AGY` environment variable first, then looks for `agy` in `PATH`, and finally tries `~/.local/bin/agy`; if none of these is found, it reports "找不到 agy 程序" ("agy executable not found").
- Nothing else needs to be installed: `agyswap.py` is a single-file program using only the standard library.

## Building the Account Pool

```bash
agyswap save      # Save the account currently signed in to agy into the account pool (checks quota once first to confirm it works)
agyswap add       # Log in to a second account in isolation without affecting the current account
agyswap list      # List the account pool and quotas; * marks the login that agy is currently using
```

Before running `save`, close any already-open `agy` sessions. `add` displays a Google sign-in URL; sign in in a browser and paste the authorization code back into the terminal. Auto-switch requires at least 2 accounts in the pool to work. For what you will see at each step and how to import from another HOME directory, see [Usage Guide · First-Time Setup](USAGE.md#first-time-setup).

## Auto-Switch Service

The background service `agyswap-auto` is a systemd user service that runs `agyswap auto`: it checks the current account's quota periodically and switches to the account with the most remaining quota when the current one is running low. You can skip this section if you only switch accounts manually. Before leaving it running unattended long-term, first read "Limits of protection" under [Behavior Reference](REFERENCE.md#guarantees-during-account-switching) and the [Notes](REFERENCE.md#notes) section, in particular: old sessions opened before an account switch may write the old login back.

### Installing and Starting

If the repository is not at `~/agyswap`, or `agy` is not at `~/.local/bin/agy`, read [What to Change If Your Paths Differ](#what-to-change-if-your-paths-differ) below first: edit the service file after copying, then run the last two lines.

```bash
mkdir -p ~/.config/systemd/user
cp ~/agyswap/systemd/agyswap-auto.service ~/.config/systemd/user/
systemctl --user daemon-reload
systemctl --user enable --now agyswap-auto      # Enable on user service startup and start immediately
```

Thresholds, intervals, and other settings are changed with `agyswap config` and take effect on the next cycle without restarting the service. For available settings, see [Behavior Reference · Configuration Settings](REFERENCE.md#configuration-settings).

### What to Change If Your Paths Differ

The service file assumes the program is at `~/agyswap/agyswap.py` and `agy` is at `~/.local/bin/agy`. If your actual paths differ, edit these two lines in `~/.config/systemd/user/agyswap-auto.service` after copying, then run `daemon-reload`:

```ini
# Where agy is located
Environment=AGYSWAP_AGY=%h/.local/bin/agy
# Which Python to use and where the program is located
ExecStart=/usr/bin/python3 %h/agyswap/agyswap.py auto
```

`%h` is systemd syntax representing your HOME directory.

### Viewing Logs and Stopping

```bash
TZ=Asia/Shanghai journalctl --user -u agyswap-auto -n 30   # Last 30 lines; displays timestamps in Beijing time (UTC+8) without changing the system time zone
agyswap status                                             # One line starts with "自动切换服务：在运行" ("auto-switch service: running")
systemctl --user stop agyswap-auto                         # Stop
systemctl --user disable --now agyswap-auto                # Stop and disable starting automatically with the user service
```

- **Times in the log message body are in Beijing time (UTC+8)**, for example `[12-22 11:11:38 北京时间] you@example.com 剩 62%，够用` ("[12-22 11:11:38 Beijing time] you@example.com has 62% remaining, enough"). The timestamps that `journalctl` itself prepends to each line depend on the time zone used when viewing them, which is why `TZ=Asia/Shanghai` is placed before the command.
- On startup, it writes a line `agyswap <版本号> auto 启动` ("agyswap <version> auto started"). Afterward, when the status has not changed, it reports again roughly once per hour rather than logging every cycle. For how to read each cycle's log output, see [Usage Guide · Viewing Logs](USAGE.md#viewing-logs).
- If you only want to stop it from switching accounts temporarily, use `agyswap pause` and `agyswap resume` instead of stopping the service.
- **Only one `agyswap auto` instance can run per data directory.** Running `agyswap auto` manually (including `--once`) while the service is running reports "已经有一个 agyswap auto 在跑了" ("an agyswap auto is already running").

### Keeping It Running When Nobody Is Logged In

By default, systemd user services follow login sessions: once the user's last session exits, user services are stopped; after a machine reboot, they also wait until the user logs in before starting. To keep `agyswap-auto` running on a server when nobody is logged in, enable linger for this user:

```bash
loginctl enable-linger "$USER"          # Prepend sudo if it reports insufficient permissions
loginctl show-user "$USER" -p Linger    # Showing Linger=yes means it is enabled
```

### SSH_CONNECTION in the Service Files

`agyswap-auto.service` contains this line (`agy-server.service` has it too)—do not delete it:

```ini
Environment="SSH_CONNECTION=127.0.0.1 0 127.0.0.1 22"
```

`agy` reads the new-format login file `antigravity-oauth-token-unified` only in an environment that looks like an SSH session (any of `SSH_CONNECTION`, `SSH_CLIENT`, or `SSH_TTY` is non-empty, or `AGY_CLI_FORCE_FILE_TOKEN_STORAGE=1` is set). Services started by systemd do not have these variables, so accounts with a new-format login are treated as logged out ("not signed in") inside the service, and auto-switch cannot switch to them; accounts using the legacy filename are unaffected. This line supplies the same environment for the service so that `agy` inside the service and `agy` over SSH in a terminal see the same login. Do not replace it with `AGY_CLI_FORCE_FILE_TOKEN_STORAGE`: when that variable is non-empty, `agyswap` refuses to run.

## Keeping Open Sessions Following Account Switches (Optional)

`agy` reads the login into memory and does not check the login files again, so after switching accounts, already-open sessions keep using the old account. The repository includes three components to solve this: sessions attach to agy's built-in shared background server (`agy server`), and restarting that server after switching accounts makes the UI reconnect on its own, continue the existing conversation, and switch to the new account. If you do not need this, skip this entire section; it does not affect manual switching or auto-switch.

| Component | What It Is |
|------|--------|
| `systemd/agy-server.service` | Shared background server: runs `agy server run` under systemd. Not kept running all the time; starts only when a UI is opened, so there is no need to `enable` it |
| `systemd/agy-server-follow.service` | Follower: runs `serverfollow.py watch` continuously; restarts the server above when it detects an account switch, and stops it once no UI has been attached for 10 full minutes |
| `shell/agy.bash` | The `agy()` function, added to `~/.bashrc`: when you start `agy` in a terminal using common invocations (`agy`, `agy -c`, `agy --model X`, and similar), starts the server first and then attaches with `agy --server`; if attaching fails, or if you pass arguments outside the allowlist (`-p`, `--add-dir`, `--sandbox`, …), falls back to running standalone as usual |

### Installation

> [!WARNING]
> **When used as-is, the function in `shell/agy.bash` passes `--dangerously-skip-permissions` to `agy`: all tool permission requests are automatically approved.** The installation commands below remove this flag by default; replace the last line as described below only if you genuinely want full permissions.

```bash
mkdir -p ~/.config/systemd/user
cp ~/agyswap/systemd/agy-server.service ~/agyswap/systemd/agy-server-follow.service ~/.config/systemd/user/
systemctl --user daemon-reload
systemctl --user enable --now agy-server-follow.service
sed '/^ *command agy/s/ --dangerously-skip-permissions//' ~/agyswap/shell/agy.bash >> ~/.bashrc   # Add the function to ~/.bashrc (removing the full-permissions flag); takes effect in newly opened terminals
```

The `sed` command on the last line removes only the full-permissions flag from the two `command agy …` lines and leaves everything else untouched (the comment at the top of the function still says "默认全权限" ("full permissions by default"), so go by the actual command). If you genuinely want full permissions (all tool permission requests automatically approved), replace the last line with the line below:

```bash
cat ~/agyswap/shell/agy.bash >> ~/.bashrc
```

- If `~/.bashrc` already has an `agy()` function, replace it with this one rather than keeping both.
- If the repository or `agy` is not at the default location, do not proceed right after copying the service files—update these lines to your actual paths first before continuing: `ExecStartPre` and `ExecStartPost` in `agy-server.service` and `ExecStart` in `agy-server-follow.service` assume `~/agyswap/serverfollow.py`; `ExecStart` and `ExecStop` in `agy-server.service` assume `~/.local/bin/agy`. The follower itself also uses `~/.local/bin/agy` by default when invoking `agy`; to change it, add `Environment=AGY_FOLLOW_AGY=<actual-path>` to both service files.

### Verification

```bash
systemctl --user status agy-server agy-server-follow
TZ=Asia/Shanghai journalctl --user -u agy-server-follow -n 20
```

- The follower (`agy-server-follow`) should be `active (running)`. Right after installation, the log contains a line like `[12-22 11:11:38 北京时间] 跟班启动：每 5 秒看一次，…` ("[12-22 11:11:38 Beijing time] follower started: checking every 5 seconds, …"); times in the log message body are likewise in Beijing time (UTC+8).
- It is normal for `agy-server` to be `inactive` when no UI is open. Open a new terminal and type `agy`, then check again—it should now be `active (running)`.
- When switching accounts while a UI is attached, the follower log shows "账号换了…" ("account changed…") followed by "后台服务已重启，开着的界面会自动重连并改用 …" ("background server restarted; open sessions will reconnect automatically and switch to …"). When the UI is idle, under normal circumstances it takes about 20 seconds from the account switch to the server restart.

### Temporarily Bypassing or Turning Everything Off

```bash
AGY_NO_SERVER=1 agy     # Do not attach to the shared background server this time; run standalone (if you kept the full-permissions flag during installation, it is still added)
command agy             # Bypass the agy() function and run the agy binary directly: neither attaches nor passes any arguments added by the function
systemctl --user disable --now agy-server-follow agy-server   # Turn everything off; then delete that function from ~/.bashrc (takes effect in newly opened terminals)
```

- **Do not run `agy server start` / `stop` / `restart` manually.** The server is managed by systemd, and one started manually is invisible to the follower. To restart it, use `systemctl --user restart agy-server`; if you stop it yourself with `systemctl --user stop agy-server`, the follower will not bring it back up.
- Only sessions attached to the background server via the `agy()` function follow account switches. For day-to-day usage and what you will see in the UI during a switch, see the [Usage Guide](USAGE.md#keeping-open-sessions-following-account-switches); for when the follower acts, see the [Behavior Reference](REFERENCE.md#keeping-open-interactive-sessions-following-account-switches-shared-background-server).

### Environment Variables

All follower settings live in environment variables, written in `Environment=` lines in the service files. The first seven items in the table below are in seconds: if unset, not a number, or smaller than the minimum (0 where no minimum is noted), the default value is used. The last two items are paths.

| Environment Variable | Default | Meaning |
|----------|--------|------|
| `AGY_FOLLOW_POLL` | `5` | How often to check (minimum 1) |
| `AGY_FOLLOW_SETTLE` | `10` | How long a new account must be observed continuously before acting |
| `AGY_FOLLOW_MAX_WAIT` | `120` | From when a new account is seen, maximum time to wait for a running turn (the round currently executing in the UI) |
| `AGY_FOLLOW_IDLE_STOP` | `600` | How long with no UI attached before stopping the server; `0` = do not auto-stop |
| `AGY_FOLLOW_MIN_GAP` | `30` | Minimum interval between two restarts; doubles on consecutive failures, up to 32x (16 minutes at the default value) |
| `AGY_FOLLOW_READY_WAIT` | `20` | Maximum time to wait for the server to become ready after startup (minimum 1) |
| `AGY_FOLLOW_RECORD_WAIT` | `20` | If an unfinished account switch is encountered before startup, maximum time to wait for it; if time runs out, do not start this time |
| `AGY_FOLLOW_AGY` | `~/.local/bin/agy` | Which `agy` the follower invokes (used to query `agy server status`) |
| `AGY_FOLLOW_AGYSWAP` | The `agyswap.py` placed alongside `serverfollow.py` | Which `agyswap` the follower invokes; to use a different entry point, set this to the path of an executable file |

The first five items are used by `serverfollow.py watch` and go in `agy-server-follow.service`; `AGY_FOLLOW_READY_WAIT` and `AGY_FOLLOW_RECORD_WAIT` are used by the pre-startup and post-startup steps and go in `agy-server.service`; `AGY_FOLLOW_AGY` and `AGY_FOLLOW_AGYSWAP` go in both files. After editing, run `systemctl --user daemon-reload`, then `systemctl --user restart agy-server-follow`; changes written in `agy-server.service` take effect the next time it starts.

## Other Long-Running Services That Invoke agy

Any other long-running services of your own that invoke `agy` also need [the same line](#ssh_connection-in-the-service-files), otherwise they will stop working after switching to an account with a new-format login. Add it using a systemd drop-in (supplementary configuration placed in a `<service>.service.d/` directory) without modifying the original service file:

```bash
mkdir -p ~/.config/systemd/user/YOUR_SERVICE.service.d
cat > ~/.config/systemd/user/YOUR_SERVICE.service.d/ssh-connection.conf <<'EOF'
[Service]
Environment="SSH_CONNECTION=127.0.0.1 0 127.0.0.1 22"
EOF
systemctl --user daemon-reload
systemctl --user restart YOUR_SERVICE.service
```

- You can also run `systemctl --user edit YOUR_SERVICE.service` and enter those two lines starting with `[Service]` in the editor that opens. System-level services (without `--user`) work the same way, with the drop-in directory at `/etc/systemd/system/YOUR_SERVICE.service.d/`.
- Use `SSH_CONNECTION` consistently. `AGY_CLI_FORCE_FILE_TOKEN_STORAGE=1` has the same effect on `agy`, but when that variable is non-empty, `agyswap` refuses to run.

## Upgrading

Complete the four steps below before touching the repository:

1. **Read the notes for the new release in the [Changelog](../../CHANGELOG.md) and the upgrade items under [Behavior Reference · Notes](REFERENCE.md#notes)**: "Verify both copies of a login even when upgrading from the previous 0.5 release", "Upgrading from 0.3 / 0.4", and "Manage one set of login files with only one agyswap setup" (do not run old and new versions mixed together).
2. **Stop the running auto-switch service** (only needed if installed), and end old `agy` sessions that may write login files: `systemctl --user stop agyswap-auto`.
3. **Run `agyswap status` using the old version currently installed and read its output**: if it reports an unfinished switch, finalize it first using the old version's own method (for versions with a `recover` command, use `agyswap recover`). Checking the exit code alone is not enough; the exit code may still be 0 even when there is an unfinished switch. If you cannot verify this clearly, do not upgrade yet.
4. **Back up the data directory** (default `~/.local/share/agyswap/`). The backup contains plaintext credentials and must likewise be safeguarded as credentials.

Then update the repository:

```bash
git -C ~/agyswap pull
agyswap -V        # Confirm the version
```

- **`git pull` updates only the files in the repository.** The service files under `~/.config/systemd/user/` and the `agy()` function in `~/.bashrc` were copied over originally and will not change automatically. When the changelog notes changes to them, merge those changes into the copies you installed. For service files: you can simply copy a service file over again only if the installed copy has never been modified; if it has been modified (paths, `Environment=`, or anything else), compare the files and merge the changes so you do not overwrite your own settings, and run `systemctl --user daemon-reload` after making the changes. For the `agy()` function: first remove the old function from `~/.bashrc`, then put it back using the same installation method you used originally (the default method is the `sed` line that removes the full-permissions flag), so your permission settings do not change. For example, the repository's service files began including the `SSH_CONNECTION` line in 0.5.1, so upgrading from an earlier version requires updating `agyswap-auto.service`. If you have not installed the services, you do not need to install them.
- **Finally, start back up only the services that were originally running**: if auto-switch was running before the upgrade, run `systemctl --user start agyswap-auto`; then, if you installed the "keeping open sessions following account switches" setup, run `systemctl --user try-restart agy-server-follow` (it will not start the service if it was not already running).
- **If the account pool needs to be migrated** (the format version has changed, or the pool contains data that the new version needs to move), before writing back for the first time, the new version first backs up the old pool to `accounts.json.before-<version>-*` in the data directory; delete it manually only after confirming the upgrade succeeded. You cannot count on this automatic backup being there, so do not skip step 4's backup.
- If auto-switch behaves abnormally after `agy` itself is upgraded, run `agyswap pause` first, then run `agyswap status` to see what it reports.

## Uninstalling

Stop the services first, verify the state, and then remove files. Proceed step by step; do not copy and run the whole block at once.

```bash
# 1. Stop and disable services (list only those you installed; if you did not install "keeping open sessions following account switches", list only agyswap-auto)
systemctl --user disable --now agyswap-auto agy-server-follow agy-server

# 2. Check status after stopping the services
agyswap status
```

Read the output from step 2 and confirm two things before continuing: there is no unfinished switch (if there is, finalize it with `agyswap recover` first); and the account currently signed in is the one you want to keep (if not, switch to it with `agyswap use N` first). Stop the services before checking so that auto-switch does not switch accounts again after you check.

```bash
# 3. Remove service files: only the ones you originally copied from this repository. Do not remove any you never installed, or a same-named file you wrote yourself
rm -f ~/.config/systemd/user/agyswap-auto.service          # if you installed the auto-switch service
rm -f ~/.config/systemd/user/agy-server.service \
      ~/.config/systemd/user/agy-server-follow.service     # if you installed "keeping open sessions following account switches"
systemctl --user daemon-reload

# 4. Use an editor to delete that function from ~/.bashrc (from the "# agy 启动函数" ("# agy launcher function") comment line to the end of the agy() function)

# 5. Remove the symlink (first run ls -l ~/.local/bin/agyswap and confirm it is still the symlink pointing to agyswap.py in the repository)
rm ~/.local/bin/agyswap
```

Steps 1, 3, 4, and 5 do not themselves sign you out of `agy` or delete login files or the data directory. If you run `agyswap recover` or `agyswap use` yourself after step 2, those commands will modify the login files according to their own rules.

**It is up to you whether to delete entire directories such as the repository directory and the data directory; `agyswap` has no command to delete them for you, and no ready-to-run deletion command is provided here. Confirm each item below before deleting anything; if you are unsure about even one item, leave the directory in place for now:**

- **The directory you intend to delete is used only by `agyswap` and contains nothing else you want to keep.** With the default layout, the repository directory is `~/agyswap` and the data directory is `~/.local/share/agyswap/`; both contain only items belonging to `agyswap`. If you have used `AGYSWAP_DIR` or `XDG_DATA_HOME`, the data directory may be shared with another program or may be inside the repository directory.
- **The real locations of the data directory and the two login directories are neither the directory you intend to delete nor anywhere inside it.** Run each of `readlink -e ~/.agyswap.data`, `readlink -e ~/.agyswap.auth`, and `readlink -e ~/.agyswap.config` once, and compare the paths they output against the directory you intend to delete. If any command reports an error or produces no output, treat this check as unconfirmed.
- **The paths to the login files and the data directory do not pass through the directory you intend to delete.** If the path to the real location of `~/.gemini/antigravity-cli`, `~/.config/antigravity`, or the data directory goes through any symlinks, none of those intervening symlinks can be inside the directory you intend to delete either.
- **The data directory contains plaintext credentials.** If you keep it, you can continue using it if you reinstall later, but you must keep safeguarding it as credentials; if you delete it, the logins of other accounts in the pool and all backups are gone, and you will have to sign in again to use those accounts later.

The following are items `agyswap` leaves elsewhere. Removing the services, function, and command entry point (steps 1, 3, 4, and 5) does not touch them:

- **Management files created by `agyswap` outside the data directory** are all symlinks or lock files, not login files:
  - Under HOME: `~/.agyswap.data` (pointing to the data directory), `~/.agyswap.auth` and `~/.agyswap.config` (pointing to the real directories of `~/.gemini/antigravity-cli` and `~/.config/antigravity`), and `~/.agyswap.lock` (lock file);
  - Inside the auth and config directories: `~/.gemini/antigravity-cli/.agyswap.owner` and `~/.config/antigravity/.agyswap.owner` (pointing to `~/.agyswap.lock`);
  - There is also `.agyswap.home` inside the data directory (pointing back to HOME), which is handled together with the data directory.

  Delete them only when you are sure you will no longer use `agyswap`; leave them untouched if you plan to keep using it—the [Behavior Reference](REFERENCE.md#files-in-the-data-directory) explicitly states not to delete these markers to silence error messages. If the program has ever exited abnormally, `.agyswap-tmp-*` temporary files may also remain in the auth and config directories; treat them as plaintext credentials.
- **`agy`'s login.** Removing the services, function, and command entry point does not in itself sign you out of `agy` or delete login files; if you have deleted neither the login files nor the paths to them, `agy` continues using whichever account was signed in at the moment of uninstallation.

## Where Data Is Stored

The default data directory is `~/.local/share/agyswap/` (directory permissions `0700`), which holds the account pool, switch journal (the record written before touching login files during a switch), pause marker, settings, and various backups. If `AGYSWAP_DIR` is set, that directory is used; if `AGYSWAP_DIR` is not set but `XDG_DATA_HOME` is set, `agyswap/` beneath it is used.

- The CLI and background services must use the same data directory, or operations are rejected. If you use a custom directory, add the same `Environment=` line to every service file you installed (for example, `Environment=AGYSWAP_DIR=<your-dir>`).
- A single HOME can use only one data directory, and a single data directory can belong to only one HOME; there is no command to migrate directories automatically.
- For the purpose of each file, who cleans it up, and how to migrate, see [Behavior Reference · Files in the Data Directory](REFERENCE.md#files-in-the-data-directory).

## Getting Help

- See [USAGE.md](USAGE.md) for day-to-day usage
- See [REFERENCE.md](REFERENCE.md) for the exact behavior of each command
- See [README.md](../../README.md) for a project overview
- Open an issue: [GitHub Issues](https://github.com/xwteam/agyswap/issues)
