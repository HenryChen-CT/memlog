"""从本机 memlog 历史提取术语表与常见人名（供 Murmur 整理稿等外部工具纠正 ASR 错词）。

纯本地 SQLite 只读，不调大模型、不跑向量嵌入，百毫秒级返回。
只返回去重后的词条和人名列表，不返回聊天原文。
排除 murmur 自身来源，避免旧转写错词自我强化。
"""
import re
from collections import Counter, defaultdict
from datetime import datetime, timedelta, timezone

from memlog.filters import SESSION_SOURCES
from memlog.raw_search import search_raw

DEFAULT_DAYS = 60
DEFAULT_LIMIT = 100
DEFAULT_PEOPLE = 30
MAX_RECENT_EVENTS = 5000

_URL_RE = re.compile(r"https?://\S+|www\.\S+", re.I)
_EMAIL_RE = re.compile(r"\b[\w.+-]+@[\w-]+\.[\w.-]+\b")
_PATH_RE = re.compile(r"(?:^|[\s'\"(])(?:/[\w.-]+){2,}")
_HEX_RE = re.compile(r"^(?:0x)?[0-9a-f]{7,}$", re.I)
# UUID 片段（如 a1b2-466a0a3aede5）
_UUID_PART_RE = re.compile(r"^[0-9a-f]{4,}(?:-[0-9a-f]{4,})+$", re.I)
_TICKET_RE = re.compile(r"^[A-Z]{2,8}-\d{2,}$")
# 测试样例/临时编号（如 item-test1, demo-case04）
_SAMPLE_SUFFIX_RE = re.compile(r"(?:^|[-_])test\d+$|[-_][A-Za-z]+\d{2,}$", re.I)
# bot / 告警账号过滤
_BOT_NAME_RE = re.compile(r"(?:^|[-_\s])(?:bot|alarm|alert|webhook|notifier|cron|ci|cd)(?:$|[-_\s])|bot$", re.I)
_NON_PERSON_NAMES = frozenset({"jira", "claude", "github", "gitlab", "slack", "datadog", "system", "admin", "unknown"})
# 英文术语 / 缩写 / 驼峰 / 带连字符词（如 GraphQL, Kafka, SLA, re-allocate）
_TERM_RE = re.compile(r"\b[A-Za-z][A-Za-z0-9]*(?:[-_][A-Za-z0-9]+){0,2}\b")
_CJK_RE = re.compile(r"[\u4e00-\u9fff]{2,4}")

# 常见英文高频词与代码关键字：不值得进术语表
_STOPWORDS = frozenset({
    "the", "and", "for", "that", "this", "with", "from", "have", "has", "had", "are", "was", "were",
    "been", "will", "would", "could", "should", "can", "may", "might", "not", "but", "you", "your",
    "they", "them", "their", "our", "out", "all", "any", "one", "two", "now", "new", "use", "used",
    "using", "see", "get", "set", "add", "run", "try", "let", "put", "way", "day", "how", "why",
    "who", "what", "when", "where", "which", "then", "than", "also", "just", "only", "more", "most",
    "some", "such", "each", "into", "over", "after", "before", "about", "there", "here", "these",
    "those", "very", "well", "good", "need", "want", "make", "made", "work", "done", "back", "still",
    "same", "other", "first", "last", "next", "time", "date", "year", "week", "today", "line", "file",
    "files", "path", "dir", "code", "test", "tests", "data", "info", "warn", "error", "errors", "debug",
    "true", "false", "null", "none", "void", "self", "cls", "def", "class", "import", "return", "pass",
    "raise", "except", "finally", "async", "await", "yield", "break", "continue", "while", "else",
    "elif", "switch", "case", "default", "const", "var", "val", "final", "static", "public", "private",
    "protected", "interface", "struct", "enum", "type", "string", "int", "float", "bool", "boolean",
    "list", "dict", "map", "array", "object", "json", "yaml", "toml", "xml", "html", "css", "sql",
    "text", "name", "value", "key", "keys", "item", "items", "count", "size", "index", "start", "end",
    "open", "close", "read", "write", "load", "save", "check", "update", "delete", "insert", "select",
    "create", "table", "query", "result", "results", "status", "state", "config", "option", "options",
    "param", "params", "args", "kwargs", "output", "input", "stdout", "stderr", "print", "echo",
    "http", "https", "com", "org", "net", "png", "jpg", "jpeg", "gif", "pdf", "csv", "txt", "log",
    "logs", "tmp", "src", "bin", "env", "git", "diff", "commit", "branch", "merge", "push", "pull",
    "bash", "zsh", "python", "java", "swift", "node", "utf", "iso", "utc", "gmt", "est", "pst",
    "yes", "ok", "okay", "thanks", "thank", "please", "sorry", "hello", "hey", "hi", "bye",
    "todo", "note", "notes", "fix", "fixed", "bug", "issue", "change", "changes", "changed",
    "version", "build", "check", "step", "part", "mode", "level", "limit", "max", "min", "total",
    "local", "remote", "server", "client", "service", "system", "model", "field", "fields", "row",
    "rows", "column", "record", "event", "events", "message", "messages", "request", "response",
    "header", "body", "token", "user", "users", "id", "ids", "url", "uri", "api", "app", "web",
    "doc", "docs", "page", "view", "panel", "button", "menu", "tab", "window", "screen", "image",
})

