"""四层并行检索、RRF 合并、去重、前后文和 4KB 预算。"""
import sqlite3
import threading
import time
from collections import defaultdict
from datetime import datetime
from dataclasses import dataclass
from functools import partial
from typing import Callable
from concurrent.futures import ThreadPoolExecutor, TimeoutError as FutureTimeout

from memlog.context import SOURCE_LABELS, event_context, local_time, render_context, source_phrase
from memlog.conversations import candidate_hint, uncollected_hint
from memlog.filters import SESSION_SOURCES, SOURCE_GROUPS, utc_bound
from memlog.judgements import label, lookup
from memlog.query import terms
from memlog.raw_search import search_raw
from memlog.vector import embed, mark_query, search_vector

QUERY_EMBED_TIMEOUT = 3.0
# 给向量匹配留一点时间；关键词和语义共用截止时刻，不串行等待。
# 原来每层 1 秒、查询向量 0.7 秒（用户 2026-10-28 定：1 秒以内都可以接受）；2026-11-25 放宽：
# 语义慢时宁可多等，关键词结果不受影响（见 search_memory 里两路分开取结果）。
DEFAULT_TIMEOUTS = {"chat": 3.5, "session": 3.5}
MAX_BYTES = 4096
BLOCK_MAX = MAX_BYTES // 4      # 单条结果最多占四分之一，长结果不能把其他结果挤掉
RRF_K = 60
# 查询向量没算出来时，语义层整层是空的，结果看起来和正常一样；要告诉 agent，换说法的问题别当成「没有」
#（10-29、10-30 各一次 0.7 秒超时，结果里没有任何提示，借鉴 memory-hub 的 semantic.ready）
VECTOR_DOWN_NOTE = "语义检索这次没用上（查询向量没及时算出来），只有关键词结果；换个说法的问题可以稍后再搜一次"


def _rrf(groups: dict[str, list[dict]]) -> list[dict]:
    """倒数排名融合：同一 uid 在多个层出现时分数相加，只留一份。"""
    scores, items, layers = defaultdict(float), {}, defaultdict(set)
    for name, hits in groups.items():
        for rank, hit in enumerate(hits or []):
            key = hit.get("uid") or f"{hit.get('layer') or name}:{hit['id']}"
            scores[key] += 1.0 / (RRF_K + rank + 1)
            layers[key].add(hit.get("layer") or name)
            old = items.get(key)
            if old is None or len(str(hit.get("text") or "")) > len(str(old.get("text") or "")):
                items[key] = dict(hit)
    out = []
    for key, hit in items.items():
        hit["uid"] = key
        hit["score"] = scores[key]
        hit["layers"] = sorted(layers[key])
        out.append(hit)
    out.sort(key=lambda h: (-h["score"], h.get("ts") or ""))
    return out


def _keyword_then_rrf(raw: list[dict], vec: list[dict]) -> list[dict]:
    """命中全部关键词的结果排最前；其余关键词结果和语义结果再做倒数排名融合。
    语义向量对十六进制 / 版本号这类查询没有意义，同等权重交替会把精确命中挤出去（2026-10-21 复测第 13 题）。"""
    exact = [h for h in raw if h.get("all_terms")]
    seen = {h["uid"] for h in exact}
    rest = _rrf({"fts": [h for h in raw if h["uid"] not in seen], "vector": [h for h in vec if h["uid"] not in seen]})
    # 匹配强弱（借鉴 deja：不强的结果要说出来，别让 agent 当成确定答案）
    match = {h["uid"]: ("semantic", h.get("score")) for h in vec}
    match.update({h["uid"]: ("partial", None) for h in raw if not h.get("all_terms")})
    match.update({h["uid"]: ("exact", None) for h in exact})
    merged = _rrf({"fts": exact}) + rest
    for h in merged:
        h["match"], h["similarity"] = match.get(h["uid"], ("partial", None))
    return merged


