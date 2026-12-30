"""get_topic 的输出（计划 Task 5、6）：是什么 → 原文时间线 → 参与的人 / 待我回复。

ticket 号按规则收集相关消息（topics.topic_rows）；一句话描述用检索即时拼（命中 + 同 thread），并说明这是即时拼的。
Jira 只存 30 天，当前状态、经办人、描述一律实时查（查不到就注明）。
"""
import json
from concurrent.futures import ThreadPoolExecutor

from memlog import replies
from memlog.context import format_event, local_time
from memlog.filters import SESSION_SOURCES
from memlog.session_results import actions_text, all_actions, conclusion
from memlog.topics import HOW_LABELS, ticket_key, tickets_in, topic_rows

MAX_BYTES = 8192
LINE = 300
KEEP_HEAD, KEEP_TAIL = 5, 40         # 超长时保留最早几条和最近的这么多条聊天
INSTANT_HITS = 15
JIRA_WORKERS = 4


def _clip(text: str, limit: int) -> str:
    data = text.encode()
    return text if len(data) <= limit else data[:limit].decode("utf-8", "ignore") + "\n…（超长截断）"


def _jira_issue_lines(key, jira_fn) -> list[str]:
    try:
        issue = jira_fn(key)
        lines = [f"- [Jira · {key} · {issue.get('status') or '?'}] {issue.get('title') or ''}"
                 f"（经办人：{issue.get('assignee') or '未分配'}，实时）"]
        if issue.get("description"):
            lines.append("  " + " ".join(issue["description"].split())[:400])
        return lines
    except Exception as e:
        return [f"- [Jira · {key}] 实时查询失败（{type(e).__name__}），状态请用 Jira MCP 查"]


def _jira_lines(keys, jira_fn) -> list[str]:
    """几个 ticket 并行查（串行要 2 秒多），输出顺序和 keys 一致。"""
    keys = list(keys)
    if not keys:
        return []
    if len(keys) == 1:
        return _jira_issue_lines(keys[0], jira_fn)
    with ThreadPoolExecutor(max_workers=min(JIRA_WORKERS, len(keys))) as pool:
        return [line for lines in pool.map(lambda k: _jira_issue_lines(k, jira_fn), keys) for line in lines]


def _timeline(rows, how_of=None) -> tuple[list[str], list[str]]:
    """返回（聊天和 Jira 的行，session 折叠行）。"""
    chat, sessions = [], {}
    for r in rows:
        if r["source"] in SESSION_SOURCES:
            sessions.setdefault(r["conv_id"], []).append(r)
            continue
        how = how_of(r) if how_of else r.get("how")
        tag = HOW_LABELS.get(how, how or "")
        chat.append(f"{format_event(r)[:LINE]}  (id={r['source']}:{r['id']}{' · ' + tag if tag else ''})")
    session_lines = []
    for cid, items in sessions.items():
        done = actions_text(all_actions(items))
        final = conclusion(items)
        session_lines.append(f"- [id=session:{cid}] {items[0]['conv_name']}（{len(items)} 条，"
                             f"{local_time(items[0]['ts'])}～{local_time(items[-1]['ts'])}）"
                             + (f"\n  动作：{done[:300]}" if done else "")
                             + (f"\n  最后结论：{' '.join(final['text'].split())[:200]}" if final else ""))
    return chat, session_lines


def _people_and_waiting(db, rows) -> list[str]:
    count: dict[str, int] = {}
    for r in rows:
        if r["source"] in SESSION_SOURCES or r.get("is_me"):
            continue
        try:
            if json.loads(r.get("extra") or "{}").get("is_bot"):
                continue
        except ValueError:
            pass
        name = r.get("actor_name") or "未知"
        count[name] = count.get(name, 0) + 1
    out = []
    if count:
        out.append("参与的人：" + "、".join(f"{n}（{c}）" for n, c in sorted(count.items(), key=lambda kv: -kv[1])[:12]))
    ids = {(r["source"], r["id"]) for r in rows}
    waiting = [r for r in replies.pending(db) if (r["source"], r["id"]) in ids]
    if waiting:
        out.append("待我回复：")
        out += [f"- {format_event(r)[:200]}  (id={r['source']}:{r['id']})" for r in waiting[-5:]]
    return out


