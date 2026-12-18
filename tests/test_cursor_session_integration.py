"""cursor-session 接入核心 SESSION_SOURCES 后的跨模块行为测试（全用虚构数据）。"""
import pytest

from memlog import feed, hook, mcp_server, search as search_mod, settings, todo, topic_view
from memlog.context import SOURCE_LABELS, source_phrase
from memlog.events import parse_event
from memlog.filters import SESSION_SOURCES
from memlog.store import Store


def _put(store: Store, eid: str, text: str, *, source="cursor-session", conv="cur-1",
         name="atlas-service · PRJ-10 · Fix auth", kind="agent-session",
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
    assert "claude-session" in settings.BASE_SOURCES
    assert "cursor-session" in settings.BASE_SOURCES
    assert SOURCE_LABELS["cursor-session"] == "Cursor"
    assert source_phrase({"source": "cursor-session", "conv_kind": "agent-session", "conv_name": "demo · main"}) == \
        "Cursor session「demo · main」"


def test_search_layers_and_exclude_sources(isolated_env):
    s = isolated_env
    _put(s, "c1", "登录超时配置已修改", source="slack", conv="C1", name="backend", kind="public",
         actor="u1", actor_name="Alice", is_me=False)
    _put(s, "cl1", "登录超时排查结论", source="claude-session", conv="claude-1", name="atlas · main")
    _put(s, "cu1", "登录超时在 Cursor 里修好了", source="cursor-session", conv="cur-1", name="atlas · PRJ-10")

    # 默认检索：chat + session 层都命中（含 cursor-session）
    res_all = search_mod.search_memory(s.db, "登录超时")
    srcs = {h["source"] for h in res_all["hits"]}
    assert {"slack", "claude-session", "cursor-session"} <= srcs

    # exclude_sources="claude-session" 兼容排除两类 agent session
    out_chat_only = mcp_server.search_memory("登录超时", exclude_sources="claude-session")
    assert "Alice" in out_chat_only
    assert "cursor-session" not in out_chat_only
    assert "claude-session" not in out_chat_only

    # 显式 source="cursor-session" 只搜 Cursor
    res_cur = search_mod.search_memory(s.db, "登录超时", source="cursor-session")
    assert {h["source"] for h in res_cur["hits"]} == {"cursor-session"}

    # 显式 source="session" 同时搜 Claude + Cursor
    res_sess = search_mod.search_memory(s.db, "登录超时", source="session")
    assert {h["source"] for h in res_sess["hits"]} == {"claude-session", "cursor-session"}


def test_context_overview_day_topic_todo_feed_hook(isolated_env):
    s = isolated_env
    _put(s, "cu1", "查一下 PRJ-10 为什么报错", source="cursor-session", conv="cur-sess-1",
         name="atlas · PRJ-10 · Fix bug", ts="2026-10-20T08:00:00+00:00",
         extra={"cwd": "/Users/x/code/atlas", "branch": "PRJ-10"})
    _put(s, "cu2", "PRJ-10 已修复并提交", source="cursor-session", conv="cur-sess-1",
         name="atlas · PRJ-10 · Fix bug", actor="agent", actor_name="agent", is_me=False,
         ts="2026-10-20T08:05:00+00:00",
         extra={"cwd": "/Users/x/code/atlas", "branch": "PRJ-10",
                "actions": [{"kind": "edit", "target": "src/app.py"}]})
    _put(s, "s1", "请看下 PRJ-10 的问题", source="slack", conv="C1", name="backend", kind="public",
         actor="u1", actor_name="Alice", is_me=False, ts="2026-10-20T07:50:00+00:00")

    # get_context(session:<id>) 和 get_context(cursor-session:<msg_id>)
    overview = mcp_server.get_context("session:cur-sess-1")
    assert "[Cursor · atlas · PRJ-10 · Fix bug]" in overview
    assert "app.py" in overview
    msg_ctx = mcp_server.get_context("cursor-session:cu2")
    assert "PRJ-10 已修复并提交" in msg_ctx

    # get_day 汇总进 agent session 计数
    day_out = mcp_server.get_day("2026-10-20")
    assert "agent session（2 条" in day_out

    # get_topic 折叠进相关 agent session
    topic_out = topic_view.assemble(s.db, "PRJ-10", jira_fn=lambda k: {"status": "In Progress", "title": "Bug"})
    assert "session:cur-sess-1" in topic_out
    assert "app.py" in topic_out

    # todo.ticket_activity 识别 cursor-session 的 actions
    act = todo.ticket_activity(s.db, "PRJ-10", "2026-10-20T07:00:00+00:00")
    assert act and "atlas · PRJ-10" in act

    # feed.event_dict 暴露 cwd / branch，feed.sources_of("session") 展开两者
    assert feed.sources_of("session") == ["claude-session", "cursor-session"]
    row = s.db.execute("select *, null as person from events where source='cursor-session' and id='cu1'").fetchone()
    ed = feed.event_dict(row)
    assert ed["cwd"] == "/Users/x/code/atlas" and ed["branch"] == "PRJ-10"

    # hook.ticket_context 列出 cursor-session 相关会话
    ctx = hook.ticket_context(s.db, "PRJ-10", current_session="other-sess")
    assert "session:cur-sess-1" in ctx
    assert "Cursor session" in ctx
