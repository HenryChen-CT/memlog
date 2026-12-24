"""写锁不能跨着慢查询拿着（2026-12-01 早上的事故）。

核心按后台优先级跑，库的页不在缓存里、又有别的程序在读写磁盘时，一次读页平均要等约 8 毫秒
（实测比平时慢 36 倍），平时几十毫秒的全表扫描变成几分钟。有三处代码先执行一条 DELETE（哪怕一行都没删到，
SQLite 的写锁也从这一刻拿到 commit），再做这些扫描，别的线程等 30 秒就报 database is locked，那一轮采集作废。
"""
import sqlite3
from pathlib import Path

from memlog import bigram, people, replies
from memlog.events import Event
from memlog.store import Store


def other_can_write(store) -> bool:
    """另一个连接现在能不能马上写（不等）。"""
    conn = sqlite3.connect(store.path, timeout=0)
    try:
        conn.execute("insert into cursors values ('probe', '1', 'x') on conflict(plugin) do update set value='1'")
        conn.commit()
        return True
    except sqlite3.OperationalError:
        return False
    finally:
        conn.close()


def ev(id, source, actor, conv="后端群", kind="group", actor_id=None, text="x", me=False,
       ts="2026-10-20T02:00:00+00:00", thread=None):
    return Event(id=id, source=source, conversation={"id": conv, "name": conv, "kind": kind}, ts=ts,
                 actor={"id": actor_id or actor, "name": actor, "is_me": me}, text=text, thread_id=thread)


def test_people_suggest_reads_without_the_write_lock(memlog_env, monkeypatch):
    s = Store()
    s.upsert(ev("s1", "slack", "Quinn Li", conv="C1", kind="private", actor_id="U1"))
    s.upsert(ev("q1", "qqdb", "quinn", actor_id="u_quinn"))
    seen = []
    score = people._score
    monkeypatch.setattr(people, "_score", lambda *a: seen.append(other_can_write(s)) or score(*a))
    assert [p["target"] for p in people.suggest(s.db)] == ["Quinn Li"]
    assert seen and all(seen)
    assert [c["actor_id"] for c in people.pending(s.db)] == ["u_quinn"]      # 建议照样写进去了


def test_replies_refresh_reads_without_the_write_lock(memlog_env, monkeypatch):
    s = Store()
    s.upsert(ev("mine", "slack", "Rowan Park", me=True, ts="2026-10-19T01:00:00+00:00"))
    s.upsert(ev("b", "slack", "Dana Wu", text="@Rowan Park 这个也要支持", ts="2026-10-20T03:30:00+00:00", thread="b"))
    seen = []
    rule = replies.rule_reply
    monkeypatch.setattr(replies, "rule_reply", lambda db, row: seen.append(other_can_write(s)) or rule(db, row))
    replies.refresh(s.db, now="2026-10-21T00:00:00+00:00")
    assert seen == [True]
    assert [r["id"] for r in replies.pending(s.db)] == ["b"]


def test_bigram_sync_commits_in_batches(memlog_env, monkeypatch):
    s = Store()
    for i in range(3):
        s.upsert(ev(f"m{i}", "qqdb", "kai", text=f"权限不够 {i}"))
    s.db.execute("delete from events_bigram")
    s.db.execute("delete from events_bigram_src")
    s.db.commit()
    seen = []
    index_row = bigram.index_row
    monkeypatch.setattr(bigram, "index_row", lambda *a: seen.append(other_can_write(s)) or index_row(*a))
    assert bigram.sync(s.db, batch=1) == 3
    assert seen == [True, True, True]              # 每批写完就 commit：下一批开始前别人能写
    assert s.db.execute("select count(*) from events_bigram_src").fetchone()[0] == 3
    assert other_can_write(s)


def test_poll_round_survives_a_locked_database(memlog_env, monkeypatch):
    # 采集线程写库等不到锁：记不下错误也不能让线程带着异常退出，要照常安排一分钟后重试
    import time
    from memlog import supervisor
    from memlog.plugin import Manifest
    slack = Manifest(name="slack", kind="poll", command=["true"], dir=Path("."), interval=900)
    monkeypatch.setattr(supervisor, "discover", lambda: [slack])
    sup = supervisor.Supervisor(sensors=type("S", (), {"stop": lambda *a, **k: None, "start": lambda *a, **k: None})())

    def locked(*a, **k):
        raise sqlite3.OperationalError("database is locked")
    monkeypatch.setattr(supervisor, "run_poll", locked)
    monkeypatch.setattr(sup.store, "health_update", locked)
    sup.next_poll["slack"] = time.time() + 900
    sup._run_poll(slack)
    assert 55 < sup.next_poll["slack"] - time.time() <= 60 and sup.poll_failures["slack"] == 1


def test_whitelist_sync_does_not_rewrite_unchanged_rows(memlog_env, monkeypatch):
    # 原来每分钟给每个会话各写一次 listed=1（869 个会话 = 每分钟 869 次提交）
    from memlog.whitelist import Whitelist
    s = Store()
    w = Whitelist(s)
    for i in range(3):
        w.allowed("qqdb", {"id": f"群{i}", "name": f"群{i}", "kind": "group"})
    s.upsert(ev("m1", "qqdb", "kai", conv="群0"))
    w.sync()
    writes = []
    real = s.set_conversation
    monkeypatch.setattr(s, "set_conversation", lambda *a, **k: writes.append((a, k)) or real(*a, **k))
    w.sync()
    assert writes == []
    import json
    from memlog import paths
    menu = json.loads(paths.whitelist_state().read_text(encoding="utf-8"))["qqdb"]
    assert {c["id"]: c["events"] for c in menu} == {"群0": 1, "群1": 0, "群2": 0}


def test_housekeeping_spaces_out_the_table_scans(memlog_env, monkeypatch):
    # 两字词索引的核对（两次全表扫描）和 optimize 不用每分钟跑；待确认账号数（又一次扫描）也缓存着
    from memlog import supervisor
    monkeypatch.setattr(supervisor, "discover", lambda: [])
    sup = supervisor.Supervisor(sensors=type("S", (), {"stop": lambda *a, **k: None, "start": lambda *a, **k: None})())
    monkeypatch.setenv("MEMLOG_EMBED", "0")
    calls = []
    monkeypatch.setattr(supervisor, "bigram_sync", lambda db: calls.append("bigram"))
    monkeypatch.setattr(sup.store, "optimize", lambda *a, **k: calls.append("optimize"))
    monkeypatch.setattr(people, "pending_count", lambda db: calls.append("pending") or 0)
    sup.housekeeping()
    sup.housekeeping()
    assert sorted(calls) == ["bigram", "optimize", "pending"]
    sup.last_run = {k: v - 3700 for k, v in sup.last_run.items()}           # 一小时以后
    sup.health._pending = (sup.health._pending[0] - 700, 0)
    sup.housekeeping()
    assert sorted(calls) == ["bigram", "bigram", "optimize", "optimize", "pending", "pending"]
