"""会话级检索：conversation / exclude_sources 过滤、候选会话提示、list_conversations、get_person、
以及 agent session 不再无视 source、不再挤掉聊天原文（2026-11-04）。"""
import pytest

from memlog import mcp_server, search as search_mod
from memlog.events import parse_event
from memlog.filters import event_where
from memlog.raw_search import search_raw
from memlog.store import Store


@pytest.fixture(autouse=True)
def no_embedding(monkeypatch):
    monkeypatch.setattr(search_mod, "embed", lambda texts, **kw: [])      # 不依赖本机 Ollama


def put(s, id, text, source="qqdb", conv="Dana", kind="private", actor="Dana",
        ts="2026-11-02T03:00:00+00:00", name=None):
    conv_ref = {"id": conv, "name": name or conv, "kind": kind}
    s.touch_conversation(source, conv_ref, "allow")
    s.upsert(parse_event({"id": id, "conversation": conv_ref, "ts": ts,
                          "actor": {"id": actor, "name": actor}, "text": text}, source=source))


def test_event_where_limits_to_conversations_and_excludes_sources(memlog_env):
    s = Store()
    put(s, "a", "迁移 active version", conv="Dana")
    put(s, "b", "迁移 active version", conv="kai", actor="kai")
    put(s, "c", "迁移 active version", source="slack", conv="xm", kind="private", actor="Leo")
    only = search_raw(s.db, "迁移 version", convs=[("qqdb", "Dana")])
    assert [r["id"] for r in only] == ["a"]
    assert search_raw(s.db, "迁移 version", convs=[]) == []                 # 没有对得上的会话：什么都不命中
    rest = search_raw(s.db, "迁移 version", exclude=("slack",))
    assert {r["id"] for r in rest} == {"a", "b"}
    where, _ = event_where(convs=[("qqdb", "x")])
    assert "conv_id" in where


def test_session_layer_is_skipped_when_source_or_exclude_says_so(memlog_env):
    s = Store()
    assert set(search_mod.default_layers(s.db, "q")) == {"chat", "session"}
    assert set(search_mod.default_layers(s.db, "q", source="qq")) == {"chat"}      # 原来 source=qq 也混进 session
    assert set(search_mod.default_layers(s.db, "q", exclude=("claude-session",))) == {"chat"}
    assert set(search_mod.default_layers(s.db, "q", source="claude-session")) == {"session"}


def test_chat_leads_but_session_hits_keep_reserved_slots():
    def hit(uid, source, match):
        return {"uid": uid, "source": source, "match": match}
    hits = [hit("s1", "claude-session", "semantic"), hit("x1", "claude-session", "exact"),
            hit("x2", "claude-session", "exact"), hit("c1", "qqdb", "partial"),
            hit("c2", "slack", "exact"), hit("c3", "qqdb", "semantic"), hit("c4", "qqdb", "partial"),
            hit("c5", "qqdb", "exact"), hit("s2", "claude-session", "semantic")]
    out = [h["uid"] for h in search_mod._rank_sources(hits)]
    assert out[:2] == ["c2", "c5"]                        # 前两名是聊天，直接命中在前
    # 之后 session 和聊天交替；直接命中的 session 先占保底位置。聊天的部分命中和语义相近按原来的顺序混排：
    # 部分命中不再固定压过语义相近（只命中一个常见词的消息曾把真正的答案挤出前 5，2026-11-04）
    assert out[2:8] == ["x1", "c1", "x2", "c3", "s1", "c4"]
    assert out[8:] == ["s2"]                              # 剩下的 session 最后
    assert len(out) == len(hits)
    # 没有直接命中的 session 也能占到保底位置（检索回归：被 agent 点开的部分命中 session 不能掉出前 10）
    mixed = [hit("p1", "claude-session", "partial")] + [hit(f"c{i}", "qqdb", "partial") for i in range(10)]
    assert [h["uid"] for h in search_mod._rank_sources(mixed)].index("p1") <= 3
    only_sessions = [hit("x1", "claude-session", "exact"), hit("s1", "claude-session", "semantic")]
    assert [h["uid"] for h in search_mod._rank_sources(only_sessions)] == ["x1", "s1"]   # 没聊天时照常显示


