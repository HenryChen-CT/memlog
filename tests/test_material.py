from pathlib import Path
from memlog import filters
from memlog.events import Event
from memlog.material import collect, expand, mark_digested, render
from memlog.store import Store

FLOOR, END, START = "2026-10-19T00:00:00+00:00", "2026-10-20T03:00:00+00:00", "2026-10-20T02:00:00+00:00"


def ev(id, ts, text, conv="team-chat", source="slack", actor="Kai Xu", me=False,
       thread=None, kind="private", extra=None):
    return Event(id=id, source=source, conversation={"id": conv, "name": conv, "kind": kind},
                 ts=ts, actor={"id": actor, "name": actor, "is_me": me}, text=text,
                 thread_id=thread, extra=extra or {})


def material(s):
    return render(collect(s.db, FLOOR, END), period_start=START)


def test_render_groups_by_conversation_and_expands_refs(memlog_env, local_tz):
    s = Store()
    s.upsert(ev("a", "2026-10-20T02:16:00+00:00", "发下 uat @Rowan Park", thread="t"))
    s.upsert(ev("b", "2026-10-20T02:35:00+00:00", "@Kai Xu UAT 发布好了", actor="Rowan Park", me=True))
    m = material(s)
    assert "## Slack · team-chat" in m.text
    assert "e1 10:16 Kai Xu：发下 uat @Rowan Park  {thread t1}" in m.text
    assert "e2 10:35 我：@Kai Xu UAT 发布好了" in m.text
    out = expand("已发布 [e2]", m.ids)
    assert out == "已发布 〔Slack · team-chat · Rowan Park · 10-20 10:35 · id=slack:b〕"
    assert expand("e99 不认识", m.ids) == "e99 不认识"


def test_late_messages_are_marked(memlog_env, local_tz):
    s = Store()
    s.upsert(ev("old", "2026-10-19T15:10:00+00:00", "昨晚的消息"))
    assert "e1 10-19 23:10（迟到） Kai Xu：昨晚的消息" in material(s).text


def test_digested_events_are_not_collected_again(memlog_env, local_tz):
    s = Store()
    s.upsert(ev("a", "2026-10-20T02:16:00+00:00", "x"))
    mark_digested(s.db, collect(s.db, FLOOR, END), "2026-10-20T10")
    assert collect(s.db, FLOOR, END) == []


def test_floor_and_end_bound_the_window(memlog_env, local_tz):
    s = Store()
    s.upsert(ev("before", "2026-10-18T02:00:00+00:00", "x"))
    s.upsert(ev("after", "2026-10-20T05:00:00+00:00", "y"))
    assert collect(s.db, FLOOR, END) == []


def test_sessions_are_compressed_to_my_prompts(memlog_env, local_tz):
    s = Store()
    conv = "atlas-service · PRJ-105"
    for i in range(12):
        s.upsert(ev(f"q{i}", f"2026-10-20T02:{i:02d}:00+00:00", f"提问{i}", conv=conv, source="claude-session",
                    actor="我", me=True, kind="agent-session", extra={"cwd": "/x/app"}))
    s.upsert(ev("ans", "2026-10-20T02:30:00+00:00", "很长的回答" * 100, conv=conv, source="claude-session",
                actor="agent", kind="agent-session", extra={"cwd": "/x/app"}))
    m = material(s)
    assert "s1 atlas-service · PRJ-105（13 条）" in m.text
    assert m.text.count("  - 我：") == 8 and "很长的回答" not in m.text
    assert len(m.rows) == 13                         # 全部算作已消化


def test_memlog_dev_sessions_are_left_out(memlog_env, local_tz):
    s = Store()
    s.upsert(ev("d", "2026-10-20T02:00:00+00:00", "开发 memlog", conv=f"{filters.dev_project()} · main",
                source="claude-session", actor="我", me=True, kind="agent-session",
                extra={"cwd": str(Path(filters.__file__).resolve().parents[1])}))
    m = material(s)
    assert "开发 memlog" not in m.text and len(m.rows) == 1


