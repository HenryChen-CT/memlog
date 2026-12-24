"""最小示例插件（docs/examples/minimal-plugin）的隔离契约测试。

全部在临时目录运行，覆盖：
- 示例不会被默认 discover() 自动发现或启用；
- 首次运行只上报会话、不写事件、不推进未放行单元游标；
- 白名单放行后完整补采，并可通过检索命中；
- 重复运行幂等无重复；
- related 范围过滤；
- 编辑覆盖（version 递增）与 delete 撤回；
- 分块续采（exit 75）与快速轮（MEMLOG_QUICK=1 不推进游标）；
- 缺失数据源时报错且不推进游标。
"""
from __future__ import annotations

import json
import os
import shutil
import subprocess
import sys
from pathlib import Path

import pytest

from memlog import feed, paths
from memlog.plugin import discover, load_manifest, run_poll
from memlog.store import Store
from memlog.whitelist import Whitelist

REPO = Path(__file__).resolve().parents[1]
EXAMPLE_DIR = REPO / "docs" / "examples" / "minimal-plugin"
SKILL_FILE = REPO / "docs" / "skills" / "memlog-plugin-author" / "SKILL.md"


def test_example_plugin_is_not_auto_discovered():
    names = {m.name for m in discover()}
    assert "minimal-notes" not in names


def test_example_manifest_valid():
    m = load_manifest(EXAMPLE_DIR)
    assert m.name == "minimal-notes"
    assert m.kind == "poll"
    assert m.network is False
    assert m.stale_after > m.interval
    assert m.enabled is True
    assert m.quiet_interval == 2700
    assert "partial_refresh" in m.capabilities
    assert m.adaptive["partial_timeout"] == 30


def test_example_end_to_end_whitelist_idempotency_and_search(memlog_env, monkeypatch):
    monkeypatch.setenv("MEMLOG_OLLAMA_URL", "http://127.0.0.1:9")
    store = Store()
    wl = Whitelist(store)
    m = load_manifest(EXAMPLE_DIR)

    # 1. 首次运行：仅发现单元，不写事件，不推进未放行单元游标
    r1 = run_poll(m, store, wl)
    assert r1["outcome"] == "ok"
    assert r1["stored"] == 0
    assert r1["invalid"] == 0
    assert store.get_cursor("minimal-notes") == {"version": 1, "units": {}}
    conv_ids = {c["conv_id"] for c in store.conversations("minimal-notes")}
    assert conv_ids == {"standup", "private-dm"}

    # 2. 放行 standup（all）后再次运行：历史全部入库，private-dm 仍不入库
    wl.sync()
    wl.set("minimal-notes", "standup", "all")
    r2 = run_poll(m, store, wl)
    assert r2["outcome"] == "ok"
    assert r2["stored"] == 2
    assert r2["invalid"] == 0
    assert store.get("minimal-notes", "note-1001") is not None
    assert store.get("minimal-notes", "note-1002") is not None
    assert store.get("minimal-notes", "note-1003") is None

    # 3. 重复运行：幂等，无新增、无重复
    r3 = run_poll(m, store, wl)
    assert r3["outcome"] == "ok"
    assert r3["stored"] == 0
    total = store.db.execute("select count(*) from events where source='minimal-notes'").fetchone()[0]
    assert total == 2

    # 4. 可检索：不依赖 Ollama 即可命中关键词
    res = feed.search(store.db, "OPS-201", source="minimal-notes")
    assert any(h["id"] == "note-1001" for h in res["hits"])


