from datetime import datetime, timezone

from memlog import todo
from memlog.events import parse_event
from memlog.store import Store


NOW = datetime(2026, 10, 23, 8, 0, tzinfo=timezone.utc)


def get_todo(s):
    return todo.build(s.db, days=3, now=NOW)


def put(s, id, text, source="qqdb", conv="kai", kind="private", actor="kai", me=False,
        ts="2026-10-23T02:15:00+00:00", extra=None, thread=None):
    s.upsert(parse_event({"id": id, "conversation": {"id": conv, "name": conv, "kind": kind}, "ts": ts,
                          "thread_id": thread,
                          "actor": {"id": actor, "name": actor, "is_me": me}, "text": text,
                          "extra": extra or {}}, source=source))


def test_qq_private_message_is_waiting_until_i_reply(memlog_env):
    # QQ 私聊以前不在待回复候选里（候选只看 slack/qq/wechat，私聊只认 Slack 的 dm）
    s = Store()
    put(s, "c-1", "PRJ-107 review下")
    put(s, "c-2", "那个 project 的名字呢", ts="2026-10-23T03:00:00+00:00")
    text = get_todo(s)
    assert "review下" in text and "那个 project 的名字呢" in text
    put(s, "c-3", "好的我看下", actor="Rowan", me=True, ts="2026-10-23T03:30:00+00:00")
    text = get_todo(s)
    assert "review下" not in text and "待我回复（0 条）" in text


def test_assigned_ticket_todo_until_worked_on(memlog_env):
    s = Store()
    put(s, "j1", "Leo Ming assigned PRJ-109 [UAT][AFTER]Sync settings from parent project from Leo Ming ⟶ you",
        source="slack", conv="dm:Jira", kind="dm", actor="Jira", extra={"is_bot": True})
    text = get_todo(s)
    assert "PRJ-109 [UAT][AFTER]Sync settings from parent project（" in text      # 标题里的 from 不能截掉
    put(s, "x1", "已修复并提交", source="claude-session", conv="sess-1", kind="agent-session", actor="agent",
        ts="2026-10-23T05:00:00+00:00",
        extra={"actions": [{"kind": "commit", "target": "PRJ-109 sync settings from parent"}]})
    text = get_todo(s)
    assert "还没动的 ticket（0 个）" in text and "已经在处理的（1 个）" in text


def jira_bot(s, id, text, ts):
    put(s, id, text, source="slack", conv="dm:Jira", kind="dm", actor="Jira", ts=ts, extra={"is_bot": True})


def test_subtask_created_for_me_is_todo(memlog_env):
    # 建子任务时直接指给我，机器人只发 created，不发 assigned（PRJ-111 漏过）
    s = Store()
    jira_bot(s, "j1", "@Owen Zhao created a Sub-task PRJ-111 [UAT][AFTER] backfill missing default region",
             "2026-10-23T02:47:00+00:00")
    text = get_todo(s)
    assert "还没动的 ticket（1 个）" in text and "PRJ-111 [UAT][AFTER] backfill missing default region（" in text


def test_reassigned_away_or_closed_ticket_is_not_todo(memlog_env):
    s = Store()
    jira_bot(s, "j1", "Owen Jiayi assigned PRJ-110 Audit page: show recent changes… "
                      "from Owen Jiayi ⟶ you", "2026-10-22T10:00:00+00:00")
    jira_bot(s, "j2", "@Owen Zhao created a Sub-task PRJ-106 [UAT][AFTER] clean up stale items",
             "2026-10-22T11:00:00+00:00")
    jira_bot(s, "j3", "Kai Li assigned PRJ-108 [bug] Signup: validate duplicate usernames… "
                      "from Unassigned ⟶ you", "2026-10-22T12:00:00+00:00")
    assert "还没动的 ticket（3 个）" in get_todo(s)
    jira_bot(s, "j4", "Owen Jiayi assigned PRJ-110 Audit page: show recent changes… "
                      "from you ⟶ Leo Ming", "2026-10-23T01:00:00+00:00")
    jira_bot(s, "j5", "Owen Jiayi transitioned PRJ-106 [UAT][AFTER] clean up stale items from To Do ⟶ Cancelled",
             "2026-10-23T01:10:00+00:00")
    text = get_todo(s)
    assert "还没动的 ticket（1 个）" in text and "PRJ-108" in text
    assert "PRJ-110" not in text and "PRJ-106" not in text


def test_jira_comment_mentioning_me_waits_for_reply(memlog_env):
    # Jira 评论里 @ 我以前不算待回复（Ethan 在 PRJ-101 的提问漏过）
    s = Store()
    put(s, "PRJ-101:comment:2", "@Rowan Pak earlier note", source="jira", conv="PRJ-101", kind="ticket",
        thread="PRJ-101", actor="Rowan Pak", me=True, ts="2026-10-21T01:00:00+00:00")
    jira = dict(source="jira", conv="PRJ-101", kind="ticket", thread="PRJ-101", actor="Ethan Harper")
    put(s, "PRJ-101:comment:3", "@Grace Zhou @Rowan Pak: five questions before they go to QA", **jira)
    put(s, "PRJ-101:comment:4", "@Grace Zhou unrelated follow-up", ts="2026-10-23T02:20:00+00:00", **jira)
    text = get_todo(s)
    assert "five questions" in text and "unrelated follow-up" not in text
    put(s, "PRJ-101:comment:5", "the list is owned by Grace", source="jira", conv="PRJ-101", kind="ticket",
        thread="PRJ-101", actor="Rowan Pak", me=True, ts="2026-10-23T03:00:00+00:00")
    assert "待我回复（0 条）" in get_todo(s)
