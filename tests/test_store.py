import json
import sqlite3
import time

import pytest

from memlog.events import parse_event
from memlog.store import Store

BASE = {
    "id": "m1",
    "conversation": {"id": "g1", "name": "后端群", "kind": "group"},
    "ts": "2026-10-20T03:00:00+00:00",
    "actor": {"id": "kai", "name": "kai", "is_me": False},
    "text": "第一版",
}


def ev(**patch):
    return parse_event({**BASE, **patch}, source="qq")


def test_insert_then_unchanged(memlog_env):
    s = Store()
    assert s.upsert(ev()) == "inserted"
    assert s.upsert(ev()) == "unchanged"


def test_update_bumps_version_and_keeps_first_seen(memlog_env):
    s = Store()
    s.upsert(ev())
    first = s.get("qq", "m1")
    assert s.upsert(ev(text="第二版")) == "updated"
    row = s.get("qq", "m1")
    assert row["text"] == "第二版" and row["version"] == 2
    assert row["first_seen"] == first["first_seen"]


def test_extra_only_change_updates_same_id(memlog_env):
    s = Store()
    s.upsert(ev(extra={"seq": 1024}))
    assert s.upsert(ev(extra={"seq": 2048})) == "updated"   # 拼接修正顺序键
    assert json.loads(s.get("qq", "m1")["extra"])["seq"] == 2048


def test_ocr_lower_confidence_does_not_overwrite(memlog_env):
    s = Store()
    s.upsert(ev(capture="ocr", confidence=0.9, text="周末回去"))
    assert s.upsert(ev(capture="ocr", confidence=0.5, text="周未回去")) == "unchanged"
    assert s.get("qq", "m1")["text"] == "周末回去"


def test_secrets_are_redacted_on_write(memlog_env):
    s = Store()
    s.upsert(ev(text="token=abcd1234efgh5678"))
    assert "abcd1234efgh5678" not in s.get("qq", "m1")["text"]


def test_ocr_same_text_lower_confidence_still_updates_order(memlog_env):
    s = Store()
    s.upsert(ev(capture="ocr", confidence=0.9, extra={"seq": 1024}))
    assert s.upsert(ev(capture="ocr", confidence=0.5, extra={"seq": 2048})) == "updated"
    assert json.loads(s.get("qq", "m1")["extra"])["seq"] == 2048


def test_forget_deletes_and_blocks_reimport(memlog_env):
    s = Store()
    s.upsert(ev())
    assert s.forget("qq", conv_id="g1") == 1
    assert s.get("qq", "m1") is None
    assert s.upsert(ev()) == "tombstoned"


def test_forget_and_purge_unit_safely_unlink_only_slack_images(memlog_env, tmp_path):
    from memlog import paths
    slack_img_dir = paths.state_dir() / "slack" / "images" / "2026-10"
    slack_img_dir.mkdir(parents=True)
    in_dir_1 = slack_img_dir / "F1.png"
    in_dir_2 = slack_img_dir / "F2.png"
    outside = tmp_path / "qq_original.png"
    in_dir_1.write_bytes(b"1")
    in_dir_2.write_bytes(b"2")
    outside.write_bytes(b"qq")

    idx_path = paths.state_dir() / "slack" / "images" / "index.json"
    idx_path.write_text(json.dumps({
        "F1": {"path": str(in_dir_1), "ocr": "a", "status": "ok"},
        "F2": {"path": str(in_dir_2), "ocr": "b", "status": "ok"},
    }), encoding="utf-8")

    s = Store()
    s.upsert(parse_event({
        "id": "C1:1.0",
        "conversation": {"id": "C1", "name": "chat1", "kind": "public"},
        "ts": "2026-10-20T03:00:00+00:00",
        "actor": {"id": "U1", "name": "Kai"},
        "text": "[图片]",
        "attachments": [
            {"type": "image", "local_path": str(in_dir_1)},
            {"type": "image", "local_path": str(outside)},
        ],
    }, source="slack"))
    s.upsert(parse_event({
        "id": "C2:2.0",
        "conversation": {"id": "C2", "name": "chat2", "kind": "public"},
        "ts": "2026-10-20T03:01:00+00:00",
        "actor": {"id": "U1", "name": "Kai"},
        "text": "[图片]",
        "attachments": [
            {"type": "image", "local_path": str(in_dir_2)},
            {"type": "image", "local_path": str(outside)},
        ],
    }, source="slack"))

    # forget dry_run 不删文件
    assert s.forget("slack", conv_id="C1", dry_run=True) == 1
    assert in_dir_1.exists() and outside.exists()

    # forget 真删：只删 state/slack/images 下的 F1.png，绝不删目录外文件
    assert s.forget("slack", conv_id="C1") == 1
    assert not in_dir_1.exists()
    assert outside.exists()

    # purge_unit：删 state/slack/images 下的 F2.png，绝不删目录外文件，并同步清理 index.json
    assert s.purge_unit("slack", "C2") == 1
    assert not in_dir_2.exists()
    assert outside.exists()
    assert json.loads(idx_path.read_text(encoding="utf-8")) == {}


