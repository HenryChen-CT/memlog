from datetime import datetime, timedelta, timezone

from memlog import paths, topics
from memlog.events import parse_event
from memlog.llm import FakeLLM
from memlog.store import Store
from memlog.topic_pages import archive_stale, scan_topic_corrections, topics_for_day, update_topic


def put(s, id, text, ts="2026-10-22T03:00:00+00:00"):
    s.upsert(parse_event({"id": id, "conversation": {"id": "C1", "name": "team-chat", "kind": "public"},
                          "ts": ts, "actor": {"id": "U1", "name": "Dana Wu"}, "text": text}, source="slack"))


def test_topic_page_correction_and_archive(memlog_env, local_tz):
    s = Store()
    put(s, "a", "syncd 又掉线了")
    put(s, "b", "下午茶喝什么")
    tid = topics.create_topic(s.db, "syncd 同步不稳定")
    topics.link(s.db, tid, [("slack", "a"), ("slack", "b")], "inferred", "小时摘要")
    assert topics_for_day(s.db, "2026-10-22") == [tid]
    llm = FakeLLM([{"conclusion": "syncd 经常掉线 [r1]", "open": "要不要加 toast"}])
    update_topic(s, llm, tid, "2026-10-22")
    page = next((paths.vault() / "topics").glob("*.md"))
    text = page.read_text()
    assert "# syncd 同步不稳定" in text and "syncd 经常掉线" in text and "不属于这个话题" in text
    lines = [ln.replace("- [ ]", "- [x]", 1) if f":slack:b -->" in ln else ln for ln in text.splitlines()]
    page.write_text("\n".join(lines) + "\n")                         # 用户勾掉「下午茶」那条
    assert scan_topic_corrections(s.db) == 1
    assert [r["id"] for r in topics.topic_rows(s.db, tid)] == ["a"]
    later = datetime.now(timezone.utc) + timedelta(days=40)
    assert archive_stale(s.db, now=later) == 1
    assert topics.recent_topics(s.db, days=3650) == []
