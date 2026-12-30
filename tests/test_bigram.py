from memlog import bigram
from memlog.events import parse_event
from memlog.raw_search import search_raw
from memlog.store import Store


def put(s, id, text, ts="2026-10-19T09:00:00+00:00", conv="kai"):
    s.upsert(parse_event({"id": id, "conversation": {"id": conv, "name": conv, "kind": "private"},
                          "ts": ts, "actor": {"id": "k", "name": "kai"}, "text": text}, source="qqdb"))


def test_bigram_text():
    assert bigram.bigram_text("template 名字校验 ok") == "template 名字 字校 校验 ok"
    assert bigram.bigram_text("锁") == "锁"


def test_two_char_term_finds_newest_within_date_filter(memlog_env, monkeypatch):
    # 以前两字词 LIKE 只取最早的 500 条、日期过滤在之后：常用词一多，最新的就漏了
    import memlog.raw_search as rs
    monkeypatch.setattr(rs, "PER_TERM_LIMIT", 5)
    s = Store()
    for i in range(10):
        put(s, f"old{i}", f"template 的名字 {i}", ts=f"2026-09-{10 + i:02d}T09:00:00+00:00")
    put(s, "new", "那个 project 的名字呢", ts="2026-10-22T09:00:00+00:00")
    put(s, "noise", "名单字幕", ts="2026-10-22T09:00:00+00:00")           # 有「名」「字」但不相邻
    hits = search_raw(s.db, "名字", since="2026-10-20")
    assert [h["id"] for h in hits] == ["new"]


def test_index_follows_updates_and_deletes(memlog_env):
    s = Store()
    put(s, "a", "权限不够")
    assert [h["id"] for h in search_raw(s.db, "权限")] == ["a"]
    put(s, "a", "改成发布的事")                                             # 内容变了，索引跟着换
    assert search_raw(s.db, "权限") == [] and [h["id"] for h in search_raw(s.db, "发布")] == ["a"]
    s.forget("qqdb", conv_id="kai")                                     # 删除只动 events，sync 收尾
    bigram.sync(s.db)
    assert s.db.execute("select count(*) from events_bigram_src").fetchone()[0] == 0


def test_sync_backfills_existing_rows(memlog_env):
    s = Store()
    put(s, "a", "权限不够")
    s.db.execute("delete from events_bigram")
    s.db.execute("delete from events_bigram_src")
    s.db.commit()
    assert bigram.sync(s.db) == 1 and [h["id"] for h in search_raw(s.db, "权限")] == ["a"]


def test_sync_skips_full_scan_when_unchanged_and_catches_in_place_update(memlog_env):
    s = Store()
    put(s, "a", "权限不够")
    assert bigram.sync(s.db) == 0
    # 第二次无变化：命中轻量指纹快路径
    assert bigram.sync(s.db) == 0
    meta = s.db.execute("select value from cursors where plugin=?", (bigram.SYNC_META_KEY,)).fetchone()
    assert meta is not None
    # 原地更新文本 + content_hash + updated_at（模拟跳过 upsert 的直接变更）
    s.db.execute(
        "update events set text='发布检查', content_hash='hash-updated', updated_at='2099-01-01T00:00:00+00:00' where id='a'"
    )
    s.db.commit()
    assert bigram.sync(s.db) == 1
    assert [h["id"] for h in search_raw(s.db, "发布")] == ["a"]
    assert search_raw(s.db, "权限") == []


def test_ready_is_cached_per_database_until_ttl(tmp_path, monkeypatch):
    import sqlite3

    def make(name):
        db = sqlite3.connect(tmp_path / name)
        db.executescript("create table events(x); create table events_bigram_src(x);")
        return db

    clock = [1000.0]
    monkeypatch.setattr(bigram.time, "monotonic", lambda: clock[0])
    a, b = make("a.db"), make("b.db")
    b.execute("insert into events values (1)")
    b.commit()
    assert bigram.ready(a) is True and bigram.ready(b) is False      # 不同库不串缓存
    b.execute("insert into events_bigram_src values (1)")
    b.commit()
    clock[0] += bigram.READY_TTL - 1
    assert bigram.ready(b) is False
    clock[0] += 2
    assert bigram.ready(b) is True


def test_sync_invalidates_ready_cache(memlog_env, monkeypatch):
    clock = [2000.0]
    monkeypatch.setattr(bigram.time, "monotonic", lambda: clock[0])
    s = Store()
    put(s, "a", "权限不够")
    s.db.execute("delete from events_bigram")
    s.db.execute("delete from events_bigram_src")
    s.db.commit()
    assert bigram.ready(s.db) is False
    assert bigram.sync(s.db) == 1
    assert bigram.ready(s.db) is True          # sync 补齐后立刻失效缓存，不等 TTL

