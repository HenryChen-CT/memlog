"""未读消息：客户端自己记的已读位置之后、别人发的消息。

插件每轮把各会话的已读位置交上来（`meta` 消息，key=read，核心写到 state/meta/<来源>/read.json）：

    {"at": 采集时间, "conversations": {会话 id: {"last_read": ISO 时间, "has_unread": bool, "mentions": int}}}

这里只读这份文件和库，不调模型。已读位置超过一分钟没更新时，先请核心跑一次快速轮（refresh_stale）：
Slack 是一次 users.counts 加有新消息的几个会话，QQ 是同步本地库的日志文件再读一遍，都不跑整轮采集。
和「待我回复」（replies.py）不同：那边看我回没回，这边看我读没读。

thread 里的回复没有已读位置（Slack 另记，接口不给）：晚于会话已读位置、且之后我没在那个 thread 里说过话的，
按未读列出，可能已经看过。
"""
import json
import time
from datetime import datetime, timedelta, timezone

from memlog import badge, paths
from memlog.context import SOURCE_LABELS, _order, local_time, reply_summary
from memlog.conversations import KIND_LABELS
from memlog.related import is_dm

SOURCES = ("slack", "qqdb")  # 交了已读位置的来源
ALIASES = {"qq": "qqdb"}
# 写在该来源的标题下面，读结果的 agent 要知道这份已读位置有多可靠
NOTES = {"qqdb": "QQ 的已读位置取自本地库里推断出来的字段，只记在这台电脑上读到哪；只看白名单里最近 7 天有消息的会话。"}
PER_CONV = 10                # 每个会话最多列最近几条
LINE = 300                   # 每条最多多少字
STALE = timedelta(minutes=30)
REFRESH_AFTER = 60           # 已读位置比这更旧（秒），get_unread 先现查一次；更新的直接用（连着问两次不重复等）
REFRESH_WAIT = 10            # 现查最多等多少秒，没查完就先给上一次的状态
MENTIONS_SHOWN = 8


def load_state(source: str) -> dict | None:
    try:
        data = json.loads(paths.meta_file(source, "read").read_text())
    except (OSError, ValueError):
        return None
    if not isinstance(data, dict) or not isinstance(data.get("conversations"), dict):
        return None
    return data


def as_of(db, source: str, state: dict) -> str:
    """已读位置截至什么时候：插件交上来的时间、这个来源最近一次采集成功 / 心跳的时间，取最晚的。
    QQ 的本地库没变化时插件整轮跳过、不重新交（只发心跳），但那一轮本身就说明已读位置没变。"""
    at = state.get("at") if isinstance(state.get("at"), str) else ""
    row = db.execute("select last_ok, last_heartbeat from health where plugin=?", (source,)).fetchone()
    times = []
    for value in (at, *((row["last_ok"], row["last_heartbeat"]) if row else ())):
        try:
            times.append(datetime.fromisoformat(value))
        except (TypeError, ValueError):
            pass
    return max(times).isoformat() if times else ""


def _is_reply(row) -> bool:
    """thread 里的回复（thread 的第一条消息 id 和 thread_id 相同，不算）。"""
    return bool(row["thread_id"]) and row["thread_id"] != row["id"]


def unread_rows(db, source: str, conv_id: str, last_read: str) -> list[dict]:
    """已读位置之后别人发的消息，按时间正序。我自己之后说过话的地方算看过：
    会话里直接发的消息盖住它之前的非 thread 消息，thread 里的回复盖住同一 thread 里它之前的回复。"""
    rows = [dict(r) for r in db.execute(
        f"select * from events where source=? and conv_id=? and ts>? order by {_order()}",
        (source, conv_id, last_read))]
    spoke_top, spoke_thread = "", {}
    for r in rows:
        if not r["is_me"]:
            continue
        if _is_reply(r):
            spoke_thread[r["thread_id"]] = max(r["ts"], spoke_thread.get(r["thread_id"], ""))
        else:
            spoke_top = max(spoke_top, r["ts"])
    return [r for r in rows if not r["is_me"]
            and r["ts"] > (spoke_thread.get(r["thread_id"], "") if _is_reply(r) else spoke_top)]