# 转写里常见但对检索没区分度的中文词
_CJK_STOP = frozenset({
    "这个", "那个", "就是", "然后", "我们", "他们", "你们", "自己", "什么", "怎么", "为什么",
    "可以", "没有", "不是", "还是", "但是", "因为", "所以", "如果", "虽然", "已经", "现在",
    "时候", "地方", "东西", "问题", "情况", "方式", "过程", "系统", "其实", "大概", "可能",
    "比较", "一样", "一个", "一下", "一些", "一点", "知道", "觉得", "应该", "需要", "进行",
    "出来", "进去", "过去", "过来", "起来", "下去", "这里", "那里", "这边", "那边", "大家",
    "刚才", "之前", "之后", "以后", "目前", "今天", "昨天", "明天", "方面", "部分", "主要",
})


def _strip_noise(text: str) -> str:
    text = _URL_RE.sub(" ", text)
    text = _EMAIL_RE.sub(" ", text)
    text = _PATH_RE.sub(" ", text)
    return text


def _is_distinctive(tok: str) -> bool:
    """判断一个英文词是否像专有名词 / 缩写 / 术语（而非普通英文词）。"""
    if len(tok) < 2 or len(tok) > 32:
        return False
    if tok.isdigit() or _HEX_RE.match(tok) or _UUID_PART_RE.match(tok) or _TICKET_RE.match(tok) or _SAMPLE_SUFFIX_RE.search(tok):
        return False
    low = tok.lower()
    if low in _STOPWORDS:
        return False
    # 2 字母只留全大写缩写（如 QA, PR, UI, AI）
    if len(tok) == 2:
        return tok.isupper()
    # 纯小写单词（不带 -）大概率是普通英文词汇，不进术语表；带 - 的服务名/术语保留
    if tok.islower() and "-" not in tok:
        return False
    # 含下划线的代码标识符太长或太碎跳过
    if "_" in tok and (tok.islower() or tok.count("_") >= 2):
        return False
    if tok.count("-") >= 3:
        return False
    return True


def _shape_bonus(tok: str) -> float:
    """全大写缩写、驼峰命名、首字母大写的专有名词权重更高。"""
    if tok.isupper() and 2 <= len(tok) <= 6:
        return 1.6
    if any(c.isupper() for c in tok[1:]) and any(c.islower() for c in tok):
        return 1.8          # CamelCase / PascalCase（GraphQL, BigQuery）
    if tok[0].isupper() and any(c.islower() for c in tok[1:]):
        return 1.3          # 首字母大写（Kafka, Redis）
    if "-" in tok or "_" in tok:
        return 1.1
    return 0.8


def _extract_terms(text: str) -> set[str]:
    cleaned = _strip_noise(text)
    out = set()
    for m in _TERM_RE.finditer(cleaned):
        tok = m.group(0)
        if _is_distinctive(tok):
            out.add(tok)
    return out


def _pick_canonical(spellings: Counter) -> str:
    """同词不同大小写选最标准的写法。"""
    def rank(item):
        word, count = item
        has_mixed = any(c.isupper() for c in word[1:]) and any(c.islower() for c in word)
        is_title = word[0].isupper() and word[1:].islower()
        is_acronym = word.isupper() and 2 <= len(word) <= 6
        bonus = 3 if has_mixed else (2 if (is_title or is_acronym) else 1)
        return (bonus, count, word)
    return max(spellings.items(), key=rank)[0]


