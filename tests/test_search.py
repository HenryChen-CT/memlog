import time

import pytest

from memlog import search
from memlog.events import parse_event
from memlog.search import search_memory
from memlog.store import Store


@pytest.fixture(autouse=True)
def generous_timeouts(monkeypatch):
    # 生产超时每层只有 0.3～0.9 秒；机器忙时某层超时会让断言偶发失败（2026-10-21 多次出现）。
    # 专门测超时的用例传显式 timeouts，会覆盖这里的默认值。
    monkeypatch.setattr(search, "DEFAULT_TIMEOUTS", {k: 10.0 for k in search.DEFAULT_TIMEOUTS})


def put(s, id, text, ts="2026-10-19T09:00:00+00:00"):
    s.upsert(parse_event({"id": id, "conversation": {"id": "c1", "name": "c1", "kind": "public"},
                          "ts": ts, "actor": {"id": "u", "name": "Rowan Park"}, "text": text},
                         source="slack"))


def test_rrf_ranks_item_found_by_two_layers_first(memlog_env):
    layers = {
        "a": lambda: [{"uid": "x", "id": "x", "text": "x"}],
        "b": lambda: [{"uid": "y", "id": "y", "text": "y"},
                      {"uid": "x", "id": "x", "text": "x"}],
    }
    result = search_memory(None, "q", layers=layers)
    assert [h["uid"] for h in result["hits"]] == ["x", "y"]


def test_one_slow_layer_does_not_block_or_fail_others(memlog_env):
    def slow():
        time.sleep(0.3)
        return [{"uid": "late", "id": "late", "text": "late"}]

    layers = {"fast": lambda: [{"uid": "ok", "id": "ok", "text": "ok"}], "slow": slow}
    start = time.perf_counter()
    result = search_memory(None, "q", layers=layers, timeouts={"fast": 0.2, "slow": 0.05})
    assert time.perf_counter() - start < 0.25
    assert [h["uid"] for h in result["hits"]] == ["ok"]
    assert any("slow" in n and "超时" in n for n in result["notes"])


def test_chat_hit_gets_context(memlog_env):
    s = Store()
    for i in range(5):
        put(s, f"m{i}", f"消息 {i}", ts=f"2026-10-19T09:0{i}:00+00:00")
    layers = {"chat": lambda: [{"uid": "slack:m2", "layer": "chat", "source": "slack",
                                "id": "m2", "text": "消息 2"}]}
    result = search_memory(s.db, "消息", layers=layers)
    assert "消息 1" in result["text"] and "消息 3" in result["text"]
    assert "[Slack · c1 · Rowan Park · " in result["text"]


def test_text_is_at_most_4kb(memlog_env):
    layers = {"note": lambda: [{"uid": f"n{i}", "id": f"n{i}", "text": "很长的内容" * 300}
                               for i in range(12)]}
    result = search_memory(None, "q", layers=layers)
    assert len(result["text"].encode()) <= 4096


def test_timings_are_reported(memlog_env):
    result = search_memory(None, "q", layers={"summary": lambda: []})
    assert "summary" in result["timings"]
    assert result["timings"]["summary"] >= 0


def test_default_search_has_no_deja_layer(memlog_env):
    # 2026-10-21 用户定：deja 0.23 每次 0.2～2.3 秒、几乎都超时，返回的又全是 memlog 已存的 Claude 会话
    from memlog import search
    from memlog.store import Store
    # Jira 当前状态由 agent 用 Jira MCP 查；机器总结层 2026-11-02 去掉
    assert set(search.default_layers(Store().db, "x")) == {"chat", "session"}


def test_every_hit_shows_an_id_usable_by_get_context(memlog_env, monkeypatch):
    # M2 验收里多道题的答题 agent 想用 get_context 核对原文，但结果里没有可用的 id
    from memlog import search
    from memlog.events import parse_event
    from memlog.store import Store
    s = Store()
    s.upsert(parse_event({"id": "C9:1.5", "conversation": {"id": "C9", "name": "team-chat", "kind": "public"},
                          "ts": "2026-10-19T09:00:00+00:00", "actor": {"id": "U1", "name": "Rowan Park"},
                          "text": "换掉 lintx，用来检查代码风格的"}, source="slack"))
    layers = {
        "chat": search.default_layers(s.db, "lintx")["chat"],
        "session": lambda: [{"layer": "session", "uid": "session:abc", "id": "abc", "text": "镜像"}],
    }
    text = search.search_memory(s.db, "lintx", layers=layers)["text"]
    assert "[id=slack:C9:1.5]" in text and "[id=session:abc]" in text


