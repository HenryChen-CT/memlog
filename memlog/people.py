"""跨源人员对应：「人」是实体，各来源的账号挂在人下面（2026-11-05，计划 docs/plans/2026-11-05-persons.md）。

分工：插件负责「这条是谁说的」（稳定的 actor_id、显示名取哪个字段）；核心只认 (source, actor_id)，
负责把各来源的账号对应到同一个人。

- persons：一个人一行；有 Slack 账号的用 Slack 名
- handles：某来源的一个账号属于谁。confirmed 参与按人过滤；suggested 是建议、未确认；rejected 是用户说不是同事
- events.person_id：入库时按 handles 解析，确认 / 改对应时回填这个账号的全部历史
- Slack / Jira 每个账号自动一个人，邮箱相同的合成一个（identities 只存邮箱哈希）
- QQ / 微信 / 录音等：确认后才有人。建议按「名字相近 + 共同提到 ticket」给出，整理周期每小时跑一次

以前按 (来源, 会话, 昵称) 记（people 表）：新群、新录音都要重新确认，同一个 QQ uid 换了群名片要确认两次。
people 表保留不删，首次打开时迁移进 handles。
"""
import json
from datetime import datetime, timedelta, timezone

from memlog.context import SOURCE_LABELS
from memlog.store import now

SCHEMA = """
create table if not exists people(
  source text not null, conv_id text not null, nickname text not null,
  target text not null, status text not null, updated_at text not null,
  primary key (source, conv_id, nickname));
create table if not exists persons(
  person_id integer primary key, name text not null, created_at text not null);
create table if not exists handles(
  source text not null, actor_id text not null, person_id integer, status text not null,
  reason text, name text, updated_at text not null, primary key (source, actor_id));
create index if not exists handles_person on handles(person_id);
"""
AUTO_SOURCES = ("slack", "jira")                  # 每个账号自动一个人
NICK_SOURCES = ("qq", "qqdb", "wechat", "murmur")  # 要确认才有人；murmur 是录音里声纹认出的名字
# Murmur 没认出的说话人：每段录音一个临时编号，不是稳定的人，不建议、不列出
UNLINKABLE_PREFIXES = ("voice:anon:",)
REF_WINDOW_DAYS = 90
MIN_SHARED_TICKETS = 3      # 名字不像时，至少共同提到这么多个 ticket 才建议
MIGRATION_FLAG = "people:persons-v1"
SUGGEST_EVERY = 3600        # 整理周期里多久跑一次建议


def ensure_people(db) -> None:
    db.executescript(SCHEMA)
    if "reason" not in {r[1] for r in db.execute("pragma table_info(people)")}:
        db.execute("alter table people add column reason text")
    if "person_id" not in {r[1] for r in db.execute("pragma table_info(events)")}:
        db.execute("alter table events add column person_id integer")
    db.execute("create index if not exists events_person on events(person_id, ts)")
    # 按人过滤（filters.event_where 的 person_id / actor_name / actor_id 三个条件）：不用回表过滤全部行
    db.execute("create index if not exists events_person_cover on events(source, person_id, actor_name, actor_id, ts)")
    db.commit()
    _migrate(db)
    # 账号的显示名：从旧表迁过来的、或建议时还没记的，用这个账号最近一条消息的名字（按名字找人要用）
    # 只改确实补得上的行：有些账号永远没有名字，空的 update 也要拿写锁，别的进程在写时打开库会卡住
    named = ("from events e where e.source=handles.source and e.actor_id=handles.actor_id "
             "and e.actor_name is not null")
    if db.execute(f"select 1 from handles where name is null and exists (select 1 {named}) limit 1").fetchone():
        db.execute(f"update handles set name=(select e.actor_name {named} order by e.ts desc limit 1) "
                   f"where name is null and exists (select 1 {named})")
        db.commit()


# ---- 基本操作 ----

def _norm(s: str | None) -> str:
    return "".join((s or "").split()).lower()


def _new_person(db, name: str) -> int:
    return db.execute("insert into persons(name, created_at) values (?, ?)", (name, now())).lastrowid


