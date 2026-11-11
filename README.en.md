# memlog

English | [中文](README.md)

Collects your work Slack chats and Jira activity into one local store, so agents like Claude Code can look things up by person, topic, ticket, or day.

> "What was that thing Dana said on Slack last time?" "Why was PRJ-104 decided that way?" "What do I need to reply to today?"
> An agent can't answer these on its own, because the answers are in your chat history. memlog turns chat history into memory an agent can query.

**macOS only** (background jobs use launchd, Slack login uses the Keychain).

## What it does

| Part | Purpose |
|---|---|
| **Collection** | Every 15 minutes in the background, pulls Slack (the channels and DMs you tick, plus messages that @-mention you anywhere). Jira is optional (disabled by default; enable it after setting up credentials): every 30 minutes, pulls status changes and comments on tickets related to you. Everything is stored in a local SQLite database. |
| **Search** | Hybrid keyword + semantic search (optional, local embedding model). Every result carries its source: source · conversation · sender · time. |
| **MCP server** | Gives Claude Code tools such as `search_memory`, `get_person`, `get_messages`, `get_topic`, `get_day`, `get_todo`. |
| **Proactive injection (hook)** | When you mention a ticket number in Claude Code, the related chat text is automatically added to the context. |
| **Menu bar** | Shows the status of each source, with one-click pause / resume of collection. |
| **Whitelist** | A single Markdown file where you tick each conversation as "skip / all / relevant to me". By default only messages that @-mention you are collected; everything else is collected only after you tick it. |

## Where the data goes

- **Everything stays on your machine by default**: the database is in `~/Library/Application Support/memlog/`, and the whitelist and other files are in `~/memlog-vault/` (both can be changed with environment variables).
- **Semantic search** runs `bge-m3` on local [Ollama](https://ollama.com) and does not leave your machine. It works without Ollama, falling back to keyword search.
- **Cloud LLM classification is off by default**, see the next section.

## Cloud LLM (optional, off by default)

When turned on, memlog sends the **raw chat text** of each hour to Claude once an hour, and asks it to decide which ticket / topic each message belongs to and which messages you have already replied to. Search results then carry this classification, and `get_topic` and `get_todo` become more accurate. With it off, collection and search work normally.

**Before turning it on, make sure your company allows sending work chats to an external LLM.**

Turn it on:

```bash
memlog setting summary on      # off: memlog setting summary off
```

Choose how to call it in `~/Library/Application Support/memlog/config.toml` (pick one of three):

```toml
[llm]
provider = "claude-code"   # via local `claude -p`, uses the Claude Code login, no separate key needed (default)
# provider = "anthropic"   # call the Anthropic API directly
# provider = "vertex"      # via Google Cloud Vertex AI

[summary]
model = "claude-opus-5-5"  # use "claude-sonnet-5-5" to save money

[anthropic]                # when provider = "anthropic"; if unset, reads ANTHROPIC_API_KEY
# api_key = "sk-ant-..."

[vertex]                   # when provider = "vertex"; if unset, reads ANTHROPIC_VERTEX_PROJECT_ID / CLOUD_ML_REGION
# project = "my-gcp-project"
# region = "global"
```

- **What gets sent**: each hour, the raw text of the new messages (with sender, conversation name, time), plus the list of recent topics. Sources listed in `[summary] local_only_sources` are searched locally only and are not sent.
- **Rough cost**: estimated from the author's actual usage, about 1000 Slack messages and 67 hours with messages per week: Opus 5.5 is about **$2 / week**, Sonnet 5.5 about **$1 / week**. More messages cost more, roughly in proportion.
- Consecutive call failures are reported in the menu bar and in notifications, and do not affect collection.

## About the Slack login method (please read)

The Slack plugin **reads the login cookie stored locally by the Slack desktop app** (the decryption key comes from the Keychain) and uses it to get a session token for calling the Slack API. This avoids installing a Slack App in your workspace, but:

- this is **not an officially supported way to integrate with Slack**, and Slack may change the mechanism and break it at any time;
- it may **violate your company's IT / security policy**, so check first, especially for Enterprise workspaces;
- the cookie is used only in memory; the token obtained is cached in `state/slack/tokens.json` (permissions 0600).

To collect only some workspaces: set `[slack] workspaces = ["name or team id or domain"]` in `config.toml`.

## Optional: deja (agent session history)

memlog handles "people and events" (chats, tickets); the history of code and errors is left to [deja-vu](https://github.com/vshulcz/deja-vu), which indexes your past sessions in Claude Code, Codex, and Cursor. With deja installed, memlog search gains a "session" layer of results, and `get_context("session:<id>")` can open a session directly.

```bash
brew install vshulcz/tap/deja-vu
```

> ⚠️ The official Homebrew repository has another package also named `deja` (a zsh completion tool, unrelated), and the two compete for the same command name. **Always use the command above with the tap**; `brew install deja` installs the wrong one.

memlog builds a separate index for deja (about 80MB, under the memlog data directory), so it does not contend for locks with your own deja. Everything works without deja, just without the session layer.

## Install

**Short version for humans**:

```bash
git clone <this repo> memlog && cd memlog
python3.12 -m venv .venv && .venv/bin/pip install -e .
zsh sensors/build.sh keychain menubar          # build the Keychain reader and the menu bar app
.venv/bin/memlog install-launchd               # run the core and menu bar in the background
claude mcp add -s user memlog -- "$PWD/.venv/bin/memlog" mcp
.venv/bin/memlog doctor                        # all green / only hints left means it is installed
```

Then tick the channels you want collected in `~/memlog-vault/memlog/白名单.md` (whitelist).

**Full steps** (including hook, Jira, Ollama, deja, and how to verify each step) are in [AGENT_INSTALL.md](AGENT_INSTALL.md) (in Chinese — hand it to your agent, which can follow it in any language). It is written for an agent to execute: give the file to your Claude Code and let it install for you.

## Common commands

| Command | Purpose |
|---|---|
| `memlog doctor` | Check collection, search, hook, and MCP in one go |
| `memlog status` | Last success / failure of each source |
| `memlog once slack` | Collect Slack once, right now |
| `memlog pause 1h` / `memlog resume` | Pause / resume collection |
| `memlog forget …` | Permanently delete the data of a source / conversation / time range |
| `memlog setting summary on\|off` | Turn cloud LLM classification on or off |

## Other sources

The core is designed around plugins: `plugins/<name>/manifest.toml` plus a script that outputs JSON lines. The author also connected QQ, WeChat, in-person conversation recordings, and agent sessions. These plugins involve unofficial local data reading or recording-consent issues and are **not included in the open-source version**, which is why the names of these sources appear in the code. Not connecting them does not affect any feature.

## Development

```bash
.venv/bin/pip install pytest
.venv/bin/pytest -q
```

Code comments and LLM prompts are in Chinese.

## License

MIT