def _merge_layer(name, raw, vec, limit):
    for via, hits in (("fts", raw), ("vector", vec)):
        for hit in hits:
            hit["layer"] = name
            if name == "session" or via == "fts":
                hit["uid"] = f"{hit['source']}:{hit['id']}"
            if name == "chat":
                hit["via"] = via
    merged = _keyword_then_rrf(raw, vec)
    return merged[:limit] if name == "session" else merged


def chat_hits(db, query, since=None, until=None, source=None, person=None,
              limit=20, embed_fn=None, convs=None, exclude=()) -> list[dict]:
    opts = dict(since=since, until=until, source=source, person=person, limit=limit, convs=convs, exclude=exclude)
    raw = search_raw(db, query, **opts)
    vec = search_vector(db, query, embed_fn=embed_fn or _shared_embed(), **opts)
    return _merge_layer("chat", raw, vec, limit)


SESSION_LINE = 400   # agent session 单条消息很长，前后文每行截到这个长度


def session_hits(db, query, since=None, until=None, person=None, limit=8, embed_fn=None,
                 convs=None, source="session") -> list[dict]:
    """agent session（Claude Code / Cursor）由 memlog 自己的数据检索，关键词 + 语义两路合并。
    搜索不再经 deja（2026-10-21 用户定：deja 0.23 几乎每次超时，返回的又都是 memlog 已存的会话）。"""
    opts = dict(since=since, until=until, source=source, person=person, limit=limit, convs=convs)
    raw = search_raw(db, query, **opts)
    vec = search_vector(db, query, embed_fn=embed_fn or _shared_embed(), **opts)
    return _merge_layer("session", raw, vec, limit)


def _per_thread(db):
    """各检索层在线程池里并行跑，每层在自己的线程里开连接：同一个 sqlite 连接不能跨线程并发使用。"""
    path = db.execute("pragma database_list").fetchone()[2]
    readonly = bool(db.execute("pragma query_only").fetchone()[0])

    def wrap(fn):
        def run():
            if readonly and path:
                from pathlib import Path
                conn = sqlite3.connect(f"{Path(path).as_uri()}?mode=ro", uri=True, timeout=30)
                conn.execute("pragma query_only = on")
            else:
                conn = sqlite3.connect(path, timeout=30)
            conn.row_factory = sqlite3.Row
            try:
                return fn(conn)
            finally:
                conn.close()
        return run
    return wrap


def _shared_embed():
    """一次检索里聊天层和 session 层共用同一个查询向量，只调一次 Ollama，并且限时：
    并发时 Ollama 排队，原来各算一次、超时 5 秒，聊天层整层超时，关键词结果也跟着丢了（2026-10-21）。"""
    lock, cache = threading.Lock(), {}

    def fn(texts, model=None, **_):
        key = (tuple(texts), model)
        with lock:                               # 第二层等第一层算完直接用结果
            if key not in cache:
                kwargs = {"model": model} if model else {}
                mark_query()                     # 让核心的后台向量补算先停一停，别和查询抢 Ollama
                start = time.perf_counter()
                cache[key] = embed(texts, timeout=QUERY_EMBED_TIMEOUT, **kwargs)
                fn.stats.update(ok=bool(cache[key]), ms=round((time.perf_counter() - start) * 1000))
            return cache[key]
    fn.stats = {}
    return fn


def _session_layer_source(source, exclude) -> str | tuple[str, ...] | None:
    """决定 session 层查哪些来源：显式指定了别的来源（source=qq）或排除了 session 时返回 None。
    兼容旧习惯：exclude_sources="claude-session" 或 "session" 均排除全部 agent session；
    显式只排除单个非默认 session 来源（如 cursor-session / copilot-session）时保留其余 session 来源。"""
    if source:
        if source == "session":
            remaining = tuple(s for s in SESSION_SOURCES if s not in exclude)
            if not remaining:
                return None
            return "session" if len(remaining) == len(SESSION_SOURCES) else remaining
        if source in SESSION_SOURCES:
            return None if source in exclude else source
        return None
    if "session" in exclude or "claude-session" in exclude:
        return None
    remaining = tuple(s for s in SESSION_SOURCES if s not in exclude)
    if not remaining:
        return None
    return "session" if len(remaining) == len(SESSION_SOURCES) else (remaining[0] if len(remaining) == 1 else remaining)


