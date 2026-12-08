import json

from memlog import paths
from memlog.events import Event
from memlog.hourly import ensure_attributions
from memlog.llm import FakeLLM
from memlog.store import Store
from memlog.tickets import scan_corrections, tickets_for_day, update_ticket


class FakeJira:
    def issue(self, key):
        return {"title": "Bug when editing the profile", "status": "In UAT", "assignee": "Rowan Park"}


class DownJira:
    def issue(self, key):
        raise OSError("offline")


def prefixes(*keys):
    f = paths.meta_file("jira", "projects")
    f.parent.mkdir(parents=True, exist_ok=True)
    f.write_text(json.dumps(list(keys)))


def ev(id, ts, text, source="slack", conv="team-chat", kind="private", thread=None, actor="Seth Ortiz"):
    return Event(id=id, source=source, conversation={"id": conv, "name": conv, "kind": kind}, ts=ts,
                 actor={"id": actor, "name": actor}, text=text, thread_id=thread)


def seed(s):
    s.upsert(ev("r", "2026-10-20T02:02:00+00:00", "PRJ-104 sibling 同步那里复现了", thread="t"))
    s.upsert(ev("r2", "2026-10-20T02:05:00+00:00", "我看看", thread="t"))          # thread 继承
    s.upsert(ev("a", "2026-10-20T02:10:00+00:00", "那个 bug 复现了", source="qq", conv="后端群", kind="group",
                actor="quinn"))
    ensure_attributions(s.db)
    s.db.execute("insert into attributions values ('qq', 'a', 'PRJ-104', '同一件事', '2026-10-20T10', "
                 "'inferred', '2026-10-20T03:00:00+00:00')")
    s.db.commit()


def page():
    return (paths.vault() / "tickets/PRJ-104.md").read_text()


def test_tickets_for_day(memlog_env, local_tz):
    prefixes("PRJ")
    s = Store()
    seed(s)
    assert tickets_for_day(s.db, "2026-10-20") == ["PRJ-104"]
    assert tickets_for_day(s.db, "2026-10-21") == []


def test_update_ticket_writes_page(memlog_env, local_tz):
    prefixes("PRJ")
    s = Store()
    seed(s)
    llm = FakeLLM([{"conclusion": "根因是 sibling 同步〔x〕", "open": "是否要回填数据"}])
    update_ticket(s, llm, "PRJ-104", "2026-10-20", jira=FakeJira())
    text = page()
    assert text.startswith("# PRJ-104 Bug when editing the profile")
    assert "Jira：In UAT · assignee Rowan Park" in text
    assert "根因是 sibling 同步" in text and "是否要回填数据" in text
    assert "### 2026-10-20" in text and "id=slack:r2" in text
    assert "- [ ] 不属于这个 ticket — " in text and "<!-- attr:qq:a:PRJ-104 -->" in text


def test_second_day_appends_timeline_and_reuses_conclusion(memlog_env, local_tz):
    prefixes("PRJ")
    s = Store()
    seed(s)
    update_ticket(s, FakeLLM([{"conclusion": "结论一", "open": "未决一"}]), "PRJ-104", "2026-10-20",
                  jira=FakeJira())
    s.upsert(ev("n", "2026-10-21T02:00:00+00:00", "PRJ-104 已上 UAT"))
    llm = FakeLLM([{"conclusion": "结论二", "open": "无"}])
    update_ticket(s, llm, "PRJ-104", "2026-10-21", jira=FakeJira())
    text = page()
    assert "### 2026-10-20" in text and "### 2026-10-21" in text
    assert "结论二" in text and "结论一" not in text
    assert "结论一" in llm.calls[0][1]                       # 上一版结论交给了大模型


def test_rerun_same_day_does_not_duplicate_timeline(memlog_env, local_tz):
    prefixes("PRJ")
    s = Store()
    seed(s)
    for _ in range(2):
        update_ticket(s, FakeLLM([{"conclusion": "c", "open": "o"}]), "PRJ-104", "2026-10-20", jira=FakeJira())
    assert page().count("### 2026-10-20") == 1


def test_jira_down_still_writes(memlog_env, local_tz):
    prefixes("PRJ")
    s = Store()
    seed(s)
    update_ticket(s, FakeLLM([{"conclusion": "c", "open": "o"}]), "PRJ-104", "2026-10-20", jira=DownJira())
    assert "Jira 查询失败" in page()


def test_checked_box_rejects_attribution(memlog_env, local_tz):
    prefixes("PRJ")
    s = Store()
    seed(s)
    update_ticket(s, FakeLLM([{"conclusion": "c", "open": "o"}]), "PRJ-104", "2026-10-20", jira=FakeJira())
    f = paths.vault() / "tickets/PRJ-104.md"
    f.write_text(f.read_text().replace("- [ ] 不属于这个 ticket", "- [x] 不属于这个 ticket"))
    assert scan_corrections(s.db) == 1
    assert s.db.execute("select status from attributions").fetchone()[0] == "rejected"
    assert scan_corrections(s.db) == 0
