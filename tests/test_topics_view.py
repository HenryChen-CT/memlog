import json

from memlog import topics
from memlog.events import parse_event
from memlog.store import Store
from memlog.topic_view import assemble


def put(s, id, text, source="slack", conv="team-chat", thread=None, ts="2026-10-22T02:00:00+00:00",
        actor="Dana Wu", kind="public"):
    data = {"id": id, "conversation": {"id": conv, "name": conv, "kind": kind}, "ts": ts,
            "actor": {"id": actor, "name": actor}, "text": text}
    if thread:
        data["thread_id"] = thread
    s.upsert(parse_event(data, source=source))


def projects():
    from memlog import paths
    f = paths.meta_file("jira", "projects")
    f.parent.mkdir(parents=True, exist_ok=True)
    f.write_text(json.dumps(["PRJ"]))


def jira(key):
    return {"status": "In QA", "title": f"{key} 标题", "assignee": "Rowan Pak", "description": "描述"}


def test_ticket_topic_direct_thread_inferred_and_rejected(memlog_env):
    projects()
    s = Store()
    put(s, "m1", "PRJ-108 这个重名校验有问题", thread="C1:1")
    put(s, "m2", "我看下，是 draft 不算占用", thread="C1:1", ts="2026-10-22T02:05:00+00:00", actor="Rowan")
    put(s, "m3", "alias aka 名字撞了", conv="kai", kind="private", source="qqdb", ts="2026-10-22T03:00:00+00:00")
    put(s, "m4", "无关的消息", conv="kai", kind="private", source="qqdb", ts="2026-10-22T03:10:00+00:00")
    from memlog.hourly import ensure_attributions
    ensure_attributions(s.db)
    s.db.execute("insert into attributions values ('qqdb','m3','PRJ-108','在说 BYO 重名','2026-10-22T11','inferred','x')")
    s.db.execute("insert into attributions values ('qqdb','m4','PRJ-108','误判','2026-10-22T11','inferred','x')")
    s.db.commit()
    topics.reject(s.db, "PRJ-108", "qqdb", "m4")
    text = assemble(s.db, "prj-108", jira_fn=jira)
    assert "[Jira · PRJ-108 · In QA]" in text and "实时" in text
    assert "直接提到" in text and "同 thread" in text and "推断：在说 BYO 重名" in text
    assert "无关的消息" not in text
    assert text.index("这个重名校验有问题") < text.index("draft 不算占用") < text.index("alias aka 名字撞了")


def test_plain_topic_resolves_by_title(memlog_env):
    s = Store()
    put(s, "w1", "扫描工具 的权限还没开，本周继续用 旧扫描")
    tid = topics.create_topic(s.db, "换 CI 扫描工具 的权限")
    topics.link(s.db, tid, [("slack", "w1")], "inferred", "小时摘要归的")
    text = assemble(s.db, "扫描工具 权限", jira_fn=jira)
    assert f"话题 {tid}" in text and "本周继续用 旧扫描" in text and "推断：小时摘要归的" in text


def test_instant_assembly_when_no_topic(memlog_env):
    s = Store()
    put(s, "a", "syncd 经常掉线", thread="C1:9")
    put(s, "b", "同步后加个 toast 提示", thread="C1:9", ts="2026-10-22T02:10:00+00:00")
    hits = [{"source": "slack", "id": "a"}]
    text = assemble(s.db, "syncd 掉线", jira_fn=jira, search_fn=lambda q: hits)
    assert "没有持久话题" in text and "命中" in text and "toast" in text and "同 thread" in text


def test_long_timeline_is_trimmed_keeping_ends(memlog_env):
    projects()
    s = Store()
    for i in range(200):
        put(s, f"x{i}", f"PRJ-1 第 {i} 条讨论 " + "内容" * 30, ts=f"2026-10-2{i // 100}T{(i % 100) // 6:02d}:{i % 6}0:00+00:00")
    text = assemble(s.db, "PRJ-1", jira_fn=jira)
    assert len(text.encode()) <= 8300 and "第 0 条" in text and "第 199 条" in text and "中间省略" in text


def test_ticket_worktree_session_is_included(memlog_env):
    projects()
    s = Store()
    put(s, "x1", "改好了，已提交", source="claude-session", conv="sess-7", kind="agent-session", actor="agent")
    s.db.execute("update events set conv_name='atlas-service · prj-108-bug-acme-create' where id='x1'")
    s.db.commit()
    assert "prj-108-bug-acme-create" in assemble(s.db, "PRJ-108", jira_fn=jira)