def _line(row) -> str:
    text = " ".join((row["text"] or "").split()) or "（空）"
    quote = reply_summary(row)
    if quote:
        text = f"〔引用：{quote}〕{text}"
    where = "（thread）" if _is_reply(row) else ""
    return (f"  {local_time(row['ts'])} {row['actor_name'] or '未知'}{where}：{text[:LINE]}"
            f"  [id={row['source']}:{row['id']}]")


def _age(db, source: str, now: datetime) -> float | None:
    """已读位置有多旧（秒）；还没有就返回 None。"""
    state = load_state(source)
    at = as_of(db, source, state) if state else ""
    return (now - datetime.fromisoformat(at)).total_seconds() if at else None


def refresh_stale(db, sources, now: datetime | None = None, max_age: float = REFRESH_AFTER,
                  timeout: float = REFRESH_WAIT) -> tuple[dict[str, str], dict[str, float]]:
    """已读位置比 max_age 旧的来源，请核心各跑一次快速轮（只采有新消息的会话和已读位置，见
    plugin.run_poll 的 quick），最多等 timeout 秒。返回 ({没刷新成的来源: 原因}, {刷新了的来源: 用时秒})。

    请求走核心的调度（memlog/refresh.py），不在这个进程里直接跑插件；核心没在运行、来源被停用或
    采集暂停时不请求，直接用上一次的状态。"""
    from memlog import pause, refresh, settings
    now = now or datetime.now(timezone.utc)
    notes, rids = {}, {}
    disabled = set(settings.load()["disabled_sources"])
    paused = pause.current()
    for source in sources:
        age = _age(db, source, now)
        if age is not None and age <= max_age:
            continue
        if paused or source in disabled:
            notes[source] = "采集已暂停，没有现查" if paused else "这个来源已停用，没有现查"
        elif refresh.core_state(source)[0] == "down":
            notes[source] = "核心没在运行，没有现查"
        else:
            rids[source] = refresh.request(source, quick=True)
    if not rids:
        return notes, {}
    asked = time.time()
    done = refresh.wait(rids, timeout=timeout, every=0.1)
    took = {}
    for source, result in done.items():
        if result is None:
            notes[source] = f"{timeout:.0f} 秒内没查完（上一轮可能还在跑），核心会接着查"
        elif result.get("outcome") not in ("ok", "partial"):
            notes[source] = f"现查失败（{result.get('outcome')}）"
        else:
            took[source] = max(0.0, round(result.get("finished_at", asked) - asked, 1))
    return notes, took


# 没有已读位置的来源：结果开头要告诉调用方这些来源不在结果里、为什么
UNCHECKED_LABELS = {"claude-session": "agent session", "cursor-session": "Cursor session",
                    "copilot-session": "Copilot session", "codex-session": "Codex session",
                    "antigravity-session": "Antigravity session", "murmur": "录音（Murmur）"}
UNCHECKED_REASONS = {"claude-session": "会话记录里没有已读状态", "cursor-session": "会话记录里没有已读状态",
                     **dict.fromkeys(("copilot-session", "codex-session", "antigravity-session"),
                                     "会话记录里没有已读状态"),
                     "jira": "memlog 没有采它的已读状态",
                     "murmur": "录音没有已读状态", "wechat": "读屏采集，拿不到已读状态"}


def installed() -> list[str]:
    """装了哪些来源的插件（按插件清单；读不到清单时用已知的几个）。"""
    try:
        from memlog.plugin import discover
        return [m.name for m in discover()]
    except Exception:
        return [*SOURCES, *UNCHECKED_REASONS]


def available() -> tuple[str, ...]:
    """能查未读的来源里，这台机器装了插件的那些。没装 QQ 插件就不该报「QQ 还没有已读位置」。"""
    have = set(installed())
    return tuple(s for s in SOURCES if s in have)


