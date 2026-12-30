"""ticket 的相关消息（get_topic 用）。

归属只按规则现算、不落表：直接提到（events.refs 里有这个号、Jira 本身、会话名带 ticket 号的 agent session）
+ 同 thread 展开。2026-12-10 去掉云端大模型后，没有 ticket 号的讨论不再归类成话题，get_topic 按检索即时拼。
"""
import json
import sqlite3

from memlog.filters import SESSION_SOURCES, session_placeholders
from memlog.refs import KEY_RE, known_prefixes

HOW_LABELS = {"direct": "直接提到", "thread": "同 thread"}


def ticket_key(query: str, prefixes: set[str] | None = None) -> str | None:
    q = query.strip().upper()
    m = KEY_RE.fullmatch(q)
    if not m:
        return None
    prefixes = prefixes if prefixes is not None else known_prefixes()
    return q if (not prefixes or q.split("-")[0] in prefixes) else None


def _direct_rows(db, key: str) -> list:
    """直接提到这个号的事件：refs 里有它，或是会话名带它的 agent session。

    直接 refs like 要全表扫（秒级）。refs 是从正文和会话名里提取的，所以先用 trigram 全文索引按这两列圈出候选，
    再用 refs 精确校验；FTS 用不了时退回全表扫。agent session 另外直接核对 refs：早期入库的一些行正文和
    会话名里已经没有这个号、refs 里还在，预筛圈不到（2026-12-29 快照上 15 行）。"""
    like = f'%"{key}"%'
    phrase = '{text conv_name} : "' + key.replace('"', '""') + '"'
    if len(key) < 3:
        rows = db.execute("select * from events where refs like ?", (like,)).fetchall()
    else:
        try:
            rows = db.execute("select * from events where rowid in "
                              "(select rowid from events_fts where events_fts match ?) and refs like ?",
                              (phrase, like)).fetchall()
        except sqlite3.OperationalError:
            rows = db.execute("select * from events where refs like ?", (like,)).fetchall()
    # 专门做这个 ticket 的 worktree / 分支会话：正文不一定写 ticket 号，会话名里有（prj-108-bug-…）
    rows += db.execute(
        f"select * from events where source in ({session_placeholders()}) and (conv_name like ? or refs like ?)",
        (*SESSION_SOURCES, f"%{key}%", like)).fetchall()
    return rows


def topic_rows(db, key: str, max_threads: int = 30) -> list[dict]:
    """ticket 的全部相关事件（按时间），每条带 how。"""
    rows: dict[tuple, dict] = {}

    def add(r, how):
        rows.setdefault((r["source"], r["id"]), {**dict(r), "how": how})

    for r in db.execute("select * from events where conv_id=? and source='jira'", (key,)):
        add(r, "direct")
    for r in _direct_rows(db, key):
        add(r, "direct")
    # 同 thread 展开：thread 里任一条提到 ticket，整个 thread 都带上（议题 3）
    threads = {(r["source"], r["conv_id"], r["thread_id"]) for r in rows.values()
               if r.get("thread_id") and r["source"] not in ("jira", *SESSION_SOURCES)}
    for source, conv, thread in list(threads)[:max_threads]:
        for r in db.execute("select * from events where source=? and conv_id=? and thread_id=?",
                            (source, conv, thread)):
            add(r, "thread")
    return sorted(rows.values(), key=lambda r: (r["ts"], r["id"]))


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
