"""向量层：Ollama /api/embed 客户端、embeddings 表、限时增量计算和余弦检索。"""
import hashlib
import json
import os
import time
import urllib.request

import numpy as np

from memlog.filters import EXCLUDED_SOURCES, event_where

DEFAULT_URL = os.environ.get("MEMLOG_OLLAMA_URL", "http://localhost:11434")
DEFAULT_MODEL = os.environ.get("MEMLOG_EMBED_MODEL", "bge-m3")
SIMILARITY_FLOOR = 0.5
MAX_TEXT = 2000

SCHEMA = """
create table if not exists embeddings(
  source text not null, id text not null, model text not null,
  text_hash text not null, dim integer not null, vector blob not null, updated_at text not null,
  primary key (source, id, model));
create index if not exists embeddings_model on embeddings(model);
create trigger if not exists embeddings_au after update of text on events
when old.text is not new.text begin
  delete from embeddings where source=old.source and id=old.id;
end;
create trigger if not exists embeddings_ad after delete on events begin
  delete from embeddings where source=old.source and id=old.id;
end;
-- 待算向量的队列：新事件、改了正文的事件由触发器排进来，后台补算只读这张表。
-- 原来每轮用 events left join embeddings 找「没有向量的」，没有待算时也要扫全表（11 万条 2.7～5.6 秒，
-- 每分钟至少一次，2026-11-27 实测 24 小时合计 53 分钟）
create table if not exists embed_todo(source text not null, id text not null, primary key (source, id));
create trigger if not exists embed_todo_ai after insert on events begin
  insert or ignore into embed_todo(source, id) values (new.source, new.id);
end;
create trigger if not exists embed_todo_au after update of text on events
when old.text is not new.text begin
  insert or ignore into embed_todo(source, id) values (new.source, new.id);
end;
create trigger if not exists embed_todo_ad after delete on events begin
  delete from embed_todo where source=old.source and id=old.id;
end;
"""


def ensure_vector(db) -> None:
    db.executescript(SCHEMA)
    db.commit()
    from memlog.vector_index import ensure_log
    ensure_log(db)


def text_hash(text: str) -> str:
    return hashlib.sha256(text.encode()).hexdigest()


def unit_vector(value):
    """转成 float32 单位向量；空向量 / 非有限值返回 None。"""
    v = np.asarray(value, dtype=np.float32).reshape(-1)
    if not v.size or not np.all(np.isfinite(v)):
        return None
    n = float(np.linalg.norm(v))
    return None if n == 0 else (v / n).astype(np.float32)


KEEP_ALIVE = "30m"
SUMMARY_BATCH = 2      # 一批约 0.5 秒：在算的这批挡住查询向量时，查询还等得起（限时 0.7 秒）


def embed(texts, model=DEFAULT_MODEL, timeout=5.0, url=None) -> list:
    """调 Ollama /api/embed。连不上、超时、返回格式不对都返回 []，不抛异常。"""
    texts = [str(t)[:MAX_TEXT] for t in texts]
    if not texts:
        return []
    # keep_alive：模型被卸载后下一次搜索要重新加载 2～3 秒，超过 1 秒的目标（议题 6 定为保留 30 分钟）
    data = json.dumps({"model": model, "input": texts, "keep_alive": KEEP_ALIVE}, ensure_ascii=False).encode()
    req = urllib.request.Request((url or DEFAULT_URL).rstrip("/") + "/api/embed", data=data,
                                 headers={"Content-Type": "application/json"})
    try:
        with urllib.request.urlopen(req, timeout=timeout) as r:
            payload = json.load(r)
        vectors = payload["embeddings"]
        if not isinstance(vectors, list) or len(vectors) != len(texts):
            return []
        return [np.asarray(v, dtype=np.float32) for v in vectors]
    except Exception:
        return []


QUERY_QUIET = 3.0    # 最近这么多秒内有检索算过查询向量，后台补算就先停


def _query_marker():
    from memlog import paths
    return paths.state_dir() / "query.active"


def mark_query() -> None:
    """检索算查询向量前调用（MCP 进程）。Ollama 一次只算一个请求，后台补算正在算的那批会让
    查询向量排队超时，这次检索就只剩关键词结果（2026-10-28 实测）。"""
    try:
        f = _query_marker()
        f.parent.mkdir(parents=True, exist_ok=True)
        f.touch()
    except OSError:
        pass


