---
name: memlog-plugin-author
description: Guide coding agents to design, implement, and verify a third-party memlog source plugin using the canonical docs/plugin-author-guide.md contract.
---

# memlog Plugin Author Skill

This is a lightweight project-level workflow skill. **Do not duplicate protocol rules here.**

## Canonical Source of Truth

Always read [`docs/plugin-author-guide.md`](../../plugin-author-guide.md) first, and inspect the runnable minimal reference in [`docs/examples/minimal-plugin/`](../../examples/minimal-plugin/) and [`tests/test_plugin_author_example.py`](../../../tests/test_plugin_author_example.py).

If any instruction conflicts with the live codebase, verify against `memlog/plugin.py`, `memlog/events.py`, `memlog/store.py`, and `memlog/whitelist.py` in this repository.

## Workflow

1. **Read the canonical guide**
   - Read `docs/plugin-author-guide.md` end to end before proposing a design or writing code.
   - Do not invent or promise unpublished manifest fields or core scheduling features.
   - Do not modify core runtime files (`memlog/*.py`) when authoring a third-party plugin.

2. **Ask the user only the necessary scoping questions**
   Before coding, confirm anything not already stated by the user:
   - Source name (`plugins/<name>/`) and data source type (local file/SQLite vs. networked API, `poll` vs. `stream`).
   - Authentication / macOS permissions required (e.g., API token in `config.toml`, Keychain, local read-only file).
   - Whitelist unit granularity (single conversation per unit vs. grouped `conversation.unit` such as project/folder) and whether `retention_days` is needed.
   - How edits, deletions, and incremental cursors work on the upstream source.
   - Whether optional `v0.3.0` adaptive scheduling (`capabilities = ["partial_refresh"]`, `quiet_interval`, `[adaptive]`, plus opt-in `[adaptive.watch]` for local files or `[adaptive.probe]` for remote light probes — both default off) is needed, keeping full `v0.2.x` fallback compatibility.
   - Whether sample/fixture data is available (remind the user that tests must use fictional data only).

3. **Implement the plugin cleanly**
   - Create `plugins/<name>/manifest.toml`, the plugin entrypoint, and isolated unit/contract tests under `plugins/<name>/test_plugin.py` using fictional data only.
   - Keep `docs/examples/minimal-plugin/` untouched; never auto-enable the new plugin, never copy examples into the user's live `plugins/` directory, and never touch the user's real `MEMLOG_HOME` / `MEMLOG_VAULT` / LaunchAgents.

4. **Verify against the guide's checklist**
   - Run the plugin's isolated pytest suite with `MEMLOG_OLLAMA_URL=http://127.0.0.1:9`.
   - Run the isolated temporary-sandbox subshell smoke flow from section 1 of `docs/plugin-author-guide.md` (temporary project copy + temporary `MEMLOG_HOME` and `MEMLOG_VAULT`, with `trap` cleanup so neither the live `plugins/` directory nor caller shell variables are touched): discover -> whitelist allow -> ingest -> idempotent re-run -> `memlog search`.
   - Check every item in section 14.2 ("端到端契约验收勾选表") of `docs/plugin-author-guide.md`, and report results clearly to the user before they enable the plugin on their real store.
