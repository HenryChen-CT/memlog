# memlog Capabilities & Command Reference

English | [中文](reference.md) | [Back to README](../README.en.md)

This reference covers memlog's CLI commands, structured JSON feed, MCP tools, optional sources (Jira, Murmur, QQ, deja-vu, Ollama), and release upgrade/migration details.

---

## 1. Common CLI Commands

`memlog` is not added to `PATH` by default. Run `.venv/bin/memlog` inside the install directory, or `source .venv/bin/activate` first.

| Command | Purpose |
|---|---|
| `memlog doctor` | Check collection, search, agent wiring (MCP / hooks), and environment health |
| `memlog install` / `memlog uninstall` | Wire memlog into / out of installed Claude Code, Cursor, and Codex |
| `memlog install-service` / `memlog uninstall-service` | Install or remove the background auto-start service (macOS LaunchAgent / Windows Scheduled Task) |
| `memlog ui [--port 18421] [--no-open] [--window]` | Start the zero-dependency local Web console (binds to `127.0.0.1:18421` by default, auto-increments if busy); `--window` opens it as a standalone app window |
| `memlog tray [--open]` / `memlog tray --install` / `memlog tray --uninstall` | Windows tray icon: status, refresh, pause, open the console; enable or remove start at sign-in (macOS uses the native menu bar) |
| `memlog status` | Show last success / failure and health status per source |
| `memlog source <name> on\|off` | Enable or disable a source plugin |
| `memlog once <name>` | Run one immediate collection cycle for a source (e.g. `memlog once slack`) |
| `memlog setting quiet_hours*` | Configure local-timezone quiet hours throttling (off by default; suggested `22:00–08:00`) |
| `memlog pause 1h` / `memlog resume` | Pause or resume all collection (`15m` / `1h` / `forever`) |
| `memlog unread` | List unread messages (same as MCP `get_unread`) |
| `memlog usage` | Report MCP call counts, empty-search rate, and hook injections |
| `memlog update check\|apply\|rollback\|notice` | Check, apply, roll back official release updates, or inspect/dismiss update notices |
| `memlog forget …` | Permanently delete stored data for a source, conversation, or time range |

---

## 2. Structured JSON CLI (for Apps & Scripts)

External tools and upper-layer apps should call these read-only JSON commands rather than opening SQLite directly (implemented in `memlog/feed.py` and `memlog/glossary.py`):

| Command | Output |
|---|---|
| `memlog search "<query>" [--source ...]` | Hybrid keyword + local vector search (same engine as MCP `search_memory`) |
| `memlog topic PRJ-104` | All events linked to a ticket key (including `direct` / `thread` match type) |
| `memlog events [--source ...] [--since ...]` | Filter raw events by source, conversation, person, or time range |
| `memlog conversations` | List tracked conversations and recent activity |
| `memlog person slack U123` | Resolve an account to its confirmed person and all linked accounts |
| `memlog refs` | Extract configured ticket keys from text |
| `memlog read-state` | Per-conversation read positions and unread lower bounds |
| `memlog refresh` | Ask the background core to poll now and wait for completion |
| `memlog glossary` | Extract recent frequent terms and active colleague names `{terms, people}` for ASR correction (no raw chat text returned) |

---

## 3. MCP Tools (stdio)

`memlog mcp` exposes these tools to any MCP-capable client:

- **Search & Trace**: `search_memory`, `get_topic`, `get_context`, `get_ticket`
- **Read by Person / Conversation / Day**: `get_person`, `get_messages`, `get_day`, `list_conversations`
- **Unread & Pending**: `get_unread`, `get_todo`
- **People Linking, Feedback & Refresh**: `link_person`, `list_people`, `mark_result`, `refresh_sources`

Every result carries source attribution: `[source · conversation · sender · local time]`.

---

## 4. Freshness & Adaptive Scheduling (v0.3.0)

memlog is built on local scheduled polling — it does not promise instant real-time sync for every source:

- **Scheduled polling**: built-in plugins run on their `manifest.toml` intervals (e.g. AI sessions `300s`, Murmur `300s`, Slack / QQ full polls `900s`, Jira `1800s`).
- **Adaptive partial refresh (optional acceleration)**:
  - `qqdb`: the core watches local DB/WAL file changes (`[adaptive.watch]`), triggering fast partial runs for text while full runs backfill image OCR idempotently.
  - `slack`: uses lightweight probing (`[adaptive.probe]`, default `90s`) to run targeted incremental fetches for active channels/threads; hot probes pause automatically during quiet hours while full polls remain as fallback.
- **On-demand refresh**: ask your agent to call `refresh_sources` or run `memlog refresh` before querying recent messages.

---

## 5. Data Paths & Optional Sources