def _wants_sessions(source, exclude) -> bool:
    return _session_layer_source(source, exclude) is not None


@dataclass
class _SearchLayer:
    name: str
    limit: int
    keyword: Callable
    semantic: Callable

    def merge(self, raw, vec):
        return _merge_layer(self.name, raw, vec, self.limit)


def default_layers(db, query, since=None, until=None, source=None, person=None, query_embed=None,
                   convs=None, exclude=()) -> dict:
    """聊天 / Jira 与 agent session 各自拆成独立的关键词、语义任务。
    2026-11-02 去掉了机器总结层：重放 150 条真实查询，总结在 135 条里排第一、占结果篇幅 39%，
    agent 很少点开，用户也不读（docs/decisions.md）。"""
    own = _per_thread(db)
    query_embed = query_embed or _shared_embed()

    def layer(name, limit, source, exclude=()):
        opts = dict(since=since, until=until, source=source, person=person, limit=limit, convs=convs, exclude=exclude)
        return _SearchLayer(name, limit,
                            own(partial(search_raw, query=query, **opts)),
                            own(partial(search_vector, query=query, embed_fn=query_embed, **opts)))

    layers = {}
    if source not in (*SESSION_SOURCES, "session"):
        layers["chat"] = layer("chat", 20, source, exclude)
    session_src = _session_layer_source(source, exclude)
    if session_src:
        layers["session"] = layer("session", 8, session_src)
    return layers


def _timed(fn):
    start = time.perf_counter()
    try:
        return list(fn() or []), round((time.perf_counter() - start) * 1000, 1), None
    except Exception as e:                    # 单层失败只影响这一层
        return [], round((time.perf_counter() - start) * 1000, 1), f"失败（{type(e).__name__}）"


def _render_hit(hit, db) -> str:
    layer = hit.get("layer")
    if layer == "chat":
        row = None
        if db is not None:
            row = db.execute("select * from events where source=? and id=?",
                             (hit.get("source"), hit.get("id"))).fetchone()
        if row:
            return render_context(event_context(db, row))
        return str(hit.get("text") or hit.get("title") or "")
    if layer == "session" and hit.get("source") in SESSION_SOURCES and db is not None:
        row = db.execute("select * from events where source=? and id=?", (hit["source"], hit["id"])).fetchone()
        if row:   # 注明所属会话：agent 曾把消息 id 当成会话 id 传给 get_context（M2 验收第 8 题）
            return (f"（所属会话 session:{row['conv_id']}）\n"
                    + render_context(event_context(db, row, radius=1), max_line=SESSION_LINE))
    if layer == "session":
        return f"[session · {hit.get('id')}] {hit.get('text') or hit.get('title') or ''}"
    return str(hit.get("text") or hit.get("title") or "")


def _clip(text: str, limit: int) -> str:
    data = text.encode()
    return text if len(data) <= limit else data[:max(0, limit)].decode("utf-8", "ignore")


SUMMARY_RESERVE = 400        # 给开头的来源汇总行预留的字节


def _hit_origin(hit, db) -> str:
    """一条结果来自哪里（自然语言）。向量结果没带会话类型，按 id 回库补。"""
    if not hit.get("source"):
        return str(hit.get("uid"))
    row = hit
    if not hit.get("conv_kind") and db is not None:
        found = db.execute("select source, conv_kind, conv_name, conv_id from events where source=? and id=?",
                           (hit["source"], hit.get("id"))).fetchone()
        row = dict(found) if found else hit
    return source_phrase(row)


MATCH_LABELS = {"exact": "【直接命中】", "partial": "【部分关键词】"}


