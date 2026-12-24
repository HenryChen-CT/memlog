import json

from memlog import paths
from memlog.events import parse_event
from memlog.migrate_whitelist import FOCUS_SLACK, MIGRATE_SOURCES, migrate, run
from memlog.store import Store


def _add(store, source, conv, msg_id, text="hi"):
    store.upsert(parse_event({"id": msg_id, "conversation": conv, "ts": "2026-10-22T00:00:00+00:00",
                              "actor": {"id": "u", "name": "Alice"}, "text": text}, source=source))


def _seed(store):
    _add(store, "slack", {"id": "C-focus", "name": FOCUS_SLACK[0], "kind": "public"}, "s1")
    _add(store, "slack", {"id": "C-other", "name": "general", "kind": "public"}, "s2")
    _add(store, "slack", {"id": "D1", "name": "张三", "kind": "dm"}, "s3")
    _add(store, "jira", {"id": "PRJ-1", "name": "登录问题", "kind": "ticket",
                         "unit": {"id": "PRJ", "name": "PRJ", "kind": "project"}}, "j1")
    _add(store, "claude-session", {"id": "sess-1", "name": "repo · app · main", "kind": "session",
                                   "unit": {"id": "/Users/x/repo/app", "name": "repo · app",
                                            "kind": "directory"}}, "c1")
    _add(store, "qq", {"id": "g1", "name": "群", "kind": "group"}, "q1")
    # QQ 自己带白名单：用户明确 deny 的状态迁移不能动
    store.touch_conversation("qq", {"id": "g1", "name": "群", "kind": "group"}, "denied")
    store.set_conversation("qq", "g1", status="denied")


def test_migrate_sets_scopes_by_source(memlog_env):
    s = Store()
    _seed(s)
    summary = migrate(s)
    assert summary == {"slack": 3, "jira": 1, "claude-session": 1}

    convs = {(c["source"], c["conv_id"]): c for c in s.conversations()}
    assert convs[("slack", "C-focus")]["status"] == "allowed"
    assert convs[("slack", "C-focus")]["scope"] == "all"
    assert convs[("slack", "C-other")]["scope"] == "related"
    assert convs[("slack", "D1")]["scope"] == "all"
    assert convs[("jira", "PRJ")]["scope"] == "all"
    assert convs[("jira", "PRJ")]["kind"] == "project"
    assert convs[("claude-session", "/Users/x/repo/app")]["name"] == "repo · app"
    assert convs[("claude-session", "/Users/x/repo/app")]["kind"] == "directory"
    # QQ 的状态原样保留
    assert convs[("qq", "g1")]["status"] == "denied"

    assert json.loads(paths.allow_file("slack").read_text(encoding="utf-8")) == ["C-focus", "C-other", "D1"]
    assert json.loads(paths.scope_file("slack").read_text(encoding="utf-8")) == {
        "C-focus": "all", "C-other": "related", "D1": "all"}
    assert json.loads(paths.allow_file("jira").read_text(encoding="utf-8")) == ["PRJ"]


def test_migrate_is_idempotent(memlog_env):
    s = Store()
    _seed(s)
    first = migrate(s)
    second = migrate(s)
    assert first == second
    convs = {(c["source"], c["conv_id"]): c for c in s.conversations()}
    assert convs[("slack", "C-other")]["scope"] == "related"


def test_run_makes_backup_before_migrating(memlog_env):
    s = Store()
    _seed(s)
    summary, backup = run(s)
    assert summary["slack"] == 3
    assert backup is not None and backup.exists()
    assert backup.name.endswith("-before-whitelist.db")
    assert backup.parent == paths.state_dir()
    # 备份里有迁移前的数据
    import sqlite3
    conn = sqlite3.connect(backup)
    try:
        assert conn.execute("select count(*) from events").fetchone()[0] == 6
    finally:
        conn.close()


def test_cli_whitelist_migrate(memlog_env, capsys):
    from memlog.cli import main
    _seed(Store())
    assert main(["whitelist-migrate"]) == 0
    out = capsys.readouterr().out
    assert "slack" in out and "放行单元 3" in out and "合计放行 5" in out


def test_migrate_sources_constant():
    assert MIGRATE_SOURCES == ("slack", "jira", "claude-session")


def test_migrate_replaces_stale_ticket_and_session_rows(memlog_env):
    """旧模型的 conversations 行是 ticket / session 级；迁移后应只剩项目 / 目录单元。"""
    s = Store()
    _seed(s)
    s.touch_conversation("jira", {"id": "PRJ-1", "name": "PRJ-1 登录问题", "kind": "ticket"}, "allowed")
    s.touch_conversation("claude-session", {"id": "sess-1", "name": "分支", "kind": "agent-session"}, "allowed")
    migrate(s)
    jira_ids = [c["conv_id"] for c in s.conversations("jira")]
    session_ids = [c["conv_id"] for c in s.conversations("claude-session")]
    assert jira_ids == ["PRJ"]
    assert session_ids == ["/Users/x/repo/app"]
    assert "- [x] PRJ <!-- jira:PRJ -->" in (paths.vault_memlog_dir() / "白名单.md").read_text(encoding="utf-8")
