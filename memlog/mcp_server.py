"""memlog MCP 服务（stdio）：search_memory / get_context / get_day / get_ticket。"""
import re
import time
from datetime import datetime, timedelta, timezone

try:
    from mcp.server.fastmcp import FastMCP
except ModuleNotFoundError:                     # mcp 2.x 把 FastMCP 改名为 MCPServer
    from mcp.server.mcpserver import MCPServer as FastMCP

from memlog import paths
from memlog.filters import SESSION_SOURCES, session_placeholders, utc_bound
from memlog.context import SOURCE_LABELS, event_context, format_event, local_time, render_context, source_label
from memlog.conversations import (conversation_hint as _conversation_hint, day_hint as _day_hint,
                                  find_conversations as _find_conversations,
                                  list_conversations as _list_conversations, person_messages as _person_messages,
                                  uncollected_hint as _uncollected_hint)
from memlog.deja import deja_ctx
from memlog.jira_client import JiraClient
from memlog.judgements import label, lookup, mark
from memlog.people import SOURCE_ALIASES
from memlog.search import search_memory as run_search
from memlog.session_results import actions_text, all_actions, conclusion, turns
from memlog.store import Store

KEY_RE = re.compile(r"^[A-Z][A-Z0-9]{1,9}-\d+$")
SESSION_RADIUS = 2   # get_context 取 session 消息时前后各几条
SESSION_LINE = 400   # session 消息每行最多多少字
DAY_PAGE_SIZE = 40   # get_day 按会话分页时每页条数
DAY_PREVIEW = 3      # get_day 概览里每个会话显示最近几条
RANGE_PAGE_SIZE = 100   # get_messages 每页条数
SESSION_TURNS = 12      # session 概览列最近几轮提问 → 结果
PREFIXES = set(SOURCE_LABELS) | set(SESSION_SOURCES) | {"jira", "session"}

INSTRUCTIONS = """memlog 存的是用户工作里的聊天、ticket 和 agent session 索引。
问人和事、聊天记录、决定、ticket 背景、某天发生了什么，用 memlog；历史开发对话也可以用 search_memory 查询。

【先选对入口】
- 「某人上次 / 最近说了什么、问了什么」「某个渠道里那件事」：先 get_person(person) 读和这个人的最近聊天，
  或 get_messages(conversation, since) 读那个会话的原文；不要先用关键词搜。用户的概括词（「美国」「那个问题」）
  在原文里往往是「她」「那个」，关键词搜不到不代表没有。
- 不知道会话叫什么：list_conversations(person=…) / list_conversations(source=…) 看有哪些会话。
- 一个具体的词、ticket 号、报错、决定：search_memory，关键词用空格分开，不要整句提问。
  结果末尾的「可能相关的会话」是 memlog 认为值得直接读原文的会话，结果不强（没有「直接命中」）时先去读它们。
- 结果最前面出现【待确认的人员对应】：说明有账号可能也是这个人、还没合并进结果。用选项问用户是不是同一个人，
  确认后调 link_person（不是就传 person=None），再按需重新查一次。用户想集中处理时用 list_people。
- 来龙去脉（一个 ticket 或一句话描述）：get_topic；某一天发生了什么：get_day；现在有什么要我处理：get_todo；
  我还没读的消息：get_unread；需要刚刚的消息：先 refresh_sources。

【怎么读结果】
每条结果都带 [来源 · 会话 · 发送人 · 本地时间]，回答时保留出处；回答开头或结论旁用一句话说明数据来自哪里，
例如「以下来自 QQ 上和 kai 的私聊、Slack #team-chat」，搜索结果第一行「本次结果来自」就是这个汇总，
区分私聊 / 群 / 频道。
结果里 agent session 是用户和 agent 的对话，是转述不是当事人的原话，要核对原话先读聊天原文；
只想看聊天可以传 exclude_sources="claude-session"。
memlog 只存用户在白名单里勾选的会话（没勾选的只留 @我 的消息和它的上下文），搜不到不代表原处没有；
memlog 只存最近 30 天的 Jira 评论和状态变化；ticket 当前的状态、经办人、描述请用 Jira MCP 实时查。"""