def query_recent(window: float = QUERY_QUIET) -> bool:
    try:
        return time.time() - _query_marker().stat().st_mtime < window
    except OSError:
        return False


def pending_rows(db, model=DEFAULT_MODEL, limit=64) -> list[dict]:
    """队列里排在最前的待算事件（先进先出）。agent session 也算向量：搜索不再经 deja，
    session 层自己做语义检索（2026-10-21）。"""
    rows = db.execute(
        """select e.source, e.id, e.text from embed_todo t
            join events e on e.source=t.source and e.id=t.id
            order by t.rowid limit ?""", (limit,)).fetchall()
    return [dict(r) for r in rows]


def requeue_missing(db, model=DEFAULT_MODEL) -> int:
    """把没有向量的事件全部排进队列（扫一遍全表）。队列上线前就缺向量的、换了模型的、被放弃过的
    （向量算出来不合法）靠它补；每个进程第一次补算时跑一次，之后只看队列。"""
    n = db.execute(
        """insert or ignore into embed_todo(source, id)
            select e.source, e.id from events e left join embeddings m
              on m.source=e.source and m.id=e.id and m.model=?
            where m.id is null""", (model,)).rowcount
    db.commit()
    return n


_requeued: set[tuple[str, str]] = set()      # (库路径, 模型)：这个进程里已经全表补排过一次的


def maintain_embeddings(store, budget_seconds=15.0, batch=16, embed_fn=embed,
                        model=DEFAULT_MODEL, clock=time.monotonic, busy=query_recent) -> int:
    """在预算时间内增量算向量；Ollama 不可用时第一批就停。返回写入条数。"""
    deadline = clock() + budget_seconds
    written = 0
    once = (str(getattr(store, "path", "")), model)
    if once not in _requeued:
        _requeued.add(once)
        requeue_missing(store.db, model)
    while clock() < deadline:
        if busy():
            break
        rows = pending_rows(store.db, model, batch)
        if not rows:
            break
        vectors = embed_fn([r["text"][:MAX_TEXT] for r in rows], model=model)
        if not vectors:
            break
        for row, value in zip(rows, vectors):
            # 算过就出队，向量不合法的也出队（留着会一直排在队首挡住后面的）；下次进程启动时再补排一次
            store.db.execute("delete from embed_todo where source=? and id=?", (row["source"], row["id"]))
            unit = unit_vector(value)
            if unit is None:
                continue
            store.db.execute(
                """insert into embeddings(source, id, model, text_hash, dim, vector, updated_at)
                   values (?,?,?,?,?,?,datetime('now'))
                   on conflict(source, id, model) do update set
                     text_hash=excluded.text_hash, dim=excluded.dim,
                     vector=excluded.vector, updated_at=excluded.updated_at""",
                (row["source"], row["id"], model, text_hash(row["text"]),
                 int(unit.size), unit.tobytes()))
            written += 1
        store.db.commit()
        if len(vectors) < len(rows):
            break
    if clock() < deadline:
        written += maintain_summary_embeddings(store.db, embed_fn=embed_fn, model=model,
                                               deadline=deadline, clock=clock, busy=busy)
    return written


def maintain_summary_embeddings(db, embed_fn=embed, model=DEFAULT_MODEL, limit=32,
                                deadline=None, clock=time.monotonic, busy=query_recent) -> int:
    """总结层的向量（议题 5：总结也要语义检索）。embeddings 表里 source='summary'，id='kind:key'。"""
    rows = db.execute(
        """select s.kind || ':' || s.key as id, s.title || char(10) || s.body as text, m.text_hash
           from summaries s left join embeddings m
             on m.source='summary' and m.id=s.kind || ':' || s.key and m.model=?""", (model,)).fetchall()
    todo = [r for r in rows if r["text_hash"] != text_hash(r["text"])][:limit]
    written = 0
    # 分小批：总结每条接近 MAX_TEXT，32 条一次要 7 秒多，超过 embed 的 5 秒超时，每轮都白算
    # （2026-10-28 实测：228 条总结一条向量都没有）；Ollama 一次只算一个请求，大批还会卡住查询向量
    for start in range(0, len(todo), SUMMARY_BATCH):
        if deadline is not None and clock() >= deadline or busy():
            break
        chunk = todo[start:start + SUMMARY_BATCH]
        vectors = embed_fn([r["text"][:MAX_TEXT] for r in chunk], model=model)
        if not vectors:
            break
        written += _write_summary_vectors(db, chunk, vectors, model)
    return written


