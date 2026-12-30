"""中文两字词的全文索引（借鉴 deja 0.15.6：中文按相邻两字切词）。

现有 events_fts 用 trigram，少于 3 个字的词匹配不上，两字词（「名字」「权限」）只能 LIKE 逐条扫：
每词只取最早的 500 条、日期过滤在之后做，常用词一多，带日期的查询就漏最新的，而且没有相关度。

这里另建一张 contentless FTS5 表，存预先切好的文本：连续的中文切成相邻两字（「名字校验」→「名字 字校 校验」），
其余原样交给 unicode61 分词。两字词查询就是一个两字 token，按 bm25 排序，过滤条件和匹配一起在 SQL 里做。

维护：events 的唯一写入口 Store.upsert 写完顺手建索引；核心整理周期里 sync() 按内容哈希补漏、删掉已删除事件的索引
（forget / 保留期清理 / 取消勾选删历史都只删 events，靠这里收尾）。
"""
import re
import threading
import time

SCHEMA = """
create virtual table if not exists events_bigram using fts5(
  body, content='', contentless_delete=1, tokenize='unicode61');
create table if not exists events_bigram_src(rowid integer primary key, hash text not null);
"""
CJK = re.compile(r"[㐀-䶿一-鿿豈-﫿]+")
READY_RATIO = 0.98          # 索引覆盖率低于这个就还用 LIKE（刚上线、全量还没建完时）
READY_TTL = 60.0            # 覆盖率结果缓存多少秒：两次 count(*) 忙时要 1 秒，原来每个两字词都查一遍
_ready_cache: dict[str, tuple[float, bool]] = {}    # 库文件路径 -> (查的时间, 结果)
_ready_lock = threading.Lock()


def ensure_bigram(db) -> None:
    db.executescript(SCHEMA)
    db.commit()


def bigram_text(text: str) -> str:
    out, pos = [], 0
    for m in CJK.finditer(text or ""):
        out.append(text[pos:m.start()])
        run = m.group()
        out.append(" ".join(run[i:i + 2] for i in range(len(run) - 1)) if len(run) > 1 else run)
        pos = m.end()
    out.append((text or "")[pos:])
    return " ".join(" ".join(out).split())


def _body(text, conv_name, actor_name) -> str:
    return bigram_text(" ".join(x for x in (text, conv_name, actor_name) if x))


def index_row(db, rowid: int, content_hash: str, text, conv_name, actor_name) -> None:
    """写入或更新一条（调用方负责 commit）。"""
    db.execute("delete from events_bigram where rowid = ?", (rowid,))
    db.execute("insert into events_bigram(rowid, body) values (?, ?)", (rowid, _body(text, conv_name, actor_name)))
    db.execute("insert into events_bigram_src(rowid, hash) values (?, ?) "
               "on conflict(rowid) do update set hash = excluded.hash", (rowid, content_hash))


SYNC_BATCH = 200            # 每写这么多条 commit 一次，把写锁让出来
SYNC_META_KEY = "bigram:sync"


def _sync_fingerprint(db) -> dict | None:
    """轻量指纹：若行数、最大 rowid、最大 updated_at 均未变且索引表行数一致，可跳过两遍全表关联扫描。"""
    try:
        ev_cnt, ev_max = db.execute("select count(*), max(rowid) from events").fetchone()
        src_cnt, src_max = db.execute("select count(*), max(rowid) from events_bigram_src").fetchone()
        max_upd = db.execute("select max(updated_at) from events").fetchone()[0]
    except Exception:
        return None
    return {
        "events_count": int(ev_cnt or 0),
        "events_max_rowid": ev_max,
        "src_count": int(src_cnt or 0),
        "src_max_rowid": src_max,
        "max_updated_at": max_upd,
    }


def _load_sync_meta(db) -> dict | None:
    try:
        import json
        row = db.execute("select value from cursors where plugin=?", (SYNC_META_KEY,)).fetchone()
        return json.loads(row[0]) if row else None
    except Exception:
        return None


