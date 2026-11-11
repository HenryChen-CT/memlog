"""话题索引（计划 docs/plans/2026-10-22-topics.md Task 2、4）。

用户问「某件事」，要的是这件事在所有来源里的完整上下文；ticket 只是事情的一种锚点。话题两种：
- ticket 话题：id 就是 ticket 号。归属 = 直接提到（events.refs 里有这个号）+ 同 thread 展开 + 推断。
  直接提到和同 thread 查询时现算、不落表，避免和事件表不同步；推断沿用小时摘要写的 attributions 表
  （与计划的差异：没有把 attributions 迁进 topic_events，tickets.py / hourly 继续读写它，少一次数据迁移）。
- 普通话题：id = 't-' + 短 uuid，标题来自小时摘要或用户；归属全在 topic_events 里。

每条归属带来源（direct / thread / inferred / user）和状态（ok / rejected）：话题归属是索引不是事实，输出时都要标明。
"""
import json
import uuid
from datetime import datetime, timedelta, timezone

from memlog.query import terms
from memlog.refs import KEY_RE, known_prefixes

SCHEMA = """
create table if not exists topics(
  id text primary key, kind text not null, title text not null,
  status text not null default 'active', created_at text not null, updated_at text not null,
  last_event_ts text);
create table if not exists topic_events(
  topic_id text not null, source text not null, id text not null,
  how text not null, reason text, status text not null default 'ok', created_at text not null,
  primary key (topic_id, source, id));
create index if not exists topic_events_event on topic_events(source, id);
"""
HOW_LABELS = {"direct": "直接提到", "thread": "同 thread", "inferred": "推断", "user": "已确认"}


def ensure_topics(db) -> None:
    db.executescript(SCHEMA)
    db.commit()


def _now() -> str:
    return datetime.now(timezone.utc).isoformat()


def ticket_key(query: str, prefixes: set[str] | None = None) -> str | None:
    q = query.strip().upper()
    m = KEY_RE.fullmatch(q)
    if not m:
        return None
    prefixes = prefixes if prefixes is not None else known_prefixes()
    return q if (not prefixes or q.split("-")[0] in prefixes) else None


def ensure_ticket_topic(db, key: str, title: str | None = None) -> str:
    ensure_topics(db)
    db.execute("insert into topics(id, kind, title, created_at, updated_at) values (?, 'ticket', ?, ?, ?) "
               "on conflict(id) do nothing", (key, title or key, _now(), _now()))
    if title:
        db.execute("update topics set title=?, updated_at=? where id=? and title=id", (title, _now(), key))
    db.commit()
    return key


def create_topic(db, title: str) -> str:
    ensure_topics(db)
    tid = "t-" + uuid.uuid4().hex[:8]
    db.execute("insert into topics(id, kind, title, created_at, updated_at) values (?, 'topic', ?, ?, ?)",
               (tid, title.strip(), _now(), _now()))
    db.commit()
    return tid


def link(db, topic_id: str, items, how: str, reason: str | None = None) -> int:
    """items：[(source, id), …]。已被用户否决的不覆盖。返回新增条数。"""
    ensure_topics(db)
    n = 0
    for source, id in items:
        n += db.execute("insert or ignore into topic_events values (?,?,?,?,?, 'ok', ?)",
                        (topic_id, source, id, how, reason, _now())).rowcount
    if n:
        db.execute("update topics set updated_at=?, last_event_ts=(select max(e.ts) from topic_events t "
                   "join events e on e.source=t.source and e.id=t.id where t.topic_id=?) where id=?",
                   (_now(), topic_id, topic_id))
    db.commit()
    return n


def reject(db, topic_id: str, source: str, id: str) -> None:
    ensure_topics(db)
    db.execute("insert into topic_events values (?,?,?, 'user', '用户否决', 'rejected', ?) "
               "on conflict(topic_id, source, id) do update set status='rejected'", (topic_id, source, id, _now()))
    if not topic_id.startswith("t-"):            # ticket 话题的推断在 attributions 里
        db.execute("update attributions set status='rejected' where source=? and id=? and ticket=?",
                   (source, id, topic_id))
    db.commit()


def get_topic_row(db, topic_id: str):
    ensure_topics(db)
    return db.execute("select * from topics where id=?", (topic_id,)).fetchone()


