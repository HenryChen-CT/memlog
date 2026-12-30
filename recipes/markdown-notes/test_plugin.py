"""recipes/markdown-notes 跨平台样板插件的隔离契约测试（全虚构数据）。"""
from __future__ import annotations

import os
from pathlib import Path

import pytest

from memlog.plugin import discover, load_manifest, run_poll
from memlog.store import Store
from memlog.whitelist import Whitelist

RECIPE_DIR = Path(__file__).resolve().parent


@pytest.fixture()
def isolated_memlog(tmp_path, monkeypatch):
    home = tmp_path / "memlog-home"
    vault = tmp_path / "memlog-vault"
    monkeypatch.setenv("MEMLOG_HOME", str(home))
    monkeypatch.setenv("MEMLOG_VAULT", str(vault))
    return home, vault


def _write_note(path: Path, text: str, mtime: float | None = None) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(text, encoding="utf-8")
    if mtime is not None:
        os.utime(path, (mtime, mtime))


def test_recipe_is_not_auto_discovered():
    names = {m.name for m in discover()}
    assert "markdown-notes" not in names


def test_markdown_notes_manifest_valid():
    m = load_manifest(RECIPE_DIR)
    assert m.name == "markdown-notes"
    assert m.kind == "poll"
    assert m.whitelist == "required"
    assert m.network is False
    assert "partial_refresh" in m.capabilities


def test_markdown_notes_whitelist_incremental_edit_and_delete(isolated_memlog, tmp_path, monkeypatch):
    vault = tmp_path / "demo-vault"
    _write_note(vault / "projects" / "alpha.md", "# Alpha Plan\n\nInitial draft for Demo Alpha.", mtime=1760000000.0)
    _write_note(vault / "daily" / "2026-10-01.md", "Routine standup checklist.", mtime=1760000100.0)
    _write_note(vault / ".obsidian" / "workspace.md", "Hidden file must be skipped.", mtime=1760000200.0)
    _write_note(vault / "README.md", "Root index note.", mtime=1760000300.0)

    monkeypatch.setenv("MEMLOG_MARKDOWN_NOTES_DIR", str(vault))

    m = load_manifest(RECIPE_DIR)
    store = Store()
    wl = Whitelist(store)
    wl.sync()

    # 1) 首次运行：只上报目录单元，不写入未放行正文，也不推进未放行游标
    r1 = run_poll(m, store, wl)
    assert r1["outcome"] == "ok"
    assert r1["stored"] == 0
    convs = {c["conv_id"] for c in store.conversations(source="markdown-notes")}
    assert convs == {"projects", "daily", "root"}
    assert store.get_cursor("markdown-notes") == {"units": {}}

    # 2) 仅放行 projects：补采历史并推进 projects 游标，daily 仍未推进
    wl.set("markdown-notes", "projects", "all")
    r2 = run_poll(m, store, wl)
    assert r2["outcome"] == "ok"
    assert r2["stored"] == 1
    ev = store.get("markdown-notes", "projects/alpha.md")
    assert ev is not None and "Initial draft for Demo Alpha." in ev["text"]
    assert store.get("markdown-notes", "daily/2026-10-01.md") is None

    # 3) 幂等重跑：无变更不重复写入
    r3 = run_poll(m, store, wl)
    assert r3["outcome"] == "ok"
    assert r3["stored"] == 0

    # 4) 修改文件 mtime 后重跑：覆盖更新同一事件
    _write_note(vault / "projects" / "alpha.md", "# Alpha Plan\n\nUpdated milestone v2.", mtime=1760001000.0)
    r4 = run_poll(m, store, wl)
    assert r4["outcome"] == "ok"
    assert r4["stored"] == 1
    ev2 = store.get("markdown-notes", "projects/alpha.md")
    assert ev2 is not None and "Updated milestone v2." in ev2["text"]

    # 5) 局部轮（partial）只采命中目标且不推进全局游标
    wl.set("markdown-notes", "daily", "all")
    cursor_before = store.get_cursor("markdown-notes")
    r5 = run_poll(m, store, wl, partial=True, targets=["daily"])
    assert r5["outcome"] == "ok"
    assert r5["stored"] == 1
    assert store.get("markdown-notes", "daily/2026-10-01.md") is not None
    assert store.get_cursor("markdown-notes") == cursor_before

    # 6) 删除已跟踪文件：完整轮发出 delete 撤回事件
    (vault / "projects" / "alpha.md").unlink()
    r6 = run_poll(m, store, wl)
    assert r6["outcome"] == "ok"
    assert store.get("markdown-notes", "projects/alpha.md") is None