def test_example_related_scope_filters_unrelated_events(memlog_env, tmp_path, monkeypatch):
    feed_file = tmp_path / "feed.jsonl"
    rows = [
        {
            "id": "r-1", "channel_id": "team-room", "channel_name": "Team Room", "channel_kind": "group",
            "ts": "2026-10-20T09:00:00+08:00", "updated_at": "2026-10-20T09:00:00+08:00",
            "author_id": "u-other", "author_name": "Lin Mei", "is_me": False,
            "text": "General chatter unrelated to user.",
        },
        {
            "id": "r-2", "channel_id": "team-room", "channel_name": "Team Room", "channel_kind": "group",
            "ts": "2026-10-20T09:05:00+08:00", "updated_at": "2026-10-20T09:05:00+08:00",
            "author_id": "u-me", "author_name": "Kenji Sato", "is_me": True, "thread_id": "t-9",
            "text": "I will take the release checklist.",
        },
        {
            "id": "r-3", "channel_id": "team-room", "channel_name": "Team Room", "channel_kind": "group",
            "ts": "2026-10-20T09:06:00+08:00", "updated_at": "2026-10-20T09:06:00+08:00",
            "author_id": "u-other", "author_name": "Lin Mei", "is_me": False, "thread_id": "t-9",
            "text": "Thanks, noted.",
        },
    ]
    feed_file.write_text("\n".join(json.dumps(r) for r in rows) + "\n", encoding="utf-8")
    monkeypatch.setenv("MEMLOG_MINIMAL_NOTES_FEED", str(feed_file))

    store = Store()
    wl = Whitelist(store)
    m = load_manifest(EXAMPLE_DIR)
    run_poll(m, store, wl)
    wl.sync()
    wl.set("minimal-notes", "team-room", "related")

    res = run_poll(m, store, wl)
    assert res["outcome"] == "ok"
    assert res["filtered"] == 1
    assert res["stored"] == 2
    assert store.get("minimal-notes", "r-1") is None
    assert store.get("minimal-notes", "r-2") is not None
    assert store.get("minimal-notes", "r-3") is not None


def test_example_edit_and_delete(memlog_env, tmp_path, monkeypatch):
    feed_file = tmp_path / "feed.jsonl"
    shutil.copy2(EXAMPLE_DIR / "sample_feed.jsonl", feed_file)
    monkeypatch.setenv("MEMLOG_MINIMAL_NOTES_FEED", str(feed_file))

    store = Store()
    wl = Whitelist(store)
    m = load_manifest(EXAMPLE_DIR)
    run_poll(m, store, wl)
    wl.sync()
    wl.set("minimal-notes", "standup", "all")
    assert run_poll(m, store, wl)["stored"] == 2

    # 编辑 note-1001 并删除 note-1002
    records = [json.loads(ln) for ln in feed_file.read_text(encoding="utf-8").splitlines() if ln.strip()]
    for r in records:
        if r["id"] == "note-1001":
            r["text"] = "Updated milestone OPS-201 schedule: freeze on Friday."
            r["updated_at"] = "2026-10-20T11:00:00+08:00"
        elif r["id"] == "note-1002":
            r["deleted"] = True
            r["updated_at"] = "2026-10-20T11:05:00+08:00"
    feed_file.write_text("\n".join(json.dumps(r) for r in records) + "\n", encoding="utf-8")

    res = run_poll(m, store, wl)
    assert res["outcome"] == "ok"
    assert res["stored"] == 1
    assert res["deleted"] == 1
    updated = store.get("minimal-notes", "note-1001")
    assert updated is not None and updated["version"] == 2
    assert "Friday" in updated["text"]
    assert store.get("minimal-notes", "note-1002") is None


def test_example_partial_exit_and_quick_mode(memlog_env, monkeypatch):
    store = Store()
    wl = Whitelist(store)
    m = load_manifest(EXAMPLE_DIR)

    run_poll(m, store, wl)
    wl.sync()
    wl.set("minimal-notes", "standup", "all")

    # 快速轮不推进游标
    q = run_poll(m, store, wl, quick=True)
    assert q["outcome"] == "ok"
    assert store.get_cursor("minimal-notes") == {"version": 1, "units": {}}

    # 分块续采：每轮限制 1 条，第一轮 exit 75，第二轮 exit 0
    monkeypatch.setenv("MEMLOG_MINIMAL_NOTES_BATCH", "1")
    p1 = run_poll(m, store, wl)
    assert p1["outcome"] == "partial"
    assert p1["stored"] == 0 or p1["unchanged"] == 1
    saved = store.get_cursor("minimal-notes")
    assert saved["units"]["standup"]["id"] == "note-1001"

    p2 = run_poll(m, store, wl)
    assert p2["outcome"] == "ok"
    assert store.get_cursor("minimal-notes")["units"]["standup"]["id"] == "note-1002"


