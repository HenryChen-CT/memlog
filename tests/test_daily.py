import json

from memlog import paths
from memlog.daily import build_day
from memlog.events import Event
from memlog.llm import FakeLLM
from memlog.material import mark_digested
from memlog.store import Store
from memlog.summaries import get_summary, save_summary


def ev(id, ts, text, source="slack", actor="Kai Xu", me=False, conv="team-chat", kind="private",
       extra=None):
    return Event(id=id, source=source, conversation={"id": conv, "name": conv, "kind": kind}, ts=ts,
                 actor={"id": actor, "name": actor, "is_me": me}, text=text, extra=extra or {})


def journal(day="2026-10-20"):
    return (paths.vault() / "Journal" / f"{day}.md").read_text()


def test_build_day_writes_all_sections(memlog_env, local_tz):
    s = Store()
    s.upsert(ev("mine0", "2026-10-19T01:00:00+00:00", "早", actor="Rowan Park", me=True))
    s.upsert(ev("k", "2026-10-20T02:16:00+00:00", "@Rowan Park 发下 uat"))
    s.upsert(ev("j", "2026-10-20T03:00:00+00:00", "PRJ-105 状态：Code Review → In QA", source="jira",
                actor="Rowan Park", me=True, conv="PRJ-105", kind="ticket"))
    s.upsert(ev("q", "2026-10-20T02:00:00+00:00", "生成测试文档", source="claude-session", actor="我", me=True,
                conv="sess1", kind="agent-session"))
    save_summary(s.db, "hour", "2026-10-20T10", "10:00", "- Kai 让我发 UAT 〔Slack · … · id=slack:k〕",
                 period_start="2026-10-20T02:00:00+00:00", period_end="2026-10-20T03:00:00+00:00")
    llm = FakeLLM([{"overview": "今天主要在发 UAT。",
                    "topics": [{"title": "PRJ-105 发 UAT", "ticket": "PRJ-105",
                                "body": "Kai 让我发 UAT [r1]"}]}])
    build_day(s, llm, "2026-10-20")
    text = journal()
    for heading in ("## 概览", "## 讨论", "### PRJ-105 发 UAT", "## 谁找过我", "## 待我回复", "## 我做了什么"):
        assert heading in text
    assert "Kai Xu（1 次）" in text
    assert "PRJ-105 状态：Code Review → In QA" in text
    assert "sess1（1 条" in text and "生成测试文档" in text
    assert "id=slack:k" in text.split("## 待我回复")[1]
    assert "Kai 让我发 UAT [r1]" in llm.calls[0][1]         # 大模型拿到的是小时摘要，出处换成短编号
    assert "id=slack:k" not in llm.calls[0][1]
    assert "Kai 让我发 UAT 〔Slack · … · id=slack:k〕" in text.split("## 讨论")[1]   # 输出换回完整出处
    assert get_summary(s.db, "day:2026-10-20")["title"] == "2026-10-20 日报"


def test_day_without_hour_summaries_skips_llm(memlog_env, local_tz):
    s = Store()
    llm = FakeLLM([])
    build_day(s, llm, "2026-10-20")
    assert llm.calls == [] and "当天没有聊天记录" in journal()


def test_late_messages_are_listed(memlog_env, local_tz):
    s = Store()
    s.upsert(ev("old", "2026-10-19T03:00:00+00:00", "前一天的", source="qq", conv="后端群", kind="group"))
    mark_digested(s.db, [{"source": "qq", "id": "old"}], "2026-10-20T09")
    build_day(s, FakeLLM([]), "2026-10-20")
    assert "1 条 10-19 的消息今天才采到（QQ「后端群」）" in journal()


def test_user_edited_journal_gets_an_update_section(memlog_env, local_tz):
    s = Store()
    build_day(s, FakeLLM([]), "2026-10-20")
    f = paths.vault() / "Journal/2026-10-20.md"
    f.write_text("我自己的笔记\n")
    build_day(s, FakeLLM([]), "2026-10-20")
    text = f.read_text()
    assert text.startswith("我自己的笔记") and "## 更新 " in text and "### 待我回复" in text


def test_daily_prompt_lists_who_sent_each_ref(memlog_env, local_tz):
    """出处换成 [r1] 后发送人会丢；曾把群里的陌生 QQ 昵称写成「我」，所以另附对照表。"""
    s = Store()
    s.upsert(ev("owen", "2026-10-20T02:59:00+00:00", "我直接提 pr", source="qqdb", conv="Atlas<>data",
                actor="路人甲"))
    save_summary(s.db, "hour", "2026-10-20T10", "10:00",
                 "- 路人甲 问 Nate 〔QQ · Atlas<>data · 路人甲 · 10-20 10:59 · id=qqdb:owen〕",
                 period_start="2026-10-20T02:00:00+00:00", period_end="2026-10-20T03:00:00+00:00")
    llm = FakeLLM([{"overview": "x", "topics": []}])
    build_day(s, llm, "2026-10-20")
    system, user = llm.calls[0]
    assert "- r1：路人甲" in user and "「我」以这里为准" in user
    assert "不能改写成「我」" in system