def _set_handle(db, source: str, actor_id: str, person_id: int | None, status: str, reason: str,
                name: str | None = None) -> None:
    db.execute("insert into handles(source, actor_id, person_id, status, reason, name, updated_at) "
               "values (?,?,?,?,?,?,?) on conflict(source, actor_id) do update set person_id=excluded.person_id, "
               "status=excluded.status, reason=excluded.reason, name=coalesce(excluded.name, handles.name), "
               "updated_at=excluded.updated_at",
               (source, actor_id, person_id, status, reason, name, now()))


def _backfill(db, source: str, actor_id: str) -> None:
    """这个账号的全部消息按 handles 重新算 person_id（确认 → 人；建议 / 拒绝 → 空）。"""
    db.execute("update events set person_id=(select person_id from handles h where h.source=events.source "
               "and h.actor_id=events.actor_id and h.status='confirmed') where source=? and actor_id=?",
               (source, actor_id))


def _merge(db, keep: int, drop: int) -> None:
    if keep == drop:
        return
    db.execute("update handles set person_id=? where person_id=?", (keep, drop))
    db.execute("update events set person_id=? where person_id=?", (keep, drop))
    db.execute("delete from persons where person_id=?", (drop,))


def person_name(db, person_id: int | None) -> str | None:
    if person_id is None:
        return None
    row = db.execute("select name from persons where person_id=?", (person_id,)).fetchone()
    return row[0] if row else None


# 同一个应用换过采集方式：旧来源名下找不到时再去新来源找（qq 读屏 → qqdb 本地库）
SOURCE_ALIASES = {"qq": ("qqdb",), "qqdb": ("qq",)}


def lookup(db, source: str, actor_id: str) -> dict:
    """某来源的一个账号是谁（给 memlog 以外的程序用，`memlog person`）：只认已确认的对应。
    返回 {"person_id", "name", "status", "accounts"}；没确认时 person_id 为空，status 是 suggested / rejected / unknown，
    建议中的带上 suggested（建议成谁）。accounts 是这个人所有已确认的账号。"""
    row = None
    for src in (source, *SOURCE_ALIASES.get(source, ())):
        row = db.execute("select h.source, h.person_id, h.status, p.name from handles h "
                         "left join persons p on p.person_id = h.person_id where h.source=? and h.actor_id=?",
                         (src, actor_id)).fetchone()
        if row:
            break
    if not row:
        return {"person_id": None, "name": None, "status": "unknown", "accounts": []}
    if row["status"] != "confirmed":
        out = {"person_id": None, "name": None, "status": row["status"], "accounts": []}
        if row["status"] == "suggested":
            out["suggested"] = row["name"]
        return out
    return person_view(db, row["person_id"])


def lookup_name(db, name: str) -> dict:
    """按名字找人（`memlog person --name`）：账号 id 或名字完全相同才算（「night」不该认成 Kai）。
    对上不止一个人时 status = ambiguous，candidates 列出是谁。"""
    ids = resolve(db, name, strict=True)
    if len(ids) == 1:
        return person_view(db, ids[0])
    if not ids:
        return {"person_id": None, "name": None, "status": "unknown", "accounts": []}
    return {"person_id": None, "name": None, "status": "ambiguous", "accounts": [],
            "candidates": [person_name(db, i) for i in ids]}


def person_view(db, person_id: int) -> dict:
    accounts = []
    for r in db.execute("select source, actor_id, name from handles where person_id=? and status='confirmed' "
                        "order by source, actor_id", (person_id,)):
        last = db.execute("select ts, json_extract(extra, '$.team') from events where source=? and actor_id=? "
                          "order by ts desc limit 1", (r["source"], r["actor_id"])).fetchone()
        acc = {"source": r["source"], "actor_id": r["actor_id"], "name": r["name"], "last": last[0] if last else None}
        if r["source"] == "slack":                   # 连了几个 workspace 时，这个账号在哪个
            acc["team"] = last[1] if last else None
        accounts.append(acc)
    return {"person_id": person_id, "name": person_name(db, person_id), "status": "confirmed", "accounts": accounts}


