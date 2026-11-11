"""每小时归类：整理素材 → 大模型 → ticket / 话题归属推断、待回复判断（议题 1、3）。

2026-11-02 起不再写小时摘要（用户不读；检索里摘要排第一、占结果篇幅 39%，反而挤掉原文），
只留这一轮顺带做的归类：没写 ticket 号的聊天（多是 QQ）归到 ticket / 话题，get_topic 用；
「待我回复」里已答复的判断，get_todo 用。函数名 summarize_hour 沿用，免得改调度和命令。"""
import json
from datetime import datetime, timedelta, timezone

from memlog import config, replies
from memlog.context import local_time
from memlog.llm import complete_json
from memlog.material import collect, mark_digested, render
from memlog.refs import known_prefixes
from memlog.store import now as utc_now
from memlog.topics import create_topic, ensure_topics, link as topic_link, recent_topics

SCHEMA = """
create table if not exists attributions(
  source text not null, id text not null, ticket text not null,
  reason text, period_key text not null, status text not null default 'inferred',
  created_at text not null,
  primary key (source, id, ticket));
create index if not exists attributions_ticket on attributions(ticket);
"""

SYSTEM = """你在帮用户（下文的「我」）把一小时的工作聊天记录归类。素材里每条消息有编号（e1、e2…；agent session 是 s1、s2…）。

要求：
1. 发送人写成「我」的消息才是我发的；机器人发的频道总结只能当线索。
2. segments：把说同一件事的消息分成一段。能判断属于哪个 ticket（形如 PRJ-104）就填 ticket，并用一句话写理由；判断不了填 null。QQ、微信没有 thread，要靠上下文判断。
   没有 ticket 时：属于「近期话题」里的某一个就填 topic_ref（如 "T3"）；都不属于、但这件事之后还会继续讨论、值得跟踪，就在 new_topic 填一个 20 字以内的标题（一次最多 3 个，寒暄、一次性的小事不要建）；否则两个都填 null。
3. replied：如果给了「待判断是否已回复」的候选（c1、c2…），判断我在本小时的消息里是否已经答复了它。replied 里只放已答复的，写理由；没答复的不要放进去，一个都没有就写 []。
4. 只输出一个合法的 JSON 对象，前后不要有任何文字：{"segments": [{"ids": [...], "ticket": ..., "topic": "...", "topic_ref": ..., "new_topic": ..., "reason": "..."}], "replied": [{"id": "c1", "reason": "..."}]}"""

CORRECTIONS = 20
MAX_NEW_TOPICS = 3     # 一次小时摘要最多新建几个话题（防碎片化）


def ensure_attributions(db) -> None:
    db.executescript(SCHEMA)
    db.commit()


def hour_key(ts: str) -> str:
    return datetime.fromisoformat(ts).astimezone().strftime("%Y-%m-%dT%H")


def hour_bounds(key: str) -> tuple[str, str]:
    start = datetime.strptime(key, "%Y-%m-%dT%H").astimezone()
    return (start.astimezone(timezone.utc).isoformat(),
            (start + timedelta(hours=1)).astimezone(timezone.utc).isoformat())


def _corrections(db) -> str:
    rows = db.execute(
        "select a.ticket, e.conv_name, e.text from attributions a join events e "
        "on e.source=a.source and e.id=a.id where a.status='rejected' order by a.created_at desc limit ?",
        (CORRECTIONS,)).fetchall()
    ensure_topics(db)
    rows += db.execute(                            # 普通话题的纠正（topic_events 里用户否决的）
        "select t.title as ticket, e.conv_name, e.text from topic_events x join topics t on t.id=x.topic_id "
        "join events e on e.source=x.source and e.id=x.id where x.status='rejected' and t.kind='topic' "
        "order by x.created_at desc limit ?", (CORRECTIONS,)).fetchall()
    if not rows:
        return ""
    lines = [f"- 「{' '.join(r['text'].split())[:60]}」（{r['conv_name']}）不属于 {r['ticket']}" for r in rows]
    return "\n\n## 用户纠正过的归属（不要再犯）\n" + "\n".join(lines)