def test_example_missing_feed_reports_error_without_advancing_cursor(memlog_env, tmp_path, monkeypatch):
    monkeypatch.setenv("MEMLOG_MINIMAL_NOTES_FEED", str(tmp_path / "does-not-exist.jsonl"))
    store = Store()
    wl = Whitelist(store)
    m = load_manifest(EXAMPLE_DIR)

    res = run_poll(m, store, wl)
    assert res["outcome"] == "failed"
    assert store.get_cursor("minimal-notes") is None
    health = {r["plugin"]: r for r in store.health()}
    assert "does-not-exist.jsonl" in (health["minimal-notes"]["last_error"] or "")
    assert paths.log_dir().joinpath("minimal-notes.log").is_file()


def test_skill_lives_under_managed_docs_not_dot_claude():
    assert SKILL_FILE.is_file()
    text = SKILL_FILE.read_text(encoding="utf-8")
    assert "docs/plugin-author-guide.md" in text
    assert not (REPO / ".claude" / "skills" / "memlog-plugin-author").exists()


@pytest.mark.skipif(sys.platform == "win32", reason="POSIX shell quickstart test")
def test_sandbox_quickstart_preserves_existing_same_name_plugin(tmp_path):
    """按指南子 shell 临时副本方式运行（含重复运行与失败退出），绝不改动安装目录已有同名插件或外部环境。"""
    fake_install = tmp_path / "install"
    shutil.copytree(REPO / "memlog", fake_install / "memlog")
    shutil.copytree(EXAMPLE_DIR, fake_install / "docs" / "examples" / "minimal-plugin")
    existing_custom = fake_install / "plugins" / "minimal-notes"
    existing_custom.mkdir(parents=True)
    sentinel = existing_custom / "custom_marker.txt"
    sentinel.write_text("user-owned-plugin-v1\n", encoding="utf-8")

    # 模拟 .venv/bin/python 指向当前测试解释器
    venv_bin = fake_install / ".venv" / "bin"
    venv_bin.mkdir(parents=True)
    py_shim = venv_bin / "python"
    py_shim.write_text(f"#!/bin/sh\nexec {sys.executable} \"$@\"\n", encoding="utf-8")
    py_shim.chmod(0o755)

    quickstart_cmd = """
    set -euo pipefail
    PY="$PWD/.venv/bin/python"
    TMP=$(mktemp -d)
    trap 'rm -rf "$TMP"' EXIT
    SANDBOX="$TMP/sandbox"
    mkdir -p "$SANDBOX/plugins"
    cp -R memlog "$SANDBOX/memlog"
    cp -R docs/examples/minimal-plugin "$SANDBOX/plugins/minimal-notes"
    export MEMLOG_HOME="$TMP/home"
    export MEMLOG_VAULT="$TMP/vault"
    export MEMLOG_OLLAMA_URL=http://127.0.0.1:9
    cd "$SANDBOX"
    PYTHONPATH="$SANDBOX" "$PY" -m memlog.cli once minimal-notes
    PYTHONPATH="$SANDBOX" "$PY" -m memlog.cli whitelist-sync
    PYTHONPATH="$SANDBOX" "$PY" -m memlog.cli whitelist minimal-notes standup all
    PYTHONPATH="$SANDBOX" "$PY" -m memlog.cli once minimal-notes
    PYTHONPATH="$SANDBOX" "$PY" -m memlog.cli once minimal-notes
    PYTHONPATH="$SANDBOX" "$PY" -m memlog.cli search --source minimal-notes "OPS-201"
    """

    env = {k: v for k, v in os.environ.items() if k not in ("MEMLOG_HOME", "MEMLOG_VAULT")}
    for _ in range(2):
        res = subprocess.run(["bash", "-c", quickstart_cmd], cwd=fake_install, env=env,
                             capture_output=True, text=True, encoding="utf-8", errors="replace", check=False)
        assert res.returncode == 0, res.stderr
        assert "'stored': 2" in res.stdout
        assert '"note-1001"' in res.stdout
        assert sentinel.read_text(encoding="utf-8") == "user-owned-plugin-v1\n"

    # 即使中途失败退出，也绝不删除或改动已有同名插件
    failing_cmd = quickstart_cmd.replace("once minimal-notes\n", "once nonexistent-plugin\n", 1)
    fail_res = subprocess.run(["bash", "-c", failing_cmd], cwd=fake_install, env=env,
                              capture_output=True, text=True, encoding="utf-8", errors="replace", check=False)
    assert fail_res.returncode != 0
    assert sentinel.read_text(encoding="utf-8") == "user-owned-plugin-v1\n"


