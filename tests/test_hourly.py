import json

import pytest

from memlog import paths
from memlog.events import Event
from memlog.hourly import hour_bounds, hour_key, summarize_hour
from memlog.llm import FakeLLM, LLMError
from memlog.store import Store
from memlog.summaries import get_summary

FLOOR = "2026-10-19T00:00:00+00:00"


def ev(id, ts, text, actor="Kai Xu", me=False, source="slack", conv="team-chat", kind="private",
       thread=None):
    return Event(id=id, source=source, conversation={"id": conv, "name": conv, "kind": kind}, ts=ts,
                 actor={"id": actor, "name": actor, "is_me": me}, text=text, thread_id=thread)


def prefixes(*keys):
    f = paths.meta_file("jira", "projects")
    f.parent.mkdir(parents=True, exist_ok=True)
    f.write_text(json.dumps(list(keys)))


def test_hour_key_and_bounds(local_tz):
    assert hour_bounds("2026-10-20T10") == ("2026-10-20T02:00:00+00:00", "2026-10-20T03:00:00+00:00")
    assert hour_key("2026-10-20T02:59:00+00:00") == "2026-10-20T10"


def test_hourly_pass_saves_attributions_and_digests_but_no_summary(memlog_env, local_tz):
    # 2026-11-02 起只归类、不写小时摘要（用户不读，检索里还挤掉原文）
    prefixes("PRJ")
    s = Store()
    s.upsert(ev("a", "2026-10-20T02:10:00+00:00", "sibling 那个 bug 复现了", conv="后端群", kind="group"))
    s.upsert(ev("b", "2026-10-20T02:20:00+00:00", "PRJ-104 改好了", conv="后端群", kind="group"))
    llm = FakeLLM([{
        "segments": [{"ids": ["e1", "e2"], "ticket": "PRJ-104", "topic": "sibling", "reason": "同一件事"}],
        "replied": []}])
    result = summarize_hour(s, llm, "2026-10-20T10", floor=FLOOR)
    assert result["events"] == 2
    assert get_summary(s.db, "hour:2026-10-20T10") is None
    assert not (paths.vault() / "Journal/小时摘要/2026-10-20.md").exists()
    attrs = s.db.execute("select source, id, ticket, status from attributions").fetchall()
    assert [tuple(a) for a in attrs] == [("slack", "a", "PRJ-104", "inferred")]   # b 直接提到，不用推断
    assert s.db.execute("select count(*) from digests where period_key='2026-10-20T10'").fetchone()[0] == 2


def test_unknown_prefix_is_not_attributed(memlog_env, local_tz):
    prefixes("PRJ")
    s = Store()
    s.upsert(ev("a", "2026-10-20T02:10:00+00:00", "x", conv="g", kind="group"))
    llm = FakeLLM([{"summary": "- x [e1]", "segments": [{"ids": ["e1"], "ticket": "UTF-8"}], "replied": []}])
    summarize_hour(s, llm, "2026-10-20T10", floor=FLOOR)
    assert s.db.execute("select count(*) from attributions").fetchone()[0] == 0


def test_empty_hour_makes_no_call(memlog_env, local_tz):
    llm = FakeLLM([])
    assert summarize_hour(Store(), llm, "2026-10-20T10", floor=FLOOR) is None
    assert llm.calls == []


def test_llm_failure_leaves_events_undigested(memlog_env, local_tz):
    s = Store()
    s.upsert(ev("a", "2026-10-20T02:10:00+00:00", "x"))
    with pytest.raises(LLMError):
        summarize_hour(s, FakeLLM([LLMError("down")]), "2026-10-20T10", floor=FLOOR)
    assert s.db.execute("select count(*) from digests").fetchone()[0] == 0


def test_reply_candidates_are_judged_when_i_spoke(memlog_env, local_tz):
    s = Store()
    s.upsert(ev("mine0", "2026-10-19T01:00:00+00:00", "早", actor="Rowan Park", me=True))
    s.upsert(ev("ask", "2026-10-20T01:00:00+00:00", "@Rowan Park 这个怎么弄", actor="Dana Wu"))
    s.upsert(ev("ans", "2026-10-20T02:10:00+00:00", "我看了，按方案 B", actor="Rowan Park", me=True))
    llm = FakeLLM([
        {"summary": "- 前一小时 [e1]", "segments": [], "replied": []},
        {"summary": "- 我答复了方案 B [e1]", "segments": [], "replied": [{"id": "c1", "reason": "e1 就是答复"}]},
    ])
    summarize_hour(s, llm, "2026-10-20T09", floor=FLOOR)
    summarize_hour(s, llm, "2026-10-20T10", floor=FLOOR)
    assert "c1" in llm.calls[1][1] and "这个怎么弄" in llm.calls[1][1]
    assert s.db.execute("select status from replies where id='ask'").fetchone()[0] == "replied_inferred"


def test_corrections_are_given_to_the_model(memlog_env, local_tz):
    s = Store()
    s.upsert(ev("a", "2026-10-20T01:10:00+00:00", "那个 bug", source="qq", conv="g", kind="group"))
    s.upsert(ev("b", "2026-10-20T02:10:00+00:00", "y"))
    s.db.executescript("create table if not exists attributions(source text, id text, ticket text, reason text, "
                       "period_key text, status text, created_at text, primary key(source, id, ticket));")
    s.db.execute("insert into attributions values ('qq','a','PRJ-1','x','2026-10-20T09','rejected','t')")
    s.db.commit()
    llm = FakeLLM([{"summary": "- y [e1]", "segments": [], "replied": []}])
    summarize_hour(s, llm, "2026-10-20T10", floor="2026-10-20T02:00:00+00:00")
    assert "不属于 PRJ-1" in llm.calls[0][1]


def test_segments_without_ticket_go_to_topics(memlog_env, local_tz):
    # 计划 Task 3：没有 ticket 的讨论归到近期话题，或新建话题（一次最多 3 个）
    from memlog import topics
    s = Store()
    s.upsert(ev("a", "2026-10-20T02:10:00+00:00", "扫描工具 权限还是没开"))
    s.upsert(ev("b", "2026-10-20T02:20:00+00:00", "syncd 又掉线了"))
    s.upsert(ev("c", "2026-10-20T02:25:00+00:00", "下午茶喝什么"))
    old = topics.create_topic(s.db, "换 CI 扫描工具")
    topics.link(s.db, old, [("slack", "a0")], "inferred")
    llm = FakeLLM([{
        "summary": "- 讨论了 扫描工具 和 syncd [e1][e2]",
        "segments": [{"ids": ["e1"], "ticket": None, "topic_ref": "T1", "reason": "扫描工具 权限"},
                     {"ids": ["e2"], "ticket": None, "new_topic": "syncd 同步不稳定", "reason": "掉线"},
                     {"ids": ["e3"], "ticket": None, "topic_ref": None, "new_topic": None}],
        "replied": []}])
    summarize_hour(s, llm, "2026-10-20T10", floor=FLOOR)
    assert "## 近期话题\nT1 换 CI 扫描工具" in llm.calls[0][1]
    assert [r["id"] for r in topics.topic_rows(s.db, old)] == ["a"]
    new = [t for t in topics.recent_topics(s.db, days=3650) if t["title"] == "syncd 同步不稳定"]
    assert new and [r["id"] for r in topics.topic_rows(s.db, new[0]["id"])] == ["b"]
    assert len(topics.recent_topics(s.db, days=3650)) == 2                     # 下午茶不建话题
