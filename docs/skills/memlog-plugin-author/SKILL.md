---
name: memlog-plugin-author
description: Guide coding agents to install/adapt L2 plugin recipes (recipes/<name>/ -> plugins/<name>/), diagnose and self-heal installed plugins, or author new memlog plugins and contribute sanitized recipes using docs/plugin-author-guide.md.
---

# memlog Plugin Author Skill

This is a lightweight project-level workflow skill covering **L1 built-in core plugins (`plugins/`)** and **L2 community recipes (`recipes/`)**. **Do not duplicate protocol rules here.**

## Canonical Source of Truth

- **Protocol & contract**: read [`docs/plugin-author-guide.md`](../../plugin-author-guide.md) before designing or editing plugin code.
- **L1 built-in core (`plugins/`)**: `claude-session`, `cursor-session`, `copilot-session`, `jira`, `murmur` — shipped and updated with core; **never edit built-in plugin directories directly**.
- **L2 community recipes (`recipes/`)**: `slack`, `qqdb`, `markdown-notes`, etc. — environment-specific or long-tail blueprints installed into `plugins/<name>/` by the user's agent (protected by `.gitignore` and the OSS updater).
- **Minimal runnable example**: [`docs/examples/minimal-plugin/`](../../examples/minimal-plugin/) and [`tests/test_plugin_author_example.py`](../../../tests/test_plugin_author_example.py).
- If any instruction conflicts with the live codebase, verify against `memlog/plugin.py`, `memlog/events.py`, `memlog/store.py`, and `memlog/whitelist.py`.

## Pick One of 3 Modes

### Mode 1: Install & Adapt from a Recipe (`recipes/<name>/RECIPE.md` -> `plugins/<name>/`)

Use when the user wants to enable an existing L2 recipe (e.g. `slack`, `qqdb`, `markdown-notes`).

1. **Read the blueprint first**
   - Read `recipes/<name>/RECIPE.md` and inspect the reference files under `recipes/<name>/`.
   - Note platform requirements, credentials/permissions, known pitfalls, and the recipe's acceptance steps.
2. **Probe the local environment**
   - Check OS (macOS vs. Windows), Python `.venv`, desktop app install/data paths, required packages, and compiled binaries.
   - **macOS `slack` requirement**: verify `bin/memlog-keychain` exists; if missing, compile it first with `zsh sensors/build.sh keychain` and confirm `built bin/memlog-keychain`.
3. **Copy & adapt into `plugins/<name>/`**
   - Copy the reference plugin files from `recipes/<name>/` into `plugins/<name>/` (never modify `recipes/<name>/` itself).
   - Apply any local-environment adjustments (paths, platform branches, optional dependencies) inside `plugins/<name>/`, which is ignored by `.gitignore` and preserved across core updates.
   - Never touch `memlog/*.py` or built-in L1 plugin directories.
4. **Verify end-to-end**
   - Enable the source (`memlog source <name> on`) and run the first discovery pass (`memlog once <name>`).
   - Guide the user to allow/select whitelist units (or configure per recipe), run `memlog once <name>` to verify ingest, then run `memlog once <name>` a second time to verify idempotency (`stored == 0`).
   - Run `memlog doctor` and confirm no ❌ for this source; reload the background daemon if it is already running so `discover()` picks up the new plugin.

### Mode 2: Diagnose & Self-Heal an Installed Plugin

Use when an installed plugin fails, goes stale, or reports errors in `memlog doctor` / menu bar / Web UI.

1. **Collect diagnostics first**
   - Run `.venv/bin/memlog doctor` (Windows: `.venv\Scripts\memlog doctor`).
   - Read the last 50 lines of `$DATA/logs/<source>.log` (and `daemon.log` on macOS or `core.log` on Windows).
2. **Fix environment & setup issues proactively**
   - **Missing helper binaries (macOS)**:
     - Missing `bin/memlog-keychain` (e.g. `slack`) -> run `zsh sensors/build.sh keychain`.
     - Missing `bin/memlog-image-ocr` (optional OCR) -> run `zsh sensors/build.sh image_ocr`.
   - **Path / dependency / config mismatches**: inspect `$DATA/config.toml`, env vars, desktop app data paths, and `.venv` packages; patch `plugins/<name>/` or install missing extras as needed.
   - **Daemon not seeing plugin**: reload the background service (`install-launchd` / `launchctl kickstart` on macOS, or `install-service` on Windows).
   - **Auth / permission errors**: identify the exact failing step from logs (expired cookie/token, app lock on Windows Slack, Keychain denial, SQLCipher version mismatch).
3. **Pause only for human-only actions**
   - Stop and give a one-line prompt (`why + what to click/enter + tell me when done`) **only** when the user must act in person: OS/Keychain approval dialog, signing in/out of a desktop app, scanning a QR code, entering an API token, or editing whitelists.
4. **Re-verify after fixing**
   - Re-run `memlog once <name>` and `memlog doctor` to confirm recovery.

### Mode 3: Author a New Plugin from Scratch / Contribute a Recipe

Use when no recipe exists for the user's data source, or the user wants to share a working plugin back to the community.

1. **Read the canonical guide**
   - Read `docs/plugin-author-guide.md` end to end before proposing a design or writing code.
   - Do not invent unpublished manifest fields or modify core runtime files (`memlog/*.py`).
2. **Ask only necessary scoping questions**
   - Source name (`plugins/<name>/`) and type (local file/SQLite vs. networked API, `poll` vs. `stream`).
   - Auth / OS permissions needed (`config.toml` token, Keychain, read-only local path).
   - Whitelist unit granularity (single conversation vs. grouped `conversation.unit`) and optional `retention_days`.
   - Upstream edit/delete/cursor semantics and whether optional `v0.3.0` adaptive scheduling (`partial_refresh`, `quiet_interval`, `[adaptive]`) is needed while preserving `v0.2.x` fallback.
   - Sample/fixture data (remind the user tests must use fictional data only).
3. **Implement & isolate-test cleanly**
   - Create `plugins/<name>/manifest.toml`, the entrypoint, and isolated tests in `plugins/<name>/test_plugin.py` with fictional data only.
   - Keep `docs/examples/minimal-plugin/` untouched; never auto-enable the plugin or touch the user's real `MEMLOG_HOME` / `MEMLOG_VAULT` / LaunchAgents during testing.
   - Run pytest with `MEMLOG_OLLAMA_URL=http://127.0.0.1:9`, run the temporary-sandbox subshell smoke flow from section 1 of `docs/plugin-author-guide.md`, and verify every item in section 14.2 ("端到端契约验收勾选表").
4. **Optional: Contribute a sanitized blueprint to `recipes/<name>/RECIPE.md`**
   - You do **not** need a universal cross-platform plugin to contribute.
   - Strip all personal paths, real names, channels, workspace IDs, tickets, and credentials; include: supported OS & prerequisites, integration approach, sanitized reference code (`manifest.toml` + `plugin.py`), known pitfalls, and verification commands (`once` + idempotency + `doctor`).
   - Submit a PR adding `recipes/<name>/` so other users' agents can adapt it to their own machines.