def _write_summary_vectors(db, rows, vectors, model) -> int:
    written = 0
    for row, value in zip(rows, vectors):
        unit = unit_vector(value)
        if unit is None:
            continue
        db.execute(
            """insert into embeddings(source, id, model, text_hash, dim, vector, updated_at)
               values ('summary',?,?,?,?,?,datetime('now'))
               on conflict(source, id, model) do update set
                 text_hash=excluded.text_hash, dim=excluded.dim,
                 vector=excluded.vector, updated_at=excluded.updated_at""",
            (row["id"], model, text_hash(row["text"]), int(unit.size), unit.tobytes()))
        written += 1
    db.commit()
    return written


def search_summary_vectors(db, query, embed_fn=embed, model=DEFAULT_MODEL, floor=SIMILARITY_FLOOR) -> dict:
    """返回 {summaries.rowid: 相似度}；Ollama 不可用时为空。"""
    vectors = embed_fn([query[:MAX_TEXT]], model=model)
    q = unit_vector(vectors[0]) if vectors else None
    if q is None:
        return {}
    out = {}
    for r in db.execute("""select s.rowid, m.vector from embeddings m join summaries s
                           on m.source='summary' and m.id=s.kind || ':' || s.key where m.model=?""", (model,)):
        v = np.frombuffer(r["vector"], dtype=np.float32)
        if v.shape == q.shape:
            score = float(np.dot(v, q))
            if score >= floor:
                out[r["rowid"]] = score
    return out


def search_vector(db, query, since=None, until=None, source=None, person=None, limit=20,
                  embed_fn=embed, model=DEFAULT_MODEL, floor=SIMILARITY_FLOOR,
                  convs=None, exclude=()) -> list[dict]:
    vectors = embed_fn([query[:MAX_TEXT]], model=model)
    if not vectors:
        return []
    q = unit_vector(vectors[0])
    if q is None:
        return []
    try:
        return _search_indexed(db, q, since, until, source, person, limit, model, floor, convs, exclude)
    except Exception as e:                  # 索引坏了不能拖垮检索：退回逐行扫描
        import sys
        print(f"[vector] 索引不可用，退回逐行扫描：{type(e).__name__} {e}", file=sys.stderr)
    return _search_scan(db, q, since, until, source, person, limit, model, floor, convs, exclude)


def _search_indexed(db, q, since, until, source, person, limit, model, floor,
                    convs=None, exclude=()) -> list[dict]:
    from memlog.vector_index import VectorIndex
    index = VectorIndex(db, model)
    index.refresh()
    where, args = event_where(since, until, source, person, convs=convs, exclude=exclude)
    candidates = [r[0] for r in db.execute(f"select rowid from events where {where}", args)]
    if not candidates:
        return []
    scored = index.top(q, candidates, limit, floor)
    if not scored:
        return []
    score_of = dict(scored)
    rows = db.execute(
        f"""select rowid, source, id, ts, conv_name, actor_name, text, thread_id, extra
            from events where rowid in ({','.join('?' * len(score_of))})""", list(score_of)).fetchall()
    hits = []
    for row in rows:
        hit = dict(row)
        hit["score"] = score_of[row["rowid"]]
        hit["layer"] = "vector"
        hit["uid"] = f"{row['source']}:{row['id']}"
        hits.append(hit)
    hits.sort(key=lambda h: (-h["score"], h["ts"]))
    return hits[:limit]


def _search_scan(db, q, since, until, source, person, limit, model, floor,
                 convs=None, exclude=()) -> list[dict]:
    where, args = event_where(since, until, source, person, alias="e", convs=convs, exclude=exclude)
    rows = db.execute(
        f"""select e.rowid, e.source, e.id, e.ts, e.conv_name, e.actor_name, e.text,
                   e.thread_id, e.extra, m.vector
            from embeddings m join events e on e.source=m.source and e.id=m.id
            where m.model=? and {where}""", (model, *args)).fetchall()
    hits = []
    for row in rows:
        v = np.frombuffer(row["vector"], dtype=np.float32)
        if v.shape != q.shape:
            continue
        score = float(np.dot(v, q))
        if score < floor:
            continue
        hit = dict(row)
        hit.pop("vector")
        hit["score"] = score
        hit["layer"] = "vector"
        hit["uid"] = f"{row['source']}:{row['id']}"
        hits.append(hit)
    hits.sort(key=lambda h: (-h["score"], h["ts"]), reverse=False)
    return hits[:limit]