from memlog.usage import logged, note  # noqa: E402

mcp = FastMCP("memlog", instructions=INSTRUCTIONS)

_stores: dict = {}


def _store() -> Store:
    """整个 MCP 进程共用一个 Store（按库路径缓存，测试换库时各用各的）。

    原来每次工具调用都新建 Store：建表脚本、迁移、pragma optimize 全跑一遍，缓存冷时 300～500 ms，
    10-28～11-03 search_memory 总耗时中位数因此比各层多出约 0.5 秒；用完的连接还要等 GC 才关。
    Store 的连接是每线程一个，多线程调用是安全的。"""
    path = str(paths.db_path())
    if path not in _stores:
        _stores[path] = Store()
    return _stores[path]


def _clip(text: str, limit: int) -> str:
    data = text.encode()
    return text if len(data) <= limit else data[:max(0, limit)].decode("utf-8", "ignore")


def _split(ref: str) -> tuple[str | None, str]:
    if ":" in ref:
        prefix, rest = ref.split(":", 1)
        if prefix in PREFIXES:
            # claude-session:<消息 id> 查 memlog 的事件；session:<会话 id> 给会话概览，两者不能混
            return prefix, rest
    return None, ref


def _session_overview(db, session_id: str) -> str:
    """只有 session id 时：条数、时间范围、开头和结尾几条；细节请带关键词用 search_memory 定位。"""
    rows = db.execute(
        f"select * from events where source in ({session_placeholders()}) and conv_id=? order by ts, rowid",
        (*SESSION_SOURCES, session_id)).fetchall()
    if not rows:
        return ""
    label_str = SOURCE_LABELS.get(rows[0]["source"], "session")
    lines = [f"[{label_str} · {rows[0]['conv_name']}]（{len(rows)} 条，{local_time(rows[0]['ts'])}～"
             f"{local_time(rows[-1]['ts'])}）。要找具体内容，请用 search_memory 加关键词（session 层会搜到）。"]
    done = actions_text(all_actions(rows), max_files=10)
    if done:
        lines.append(f"做过的改动：{done[:1200]}")
    final = conclusion(rows)
    if final:
        lines += ["最后的结论：", render_context([final], max_line=SESSION_LINE * 3)]
    lines.append("提问 → 结果：")
    for t in [t for t in turns(rows) if t["prompt"]][-SESSION_TURNS:]:
        result = (t["result"]["text"] if t["result"] else "（没有回复）").replace("\n", " ")
        lines.append(f"- {local_time(t['prompt']['ts'])} 我：{t['prompt']['text'][:150]}")
        lines.append(f"  → {result[:SESSION_LINE]}")
    return _clip("\n".join(lines), 8192)


def _ticket_text(key: str, db) -> str:
    from memlog.topic_view import assemble
    return assemble(db, key.upper(), jira_fn=lambda k: JiraClient(timeout=3.0).issue(k))


@mcp.tool()
@logged("search_memory")
def search_memory(query: str, since: str | None = None, until: str | None = None,
                  source: str | None = None, person: str | None = None,
                  conversation: str | None = None, exclude_sources: str | None = None) -> str:
    """检索 memlog 里的人和事（按关键词；想读某人 / 某会话的最近聊天请用 get_person / get_messages）。

    关键词用空格分开，不要整句提问；中文关键词一次 2～4 个字。关键词必须出现在原文里，概括词（「美国」「那个问题」）
    搜不到不代表没有，结果末尾的「可能相关的会话」就是该去读原文的地方。
    since / until 是 ISO 时间或日期，不带时区按本地时间；source 可选 slack / qq / wechat / jira / claude-session / cursor-session / copilot-session / codex-session / antigravity-session / session / murmur（当面对话录音），
    指定 source 后不会再混入 agent session（session / claude-session / cursor-session / copilot-session / codex-session / antigravity-session 除外）；
    person 是发送人姓名或 ID 的一部分；conversation 是会话名或 id，只在这个会话里搜（私聊可以直接写人名）；
    exclude_sources 是要排除的来源，逗号分隔，如 "claude-session" 或 "session"（只看聊天）。
    Codex、Antigravity 会话需单独启用并放行。其他未采集工具的历史可另用 deja 查询。
    ticket 当前状态不在这里检索，请用 Jira MCP。
    结果带 [来源 · 会话 · 发送人 · 本地时间]，总长不超过 4KB。
    """
    db = _store().db
    convs = None
    if conversation:
        convs = [(c["source"], c["conv_id"]) for c in _find_conversations(db, conversation)]
        if not convs:
            return f"没有找到会话「{conversation}」。" + _conversation_hint(db, conversation)
    exclude = tuple(x.strip() for x in (exclude_sources or "").split(",") if x.strip())
    result = run_search(db, query, since=since, until=until, source=source, person=person,
                        convs=convs, exclude=exclude)
    note(layers=result.get("timings"), notes=result.get("notes"), vector=result.get("vector"),
         render_ms=result.get("render_ms"))
    text = result["text"]
    if conversation and not result["hits"]:
        hint = _uncollected_hint(db, [conversation], source)
        text += f"\n（{hint}）" if hint else ""
    return _with_people_hint(db, person, text)


