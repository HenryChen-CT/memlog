from memlog.context import source_phrase, source_summary
from memlog.search import search_memory


def row(source, kind, name, conv_id="c"):
    return {"source": source, "conv_kind": kind, "conv_name": name, "conv_id": conv_id}


def test_phrases_say_private_vs_group_vs_channel():
    assert source_phrase(row("qqdb", "private", "kai")) == "QQ 与 kai 的私聊"
    assert source_phrase(row("qqdb", "group", "Infra Team")) == "QQ 群「Infra Team」"
    assert source_phrase(row("slack", "private", "team-chat")) == "Slack #team-chat"
    assert source_phrase(row("slack", "public", "team-backend")) == "Slack #team-backend"
    assert source_phrase(row("slack", "dm", "dm:Kai Xu")) == "Slack 与 Kai Xu 的私聊"
    assert source_phrase(row("slack", "group-dm", "mpdm-a--b")) == "Slack 多人私聊「mpdm-a--b」"
    assert source_phrase(row("jira", "ticket", "PRJ-1 Bug title", "PRJ-1")) == "Jira PRJ-1"
    assert source_phrase(row("claude-session", "agent-session", "atlas-service · PRJ-1")) == \
        "agent session「atlas-service · PRJ-1」"
    assert source_phrase(row("wechat", "private", "张伟")) == "微信与张伟的私聊"


def test_summary_counts_in_order():
    rows = [row("qqdb", "private", "kai"), row("slack", "private", "team-chat"), row("qqdb", "private", "kai")]
    assert source_summary(rows) == "QQ 与 kai 的私聊（2 条）、Slack #team-chat（1 条）"


def test_search_output_starts_with_source_summary(memlog_env):
    layers = {
        "chat": lambda: [
            {"uid": "qqdb:1", "layer": "x", "id": "1", "text": "这个我觉得可以上uat了", **row("qqdb", "private", "kai")},
            {"uid": "slack:2", "layer": "x", "id": "2", "text": "ok", **row("slack", "private", "team-chat")}],
        "summary": lambda: [{"uid": "summary:day:2026-10-19", "layer": "summary", "kind": "day", "id": "day:2026-10-19",
                             "title": "10-19 日报", "text": "- 结论"}],
    }
    text = search_memory(None, "uat", layers=layers)["text"]
    first = text.splitlines()[1]
    assert first.startswith("本次结果来自：")
    assert "QQ 与 kai 的私聊（1 条）" in first and "Slack #team-chat（1 条）" in first
    assert "机器总结 · day 2026-10-19（1 条）" in first