def person_for_event(db, source: str, actor_id: str | None, actor_name: str | None) -> int | None:
    """入库时调用（store.upsert 持锁、由它提交）：这条消息的发送人对应到哪个人。"""
    if not actor_id:
        return None
    row = db.execute("select person_id, status, name from handles where source=? and actor_id=?",
                     (source, actor_id)).fetchone()
    if row:
        if row["status"] != "confirmed":
            return None
        if actor_name and actor_name != row["name"]:      # 显示名变了：记下最新的，按名字找人时用
            db.execute("update handles set name=? where source=? and actor_id=?", (actor_name, source, actor_id))
            if source == "slack":                         # Slack 名就是这个人的名字
                db.execute("update persons set name=? where person_id=? and name=?",
                           (actor_name, row["person_id"], row["name"]))
        return row["person_id"]
    if source not in AUTO_SOURCES:
        return None
    pid = _new_person(db, actor_name or actor_id)
    _set_handle(db, source, actor_id, pid, "confirmed", "自动", actor_name)
    return _merge_by_email(db, source, actor_id) or pid


def _merge_by_email(db, source: str, actor_id: str) -> int | None:
    """邮箱相同的 Slack / Jira 账号合成一个人，名字用 Slack 的。返回合并后的人。"""
    rows = db.execute("select o.source, o.actor_id, o.name, h.person_id from identities i "
                      "join identities o on o.email_hash = i.email_hash "
                      "join handles h on h.source = o.source and h.actor_id = o.actor_id and h.status='confirmed' "
                      "where i.source=? and i.actor_id=?", (source, actor_id)).fetchall()
    if not rows:
        return None
    slack = [r for r in rows if r["source"] == "slack"]
    keep = (slack or rows)[0]["person_id"]
    for r in rows:
        _merge(db, keep, r["person_id"])
    if slack:
        db.execute("update persons set name=? where person_id=?", (slack[0]["name"], keep))
    return keep


def on_identity(db, source: str, actor_id: str, name: str) -> None:
    """插件上报了邮箱（store.upsert_identity 之后调用）：先保证这个账号有人，再按邮箱合并。"""
    if not db.execute("select 1 from handles where source=? and actor_id=?", (source, actor_id)).fetchone():
        _set_handle(db, source, actor_id, _new_person(db, name), "confirmed", "自动", name)
    _merge_by_email(db, source, actor_id)
    db.commit()


# ---- 名字 → 人 ----

# 按名字找人分几档，取最靠前的一档：账号 id 相同 > 名字相同（忽略大小写、空格）> 等于名字里的一个词 > 包含
_MATCH = """with c(pid, tier) as (
  select person_id, 0 from handles where status='confirmed' and actor_id = ?
  union all select person_id, 1 from persons where replace(lower(name), ' ', '') = ?
  union all select person_id, 1 from handles where status='confirmed' and replace(lower(name), ' ', '') = ?
  union all select person_id, 2 from persons where ' ' || lower(name) || ' ' like ?
  union all select person_id, 2 from handles where status='confirmed' and ' ' || lower(name) || ' ' like ?
  union all select person_id, 3 from persons where replace(lower(name), ' ', '') like ?
  union all select person_id, 3 from handles where status='confirmed' and replace(lower(name), ' ', '') like ?)
select pid from c where tier = (select min(tier) from c)"""


def match_sql(person: str) -> tuple[str, list]:
    """名字 → 人的子查询（给 filters.event_where 拼进 where）。"""
    raw = (person or "").strip()
    n = _norm(raw)
    tok = "% " + " ".join(raw.lower().split()) + " %"
    return _MATCH, [raw, n, n, tok, tok, f"%{n}%", f"%{n}%"]


def resolve(db, person: str, strict: bool = False) -> list[int]:
    """strict：只要账号 id 或名字完全相同（找私聊用：「night」不该打开 Kai 的私聊）。"""
    sql, args = match_sql(person)
    if strict:
        sql = sql.replace("select pid from c where tier = (select min(tier) from c)",
                          "select pid from c where tier <= 1 and tier = (select min(tier) from c)")
    return sorted({r[0] for r in db.execute(sql, args) if r[0] is not None})


# ---- 建议 ----

def _score(nick: str, person: str) -> int:
    """2：昵称等于名或姓；1：整名包含昵称；0：不像。昵称至少 2 个字符。"""
    n = _norm(nick)
    if len(n) < 2:
        return 0
    if n in (_norm(p) for p in person.split()):
        return 2
    return 1 if n in _norm(person) else 0


