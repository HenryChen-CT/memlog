"""总结层：summaries 表、trigram 索引、M3 写入接口和 M2 检索接口。"""
import json
from datetime import datetime, timezone

from memlog.filters import utc_bound
from memlog.query import split_terms, terms


def _now() -> str:
    return datetime.now(timezone.utc).isoformat()


SCHEMA = """
create table if not exists summaries(
  kind text not null, key text not null,
  title text not null, body text not null,
  sources text not null default '[]', edited integer not null default 0,
  path text, period_start text, period_end text,
  updated_at text not null,
  primary key (kind, key));
create index if not exists summaries_period on summaries(period_start);
create virtual table if not exists summaries_fts using fts5(
  title, body, content='summaries', content_rowid='rowid', tokenize='trigram');
create trigger if not exists summaries_ai after insert on summaries begin
  insert into summaries_fts(rowid, title, body) values (new.rowid, new.title, new.body);
end;
create trigger if not exists summaries_ad after delete on summaries begin
  insert into summaries_fts(summaries_fts, rowid, title, body)
    values ('delete', old.rowid, old.title, old.body);
end;
create trigger if not exists summaries_au after update of title, body on summaries begin
  insert into summaries_fts(summaries_fts, rowid, title, body)
    values ('delete', old.rowid, old.title, old.body);
  insert into summaries_fts(rowid, title, body) values (new.rowid, new.title, new.body);
end;
"""


def ensure_summaries(db) -> None:
    db.executescript(SCHEMA)
    db.commit()


def save_summary(db, kind, key, title, body, sources=None, path=None, period_start=None,
                 period_end=None, overwrite_edited=False) -> str:
    """M3 写入入口。用户改过的总结默认只追加，不覆盖；返回 inserted / updated。"""
    old = db.execute("select * from summaries where kind=? and key=?", (kind, key)).fetchone()
    title, body = (title or "").strip(), (body or "").strip()
    if old and old["edited"] and not overwrite_edited:
        title = old["title"]
        if body and body != old["body"]:
            body = old["body"].rstrip() + "\n\n" + body
        else:
            body = old["body"]
    values = (kind, key, title, body, json.dumps(list(sources or []), ensure_ascii=False),
              int(old["edited"]) if old else 0,
              path if path is not None else (old["path"] if old else None),
              period_start if period_start is not None else (old["period_start"] if old else None),
              period_end if period_end is not None else (old["period_end"] if old else None),
              _now())
    db.execute(
        """insert into summaries(kind, key, title, body, sources, edited, path,
                                 period_start, period_end, updated_at)
           values (?,?,?,?,?,?,?,?,?,?)
           on conflict(kind, key) do update set
             title=excluded.title, body=excluded.body, sources=excluded.sources,
             path=excluded.path, period_start=excluded.period_start,
             period_end=excluded.period_end, updated_at=excluded.updated_at""", values)
    db.commit()
    return "updated" if old else "inserted"


def mark_summary_edited(db, kind, key, body=None, title=None, edited=True) -> bool:
    """M3 检测到用户在 Obsidian 里改过时调用；body/title 为 None 表示保留原值。"""
    cur = db.execute(
        """update summaries set edited=?, body=coalesce(?, body), title=coalesce(?, title),
                               updated_at=? where kind=? and key=?""",
        (int(edited), body, title, _now(), kind, key))
    db.commit()
    return cur.rowcount > 0


def _fts_quote(t: str) -> str:
    return '"' + t.replace('"', '""') + '"'


def search_summaries(db, query, since=None, until=None, limit=5, embed_fn=None) -> list[dict]:
    """字面（trigram + 短词扫描）加语义（传了 embed_fn 时）。"""
    long_, short = split_terms(terms(query))
    if not long_ and not short and embed_fn is None:
        return []
    matched, bm25 = {}, {}
    for t in long_:
        for rowid, score in db.execute(
                "select rowid, bm25(summaries_fts) from summaries_fts "
                "where summaries_fts match ? limit 200", (_fts_quote(t),)):
            matched[rowid] = matched.get(rowid, 0) + 1
            bm25[rowid] = bm25.get(rowid, 0.0) + score
    for t in short:
        like = f"%{t}%"
        for (rowid,) in db.execute(
                "select rowid from summaries where title like ? or body like ? limit 200",
                (like, like)):
            matched[rowid] = matched.get(rowid, 0) + 1
    if embed_fn is not None:
        from memlog.vector import search_summary_vectors
        for rowid, score in search_summary_vectors(db, query, embed_fn=embed_fn).items():
            matched[rowid] = matched.get(rowid, 0) + 1
            bm25[rowid] = bm25.get(rowid, 0.0) - score     # bm25 越小越相关；相似度越高越相关
    if not matched:
        return []

    where = [f"rowid in ({','.join('?' * len(matched))})"]
    args = list(matched)
    if since:
        where.append("(period_start is null or period_start >= ?)")
        args.append(utc_bound(since))
    if until:
        where.append("(period_end is null or period_end < ?)")
        args.append(utc_bound(until, end=True))
    rows = [dict(r) for r in db.execute(
        f"select rowid, * from summaries where {' and '.join(where)}", args)]
    for row in rows:
        row["id"] = f"{row['kind']}:{row['key']}"
        row["uid"] = f"summary:{row['id']}"
        row["text"] = row["body"]
        row["sources"] = json.loads(row["sources"])
        row["score"] = matched[row["rowid"]] * 10 - bm25.get(row["rowid"], 0.0)
        row["layer"] = "summary"
    rows.sort(key=lambda r: (r["score"], r["updated_at"]), reverse=True)
    return rows[:limit]


def get_summary(db, summary_id: str) -> dict | None:
    """summary_id 与检索结果一致，形如 day:2026-10-19 / ticket:PRJ-104。"""
    kind, _, key = summary_id.partition(":")
    row = db.execute("select * from summaries where kind=? and key=?", (kind, key)).fetchone()
    return dict(row) if row else None
