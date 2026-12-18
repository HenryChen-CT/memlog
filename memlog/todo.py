"""「现在有什么要我处理」：待我回复的消息 + 分给我、还没动的 ticket。

2026-10-23 用户问「今天有什么要我处理的工作」，日报写「待我回复：（无）」，可当天 Owen @我、kai 私聊里的问题、
Jira 分给我的 ticket 都没列出来：待回复不看 QQ，分给我的 ticket 根本不算待办。这里补上，并且用 agent session 的
动作（提交、PR、Jira 写入）和我在 Jira 上的操作判断一个 ticket 是否已经在处理。
"""
import html
import re
from datetime import datetime, timedelta, timezone

from memlog import replies
from memlog.context import format_event, local_time

ASSIGNED = re.compile(r"assigned ([A-Z][A-Z0-9]+-\d+) (.*) ⟶ you$")
# 建 ticket 时直接指给我，机器人只发「@X created a Sub-task PRJ-1 标题」，不会再发 assigned（2026-10-27 漏了 PRJ-111；
# 核对过私信里这类通知的 6 个 ticket，全是建时就指给我的）
CREATED = re.compile(r"created an? [\w-]+ ([A-Z][A-Z0-9]+-\d+) (.*)$")
AWAY = re.compile(r"assigned ([A-Z][A-Z0-9]+-\d+) .* from you ⟶ ")                # 转给了别人 / Unassigned
CLOSED = re.compile(r"transitioned ([A-Z][A-Z0-9]+-\d+) .* ⟶ (?:Done|Cancelled)$")
PEOPLE_SHOWN = 5              # 待确认的人员对应最多列几个
PER_CONV = 3                  # 同一个会话里待回复的多条只列最近几条


def assigned_tickets(db, since: str) -> list[dict]:
    """Slack 里 Jira 机器人的通知：「X assigned PRJ-1 标题 ⟶ you」或建时指给我的「created a Sub-task PRJ-1 标题」，
    同一个 ticket 取最近一次；之后转给别人、或变成 Done / Cancelled 的不算。"""
    out: dict[str, dict] = {}
    for r in db.execute("select * from events where source='slack' and actor_name='Jira' and ts>=? "
                        "and (text like '%assigned%' or text like '%created a%' or text like '%transitioned%') "
                        "order by ts", (since,)):
        text = (r["text"] or "").strip()
        m = ASSIGNED.search(text)
        if m:
            title = m.group(2).rsplit(" from ", 1)[0]     # 「from 原经办人」在最后，标题里也可能有 from
        else:
            m = CREATED.search(text)
            title = m.group(2) if m else ""
        if m:
            title = html.unescape(title)
            out[m.group(1)] = {"key": m.group(1), "title": title.rstrip("…").strip(), "row": dict(r)}
            continue
        gone = AWAY.search(text) or CLOSED.search(text)
        if gone:
            out.pop(gone.group(1), None)
    return list(out.values())


def ticket_activity(db, key: str, after: str) -> str | None:
    """分配之后我有没有动过这个 ticket：session 里的改动 / 提交 / PR / Jira 写入，或 Jira 上我的操作。"""
    from memlog.filters import SESSION_SOURCES, session_placeholders
    like = f"%{key}%"
    row = db.execute(
        f"select ts, conv_name from events where source in ({session_placeholders()}) and ts>? and extra like '%\"actions\"%' "
        "and (conv_name like ? or extra like ? or text like ?) order by ts desc limit 1",
        (*SESSION_SOURCES, after, like, like, like)).fetchone()
    if row:
        return f"{local_time(row['ts'])} 在 session「{row['conv_name']}」里有改动 / 提交"
    row = db.execute("select ts, text from events where source='jira' and is_me=1 and ts>? and "
                     "(conv_id=? or thread_id=? or text like ?) order by ts desc limit 1",
                     (after, key, key, like)).fetchone()
    if row:
        return f"{local_time(row['ts'])} 在 Jira 上：{' '.join(row['text'].split())[:60]}"
    return None


def build(db, days: int = 3, now: datetime | None = None) -> str:
    now = now or datetime.now(timezone.utc)
    since = (now - timedelta(days=days)).isoformat()
    replies.refresh(db, now.isoformat())
    lines = [f"最近 {days} 天要我处理的事（规则判断，可能有漏；重要的用 get_context 看原文）："]

    waiting = [r for r in replies.pending(db) if r["ts"] >= since]
    lines.append(f"\n## 待我回复（{len(waiting)} 条）")
    if not waiting:
        lines.append("（没有）")
    groups: dict[tuple, list] = {}
    for r in waiting:
        groups.setdefault((r["source"], r["conv_id"]), []).append(r)
    for items in sorted(groups.values(), key=lambda rs: rs[-1]["ts"], reverse=True):
        more = f"（共 {len(items)} 条，列最近 {PER_CONV} 条）" if len(items) > PER_CONV else ""
        lines.append(f"- {items[-1]['conv_name']}{more}")
        lines += [f"  {format_event(r)[:240]}  [id={r['source']}:{r['id']}]" for r in items[-PER_CONV:]]

    todo, started = [], []
    for t in assigned_tickets(db, since):
        act = ticket_activity(db, t["key"], t["row"]["ts"])
        (started if act else todo).append((t, act))
    lines.append(f"\n## 分给我、还没动的 ticket（{len(todo)} 个）")
    lines += [f"- {t['key']} {t['title']}（{local_time(t['row']['ts'])} 分给我）" for t, _ in todo] or ["（没有）"]
    if started:
        lines.append(f"\n## 分给我、已经在处理的（{len(started)} 个）")
        lines += [f"- {t['key']} {t['title']}：{act}" for t, act in started]
    lines.append("\nticket 现在的状态请用 Jira MCP 查；分给我之后我在 session 里没留下改动的，会算作「还没动」。")
    from memlog.people import handle_line, pending
    sug = pending(db)
    if sug:      # 不推送，问「有什么要我处理」时顺带列（2026-11-05 用户定）
        lines.append(f"\n## 待确认是谁的账号（{len(sug)} 个）")
        lines += [f"- {handle_line(c)} 可能是 {c['target']}（{c['reason']}）" for c in sug[:PEOPLE_SHOWN]]
        if len(sug) > PEOPLE_SHOWN:
            lines.append(f"（还有 {len(sug) - PEOPLE_SHOWN} 个，用 list_people 看全部）")
        lines.append("用选项问用户是不是同一个人，确认后调 link_person。")
    return "\n".join(lines)
