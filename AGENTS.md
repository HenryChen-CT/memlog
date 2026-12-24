# For coding agents

memlog collects a user's work chat and agent sessions (Slack and Claude Code sessions by default; Jira optional; other sources via plugins) into a local SQLite store and serves it to coding agents over MCP. macOS only.

## The user asked you to install memlog

Follow [AGENT_INSTALL.md](AGENT_INSTALL.md) step by step. It is written for you: every step has a command, a check, and what to do when the check fails. The guide is in Chinese; the commands are the same in any language.

Things to know before you start:

- Do not edit agent config files by hand. `memlog install` registers the MCP server and hooks for Claude Code, Cursor, Codex and Antigravity.
- Some steps need the user at the screen (a Keychain prompt, choosing which channels to collect, confirming hooks in Codex). The guide marks them. Stop and wait for the user there.
- The guide also marks questions to ask the user: how far back to collect history, whether to collect Claude Code sessions, and the optional parts (ticket prefixes, Jira, deja, Ollama). Ask; do not decide for them.
- memlog reads Slack through the desktop app's local login cookie. Tell the user this before installing; the guide says where.

## Working on the code

```bash
python3.12 -m venv .venv && .venv/bin/pip install -e . pytest
.venv/bin/pytest -q
```

- Code comments are in Chinese.
- Test data is fictional. Keep it that way: no real names, channels or ticket numbers in tests or comments.
- Each source is a plugin: `plugins/<name>/manifest.toml` plus a script that prints JSON lines. Read `docs/skills/memlog-plugin-author/SKILL.md` and `docs/plugin-author-guide.md` before authoring a plugin (you can also optionally copy the skill into `.claude/skills/memlog-plugin-author/SKILL.md`); `docs/examples/minimal-plugin/` is the minimal runnable example and `plugins/slack` / `plugins/murmur` are full references.
