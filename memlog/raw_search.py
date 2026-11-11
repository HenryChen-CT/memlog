"""原文层：trigram FTS（≥3 字）+ 两字索引（2 字，见 bigram.py），按命中关键词数和 bm25 排序。"""
from collections import defaultdict

from memlog.bigram import ready as bigram_ready, search as bigram_search
from memlog.filters import EXCLUDED_SOURCES, event_where  # noqa: F401  （EXCLUDED_SOURCES 供外部引用）
from memlog.query import split_terms, terms

PER_TERM_LIMIT = 500


def _fts_quote(t: str) -> str:
    return '"' + t.replace('"', '""') + '"'


def search_raw(db, query, since=None, until=None, source=None, person=None, limit=20,
               convs=None, exclude=()) -> list[dict]:
    long_, short = split_terms(terms(query))
    if not long_ and not short:
        return []
    matched = defaultdict(int)       # rowid -> 命中关键词数
    bm25 = defaultdict(float)        # rowid -> bm25 之和（越小越相关）
    where, args = event_where(since, until, source, person, convs=convs, exclude=exclude)
    e_where, e_args = event_where(since, until, source, person, alias="e", convs=convs, exclude=exclude)
    # 过滤条件放进 FTS 查询、按 bm25 排序后再取前 PER_TERM_LIMIT 条。原来先在全库取任意 500 条再过滤：
    # 常见词（有的词几千条）截完后近期原文全没了，凑不齐全部关键词，69 条弱匹配里
    # 32 条是这个原因（2026-11-04 实测，某个三词查询在一周内有 45 条同时命中，截断后剩 0 条）
    def fts(expr):
        return db.execute(
            f"select events_fts.rowid, bm25(events_fts) from events_fts join events e on e.rowid = events_fts.rowid "
            f"where events_fts match ? and {e_where} order by bm25(events_fts) limit ?", (expr, *e_args, PER_TERM_LIMIT))

    # 先直接取同时含全部长词的原文（交集通常很小）：单个词按 bm25 截前 500 时，长文 bm25 低会被截掉——
    # 1912 字的 session 在「aka」上全库排第 1240，agent 点开过的结果因此掉出前 10（2026-11-04）
    both = set()
    if len(long_) > 1:
        for rowid, score in fts(" AND ".join(_fts_quote(t) for t in long_)):
            both.add(rowid)
            matched[rowid] += len(long_)
            bm25[rowid] += score
    for t in long_:
        for rowid, score in fts(_fts_quote(t)):
            if rowid not in both:
                matched[rowid] += 1
                bm25[rowid] += score
    if short:
        use_bigram = bigram_ready(db)
        for t in short:
            if use_bigram:                # 两字词：两字索引，带相关度，过滤和匹配一起做
                hits = bigram_search(db, t, e_where, e_args, PER_TERM_LIMIT)
            else:                         # 索引还没建完：逐条扫，过滤写进查询、最新的优先
                like = f"%{t}%"
                hits = [(r[0], 0.0) for r in db.execute(
                    f"select rowid from events where (text like ? or conv_name like ?) and {where} "
                    f"order by ts desc limit ?", (like, like, *args, PER_TERM_LIMIT))]
            for rowid, score in hits:
                matched[rowid] += 1
                bm25[rowid] += score
    if not matched:
        return []

    args = list(matched) + args
    rows = [dict(r) for r in        # db 来自 Store，row_factory 已是 sqlite3.Row
            db.execute(f"select rowid, * from events where rowid in "
                       f"({','.join('?' * len(matched))}) and {where}", args)]
    n_terms = len(long_) + len(short)
    for r in rows:
        r["score"] = matched[r["rowid"]] * 10 - bm25[r["rowid"]]
        r["all_terms"] = matched[r["rowid"]] == n_terms     # 命中了查询里的全部关键词
    rows.sort(key=lambda r: (r["score"], r["ts"]), reverse=True)
    return rows[:limit]