def _session(s, id, text, conv="sess-1", ts="2026-10-19T08:29:00+00:00"):
    from memlog.events import parse_event
    s.upsert(parse_event({"id": id, "conversation": {"id": conv, "name": "PRJ/105 · uat", "kind": "agent-session"},
                          "ts": ts, "actor": {"id": "agent", "name": "agent"}, "text": text,
                          "thread_id": conv, "capture": "file"}, source="claude-session"))


def test_session_layer_searches_memlogs_own_sessions(memlog_env, monkeypatch):
    # deja 在有活跃会话时会超时（M2 验收）；Claude Code 会话改由 memlog 自己的数据检索
    from memlog import search
    from memlog.store import Store
    s = Store()
    _session(s, "a1", "QA（DEV 集群）实测通过。跑的是 a1b2c3d 镜像")
    r = search.search_memory(s.db, "a1b2c3d", layers={"session": search.default_layers(s.db, "a1b2c3d")["session"]})
    assert "a1b2c3d" in r["text"] and "[id=claude-session:a1]" in r["text"]
    assert "所属会话 session:sess-1" in r["text"]


def test_chat_layer_still_excludes_sessions(memlog_env):
    from memlog import search
    from memlog.store import Store
    s = Store()
    _session(s, "a1", "镜像 a1b2c3d")
    assert search.chat_hits(s.db, "a1b2c3d") == []


def test_deja_supplement_drops_claude_harness(memlog_env, monkeypatch):
    from memlog import deja
    text = ("1. [claude] PRJ/105 · cccc3333-0000-0000-0000-000000000003 · 1 match · updated 2026-10-19\n- … a\n"
            "2. [codex] api · bbbb2222-0000-0000-0000-000000000002 · 1 match · updated 2026-06-27\n- … b\n")
    monkeypatch.setattr(deja, "query_bridge", lambda *a, **kw: text)
    assert [h["id"] for h in deja.deja_search("x", skip_harnesses={"claude"})] == ["bbbb2222-0000-0000-0000-000000000002"]


def test_long_summary_does_not_crowd_out_other_hits(memlog_env):
    # M3 回归（2026-10-21 验收第 13 题）：整篇 ticket 页排第一，把 4KB 占满，后面带答案的 session 消息被截掉
    body = "\n".join([f"- 时间线第 {i} 条，和问题无关的流转记录" * 3 for i in range(80)]
                     + ["- QA 实测用的镜像是 a1b2c3d"])
    layers = {
        "summary": lambda: [{"uid": "summary:ticket:PRJ-1", "layer": "summary", "kind": "ticket", "id": "ticket:PRJ-1",
                             "title": "PRJ-1 页面", "text": body, "sources": [f"slack:m{i}" for i in range(300)]}],
        "chat": lambda: [{"uid": f"slack:x{i}", "id": f"x{i}", "text": f"第 {i} 条聊天：答案在这里"} for i in range(3)],
    }
    text = search_memory(None, "QA 镜像", layers=layers)["text"]
    assert len(text.encode()) <= 4096
    assert all(f"第 {i} 条聊天" in text for i in range(3))
    assert "a1b2c3d" in text                       # 摘录取包含关键词的行，而不是开头
    assert "get_context" in text and "slack:m299" not in text


def test_single_hit_capped_at_quarter_budget(memlog_env):
    layers = {"a": lambda: [{"uid": "big", "id": "big", "text": "长" * 3000}] +
              [{"uid": f"s{i}", "id": f"s{i}", "text": f"短结果 {i}"} for i in range(3)]}
    text = search_memory(None, "q", layers=layers)["text"]
    assert all(f"短结果 {i}" in text for i in range(3))


