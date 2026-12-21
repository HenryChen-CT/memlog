"""给 memlog 以外的程序用的结构化读接口（命令行输出 JSON：memlog events / conversations / read-state / refresh）。

别的程序（如 attention-sorter）只走这里，不直接打开 memlog 的库、不读 state/ 下的文件、不 import 内部模块：
表结构、已读位置的存法、QQ 图片的找法、现查怎么调度，都可以在 memlog 里改，不牵连调用方。
人是谁走 people.lookup（memlog person），ticket 号走 refs.extract_refs（memlog refs）。
"""
import json
from datetime import datetime, timedelta, timezone

from memlog.context import image_paths
from memlog.filters import SESSION_SOURCES
from memlog.people import SOURCE_ALIASES
from memlog.related import is_dm

LIMIT_MAX = 1000


def sources_of(spec: str) -> list[str]:
    """「qq,slack」→ 库里的来源名（qq 读屏换成 qqdb 本地库之后，两个名字都查；session 展开为全部 agent session）。"""
    out = []
    for s in (x.strip().lower() for x in (spec or "").split(",")):
        if s == "session":
            names = SESSION_SOURCES
        else:
            names = (s, *SOURCE_ALIASES.get(s, ())) if s else ()
        for name in names:
            if name not in out:
                out.append(name)
    return out


def _json(text, default):
    try:
        value = json.loads(text or "")
    except (TypeError, ValueError):
        return default
    return value if isinstance(value, type(default)) else default


def event_dict(row) -> dict:
    extra = _json(row["extra"], {})
    is_session = row["source"] in SESSION_SOURCES
    return {"source": row["source"], "id": row["id"], "ts": row["ts"], "first_seen": row["first_seen"],
            "updated_at": row["updated_at"],
            "conv_id": row["conv_id"], "conv_name": row["conv_name"], "conv_kind": row["conv_kind"],
            "dm": is_dm(row["source"], row["conv_kind"]), "thread_id": row["thread_id"],
            "actor_id": row["actor_id"], "actor_name": row["actor_name"], "is_me": bool(row["is_me"]),
            "is_bot": bool(extra.get("is_bot")), "person_id": row["person_id"], "person": row["person"],
            "team": extra.get("team"), "team_id": extra.get("team_id") if row["source"] == "slack" else None,
            "cwd": extra.get("cwd") if is_session else None,
            "branch": extra.get("branch") if is_session else None,
            "text": row["text"], "refs": _json(row["refs"], []),
            "attachments": _json(row["attachments"], []), "images": image_paths(row)}


def topic(db, key: str, after: str | None = None, limit: int = 500) -> list[dict]:
    """一张票的全部相关事件（按 ts 从早到晚），每条按 event_dict 格式再多 how（direct / thread）。
    票号不认识（格式不对或前缀不在已知项目里）返回 []。"""
    from memlog.topics import ticket_key, topic_rows
    norm = ticket_key(key)
    if not norm:
        return []
    rows = topic_rows(db, norm)
    if after:
        rows = [r for r in rows if r["ts"] > after]
    cap = max(1, min(limit, LIMIT_MAX))
    rows = rows[:cap]
    person_ids = {r["person_id"] for r in rows if r.get("person_id")}
    names = {}
    if person_ids:
        q = f"select person_id, name from persons where person_id in ({','.join('?' * len(person_ids))})"
        names = {r["person_id"]: r["name"] for r in db.execute(q, list(person_ids))}
    return [{**event_dict({**r, "person": names.get(r.get("person_id"))}), "how": r["how"]} for r in rows]


def _jira_error_kind(exc: BaseException) -> str:
    """把 JiraClient 抛出的异常归类成约定的 error 字段值。"""
    import socket
    import urllib.error
    seen = set()
    cur: BaseException | None = exc
    while cur is not None and id(cur) not in seen:
        seen.add(id(cur))
        if isinstance(cur, urllib.error.HTTPError):
            if cur.code == 404:
                return "not_found"
            if cur.code in (401, 403):
                return "auth"
            return "other"
        if isinstance(cur, (TimeoutError, socket.timeout)):
            return "timeout"
        if isinstance(cur, urllib.error.URLError) and isinstance(cur.reason, (TimeoutError, socket.timeout)):
            return "timeout"
        cur = cur.__cause__ or cur.__context__
    msg = str(exc)
    if "凭据不可用" in msg:
        return "auth"
    return "other"