def test_markdown_notes_missing_dir_fails_without_advancing_cursor(isolated_memlog, tmp_path, monkeypatch):
    monkeypatch.setenv("MEMLOG_MARKDOWN_NOTES_DIR", str(tmp_path / "does-not-exist"))
    m = load_manifest(RECIPE_DIR)
    store = Store()
    store.set_cursor("markdown-notes", {"units": {"projects": {"projects/a.md": 123}}})
    wl = Whitelist(store)
    wl.sync()

    res = run_poll(m, store, wl)
    assert res["outcome"] == "failed"
    assert store.get_cursor("markdown-notes") == {"units": {"projects": {"projects/a.md": 123}}}


def test_markdown_notes_ignores_outside_symlinks(isolated_memlog, tmp_path, monkeypatch):
    vault = tmp_path / "demo-vault"
    outside = tmp_path / "outside-secret"
    _write_note(vault / "projects" / "ok.md", "# Safe Note\n\nInside vault.", mtime=1760000000.0)
    _write_note(outside / "leak.md", "# Outside\n\nShould never be read.", mtime=1760000100.0)
    try:
        (vault / "projects" / "escape.md").symlink_to(outside / "leak.md")
        (vault / "linked_dir").symlink_to(outside)
    except OSError:
        pytest.skip("symlinks not supported in this environment")

    monkeypatch.setenv("MEMLOG_MARKDOWN_NOTES_DIR", str(vault))
    m = load_manifest(RECIPE_DIR)
    store = Store()
    wl = Whitelist(store)
    wl.sync()
    assert run_poll(m, store, wl)["outcome"] == "ok"
    wl.set("markdown-notes", "projects", "all")

    res = run_poll(m, store, wl)
    assert res["outcome"] == "ok"
    assert res["stored"] == 1
    assert store.get("markdown-notes", "projects/ok.md") is not None
    assert store.get("markdown-notes", "projects/escape.md") is None
    convs = {c["conv_id"] for c in store.conversations(source="markdown-notes")}
    assert "linked_dir" not in convs


def test_markdown_notes_unreadable_file_does_not_advance_cursor(isolated_memlog, tmp_path, monkeypatch):
    if os.name == "nt" or os.geteuid() == 0:
        pytest.skip("chmod 000 test requires non-root POSIX")
    vault = tmp_path / "demo-vault"
    target = vault / "projects" / "locked.md"
    _write_note(target, "# Locked\n\nTemporary unreadable.", mtime=1760000000.0)
    target.chmod(0o000)
    try:
        monkeypatch.setenv("MEMLOG_MARKDOWN_NOTES_DIR", str(vault))
        m = load_manifest(RECIPE_DIR)
        store = Store()
        wl = Whitelist(store)
        wl.sync()
        assert run_poll(m, store, wl)["outcome"] == "ok"
        wl.set("markdown-notes", "projects", "all")

        r1 = run_poll(m, store, wl)
        assert r1["outcome"] == "ok"
        assert r1["stored"] == 0
        assert store.get_cursor("markdown-notes") == {"units": {}}

        # 恢复权限后下一轮必须自动补采
        target.chmod(0o644)
        r2 = run_poll(m, store, wl)
        assert r2["outcome"] == "ok"
        assert r2["stored"] == 1
        assert store.get("markdown-notes", "projects/locked.md") is not None
    finally:
        target.chmod(0o644)