def test_example_partial_refresh_respects_targets_whitelist_and_cursor(memlog_env, tmp_path, monkeypatch):
    """v0.3.0 局部轮契约：仅扫 MEMLOG_TARGETS ∩ allowed_units，不推进全局游标，不写 last_ok，不绕过未放行/拉黑单元。"""
    feed_file = tmp_path / "feed.jsonl"
    shutil.copy2(EXAMPLE_DIR / "sample_feed.jsonl", feed_file)
    monkeypatch.setenv("MEMLOG_MINIMAL_NOTES_FEED", str(feed_file))

    store = Store()
    wl = Whitelist(store)
    m = load_manifest(EXAMPLE_DIR)

    # 先跑一轮完整轮发现并放行 standup，private-dm 保持未放行
    assert run_poll(m, store, wl)["outcome"] == "ok"
    wl.sync()
    wl.set("minimal-notes", "standup", "all")
    assert run_poll(m, store, wl)["stored"] == 2
    cursor_before = store.get_cursor("minimal-notes")
    health_before = {r["plugin"]: r for r in store.health()}["minimal-notes"]["last_ok"]

    # 同时往 standup（已放行）和 private-dm（未放行）各追加一条新记录
    extra_rows = [
        {
            "id": "note-2001", "channel_id": "standup", "channel_name": "Weekly Standup", "channel_kind": "group",
            "ts": "2026-10-21T09:00:00+08:00", "updated_at": "2026-10-21T09:00:00+08:00",
            "author_id": "u-lin", "author_name": "Lin Mei", "is_me": False,
            "text": "Partial refresh follow-up on OPS-202.",
        },
        {
            "id": "note-2002", "channel_id": "private-dm", "channel_name": "Samira Vance", "channel_kind": "dm",
            "ts": "2026-10-21T09:05:00+08:00", "updated_at": "2026-10-21T09:05:00+08:00",
            "author_id": "u-samira", "author_name": "Samira Vance", "is_me": False,
            "text": "Unallowed DM message must never be ingested by partial refresh.",
        },
    ]
    with feed_file.open("a", encoding="utf-8") as fh:
        for row in extra_rows:
            fh.write(json.dumps(row) + "\n")

    # 1. 局部轮仅指定未放行目标 private-dm：不入库、不推进游标
    p_unallowed = run_poll(m, store, wl, partial=True, targets=["private-dm"], trigger="fs_change")
    assert p_unallowed["outcome"] == "ok"
    assert p_unallowed["run_mode"] == "partial"
    assert p_unallowed["stored"] == 0
    assert store.get("minimal-notes", "note-2002") is None
    assert store.get_cursor("minimal-notes") == cursor_before

    # 2. 局部轮指定 standup + private-dm：仅入库 standup 的 note-2001，游标和 last_ok 保持不变
    p_allowed = run_poll(m, store, wl, partial=True, targets=["standup", "private-dm"], trigger="fs_change")
    assert p_allowed["outcome"] == "ok"
    assert p_allowed["run_mode"] == "partial"
    assert p_allowed["stored"] == 1
    assert store.get("minimal-notes", "note-2001") is not None
    assert store.get("minimal-notes", "note-2002") is None
    assert store.get_cursor("minimal-notes") == cursor_before
    health_after = {r["plugin"]: r for r in store.health()}["minimal-notes"]["last_ok"]
    assert health_after == health_before

    # 3. 下一次完整轮照常推进游标且不会重复入库 note-2001
    full_after = run_poll(m, store, wl)
    assert full_after["outcome"] == "ok"
    assert full_after["stored"] == 0
    assert full_after["unchanged"] == 1
    assert store.get_cursor("minimal-notes")["units"]["standup"]["id"] == "note-2001"

    # 4. 撤销 standup 授权后，局部轮与完整轮均不再入库该单元的新增事件
    wl.set("minimal-notes", "standup", "off")
    with feed_file.open("a", encoding="utf-8") as fh:
        fh.write(json.dumps({
            "id": "note-2003", "channel_id": "standup", "channel_name": "Weekly Standup", "channel_kind": "group",
            "ts": "2026-10-21T09:10:00+08:00", "updated_at": "2026-10-21T09:10:00+08:00",
            "author_id": "u-lin", "author_name": "Lin Mei", "is_me": False,
            "text": "Post-revoke message must not be ingested.",
        }) + "\n")
    p_revoked = run_poll(m, store, wl, partial=True, targets=["standup"], trigger="fs_change")
    assert p_revoked["outcome"] == "ok" and p_revoked["stored"] == 0
    assert store.get("minimal-notes", "note-2003") is None
    f_revoked = run_poll(m, store, wl)
    assert f_revoked["outcome"] == "ok" and f_revoked["stored"] == 0
    assert store.get("minimal-notes", "note-2003") is None


