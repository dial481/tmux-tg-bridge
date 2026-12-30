# tmux-tg-bridge

Drive an entire fleet of CLI coding agents on your VPS from Telegram — **mobile, desktop, or web** — with **zero open ports**, **zero cloud relays**, **zero vendor logins on your personal devices**, and **zero third-party Python dependencies**.

Tested on Linux (`Python 3.10+`, `tmux`); code is POSIX-portable.

> **Security Warning:** Anyone who controls an authorized Telegram account in `TG_ALLOWED_USER_ID` can send instructions to your local `tmux` panes and execute actions or commands on this host as your Linux user. Protect your Telegram account with Two-Step Verification (2FA), lock down `~/.credentials/.telegram-bridge.env` (`chmod 600`), and review [SECURITY.md](SECURITY.md) before deploying.

---

## The Workflow This Is Built For

If you run a Linux VPS or workstation with enough horsepower to host multiple projects and coding agents simultaneously — each living in its own persistent `tmux` session, using whatever harness fits the job (**Antigravity (`agy`)**, **Pi**, **OpenCode**, **Codex**, **Claude Code**, **Aider** — note that raw interactive shells like `bash`/`zsh` are **blocked by default** unless you explicitly pass `--allow-shell` / `TG_BRIDGE_ALLOW_SHELL=1`) — you quickly hit the same problem:

- You don't want to squint at 80-column `tmux` panes in an iPhone SSH client.
- You don't want vendor-locked mobile apps or signing into work/Google/Anthropic accounts on personal devices.
- You **do** want one clean chat thread with your top-of-pyramid **chief-of-staff / `coordinator` agent**, plus instant slash-command reach into every specialist session running underneath.

```text
                        ┌──────────────────────────┐
                        │         Telegram         │
                        └────────────┬─────────────┘
                                     │ Outbound HTTPS long-poll only
                                     │ (zero open ports, zero webhooks)
                        ┌────────────▼─────────────┐
                        │      tmux-tg-bridge      │
                        └─────┬──────────────┬─────┘
                              │              │
              Plain chat      │              │  /ls, /peek, /to <sess> <msg>
            (auto-replies)    │              │     (auto-returns reply!)
                              ▼              ▼
    ┌───────────────────────────────┐   ┌──────────────────────────────────┐
    │        coordinator:0.0        │   │ Specialist tmux panes            │
    │ (default agent — any harness) │   │  • frontend:0.0     (AGY)        │
    └───────────────────────────────┘   │  • backend:0.0      (Pi)         │
                                        │  • database:0.0     (OpenCode)   │
                                        │  • workers:0.0      (Codex)      │
                                        │  • mobile:0.0       (Claude)     │
                                        └──────────────────────────────────┘
```