### Local Storage Paths
- **Database & state**:
  - macOS: `~/Library/Application Support/memlog/`
  - Windows: `%LOCALAPPDATA%\memlog\` (falls back to `%USERPROFILE%\AppData\Local\memlog\`)
  - Override with `MEMLOG_HOME`.
- **Whitelist & plain Markdown**: `~/memlog-vault/` (`%USERPROFILE%\memlog-vault\` on Windows; override with `MEMLOG_VAULT`) — a plain folder, no specific note app required.

### Slack (Optional — Unofficial Integration)
The Slack plugin decrypts the local Slack desktop login cookie via Keychain to obtain a session token (cached in `state/slack/tokens.json`, mode `0600`). To enable:

```bash
.venv/bin/memlog source slack on
.venv/bin/memlog once slack   # click "Always Allow" on the first Keychain prompt
```

To limit collection to specific workspaces, set `[slack] workspaces = ["name or team id or domain"]` in `config.toml`.

### Jira (Optional)
Add `[jira]` credentials in `~/Library/Application Support/memlog/config.toml` to collect the last 30 days of ticket status changes and comments, and enable live `get_ticket` lookups (or skip it if you already use a Jira MCP). See [AGENT_INSTALL.md](../AGENT_INSTALL.md#可选jira默认不采).

### Azure Pipelines (Optional — Release Records)
Configure `[azure-pipelines]` in `config.toml` (the token only needs Build → Read) to record each pipeline run per environment (e.g. QA / UAT) with its result, deployment stages, and commit messages, linked by ticket key and kept for 90 days. Environments are mapped from branches or tags. See [AGENT_INSTALL.md](../AGENT_INSTALL.md#可选azure-pipelines发布记录默认不采).

### Murmur (Optional — Meeting Recording & Local Transcription)
[Murmur](https://github.com/HenryChen-CT/murmur) is a standalone macOS menu bar recorder with local transcription. **With participant consent**, enable the `murmur` plugin per [AGENT_INSTALL.md](../AGENT_INSTALL.md#可选murmur) to search transcripts and meeting notes alongside chats. Murmur can also call `memlog glossary` for local ASR term correction.

### deja-vu (Optional — Cross-Tool Code & Error Session History)
memlog focuses on people, decisions, and work context; pair it with [deja-vu](https://github.com/vshulcz/deja-vu) to index code/error history across coding tools and let `get_context("session:<id>")` open session summaries:

```bash
brew install vshulcz/tap/deja-vu
```

> ⚠️ Official Homebrew has an unrelated `deja` package (zsh completion). **Always use the tapped command above**, not `brew install deja`. memlog keeps a separate ~80MB index; everything works without it.

### Ollama Local Semantic Search (Optional)
Install [Ollama](https://ollama.com) and pull `bge-m3` to enable local hybrid keyword + vector search without data leaving your Mac. Without Ollama, memlog falls back cleanly to keyword search.

### QQ Local Encrypted Store (Optional, At Your Own Risk)

`plugins/qqdb` reads the SQLCipher-encrypted QQ desktop chat store (`nt_msg.db`) and incrementally imports whitelisted groups/DMs. Read carefully before enabling:

- **Unofficial and possibly against QQ's terms of service.** Any QQ update may change paths, encryption, or parameters and break it. Use at your own risk.
- **Key capture must be run by you**: `plugins/qqdb/get_key.py` quits QQ, opens a copy for QR login, saves the database key to Keychain (`memlog-qq-db-key`), and verifies decryption without modifying `/Applications/QQ.app`. If an agent declines to run key capture, run step 2 yourself in Terminal.
- **Decryption parameters are hard-coded** for QQ 7.0.2 (53644) in `plugins/qqdb/db.py`; other versions may require manual tuning.
- **No plaintext on disk**: the private mirror stays encrypted; decryption and whitelist filtering happen in memory.
- Optional offline Apple Vision image OCR (no network, no LLM): `zsh sensors/build.sh image_ocr`; without it, images stay as `[图片]`.

```bash
# 1) Dependencies (an agent can run this)
brew install sqlcipher
PKG_CONFIG_PATH=/opt/homebrew/opt/sqlcipher/lib/pkgconfig .venv/bin/pip install -e '.[sqlcipher]'

# 2) Capture key (run yourself; quits QQ and opens a copy for QR login)
.venv/bin/python plugins/qqdb/get_key.py
# Read-only status check:
.venv/bin/python plugins/qqdb/get_key.py --check

# 3) Enable and poll once, then tick QQ conversations in the whitelist
.venv/bin/memlog source qqdb on
.venv/bin/memlog once qqdb
```

Run `.venv/bin/memlog doctor` to verify "QQ database key" and "image text recognition"; click "Always Allow" on the first Keychain prompt. WeChat is not bundled in this repository.

---

## 6. Official Release Updates & Safe Migration

- **One-click updates (Release archives only)**: `memlog-<version>.tar.gz` from [GitHub Releases](https://github.com/HenryChen-CT/memlog/releases) ships with `update-manifest.json`, enabling updates and rollbacks via the menu bar gear menu ("Check for Updates") or `.venv/bin/memlog update check / apply / rollback`.
- **Git checkout boundary**: on macOS, `git clone` directories are intentionally blocked from auto-updates (to avoid dirty working trees); update git checkouts with `git pull`. On Windows, source installs can update from the tray ("检查更新") or with `memlog update check / apply`: it only fast-forwards to the official `main`, stops on local edits, local commits, another branch or changed dependencies, and reverts automatically if the new core does not start. `update rollback` is not available on Windows.
- **Migrating from a legacy or git install (do not overwrite)**:
  1. Extract the latest `memlog-<version>.tar.gz` into a **new standalone directory** and copy any custom plugins (`plugins/<custom>/`) if needed.
  2. In the new directory, create `.venv`, run `zsh sensors/build.sh keychain menubar`, `.venv/bin/memlog install-launchd`, and `.venv/bin/memlog install` (your database and settings in `~/Library/Application Support/memlog` and `~/memlog-vault` are preserved automatically).
  3. Run `.venv/bin/memlog doctor` to confirm no ❌, then keep or remove the old directory.

---

## 7. Legacy Diagrams & Guides

- Agent install flow diagram (automated vs. user-action steps): [install.en.svg](diagrams/install.en.svg)
- Full agent installation & troubleshooting guide: [AGENT_INSTALL.md](../AGENT_INSTALL.md)
- Canonical plugin author guide: [plugin-author-guide.md](plugin-author-guide.md)
- Minimal runnable plugin example: [examples/minimal-plugin/](examples/minimal-plugin/)
- Coding-agent plugin authoring skill: [skills/memlog-plugin-author/SKILL.md](skills/memlog-plugin-author/SKILL.md)