def _with_people_hint(db, person: str | None, text: str) -> str:
    """问到某个人时，把「可能也是这个人、还没确认」的账号放在最前面，让 agent 当场问用户。"""
    if not person:
        return text
    from memlog.people import candidate_hint
    hint = candidate_hint(db, person)
    return f"{hint}\n\n{text}" if hint else text


@mcp.tool()
@logged("get_context")
def get_context(id: str) -> str:
    """按出处取一条记录的完整前后文。

    id 用搜索结果里的出处标识：slack:<id> / qqdb:<id>（qq:<id> 也行） / wechat:<id> /
    jira:<TICKET> / session:<session id> / claude-session:<消息 id>。
    Murmur 录音编号支持 #10 / murmur#10 / murmur:10，直接返回该录音的 AI 整理稿；
    没有有效整理稿时说明原因并给逐句原文的读取入口，不会转查 agent session。
    聊天返回原文和前后文；session:<id> 给会话概览，claude-session:<消息 id> 给该消息前后文；
    memlog 没存的 session 才转给 deja；Jira 返回 ticket 字段和相关消息时间线。
    """
    store = _store()
    db = store.db
    mark = label(lookup(db, [id]).get(id))
    text = _get_context(db, id)
    return f"{mark}\n{text}" if mark else text


def _get_context(db, id: str) -> str:
    if re.fullmatch(r"(?:murmur\s*[#: ]\s*|#)([1-9]\d*)", id.strip(), re.I):
        convs = _find_conversations(db, id)
        if not convs:
            return f"没有找到录音「{id}」。用 list_conversations(source=\"murmur\") 查看录音。"
        if len(convs) != 1:
            return f"录音编号「{id}」对应多个会话，请用完整录音 id 查询。"
        rec = convs[0]["conv_id"]
        row = db.execute("select * from events where source='murmur' and conv_id=? and id=?",
                         (rec, f"{rec}:cleanup")).fetchone()
        if row:
            return f"录音 {id}（{rec}）\n" + render_context([row])
        return (f"录音 {id}（{rec}）没有有效的整理稿（未整理或已过期）。"
                f'用 get_messages(conversation="{rec}", since=录音日期) 读逐句原文。')
    source, ident = _split(id)

    if source == "session":
        overview = _session_overview(db, ident)
        if overview:
            return overview
        # 常见误用：把搜索结果里 claude-session:<消息 id> / cursor-session:<消息 id> 的消息 id 当成会话 id（M2 验收第 8 题）
        msg = db.execute(
            f"select * from events where source in ({session_placeholders()}) and id=?",
            (*SESSION_SOURCES, ident)).fetchone()
        if msg:
            return render_context(event_context(db, msg, radius=SESSION_RADIUS), max_line=SESSION_LINE)
        return deja_ctx(ident) or f"没有找到 session {ident}。"   # memlog 没存的工具才问 deja
    if source == "jira":
        return _ticket_text(ident, db)

    row = None
    if source:
        for src in (source, *SOURCE_ALIASES.get(source, ())):
            row = db.execute("select * from events where source=? and id=?", (src, ident)).fetchone()
            if row:
                break
    else:
        row = db.execute("select * from events where id=? limit 1", (ident,)).fetchone()
    if row:
        if row["source"] in SESSION_SOURCES:   # session 消息很长，只取前后几条并截短
            return render_context(event_context(db, row, radius=SESSION_RADIUS), max_line=SESSION_LINE)
        return render_context(event_context(db, row), images=True)

    if KEY_RE.match(ident):
        return _ticket_text(ident, db)
    return deja_ctx(ident) or f"没有找到 {id}。"


