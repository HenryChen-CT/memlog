"""待我回复：规则先判，判断不了的留给小时摘要的大模型（议题 1）。

候选：别人发的（非机器人）私聊，或正文里 @ 了我的名字。Slack 的 extra.reasons 里的 mention 是整个
thread 级别的标记（同 thread 的 "ok" 也带），不能用来判断单条消息。
已回复（规则）：之后我在同一 thread（含回在候选这条的 thread 里）、同一私聊发过言，或我的消息 @ 了对方。
"""
import json
from datetime import datetime, timedelta, timezone

from memlog import config
from memlog.related import is_dm

SCHEMA = """
create table if not exists replies(
  source text not null, id text not null, status text not null,
  reason text, updated_at text not null,
  primary key (source, id));
"""
CHAT_SOURCES = ("slack", "qq", "qqdb", "wechat")   # qqdb 漏了：QQ 换成本地库后整个不在候选里（2026-10-23）
# Jira 评论里 @ 我也要回（2026-10-27 漏了 Ethan 在 PRJ-101 的提问）；ticket 不是私聊，只看 @，
# 之后我在同一 ticket 下评论就算回了（thread_id 是 ticket 号）
MENTION_SOURCES = (*CHAT_SOURCES, "jira")
WINDOW_DAYS = 7


def ensure_replies(db) -> None:
    db.executescript(SCHEMA)
    db.commit()


def my_names(db, source: str) -> set[str]:
    names = {r[0] for r in db.execute(
        "select distinct actor_name from events where source=? and is_me=1 and actor_name is not null",
        (source,))}
    names |= set(config.load().get(source, {}).get("my_names", []))
    return names - {"我"}


def _is_bot(row) -> bool:
    try:
        return bool(json.loads(row["extra"] or "{}").get("is_bot"))
    except json.JSONDecodeError:
        return False


def candidates(db, since: str) -> list[dict]:
    out = []
    for source in MENTION_SOURCES:
        names = my_names(db, source)
        for r in db.execute("select * from events where source=? and is_me=0 and ts>=? order by ts",
                            (source, since)):
            r = dict(r)
            if _is_bot(r):
                continue
            if is_dm(source, r["conv_kind"]) or any(f"@{n}" in (r["text"] or "") for n in names):
                out.append(r)
    return out


def rule_reply(db, row) -> str | None:
    """返回判定已回复的理由；判断不了返回 None。"""
    conds, params = ["thread_id = ?"], [row["id"]]          # 回在候选这条消息的 thread 里
    if row["thread_id"]:
        conds.append("thread_id = ?")
        params.append(row["thread_id"])
    if is_dm(row["source"], row["conv_kind"]):           # Slack 叫 dm，QQ / 微信叫 private
        conds.append("conv_id = ?")
        params.append(row["conv_id"])
    if row.get("actor_name"):
        conds.append("text like ?")
        params.append(f"%@{row['actor_name']}%")
    hit = db.execute(
        f"select ts, text from events where source=? and is_me=1 and ts>? and ({' or '.join(conds)}) "
        f"order by ts limit 1", [row["source"], row["ts"], *params]).fetchone()
    if hit:
        return f"我 {hit['ts']} 回复：{' '.join(hit['text'].split())[:60]}"
    return None


def refresh(db, now: str | None = None) -> None:
    ensure_replies(db)
    now = now or datetime.now(timezone.utc).isoformat()
    since = (datetime.fromisoformat(now) - timedelta(days=WINDOW_DAYS)).isoformat()
    # 先把候选都判断完（全是读），写放在最后一口气做完：写锁从第一条写语句拿到 commit，原来开头先 DELETE，
    # 后面每个候选一次查询都拿着写锁，别的线程要写就得等（2026-12-01）
    writes = []
    for row in candidates(db, since):
        old = db.execute("select status from replies where source=? and id=?",
                         (row["source"], row["id"])).fetchone()
        if old and old["status"] in ("replied", "replied_inferred"):
            continue
        reason = rule_reply(db, row)
        writes.append((row["source"], row["id"], "replied" if reason else "pending", reason, now))
    db.execute("delete from replies where exists (select 1 from events e where e.source=replies.source "
               "and e.id=replies.id and e.ts < ?)", (since,))
    db.executemany("insert into replies values (?,?,?,?,?) on conflict(source, id) do update set "
                   "status=excluded.status, reason=excluded.reason, updated_at=excluded.updated_at", writes)
    db.commit()


def mark_inferred(db, source: str, id: str, reason: str) -> None:
    ensure_replies(db)
    db.execute("update replies set status='replied_inferred', reason=?, updated_at=? "
               "where source=? and id=? and status='pending'",
               (reason, datetime.now(timezone.utc).isoformat(), source, id))
    db.commit()


def pending(db, until: str | None = None) -> list[dict]:
    ensure_replies(db)
    q = ("select e.* from replies r join events e on e.source=r.source and e.id=r.id "
         "where r.status='pending'")
    args = []
    if until:
        q += " and e.ts < ?"
        args.append(until)
    return [dict(r) for r in db.execute(q + " order by e.ts", args)]