def test_weak_search_names_the_conversation_to_read(memlog_env):
    # 原文里指人的是「她」，查询词「美国」对不上；但查询里的 dana 正是私聊的名字
    s = Store()
    put(s, "q1", "她还没确认 active version", conv="Dana")
    out = search_mod.search_memory(s.db, "dana 美国 她", layers={"chat": lambda: []}, source="qqdb")["text"]
    assert "可能相关的会话：QQ · Dana（私聊，1 条" in out and "get_messages" in out
    out = search_mod.search_memory(s.db, "美国", person="Dana", layers={"chat": lambda: []})["text"]
    assert "QQ · Dana" in out                                     # person 给了也算
    strong = {"uid": "qqdb:q1", "id": "q1", "source": "qqdb", "match": "exact", "layer": "chat", "text": "她还没确认"}
    out = search_mod.search_memory(s.db, "dana", layers={"chat": lambda: [strong]})["text"]
    assert "可能相关的会话" not in out                               # 有直接命中就不加提示


def test_search_tool_conversation_and_exclude_sources(memlog_env):
    s = Store()
    put(s, "a", "active version 一起替换吗", conv="Dana")
    put(s, "b", "active version 一起替换吗", conv="kai", actor="kai")
    put(s, "c", "active version 一起替换吗", source="claude-session", conv="proj", kind="directory", actor="agent")
    out = mcp_server.search_memory("active version", conversation="Dana")
    assert "[QQ · Dana" in out and "kai" not in out and "agent session" not in out
    out = mcp_server.search_memory("active version", exclude_sources="claude-session")
    assert "agent session" not in out and "kai" in out
    miss = mcp_server.search_memory("active version", conversation="nobody")
    assert "没有找到会话" in miss


def test_list_conversations_labels_kinds_per_source_and_filters_by_person(memlog_env):
    s = Store()
    put(s, "a", "qq 私聊", conv="Dana")
    put(s, "b", "slack 私有频道", source="slack", conv="C1", name="team-chat", kind="private", actor="Dana Wu")
    put(s, "c", "别人的群", conv="g1", name="Infra Team", kind="group", actor="Ryan")
    put(s, "d", "agent", source="claude-session", conv="p", name="proj", kind="directory", actor="agent")
    out = mcp_server.list_conversations(person="Dana")
    assert "QQ · Dana（私聊，1 条" in out and "Slack · team-chat（私有频道" in out
    assert "Infra Team" not in out and "proj" not in out
    assert "QQ · Infra Team（群" in mcp_server.list_conversations(source="qq")
    assert "没有符合条件" in mcp_server.list_conversations(person="Dana", since="2027-01-01")


def test_get_person_reads_dm_both_ways_plus_channel_posts(memlog_env):
    s = Store()
    put(s, "dm1", "她还没确认", conv="Dana", actor="Dana", ts="2026-11-02T03:00:00+00:00")
    put(s, "dm2", "好的我明天问", conv="Dana", actor="Rowan", ts="2026-11-02T03:05:00+00:00")
    put(s, "ch1", "channel 里说的", source="slack", conv="C1", name="team-chat", kind="private",
        actor="Dana", ts="2026-11-03T03:00:00+00:00")
    put(s, "other", "和她无关", conv="kai", actor="kai", ts="2026-11-03T04:00:00+00:00")
    put(s, "old", "太早了", conv="Dana", actor="Dana", ts="2026-09-01T03:00:00+00:00")
    out = mcp_server.get_person("Dana", since="2026-10-01")
    assert out.index("她还没确认") < out.index("好的我明天问") < out.index("channel 里说的")
    assert "和她无关" not in out and "太早了" not in out
    assert "共 3 条" in out and "QQ · Dana" in out and "Slack · team-chat" in out
    assert "没有记录" in mcp_server.get_person("Dana", since="2026-12-01")
    assert "没有记录" in mcp_server.get_person("nobody", since="2026-10-01")


def test_near_identical_notifications_collapse_to_one():
    # dm:Jira 的机器人通知开头一样，一次查询前 10 名被占了 6 个（2026-11-04）
    def hit(uid, text, actor="Jira", conv="dm:Jira"):
        return {"uid": uid, "source": "slack", "conv_id": conv, "actor_name": actor, "text": text}
    hits = [hit("j1", "Dana Wu updated the description PRJ-103 Data migration plan v1"),
            hit("j2", "Dana Wu updated the description PRJ-103 Data migration plan v2"),
            hit("j3", "Dana Wu updated the summary PRJ-103"),
            hit("b1", "Dana Wu updated the description PRJ-103 Data migration plan v1", actor="Dana"),
            hit("e1", "")]
    assert [h["uid"] for h in search_mod._dedupe(hits)] == ["j1", "j3", "b1", "e1"]