def test_forget_keeps_shared_slack_image_until_last_reference_deleted(memlog_env):
    from memlog import paths
    slack_img_dir = paths.state_dir() / "slack" / "images" / "2026-10"
    slack_img_dir.mkdir(parents=True)
    shared = slack_img_dir / "F_SHARED.png"
    shared.write_bytes(b"shared")
    idx_path = paths.state_dir() / "slack" / "images" / "index.json"
    idx_path.write_text(json.dumps({
        "F_SHARED": {"path": str(shared), "ocr": "shared", "status": "ok"},
    }), encoding="utf-8")

    s = Store()
    for cid, eid in (("C1", "C1:1.0"), ("C2", "C2:2.0")):
        s.upsert(parse_event({
            "id": eid,
            "conversation": {"id": cid, "name": f"chat-{cid}", "kind": "public"},
            "ts": "2026-10-20T03:00:00+00:00",
            "actor": {"id": "U1", "name": "Kai"},
            "text": "[图片]",
            "attachments": [{"type": "image", "file_id": "F_SHARED", "local_path": str(shared)}],
        }, source="slack"))

    # 删除 C1 后，C2 仍引用同一张图，本地文件与 index.json 必须保留
    assert s.forget("slack", conv_id="C1") == 1
    assert shared.exists()
    assert "F_SHARED" in json.loads(idx_path.read_text(encoding="utf-8"))

    # 删除最后一个引用 C2 后，本地文件与 index.json 才同步清理
    assert s.purge_unit("slack", "C2") == 1
    assert not shared.exists()
    assert json.loads(idx_path.read_text(encoding="utf-8")) == {}


def test_cursor_roundtrip(memlog_env):
    s = Store()
    assert s.get_cursor("slack") is None
    s.set_cursor("slack", {"last_run": "x"})
    assert s.get_cursor("slack") == {"last_run": "x"}


def test_timestamps_are_stored_in_utc(memlog_env):
    s = Store()
    s.upsert(ev(ts="2026-10-19T23:29:05.205000-04:00"))
    assert s.get("qq", "m1")["ts"] == "2026-10-20T03:29:05.205000+00:00"


def test_existing_non_utc_rows_are_migrated(memlog_env):
    s = Store()
    s.upsert(ev())
    s.db.execute("update events set ts='2026-10-19T23:00:00-04:00' where id='m1'")
    s.db.execute("delete from cursors where plugin='store:utc-v1'")   # 还没迁移过的老库
    s.db.commit()
    assert Store().get("qq", "m1")["ts"] == "2026-10-20T03:00:00+00:00"


def test_store_is_safe_across_threads(memlog_env):
    # 核心进程里插件线程和整理线程共用 Store；共用一个连接时出现过 InterfaceError（2026-10-21）
    import threading
    s = Store()
    errors = []

    def writer(n):
        try:
            for i in range(200):
                s.upsert(ev(id=f"w{n}-{i}", text=f"消息 {n} {i}"))
        except Exception as e:  # noqa: BLE001
            errors.append(repr(e))

    def reader():
        try:
            for _ in range(400):
                s.health()
                s.count_since("qq", "2026-01-01")
                s.conversations()
        except Exception as e:  # noqa: BLE001
            errors.append(repr(e))

    threads = [threading.Thread(target=writer, args=(n,)) for n in range(3)] + \
              [threading.Thread(target=reader) for _ in range(3)]
    for t in threads:
        t.start()
    for t in threads:
        t.join()
    assert errors == []
    assert s.db.execute("select count(*) from events").fetchone()[0] == 600