def test_query_embedding_shared_and_bounded(memlog_env, monkeypatch):
    # 并发验收时 Ollama 排队：查询向量原来各层各算一次、超时 5 秒，聊天层整层超时，关键词结果也丢了（2026-10-21）
    s = Store()
    put(s, "w1", "换掉 lintx，用来检查代码风格的")
    calls = []

    def slow_embed(texts, model=None, timeout=5.0, url=None):
        calls.append(timeout)
        time.sleep(min(timeout, 3.0))
        return []
    monkeypatch.setattr(search, "embed", slow_embed)
    monkeypatch.setattr(search, "QUERY_EMBED_TIMEOUT", 0.05)
    result = search.search_memory(s.db, "lintx 风格")
    assert "slack:w1" in [h["uid"] for h in result["hits"]]
    assert calls == [0.05]
    assert search.VECTOR_DOWN_NOTE in result["notes"]


@pytest.mark.parametrize("query, expected", [("Acme Portal", ["slack:w1"]), ("unrelated", [])])
def test_semantic_deadline_does_not_discard_keyword_results(memlog_env, monkeypatch, query, expected):
    from threading import Event

    s = Store()
    put(s, "w1", "Acme Portal")
    release = Event()
    def blocked_vector(*args, **kwargs):
        release.wait(5)
        return []

    monkeypatch.setattr(search, "search_vector", blocked_vector)
    try:
        result = search.search_memory(s.db, query, source="slack", timeouts={"chat": 0.5})
    finally:
        release.set()
    assert [h["uid"] for h in result["hits"]] == expected
    assert "chat 层语义超时" in result["notes"]
    if not expected:
        assert "部分检索未完成" in result["text"]
        assert "没有找到相关记录" not in result["text"]


def test_session_layer_finds_by_meaning(memlog_env, monkeypatch):
    # session 原来只有关键词检索：问「扫描工具」搜不到写着「检查漏洞」的原文
    import numpy as np
    from memlog import search
    from memlog.store import Store
    from memlog.vector import maintain_embeddings
    s = Store()
    _session(s, "a1", "换掉 lintx，用来检查代码风格的")
    _session(s, "a2", "今天午饭吃什么")

    def fake_embed(texts, model=None, timeout=5.0, url=None):
        return [np.array([1.0, 0.0]) if ("风格" in t or "扫描" in t) else np.array([0.0, 1.0]) for t in texts]
    assert maintain_embeddings(s, embed_fn=fake_embed) >= 2        # session 消息也算向量
    monkeypatch.setattr(search, "embed", fake_embed)
    hits = search.session_hits(s.db, "安全扫描工具")
    assert [h["uid"] for h in hits][:1] == ["claude-session:a1"]


def test_exact_keyword_hits_not_displaced_by_vector_noise(memlog_env, monkeypatch):
    # 2026-10-21 复测第 13 题：查「a1b2c3d」时向量层返回一批不相干的消息，按同等权重交替合并后，
    # 写着「QA（DEV 集群）实测通过」的精确命中被挤出前 8 条
    import numpy as np
    from memlog import search
    from memlog.store import Store
    from memlog.vector import maintain_embeddings
    s = Store()
    for i in range(6):
        _session(s, f"hit{i}", f"第 {i} 条提到镜像 a1b2c3d", ts=f"2026-10-19T08:{i:02d}:00+00:00")
    for i in range(10):
        _session(s, f"noise{i}", f"不相干的内容 {i}", ts=f"2026-10-19T09:{i:02d}:00+00:00")

    def fake_embed(texts, model=None, timeout=5.0, url=None):
        return [np.array([1.0, 0.0]) if ("不相干" in t or t == "a1b2c3d") else np.array([0.0, 1.0]) for t in texts]
    maintain_embeddings(s, embed_fn=fake_embed)
    monkeypatch.setattr(search, "embed", fake_embed)
    uids = [h["uid"] for h in search.session_hits(s.db, "a1b2c3d")]
    assert {f"claude-session:hit{i}" for i in range(6)} <= set(uids)
    assert uids[:6] == sorted(uids[:6], key=lambda u: not u.startswith("claude-session:hit")) and \
        all(u.startswith("claude-session:hit") for u in uids[:6])