def test_bots_are_labelled(memlog_env, local_tz):
    s = Store()
    s.upsert(ev("c", "2026-10-20T02:10:00+00:00", "频道总结", actor="Claude", extra={"is_bot": True}))
    assert "Claude（机器人）：频道总结" in material(s).text


def test_long_material_is_trimmed(memlog_env, local_tz):
    s = Store()
    for i in range(5):
        s.upsert(ev(f"l{i}", f"2026-10-20T02:1{i}:00+00:00", "长" * 600))
    m = render(collect(s.db, FLOOR, END), period_start=START, max_chars=2000)
    assert len(m.text) < 2000 and "长" * 200 in m.text


def test_shorten_and_restore_citations():
    from memlog.material import restore, shorten
    text = "A 〔Slack · c · x · 10-20 10:16 · id=slack:a〕〔QQ · g · y · 10-20 10:17 · id=qq:b〕 B 〔Slack · c · x · 10-20 10:16 · id=slack:a〕"
    short, refs = shorten(text)
    assert short == "A [r1][r2] B [r1]"
    assert restore("结论 [r2]，另见 r1 和 [r9]", refs) == \
        "结论 〔QQ · g · y · 10-20 10:17 · id=qq:b〕，另见 〔Slack · c · x · 10-20 10:16 · id=slack:a〕 和 [r9]"


def test_session_material_pairs_prompts_with_results_and_actions():
    from memlog.material import render
    rows = [
        {"source": "claude-session", "conv_id": "s1", "conv_name": "app · PRJ-102", "id": "p1", "is_me": 1,
         "ts": "2026-10-22T08:20:00+00:00", "text": "查 gradlecheck 失败", "extra": "{}", "actor_name": "我"},
        {"source": "claude-session", "conv_id": "s1", "conv_name": "app · PRJ-102", "id": "r1", "is_me": 0,
         "ts": "2026-10-22T08:53:00+00:00", "text": "SpotBugs 报的，已修复并合进 develop", "actor_name": "agent",
         "extra": '{"actions": [{"kind": "commit", "target": "PRJ-102 combine filters"}]}'},
    ]
    text = render(rows, "2026-10-22T08:00:00+00:00").text
    assert "我：查 gradlecheck 失败" in text and "→ 结果：SpotBugs 报的，已修复并合进 develop" in text
    assert "→ 动作：提交「PRJ-102 combine filters」" in text


def test_senders_lists_who_sent_each_short_ref(memlog_env, local_tz):
    from memlog.material import senders, shorten
    s = Store()
    s.upsert(ev("owen", "2026-10-20T02:59:00+00:00", "我直接提 pr 给你们 review 可以么", source="qqdb",
                conv="Atlas<>data", actor="路人甲"))
    s.upsert(ev("mine", "2026-10-20T03:00:00+00:00", "好的", actor="Rowan Park", me=True))
    _, refs = shorten("A 〔QQ · Atlas<>data · 路人甲 · 10-20 10:59 · id=qqdb:owen〕"
                      "B 〔Slack · team-chat · Rowan Park · 10-20 11:00 · id=slack:mine〕"
                      "C 〔Slack · … · id=slack:gone〕")
    legend = senders(refs, s.db)
    assert "- r1：路人甲" in legend
    assert "- r2：我" in legend
    assert "r3" not in legend                    # 库里没有的出处不列
    assert senders({}, s.db) == ""


def test_local_only_sources_are_not_collected(memlog_env, local_tz):
    s = Store()
    s.upsert(ev("a", "2026-10-20T02:16:00+00:00", "slack 原文"))
    s.upsert(ev("b", "2026-10-20T02:17:00+00:00", "qq 原文", source="qqdb", conv="kai"))
    rows = collect(s.db, FLOOR, END, exclude=("qq", "qqdb", "murmur"))
    assert [r["id"] for r in rows] == ["a"]
    assert [r["id"] for r in collect(s.db, FLOOR, END)] == ["a", "b"]