- **Plain text** goes straight to your default chat partner (for example `coordinator:0.0`, or any single agent if you don't use a PM). Every completed response streams back cleanly to Telegram — including background notifications when long jobs finish.
- **`/to <session> <message>`** pokes any other `tmux` pane directly **and automatically watches that pane until its reply settles, posting the reply back to your Telegram**.
- **`/ls`** lists every active `tmux` session/pane; **`/peek <session> [lines]`** grabs a live snapshot anytime while a specialist is working.
- **Harness-agnostic:** swap `agy`, `Pi`, `OpenCode`, `Codex`, or `Claude Code` freely without changing your phone workflow.

---

## Quickstart (3 minutes)

### 1. Create a private Telegram Bot & get your numeric ID
1. Message `@BotFather` in Telegram → `/newbot` → copy the bot token.
2. Message `@userinfobot` in Telegram → copy your numeric user ID.
3. Open your new bot in Telegram and tap **Start** (`/start`).

### 2. Save credentials with strict `0600` permissions
```bash
mkdir -p ~/.credentials
chmod 700 ~/.credentials
cat > ~/.credentials/.telegram-bridge.env <<'EOF'
TG_BOT_TOKEN=123456789:your-botfather-token
TG_ALLOWED_USER_ID=123456789
TG_BRIDGE_TARGET=coordinator:0.0
TG_BRIDGE_ADAPTER=agy
EOF
chmod 600 ~/.credentials/.telegram-bridge.env
```

*(Never commit real tokens. `TG_BRIDGE_TARGET` or `--target` is required — there is no hardcoded default pane. `tmux-tg-bridge` refuses credential files that are symlinks or readable by group/others.)*

### 3. Run in `tmux` (no install needed) — or install in a `venv` / `pipx`
```bash
# Option A: run directly from this checkout (Python 3.10+, zero dependencies)
git clone https://github.com/dial481/tmux-tg-bridge.git ~/projects/tmux-tg-bridge
tmux new-session -d -s tg-bridge "PYTHONPATH=~/projects/tmux-tg-bridge python3 -m tmux_tg_bridge"

# Option B: install cleanly into an isolated venv or pipx (PEP 668 safe on Ubuntu 24.04 / Debian 12+)
pipx install ~/projects/tmux-tg-bridge
tmux new-session -d -s tg-bridge "tmux-tg-bridge"
```

You'll get an online ping in Telegram immediately. Reply with anything — or try `/ls`.

---

## Key CLI & Environment Options

| CLI Flag | Env Variable | Default | Description |
|---|---|---|---|
| `--target` | `TG_BRIDGE_TARGET` | *(required)* | Default `tmux` target (`session`, `session:window`, or `session:window.pane`). |
| `--adapter` | `TG_BRIDGE_ADAPTER` | `agy` | Reply adapter: `agy`, `pi`, or `tmux`. |
| `--allow-shell` | `TG_BRIDGE_ALLOW_SHELL` | `0` (off) | Opt-in to allow forwarding messages to interactive shells (`bash`, `zsh`, `sh`, etc.). Blocked by default so an exited agent never executes plain chat as shell commands. |
| `--max-message-age` | `TG_BRIDGE_MAX_MESSAGE_AGE_S` | `120` | Skip incoming updates older than `N` seconds (prevents stale offline-queued messages from firing on reconnect; set `0` to disable, max `86400`). |
| `--idle-settle` | `TG_BRIDGE_IDLE_SETTLE_S` | `3.5` | Seconds of quiet pane output before `tmux` adapter / `/to` returns a reply (`0.5..120.0`). After the first settled reply, the watcher keeps listening for up to `90s` (capped by overall wait timeout) to catch multi-stage follow-up output across tool pauses, then disarms silently. Because screen scraping cannot see output after an even longer silent pause or outside normal scrollback, use `/peek <session>` if an agent finishes later. |
| `--attachments` | `TG_BRIDGE_ATTACHMENTS` | `0` (off) | Opt-in to enable two-way Telegram file attachments (`/get`, `/files`, `/cleanup`, incoming media). |
| `--auto-send` | `TG_BRIDGE_AUTO_SEND` | `0` (off) | Opt-in `[[send_file:<name>]]` auto-send (requires `--attachments`, `agy`/`pi` adapter, single user). |

See [.env.example](.env.example) for the complete list of configuration variables.

---

## Reply Adapters (`--adapter`)

Outbound reply capture is pluggable so your primary chat partner gets clean prose instead of raw terminal redraws:

| Adapter | Best for | How replies are captured |
|---|---|---|
| **`agy`** *(default)* | Google Antigravity CLI (`agy`) | O(1) binary byte-offset tail of `~/.gemini/antigravity-cli/brain/<conv>/.system_generated/logs/transcript.jsonl` (falling back to `transcript_full.jsonl` when `truncated_fields` includes `content`). Starts unbound on a fresh state (unless pinned via `--conv-id` or `/rebind`) and binds deterministically by matching the exact prompt Telegram sent (never hijacking unrelated projects). |
| **`pi`** | Pi Coding Agent | O(1) binary byte-offset tail with per-file offset tracking strictly scoped to the target pane's project session directory under `~/.pi/agent/sessions/` (or `--pi-session`-pinned file/dir), extracting assistant text blocks without replaying history. **Multi-agent note:** two Pi agents running in the same working directory share one session directory so their replies can mix — pin each bridge explicitly with `--pi-session` (`TG_BRIDGE_PI_SESSION_FILE`) in that setup. |
| **`tmux`** | **OpenCode, Codex, Claude Code, Aider, any TUI** | Universal pane-diff watcher: captures up to 800 scrollback lines after forwarding your prompt, filters echoed prompts (including status lines changing above the prompt), emits newly appeared lines verbatim (`parse_markdown=False`) once output stabilizes (`--idle-settle`, default `3.5s`), and keeps a `90s` follow-up watch window for multi-stage output before disarming silently. Also powers automatic replies on `/to <session> <msg>`. |

---

## Telegram Commands

On startup, `tmux-tg-bridge` automatically registers its active slash commands with Telegram (`setMyCommands`) so the `/` command autocomplete menu stays populated.

| Command | Action |
|---|---|
| *Any plain text* | Sent via sanitized bracketed paste (`tmux load-buffer` + `paste-buffer`) + Enter to your default target pane. Replies stream back automatically. |
| *Media message* (`document`, `photo`, `audio`, `voice`, `video`) | When `--attachments` (`TG_BRIDGE_ATTACHMENTS=1`) is enabled, downloads to `<state_dir>/inbox/` with a generated safe filename and forwards the saved path + sanitized caption to the default pane. |
| `/ls` | List all active `tmux` sessions and panes with their running command. |
| `/peek <session> [lines]` | Capture the last `N` (default `35`, range `5..120`) ANSI-stripped lines of any `tmux` pane verbatim. |
| `/to <session> <message>` | Send a prompt to another `tmux` pane **and automatically return its reply** once the pane finishes responding. |
| `/rebind [id_or_path]` | Rebind `agy` or `pi` adapter to the latest conversation/session (or a specific ID / prefix / `.jsonl` path inside the sessions root). |
| `/get <filename>` | Stream a staged file from `<state_dir>/outbox/<filename>` back to the requesting Telegram chat (requires `--attachments`). |
| `/files` | Read-only listing of files in `inbox/` and `outbox/` with size, age, quota usage, and free disk space (requires `--attachments`). |
| `/cleanup [inbox\|outbox\|all]` | Immediately prune stored attachments in `inbox` (default), `outbox`, or `all` (requires `--attachments`). |
| `/status` | Show bridge version, default target, adapter cursor, attachment usage, active `/to` watchers, and uptime. |
| `/help` | Show command summary. |

---

## Two-Way Attachments (Opt-In)

File transfers are **disabled by default**. Enable them explicitly with `--attachments` or `TG_BRIDGE_ATTACHMENTS=1`:

```bash
tmux new-session -d -s tg-bridge "tmux-tg-bridge --attachments"
```

- **Incoming (Telegram → agent):** Documents, photos (largest resolution), audio, voice notes, and videos from authorized users are streamed atomically into disk-backed `<state_dir>/inbox/` (`0700` dir, `0600` files) under a generated `<timestamp>_<random><safe_ext>` name (never trusting Telegram's original filename). The saved path and sanitized caption are forwarded to the default target pane, followed immediately by a 1-line plain-text receipt (`📎 Saved <kind> (<size>) -> forwarded to <target>`). Captions are never executed as bridge slash commands.
- **Outgoing (agent → Telegram):**
  - **Manual `/get <filename>`:** Have your agent write or copy a file into `<state_dir>/outbox/` (flat basenames only, e.g. `report.pdf`), then send `/get report.pdf` from Telegram. The file is verified via a pinned directory descriptor (`O_NOFOLLOW | O_NONBLOCK` + `fstat()`) and streamed exclusively to the requesting chat — inline via `sendPhoto` for verified PNG/JPEG/WebP images (`<= 10 MiB`, with single same-fd `sendDocument` fallback on photo-format rejection), or via `sendDocument` for all other files.
  - **Optional `--auto-send` (`TG_BRIDGE_AUTO_SEND=1`):** Separately opt-in, requiring `--attachments`, a structured primary adapter (`--adapter agy` or `--adapter pi`), and exactly **one** authorized user in `TG_ALLOWED_USER_ID`. When a complete final primary reply contains a standalone column-zero `[[send_file:<filename>]]` line outside fenced code blocks (up to `4` deduplicated files per reply), the bridge strips the directive line(s), sends the reply text, commits the adapter cursor, and streams each staged `outbox/` file automatically. Raw `tmux` adapters and `/to` watchers never trigger auto-send.
- **Built-in limits & defaults:**
  - `--max-in-mb` / `TG_BRIDGE_MAX_IN_MB`: `16` MiB default (hard ceiling `20` MiB)
  - `--max-out-mb` / `TG_BRIDGE_MAX_OUT_MB`: `32` MiB default (hard ceiling `50` MiB)
  - `--max-inbox-mb` / `TG_BRIDGE_MAX_INBOX_MB`: `128` MiB default aggregate across `inbox/` (max `64` files; expired and oldest files evicted after download succeeds)
  - `outbox/` quota: `128` MiB / `64` files (expired and oldest overflow files pruned on startup and hourly idle ticks using arrival `ctime`)
  - `--min-free-mb` / `TG_BRIDGE_MIN_FREE_MB`: `2048` MiB (`2 GiB`) minimum free filesystem floor checked via `statvfs` before and during downloads
  - `--attachment-ttl-hours` / `TG_BRIDGE_ATTACHMENT_TTL_HOURS`: `24` hours default TTL for `inbox/` and `outbox/` (swept on startup and hourly when idle; `/files` is strictly read-only)
  - Transfers are serialized (`1` concurrent transfer) and streamed in 64 KiB chunks without buffering whole files in RAM.

---

## One-way alerts (`notify`)

Send stateless, one-shot Telegram alerts from cron jobs, scripts, or agent hooks — without requiring `TG_BRIDGE_TARGET`, a running `tmux` server, or acquiring the daemon lock:

```bash
# Headless / scheduled blocker alert (broadcasts to TG_ALLOWED_USER_ID)
tmux-tg-bridge notify --source billing "login expired on X"

# Tmux-backed alert (validates target syntax and appends a /peek or /to hint)
tmux-tg-bridge notify --source review --tmux work:0.0 "waiting on approval"
```

Pipe multi-line messages over stdin (`--stdin` or `-`, capped at `32 KiB`), narrow delivery to one allowlisted user with `--chat-id <id>`, bound each HTTP attempt with `--timeout <sec>`, or preview formatting without network calls using `--dry-run`:

```bash
# Example: harness Notification hook (e.g., Claude Code)
jq -r '(.message // "") | if length > 0 then . else "needs attention" end' \
  | tmux-tg-bridge notify --source claude-hook --stdin
```

*(`--timeout` applies per HTTP attempt — retries, multiple recipients, message chunking, and Telegram HTTP 429 `retry_after` waits can extend total wall time. For synchronous hooks that must never block the agent, background the call or wrap it with `timeout` and append `|| true`.)*

`notify` is intentionally a minimal one-way alert channel: per-harness permission-prompt scraping and remote tap-to-approve buttons are out of scope (pair alerts with `--tmux <target>` and use `/peek` or `/to` when you want to inspect or reply).

---

## Running as a `systemd --user` Service

Copy [contrib/tmux-tg-bridge.service](contrib/tmux-tg-bridge.service) into `~/.config/systemd/user/` and enable lingering so the service starts automatically at boot even without an active login session:

```bash
mkdir -p ~/.config/systemd/user
cp contrib/tmux-tg-bridge.service ~/.config/systemd/user/
loginctl enable-linger "$USER"
systemctl --user daemon-reload
systemctl --user enable --now tmux-tg-bridge
```

Notes:
- **Boot-before-network resilience:** `tmux-tg-bridge` retries Telegram `getMe` with exponential backoff at startup, so it recovers automatically if systemd starts the service before networking is up.
- **`PrivateTmp=true` is intentionally omitted** because `tmux` stores its default Unix socket at `/tmp/tmux-<uid>/default`.

---

## Security & Multi-User Notes

- **Zero listening ports:** outbound HTTPS polling (`api.telegram.org`) only, with 3xx redirects blocked on all API and file calls.
- **Fail-closed private-DM allowlist:** only integer `from.id == chat.id` in `TG_ALLOWED_USER_ID` with `chat.type == "private"` are accepted. Strangers, groups, and channels are silently dropped with zero replies.
- **Interactive shell guard:** forwarding to raw shells (`sh`, `bash`, `zsh`, `fish`, etc.) is refused by default unless `--allow-shell` / `TG_BRIDGE_ALLOW_SHELL=1` is explicitly enabled. **Limits:** the guard inspects local foreground processes on the pane's TTY only, so it cannot detect a remote interactive shell running inside an `ssh` session; it only blocks interactive shells — not other interactive REPL prompts such as `python` or `psql`; and allowing non-interactive shell-led agent launches (e.g. `cd /proj && agent` or `#!/bin/sh` wrappers) relies on Linux `/proc` inspection, so those wrapper/shell launches are refused by default on macOS (pass `--allow-shell` on macOS if launching agents through a shell wrapper).
- **Stale offline-message guard:** updates older than `--max-message-age` (default `120s`) are skipped with a coalesced summary notice instead of executing hours later after a reconnect.
- **Multi-user note:** if you list multiple comma-separated IDs in `TG_ALLOWED_USER_ID`, all listed users share the same primary agent session and receive broadcast replies from the default target.
- **Paste hygiene:** control characters (`\x00-\x08`, `\x0b-\x1f`, `\x7f-\x9f`) and bracketed-paste breakouts (`\x1b[200~`/`\x1b[201~`/`\x9b201~`) are stripped before pasting.
- **Do not send secrets over Telegram:** Bot API messages are TLS-encrypted in transit, not end-to-end encrypted like Secret Chats.

Read [SECURITY.md](SECURITY.md) for the full threat model and vulnerability reporting instructions.

---

## Development & Tests

```bash
python3 -W error::ResourceWarning -m unittest discover -s tests -v
```

MIT License — see [LICENSE](LICENSE).