@mcp.tool()
@logged("get_day")
def get_day(date: str, conversation: str | None = None, page: int = 1) -> str:
    """取某一天（YYYY-MM-DD，本地时区）的记录。

    不带 conversation：当天概览，每个会话给条数、时间范围和最近几条。
    带 conversation（会话名或 id）：列出该会话当天全部消息，每页 40 条，用 page 翻页。
    图片带识别出的文字（[图片 OCR] …），本机有原图的再附〔原图 路径〕：OCR 认错、只有 [图片]、
    或要看红框 / 箭头 / 页面布局时，用 Read 打开原图看。
    agent session 只给条数，细节请用 deja。
    """
    try:
        day = datetime.strptime(date, "%Y-%m-%d")
    except ValueError:
        return "日期格式应为 YYYY-MM-DD。"
    local = datetime.now().astimezone().tzinfo
    start = day.replace(tzinfo=local).astimezone(timezone.utc).isoformat()
    end = (day.replace(tzinfo=local) + timedelta(days=1)).astimezone(timezone.utc).isoformat()
    db = _store().db
    rows = db.execute(
        "select * from events where ts >= ? and ts < ? order by ts, rowid", (start, end)).fetchall()
    if not rows:
        return f"{date} 没有记录。"

    groups = {}
    for row in rows:
        groups.setdefault((row["source"], row["conv_id"], row["conv_name"]), []).append(row)

    if conversation:
        keys = {(c["source"], c["conv_id"]) for c in _find_conversations(db, conversation)}
        items = [r for (src, cid, name), rs in groups.items() if (conversation in (cid, name) or (src, cid) in keys)
                 and src not in SESSION_SOURCES for r in rs]
        if not items:
            return (f"{date} 没有会话「{conversation}」的记录。" + _day_hint(db, groups, conversation, keys)
                    + _uncollected_hint(db, [conversation]))
        pages = (len(items) + DAY_PAGE_SIZE - 1) // DAY_PAGE_SIZE
        page = min(max(1, page), pages)
        chunk = items[(page - 1) * DAY_PAGE_SIZE: page * DAY_PAGE_SIZE]
        lines = [f"{date} · {conversation}（共 {len(items)} 条，第 {page}/{pages} 页，本地时间）："]
        lines += [format_event(r, images=True) for r in chunk]
        if page < pages:
            lines.append(f"\n（还有更多，用 get_day(date=\"{date}\", conversation=\"{conversation}\", page={page + 1}) 继续）")
        return _clip("\n".join(lines), 16384)

    lines = [f"{date} 概览（本地时间）。查看某个会话的全部消息：get_day(date, conversation=会话名)"]
    sessions = 0
    for (source, _cid, name), items in groups.items():
        if source in SESSION_SOURCES:
            sessions += len(items)
            continue
        span = f"{local_time(items[0]['ts'])}～{local_time(items[-1]['ts'])}"
        lines.append(f"\n## {source_label(items[0])} · {name}（{len(items)} 条，{span}）")
        lines += [format_event(r)[:300] for r in items[-DAY_PREVIEW:]]
    if sessions:
        lines.append(f"\n## agent session（{sessions} 条，细节请用 deja 查询）")
    return _clip("\n".join(lines), 8192)