def test_unit_id_defaults_to_conversation(memlog_env):
    s = Store()
    s.upsert(ev())
    assert s.get("qq", "m1")["unit_id"] == "g1"


def test_unit_id_from_conversation_unit(memlog_env):
    s = Store()
    e = parse_event({**BASE, "conversation": {"id": "PRJ-1", "name": "PRJ-1 x", "kind": "ticket",
                                               "unit": {"id": "PRJ", "name": "PRJ", "kind": "project"}}}, source="jira")
    s.upsert(e)
    assert s.get("jira", "m1")["unit_id"] == "PRJ"


def test_unit_key_does_not_change_content_hash(memlog_env):
    s = Store()
    s.upsert(ev())
    conv = {**BASE["conversation"], "unit": {"id": "g1", "name": "后端群", "kind": "group"}}
    assert s.upsert(ev(conversation=conv)) == "unchanged"


def test_migrate_unit_id_backfills_old_rows(memlog_env):
    s = Store()
    s.upsert(parse_event({**BASE, "id": "j", "conversation": {"id": "PRJ-105", "name": "x", "kind": "ticket"}},
                         source="jira"))
    s.upsert(parse_event({**BASE, "id": "c", "conversation": {"id": "sess", "name": "x", "kind": "agent-session"},
                          "extra": {"cwd": "/Users/x/repo"}}, source="claude-session"))
    s.upsert(ev())
    s.db.execute("update events set unit_id=null")
    s.db.commit()
    s._migrate_unit_id()
    got = {r["id"]: r["unit_id"] for r in s.db.execute("select id, unit_id from events")}
    assert got == {"j": "PRJ", "c": "/Users/x/repo", "m1": "g1"}


def test_purge_unit_only_removes_that_unit(memlog_env):
    s = Store()
    s.upsert(ev())
    s.upsert(ev(id="m2", conversation={"id": "g2", "name": "别的群", "kind": "group"}))
    from memlog.replies import ensure_replies
    ensure_replies(s.db)
    s.db.execute("insert into replies values ('qq', 'm1', 'pending', null, '2026-10-20T11:00:00+00:00')")
    s.db.commit()
    assert s.purge_unit("qq", "g1") == 1
    assert s.get("qq", "m1") is None and s.get("qq", "m2") is not None
    assert s.db.execute("select count(*) from replies").fetchone()[0] == 0
    assert s.purge_unit("qq", "g1") == 0
    assert s.upsert(ev()) == "inserted"          # 不留 tombstone，重新勾选后可以再采


def test_open_drops_tables_left_by_the_llm_classifier(memlog_env):
    s = Store()
    s.db.executescript("""
        create table summaries(kind text, key text, body text);
        create table digests(source text, id text, period_key text);
        create table attributions(source text, id text, ticket text);
        create table topics(id text);
        create table topic_events(topic_id text, source text, id text);
    """)
    s.db.execute("insert into embeddings(source, id, model, text_hash, dim, vector, updated_at) "
                 "values ('summary', 'day:2026-10-19', 'm', 'h', 1, x'00', 'now')")
    s.set_cursor("summarizer", {"hour": "2026-12-09T16"})
    s.health_update("summarizer", last_ok="2026-12-09T09:00:00+00:00")
    s.db.commit()
    s = Store()
    tables = {r[0] for r in s.db.execute("select name from sqlite_master where type='table'")}
    assert not tables & {"summaries", "digests", "attributions", "topics", "topic_events"}
    assert s.db.execute("select count(*) from embeddings where source='summary'").fetchone()[0] == 0
    assert s.get_cursor("summarizer") is None
    assert "summarizer" not in {r["plugin"] for r in s.health()}


def test_conversation_scope_column(memlog_env):
    s = Store()
    s.touch_conversation("qq", {"id": "g1", "name": "群", "kind": "group"}, "pending")
    assert s.conversations("qq")[0]["scope"] == "all"
    s.set_conversation("qq", "g1", status="allowed", scope="related")
    row = s.conversations("qq")[0]
    assert (row["status"], row["scope"]) == ("allowed", "related")