def _refs(rows) -> set[str]:
    out = set()
    for (refs,) in rows:
        try:
            out.update(json.loads(refs or "[]"))
        except ValueError:
            pass
    return out


def known_people(db) -> dict[int, str]:
    """可以作为建议对象的人：机器人和我自己不算（以前把 QQ 的 Iris 建议成 Slack 的「Standup Bot」）。"""
    bots_or_me = {r[0] for r in db.execute(
        "select distinct person_id from events where person_id is not null and "
        "(is_me=1 or coalesce(json_extract(extra, '$.is_bot'), 0) != 0)")}
    return {r[0]: r[1] for r in db.execute("select person_id, name from persons") if r[0] not in bots_or_me}


def _unlinked_sql(extra: str = "") -> str:
    anon = " ".join(f"and e.actor_id not like '{p}%'" for p in UNLINKABLE_PREFIXES)
    return (f"select e.source, e.actor_id, group_concat(distinct e.actor_name) names, count(*) n, "
            f"count(distinct e.conv_id) convs, max(e.ts) last from events e "
            f"where e.source in ({','.join('?' * len(NICK_SOURCES))}) and e.is_me=0 "
            f"and coalesce(e.actor_id, '') != '' {anon} {extra} group by e.source, e.actor_id")


def _names(row) -> list[str]:
    return [n for n in (row["names"] or "").split(",") if n]


def suggest(db) -> list[dict]:
    """给没对应的账号找 Slack / Jira 上的同一个人：名字相近 + 共同提到的 ticket，同分不建议。

    一次顺序扫描完成 bots_or_me / theirs / 未对应账号名单 / 各自 refs 收集，避免按账号 N+1 全窗扫描
    和几十万次随机回表；写放在最后一口气做完，不在扫描期间持有写锁。"""
    handled = {(r[0], r[1]) for r in db.execute("select source, actor_id from handles")}
    nick_sources = set(NICK_SOURCES)
    since = (datetime.now(timezone.utc) - timedelta(days=REF_WINDOW_DAYS)).isoformat()
    bots_or_me: set[int] = set()
    theirs: dict[int, set[str]] = {}
    mine_map: dict[tuple[str, str], set[str]] = {}
    unlinked_names: dict[tuple[str, str], set[str]] = {}
    for pid, src, aid, aname, is_me, extra, refs, ts in db.execute(
        "select person_id, source, actor_id, actor_name, is_me, extra, refs, ts from events"
    ):
        if pid is not None:
            if is_me == 1:
                bots_or_me.add(pid)
            elif extra and "is_bot" in extra:
                try:
                    if json.loads(extra).get("is_bot"):
                        bots_or_me.add(pid)
                except ValueError:
                    pass
            if ts >= since and refs and refs != "[]":
                theirs.setdefault(pid, set()).update(_refs([(refs,)]))
        if src in nick_sources and is_me == 0 and aid and not any(aid.startswith(p) for p in UNLINKABLE_PREFIXES):
            key = (src, aid)
            if key not in handled:
                name_set = unlinked_names.setdefault(key, set())
                if aname:
                    name_set.add(aname)
                if ts >= since and refs and refs != "[]":
                    mine_map.setdefault(key, set()).update(_refs([(refs,)]))
    people = {r[0]: r[1] for r in db.execute("select person_id, name from persons") if r[0] not in bots_or_me}
    out, writes = [], []
    for (src, aid), name_set in sorted(unlinked_names.items()):
        names = sorted(name_set)
        mine = mine_map.get((src, aid), set())
        scored = sorted(((max((_score(n, name) for n in names), default=0) * 100
                          + len(mine & theirs.get(pid, set())), pid) for pid, name in people.items()),
                        reverse=True)
        if not scored or (len(scored) > 1 and scored[1][0] == scored[0][0]):
            continue
        best, pid = scored[0]
        name_score, common = best // 100, sorted(mine & theirs.get(pid, set()))
        if name_score == 0 and len(common) < MIN_SHARED_TICKETS:
            continue
        reasons = (["名字相近"] if name_score else []) + \
            ([f"共同提到 {'、'.join(common[:3])}{' 等' if len(common) > 3 else ''} {len(common)} 个 ticket"] if common else [])
        reason = "；".join(reasons)
        writes.append((src, aid, pid, "suggested", reason, names[0] if names else None))
        out.append({"source": src, "actor_id": aid, "nickname": names[0] if names else "",
                    "target": people[pid], "reason": reason})
    db.execute(f"delete from handles where status='suggested' and person_id not in "
               f"({','.join('?' * len(people)) or 'null'})", list(people))   # 候选人已不在名单里（如机器人）
    for args in writes:
        _set_handle(db, *args)
    db.commit()
    return out


