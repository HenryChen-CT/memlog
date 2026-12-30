# For coding agents

memlog collects a user's work chat, meetings, tickets, and agent sessions (local AI sessions `claude-session`, `cursor-session`, `copilot-session` enabled by default; Slack, Jira, Murmur, QQ opt-in via plugins) into a local SQLite store and serves it to coding agents over MCP, hooks, JSON CLI, and a local Web console (`memlog ui`). Supports **macOS & Windows**.

## The user asked you to install memlog

Follow [AGENT_INSTALL.md](AGENT_INSTALL.md) step by step. It is written for you: every step has a command, a check, and what to do when the check fails. The guide is in Chinese; the commands are the same in any language.

Things to know before you start:

- **Starting from scratch (code not downloaded yet)**: detect the OS and fetch memlog yourself — do not ask the user to download or unzip it manually:
  - **macOS**: download the latest official Release archive (`memlog-<ver>.tar.gz`) and `SHA256SUMS.txt` from `https://github.com/HenryChen-CT/memlog/releases`, verify SHA-256, and extract into a new standalone directory (never overwrite an existing install). If no release is available or the user explicitly wants source dev, run `git clone https://github.com/HenryChen-CT/memlog.git`.
  - **Windows**: run `git clone https://github.com/HenryChen-CT/memlog.git` into a chosen standalone directory.
- **Install the local embedding model by default**: check/install/start **Ollama** and pull **`bge-m3`** as part of the default setup so hybrid keyword + local semantic search works out of the box. Skip only if the user explicitly opts out, the network blocks it, or hardware/disk constraints prevent it — and tell the user how to add it later.
- **Let the user choose optional plugins (L1 built-in vs. L2 recipes)**:
  - **L1 built-in core (`plugins/`)**: `claude-session`, `cursor-session`, `copilot-session` (enabled by default), plus opt-in `jira` and `murmur` (macOS only) — already present out of the box.
  - **L2 community recipes (`recipes/`)**: `slack`, `qqdb` (macOS only), `markdown-notes`, etc. — not pre-installed in `plugins/`. When the user selects an L2 recipe, follow `recipes/<name>/RECIPE.md` (and `docs/skills/memlog-plugin-author/SKILL.md`) to copy and adapt it into `plugins/<name>/` (ignored by `.gitignore` and preserved by the updater).
  - **macOS `slack` recipe requirement**: before running `once slack`, ensure `bin/memlog-keychain` is built and verified (`zsh sensors/build.sh keychain`).
  - Present the optional plugins for the current platform (macOS: **Jira / Murmur** [L1] and **Slack / QQ / Markdown Notes** [L2]; Windows: **Jira** [L1] and **Slack / Markdown Notes** [L2]), let the user choose, and configure only the selected ones.
- **Proactively troubleshoot plugin issues**: when installing or configuring any plugin hits an error, missing credential, bad path, permission issue, or environment problem, diagnose the root cause yourself (`memlog doctor`, `$DATA/logs/<source>.log`, config, env vars, local paths) and attempt to fix it. Do not just paste an error back at the user. Pause only when a step genuinely requires the user in person (OS/Keychain prompt, signing in/out of a desktop app, scanning a QR code, entering a token, choosing whitelists, or confirming hooks in Codex).
- Do not edit agent config files by hand. `memlog install` registers the MCP server and hooks for Claude Code, Cursor and Codex.
- Ask the user for decisions marked in the guide (how far back to collect history, which optional plugins to enable, whitelists, ticket prefixes). Ask; do not decide for them.
- If the user enables Slack, inform them before running it that memlog reads Slack through the desktop app's local login cookie (unofficial integration).

## Working on the code

```bash
python3.12 -m venv .venv && .venv/bin/pip install -e . pytest
.venv/bin/pytest -q
```

- Code comments are in Chinese.
- Test data is fictional. Keep it that way: no real names, channels or ticket numbers in tests or comments.
- Each source is a plugin: `plugins/<name>/manifest.toml` plus a script that prints JSON lines. Built-in L1 plugins live in `plugins/`; community L2 blueprints live in `recipes/<name>/RECIPE.md`. Read `docs/skills/memlog-plugin-author/SKILL.md` and `docs/plugin-author-guide.md` before installing a recipe, troubleshooting a plugin, or authoring a new one (you can also optionally copy the skill into `.claude/skills/memlog-plugin-author/SKILL.md`); `docs/examples/minimal-plugin/` is the minimal runnable example and `plugins/murmur` / `recipes/slack` are full references.
