# memlog

English | [中文](README.md)

Collects your work Slack chats and your Claude Code agent sessions into one local store, so agents like Claude Code, Cursor and Codex can look things up by person, topic, ticket, or day.

> "What was that thing Dana said on Slack last time?" "Why was PRJ-104 decided that way?" "Which messages haven't I read yet?"
> An agent can't answer these on its own, because the answers are in your chat history. memlog turns chat history into memory an agent can query.

**macOS only** (background jobs use launchd, Slack login uses the Keychain).

## What it does

| Part | Purpose |
|---|---|
| **Collection** | Every 15 minutes in the background, pulls Slack (the channels and DMs you tick, plus messages that @-mention you anywhere) and collects your Claude Code agent sessions. Jira is optional (see below). Everything is stored in a local SQLite database. |
| **Search** | Hybrid keyword + semantic search (optional, local embedding model). Every result carries its source: source · conversation · sender · time. |
| **MCP server** | Gives the agent tools such as `search_memory`, `get_person`, `get_messages`, `get_topic`, `get_day`, `get_todo`, `get_unread`. |
| **Unread** | `get_unread` lists the messages you have not read yet, using the read position the Slack client itself keeps. It checks live when asked. |
| **Proactive injection (hook)** | When you mention a ticket number to the agent, the related chat text is automatically added to the context (recognise ticket keys by setting `[refs] prefixes` in `config.toml`, or by enabling Jira). |
| **Agent wiring** | One command, `memlog install`, registers the MCP server and hooks with the Claude Code, Cursor and Codex on your machine; `memlog uninstall` removes them. |
| **Menu bar** | A panel with source status, unread messages, the whitelist and settings, plus one-click pause / resume of collection. |
| **Whitelist** | A single Markdown file where you tick each conversation as "skip / all / relevant to me". By default only messages that @-mention you are collected; everything else is collected only after you tick it. |

## Architecture

![memlog architecture](docs/diagrams/architecture.en.svg)

A background core process starts each plugin on a timer and reads the JSON lines it prints. Every message passes the whitelist first, and only what is allowed is written to the local SQLite store. On the agent side, each agent starts its own MCP server, which reads that store directly; the hook adds the related chat text to the context when you mention a ticket key. Everything inside the frame runs on your Mac, and raw chat text leaves the machine only if you turn on LLM classification.

## Where the data goes