def _my_jira_account(db, client) -> tuple[str | None, str | None]:
    """(my_account_id, my_email)：先从库里已有 is_me=1 的 jira 事件取，取不到再调 /rest/api/3/myself。"""
    my_id = None
    if db is not None:
        row = db.execute(
            "select actor_id from events where source='jira' and is_me=1 and actor_id is not null "
            "order by ts desc limit 1").fetchone()
        if row:
            my_id = row["actor_id"]
    if my_id is None:
        try:
            my_id = (client.get("/rest/api/3/myself") or {}).get("accountId")
        except Exception:
            my_id = None
    return my_id, getattr(client, "email", None)


def tickets(db, keys: list[str], client=None) -> list[dict]:
    """查一张或多张 Jira 票的当前字段（与输入同序）；单张失败只返回该张的 error，不影响其他。"""
    from memlog.jira_client import JiraClient, JiraError
    if not keys:
        return []
    if client is None:
        try:
            client = JiraClient()
        except Exception as e:
            kind = _jira_error_kind(e)
            return [{"key": k.strip().upper(), "error": kind} for k in keys]
    my_id, my_email = _my_jira_account(db, client)
    out = []
    for raw in keys:
        key = raw.strip().upper()
        try:
            data = client.issue(key)
        except (JiraError, Exception) as e:
            out.append({"key": key, "error": _jira_error_kind(e)})
            continue
        assignee = data.get("assignee")
        assignee_id = data.get("assignee_id")
        assignee_email = data.get("assignee_email")
        if not assignee and not assignee_id:
            mine = False
        elif my_id and assignee_id:
            mine = assignee_id == my_id
        elif my_email and assignee_email:
            mine = assignee_email.lower() == my_email.lower()
        else:
            mine = None
        out.append({
            "key": data.get("key") or key,
            "title": data.get("title"),
            "status": data.get("status"),
            "assignee": assignee,
            "reporter": data.get("reporter"),
            "updated": data.get("updated"),
            "due": data.get("due"),
            "sprint_end": data.get("sprint_end"),
            "parent": data.get("parent"),
            "links": data.get("links") if isinstance(data.get("links"), list) else [],
            "mine": mine,
            "url": data.get("url"),
        })
    return out


def prs(keys: list[str], client=None, no_cache: bool = False) -> list[dict]:
    """按票号查一张或多张票名下的 GitHub PR 状态（与输入同序）；单票出错只返回 {"key", "error"}，不影响其他票。"""
    from memlog.pr_client import GitHubPRClient
    if not keys:
        return []
    if client is None:
        client = GitHubPRClient()
    return client.query_tickets(keys, use_cache=not no_cache)


def _parse_updated_after(value: str) -> str:
    text = value.strip() if isinstance(value, str) else ""
    if not text:
        raise ValueError("updated_after 不能为空，应为有效 ISO 时间")
    try:
        parsed = datetime.fromisoformat(text)
    except ValueError as e:
        raise ValueError(f"updated_after 应为有效 ISO 时间：{value!r}") from e
    return parsed.astimezone(timezone.utc).isoformat()


def _split_cursor_key(key: str) -> tuple[str, str]:
    if not isinstance(key, str) or not key.strip():
        raise ValueError(f"updated_after_key 不能为空，应为 '<source>:<id>' 格式：{key!r}")
    src, sep, eid = key.partition(":")
    if not sep or not src.strip() or not eid.strip():
        raise ValueError(f"updated_after_key 应为 '<source>:<id>' 格式：{key!r}")
    return src, eid