@mcp.tool()
@logged("get_topic")
def get_topic(query: str) -> str:
    """一件事的完整上下文：是什么（关联 ticket 的实时 Jira）→ 跨来源的原文时间线（每条带 id 和归属方式）
    → 参与的人 / 待我回复。

    query 是 ticket 号（PRJ-104）或一句话描述（「登录页报错」）。ticket 号收集提到它的原文和同 thread 的消息；
    一句话描述按检索命中和所在 thread 即时拼。
    问某件事的来龙去脉用它；只问 ticket 当前状态 / 负责人用 Jira MCP。
    """
    from memlog.topic_view import assemble
    return assemble(_store().db, query,
                    jira_fn=lambda key: JiraClient(timeout=3.0).issue(key))


@mcp.tool()
@logged("get_ticket")
def get_ticket(key: str) -> str:
    """（已改名 get_topic，保留兼容）取 ticket 的实时 Jira 和 memlog 里与它相关的全部上下文。"""
    return get_topic(key)


def _warm_vectors() -> None:
    """后台把向量索引读进页缓存：每个进程第一次碰这个文件约 1.3 秒，会撞上聊天层 0.8 秒的超时。"""
    try:
        from memlog.vector import DEFAULT_MODEL
        from memlog.vector_index import VectorIndex
        index = VectorIndex(_store().db, DEFAULT_MODEL)
        index.refresh()
        loaded = index.load()
        if loaded:
            index.top(loaded["vecs"][0].copy(), loaded["erow"][:1], 1, -1.0)
            float(loaded["vecs"].sum())     # 摸一遍全部页
    except Exception:
        pass


@mcp.tool()
@logged("get_todo")
def get_todo(days: int = 3) -> str:
    """现在有什么要我处理：待我回复的消息（私聊、@我，Slack 和 QQ）+ 分给我、还没动的 ticket。

    days 是往回看几天（默认 3）。想先拿到刚刚的消息，先调 refresh_sources。
    """
    from memlog.todo import build
    return _clip(build(_store().db, days=max(1, min(days, 14))), 12288)


@mcp.tool()
@logged("get_unread")
def get_unread(source: str | None = None, per_conversation: int = 10, refresh: bool = True) -> str:
    """我还没读的消息：按客户端自己记的已读位置，列出每个会话里读到的位置之后别人发的消息。一次调用拿全部，不用参数。

    有已读位置的是 Slack 和 QQ（source 可选 slack / qq，不填 = 都列）；只列 memlog 采到的消息，
    Slack 没勾选的会话只报个数（其中 @我 的会点名），QQ 只看白名单里的会话，它的已读位置是推断的字段。
    结果开头两行写明这次查了哪些来源、各自是不是现查的，以及哪些来源没有检查（agent session、Jira、录音等
    没有已读状态，不在结果里）；转述给用户时带上这个范围，不要把「没有未读」说成所有来源都没有新消息。
    结果是现查的：已读位置超过 1 分钟没更新时会先查一次（通常几秒），不用先调 refresh_sources；
    refresh=False 跳过现查，直接用上一次采到的状态。
    per_conversation 是每个会话最多列最近几条（默认 10）。和 get_todo 不同：get_todo 看我回没回，这里看我读没读。
    """
    from memlog.unread import build
    return _clip(build(_store().db, source=source, per_conv=max(1, min(per_conversation, 50)), refresh=refresh),
                 16384)


@mcp.tool()
@logged("mark_result")
def mark_result(id: str, verdict: str, note: str | None = None) -> str:
    """记下用户对某条结果的判断：用户说某条消息「写错了」「过时了」「这条有用」时调用。

    id 用检索结果里的 [id=…]（如 qqdb:c-…、slack:…）；verdict 是 wrong / useful，
    clear 撤销；note 写一句原因（比如「PRJ-102 已经做完，不是待办」）。之后检索会带上标记，标错的排到最后。
    """
    try:
        mark(_store().db, id.strip(), verdict.strip().lower(), note)
    except ValueError as e:
        return str(e)
    return f"已记下：{id} → {verdict}" + (f"（{note}）" if note else "")