def _save_sync_meta(db, fp: dict) -> None:
    import json
    from memlog.store import now
    try:
        db.execute(
            "insert into cursors(plugin, value, updated_at) values (?,?,?) "
            "on conflict(plugin) do update set value=excluded.value, updated_at=excluded.updated_at",
            (SYNC_META_KEY, json.dumps(fp), now()),
        )
        db.commit()
    except Exception:
        pass


def sync(db, limit: int = 5000, batch: int = SYNC_BATCH) -> int:
    """补建缺失 / 内容变了的，删掉已删除事件的索引。返回处理条数。

    先用轻量指纹跳过无变化时的两遍全表关联扫描；确实有增删改时，两次查询仍在写之前做完，写分小批提交。"""
    fp = _sync_fingerprint(db)
    meta = _load_sync_meta(db) if fp is not None else None
    if (
        fp is not None
        and meta is not None
        and fp["events_count"] == fp["src_count"]
        and fp["events_max_rowid"] == fp["src_max_rowid"]
        and meta.get("events_count") == fp["events_count"]
        and meta.get("events_max_rowid") == fp["events_max_rowid"]
        and meta.get("max_updated_at") == fp["max_updated_at"]
    ):
        return 0
    gone = [r[0] for r in db.execute(
        "select s.rowid from events_bigram_src s left join events e on e.rowid = s.rowid "
        "where e.rowid is null limit ?", (limit,))]
    todo = db.execute(
        "select e.rowid, e.content_hash, e.text, e.conv_name, e.actor_name from events e "
        "left join events_bigram_src s on s.rowid = e.rowid "
        "where s.rowid is null or s.hash != e.content_hash limit ?", (limit,)).fetchall()
    batch = max(1, batch)
    for i in range(0, len(gone), batch):
        for rowid in gone[i:i + batch]:
            db.execute("delete from events_bigram where rowid = ?", (rowid,))
            db.execute("delete from events_bigram_src where rowid = ?", (rowid,))
        db.commit()
    for i in range(0, len(todo), batch):
        for r in todo[i:i + batch]:
            index_row(db, r[0], r[1], r[2], r[3], r[4])
        db.commit()
    if len(gone) < limit and len(todo) < limit:
        after_fp = _sync_fingerprint(db)
        if after_fp is not None and after_fp["events_count"] == after_fp["src_count"]:
            _save_sync_meta(db, after_fp)
    changed = len(gone) + len(todo)
    if changed:
        _invalidate_ready_cache(db)
    return changed


def _db_path(db) -> str:
    row = db.execute("pragma database_list").fetchone()
    return row[2] if row and len(row) > 2 and row[2] else ""


def _invalidate_ready_cache(db) -> None:
    path = _db_path(db)
    if path:
        with _ready_lock:
            _ready_cache.pop(path, None)


def ready(db) -> bool:
    path = _db_path(db)     # 内存库没有路径，不缓存
    if path:
        with _ready_lock:
            hit = _ready_cache.get(path)
        if hit and time.monotonic() - hit[0] < READY_TTL:
            return hit[1]
    result = _coverage_ok(db)
    if path:
        with _ready_lock:
            _ready_cache[path] = (time.monotonic(), result)
    return result


def _coverage_ok(db) -> bool:
    total = db.execute("select count(*) from events").fetchone()[0]
    if not total:
        return True
    indexed = db.execute("select count(*) from events_bigram_src").fetchone()[0]
    return indexed / total >= READY_RATIO


def search(db, term: str, where: str, args: list, limit: int) -> list[tuple[int, float]]:
    """两字词查询：返回 [(events.rowid, bm25)]，越相关 bm25 越小。where 用 alias e。"""
    phrase = '"' + bigram_text(term).replace('"', '""') + '"'
    return [(r[0], r[1]) for r in db.execute(
        f"select f.rowid, bm25(events_bigram) from events_bigram f join events e on e.rowid = f.rowid "
        f"where events_bigram match ? and {where} order by bm25(events_bigram) limit ?",
        (phrase, *args, limit))]