def test_example_backward_compatible_without_v030_env_vars(memlog_env, tmp_path):
    """兼容 v0.2.x 核心：不传入 MEMLOG_RUN_MODE / MEMLOG_PROTOCOL_VERSION 时按完整轮正常运行。"""
    allow_file = tmp_path / "allow.json"
    allow_file.write_text(json.dumps(["standup"]), encoding="utf-8")
    env = {
        "PATH": os.environ.get("PATH", ""),
        "MEMLOG_CURSOR": "null",
        "MEMLOG_STATE_DIR": str(tmp_path / "state"),
        "MEMLOG_ALLOW_FILE": str(allow_file),
        "MEMLOG_SCOPE_FILE": str(tmp_path / "scope.json"),
        "MEMLOG_REPO": str(REPO),
        "MEMLOG_TIMEOUT": "120",
    }
    res = subprocess.run([sys.executable, "-I", str(EXAMPLE_DIR / "plugin.py")],
                         cwd=EXAMPLE_DIR, env=env, capture_output=True, text=True,
                         encoding="utf-8", errors="replace", check=False)
    assert res.returncode == 0, res.stderr
    msgs = [json.loads(ln) for ln in res.stdout.splitlines() if ln.strip()]
    event_ids = [m["event"]["id"] for m in msgs if m.get("type") == "event"]
    cursors = [m["value"] for m in msgs if m.get("type") == "cursor"]
    assert event_ids == ["note-1001", "note-1002"]
    assert cursors == [{"version": 1, "units": {"standup": {"updated_at": "2026-10-20T09:05:00+08:00", "id": "note-1002"}}}]


def test_cli_whitelist_help_is_source_agnostic():
    res = subprocess.run([sys.executable, "-m", "memlog.cli", "--help"],
                         cwd=REPO, capture_output=True, text=True,
                         encoding="utf-8", errors="replace", check=False)
    assert res.returncode == 0, res.stderr
    assert "QQ、微信会话" not in res.stdout
    assert "采集单元的白名单状态" in res.stdout