def test_source_qq_also_searches_qqdb(memlog_env):
    # QQ 换成本地库后数据在 qqdb 下；按说明传 source="qq" 以前什么都搜不到
    s = Store()
    s.upsert(parse_event({"id": "c-1", "conversation": {"id": "u1", "name": "kai", "kind": "private"},
                          "ts": "2026-10-22T09:00:00+00:00", "actor": {"id": "u1", "name": "kai"},
                          "text": "那个 project 的名字呢"}, source="qqdb"))
    from memlog.raw_search import search_raw
    assert [r["id"] for r in search_raw(s.db, "project 名字", source="qq")] == ["c-1"]


def test_results_say_how_strong_the_match_is(memlog_env):
    # 借鉴 deja：只有语义相近 / 部分关键词时要说出来，别让 agent 当成确定答案
    exact = {"layer": "chat", "uid": "slack:1", "id": "1", "source": "slack", "text": "lintx 权限", "all_terms": True}
    partial = {"layer": "chat", "uid": "slack:2", "id": "2", "source": "slack", "text": "lintx", "all_terms": False}
    semantic = {"layer": "chat", "uid": "slack:3", "id": "3", "source": "slack", "text": "漏洞扫描", "score": 0.61}
    merged = search._keyword_then_rrf([exact, partial], [semantic])
    labels = {h["uid"]: search._match_label(h) for h in merged}
    assert labels == {"slack:1": "【直接命中】", "slack:2": "【部分关键词】", "slack:3": "【语义相近 0.61】"}
    weak = search.search_memory(None, "lintx 权限", layers={"chat": lambda: search._keyword_then_rrf([], [semantic])})
    assert "没有原文同时包含全部关键词" in weak["text"] and "【语义相近 0.61】" in weak["text"]
    strong = search.search_memory(None, "lintx 权限", layers={"chat": lambda: search._keyword_then_rrf([exact], [])})
    assert "没有原文同时包含全部关键词" not in strong["text"]


def test_user_judgements_show_and_reorder(memlog_env):
    # 借鉴 deja：用户标过的结果带上标记；标有用的排前面，标错的排最后
    from memlog import mcp_server
    from memlog.judgements import mark
    s = Store()
    for i, text in enumerate(["lintx 权限 A", "lintx 权限 B", "lintx 权限 C"]):
        s.upsert(parse_event({"id": f"m{i}", "conversation": {"id": "C9", "name": "team-chat", "kind": "public"},
                              "ts": f"2026-10-19T0{i}:00:00+00:00", "actor": {"id": "U1", "name": "Rowan"},
                              "text": text}, source="slack"))
    mark(s.db, "slack:m0", "wrong", "已经过时")
    mark(s.db, "slack:m2", "useful")
    r = search.search_memory(s.db, "lintx 权限", layers={"chat": search.default_layers(s.db, "lintx 权限")["chat"]})
    uids = [h["uid"] for h in r["hits"]]
    assert uids[0] == "slack:m2" and uids[-1] == "slack:m0"
    assert "〔用户标记有误：已经过时〕" in r["text"] and "〔用户标记有用〕" in r["text"]
    assert mcp_server.get_context("slack:m0").startswith("〔用户标记有误：已经过时〕")
    assert "verdict 只能是" in mcp_server.mark_result("slack:m1", "maybe")


def test_note_when_query_vector_unavailable(memlog_env, monkeypatch):
    s = Store()
    put(s, "m1", "换 CI 扫描工具")
    monkeypatch.setattr(search, "embed", lambda texts, **kw: [])
    result = search_memory(s.db, "扫描工具")
    assert search.VECTOR_DOWN_NOTE in result["notes"]
    assert search.VECTOR_DOWN_NOTE in result["text"]
    assert [h["id"] for h in result["hits"]] == ["m1"]


def test_no_vector_note_when_query_vector_ok(memlog_env, monkeypatch):
    import numpy as np
    s = Store()
    put(s, "m1", "换 CI 扫描工具")
    monkeypatch.setattr(search, "embed", lambda texts, **kw: [np.ones(4, dtype=np.float32)])
    result = search_memory(s.db, "扫描工具")
    assert search.VECTOR_DOWN_NOTE not in result["notes"]