def _transcript_keywords(text: str, max_kw: int = 8) -> list[str]:
    """从转写文本抽若干高频特征词，用来在 memlog 里捞本场相关历史消息。"""
    cleaned = _strip_noise(text)
    ascii_counts: Counter[str] = Counter()
    for m in _TERM_RE.finditer(cleaned):
        tok = m.group(0)
        if _is_distinctive(tok) and len(tok) >= 3:
            ascii_counts[tok.lower()] += 1
    cjk_counts: Counter[str] = Counter()
    for m in _CJK_RE.finditer(cleaned):
        w = m.group(0)
        if w not in _CJK_STOP and len(set(w)) > 1:
            cjk_counts[w] += 1
    kws = [w for w, c in ascii_counts.most_common(max_kw) if c >= 2][: max_kw // 2 + 2]
    for w, c in cjk_counts.most_common(max_kw):
        if c >= 3 and len(kws) < max_kw:
            kws.append(w)
    return kws[:max_kw]


def _recent_terms(db, days: int, max_events: int) -> tuple[dict[str, float], dict[str, Counter]]:
    since = (datetime.now(timezone.utc) - timedelta(days=days)).isoformat()
    session_set = set(SESSION_SOURCES)
    rows = db.execute(
        "select source, text from events where source != 'murmur' and ts >= ? "
        "order by ts desc limit ?",
        (since, max_events),
    ).fetchall()
    scores: dict[str, float] = defaultdict(float)
    spellings: dict[str, Counter] = defaultdict(Counter)
    for r in rows:
        src = r["source"]
        src_weight = 0.55 if src in session_set else 1.0
        for tok in _extract_terms(r["text"] or ""):
            low = tok.lower()
            scores[low] += src_weight * _shape_bonus(tok)
            spellings[low][tok] += 1
    return scores, spellings


def _context_terms(db, text: str) -> tuple[dict[str, float], dict[str, Counter], Counter]:
    """用转写文本里的关键词在 memlog 做轻量 FTS 检索，捞出同主题历史里的术语和人名。"""
    scores: dict[str, float] = defaultdict(float)
    spellings: dict[str, Counter] = defaultdict(Counter)
    people: Counter[str] = Counter()
    kws = _transcript_keywords(text)
    if not kws:
        return scores, spellings, people
    seen_ids: set[tuple[str, str]] = set()
    for kw in kws:
        try:
            hits = search_raw(db, kw, limit=12, exclude=("murmur",))
        except Exception:
            continue
        for h in hits:
            key = (h.get("source") or "", h.get("id") or "")
            if key in seen_ids:
                continue
            seen_ids.add(key)
            for tok in _extract_terms(h.get("text") or ""):
                low = tok.lower()
                scores[low] += 3.0 * _shape_bonus(tok)
                spellings[low][tok] += 1
            actor = (h.get("actor_name") or "").strip()
            if actor and len(actor) <= 32:
                people[actor] += 1
    return scores, spellings, people


def _is_real_person(name: str) -> bool:
    n = name.strip()
    if not n or len(n) > 32:
        return False
    low = n.lower()
    if low in _NON_PERSON_NAMES or _BOT_NAME_RE.search(n):
        return False
    # 像 "alice-dev" / "ops-slack" 这种带连字符的技术账号名跳过
    if "-" in n and n.isascii() and " " not in n:
        return False
    return True


def _active_people(db, days: int, limit: int, boosted: Counter) -> list[str]:
    """最近活跃的同事/联系人名字（优先 persons 表里的标准名，过滤 bot 和系统账号）。"""
    since = (datetime.now(timezone.utc) - timedelta(days=days)).isoformat()
    scores: Counter[str] = Counter()
    try:
        rows = db.execute(
            "select p.name, count(*) as n from events e "
            "join persons p on p.person_id = e.person_id "
            "where e.source != 'murmur' and e.ts >= ? "
            "and coalesce(json_extract(e.extra, '$.is_bot'), 0) = 0 "
            "group by p.person_id order by n desc limit ?",
            (since, limit * 3),
        ).fetchall()
        for r in rows:
            name = (r["name"] or "").strip()
            if _is_real_person(name):
                scores[name] += r["n"]
    except Exception:
        pass
    for name, n in boosted.items():
        if _is_real_person(name):
            scores[name] += n * 20
    # 去重（大小写不敏感；如果已有全名如 "Alice Chen"，跳过重复的短名 "Alice"）
    out, seen = [], set()
    for name, _ in scores.most_common(limit * 3):
        low = name.lower()
        if low in seen:
            continue
        if " " not in low and any(s.startswith(low + " ") for s in seen):
            continue
        seen.add(low)
        out.append(name)
        if len(out) >= limit:
            break
    return out


def build(db, text: str | None = None, days: int = DEFAULT_DAYS,
          limit: int = DEFAULT_LIMIT, people_limit: int = DEFAULT_PEOPLE) -> dict:
    """生成给外部整理流程用的术语表：{terms: [...], people: [...]}。"""
    base_scores, spellings = _recent_terms(db, days=days, max_events=MAX_RECENT_EVENTS)
    ctx_people: Counter[str] = Counter()
    if text and text.strip():
        ctx_scores, ctx_spellings, ctx_people = _context_terms(db, text)
        for low, sc in ctx_scores.items():
            base_scores[low] = base_scores.get(low, 0.0) + sc
            spellings[low].update(ctx_spellings[low])

    people = _active_people(db, days=days, limit=people_limit, boosted=ctx_people)
    person_tokens = {part.lower() for name in people for part in name.split() if len(part) >= 2}

    # 至少在 2 条事件里出现过，过滤偶发拼写错误；并去掉已在 people 里的人名避免重复
    ranked = sorted(
        (
            (low, sc) for low, sc in base_scores.items()
            if sum(spellings[low].values()) >= 2 and low not in person_tokens
        ),
        key=lambda x: (-x[1], x[0]),
    )
    terms = [_pick_canonical(spellings[low]) for low, _ in ranked[:limit]]
    return {"terms": terms, "people": people}