def _other_sources() -> list[str]:
    """memlog 在采、但查不了未读的来源。"""
    return [n for n in installed() if n not in SOURCES]


def coverage(db, sources, notes: dict, took: dict, refreshed: bool, now: datetime) -> dict:
    """这次结果覆盖了哪些来源、各自是怎么查的；哪些来源没有检查、为什么。

    {"checked": [{source, label, status}], "unchecked": [{source, label, reason}]}"""
    from memlog import settings
    checked = []
    for s in sources:
        state = load_state(s)
        at = as_of(db, s, state) if state else ""
        used = f"用的是 {local_time(at)} 的状态"
        if state is None:
            status = "还没有已读位置" + (f"，{notes[s]}" if s in notes else "")
        elif s in took:
            status = f"现查，{took[s]:.1f} 秒"
        elif s in notes:
            status = f"{notes[s]}，{used}"
        elif refreshed:
            age = max(0, int((now - datetime.fromisoformat(at)).total_seconds())) if at else 0
            status = f"{age} 秒前查过，没有重查"
        else:
            status = f"没有现查，{used}"
        checked.append({"source": s, "label": SOURCE_LABELS.get(s, s), "status": status})
    disabled = set(settings.load()["disabled_sources"])
    unchecked = [{"source": s, "label": SOURCE_LABELS.get(s, s), "reason": "这次没有要求查"}
                 for s in available() if s not in sources]
    for s in _other_sources():
        reason = "已停用" if s in disabled else UNCHECKED_REASONS.get(s, "memlog 拿不到它的已读状态")
        unchecked.append({"source": s, "label": UNCHECKED_LABELS.get(s, SOURCE_LABELS.get(s, s)), "reason": reason})
    return {"checked": checked, "unchecked": unchecked}


def coverage_lines(cov: dict) -> list[str]:
    lines = ["本次检查的来源：" + "、".join(f"{c['label']}（{c['status']}）" for c in cov["checked"])]
    if cov["unchecked"]:
        lines.append("没有检查的来源：" + "、".join(f"{u['label']}（{u['reason']}）" for u in cov["unchecked"])
                     + "。这些来源里有没有新消息不在下面的结果里。")
    return lines


def _gather(db, source: str, state: dict, floor: str | None = None):
    """(会话表, [(会话 id, 未读消息)]（私聊在前、新的在前）, [(会话 id, 状态)]（有未读但库里没有消息）,
    [免打扰、有新消息的会话 id])。

    floor：客户端角标上次清空的时刻（badge.read_floor），这之前的消息都算读过——本地库的已读位置只记
    这台电脑上读的，手机上读的靠它补。免打扰的会话角标不管，也不列正文，只报有哪些。"""
    convs = {r["conv_id"]: r for r in db.execute(
        "select conv_id, name, kind from conversations where source=?", (source,))}
    groups, elsewhere, muted = [], [], []
    for conv_id, st in state["conversations"].items():
        if not isinstance(st, dict) or not isinstance(st.get("last_read"), str):
            continue
        if st.get("muted"):
            if unread_rows(db, source, conv_id, st["last_read"]):
                muted.append(conv_id)
            continue
        if floor and floor > st["last_read"]:
            # 角标清空得比本地库的已读位置晚：以角标为准，插件报的 has_unread 也跟着作废
            st = {**st, "last_read": floor, "has_unread": None}
        rows = unread_rows(db, source, conv_id, st["last_read"])
        if st.get("has_unread") is False:
            # 客户端明说这个会话没有未读：已读位置之后的非 thread 消息不算（实测有 App 私聊的已读位置
            # 停在最后一条消息之前、Slack 却不标未读）；thread 里的回复不归这个标记管，照列
            rows = [r for r in rows if _is_reply(r)]
        if rows:
            groups.append((conv_id, rows))
        elif st.get("has_unread"):
            elsewhere.append((conv_id, st))
    groups.sort(key=lambda g: g[1][-1]["ts"], reverse=True)
    groups.sort(key=lambda g: not is_dm(source, convs[g[0]]["kind"] if g[0] in convs else None))   # 私聊排前面
    return convs, groups, elsewhere, muted