@mcp.tool()
@logged("link_person")
def link_person(nickname: str, person: str | None, source: str = "qq", conversation: str | None = None,
                actor_id: str | None = None) -> str:
    """记下某个账号是哪位同事：用户说「QQ 上的 c 就是 Luca」、或在你按结果里的「待确认的人员对应」问过之后调用。
    person 传 None 表示不是任何同事（以后不再提示）。

    nickname 是这个来源里的显示名；person 用 Slack 上的名字（如 Luca Hu），没有 Slack 账号的人直接写名字会新建；
    source 是 qq / wechat / murmur 等；actor_id 给了就只对应这一个账号（提示里会写），不给就是用过这个显示名的所有账号；
    conversation 只用来缩小范围。对应是按账号记的：以后的新群、新会话里这个人的消息也会自动算进去。
    """
    from memlog.people import actor_ids, link
    db = _store().db
    src = {"qq": "qqdb", "微信": "wechat"}.get(source, source)
    ids = [actor_id] if actor_id else actor_ids(db, src, nickname, conversation)
    if not ids:
        return f"{source} 里没有找到显示名「{nickname}」的消息。"
    if len(ids) > 1 and not actor_id:
        return (f"{source} 里有 {len(ids)} 个账号都叫「{nickname}」（{'、'.join(ids[:5])}），"
                f"请先确认是哪一个，再带上 actor_id 调用。")
    target = link(db, src, ids[0], person)
    return f"已记下：{source}「{nickname}」（{ids[0]}）→ {target or '不是任何同事'}"


@mcp.tool()
@logged("list_people")
def list_people(unlinked: bool = True, limit: int = 30) -> str:
    """人员对应：unlinked=True（默认）列出还没确认是谁的账号（QQ / 微信 / 录音），有建议的写出建议，按消息条数排；
    unlinked=False 列出已经对应好的人和他们在各来源的账号。用户说「看看哪些人还没对上」时用；
    逐个用选项问用户，确认后调 link_person。"""
    from memlog import people
    db = _store().db
    limit = max(1, min(limit, 200))
    if not unlinked:
        rows = db.execute("select p.person_id, p.name, h.source, h.actor_id, h.name hname from persons p "
                          "join handles h on h.person_id = p.person_id and h.status = 'confirmed' "
                          "order by p.name, h.source").fetchall()
        byp: dict[int, list] = {}
        for r in rows:
            byp.setdefault((r["person_id"], r["name"]), []).append(r)
        multi = [(k, v) for k, v in byp.items() if len({x["source"] for x in v}) > 1 or
                 any(x["source"] not in people.AUTO_SOURCES for x in v)]
        lines = [f"跨来源对应好的人（{len(multi)} 个；只在 Slack / Jira 出现过的不列）："]
        for (pid, name), hs in multi[:limit]:
            lines.append(f"- {name}：" + "；".join(f"{SOURCE_LABELS.get(h['source'], h['source'])}「{h['hname'] or h['actor_id']}」"
                                                 for h in hs))
        return _clip("\n".join(lines), 12288)
    sug, rest = people.pending(db), people.unlinked(db)
    lines = [f"待确认的建议（{len(sug)} 个）：" if sug else "待确认的建议：（没有）"]
    lines += [f"- {people.handle_line(c)} 可能是 {c['target']}（{c['reason']}）" for c in sug[:limit]]
    lines.append(f"\n还没对应、也没有建议的账号（{len(rest)} 个，按消息条数排）：")
    lines += [f"- {people.handle_line(c)}，最近 {local_time(c['last'])}" for c in rest[:limit]]
    if len(rest) > limit:
        lines.append(f"（还有 {len(rest) - limit} 个，调大 limit）")
    lines.append("\n确认用 link_person(nickname, person, source, actor_id)；不是同事传 person=None。")
    return _clip("\n".join(lines), 12288)


REFRESH_ALIASES = {"qq": "qqdb", "session": SESSION_SOURCES, "agent session": SESSION_SOURCES,
                   "cursor": "cursor-session", "copilot": "copilot-session",
                   "codex": "codex-session", "antigravity": "antigravity-session"}


