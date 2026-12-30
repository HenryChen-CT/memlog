"""会话级查询：找会话、列会话、按人读最近聊天，以及搜索结果弱时给 agent 的「候选会话」提示。

起因（2026-11-04）：问「Dana 上次在 QQ 说的那件事」，agent 一直拿「美国」当关键词搜，而原文里是「她」，
搜不到；它也没想到直接读 QQ 里和 Dana 的私聊。关键词检索对概括词无能为力，所以检索结果弱或为空时，
要把「可能相关的会话」直接摆出来，让 agent 去读原文。"""
import re
from datetime import datetime, timedelta, timezone

from memlog.context import SOURCE_LABELS, event_team, format_event, label_for, local_time
from memlog.filters import SESSION_SOURCES, SOURCE_GROUPS, event_where, session_placeholders, utc_bound
from memlog.query import terms

# 同一个 kind 在不同来源含义不同：Slack 的 private 是私有频道，QQ / 微信的 private 才是私聊
KIND_LABELS = {
    "slack": {"dm": "私聊", "group-dm": "多人私聊", "private": "私有频道", "public": "公开频道"},
    "default": {"private": "私聊", "group": "群", "dm": "私聊", "project": "项目", "directory": "目录"},
}
MIN_TERM = 2                 # 会话名匹配只看 ≥2 字的关键词，单个字母 / 汉字会匹配到一大片
CANDIDATES = 4
STATS_BATCH = 500            # SQLite 变量数有上限


def find_conversations(db, conversation: str) -> list:
    """会话名 / id 精确匹配；对不上时按人名找私聊：Slack 私聊叫「dm:名字」，
    其他来源的私聊用确认过的人员对应（link_person）。"""
    number = re.fullmatch(r"(?:murmur\s*[#: ]\s*|#)([1-9]\d*)", conversation.strip(), re.I)
    if number:
        prefix = f"#{int(number.group(1))} "
        return db.execute(
            "select source, conv_id from conversations where source='murmur' and substr(name, 1, ?) = ? "
            "union select source, conv_id from events where source='murmur' and substr(conv_name, 1, ?) = ?",
            (len(prefix), prefix, len(prefix), prefix)).fetchall()
    convs = db.execute("select source, conv_id from conversations where conv_id = ? or name = ?",
                       (conversation, conversation)).fetchall() or \
        db.execute("select distinct source, conv_id from events where conv_id = ? or conv_name = ?",
                   (conversation, conversation)).fetchall()
    if convs:
        return convs
    name = conversation.strip().lower()
    # 只差大小写且只有一个会话对得上时直接用（11-03 agent 写成 atlas<>data，实际是 Atlas<>data）
    same = db.execute("select source, conv_id from conversations where lower(name) = ?", (name,)).fetchall()
    if len(same) == 1:
        return same
    from memlog.people import resolve
    ids = resolve(db, conversation, strict=True)
    rows = db.execute("select source, conv_id from conversations where kind in ('dm', 'private') and lower(name) in (?, ?)",
                      (name, "dm:" + name)).fetchall()
    if ids:   # 和这个人的私聊：Slack 的 dm、其他来源的 private（Slack 的 private 是私有频道，不算）
        rows += db.execute(
            f"""select distinct c.source, c.conv_id from events e
                  join conversations c on c.source = e.source and c.conv_id = e.conv_id
                 where e.person_id in ({','.join('?' * len(ids))}) and e.is_me = 0
                   and ((c.source = 'slack' and c.kind = 'dm') or (c.source != 'slack' and c.kind = 'private'))""",
            ids).fetchall()
    return list({(r[0], r[1]): r for r in rows}.values())


def conversation_hint(db, conversation: str) -> str:
    """找不到时列出名字相近的会话和未确认的人员对应，免得 agent 当成「没有记录」。"""
    like = f"%{conversation.strip().lower()}%"
    rows = db.execute(
        """select c.name, c.source, c.kind, count(e.id) n from conversations c
             left join events e on e.source = c.source and e.conv_id = c.conv_id
            where lower(c.name) like ? group by c.source, c.conv_id order by n desc limit 5""",
        (like,)).fetchall()
    tips = [f"「{r['name']}」（{SOURCE_LABELS.get(r['source'], r['source'])}，{r['n']} 条）" for r in rows]
    from memlog.people import pending
    for c in pending(db):
        if like.strip("%") in (c["target"] or "").lower():
            tips.append(f"「{c['names'][0] if c['names'] else c['actor_id']}」（{SOURCE_LABELS.get(c['source'], c['source'])}，"
                        f"人员对应建议是 {c['target']}，未确认；确认用 link_person）")
    return ("相近的会话：" + "、".join(tips) + "。") if tips else ""