- **Everything stays on your machine by default**: the database is in `~/Library/Application Support/memlog/`, and the whitelist and other files are in `~/memlog-vault/` (change them with the environment variables `MEMLOG_HOME` and `MEMLOG_VAULT`).
- **Semantic search** runs `bge-m3` on local [Ollama](https://ollama.com) and does not leave your machine. It works without Ollama, falling back to keyword search.
- **Cloud LLM classification is off by default**, see the next section.

## Cloud LLM (optional, off by default)

When turned on, memlog sends the **raw chat text** of each hour to the LLM you choose once an hour, and asks it to decide which ticket / topic each message belongs to and which messages you have already replied to. Search results then carry this classification, and `get_topic` and `get_todo` become more accurate. With it off, collection and search work normally.

Turn it on:

```bash
memlog setting summary on      # off: memlog setting summary off
```

Choose which model to use (one of five), either on the Settings page of the menu bar panel or in `~/Library/Application Support/memlog/config.toml`:

```toml
[llm]
provider = "claude-code"   # via local `claude -p`, uses the Claude Code login, no separate key needed (default)
# provider = "copilot"     # via the local GitHub Copilot CLI (`copilot -p`), uses your logged-in Copilot account
# provider = "deepseek"    # DeepSeek or any OpenAI-compatible endpoint; store the key in the Keychain with `memlog llm-key deepseek`
# provider = "anthropic"   # call the Anthropic API directly
# provider = "vertex"      # via Google Cloud Vertex AI

[summary]
model = "claude-opus-5-5"  # the model for the Claude providers; use "claude-sonnet-5-5" to save money

[deepseek]                 # when provider = "deepseek"; change base_url to use another OpenAI-compatible endpoint
# base_url = "https://api.deepseek.com"

[anthropic]                # when provider = "anthropic"; if unset, reads ANTHROPIC_API_KEY
# api_key = "sk-ant-..."

[vertex]                   # when provider = "vertex"; if unset, reads ANTHROPIC_VERTEX_PROJECT_ID / CLOUD_ML_REGION
# project = "my-gcp-project"
# region = "global"
```

- **What gets sent**: each hour, the raw text of the new messages (with sender, conversation name, time), plus the list of recent topics. Sources listed in `[summary] local_only_sources` are searched locally only and are not sent.
- **Rough cost**: estimated from the author's actual usage, about 1000 Slack messages and 67 hours with messages per week: Opus 5.5 is about **$2 / week**, Sonnet 5.5 about **$1 / week**. More messages cost more, roughly in proportion.
- After configuring, run `memlog llm-test` to send one sentence. Consecutive call failures are reported in the menu bar and in notifications, and do not affect collection.

## About the Slack login method (please read)

The Slack plugin **reads the login cookie stored locally by the Slack desktop app** (the decryption key comes from the Keychain) and uses it to get a session token for calling the Slack API. This avoids installing a Slack App in your workspace, but:

- this is **not an officially supported way to integrate with Slack**, and Slack may change the mechanism and break it at any time;
- the cookie is used only in memory; the token obtained is cached in `state/slack/tokens.json` (permissions 0600).

To collect only some workspaces: set `[slack] workspaces = ["name or team id or domain"]` in `config.toml`.

## Optional: deja (agent session history)

memlog handles "people and events" (chats, tickets); the history of code and errors is left to [deja-vu](https://github.com/vshulcz/deja-vu), which indexes your past sessions in Claude Code, Codex, and Cursor. memlog already collects your Claude Code agent sessions, so its search results include them. deja adds sessions from the other tools (Codex, Cursor, …) and lets `get_context("session:<id>")` open any session by its id. To search session content across tools, use deja's own tools (`deja install --auto` wires it into your agents).

```bash
brew install vshulcz/tap/deja-vu
```

> ⚠️ The official Homebrew repository has another package also named `deja` (a zsh completion tool, unrelated), and the two compete for the same command name. **Always use the command above with the tap**; `brew install deja` installs the wrong one.

memlog builds a separate index for deja (about 80MB, under the memlog data directory), so it does not contend for locks with your own deja. Everything works without deja; you just cannot open a session by its id.

## Install

### Let your agent install it (recommended)

1. Clone this repo and open Claude Code, Cursor or Codex in the repo directory.
2. Tell it something like:

   > This repo is memlog. Read `AGENTS.md` and install it on this Mac for me.

3. It reads [AGENTS.md](AGENTS.md) and follows [AGENT_INSTALL.md](AGENT_INSTALL.md) step by step, checking each step itself (the guide is in Chinese; an agent can follow it in any language).

The install guide is written for an agent to execute: every step has a command, a check, and what to do when the check fails. The wiring (registering the MCP server and hooks with each agent) is done by `memlog install`, so the agent does not edit your config files by hand. A few steps need you in person, and the agent stops and waits there: clicking "Always Allow" on the Keychain prompt, choosing which channels to collect and how far back, and (with Codex) confirming the hooks.

![How an agent installs memlog](docs/diagrams/install.en.svg)

The top row is what the agent runs itself; the bottom row is where it needs you in person.

**Install it yourself**:

```bash
git clone https://github.com/HenryChen-CT/memlog.git && cd memlog
python3.12 -m venv .venv && .venv/bin/pip install -e .
zsh sensors/build.sh keychain menubar          # build the Keychain reader and the menu bar app
.venv/bin/memlog once slack                    # first Slack read: click "Always Allow" on the Keychain prompt
.venv/bin/memlog whitelist-default claude-session on   # collect your Claude Code agent sessions (skip if unwanted)
.venv/bin/memlog install-launchd               # run the core and menu bar in the background
.venv/bin/memlog install                       # wire into the Claude Code / Cursor / Codex on this machine (MCP + hooks)
```

Wait a minute or two, then tick the channels you want collected in `~/memlog-vault/memlog/白名单.md` (the whitelist), or on the Whitelist page of the menu bar panel. Finally run `.venv/bin/memlog doctor`; no ❌ means it is installed. Collection starts from now by default. How to backfill the last 1 or 3 months, how to verify each step, what to do when one fails, and the optional parts (Jira, Ollama, deja) are in [AGENT_INSTALL.md](AGENT_INSTALL.md).

## Common commands

`memlog` is not put on your PATH: write `.venv/bin/memlog` in the repo directory, or run `source .venv/bin/activate` first.

| Command | Purpose |
|---|---|
| `memlog doctor` | Check collection, search, and each agent's wiring in one go |
| `memlog install` / `memlog uninstall` | Wire memlog into / out of Claude Code, Cursor and Codex |
| `memlog unread` | List the messages you have not read (same as the MCP tool `get_unread`) |
| `memlog status` | Last success / failure of each source |
| `memlog once slack` | Collect Slack once, right now |
| `memlog pause 1h` / `memlog resume` | Pause / resume collection |
| `memlog forget …` | Permanently delete the data of a source / conversation / time range |
| `memlog setting summary on\|off` | Turn cloud LLM classification on or off |
| `memlog llm-test` | Send one sentence with the currently selected model to check it works |

## Other sources

The core is designed around plugins: `plugins/<name>/manifest.toml` plus a script that outputs JSON lines.

**Jira is optional**: set `[jira]` credentials in `config.toml` and memlog collects its ticket status and comment history into the same searchable memory as your chat; skip it if you prefer your Jira MCP. `get_ticket` reads a ticket's current state from the same credentials.

**QQ is optional, and risky**: `plugins/qqdb` can read the encrypted QQ chat store kept locally by the QQ desktop app and search it alongside your Slack chats. This is an unofficial method; use it at your own risk. See "Optional: QQ" below.

The author also connected WeChat and in-person conversation recordings. These plugins involve unofficial local data reading or recording-consent issues and are **not included in the open-source version**, which is why the names of these sources appear in the code and in `memlog --help`. Not connecting them does not affect any feature.

## Optional: QQ (reads the local store, at your own risk)

`plugins/qqdb` reads the encrypted QQ chat store kept locally by the QQ desktop app (`nt_msg.db`, SQLCipher-encrypted) and collects the groups / DMs you tick into memlog. Read all of this before installing it:

- **Unofficial and possibly against QQ's terms of service.** QQ can change the store's location, decryption parameters, or encryption at any time and break it; a single update may force you to start over. Whether to use it, and the risk, are yours.
- **You must obtain the database key yourself** and store it in the Keychain (service `memlog-qq-db-key`, account `qq`). Getting the key means debugging the running QQ process and re-signing QQ, tied to a specific QQ version. **This repo does not provide that step** — it is the most sensitive, most terms-violating part, and it is left to you.
- **The decryption parameters are hard-coded** (see `plugins/qqdb/db.py`: `cipher_page_size`, `kdf_iter`, `HMAC_SHA512`, etc.), measured against the author's QQ version; yours is almost certainly different, so tune them against your own store if it will not open.
- **No plaintext on disk**: memlog keeps a mirror in its private directory, but the mirror is **still ciphertext** (only QQ's custom header is stripped); decryption and filtering happen in memory, and only the conversations you tick are written to the store.
- Dependencies: `brew install sqlcipher`, then `PKG_CONFIG_PATH=/opt/homebrew/opt/sqlcipher/lib/pkgconfig .venv/bin/pip install -e '.[sqlcipher]'`.
- Text in images can optionally be OCR'd locally (Apple Vision, no network, no LLM): `zsh sensors/build.sh image_ocr`; without it, images are kept as the placeholder `[图片]`.

Once you have the key and the dependencies: `.venv/bin/memlog source qqdb on`, then tick the QQ conversations when they appear in the whitelist file (same as Slack). `.venv/bin/memlog doctor` ("QQ database key" and "image text recognition") tells you what is still missing.

`~/memlog-vault/` is an ordinary directory of Markdown files. It is laid out like an Obsidian vault, so it looks nicer in Obsidian, but you do not need Obsidian.

## Development

```bash
.venv/bin/pip install pytest
.venv/bin/pytest -q
```

Code comments and LLM prompts are in Chinese. Test data is fictional; please keep it that way: no real names, channel names or ticket numbers in tests or comments.

This repository is published from the author's working copy after cleanup, so its history arrives in batches. Issues and PRs are welcome; the author merges PRs into the working copy by hand, and they show up here with the next release.

## License

MIT
