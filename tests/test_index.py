from memlog.events import parse_event
from memlog.store import Store


def ev(id, text, source="slack", conv="team-chat"):
    return parse_event({"id": id, "conversation": {"id": conv, "name": conv, "kind": "public"},
                        "ts": "2026-10-19T09:02:13+00:00", "actor": {"id": "U1", "name": "Rowan Park"},
                        "text": text}, source=source)


def fts(s, term):
    return [r[0] for r in s.db.execute("select rowid from events_fts where events_fts match ?", (f'"{term}"',))]


def test_insert_update_delete_keep_index_in_sync(memlog_env):
    s = Store()
    s.upsert(ev("m1", "接口版本号：billing-api-interface:2.1.0"))
    assert len(fts(s, "接口版本")) == 1
    s.upsert(ev("m1", "改成别的内容了"))
    assert fts(s, "接口版本") == [] and len(fts(s, "别的内容")) == 1
    s.forget("slack", conv_id="team-chat")
    assert fts(s, "别的内容") == []


def test_existing_rows_are_backfilled(memlog_env):
    s = Store()
    s.upsert(ev("m1", "换掉 lintx，用来检查代码风格的"))
    s.db.execute("drop table events_fts")
    for t in ("events_ai", "events_ad", "events_au"):
        s.db.execute(f"drop trigger {t}")
    s2 = Store()                       # 重新打开时自动建表并回填
    assert len(fts(s2, "检查代码风格")) == 1