def maybe_suggest(db) -> None:
    """整理周期调用：距上次超过 SUGGEST_EVERY 才跑。"""
    row = db.execute("select value from cursors where plugin=?", ("people:suggest",)).fetchone()
    if row and datetime.now(timezone.utc).timestamp() - float(json.loads(row[0])) < SUGGEST_EVERY:
        return
    suggest(db)
    db.execute("insert into cursors values (?,?,?) on conflict(plugin) do update set value=excluded.value, "
               "updated_at=excluded.updated_at",
               ("people:suggest", json.dumps(datetime.now(timezone.utc).timestamp()), now()))
    db.commit()


def pending(db, person_ids: list[int] | None = None) -> list[dict]:
    """待确认的建议（按消息条数排）。person_ids 给了就只要建议成这些人的。"""
    rows = db.execute(_unlinked_sql("and exists (select 1 from handles h where h.source=e.source "
                                    "and h.actor_id=e.actor_id and h.status='suggested')"), NICK_SOURCES).fetchall()
    out = []
    for r in rows:
        h = db.execute("select person_id, reason from handles where source=? and actor_id=?",
                       (r["source"], r["actor_id"])).fetchone()
        if person_ids is not None and h["person_id"] not in person_ids:
            continue
        out.append({**dict(r), "names": _names(r), "person_id": h["person_id"],
                    "target": person_name(db, h["person_id"]), "reason": h["reason"]})
    return sorted(out, key=lambda x: -x["n"])


def unlinked(db) -> list[dict]:
    """还没有任何对应（没建议、没确认、没拒绝）的账号，按消息条数排。"""
    rows = db.execute(_unlinked_sql("and not exists (select 1 from handles h where h.source=e.source "
                                    "and h.actor_id=e.actor_id)"), NICK_SOURCES).fetchall()
    return sorted(({**dict(r), "names": _names(r)} for r in rows), key=lambda x: -x["n"])


def pending_count(db) -> int:
    return len(pending(db))


# ---- 确认 ----

def link(db, source: str, actor_id: str, target: str | None, reason: str = "用户确认") -> str | None:
    """确认 / 拒绝一个账号的对应。target 是人名：已有的人按名字（忽略大小写、空格）找，没有就新建。
    target=None 表示「不是任何同事」。返回对应到的人名。"""
    names = [r[0] for r in db.execute("select distinct actor_name from events where source=? and actor_id=? "
                                      "and actor_name is not null order by ts desc", (source, actor_id))]
    name = names[0] if names else None
    if target is None:
        _set_handle(db, source, actor_id, None, "rejected", reason, name)
        _backfill(db, source, actor_id)
        db.commit()
        return None
    pid = next((r[0] for r in db.execute("select person_id from persons where replace(lower(name), ' ', '') = ? "
                                         "order by person_id", (_norm(target),))), None)
    if pid is None:
        ids = resolve(db, target)
        pid = ids[0] if len(ids) == 1 else _new_person(db, target.strip())
    _set_handle(db, source, actor_id, pid, "confirmed", reason, name)
    _backfill(db, source, actor_id)
    db.commit()
    return person_name(db, pid)


def actor_ids(db, source: str, nickname: str, conversation: str | None = None) -> list[str]:
    """某来源里用过这个显示名的账号。"""
    q = "select distinct actor_id from events where source=? and actor_name=? and is_me=0 and coalesce(actor_id,'')!=''"
    args = [source, nickname]
    if conversation:
        q += " and (conv_id=? or conv_name=?)"
        args += [conversation, conversation]
    return [r[0] for r in db.execute(q, args)]