UNCOLLECTED_SKIP = (*SESSION_SOURCES, "jira")   # 单元是项目目录 / Jira 项目，不是「某个群里有人说了话」
UNCOLLECTED_SHOWN = 3


def uncollected(db, names, source: str | None = None) -> list[dict]:
    """名字对得上、但没勾选（pending）或拉黑（denied）的会话：memlog 里没有它们的消息，原处可能有。
    不说出来，agent 只会报「没找到」（2026-12-03 QQ 群 acme portal load testing 没勾选，群里的压测消息查不到）。"""
    group = SOURCE_GROUPS.get(source, (source,)) if source else None
    found: dict = {}
    for name in names:
        name = (name or "").strip().lower()
        if not name:
            continue
        rows = db.execute(
            "select source, conv_id, name, kind, status, last_seen from conversations "
            "where status in ('pending', 'denied') and (lower(name) like ? or lower(conv_id) = ?) "
            "order by last_seen desc", (f"%{name}%", name)).fetchall()
        for r in rows:
            if r["source"] in UNCOLLECTED_SKIP or (group and r["source"] not in group):
                continue
            found.setdefault((r["source"], r["conv_id"]), dict(r))
    return sorted(found.values(), key=lambda c: c["last_seen"] or "", reverse=True)


def uncollected_hint(db, names, source: str | None = None) -> str:
    from memlog import settings
    convs = uncollected(db, names, source)
    if not convs:
        return ""
    parts = []
    for c in convs[:UNCOLLECTED_SHOWN]:
        labels = KIND_LABELS.get(c["source"], KIND_LABELS["default"])
        where = f"「{c['name']}」（{SOURCE_LABELS.get(c['source'], c['source'])}{labels.get(c['kind'], c['kind'])}）"
        if c["status"] == "denied":
            parts.append(f"{where}用户设了不采")
        elif settings.mention_anywhere(c["source"]):
            parts.append(f"{where}没勾选，只采了 @我 的消息")
        else:
            parts.append(f"{where}没勾选，一条都没采")
    more = f"等 {len(convs)} 个会话" if len(convs) > UNCOLLECTED_SHOWN else ""
    return ("不在采集白名单里：" + "；".join(parts) + more
            + "。要找的消息可能就在这里，memlog 读不到；告诉用户这个情况（在菜单栏白名单里勾选后才会采集），"
              "或请用户贴原文，不要说成没有这条消息。")


DAY_SIMILAR = 5
DAY_TOKEN = 4                # 名字里按 - / _ / 空格切开的词，≥4 字才算相近（team、qa 这种会匹配一大片）


def _tokens(name: str) -> set[str]:
    return {t for t in re.split(r"[\s\-_·/]+", name) if len(t) >= DAY_TOKEN}


def day_hint(db, groups: dict, conversation: str, keys) -> str:
    """get_day 指定的会话当天没有消息时：说出它最近一条在什么时候，再列出当天有消息、名字相近或有这个人
    发言的会话。只说「没有记录」的话，agent 会接着猜别的名字（2026-12-08 查 team-chat 和 kai，
    要找的是 Globex 的 chat，当天 36 条）。groups 是 {(source, conv_id, conv_name): [事件]}。"""
    q = conversation.strip().lower()
    parts = []
    for source, conv_id in dict.fromkeys(keys):
        last = db.execute("select conv_name, ts, extra from events where source = ? and conv_id = ? "
                          "order by ts desc limit 1", (source, conv_id)).fetchone()
        if last and source not in SESSION_SOURCES:
            parts.append(f"「{last['conv_name']}」（{label_for(source, event_team(last))}）当天没有消息，"
                         f"最近一条在 {local_time(last['ts'])}。")
    q_tokens = _tokens(q)
    found = []
    for (source, conv_id, name), rows in groups.items():
        if source in SESSION_SOURCES or (source, conv_id) in keys:
            continue
        lname = name.lower().removeprefix("dm:")
        by_name = len(lname) >= MIN_TERM and (q in lname or lname in q)
        near = by_name or bool(q_tokens & _tokens(lname))
        speakers = len(q) >= MIN_TERM and sorted({r["actor_name"] for r in rows
                                                  if q in (r["actor_name"] or "").lower()})
        if not (near or speakers):
            continue
        labels = KIND_LABELS.get(source, KIND_LABELS["default"])
        what = f"{labels.get(rows[0]['conv_kind'], rows[0]['conv_kind'])}，{len(rows)} 条"
        if speakers:
            what += f"，有 {'、'.join(speakers)} 的发言"
        found.append((not by_name, not speakers, -len(rows),
                      f"「{name}」（{label_for(source, event_team(rows[0]))} {what}）"))
    if found:
        found.sort()
        parts.append("当天有消息的相近会话：" + "；".join(f[-1] for f in found[:DAY_SIMILAR])
                     + "。用 get_day(date, conversation=会话名) 读。")
    return "".join(parts)


