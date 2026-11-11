from memlog import paths
from memlog.compare import compare_day
from memlog.events import Event
from memlog.llm import FakeLLM
from memlog.store import Store


def test_compare_day_writes_report_and_touches_nothing(memlog_env, local_tz):
    s = Store()
    s.upsert(Event(id="a", source="qq", conversation={"id": "g", "name": "后端群", "kind": "group"},
                   ts="2026-10-20T02:10:00+00:00", actor={"id": "x", "name": "x"}, text="sibling bug"))
    llms = {"claude-opus-5-5": FakeLLM([{"summary": "- A [e1]", "segments": [{"ids": ["e1"], "ticket": "PRJ-1"}]}]),
            "claude-sonnet-5-5": FakeLLM([{"summary": "- B [e1]", "segments": []}])}
    path = compare_day(s, llms, "2026-10-20")
    text = path.read_text()
    assert "## 10:00" in text and "- A" in text and "- B" in text and "PRJ-1" in text
    assert "id=qq:a" in text
    for table in ("digests", "summaries", "attributions"):
        if s.db.execute("select count(*) from sqlite_master where name=?", (table,)).fetchone()[0]:
            assert s.db.execute(f"select count(*) from {table}").fetchone()[0] == 0
    assert path.parent == paths.vault_memlog_dir() / "评测"
    assert "| claude-opus-5-5 | 100 | 50 |" in text