def _apply_judgements(db, hits: list[dict]) -> list[dict]:
    """用户标过的结果：标有用的排前面，标错的排最后（仍然显示，带上标记）。"""
    marks = lookup(db, [h.get("uid") for h in hits])
    if not marks:
        return hits
    for h in hits:
        h["judgement"] = marks.get(h.get("uid"))
    order = {"useful": 0, None: 1, "wrong": 2}
    return sorted(hits, key=lambda h: order[(h.get("judgement") or {}).get("verdict")])   # sorted 是稳定排序


def _match_label(hit) -> str:
    if hit.get("match") == "semantic":
        sim = hit.get("similarity")
        return f"【语义相近{f' {sim:.2f}' if isinstance(sim, float) else ''}】"
    return MATCH_LABELS.get(hit.get("match"), "")


def _build_text(query: str, hits: list[dict], notes: list[str], db, max_bytes=MAX_BYTES, incomplete=False) -> str:
    note = "；".join(notes)
    tail = f"\n\n（{note}）" if note else ""
    header = f"检索「{query}」："
    # 每条带上 get_context 能用的 id（slack:<id> / session:<id> / jira:<KEY> …）
    # 惰性渲染：每条都要回库查前后文，而 4KB 通常只放得下三四条，装满就停
    blocks = (_clip(f"{i}. [id={hit.get('uid')}]{_match_label(hit)}{label(hit.get('judgement'))} "
                    f"{_render_hit(hit, db)}", BLOCK_MAX)
              for i, hit in enumerate(hits[:12], 1))
    if not hits:
        message = "部分检索未完成，已完成的检索没有命中。" if incomplete else "没有找到相关记录。"
        return _clip(header + "\n" + message + tail, max_bytes)
    weak = "" if any(h.get("match") == "exact" for h in hits[:12]) else \
        "\n（没有原文同时包含全部关键词；下面是只命中部分关键词或语义相近的结果，可能不相关，引用前先核对）"

    limit = max_bytes - len(tail.encode()) - len(weak.encode()) - SUMMARY_RESERVE
    body, shown = "", 0
    for block in blocks:
        piece = "\n" + block
        if len((header + body + piece).encode()) <= limit:
            body += piece
            shown += 1
            continue
        room = limit - len((header + body).encode())
        if room > 20:
            body += _clip(piece, room)
            shown += 1
        break
    # 回答时要说清结论来自哪里，例如「QQ 与 kai 的私聊、Slack #team-chat」（2026-10-22 用户要求）
    counts: dict[str, int] = {}
    for hit in hits[:shown]:
        origin = _hit_origin(hit, db)
        counts[origin] = counts.get(origin, 0) + 1
    origins = "、".join(f"{o}（{n} 条）" for o, n in counts.items())
    summary = _clip(f"\n本次结果来自：{origins}", SUMMARY_RESERVE - 10)
    return _clip(header + summary + weak + body + tail, max_bytes)


HEAD_CHAT = 2            # 前几名固定留给聊天原文（一手来源）
UNCOLLECTED_MIN = 3      # 英文词至少几个字母才拿去对没勾选的会话名：qa / md 能对上一大片 Slack 频道
SESSION_SLOTS = 3        # 之后聊天和 agent session 交替，session 保底占这么多个靠前的位置


def _tier(h: dict) -> int:
    """聊天直接命中 0 → 聊天其余（部分命中 / 语义相近，保持 RRF 顺序）1 → session 直接命中 2 → 其余 session 4。

    部分命中和语义相近不分先后（2026-11-04 复核 130 条回归变化）：原来部分命中固定排在语义相近前面，
    4～6 个词的查询里只命中一个常见词（name / uat / 1）的消息，把真正说中意思的原文挤出前 5——
    「export timeout 导出」丢了一条真正说中意思的原文。"""
    session = h.get("source") in SESSION_SOURCES
    match = h.get("match")
    if not session:
        return 0 if match == "exact" else 1
    return 2 if match == "exact" else 4