def test_purge_before_only_old_rows_of_that_source(memlog_env):
    s = Store()
    s.upsert(parse_event({**BASE, "id": "old", "ts": "2026-09-01T00:00:00+00:00",
                          "conversation": {"id": "PRJ-1", "name": "x", "kind": "ticket"}}, source="jira"))
    s.upsert(parse_event({**BASE, "id": "new", "ts": "2026-10-20T00:00:00+00:00",
                          "conversation": {"id": "PRJ-1", "name": "x", "kind": "ticket"}}, source="jira"))
    s.upsert(ev(id="qqold", ts="2026-09-01T00:00:00+00:00"))
    from memlog.replies import ensure_replies
    ensure_replies(s.db)
    s.db.execute("insert into replies values ('jira','old','pending',null,'t')")
    s.db.commit()
    assert s.purge_before("jira", "2026-09-22T00:00:00+00:00") == 1
    assert s.get("jira", "old") is None and s.get("jira", "new") and s.get("qq", "qqold")
    assert s.db.execute("select count(*) from replies").fetchone()[0] == 0
    assert s.purge_before("jira", "2026-09-22T00:00:00+00:00") == 0


def test_open_builds_planner_stats(memlog_env):
    """库从没 ANALYZE 过时，打开 Store 要补上查询规划统计（向量检索加 person 过滤曾因此整层超时）。"""
    s = Store()
    for i in range(200):
        s.upsert(ev(id=f"m{i}", text=f"消息 {i}"))
    s.db.execute("drop table if exists sqlite_stat1")
    s.db.commit()
    reopened = Store()
    tables = {r[0] for r in reopened.db.execute("select tbl from sqlite_stat1")}
    assert "events" in tables


def test_set_text_updates_index_and_version(memlog_env):
    from memlog.events import parse_event
    from memlog.raw_search import search_raw
    s = Store()
    s.upsert(parse_event({"id": "D1:1.0", "conversation": {"id": "D1", "name": "dm:k", "kind": "dm"},
                          "ts": "2026-10-20T04:00:00+00:00", "actor": {"id": "U2", "name": "k"}, "text": "看下"},
                         source="slack"))
    assert s.set_text("slack", "D1:1.0", "看下\n[图片]")
    row = s.get("slack", "D1:1.0")
    assert row["text"] == "看下\n[图片]" and row["version"] == 2 and row["content_hash"] == ""
    assert [h["id"] for h in search_raw(s.db, "图片")] == ["D1:1.0"]
    assert not s.set_text("slack", "D1:1.0", "看下\n[图片]")          # 没变化
    assert not s.set_text("slack", "nope", "x")


def test_utc_migration_runs_only_once(memlog_env, monkeypatch):
    Store()
    monkeypatch.setattr(Store, "_migrate_utc", lambda self: pytest.fail("已经迁移过，不该再扫 events"))
    Store()


def test_reopen_needs_no_write_lock(memlog_env, monkeypatch):
    # 账号名永远补不上时也不能每次打开都写库：别的进程正在写时会卡住
    s = Store()
    s.upsert(ev())
    s.db.execute("insert into handles values ('qq', 'nameless', null, 'rejected', null, null, '2026-10-20')")
    s.db.commit()
    # pragma optimize 另算：小库里的空表永远没有统计，它每次都想 ANALYZE；抢不到锁会跳过
    monkeypatch.setattr(Store, "optimize", lambda self, all_tables=False: None)
    writer = sqlite3.connect(s.path)
    writer.execute("begin immediate")
    try:
        started = time.monotonic()
        Store().close_all()
        assert time.monotonic() - started < 5
    finally:
        writer.rollback()
        writer.close()


def test_wal_size_is_limited(memlog_env):
    assert Store().db.execute("pragma journal_size_limit").fetchone()[0] == 64 * 1024 * 1024


@pytest.mark.parametrize("sql, index", [
    ("select distinct source, conv_id from events where conv_id = 'a' or conv_name = 'a'", "events_conv_name_src"),
    ("select * from events where source = 'qq' and thread_id = 't'", "events_thread"),
])
def test_lookup_uses_index(memlog_env, sql, index):
    plan = " ".join(r["detail"] for r in Store().db.execute("explain query plan " + sql))
    assert index in plan and "SCAN events" not in plan