@mcp.tool()
@logged("refresh_sources")
def refresh_sources(source: str | None = None, timeout: int = 120) -> str:
    """立刻采一轮最新数据，等它跑完再返回（不用等下一个采集周期）。

    source 可选 qq / slack / jira / claude-session / cursor-session / copilot-session / codex-session / antigravity-session / session，不填 = 全部来源一起跑。
    平时周期：QQ、Slack 15 分钟，Jira 30 分钟，agent session 3～5 分钟。需要刚刚发生的消息时先调它，再检索。
    timeout 是最多等多少秒（默认 120），超时的来源会继续在后台跑完。
    """
    from memlog import pause, refresh, settings
    from memlog.plugin import discover
    polls = {m.name for m in discover() if m.kind == "poll"}
    if source:
        target = REFRESH_ALIASES.get(source.strip().lower(), source.strip().lower())
        cand = list(target) if isinstance(target, tuple) else [target]
        names = [n for n in cand if n in polls]
        if not names:
            return f"没有可以立即采集的来源「{source}」；可选：{'、'.join(sorted(polls))}。"
    else:
        names = sorted(polls)
    if pause.current():
        return "采集正在暂停中（菜单栏或 memlog pause），恢复后才能采。"
    disabled = set(settings.load()["disabled_sources"])
    skipped = [n for n in names if n in disabled]
    names = [n for n in names if n not in disabled]
    if not names:
        return f"{'、'.join(skipped)} 已停用。"
    asked = time.time()
    rids = {n: refresh.request(n) for n in names}
    results = refresh.wait(rids, timeout=max(5, min(timeout, 600)))
    note(seconds={n: round(r["finished_at"] - asked, 1) if r and r.get("finished_at") else None
                  for n, r in results.items()})
    lines = []
    for n in names:
        done = results[n]
        if done is None:
            state = _unclaimed_state(n, timeout) if refresh.pending(n) else f"{timeout} 秒内没跑完，仍在后台继续"
        elif done.get("outcome") in ("ok", "partial"):
            stored = done.get("stored", 0)
            state = f"新增 / 更新 {stored} 条" if stored else "没有新消息"
            if done.get("outcome") == "partial":
                state += "（只采了一部分，核心会接着采）"
        else:
            state = f"失败（{done.get('outcome')}{'：' + done['error'] if done.get('error') else ''}）"
        lines.append(f"- {n}：{state}")
    if skipped:
        lines.append(f"- 已停用，未采：{'、'.join(skipped)}")
    return "采集结果：\n" + "\n".join(lines)


def _unclaimed_state(name: str, timeout: int) -> str:
    """请求单还在、没被核心认领：按核心心跳说清是没在运行、卡住了，还是上一轮没跑完在排队。"""
    from memlog import refresh
    state, age = refresh.core_state(name)
    if state == "busy":
        return "上一轮还在跑，请求在排队，跑完会接着采；稍后直接读数据即可"
    if state == "idle":
        return f"核心在线，但 {timeout} 秒内没认领请求，请求还在排队，认领后会补采"
    if age is None:
        return "核心没在运行（没有心跳），请求没被接收；核心启动后会补采"
    return f"核心卡住了（{age:.0f} 秒没有心跳），请求没被接收；恢复后会自动补采"


def _range_bounds(since: str, until: str | None) -> tuple[str, str] | None:
    """since / until → UTC 边界。纯日期按本地时区；until 是纯日期时包含那一整天。"""
    def parse(value, end=False):
        value = value.strip()
        try:
            if len(value) == 10:
                day = datetime.strptime(value, "%Y-%m-%d").replace(tzinfo=datetime.now().astimezone().tzinfo)
                return (day + timedelta(days=1) if end else day).astimezone(timezone.utc).isoformat()
            datetime.fromisoformat(value)       # 只为校验格式，解析不了抛 ValueError
            return utc_bound(value)
        except ValueError:
            return None
    lo = parse(since)
    hi = parse(until, end=True) if until else datetime.now(timezone.utc).isoformat()
    return (lo, hi) if lo and hi else None


@mcp.tool()
@logged("list_conversations")
def list_conversations(source: str | None = None, person: str | None = None,
                       since: str | None = None, limit: int = 30) -> str:
    """列出有记录的会话：名字、类型（私聊 / 群 / 频道）、条数、最近一条的时间。

    不知道会话叫什么、或想确认「这个人 / 这个渠道在 memlog 里有没有」时用。person 给了就只列这个人私聊过、
    说过话的会话；source 可选 slack / qq / wechat / jira / murmur（不填不含 agent session）；
    since 是日期，只列这之后还有消息的会话。读原文用 get_messages。
    """
    db = _store().db
    return _clip(_with_people_hint(db, person, _list_conversations(db, source=source, person=person, since=since,
                                                                    limit=limit)), 12288)