def _client_lines(source: str, state: dict | None, listed: int, muted_names: list[str]) -> list[str]:
    """来源有 Dock 角标可看时（QQ），说明角标怎么说、这次有没有用它修正。"""
    if source not in badge.BUNDLES:
        return []
    label = SOURCE_LABELS.get(source, source)
    lines = []
    at = local_time(state["at"]) if state and state.get("at") else ""
    if not state or state.get("label") is None:
        lines.append(f"读不到 {label} 的 Dock 角标（{label} 没在运行？），只能按本地库的已读位置：手机上读过的也会列出来。")
    elif not state.get("seen_number"):
        lines.append(f"{label} 的 Dock 角标现在是空的，但还没见过它出现数字（可能在 {label} 里关了角标），"
                     f"暂时不用它修正：手机上读过的也会列出来。")
    elif state["label"] == "":
        lines.append(f"{label} 的 Dock 角标是空的（{at}）：开着提醒的会话都读完了。")
    else:
        clear = local_time(state["clear_at"]) if state.get("clear_at") else "还没清空过"
        tail = "" if listed else "白名单里的会话没有对应的新消息，未读可能在没勾选的会话里。"
        lines.append(f"{label} 的 Dock 角标是 {state['label']}（{at}）。只列上次角标清空（{clear}）之后到的消息；"
                     f"角标只是总数，列出来的可能有一部分已在手机上读过。{tail}")
    if muted_names:
        lines.append(f"另有 {len(muted_names)} 个免打扰的群有新消息，没有列出（{label} 的角标也不算它们）："
                     f"{'、'.join(muted_names[:MENTIONS_SHOWN])}。")
    return lines


def _section(db, source: str, per_conv: int, now: datetime, note: str | None = None,
             client: dict | None = None) -> list[str]:
    label = SOURCE_LABELS.get(source, source)
    state = load_state(source)
    if state is None:
        return [f"## {label}", "还没有已读位置（这个来源采集过一轮之后才有）。" + (f"{note}。" if note else "")]
    convs, groups, elsewhere, muted = _gather(db, source, state, badge.read_floor(client))

    def kind_of(conv_id):
        return convs[conv_id]["kind"] if conv_id in convs else None

    def name_of(conv_id, rows=None):
        return convs[conv_id]["name"] if conv_id in convs else (rows[-1]["conv_name"] if rows else conv_id)

    at = as_of(db, source, state)
    stale = bool(at) and now - datetime.fromisoformat(at) > STALE
    asof = f"已读位置截至 {local_time(at)}" + ("，已超过 30 分钟，先 refresh_sources" if stale else "")
    total = sum(len(rows) for _, rows in groups)
    lines = [f"## {label}（{len(groups)} 个会话 {total} 条，{asof}）"]
    if note:
        lines.append(f"{note}，下面是上一次采到的状态。")
    if source in NOTES:
        lines.append(NOTES[source])
    lines += _client_lines(source, client, total, [name_of(c) for c in muted])
    kinds = KIND_LABELS.get(source, KIND_LABELS["default"])
    for conv_id, rows in groups:
        kind = kinds.get(kind_of(conv_id), kind_of(conv_id) or "会话")
        count = f"共 {len(rows)} 条，列最近 {per_conv} 条" if len(rows) > per_conv else f"{len(rows)} 条"
        lines.append(f"- {name_of(conv_id, rows)}（{kind}，{count}）")
        lines += [_line(r) for r in rows[-per_conv:]]
    if not groups:
        lines.append("（没有）")
    if elsewhere:
        mentioned = [(name_of(c), st["mentions"]) for c, st in elsewhere if st.get("mentions")]
        tail = ""
        if mentioned:
            shown = "、".join(f"{n}（{m}）" for n, m in mentioned[:MENTIONS_SHOWN])
            more = f" 等 {len(mentioned)} 个" if len(mentioned) > MENTIONS_SHOWN else ""
            tail = f"；其中 @我 的：{shown}{more}"
        lines.append(f"另有 {len(elsewhere)} 个会话在 {label} 里有未读、库里没有对应消息"
                     f"（没勾选、只采与我相关，或还没采到）{tail}。")
    return lines