def _fit(head: list[str], chat: list[str], tail: list[str]) -> str:
    """超长时先删中段最旧的聊天，保留最早几条和最近的。"""
    def build(lines):
        return "\n".join(head + (["\n原文时间线（按时间）："] + lines if lines else []) + tail)
    text = build(chat)
    if len(text.encode()) <= MAX_BYTES or len(chat) <= KEEP_HEAD + 5:
        return _clip(text, MAX_BYTES)
    tail_n = KEEP_TAIL
    while tail_n > 5:
        lines = chat[:KEEP_HEAD] + [f"…（中间省略 {len(chat) - KEEP_HEAD - tail_n} 条，按时间或关键词用 "
                                    f"get_messages / search_memory 细看）"] + chat[-tail_n:]
        text = build(lines)
        if len(text.encode()) <= MAX_BYTES:
            return text
        tail_n -= 5
    return _clip(text, MAX_BYTES)


def assemble(db, query: str, jira_fn=None, search_fn=None) -> str:
    if jira_fn is None:
        from memlog.jira_client import JiraClient
        client = JiraClient(timeout=3.0)
        jira_fn = client.issue
    key = ticket_key(query)
    if key is None:
        return instant(db, query, jira_fn, search_fn)
    rows = topic_rows(db, key)
    keys = [key] + [k for k in tickets_in(rows) if k != key]
    head = [f"# {key}"]
    jira = _jira_lines(keys[:3], jira_fn)
    if jira:
        head += ["\n是什么："] + jira
    if not rows:
        head.append("\nmemlog 里还没有和它相关的消息（Jira 只存 30 天，更早的历史请查 Jira）。")
    chat, sessions = _timeline(rows)
    tail = []
    if sessions:
        tail += ["\n相关 agent session（细节：get_context(session:<id>)）："] + sessions
    extra = _people_and_waiting(db, rows)
    if extra:
        tail += [""] + extra
    tail.append("\n归属说明：直接提到 = 原文里有 ticket 号；同 thread = 和它在同一个 thread。"
                "没写 ticket 号的讨论不在这里，用 search_memory 按关键词找。"
                "Jira 只存 30 天，更早的 Jira 历史请查 Jira。")
    return _fit(head, chat, tail)


def instant(db, query: str, jira_fn, search_fn=None) -> str:
    """一句话描述：检索命中 + 同 thread 即时拼一条时间线。"""
    if search_fn is None:
        from memlog.search import chat_hits, session_hits

        def search_fn(q):
            return chat_hits(db, q, limit=INSTANT_HITS) + session_hits(db, q, limit=5)
    hits = search_fn(query)
    matched = {(h["source"], h["id"]) for h in hits if h.get("source")}
    rows: dict[tuple, dict] = {}
    for h in hits:
        if not h.get("source"):
            continue
        r = db.execute("select * from events where source=? and id=?", (h["source"], h["id"])).fetchone()
        if r:
            rows[(r["source"], r["id"])] = dict(r)
    for r in list(rows.values()):
        if r.get("thread_id") and r["source"] not in ("jira", *SESSION_SOURCES):
            for t in db.execute("select * from events where source=? and conv_id=? and thread_id=?",
                                (r["source"], r["conv_id"], r["thread_id"])):
                rows.setdefault((t["source"], t["id"]), dict(t))
    ordered = sorted(rows.values(), key=lambda r: (r["ts"], r["id"]))
    head = [f"# {query}（按检索即时拼的）"]
    jira = _jira_lines(tickets_in(ordered), jira_fn)
    if jira:
        head += ["\n涉及的 ticket："] + jira
    if not ordered:
        head.append("\n没有找到相关记录。")
    chat, sessions = _timeline(ordered, how_of=lambda r: "命中" if (r["source"], r["id"]) in matched else "thread")
    tail = []
    if sessions:
        tail += ["\n相关 agent session（细节：get_context(session:<id>)）："] + sessions
    extra = _people_and_waiting(db, ordered)
    if extra:
        tail += [""] + extra
    tail.append("\n这是即时拼的：命中 = 检索直接命中，thread = 命中消息所在 thread 的其他消息。"
                "ticket 号查询会得到更完整的话题。")
    return _fit(head, chat, tail)
