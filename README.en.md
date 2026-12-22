# memlog

English | [中文](README.md)

Collects your work chats, meeting transcripts, tickets, and agent sessions into a local SQLite store, and exposes them to coding agents (Claude Code, Cursor, Codex) over MCP and hooks so they can look up raw context by person, topic, ticket, or day.

> "What was that thing Dana said on Slack last time?" "Why was PRJ-104 decided this way?" "What did we agree on in today's meeting?" "Which messages haven't I read yet?"
> Coding agents can't answer these on their own because the answers live in chats and meetings. memlog turns them into local, source-attributed memory your agent can query anytime.

**macOS only** (background jobs use launchd, credentials use the macOS Keychain).

## Why memlog

- **Zero token cost for collection and search**: background polling, indexing, and optional semantic search all run locally on your Mac. memlog itself calls no cloud LLM — no background summarization and no ongoing token burn. Tokens are only spent when you actually ask your agent a question.
- **Data stays local by default**: everything is stored in local SQLite; semantic search uses local [Ollama](https://ollama.com) (`bge-m3`), and falls back cleanly to keyword search without Ollama.
- **Plugin-first, easy to extend**: every data source is just `plugins/<name>/manifest.toml` + a script printing JSON lines. You can ask your coding agent to write a new plugin for internal tools, email, notes, or other chat sources without touching the core.
- **Built for how people actually look things up**: query by person, conversation time range, day overview, ticket auto-injection, or Slack unread state — every result includes `source · conversation · sender · time`.
- **Whitelist-controlled**: only messages that @-mention you are collected by default; channels and DMs are collected only after you tick them, and you can pause collection or permanently forget any history at any time.

## What it does

| Part | Purpose |
|---|---|
| **Multi-source collection** | Runs enabled plugins on a schedule and writes to local SQLite. Ships with `claude-session` and `cursor-session` (enabled by default on fresh installs, collecting Claude Code and Cursor sessions), `slack` (opt-in, multi-workspace), `jira`, `qqdb` (opt-in, at your own risk), and `murmur` (opt-in, meeting transcripts and notes). |
| **Hybrid search** | Keyword + optional local vector search (Ollama `bge-m3`). Every result carries its attribution: `source · conversation · sender · time`. |
| **MCP tools** | Exposes `search_memory`, `get_person`, `get_messages`, `get_day`, `get_topic`, `get_ticket`, `get_todo`, `get_unread`, `get_context`, `list_conversations`, `refresh_sources`, `link_person`, and more. |
| **Proactive injection (hook)** | Mentioning a ticket key in your agent automatically injects related chat context (configured via `[refs] prefixes` in `config.toml` or Jira). |
| **One-command wiring** | `memlog install` registers the MCP server and hooks for Claude Code, Cursor, and Codex; `memlog uninstall` removes them. |
| **Menu bar & whitelist** | Minimal native menu bar panel for source health, source toggles, retry, pause/resume, alert notifications, quick search, and per-source inline scope controls (all / related / off / block, plus `@me` exception); whitelist is also synced to `~/memlog-vault/memlog/白名单.md`. |

## Everyday usage

Once wired into your agent, just ask in plain language — no need to memorize tool names:

- **Recall what someone said**: `"What did Dana talk to me about on Slack recently?"` (uses `get_person` / `get_messages` to read raw messages instead of guessing keywords)
- **Trace a decision or ticket**: `"Why was PRJ-104 decided this way? List the relevant discussions."` (hook injection + `get_topic` / `search_memory`)
- **Daily / weekly recap**: `"Summarize the discussions and decisions I was part of yesterday."` (`get_day`)
- **Check unread or pending replies**: `"What messages haven't I read yet, and do any need my reply?"` (`get_unread` / `get_todo`)
- **Pull latest before answering**: `"Refresh Slack and check what everyone is discussing right now."` (`refresh_sources`)
- **Search offline meetings with [Murmur](https://github.com/HenryChen-CT/murmur)**: `"Pull the decisions from today's review recording and compare them against the ticket description."`

## Architecture & adding your own sources

![memlog architecture](docs/diagrams/architecture.en.svg)

A background core process starts each plugin on its timer and reads the JSON lines it prints. Every event passes the whitelist before being written to local SQLite. Each agent talks to the store through a local stdio MCP server, and the hook injects related context when you mention a ticket key. Everything runs locally; memlog itself calls no cloud LLM.

### Plugin format

All built-in sources use the same plugin contract:

```text
plugins/<source-name>/
├── manifest.toml   # declares name, interval, timeout, whitelist mode, etc.
└── plugin.py       # any executable script printing JSON lines (events / cursors / deletes)
```

- **Plugin Author Guide**: see [`docs/plugin-author-guide.md`](docs/plugin-author-guide.md) for the canonical protocol, whitelist/cursor rules, sleep-wake and retry contracts, and acceptance checklist.
- **Minimal runnable example**: [`docs/examples/minimal-plugin/`](docs/examples/minimal-plugin/) (not auto-enabled; runs in an isolated temporary sandbox; verified by contract tests in `tests/test_plugin_author_example.py`).
- **Agent Skill**: [`docs/skills/memlog-plugin-author/SKILL.md`](docs/skills/memlog-plugin-author/SKILL.md) (guides coding agents to read the canonical guide, ask scoping questions, implement, and verify; agents can read this path directly, or you can optionally copy it into `.claude/skills/memlog-plugin-author/SKILL.md` — `.claude/` is left unmanaged by memlog's updater).

You can simply tell your coding agent:

> Read `docs/skills/memlog-plugin-author/SKILL.md` and `docs/plugin-author-guide.md`, write a memlog plugin for `<your data source>`, and verify it against the acceptance checklist with isolated tests.

## Where the data goes

- **Stays on your Mac**: SQLite lives in `~/Library/Application Support/memlog/`, and the local whitelist/Markdown files live in `~/memlog-vault/` (override with `MEMLOG_HOME` and `MEMLOG_VAULT`). `~/memlog-vault/` is a plain folder you can open or edit with any text or Markdown editor — no specific note app required.
- **Local semantic search**: runs `bge-m3` via local [Ollama](https://ollama.com) and never leaves your machine; falls back to keyword search if Ollama is not installed.
- **No background cloud LLM**: no automatic summarizing or classification. Summarizing happens only when your agent reads raw context during a conversation, at which point the retrieved text goes to that agent's model.

## About the Slack login method (please read)

The Slack plugin **reads the login cookie stored locally by the Slack desktop app** (decrypting it with the Keychain key) and exchanges it for a session token to call the Slack API. This avoids installing a Slack App in your workspace, but:

- this is **not an officially supported Slack integration**, and Slack may change the mechanism at any time;
- the cookie is used only in memory; the resulting token is cached in `state/slack/tokens.json` (mode `0600`).

To limit collection to specific workspaces, set `[slack] workspaces = ["name or team id or domain"]` in `config.toml`.

## Install

### Option 1: Official Release archive (recommended, supports one-click updates)

Download the latest `memlog-<version>.tar.gz` (which includes the verified `update-manifest.json`) from [GitHub Releases](https://github.com/HenryChen-CT/memlog/releases), verify it against `SHA256SUMS.txt`, and extract it into a **new standalone directory** (do not overwrite an existing installation directory):

```bash
tar -xzf memlog-<version>.tar.gz && cd memlog-<version>
```

> **Scope note**: If no Release has been published yet, or if you plan to modify the source code locally, use `git clone` below. Git checkouts are intentionally blocked from one-click auto-updates (to avoid leaving a permanently dirty working tree); update git checkouts with `git pull`.

Once extracted, either let your agent install it or run the manual steps below:

#### Let your agent install it (recommended)

1. Open Claude Code, Cursor, or Codex inside the extracted release directory (or cloned repo).
2. Tell it:

   > This directory is memlog. Read `AGENTS.md` and install it on this Mac for me.

3. It reads [AGENTS.md](AGENTS.md) and follows [AGENT_INSTALL.md](AGENT_INSTALL.md) step by step, verifying each step itself (the guide is in Chinese; agents can follow it in any language). Wiring is handled by `memlog install` rather than hand-editing config files. The agent pauses whenever you need to act in person (Keychain "Always Allow", picking channels and backfill window, confirming hooks in Codex).

![How an agent installs memlog](docs/diagrams/install.en.svg)

The top row is what the agent runs; the bottom row is where it waits for you.

#### Manual install

```bash
# Official Release archive (enables one-click updates): extract memlog-<version>.tar.gz and cd into it
# If no Release exists yet or for source development: git clone https://github.com/HenryChen-CT/memlog.git && cd memlog
python3.12 -m venv .venv && .venv/bin/pip install -e .
zsh sensors/build.sh keychain menubar                 # build the Keychain reader and menu bar app
.venv/bin/memlog source slack on                      # enable Slack (fresh installs only enable agent sessions by default: claude-session / cursor-session)
.venv/bin/memlog once slack                           # first Slack poll: click "Always Allow" on the Keychain prompt
.venv/bin/memlog install-launchd                      # start the background core and menu bar app
.venv/bin/memlog install                              # wire into Claude Code / Cursor / Codex (MCP + hooks)
```

Wait a minute or two, tick the channels you want in `~/memlog-vault/memlog/白名单.md` (or in the menu bar panel's Whitelist tab), and run `.venv/bin/memlog doctor` — no ❌ means you're set. See [AGENT_INSTALL.md](AGENT_INSTALL.md) for history backfill, troubleshooting, and optional components (Jira, Ollama, Murmur, deja).

### Safely migrating from a legacy or git install (without overwriting)

If you previously installed from `git clone` or an older build without `update-manifest.json`, do not extract the new archive over your existing directory:

1. Extract `memlog-<version>.tar.gz` into a **new standalone directory**, and copy any custom plugins (`plugins/<custom>/`) from your old directory if needed.
2. Inside the new directory, create `.venv`, run `zsh sensors/build.sh keychain menubar`, `.venv/bin/memlog install-launchd`, and `.venv/bin/memlog install` (your database and settings in `~/Library/Application Support/memlog` and `~/memlog-vault` are preserved automatically).
3. Run `.venv/bin/memlog doctor` to verify everything is healthy. Keep or remove the old directory once confirmed; future updates can then run via the menu bar gear menu ("Check for Updates") or `.venv/bin/memlog update`.

## Common commands

`memlog` is not added to PATH: run `.venv/bin/memlog` inside the repo directory, or `source .venv/bin/activate` first.

| Command | Purpose |
|---|---|
| `memlog doctor` | Check collection, search, and agent wiring in one go |
| `memlog install` / `memlog uninstall` | Wire memlog into / out of Claude Code, Cursor, and Codex |
| `memlog status` | Last success / failure of each source |
| `memlog source <name> on\|off` | Enable or disable a source plugin |
| `memlog once <name>` | Run one collection cycle for a source (e.g. `memlog once slack`) |
| `memlog unread` | List unread messages (same as MCP `get_unread`) |
| `memlog person slack U123` | Who an account is: the confirmed person and all their accounts across sources (JSON, for other programs) |
| `memlog refs` / `events` / `conversations` / `read-state` / `refresh` | Ticket keys in a text, messages by filter, conversations, read positions, collect a round now (JSON, for other programs; see `memlog/feed.py`) |
| `memlog usage` | Report MCP call counts, empty-search rate, and hook injections |
| `memlog pause 1h` / `memlog resume` | Pause / resume all collection |
| `memlog update check` / `apply` / `rollback` / `notice` | Check, apply, roll back official OSS one-click updates or inspect/dismiss cross-process update results (backs up first; blocks on local modifications; the menu bar gear "Check for Updates" opens a standalone native update window with live stages and results) |
| `memlog forget …` | Permanently delete data for a source / conversation / time range |

## Optional sources & companion tools

- **Jira**: add `[jira]` credentials in `config.toml` to collect the last 30 days of ticket status changes and comments, and enable live `get_ticket` lookups (or skip it if you already use a Jira MCP).
- **[Murmur](https://github.com/HenryChen-CT/murmur)**: standalone macOS menu bar recorder with local transcription. With participant consent, enable the `murmur` plugin to search meeting transcripts and AI notes alongside your chats. See [setup](AGENT_INSTALL.md#可选murmur).
- **[deja-vu](https://github.com/vshulcz/deja-vu)**: memlog handles "people and events" (chats, meetings, tickets); `deja-vu` indexes code/error history across Claude Code, Codex, and Cursor, and lets `get_context("session:<id>")` open any session summary:

  ```bash
  brew install vshulcz/tap/deja-vu
  ```

  > ⚠️ Official Homebrew has an unrelated `deja` package (zsh completion) that takes the same command name. **Always use the tapped command above**, not `brew install deja`. memlog keeps a separate ~80MB index so it does not lock-contend with your own deja; everything works fine without it.

- **QQ (local store, at your own risk)**: see below. WeChat is not bundled.

### Optional: QQ (reads the local store, at your own risk)

`plugins/qqdb` reads the encrypted QQ desktop chat store (`nt_msg.db`, SQLCipher-encrypted) and incrementally collects the groups / DMs you tick. Read carefully before enabling:

- **Unofficial and possibly against QQ's terms of service.** Any QQ update may change paths, encryption, or decryption parameters and break it. Use at your own risk.
- **Key capture must be run by you**: `plugins/qqdb/get_key.py` quits QQ, opens a copy for QR login, saves the database key to Keychain (`memlog-qq-db-key`), and verifies decryption without modifying `/Applications/QQ.app`. Requires Xcode CLT and macOS QQ desktop. If an agent declines to run key capture, run step 2 yourself in the terminal.
- **Decryption parameters are hard-coded** for QQ 7.0.2 (53644) in `plugins/qqdb/db.py`; other versions may need tuning.
- **No plaintext on disk**: the private mirror stays encrypted; decryption and whitelist filtering happen in memory.
- Optional local image OCR via Apple Vision (offline, no LLM): `zsh sensors/build.sh image_ocr`; without it, images stay as `[图片]`.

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

Run `.venv/bin/memlog doctor` to check "QQ database key" and "image text recognition"; click "Always Allow" on the first Keychain prompt.

## Development

```bash
.venv/bin/pip install pytest
.venv/bin/pytest -q
```

Code comments are in Chinese. Keep test data fictional — no real names, channel names, or ticket keys in tests or comments.

This repo is published in batches from the author's working copy. Issues and PRs are welcome; PRs are merged into the working copy by hand and appear in the next release.

## License

MIT