def _client_state(source: str, live: bool) -> dict | None:
    """这个来源的 Dock 角标状态：现查模式下当场读一次（约 20 毫秒），否则用整理周期上次记下的。"""
    if source not in badge.BUNDLES:
        return None
    return badge.sample(source) if live else badge.load(source)


def as_data(db, per_conv: int = 3, refresh: bool = False, now: datetime | None = None) -> dict:
    """和 build 同一份结果，给菜单栏面板用的结构化版本（memlog unread --json）。"""
    have = available()
    notes, took = refresh_stale(db, have, now) if refresh else ({}, {})
    now = now or datetime.now(timezone.utc)
    out = []
    for source in have:
        state = load_state(source)
        item = {"source": source, "label": SOURCE_LABELS.get(source, source), "note": notes.get(source),
                "caveat": NOTES.get(source), "took": took.get(source), "as_of": None, "total": 0,
                "conversations": [], "elsewhere": 0, "mentions": []}
        if state is not None:
            client = _client_state(source, refresh)
            convs, groups, elsewhere, muted = _gather(db, source, state, badge.read_floor(client))
            kinds = KIND_LABELS.get(source, KIND_LABELS["default"])
            item["as_of"] = as_of(db, source, state) or None
            item["total"] = sum(len(rows) for _, rows in groups)
            extra = _client_lines(source, client, item["total"], [convs[c]["name"] if c in convs else c for c in muted])
            item["caveat"] = "\n".join([x for x in (NOTES.get(source),) if x] + extra) or None
            for conv_id, rows in groups:
                kind = convs[conv_id]["kind"] if conv_id in convs else None
                item["conversations"].append({
                    "name": convs[conv_id]["name"] if conv_id in convs else rows[-1]["conv_name"],
                    "kind": kinds.get(kind, kind or "会话"), "count": len(rows),
                    "messages": [{"ts": r["ts"], "actor": r["actor_name"] or "未知", "thread": _is_reply(r),
                                  "text": " ".join((r["text"] or "").split())[:LINE]} for r in rows[-per_conv:]]})
            item["elsewhere"] = len(elsewhere)
            item["mentions"] = [{"name": convs[c]["name"] if c in convs else c, "count": st["mentions"]}
                                for c, st in elsewhere if st.get("mentions")][:MENTIONS_SHOWN]
        out.append(item)
    return {"at": now.isoformat(), "sources": out, **coverage(db, have, notes, took, refresh, now)}


def build(db, source: str | None = None, per_conv: int = PER_CONV, now: datetime | None = None,
          refresh: bool = False) -> str:
    """refresh=True：已读位置超过 REFRESH_AFTER 秒的来源先现查一次再列（get_unread / memlog unread 的默认）。"""
    wanted = ALIASES.get((source or "").strip().lower(), (source or "").strip().lower())
    can_check = available()
    sources = [s for s in can_check if not wanted or s == wanted]
    if not sources:
        have = "、".join(SOURCE_LABELS.get(s, s) for s in can_check) or "（没有）"
        return f"「{source}」没有已读位置，现在能查未读的是 {have}。"
    notes, took = refresh_stale(db, sources, now) if refresh else ({}, {})
    now = now or datetime.now(timezone.utc)
    lines = ["未读消息（客户端记的已读位置之后、别人发的；thread 里的回复标了（thread），可能已经看过）：",
             *coverage_lines(coverage(db, sources, notes, took, refresh, now))]
    for s in sources:
        lines += ["", *_section(db, s, max(1, per_conv), now, notes.get(s), _client_state(s, refresh))]
    return "\n".join(lines)