def events(db, source: str, seen_after: str | None = None, updated_after: str | None = None,
           updated_after_key: str | None = None,
           after: str | None = None, before: str | None = None,
           conversation: str | None = None, dm: bool = False, mine: bool | None = None, limit: int = 200,
           newest_first: bool = False, event_id: str | None = None) -> list[dict]:
    """按条件取事件。

    - seen_after：按首次入库时间（first_seen > seen_after），补采的旧消息也取得到；
    - updated_after：按最近写入/更新时间（updated_at > updated_after），晚到 OCR 回写或消息编辑也取得到；
      必须为有效非空 ISO 时间，且不能与 newest_first 同时使用；
    - updated_after_key：可选，格式 ``<source>:<id>``，必须与 updated_after 同用且不可为空；启用完整三元组游标
      ``(updated_at, source, id) > (updated_after, source, id)``，同时间戳超过 limit（如 1000 条）时也能不漏不重续页；
    - after / before：按消息时间（ts）。
    - mine：True 只要我发的，False 只要别人的。
    - 排序：默认按 ts 正序（newest_first 倒序）；带 updated_after 时按 (updated_at, source, id) 正序；
      否则带 seen_after 且非 newest_first 时按 (first_seen, ts, source, id) 正序。
    - event_id 给出时只按 (source, id) 精确取 0 或 1 条。

    调用端安全续读与去重约定：
    - 每条事件包含 updated_at（与 first_seen 同为 UTC ISO）。
    - 续页时记录本页最后一条的 ``updated_at`` 和 ``f"{ev['source']}:{ev['id']}"``，下一页传
      ``--updated-after <updated_at> --updated-after-key <source>:<id>``，直到返回条数小于 limit。
    - 收到同一消息的后续更新（如晚到 OCR、消息编辑）时，``(source, id)``、``ts``、``first_seen`` 不变，
      调用端按 ``(source, id)`` 幂等覆盖即可。
    """
    u_bound: str | None = None
    cursor_pair: tuple[str, str] | None = None
    if updated_after is not None:
        if newest_first:
            raise ValueError("updated_after 不能与 newest_first 同时使用")
        u_bound = _parse_updated_after(updated_after)
    if updated_after_key is not None:
        if updated_after is None:
            raise ValueError("updated_after_key 必须与 updated_after 同时使用")
        cursor_pair = _split_cursor_key(updated_after_key)
    names = sources_of(source)
    if not names:
        return []
    where, args = [f"e.source in ({','.join('?' * len(names))})"], list(names)
    if event_id is not None:
        where.append("e.id = ?")
        args.append(event_id)
        row = db.execute(f"select e.*, p.name person from events e left join persons p on p.person_id = e.person_id "
                         f"where {' and '.join(where)} limit 1", args).fetchone()
        return [event_dict(row)] if row else []
    if u_bound is not None:
        if cursor_pair is not None:
            c_src, c_id = cursor_pair
            where.append("(e.updated_at, e.source, e.id) > (?, ?, ?)")
            args += [u_bound, c_src, c_id]
        else:
            where.append("e.updated_at > ?")
            args.append(u_bound)
    for clause, value in (("e.first_seen > ?", seen_after),
                          ("e.ts > ?", after),
                          ("e.ts < ?", before)):
        if value:
            where.append(clause)
            args.append(value)
    if conversation:
        where.append("(e.conv_id = ? or e.conv_name = ?)")
        args += [conversation, conversation]
    if mine is not None:
        where.append("e.is_me = ?")
        args.append(1 if mine else 0)
    if u_bound is not None:
        order = "e.updated_at, e.source, e.id"
    elif seen_after and not newest_first:
        order = "e.first_seen, e.ts, e.source, e.id"
    else:
        order = f"e.ts {'desc' if newest_first else ''}"
    rows = db.execute(f"select e.*, p.name person from events e left join persons p on p.person_id = e.person_id "
                      f"where {' and '.join(where)} order by {order}", args)
    out = []
    for row in rows:
        if dm and not is_dm(row["source"], row["conv_kind"]):
            continue
        out.append(event_dict(row))
        if len(out) >= max(1, min(limit, LIMIT_MAX)):
            break
    return out


def conversations(db, source: str, dm: bool = False, days: int = 30, now: datetime | None = None) -> list[dict]:
    """有记录的会话：最近一条、对方最近一条、最近 days 天的条数、对方说过几条；私聊带上对方是谁（确认过的人）。
    最近有对方消息的排前面。"""
    names = sources_of(source)
    if not names:
        return []
    since = ((now or datetime.now(timezone.utc)) - timedelta(days=days)).isoformat()
    rows = db.execute(
        f"select source, conv_id, max(conv_name) name, max(conv_kind) kind, max(ts) last, "
        f"max(case when is_me=0 then ts end) last_them, sum(case when ts>? then 1 else 0 end) recent, "
        f"sum(case when is_me=0 then 1 else 0 end) theirs, "
        f"(select p.name from events x join persons p on p.person_id = x.person_id where x.source = e.source "
        f" and x.conv_id = e.conv_id and x.is_me = 0 and x.person_id is not null order by x.ts desc limit 1) person "
        f"from events e where source in ({','.join('?' * len(names))}) group by source, conv_id",
        [since, *names]).fetchall()
    out = [{**dict(r), "dm": is_dm(r["source"], r["kind"])} for r in rows if not dm or is_dm(r["source"], r["kind"])]
    return sorted(out, key=lambda c: c["last_them"] or "", reverse=True)


