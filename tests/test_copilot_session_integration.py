"""copilot-session 接入核心 SESSION_SOURCES 后的跨模块行为测试（全用虚构数据）。"""
import pytest

from memlog import feed, hook, mcp_server, search as search_mod, settings, todo, topic_view
from memlog.context import SOURCE_LABELS, source_phrase
from memlog.events import parse_event
from memlog.filters import SESSION_SOURCES
from memlog.store import Store


def _put(store: Store, eid: str, text: str, *, source="copilot-session", conv="cop-1",
         name="atlas-service · PRJ-20 · Fix auth", kind="agent-session",
         actor="me", actor_name="我", is_me=True, ts="2026-10-20T08:00:00+00:00", extra=None):
    store.upsert(parse_event({
        "id": eid,
        "conversation": {"id": conv, "name": name, "kind": kind},
        "ts": ts,
        "actor": {"id": actor, "name": actor_name, "is_me": is_me},
        "text": text,
        "thread_id": conv if source in SESSION_SOURCES else None,
        "capture": "file" if source in SESSION_SOURCES else "api",
        "extra": extra or {},
    }, source=source))


@pytest.fixture
def isolated_env(tmp_path, monkeypatch):
    monkeypatch.setenv("MEMLOG_HOME", str(tmp_path))
    monkeypatch.setattr(search_mod, "embed", lambda texts, **kw: None)
    (tmp_path / "config.toml").write_text('[refs]\nprefixes = ["PRJ"]\n', encoding="utf-8")
    mcp_server._stores.clear()
    s = Store()
    yield s
    s.close_thread()
    mcp_server._stores.clear()


def test_base_sources_and_labels():
    assert "copilot-session" in SESSION_SOURCES
    assert "copilot-session" in settings.BASE_SOURCES
    assert SOURCE_LABELS["copilot-session"] == "Copilot"
    assert source_phrase({"source": "copilot-session", "conv_kind": "agent-session", "conv_name": "demo · main"}) == \
        "Copilot session「demo · main」"


def test_search_layers_single_cross_and_exclude_sources(isolated_env):
    s = isolated_env
    _put(s, "c1", "缓存击穿配置已修改", source="slack", conv="C1", name="backend", kind="public",
         actor="u1", actor_name="Alice", is_me=False)
    _put(s, "cl1", "缓存击穿排查结论", source="claude-session", conv="claude-1", name="atlas · main")
    _put(s, "cu1", "缓存击穿在 Cursor 里分析过", source="cursor-session", conv="cur-1", name="atlas · main")
    _put(s, "co1", "缓存击穿在 Copilot 里修好了", source="copilot-session", conv="cop-1", name="atlas · PRJ-20")

    for source in ("codex-session", "antigravity-session"):
        _put(s, source, "缓存击穿复核", source=source, conv=source, name="atlas · review")
    # 默认检索：chat + 全部 session 层命中
    res_all = search_mod.search_memory(s.db, "缓存击穿")
    assert {"slack", "claude-session", "cursor-session", "copilot-session"} <= {h["source"] for h in res_all["hits"]}

    # exclude_sources="claude-session" 兼容排除全部 agent session
    out_chat_only = mcp_server.search_memory("缓存击穿", exclude_sources="claude-session")
    assert "Alice" in out_chat_only
    for src in SESSION_SOURCES:
        assert src not in out_chat_only

    # 仅排除 copilot-session：保留 claude-session + cursor-session
    res_no_cop = search_mod.search_memory(s.db, "缓存击穿", exclude=("copilot-session",))
    srcs_no_cop = {h["source"] for h in res_no_cop["hits"]}
    assert {"slack", "claude-session", "cursor-session"} <= srcs_no_cop
    assert "copilot-session" not in srcs_no_cop

    # 显式 source="copilot-session" 只搜 Copilot
    res_cop = search_mod.search_memory(s.db, "缓存击穿", source="copilot-session")
    assert {h["source"] for h in res_cop["hits"]} == {"copilot-session"}

    # 显式 source="session" 跨源搜全部 agent session
    res_sess = search_mod.search_memory(s.db, "缓存击穿", source="session")
    assert {h["source"] for h in res_sess["hits"]} == set(SESSION_SOURCES)

    # 显式 source="session" + exclude=("cursor-session",) 保留 claude + copilot
    res_sess_excl = search_mod.search_memory(s.db, "缓存击穿", source="session", exclude=("cursor-session",))
    assert {h["source"] for h in res_sess_excl["hits"]} == set(SESSION_SOURCES) - {"cursor-session"}


def test_context_day_topic_todo_feed_hook_and_refresh_alias(isolated_env):
    s = isolated_env
    _put(s, "co1", "查一下 PRJ-20 为什么报错", source="copilot-session", conv="cop-sess-1",
         name="atlas · PRJ-20 · Fix cache", ts="2026-10-20T08:00:00+00:00",
         extra={"cwd": "/Users/x/code/atlas", "branch": "PRJ-20"})
    _put(s, "co2", "PRJ-20 已修复并提交", source="copilot-session", conv="cop-sess-1",
         name="atlas · PRJ-20 · Fix cache", actor="agent", actor_name="agent", is_me=False,
         ts="2026-10-20T08:05:00+00:00",
         extra={"cwd": "/Users/x/code/atlas", "branch": "PRJ-20",
                "actions": [{"kind": "edit", "target": "src/cache.py"}]})
    _put(s, "s1", "请看下 PRJ-20 的缓存问题", source="slack", conv="C1", name="backend", kind="public",
         actor="u1", actor_name="Alice", is_me=False, ts="2026-10-20T07:50:00+00:00")

    overview = mcp_server.get_context("session:cop-sess-1")
    assert "[Copilot · atlas · PRJ-20 · Fix cache]" in overview
    assert "cache.py" in overview
    msg_ctx = mcp_server.get_context("copilot-session:co2")
    assert "PRJ-20 已修复并提交" in msg_ctx

    day_out = mcp_server.get_day("2026-10-20")
    assert "agent session（2 条" in day_out

    topic_out = topic_view.assemble(s.db, "PRJ-20", jira_fn=lambda k: {"status": "In Progress", "title": "Cache"})
    assert "session:cop-sess-1" in topic_out
    assert "cache.py" in topic_out

    act = todo.ticket_activity(s.db, "PRJ-20", "2026-10-20T07:00:00+00:00")
    assert act and "atlas · PRJ-20" in act

    assert feed.sources_of("session") == list(SESSION_SOURCES)
    row = s.db.execute("select *, null as person from events where source='copilot-session' and id='co1'").fetchone()
    ed = feed.event_dict(row)
    assert ed["cwd"] == "/Users/x/code/atlas" and ed["branch"] == "PRJ-20"

    ctx = hook.ticket_context(s.db, "PRJ-20", current_session="other-sess")
    assert "session:cop-sess-1" in ctx
    assert "Copilot session" in ctx

    assert mcp_server.REFRESH_ALIASES["copilot"] == "copilot-session"