DEDUPE_PREFIX = 40      # 开头这么多字相同、同一会话同一发送人，算同一条通知


def _dedupe(hits: list[dict]) -> list[dict]:
    """同一会话、同一发送人、开头相同的结果只留排名最靠前的一条。Jira 机器人在 dm:Jira 里每改一次描述发一条
    「Dana Wu updated the description PRJ-103…」，一次查询前 10 名被它占了 6 个（2026-11-04）。"""
    seen, out = set(), []
    for h in hits:
        text = " ".join((h.get("text") or "").split())[:DEDUPE_PREFIX]
        key = (h.get("source"), h.get("conv_id"), h.get("actor_name"), text) if text else None
        if key and key in seen:
            continue
        if key:
            seen.add(key)
        out.append(h)
    return out


def _rank_sources(hits: list[dict]) -> list[dict]:
    """一手来源（聊天 / Jira 原文）优先，agent session（用户和 agent 的转述）不挤掉它，但必须看得见。

    2026-11-04 重放真实查询：session 只占全部消息的 6%，却占了前 12 名的 42%、前 3 名的 41%，
    因为 session 单条很长、语义上和什么话题都沾边，又和聊天按同一个 RRF 分数排。
    试过两种一刀切，都不行：
    - 聊天全部排在 session 前面：session 的直接命中从 147 个掉到 19 个，而 STATE_MISMATCH、
      UserAliasService 这类代码相关的词答案只在 session 里；
    - 只保直接命中、其余 session 沉底：检索回归里 agent 点开过的「alias aka name 重名 命名」那条
      （部分命中的 session）从第 2 名掉出前 10。
    所以：前 HEAD_CHAT 名给聊天；其后聊天（直接 / 部分命中）和 session 交替，session 先，保底 SESSION_SLOTS 个，
    直接命中的优先、其余按原来的排序（结果总长 4KB 只显示前几条，所以位置要靠前）；
    聊天的部分命中和语义相近按 RRF 顺序混排（见 _tier）；剩下的 session 最后。同一层内保持原来的 RRF 顺序。"""
    ordered = sorted(hits, key=_tier)
    chat = [h for h in ordered if _tier(h) in (0, 1)]
    sessions = [h for h in ordered if h.get("source") in SESSION_SOURCES]
    head, rest = chat[:HEAD_CHAT], chat[HEAD_CHAT:]
    slots = sessions[:SESSION_SLOTS]
    mixed = []
    for i in range(max(len(rest), len(slots))):
        mixed += slots[i:i + 1] + rest[i:i + 1]
    return head + mixed + sessions[SESSION_SLOTS:]