SEARCH_TEXT_MAX = 400


def search(db, query: str, since: str | None = None, until: str | None = None, source: str | None = None,
           exclude: str = "", limit: int = 20) -> dict:
    """按关键词 + 语义检索（和 MCP 的 search_memory 同一套），结果给程序用。
    conv_id：语义层的 agent session 命中只带 thread_id（就是 session id），这里补上。"""
    from memlog.search import search_memory
    names = sources_of(source) if source else []
    search_source = (
        "session" if source and source.strip().lower() == "session"
        else (names[0] if len(names) == 1 else None)
    )
    result = search_memory(db, query, since=since, until=until, source=search_source,
                           exclude=tuple(x.strip() for x in (exclude or "").split(",") if x.strip()))
    hits = []
    for h in result["hits"]:
        if names and h.get("source") not in names:
            continue
        conv = h.get("conv_id") or (h.get("thread_id") if h.get("source") in SESSION_SOURCES else None)
        hits.append({"source": h.get("source"), "id": h.get("id"), "ts": h.get("ts"), "conv_id": conv,
                     "conv_name": h.get("conv_name"), "actor_name": h.get("actor_name"),
                     "is_me": bool(h.get("is_me")) if h.get("is_me") is not None else h.get("actor_name") == "我",
                     "text": (h.get("text") or "")[:SEARCH_TEXT_MAX], "match": h.get("match"),
                     "similarity": h.get("similarity")})
        if len(hits) >= limit:
            break
    return {"hits": hits, "notes": result.get("notes") or []}


def read_state(db, source: str) -> dict:
    """这个来源每个会话读到哪了（客户端自己记的已读位置），以及 Dock 角标给的下限（这个时刻之前的都算读过；
    角标信息不可信时为空）。as_of：已读位置截至什么时候。读不到返回 conversations 为空。"""
    from memlog import badge, unread
    name = unread.ALIASES.get(source, source)
    state = unread.load_state(name) or {}
    convs = state.get("conversations") or {}
    return {"source": name, "as_of": unread.as_of(db, name, state) if state else "",
            "conversations": {k: v.get("last_read") for k, v in convs.items() if isinstance(v, dict)},
            "badge_floor": badge.read_floor(badge.load(name))}


def refresh(db, source: str, force: bool = False, timeout: float = 25) -> dict:
    """请核心马上采一轮这个来源（快速轮：只同步有新消息的会话和已读位置）并等它跑完。
    不带 force：已读位置一分钟内更新过就不重查（和 get_unread 一样）。返回 {ok, status, stored}。"""
    import time
    from memlog import pause, settings, unread
    from memlog import refresh as req
    name = unread.ALIASES.get(source, source)
    if not force:
        notes, took = unread.refresh_stale(db, [name], timeout=timeout)
        if name in notes:
            return {"ok": False, "status": notes[name], "stored": None}
        return {"ok": True, "status": f"现查，{took[name]} 秒" if name in took else "一分钟内查过，没有重查",
                "stored": None}
    if pause.current():
        return {"ok": False, "status": "采集已暂停", "stored": None}
    if name in settings.load()["disabled_sources"]:
        return {"ok": False, "status": "这个来源已停用", "stored": None}
    if req.core_state(name)[0] == "down":
        return {"ok": False, "status": "核心没在运行", "stored": None}
    start = time.time()
    done = req.wait({name: req.request(name, quick=True)}, timeout=timeout)[name]
    if done is None:
        return {"ok": False, "status": f"{timeout:.0f} 秒内没查完（上一轮可能还在跑）", "stored": None}
    if done.get("outcome") not in ("ok", "partial"):
        return {"ok": False, "status": f"现查失败（{done.get('outcome')}）", "stored": None}
    return {"ok": True, "status": f"现查，{max(0.0, done.get('finished_at', start) - start):.1f} 秒",
            "stored": done.get("stored", 0)}
