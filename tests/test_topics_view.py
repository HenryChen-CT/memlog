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
    f.write_text(json.dumps(["PRJ"]), encoding="utf-8")


def jira(key):
    return {"status": "In QA", "title": f"{key} 标题", "assignee": "Rowan Pak", "description": "描述"}


def test_ticket_topic_direct_and_thread(memlog_env):
    projects()
    s = Store()
    put(s, "m1", "PRJ-108 这个重名校验有问题", thread="C1:1")
    put(s, "m2", "我看下，是 draft 不算占用", thread="C1:1", ts="2026-10-22T02:05:00+00:00", actor="Rowan")
    put(s, "m3", "无关的消息", conv="kai", kind="private", source="qqdb", ts="2026-10-22T03:10:00+00:00")
    text = assemble(s.db, "prj-108", jira_fn=jira)
    assert "[Jira · PRJ-108 · In QA]" in text and "实时" in text
    assert "直接提到" in text and "同 thread" in text
    assert "无关的消息" not in text
    assert text.index("这个重名校验有问题") < text.index("draft 不算占用")


def test_description_is_assembled_from_search(memlog_env):
    s = Store()
    put(s, "a", "syncd 经常掉线", thread="C1:9")
    put(s, "b", "同步后加个 toast 提示", thread="C1:9", ts="2026-10-22T02:10:00+00:00")
    hits = [{"source": "slack", "id": "a"}]
    text = assemble(s.db, "syncd 掉线", jira_fn=jira, search_fn=lambda q: hits)
    assert "按检索即时拼的" in text and "命中" in text and "toast" in text and "同 thread" in text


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


def _scan_keys(db, key):
    """改动前的取法：refs like 全表扫 + 会话名带号的 agent session。"""
    rows = db.execute("select source, id from events where refs like ? or (source='claude-session' and conv_name like ?)",
                      (f'%"{key}"%', f"%{key}%"))
    return sorted((r["source"], r["id"]) for r in rows)


def _direct_keys(db, key):
    return sorted({(r["source"], r["id"]) for r in topics._direct_rows(db, key)})


def _refs_fixture():
    projects()
    s = Store()
    put(s, "m1", "PRJ-1 要发了")
    put(s, "m2", "prj-1 小写的正文，refs 不收")
    put(s, "m3", "PRJ-10 和 PRJ-12 是别的票")
    put(s, "m4", "看下这个", conv="prj-1-fix")                  # 号只在会话名里
    put(s, "m5", "XPRJ-1 不是这张票")
    put(s, "m6", "链接 https://x.test/browse/PRJ-1?a=1 \"引号\"")
    put(s, "m7", "改之前没有号")
    s.set_text("slack", "m7", "改之后提到 PRJ-1")
    put(s, "m8", "原来提到 PRJ-1")
    s.set_text("slack", "m8", "改掉了")
    put(s, "c1", "改好了", source="claude-session", conv="prj-1-bug", kind="agent-session")
    put(s, "c2", "PRJ-1 早期入库的行", source="claude-session", conv="sess", kind="agent-session")
    s.db.execute("update events set text='正文和会话名都没有号，refs 还在' where id='c2'")
    s.db.commit()
    return s


def test_fts_prefilter_matches_like_scan(memlog_env):
    s = _refs_fixture()
    for key in ("PRJ-1", "PRJ-10", "PRJ-12", "PRJ-999"):
        assert _direct_keys(s.db, key) == _scan_keys(s.db, key)
    assert [i for _, i in _direct_keys(s.db, "PRJ-1")] == ["c1", "c2", "m1", "m4", "m6", "m7"]


def test_direct_rows_falls_back_when_fts_is_unavailable(memlog_env):
    s = _refs_fixture()
    expected = _scan_keys(s.db, "PRJ-1")
    for name in ("events_ai", "events_ad", "events_au"):
        s.db.execute(f"drop trigger {name}")
    s.db.execute("drop table events_fts")
    assert _direct_keys(s.db, "PRJ-1") == expected


def test_jira_lookups_run_in_parallel_and_keep_order(memlog_env):
    import threading
    projects()
    s = Store()
    put(s, "m1", "PRJ-1 PRJ-2 PRJ-3 一起发")
    barrier = threading.Barrier(3, timeout=5)

    def slow(key):
        barrier.wait()              # 串行调用的话会超时
        return jira(key)

    text = assemble(s.db, "PRJ-1", jira_fn=slow)
    assert text.index("[Jira · PRJ-1 ·") < text.index("[Jira · PRJ-2 ·") < text.index("[Jira · PRJ-3 ·")


def test_direct_rows_handles_short_key_and_generator_jira_keys(memlog_env):
    from memlog.topic_view import _jira_lines
    from memlog.topics import _direct_rows
    s = Store()
    put(s, "s1", "short ref test")
    s.db.execute("update events set refs='[\"A1\"]' where id='s1'")
    s.db.commit()
    assert [r["id"] for r in _direct_rows(s.db, "A1")] == ["s1"]
    lines = _jira_lines((k for k in ("PRJ-1", "PRJ-2")), jira)
    assert any("PRJ-1" in line for line in lines) and any("PRJ-2" in line for line in lines)