def search_memory(db, query, since=None, until=None, source=None, person=None,
                  layers=None, timeouts=None, convs=None, exclude=()) -> dict:
    """并行查各层，返回 {text, hits, timings, notes}；永不因单层异常抛错。
    convs：已解析的会话 [(source, conv_id)]，只在这些会话里找；exclude：额外排除的来源。"""
    query_embed = _shared_embed()
    groups = layers if layers is not None else \
        default_layers(db, query, since, until, source, person, query_embed=query_embed,
                       convs=convs, exclude=tuple(exclude))
    timeouts = {**DEFAULT_TIMEOUTS, **(timeouts or {})}
    tasks = {}
    for name, layer in groups.items():
        if isinstance(layer, _SearchLayer):
            tasks[name, "关键词"] = layer.keyword
            tasks[name, "语义"] = layer.semantic
        else:
            tasks[name, ""] = layer
    executor = ThreadPoolExecutor(max_workers=max(1, len(tasks)))
    started = time.perf_counter()
    futures = {key: executor.submit(_timed, fn) for key, fn in tasks.items()}
    parts, timings, notes = {}, {}, []
    try:
        for (name, kind), future in futures.items():
            budget = timeouts.get(name, 1.0)
            try:
                hits, ms, error = future.result(timeout=max(0.0, started + budget - time.perf_counter()))
            except FutureTimeout:
                hits, ms, error = [], round((time.perf_counter() - started) * 1000, 1), "超时"
            parts[name, kind] = hits
            timings[name] = max(timings.get(name, 0), ms)
            if error:
                notes.append(f"{name} 层{kind}{error}")
    finally:
        executor.shutdown(wait=False, cancel_futures=True)
    results = {name: layer.merge(parts[name, "关键词"], parts[name, "语义"])
               if isinstance(layer, _SearchLayer) else parts[name, ""] for name, layer in groups.items()}

    incomplete = bool(notes) or query_embed.stats.get("ok") is False
    if query_embed.stats.get("ok") is False:
        notes.append(VECTOR_DOWN_NOTE)
    merged = _dedupe(_rrf(results))
    if convs is None and source not in (*SESSION_SOURCES, "session"):
        merged = _rank_sources(merged)
    if db is not None:
        merged = _apply_judgements(db, merged)
    if not merged and db is not None:
        notes += _empty_hints(db, query, since, until, source, person)
    strong = any(h.get("match") == "exact" for h in merged[:12])
    if db is not None and not strong and convs is None:
        hint = candidate_hint(db, query, person, source)     # 关键词对不上时，把可能相关的会话摆出来
        if hint:
            notes.append(hint)
        names = [t for t in terms(query) if len(t) >= (UNCOLLECTED_MIN if t.isascii() else 2)] + ([person] if person else [])
        hint = uncollected_hint(db, names, source)
        if hint:
            notes.append(hint)
    started = time.perf_counter()
    text = _build_text(query, merged, notes, db, incomplete=incomplete)
    return {
        "text": text,
        "hits": merged,
        "timings": timings,
        "notes": notes,
        "vector": dict(query_embed.stats),           # 查询向量有没有算出来、用了多久（使用记录里复盘用）
        "render_ms": round((time.perf_counter() - started) * 1000),
    }


READ_WORDS = ("聊天记录", "消息记录", "聊天", "对话")


def _empty_hints(db, query, since, until, source, person) -> list[str]:
    """搜空时说清可能的原因和下一步，免得 agent 当成「没有这回事」（10-23～10-28 的 14 次搜空，
    多数是时间窗很窄、早于采集起点、或者其实是想读一段聊天）。"""
    hints = []
    group = SOURCE_GROUPS.get(source, (source,)) if source else None
    rows = db.execute("select source, min(ts) from events group by source").fetchall()
    starts = {r[0]: r[1] for r in rows if not group or r[0] in group}
    if until and starts:
        bound = utc_bound(until, end=True)
        late = [f"{SOURCE_LABELS.get(s, s)} 从 {local_time(t)[:5]}" for s, t in starts.items() if bound <= t]
        if late:
            hints.append("时间范围早于采集起点（" + "、".join(late) + " 才有记录）")
    relax = []
    for name, kwargs in (("person", {"person": None}), ("source", {"source": None}),
                         ("时间范围", {"since": None, "until": None})):
        if not {"person": person, "source": source, "时间范围": since or until}[name]:
            continue
        args = {"since": since, "until": until, "source": source, "person": person, **kwargs}
        n = len(search_raw(db, query, limit=20, **args))
        if n:
            relax.append(f"去掉 {name} 有 {n}{'+' if n >= 20 else ''} 条")
    if relax:
        hints.append("放宽条件：" + "，".join(relax))
    narrow = since and until and _hours(since, until) <= 24
    if any(w in query for w in READ_WORDS) or narrow:
        hints.append("如果是想读某个会话一段时间的原文，用 get_messages(conversation, since, until)")
    return hints


def _hours(since, until) -> float:
    try:
        a, b = (datetime.fromisoformat(utc_bound(v)) for v in (since, until))
        return (b - a).total_seconds() / 3600
    except (TypeError, ValueError):
        return 1e9