def _conv_stats(db, keys) -> list[dict]:
    """[(source, conv_id)] → 名字、类型、条数、最近一条时间，最近有消息的排前面。
    按来源成批 group by：逐个会话查一次，几百个会话要近 1 秒。"""
    keys = list(dict.fromkeys((k[0], k[1]) for k in keys))
    by_source: dict = {}
    for source, conv_id in keys:
        by_source.setdefault(source, []).append(conv_id)
    found = {}
    for source, ids in by_source.items():
        for i in range(0, len(ids), STATS_BATCH):
            chunk = ids[i:i + STATS_BATCH]
            marks = ",".join("?" * len(chunk))
            for r in db.execute(
                    f"""select c.conv_id, c.name, c.kind, count(*) n, max(e.ts) last
                          from conversations c join events e on e.source = c.source and e.conv_id = c.conv_id
                         where c.source = ? and c.conv_id in ({marks}) group by c.conv_id""", (source, *chunk)):
                found[(source, r["conv_id"])] = {"source": source, "conv_id": r["conv_id"], "name": r["name"],
                                                 "kind": r["kind"], "n": r["n"], "last": r["last"], "team": None}
            if source != "slack":
                continue
            # team 单独查：要读 extra（回表），并进上面的聚合会拖慢所有会话。取 max 而不是最新一条：
            # 跨 workspace 的共享频道里有不止一个 team
            for r in db.execute(f"select conv_id, max(json_extract(extra, '$.team')) team from events "
                                f"where source = 'slack' and conv_id in ({marks}) group by conv_id", chunk):
                if (source, r["conv_id"]) in found:
                    found[(source, r["conv_id"])]["team"] = r["team"]
    out = [found[k] for k in keys if k in found]
    out.sort(key=lambda r: r["last"] or "", reverse=True)
    return out


def _line(c: dict) -> str:
    labels = KIND_LABELS.get(c["source"], KIND_LABELS["default"])
    kind = labels.get(c["kind"], c["kind"])
    return f"{label_for(c['source'], c.get('team'))} · {c['name']}（{kind}，{c['n']} 条，最近 {local_time(c['last'])}）"


def candidate_conversations(db, query: str, person: str | None = None, source: str | None = None) -> list[dict]:
    """查询里的词（或 person）正好是某个会话的名字时，这个会话很可能就是要找的原文所在。
    agent session 不算：agent 会话的名字是项目目录，对「找人说过什么」没有帮助。"""
    keys = []
    names = [t for t in terms(query) if len(t) >= MIN_TERM] + ([person] if person else [])
    group = SOURCE_GROUPS.get(source, (source,)) if source else None
    for name in names:
        rows = db.execute(
            f"select source, conv_id from conversations where lower(name) like ? and source not in ({session_placeholders()})",
            (f"%{name.strip().lower()}%", *SESSION_SOURCES)).fetchall()
        keys += [(r["source"], r["conv_id"]) for r in rows if not group or r["source"] in group]
    if person:
        keys += [(c["source"], c["conv_id"]) for c in find_conversations(db, person)
                 if not group or c["source"] in group]
    keys = [k for k in keys if k[0] not in SESSION_SOURCES]
    return _conv_stats(db, keys)[:CANDIDATES]


def candidate_hint(db, query: str, person: str | None = None, source: str | None = None) -> str:
    cands = candidate_conversations(db, query, person, source)
    if not cands:
        return ""
    return ("可能相关的会话：" + "；".join(_line(c) for c in cands)
            + "。关键词对不上时（比如原文用「她」指人），直接用 get_messages(conversation, since) 读这些会话的原文")