# ---- 给 agent 看的提示 ----

def handle_line(c: dict) -> str:
    names = "、".join(f"「{n}」" for n in c["names"][:3]) or "「?」"
    return (f"{SOURCE_LABELS.get(c['source'], c['source'])} 账号 {names}（{c['convs']} 个会话、{c['n']} 条，"
            f"actor_id={c['actor_id']}）")


def candidates_for(db, person: str) -> list[dict]:
    """问到某个人时，可能也是这个人、但还没确认的账号：建议成这个人的 + 名字像、还没任何对应的。"""
    if not (person or "").strip():
        return []
    ids = resolve(db, person)
    out = [{**c, "why": c["reason"] or "建议"} for c in pending(db, ids)] if ids else []
    targets = {pid: person_name(db, pid) for pid in ids} or {None: person.strip()}
    for c in unlinked(db):
        for pid, name in targets.items():
            if any(_score(n, name) or _norm(n) == _norm(person) for n in c["names"]):
                out.append({**c, "person_id": pid, "target": name, "why": "名字相近"})
                break
    return out


def candidate_hint(db, person: str, limit: int = 5) -> str:
    """放在结果最前面：让 agent 当场用选项问用户，确认后调 link_person，这类问题问一次就不再出现。"""
    cands = candidates_for(db, person)[:limit]
    if not cands:
        return ""
    lines = ["【待确认的人员对应：下面的账号可能也是这个人，还没合并进结果。请用选项问用户是不是同一个人；"
             "是就调 link_person(nickname, person, source, actor_id)，不是就传 person=None，问一次以后不再出现】"]
    for c in cands:
        lines.append(f"- {handle_line(c)} 可能是 {c['target']}（{c['why']}）")
    return "\n".join(lines)


# ---- 迁移 ----

def _migrate(db) -> None:
    """一次性：Slack / Jira 账号建人并按邮箱合并；people 里按会话 + 昵称确认的对应换成账号；回填 events。"""
    if db.execute("select 1 from cursors where plugin=?", (MIGRATION_FLAG,)).fetchone():
        return
    db.execute("begin immediate")
    try:
        if db.execute("select 1 from cursors where plugin=?", (MIGRATION_FLAG,)).fetchone():
            db.rollback()
            return
        # 取每个账号最近一条的显示名（SQLite 的 max() 让同一行的其他列取自最大的那条）
        for r in db.execute(f"select source, actor_id, actor_name, max(ts) from events where source in "
                            f"({','.join('?' * len(AUTO_SOURCES))}) and coalesce(actor_id,'')!='' "
                            f"group by source, actor_id", AUTO_SOURCES).fetchall():
            person_for_event(db, r[0], r[1], r[2])
        for r in db.execute("select source, actor_id from identities").fetchall():
            if db.execute("select 1 from handles where source=? and actor_id=?", (r[0], r[1])).fetchone():
                _merge_by_email(db, r[0], r[1])
        for p in db.execute("select * from people where status in ('confirmed', 'rejected') "
                            "order by updated_at").fetchall():
            for actor_id in actor_ids(db, p["source"], p["nickname"], p["conv_id"]):
                target = p["target"] if p["status"] == "confirmed" else None
                _link_nocommit(db, p["source"], actor_id, target, p["reason"] or "用户确认")
        db.execute("update events set person_id=(select person_id from handles h where h.source=events.source "
                   "and h.actor_id=events.actor_id and h.status='confirmed') where coalesce(actor_id,'')!=''")
        db.execute("insert into cursors values (?,?,?)", (MIGRATION_FLAG, json.dumps(now()), now()))
        db.commit()
    except Exception:
        db.rollback()
        raise


def _link_nocommit(db, source, actor_id, target, reason):
    if target is None:
        _set_handle(db, source, actor_id, None, "rejected", reason)
        return
    pid = next((r[0] for r in db.execute("select person_id from persons where replace(lower(name), ' ', '') = ? "
                                         "order by person_id", (_norm(target),))), None)
    if pid is None:
        pid = _new_person(db, target.strip())
    _set_handle(db, source, actor_id, pid, "confirmed", reason)

