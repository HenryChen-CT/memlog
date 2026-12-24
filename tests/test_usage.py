import json

from memlog import mcp_server, paths, usage
from memlog.events import parse_event
from memlog.store import Store


def lines():
    f = paths.state_dir() / "usage.jsonl"
    return [json.loads(x) for x in f.read_text(encoding="utf-8").splitlines()] if f.exists() else []


def test_mcp_calls_are_logged_with_empty_flag(memlog_env, monkeypatch):
    monkeypatch.setattr(mcp_server, "deja_ctx", lambda *a, **kw: "")     # 不调真实的 deja 命令行
    s = Store()
    s.upsert(parse_event({"id": "m1", "conversation": {"id": "c1", "name": "team-chat", "kind": "public"},
                          "ts": "2026-10-19T09:00:00+00:00", "actor": {"id": "u", "name": "Dana"},
                          "text": "template 不复制 Feature Flags"}, source="slack"))
    mcp_server.search_memory("Feature Flags")
    mcp_server.search_memory("完全不存在的词汇组合")
    mcp_server.get_context("slack:不存在的id")
    rows = lines()
    assert [r["tool"] for r in rows] == ["search_memory", "search_memory", "get_context"]
    assert rows[0]["arg"] == "Feature Flags" and rows[0]["empty"] is False and rows[0]["bytes"] > 0
    assert rows[1]["empty"] is True and rows[2]["empty"] is True
    assert all("ms" in r and "cwd" in r and "ts" in r for r in rows)


def test_empty_search_counts_as_empty_without_the_embedding_model(memlog_env, monkeypatch):
    # 没装 Ollama 的机器上搜空的说法不同，原来不算搜空（2026-12-08 公开版的 CI 上才发现：本机一直开着 Ollama）
    from memlog import search
    monkeypatch.setattr(mcp_server, "deja_ctx", lambda *a, **kw: "")
    monkeypatch.setattr(search, "embed", lambda *a, **kw: [])
    Store()
    text = mcp_server.search_memory("完全不存在的词汇组合")
    assert "已完成的检索没有命中" in text and lines()[-1]["empty"] is True


def test_logging_never_breaks_the_tool(memlog_env, monkeypatch):
    monkeypatch.setattr(usage, "_file", lambda: paths.state_dir())   # 指向目录：写不进去
    assert "检索" in mcp_server.search_memory("x")


def test_report_summarises_calls_and_hooks(memlog_env):
    usage.log("mcp", tool="search_memory", arg="a", empty=False, bytes=100, ms=200)
    usage.log("mcp", tool="search_memory", arg="b", empty=True, bytes=20, ms=100)
    usage.log("mcp", tool="get_ticket", arg="PRJ-1", empty=False, bytes=900, ms=50)
    usage.log("hook", event="prompt", tickets=["PRJ-1"], bytes=800)
    text = usage.report(days=7)
    assert "search_memory" in text and "2 次" in text and "搜空 1" in text
    assert "hook 注入 1 次" in text and "PRJ-1" in text