def list_conversations(db, source: str | None = None, person: str | None = None,
                       since: str | None = None, limit: int = 30) -> str:
    """列出有记录的会话：名字、类型、条数、最近一条的时间。person 给了就只列这个人出现过 / 私聊的会话。"""
    keys = None
    if person:
        where, args = event_where(person=person)
        keys = [(r[0], r[1]) for r in db.execute(
            f"select distinct source, conv_id from events where {where}", args)]
        keys += [(c["source"], c["conv_id"]) for c in find_conversations(db, person)]
    else:
        group = SOURCE_GROUPS.get(source, (source,)) if source else None
        rows = db.execute("select source, conv_id from conversations").fetchall()
        keys = [(r["source"], r["conv_id"]) for r in rows
                if (group and r["source"] in group) or (not group and r["source"] not in SESSION_SOURCES)]
    if source and person:
        group = SOURCE_GROUPS.get(source, (source,))
        keys = [k for k in keys if k[0] in group]
    elif person:
        keys = [k for k in keys if k[0] not in SESSION_SOURCES]
    stats = _conv_stats(db, keys)
    if since:
        lo = utc_bound(since)
        stats = [c for c in stats if (c["last"] or "") >= lo]
    if not stats:
        return "没有符合条件的会话。"
    shown = stats[:max(1, min(limit, 100))]
    lines = [f"共 {len(stats)} 个会话（最近有消息的在前）；读原文用 get_messages(conversation=会话名, since=日期)："]
    lines += [f"- {_line(c)}" for c in shown]
    if len(stats) > len(shown):
        lines.append(f"（还有 {len(stats) - len(shown)} 个，调大 limit 或加 source / since 缩小范围）")
    if not person:
        lines.append(_uncollected_line(db, source, since))
    return "\n".join(line for line in lines if line)


def _uncollected_line(db, source: str | None, since: str | None) -> str:
    group = SOURCE_GROUPS.get(source, (source,)) if source else None
    lo = utc_bound(since) if since else ""
    rows = [r for r in db.execute("select source, name, last_seen from conversations where status in ('pending', 'denied') "
                                  "order by last_seen desc")
            if r["source"] not in UNCOLLECTED_SKIP and (not group or r["source"] in group)
            and (r["last_seen"] or "") >= lo]
    if not rows:
        return ""
    from memlog import settings
    names = "、".join(f"{r['name']}（{SOURCE_LABELS.get(r['source'], r['source'])}）" for r in rows[:5])
    mentions = sorted({SOURCE_LABELS.get(r["source"], r["source"]) for r in rows if settings.mention_anywhere(r["source"])})
    only = f"（{'、'.join(mentions)} 的只采了 @我 的消息）" if mentions else ""
    return (f"另有 {len(rows)} 个会话不在采集白名单里，memlog 没有它们的消息{only}，最近出现的：{names}；"
            "要找的消息在这些会话里时，告诉用户去菜单栏勾选。")


PERSON_LINES = 100


def person_messages(db, person: str, days: int = 7, since: str | None = None) -> str:
    """和某个人有关的最近聊天：和他的私聊（两边的话都要）+ 他在群 / 频道 / Jira 里说的话，按时间正序。
    「Dana 上次说的 X」「X 最近跟我说了什么」先用它，不要先关键词搜。"""
    lo = utc_bound(since) if since else (datetime.now(timezone.utc) - timedelta(days=max(1, days))).isoformat()
    where, args = event_where(since=lo, person=person)
    rows = {(r["source"], r["id"]): r for r in db.execute(
        f"select rowid, * from events where {where}", args)}
    dms = [c for c in find_conversations(db, person)]
    dm_keys = [(c["source"], c["conv_id"]) for c in dms]
    for source, conv_id in dm_keys:
        if source in SESSION_SOURCES:
            continue
        for r in db.execute("select rowid, * from events where source = ? and conv_id = ? and ts >= ?",
                            (source, conv_id, lo)):
            rows[(r["source"], r["id"])] = r
    if not rows:
        return (f"{person} 在 {local_time(lo)} 之后没有记录。"
                + (conversation_hint(db, person) or "可用 list_conversations 看有哪些会话。"))
    ordered = sorted(rows.values(), key=lambda r: (r["ts"], r["rowid"]))
    total = len(ordered)
    ordered = ordered[-PERSON_LINES:]
    convs = _conv_stats(db, {(r["source"], r["conv_id"]) for r in ordered})
    head = (f"{person} · {local_time(lo)} 之后共 {total} 条"
            + (f"（只显示最近 {PERSON_LINES} 条，往前读用 get_messages）" if total > PERSON_LINES else "")
            + "，涉及会话：" + "；".join(f"{label_for(c['source'], c.get('team'))} · {c['name']}" for c in convs))
    return "\n".join([head, *(format_event(r, images=True) for r in ordered)])