@mcp.tool()
@logged("get_person")
def get_person(person: str, days: int = 7, since: str | None = None) -> str:
    """读和某个人有关的最近聊天：和他的私聊（两边的话都在）+ 他在群 / 频道 / Jira 里说的话，按时间正序。

    「Dana 上次说的 X」「kai 最近问了我什么」「X 在 QQ 上提过的事」先用它，不要先关键词搜：
    原文里的用词常常和你的概括对不上。person 是姓名（Slack 名、QQ 昵称都行，用 link_person 对应过的更全）；
    days 往回看几天（默认 7）；since 给了就以它为准（日期或 ISO 时间）。最多返回最近 100 条，再往前用 get_messages。
    """
    db = _store().db
    return _clip(_with_people_hint(db, person, _person_messages(db, person, days=max(1, min(days, 90)), since=since)),
                 32768)


@mcp.tool()
@logged("get_messages")
def get_messages(conversation: str, since: str, until: str | None = None, page: int = 1) -> str:
    """按会话 + 时间段读原文，适合读一段时间的完整聊天（比如最近一个月的某个私聊）。

    conversation 是会话名或 id（get_day 概览、检索结果里的会话名）；since / until 是日期或 ISO 时间，
    不带时区按本地时间，until 是纯日期时包含那一天，不填就到现在。每页 100 条，按时间正序，用 page 翻页。
    图片已带识别出的文字（[图片 OCR] …），本机有原图的再附〔原图 路径〕，需要看图时用 Read 打开。
    """
    bounds = _range_bounds(since, until)
    if not bounds:
        return "since / until 应为 YYYY-MM-DD 或 ISO 时间。"
    lo, hi = bounds
    db = _store().db
    convs = _find_conversations(db, conversation)
    if not convs:
        return f"没有找到会话「{conversation}」。" + _conversation_hint(db, conversation)
    keys = [(c["source"], c["conv_id"]) for c in convs]
    cond = " or ".join("(source = ? and conv_id = ?)" for _ in keys)
    args = [v for k in keys for v in k] + [lo, hi]
    total = db.execute(f"select count(*) from events where ({cond}) and ts >= ? and ts < ?", args).fetchone()[0]
    span = f"{local_time(lo)}～{local_time(hi)}"
    if not total:
        return f"会话「{conversation}」在 {span} 没有记录。" + _uncollected_hint(db, [conversation])
    pages = (total + RANGE_PAGE_SIZE - 1) // RANGE_PAGE_SIZE
    page = min(max(1, page), pages)
    rows = db.execute(f"select * from events where ({cond}) and ts >= ? and ts < ? order by ts, rowid "
                      f"limit ? offset ?", args + [RANGE_PAGE_SIZE, (page - 1) * RANGE_PAGE_SIZE]).fetchall()
    lines = [f"{conversation} · {span}（共 {total} 条，第 {page}/{pages} 页，本地时间）："]
    lines += [format_event(r, images=True) for r in rows]
    if page < pages:
        until_arg = f', until="{until}"' if until else ""
        lines.append(f'\n（还有更多，用 get_messages(conversation="{conversation}", since="{since}"'
                     f'{until_arg}, page={page + 1}) 继续）')
    from memlog.people import candidate_hint
    named = db.execute("select 1 from conversations where conv_id = ? or name = ?",
                       (conversation, conversation)).fetchone()
    hint = "" if named else candidate_hint(db, conversation)    # 按人名读私聊时才提示
    if hint:      # 放最前：分页截断时也看得到
        lines.insert(1, hint)
    return _clip("\n".join(lines), 32768)


def run() -> None:
    import threading
    threading.Thread(target=_warm_vectors, daemon=True).start()
    mcp.run()


if __name__ == "__main__":
    run()