def recent_topics(db, days: int = 14, limit: int = 40) -> list[dict]:
    """给小时摘要提示词用的近期话题（未归档）。"""
    ensure_topics(db)
    since = (datetime.now(timezone.utc) - timedelta(days=days)).isoformat()
    return [dict(r) for r in db.execute(
        "select * from topics where status='active' and coalesce(last_event_ts, updated_at) >= ? "
        "order by coalesce(last_event_ts, updated_at) desc limit ?", (since, limit))]


def _rejected(db, topic_id: str) -> set[tuple[str, str]]:
    out = {(r[0], r[1]) for r in db.execute(
        "select source, id from topic_events where topic_id=? and status='rejected'", (topic_id,))}
    if not topic_id.startswith("t-") and db.execute(
            "select 1 from sqlite_master where name='attributions'").fetchone():
        out |= {(r[0], r[1]) for r in db.execute(
            "select source, id from attributions where ticket=? and status='rejected'", (topic_id,))}
    return out


def topic_rows(db, topic_id: str, max_threads: int = 30) -> list[dict]:
    """话题的全部事件（按时间），每条带 how / reason。"""
    ensure_topics(db)
    rows: dict[tuple, dict] = {}

    def add(r, how, reason=None):
        key = (r["source"], r["id"])
        if key not in rows:
            rows[key] = {**dict(r), "how": how, "how_reason": reason}

    if not topic_id.startswith("t-"):            # ticket 话题：直接提到 + Jira 本身
        for r in db.execute("select * from events where conv_id=? and source='jira'", (topic_id,)):
            add(r, "direct")
        for r in db.execute("select * from events where refs like ?", (f'%"{topic_id}"%',)):
            add(r, "direct")
        # 专门做这个 ticket 的 worktree / 分支会话：正文不一定写 ticket 号，会话名里有（prj-108-bug-…）
        for r in db.execute("select * from events where source='claude-session' and conv_name like ?",
                            (f"%{topic_id}%",)):
            add(r, "direct")
        if db.execute("select 1 from sqlite_master where name='attributions'").fetchone():
            for r in db.execute("select e.*, a.reason as attr_reason from attributions a join events e "
                                "on e.source=a.source and e.id=a.id where a.ticket=? and a.status='inferred'",
                                (topic_id,)):
                add(r, "inferred", r["attr_reason"])
    for r in db.execute("select e.*, t.how as t_how, t.reason as t_reason from topic_events t join events e "
                        "on e.source=t.source and e.id=t.id where t.topic_id=? and t.status='ok'", (topic_id,)):
        add(r, r["t_how"], r["t_reason"])
    # 同 thread 展开：thread 里任一条属于话题，整个 thread 都带上（议题 3）
    threads = {(r["source"], r["conv_id"], r["thread_id"]) for r in rows.values()
               if r.get("thread_id") and r["source"] not in ("jira", "claude-session")}
    for source, conv, thread in list(threads)[:max_threads]:
        for r in db.execute("select * from events where source=? and conv_id=? and thread_id=?",
                            (source, conv, thread)):
            add(r, "thread")
    rejected = _rejected(db, topic_id)
    return sorted((r for k, r in rows.items() if k not in rejected), key=lambda r: (r["ts"], r["id"]))


def resolve(db, query: str) -> dict:
    """query → {"topic": id | None, "how": ticket | title | none, "candidates": [(id, title)…]}。"""
    ensure_topics(db)
    key = ticket_key(query)
    if key:
        return {"topic": ensure_ticket_topic(db, key), "how": "ticket", "candidates": []}
    words = terms(query)
    if not words:
        return {"topic": None, "how": "none", "candidates": []}
    scored = []
    for r in db.execute("select id, title from topics"):
        title = r["title"].lower()
        hit = sum(1 for w in words if w.lower() in title)
        if hit:
            scored.append((hit / len(words), r["id"], r["title"]))
    scored.sort(reverse=True)
    if scored and scored[0][0] >= 0.6 and (len(scored) == 1 or scored[1][0] < scored[0][0]):
        return {"topic": scored[0][1], "how": "title", "candidates": [(i, t) for _, i, t in scored[1:4]]}
    return {"topic": None, "how": "none", "candidates": [(i, t) for _, i, t in scored[:3]]}


def tickets_in(rows, limit: int = 3) -> list[str]:
    """时间线里出现最多的 ticket 号（给「是什么」查实时 Jira 用）。"""
    count: dict[str, int] = {}
    for r in rows:
        try:
            for k in json.loads(r.get("refs") or "[]"):
                count[k] = count.get(k, 0) + 1
        except ValueError:
            continue
    return [k for k, _ in sorted(count.items(), key=lambda kv: -kv[1])[:limit]]