def _reply_candidates(db, material, end: str) -> tuple[str, dict]:
    """本小时我在聊天里发过言，才让大模型判断之前的待回复是否已经答复。"""
    if not any(r["is_me"] and r["source"] != "claude-session" for r in material.rows):
        return "", {}
    replies.refresh(db, end)        # 窗口从这个小时往回算，补跑旧的小时摘要时不按今天算
    rows = replies.pending(db, until=end)
    if not rows:
        return "", {}
    ids = {f"c{i}": r for i, r in enumerate(rows, 1)}
    lines = [f"{cid} {local_time(r['ts'])} {r['actor_name']}（{r['conv_name']}）：{' '.join(r['text'].split())[:300]}"
             for cid, r in ids.items()]
    return "\n\n## 待判断是否已回复\n" + "\n".join(lines), ids


def _label(key: str) -> str:
    hour = int(key[-2:])
    return f"{key[:10]} {hour:02d}:00～{hour + 1:02d}:00"


def summarize_hour(store, llm, key: str, floor: str) -> dict | None:
    """总结 key 这个小时；没有新事件时返回 None，不调大模型。大模型失败时抛 LLMError，事件不标记为已总结。"""
    db = store.db
    ensure_attributions(db)
    start, end = hour_bounds(key)
    rows = collect(db, floor, end, exclude=tuple(config.load()["summary"]["local_only_sources"]))
    if not rows:
        return None
    material = render(rows, period_start=start, db=db)
    extra, cands = _reply_candidates(db, material, end)
    topic_text, topic_map = _recent_topics_prompt(db)
    user = f"时间：{_label(key)}（本地时间）\n\n{material.text}{extra}{topic_text}{_corrections(db)}"
    data, reply = complete_json(llm, SYSTEM, user)

    _save_attributions(db, data.get("segments") or [], material.ids, key)
    _save_topics(db, data.get("segments") or [], material.ids, topic_map)
    for item in data.get("replied") or []:
        row = cands.get(item.get("id"))
        if row:
            replies.mark_inferred(db, row["source"], row["id"], str(item.get("reason") or "")[:200])
    mark_digested(db, rows, key)
    return {"key": key, "events": len(rows), "input_tokens": reply.input_tokens,
            "output_tokens": reply.output_tokens}


def _save_attributions(db, segments, ids: dict, key: str) -> None:
    """只记推断出来的归属：事件里直接提到的 ticket 已经在 refs 里，不用推断。"""
    prefixes = known_prefixes()
    for seg in segments:
        ticket = str(seg.get("ticket") or "").strip().upper()
        if not ticket or ticket.split("-")[0] not in prefixes:
            continue
        for sid in seg.get("ids") or []:
            row = ids.get(sid)
            if not row or row["source"] == "claude-session" or ticket in json.loads(row["refs"] or "[]"):
                continue
            db.execute("insert or ignore into attributions values (?,?,?,?,?,'inferred',?)",
                       (row["source"], row["id"], ticket, str(seg.get("reason") or "")[:200], key, utc_now()))
    db.commit()


def _recent_topics_prompt(db) -> tuple[str, dict]:
    """近期话题清单（T1、T2…）：小时摘要把讨论归到已有话题，而不是每次都新起一个。"""
    items = recent_topics(db)
    if not items:
        return "", {}
    refs = {f"T{i}": t["id"] for i, t in enumerate(items, 1)}
    lines = [f"T{i} {t['title']}（最近 {local_time(t['last_event_ts'] or t['updated_at'])[:5]}）"
             for i, t in enumerate(items, 1)]
    return "\n\n## 近期话题\n" + "\n".join(lines), refs


def _save_topics(db, segments, ids: dict, topic_map: dict) -> None:
    """没有 ticket 的段归到话题：已有话题（topic_ref）或新建（new_topic，一次最多 MAX_NEW_TOPICS 个）。"""
    created = 0
    for seg in segments:
        if str(seg.get("ticket") or "").strip():
            continue
        items = [(r["source"], r["id"]) for sid in seg.get("ids") or [] if (r := ids.get(sid))]
        if not items:
            continue
        reason = str(seg.get("reason") or seg.get("topic") or "")[:200]
        ref = str(seg.get("topic_ref") or "").strip().upper()
        if ref in topic_map:
            topic_link(db, topic_map[ref], items, "inferred", reason)
        elif (title := str(seg.get("new_topic") or "").strip()) and created < MAX_NEW_TOPICS:
            topic_link(db, create_topic(db, title[:40]), items, "inferred", reason)
            created += 1
