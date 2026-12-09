"""Slack 插件：按核心下发的 scope 采集。

- 每个 workspace 每轮把**可见的全部频道 / 私聊**作为 `conversation` 上报（让白名单列表里有），
  不拉未选中的会话。
- `scope/<source>.json`（`MEMLOG_SCOPE_FILE`）：`{conversation_id: "all"|"related"}`
  - `all`：拉该频道窗口内的全部消息（替代原来硬编码的重点频道）；
  - `related`：只收 @我、我发的、我参与的 thread。**不逐个翻历史**，靠搜索 + 跟踪我参与过的 thread
    （2026-10-23：告警频道 alerts-warn 设成 related，休眠 16 小时后一轮要翻 294 页，整轮超时）；
  - 私聊 / 群私聊：选中就按 `all` 处理。
- 「@我」的搜索结果不限频道都输出：没勾选的频道里 @我 的消息留不留，由核心按白名单和
  `mention_anywhere_sources` 开关决定（被拉黑的频道照样丢）。
- 噪声频道不再硬编码：没勾选就不会拉；勾了就当普通频道处理。
- token 缓存在 `state/slack/tokens.json`（0600），每轮先 auth.test 验证，失效才重取（取一次 9.5 秒）。
- 私聊显示名：用户名缓存在 `state/slack/users.json`，每轮最多补查 `DM_NAMES_PER_RUN` 个没缓存的。
- 上下文（2026-10-30）：「与我相关」频道里 @我 / 我发的、没勾选频道里 @我 的消息，顺带拉所在 thread；
  不在 thread 里就拉前后各 `CONTEXT_EACH` 条（限前后 `CONTEXT_SPAN` 秒）。上下文事件带
  `extra.context_of = 锚点事件 id`，放不放由核心核对锚点决定。每轮最多 `CONTEXT_FETCHES` 次请求，
  剩下的记进游标 `context_todo` 下一轮接着拉。
- 补历史（2026-12-09）：`config.toml` 的 `[slack] backfill_days` 大于 0 时，选中的私聊和「全部」频道
  各补这么多天历史，每轮最多 `BACKFILL_SECONDS` 秒，进度记进游标 `backfill`（见 backfill）。
"""
import json
import os
import re
import sys
import threading
import time
import tomllib
import urllib.error
import urllib.parse
from collections import defaultdict
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path
from datetime import datetime, timedelta, timezone

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))   # -I 模式不会自动加入脚本目录
from slack_api import AuthError, NoWorkspace, RateLimited, call, d_cookie, workspace_tokens  # noqa: E402

THREAD_LOOKBACK_DAYS = 7
DM_NAMES_PER_RUN = 40
WORKERS = 4         # 拉历史 / thread 回复的并发数；总速率由共享的 Throttle 控制
BACKFILL_DAYS = float(os.environ.get("MEMLOG_BACKFILL_DAYS") or 0)
MENTION_RE = re.compile(r"<@([UW][A-Z0-9]+)(?:\|[^>]*)?>")
# @组 / @here：`<!subteam^S123|@handle>`、`<!here>`、`<!channel|@channel>` → `@handle` / `@here`。
# 只为可读，不算 @我（2026-10-30 实测：我在的组都没有 handle，@ 不到；生产求助都是 @个人）
SPECIAL_RE = re.compile(r"<!(?:subteam\^(?P<group>[A-Z0-9]+)|(?P<word>here|channel|everyone))(?:\|@?(?P<label>[^>]*))?>")
CONTEXT_EACH = 20          # 不在 thread 里的命中：前后各拉多少条
CONTEXT_SPAN = 2 * 3600    # 只在前后这么多秒内找
CONTEXT_FETCHES = 30       # 每轮最多为上下文发多少次请求（告警频道刷屏时不拖慢整轮）
BACKFILL_SECONDS = 240     # 每轮最多花这么久给新勾选的会话补历史（[slack] backfill_days），没补完下一轮接着补
SCOPES = ("all", "related")


def emit(obj):
    print(json.dumps(obj, ensure_ascii=False), flush=True)


class Throttle:
    """Slack 按接口分别限流：同一接口两次调用的开始时间保持最小间隔，不同接口互不影响。
    多线程共用：每次调用在锁里预订一个时间槽，再在锁外等到那个时刻，所以并发也不会超速。

    间隔：tier 3 官方约 50 次/分钟（原来按它取 1.2 秒）；桌面端 token 实测单 workspace 85 次/分钟、
    多个 workspace 同时共 250 次/分钟都没有 429（2026-10-23），现取 0.5 秒（120 次/分钟），
    真被限流时由 slack_api.call 按 Retry-After 重试。"""
    DEFAULT_GAP = 0.5                                    # tier 3
    GAPS = {"users.info": 0.0, "search.messages": 3.0}   # tier 4 / tier 2

    def __init__(self, now=time.monotonic, sleep=time.sleep):
        self.now, self.sleep, self.last = now, sleep, {}
        self.lock = threading.Lock()

    def wait(self, method):
        gap = self.GAPS.get(method, self.DEFAULT_GAP)
        with self.lock:
            now = self.now()             # 只取一次时间：取两次时跨过 gap 曾算出负 sleep 抛 ValueError
            prev = self.last.get(method)
            slot = now if prev is None else max(now, prev + gap)
            self.last[method] = slot
        if slot > now:
            self.sleep(slot - now)


class CallStats:
    """一轮里每个接口的调用次数、限流等待和网络耗时；慢调用单独记下，写进 slack.log 方便查超时。"""
    SLOW = 5.0

    def __init__(self, clock=time.monotonic):
        self.clock = clock
        self.started = clock()
        self.calls = defaultdict(lambda: [0, 0.0, 0.0])   # 接口 → [次数, 等待秒, 网络秒]（并发时是各线程之和）
        self.slow = []
        self.lock = threading.Lock()

    def record(self, method, waited, took):
        with self.lock:
            row = self.calls[method]
            row[0] += 1
            row[1] += waited
            row[2] += took
            if took >= self.SLOW:
                self.slow.append((method, round(took, 1)))
        if took >= self.SLOW:
            # 当场写日志：核心超时会直接杀掉进程，轮末的汇总来不及写
            print(f"[slack] 慢调用 {method} {took:.1f}s", file=sys.stderr, flush=True)

    def summary(self, **extra) -> str:
        total = self.clock() - self.started
        parts = [f"{m} {n}次 等{w:.0f}s 网络{t:.0f}s"
                 for m, (n, w, t) in sorted(self.calls.items(), key=lambda kv: -(kv[1][1] + kv[1][2]))]
        info = " ".join(f"{k}={v}" for k, v in extra.items())
        slow = f"；慢调用 {self.slow[:10]}" if self.slow else ""
        return f"[slack] 本轮 {total:.0f}s {info}；" + "；".join(parts) + slow


class Slack:
    def __init__(self, token, cookie, users=None, throttle=None, stats=None):
        # users 缓存在多个 workspace 之间共享（企业版下是同一批人）
        self.token, self.cookie = token, cookie
        self.users = users if users is not None else {}
        self.throttle = throttle or Throttle()
        self.stats = stats

    def api(self, method, **params):
        t0 = time.monotonic()
        self.throttle.wait(method)
        t1 = time.monotonic()
        try:
            return call(method, self.token, self.cookie, **params)
        finally:
            if self.stats is not None:
                self.stats.record(method, t1 - t0, time.monotonic() - t1)

    def paged(self, method, key, **params):
        cursor = ""
        while True:
            r = self.api(method, cursor=cursor, **params)
            if not r.get("ok"):
                raise RuntimeError(f"{method}: {r.get('error')}")
            yield from r[key]
            cursor = r.get("response_metadata", {}).get("next_cursor", "")
            if not cursor:
                return

    def search(self, query, max_pages=10):
        for page in range(1, max_pages + 1):
            r = self.api("search.messages", query=query, count=100, page=page, sort="timestamp")
            if not r.get("ok"):
                return
            yield from r["messages"]["matches"]
            if page >= r["messages"]["paging"]["pages"]:
                return

    def name(self, uid):
        if not uid:
            return None
        if uid not in self.users:
            u = self.api("users.info", user=uid).get("user", {})
            p = u.get("profile", {})
            self.users[uid] = p.get("display_name") or p.get("real_name") or u.get("name") or uid
            if p.get("email"):   # 供核心按邮箱合并 Slack / Jira 的同一个人；机器人没有邮箱
                emit({"type": "identity", "actor_id": uid, "name": self.users[uid], "email": p["email"]})
        return self.users[uid]


COUNT_KEYS = ("channels", "groups", "ims", "mpims")


def fetch_counts(slack) -> dict:
    """users.counts 的结果（桌面端算未读用的接口）：每个会话的 latest、last_read、has_unreads。
    接口出错时返回空。"""
    try:
        r = slack.api("users.counts", simple_unreads="true", mpim_aware="true")
    except Exception:
        return {}
    return r if r.get("ok") else {}


def _ts(value) -> float:
    try:
        return float(value or 0)
    except (TypeError, ValueError):
        return 0.0


def latest_by_conversation(slack, counts=None) -> dict[str, float]:
    """会话 → 最后一条消息的时间。

    只返回拿到真实时间的会话：企业版里有不少会话不在结果里、或 latest 为 0，
    调用方对这些照常拉历史（宁可多拉，不能漏）。"""
    counts = fetch_counts(slack) if counts is None else counts
    out = {}
    for key in COUNT_KEYS:
        for c in counts.get(key) or []:
            ts = _ts(c.get("latest"))
            if ts > 0:
                out[c["id"]] = max(ts, out.get(c["id"], 0.0))
    return out


def read_state(counts) -> dict[str, dict]:
    """会话 → 我读到哪了（Slack 客户端自己记的 last_read），给核心算未读用（memlog/unread.py）。

    只收有已读位置的会话；时间转成和事件 ts 同样的写法，核心直接比大小。thread 里的回复 Slack 另记已读，
    这个接口不给。频道给 has_unreads，群私聊只给 unread_count，都没有就看 latest 是否晚于 last_read。"""
    out = {}
    for key in COUNT_KEYS:
        for c in counts.get(key) or []:
            last_read, latest = _ts(c.get("last_read")), _ts(c.get("latest"))
            if last_read <= 0 or not c.get("id"):
                continue
            if "has_unreads" in c:
                unread = bool(c["has_unreads"])
            elif "unread_count" in c:
                unread = bool(c["unread_count"])
            else:
                unread = latest > last_read
            out[c["id"]] = {"last_read": datetime.fromtimestamp(last_read, timezone.utc).isoformat(),
                            "has_unread": unread, "mentions": int(c.get("mention_count") or 0)}
    return out


def merge_read_state(into: dict, new: dict) -> None:
    """企业版下同一个会话会出现在几个 workspace 里：取读得最靠后的那份。"""
    for cid, state in new.items():
        if cid not in into or state["last_read"] > into[cid]["last_read"]:
            into[cid] = state


def configured_workspaces() -> list[str] | None:
    """只采哪些 workspace：环境变量 MEMLOG_SLACK_WORKSPACES（逗号分隔）> config.toml 的
    [slack] workspaces > 不限。值可以是 workspace 名字、team id 或域名。"""
    raw = os.environ.get("MEMLOG_SLACK_WORKSPACES")
    if raw:
        return [x.strip() for x in raw.split(",") if x.strip()]
    state = os.environ.get("MEMLOG_STATE_DIR")
    home = Path(state).parent if state else Path.home() / "Library/Application Support/memlog"
    try:
        value = tomllib.loads((home / "config.toml").read_text()).get("slack", {}).get("workspaces")
    except (OSError, ValueError):
        return None
    return [str(x) for x in value] if value else None


def load_scopes(path: str | None = None) -> dict[str, str]:
    """核心下发的 `{conversation_id: "all"|"related"}`；文件不存在 / 坏掉就当全都没选中。"""
    path = path or os.environ.get("MEMLOG_SCOPE_FILE")
    if not path:
        return {}
    try:
        with open(path, encoding="utf-8") as f:
            data = json.load(f)
    except (OSError, ValueError):
        return {}
    if not isinstance(data, dict):
        return {}
    return {str(k): v for k, v in data.items() if v in SCOPES}


def _cached_name(name_of, uid):
    """列表里尽量用缓存的用户名；没有缓存就不为了列名单去调 users.info（可能几百个私聊）。"""
    owner = getattr(name_of, "__self__", None)
    users = getattr(owner, "users", {}) if owner is not None else {}
    return users.get(uid)


def mpim_name(name):
    """`mpdm-danawu--rowanpark--owenzhang-1` → `danawu, rowanpark, owenzhang`；格式不认识就原样返回。"""
    m = re.fullmatch(r"mpdm-(.+)-\d+", name or "")
    return ", ".join(m.group(1).split("--")) if m else name


def name_kind(c, name_of):
    if c.get("is_im"):
        uid = c.get("user")
        return f"dm:{_cached_name(name_of, uid) or uid}", "dm"
    if c.get("is_mpim"):
        return mpim_name(c.get("name")) or c["id"], "group-dm"
    return c.get("name") or c["id"], "private" if c.get("is_private") else "public"


def users_cache_file():
    state = os.environ.get("MEMLOG_STATE_DIR")
    return os.path.join(state, "slack", "users.json") if state else None


def load_users_cache() -> dict[str, str]:
    path = users_cache_file()
    try:
        with open(path, encoding="utf-8") as f:
            data = json.load(f)
    except (OSError, TypeError, ValueError):
        return {}
    return {str(k): str(v) for k, v in data.items()} if isinstance(data, dict) else {}


def save_users_cache(users: dict[str, str]) -> None:
    path = users_cache_file()
    if not path:
        return
    os.makedirs(os.path.dirname(path), exist_ok=True)
    tmp = path + ".tmp"
    with open(tmp, "w", encoding="utf-8") as f:
        json.dump({k: v for k, v in users.items() if v and v != k}, f, ensure_ascii=False)
    os.replace(tmp, path)


# 取 token 要抓 Slack 网页，实测 9.5 秒（2026-11-04），占一轮 45 秒的约四分之一。token 缓存在
# state/slack/tokens.json（0600，只有 xoxc 网页 token；d cookie 每轮仍从钥匙串现取，单有这个文件用不了）。
# 用之前先 auth.test 验一次（约 1 秒），失效就重取并覆盖；MEMLOG_STATE_DIR 没设（测试）时不缓存。
def tokens_cache_file():
    state = os.environ.get("MEMLOG_STATE_DIR")
    return os.path.join(state, "slack", "tokens.json") if state else None


def load_cached_tokens(only) -> list[str] | None:
    path = tokens_cache_file()
    try:
        with open(path, encoding="utf-8") as f:
            data = json.load(f)
    except (OSError, TypeError, ValueError):
        return None
    if not isinstance(data, dict) or data.get("only") != sorted(only or []):    # 配置的 workspace 变了：作废
        return None
    tokens = data.get("tokens")
    return tokens if isinstance(tokens, list) and tokens and all(isinstance(t, str) for t in tokens) else None


def store_tokens(only, tokens: list[str]) -> None:
    path = tokens_cache_file()
    if not path:
        return
    os.makedirs(os.path.dirname(path), exist_ok=True)
    tmp = path + ".tmp"
    fd = os.open(tmp, os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o600)
    with os.fdopen(fd, "w", encoding="utf-8") as f:
        json.dump({"only": sorted(only or []), "tokens": tokens}, f)
    os.replace(tmp, path)


def tokens_valid(tokens: list[str], cookie: str) -> bool:
    """每个缓存的 token 都还能通过 auth.test。断网等异常照常往上抛（不能因此丢掉缓存）。"""
    return all(call("auth.test", t, cookie).get("ok") for t in tokens)


def get_tokens(cookie: str, only) -> list[str]:
    cached = load_cached_tokens(only)
    if cached and tokens_valid(cached, cookie):
        return cached
    tokens = workspace_tokens(cookie, only)
    store_tokens(only, tokens)
    return tokens


def warm_dm_names(slack, convs, limit=DM_NAMES_PER_RUN) -> int:
    """给还没缓存用户名的私聊补查名字（白名单里才显示得出人名），每轮最多 limit 个。"""
    missing = [c["user"] for c in convs.values()
               if c.get("is_im") and c.get("user") and c["user"] not in slack.users]
    for uid in missing[:limit]:
        slack.name(uid)
    return min(len(missing), limit)


def conversation_of(c, name_of) -> dict:
    name, kind = name_kind(c, name_of)
    return {"id": c["id"], "name": name, "kind": kind}


def fetch_all(fn, items, workers=WORKERS):
    """并发跑 fn(item)，按 items 的顺序返回结果；任何一个出错照常抛出（断网等由 main 统一处理）。"""
    if workers <= 1 or len(items) <= 1:
        return [fn(x) for x in items]
    with ThreadPoolExecutor(max_workers=workers) as pool:
        return list(pool.map(fn, items))


def history_start(since, first_run):
    """首次运行回看 7 天找出我参与的 thread；之后只看新消息，旧 thread 靠 watched 跟踪。"""
    return since - timedelta(days=THREAD_LOOKBACK_DAYS) if first_run else since


def configured_backfill_days() -> float:
    """新勾选的会话往前补多少天历史：config.toml 的 [slack] backfill_days，没配或 0 就不补。
    安装时让用户选「近 3 个月 / 1 个月 / 从现在起」就写这个值（见 backfill）。"""
    state = os.environ.get("MEMLOG_STATE_DIR")
    home = Path(state).parent if state else Path.home() / "Library/Application Support/memlog"
    try:
        value = tomllib.loads((home / "config.toml").read_text()).get("slack", {}).get("backfill_days")
    except (OSError, ValueError):
        return 0.0
    try:
        return max(0.0, float(value))
    except (TypeError, ValueError):
        return 0.0


def since_for(started, cursor, backfill_days=None):
    """回填时从 started 往前 N 天；否则沿用游标减 1 小时 / 首次 24 小时。

    MEMLOG_BACKFILL_DAYS（环境变量）强制这一轮整体回填，手工补历史用，量大时会跑满超时；
    安装时选的历史范围走 [slack] backfill_days，按会话分批补（见 backfill），不经过这里。"""
    days = BACKFILL_DAYS if backfill_days is None else backfill_days
    if days > 0:
        return started - timedelta(days=days)
    last = (cursor or {}).get("last_run")
    if last:
        return datetime.fromisoformat(last) - timedelta(hours=1)
    return started - timedelta(hours=24)


def backfill_pending(state, scopes, convs, days) -> list[str]:
    """还没补完历史的会话：选中的私聊 / 群私聊和「全部」频道。「与我相关」的频道不翻历史（见模块说明），不补。"""
    out = []
    for cid, scope in scopes.items():
        c = convs.get(cid)
        if c is None or float((state.get(cid) or {}).get("done") or 0) >= days:
            continue
        if c.get("is_im") or c.get("is_mpim") or scope == "all":
            out.append(cid)
    return out


def backfill(slack, me, team, convs, scopes, state, days, started, deadline, seen, clock=time.monotonic) -> int:
    """给选中的会话补 `days` 天历史（[slack] backfill_days），返回本轮输出的事件数。

    增量轮只看游标之后的消息，所以装好后才勾选的会话没有历史。这里按会话从新往旧一页一页翻
    （conversations.history 的 latest 往前挪），带回复的消息顺带拉 thread；每翻一页就输出，
    进度记在 `state`（游标的 backfill）：`{"pos": 翻到哪}` 或 `{"done": 补过多少天}`。
    到 `deadline` 就停，下一轮接着翻：三个月的全部频道一轮拉不完，整轮回填会跑满超时、一条都存不下。
    把 backfill_days 调大，补过的会话会按新的天数重新翻一遍（重复的事件核心会去重）。"""
    floor = f"{(started - timedelta(days=days)).timestamp():.6f}"
    count = 0

    def out(c, m, reasons):
        nonlocal count
        key = (c["id"], m["ts"])
        if key in seen or m.get("subtype") in ("channel_join", "channel_leave"):
            return
        seen.add(key)
        count += 1
        emit({"type": "event", "event": to_event(m, c, me, team, slack.name, reasons)})

    for cid in backfill_pending(state, scopes, convs, days):
        c = convs[cid]
        why = "dm" if c.get("is_im") or c.get("is_mpim") else "all"
        progress = state.get(cid) or {}
        pos = progress.get("pos") or f"{started.timestamp():.6f}"
        while True:
            if clock() >= deadline:
                state[cid] = {"pos": pos}
                return count
            r = slack.api("conversations.history", channel=cid, latest=pos, oldest=floor, limit=200)
            if not r.get("ok"):
                # 读不了（被移出频道等）：连续 3 轮都这样就不再试，免得每轮白发一次请求
                failed = int(progress.get("failed") or 0) + 1
                state[cid] = {"done": days} if failed >= 3 else {"pos": pos, "failed": failed}
                break
            messages = r.get("messages") or []
            parents = [m for m in messages if m.get("reply_count")]
            threads = fetch_all(lambda m: slack.api("conversations.replies", channel=cid, ts=m["ts"], limit=200),
                                parents)
            for m in messages:
                out(c, m, {why})
            for t in threads:
                for x in (t.get("messages") or [])[1:] if t.get("ok") else []:
                    out(c, x, {why, "thread"})
            if not messages or not r.get("has_more"):
                state[cid] = {"done": days}
                break
            pos = min(messages, key=lambda m: float(m["ts"]))["ts"]
            state[cid] = {"pos": pos}
    return count


def prune_watched(watched, now):
    return {k: t for k, t in watched.items() if now - t < THREAD_LOOKBACK_DAYS * 86400}


def thread_ts_of(match):
    q = urllib.parse.urlparse(match.get("permalink", "")).query
    return urllib.parse.parse_qs(q).get("thread_ts", [None])[0]


def to_event(m, c, me, team, name_of, reasons):
    name, kind = name_kind(c, name_of)
    uid = m.get("user")
    tts = m.get("thread_ts")
    return {
        "id": f"{c['id']}:{m['ts']}",
        "conversation": {"id": c["id"], "name": name, "kind": kind},
        "ts": datetime.fromtimestamp(float(m["ts"]), timezone.utc).isoformat(),
        "actor": {"id": uid or m.get("bot_id"),
                  "name": name_of(uid) or m.get("username") or m.get("bot_id") or "unknown",
                  "is_me": uid == me},
        "text": with_files(readable(m.get("text") or attachment_text(m), name_of), m),
        "thread_id": f"{c['id']}:{tts}" if tts else None,
        "extra": {"team": team, "is_bot": bool(m.get("bot_id")) or m.get("subtype") == "bot_message",
                  "reasons": sorted(reasons), "reply_count": m.get("reply_count", 0),
                  **({"context_of": m["_context_of"]} if m.get("_context_of") else {})},
    }


def file_marks(m) -> str:
    """附件写进正文：[图片] / [图片 ×2] / [文件 名字]。原来不记，只发一张截图的消息存成空正文，
    秘书当成「没有文字内容」跳过了（2026-11-04）。"""
    files = [f for f in m.get("files") or [] if f.get("mode") != "tombstone"]
    images = sum(1 for f in files if str(f.get("mimetype") or "").startswith("image/"))
    marks = [f"[图片{f' ×{images}' if images > 1 else ''}]"] if images else []
    marks += [f"[文件 {f.get('name') or f.get('title') or '?'}]" for f in files
              if not str(f.get("mimetype") or "").startswith("image/")]
    return " ".join(marks)


def with_files(text, m) -> str:
    marks = file_marks(m)
    return f"{text}\n{marks}".strip() if marks else text


def attachment_text(m):
    """告警机器人（acme_prod_alert、dev-fire-alarm 等）的 text 是空的，内容在 attachments 里。"""
    parts = []
    for a in m.get("attachments") or []:
        parts += [a[k] for k in ("pretext", "title") if a.get(k)]
        if a.get("text") or a.get("fallback"):
            parts.append(a.get("text") or a.get("fallback"))
    return "\n".join(parts)


def readable(text, name_of):
    text = MENTION_RE.sub(lambda x: "@" + (name_of(x.group(1)) or x.group(1)), text or "")
    return SPECIAL_RE.sub(lambda x: "@" + (x.group("label") or x.group("word") or x.group("group")), text)


def has_new_replies(m, since):
    return bool(m.get("reply_count")) and float(m.get("latest_reply", 0)) >= since.timestamp()


def collect(slack, me, since, first_run, watched, scanned, convs, scopes, latest=None, skipped=None,
            context_todo=None, quick=False):
    """返回 {(会话ID, ts): (会话, 消息, 原因集合)}。

    只处理 `scopes` 里选中的会话；`watched` 记录我参与 / 被 @ 的 thread（只对 related 频道）。
    `scanned` 在多个 workspace 之间共享：企业版下私聊等会话是同一批，只扫一次。
    `latest`：会话最后一条消息的时间；早于 since 的会话本轮不拉历史（首轮除外），跳过的记进 `skipped`。
    增量轮本来就只拉 since 之后的消息、旧 thread 的新回复靠搜索和 watched，所以跳过不会少采。
    `context_todo`：上一轮没拉完的上下文请求（游标里带过来）；本轮拉不完的原地留下，由调用方写回游标。
    `quick`：get_unread 要的快速轮。只拉 users.counts 明确说 since 之后有新消息的会话；不搜索、
    不跟 thread、不拉上下文，这些留给定时的完整轮。
    """
    latest = latest or {}
    after = (since - timedelta(days=1)).strftime("%Y-%m-%d")

    def replies_of(t):
        return slack.api("conversations.replies", channel=t[0], ts=t[1], limit=200)

    hits = {}
    threads = defaultdict(set)
    selected = {cid: scope for cid, scope in scopes.items() if cid in convs}

    def keep(cid, c, m, why):
        hits.setdefault((cid, m["ts"]), (c, m, set()))[2].add(why)
        if m.get("thread_ts") and m["thread_ts"] != m["ts"]:
            threads[(cid, m["thread_ts"])].add(why)
        elif has_new_replies(m, since):
            threads[(cid, m["ts"])].add(why)

    oldest = f"{since.timestamp():.6f}"
    # 首轮回看 7 天找「旧 thread 里的新回复」；之后只看 since 之后的消息（否则每轮拉 7 天，
    # 迁移后选中 159 个频道时一轮会跑满 900 秒 poll 超时）
    lookback = f"{history_start(since, first_run).timestamp():.6f}"
    jobs = []
    for cid, scope in selected.items():
        if cid in scanned:
            continue
        scanned.add(cid)
        c = convs[cid]
        if quick and cid not in latest:
            continue                                     # 不知道有没有新消息的会话留给完整轮
        if not first_run and cid in latest and latest[cid] < since.timestamp():
            if skipped is not None:
                skipped.add(cid)
            continue
        if c.get("is_im") or c.get("is_mpim"):
            # 私聊 / 群私聊：选中就全部拉（scope related 也按 all 处理，避免漏私聊）
            jobs.append((cid, c, oldest, "dm"))
        elif scope == "all":
            jobs.append((cid, c, lookback, "all"))
        # related：不翻历史，由下面的搜索 + watched thread 负责（见模块说明）

    # 之前记下的、我参与过的 thread（只跟 related 频道）开头就知道，和拉历史、搜索同时跑：
    # Throttle 按接口限速，三段串行时一轮 50 秒，并行后取最慢的一段（2026-10-28）
    if quick:
        histories = fetch_all(lambda job: list(slack.paged("conversations.history", "messages", channel=job[0],
                                                            oldest=job[2], limit=200)), jobs)
        for (cid, c, _, kind), messages in zip(jobs, histories):
            for m in messages:
                if kind == "dm" or float(m["ts"]) >= since.timestamp():
                    hits.setdefault((cid, m["ts"]), (c, m, set()))[2].add(kind)
        return hits
    early = []
    for key in list(watched):
        cid, tts = key.split(":", 1)
        if selected.get(cid) == "related" and cid in convs and f"thread:{cid}:{tts}" not in scanned:
            scanned.add(f"thread:{cid}:{tts}")
            early.append((cid, tts))
    searches = (("mention", f"<@{me}> after:{after}"), ("mine", f"from:<@{me}> after:{after}"))
    with ThreadPoolExecutor(max_workers=2) as stage:
        early_job = stage.submit(fetch_all, replies_of, early)
        search_job = stage.submit(lambda: [(why, list(slack.search(q))) for why, q in searches])
        # 拉历史并发跑（总速率由共享 Throttle 控制）；结果按原顺序在主线程里处理
        histories = fetch_all(lambda job: list(slack.paged("conversations.history", "messages", channel=job[0],
                                                            oldest=job[2], limit=200)), jobs)
        early_results, found = early_job.result(), search_job.result()
    for (cid, c, _, kind), messages in zip(jobs, histories):
        for m in messages:
            if kind == "dm":
                keep(cid, c, m, "dm")
            elif float(m["ts"]) >= since.timestamp():
                keep(cid, c, m, "all")
            elif has_new_replies(m, since):
                threads[(cid, m["ts"])].add("all")

    # 搜索：@我 不限频道（没勾选的频道由核心决定留不留）；我发的只要 related 频道。
    # 企业版搜索结果不稳定，all 频道和私聊仍逐个拉历史兜底；thread 只跟 related 频道
    for why, matches in found:
        for m in matches:                                # 每个 workspace 各搜一次，重复的由 seen 去掉
            if float(m["ts"]) < since.timestamp():
                continue
            cid = m["channel"]["id"]
            if why == "mine" and selected.get(cid) != "related":
                continue
            c = convs.get(cid) or m["channel"]
            hits.setdefault((cid, m["ts"]), (c, m, set()))[2].add(why)
            if selected.get(cid) == "related":
                threads[(cid, thread_ts_of(m) or m["ts"])].add(why)

    for cid, tts in early:
        threads[(cid, tts)].add("watched")
    for (cid, tts), why in threads.items():
        if selected.get(cid) == "related" and why & {"mine", "mention"}:
            watched[f"{cid}:{tts}"] = time.time()

    todo = []
    for (cid, tts), why in threads.items():
        if f"thread:{cid}:{tts}" in scanned:
            continue                                     # 另一个 workspace 已经拉过（或上面已经提前拉了）
        scanned.add(f"thread:{cid}:{tts}")
        todo.append((cid, tts))
    results = fetch_all(replies_of, todo)
    fetched = list(zip(early, early_results)) + list(zip(todo, results))
    pulled = {}                                      # 本轮拉到的 thread → 消息（给上下文标锚点用）
    for (cid, tts), r in fetched:
        why = threads[(cid, tts)]
        replies = r.get("messages", []) if r.get("ok") else []
        pulled[(cid, tts)] = replies
        if not any(float(x["ts"]) >= since.timestamp() for x in replies):
            continue
        c = convs.get(cid) or {"id": cid}
        for x in replies:
            hits.setdefault((cid, x["ts"]), (c, x, set()))[2].update(why | {"thread"})
    add_context(slack, me, hits, selected, convs, scanned, pulled,
                context_todo if context_todo is not None else [])
    return hits


def thread_key(cid, m):
    """命中所在 thread 的 key；搜索结果里 thread 回复的 thread_ts 只在 permalink 里。"""
    return cid, m.get("thread_ts") or thread_ts_of(m) or m["ts"]


def is_anchor(m, me):
    """消息本身是我发的或 @ 了我（reasons 不能用：thread 里的回复会继承整个 thread 的 mention / mine）。"""
    return m.get("user") == me or f"<@{me}" in (m.get("text") or "")


def context_requests(hits, me, selected, pulled):
    """本轮命中里要带上下文的：「与我相关」频道里 @我 / 我发的，没勾选频道里 @我 的（私聊、全部频道不用）。
    「与我相关」频道的 thread 上面已经拉过（pulled 里有），只差不在 thread 里的要拉前后几条。"""
    out = []
    for (cid, ts), (c, m, _) in hits.items():
        scope = selected.get(cid)
        if scope == "all" or c.get("is_im") or c.get("is_mpim") or not is_anchor(m, me):
            continue
        key = thread_key(cid, m)
        channel = {k: c[k] for k in ("id", "name", "is_private") if k in c}
        req = {"channel": channel, "ts": ts, "tts": key[1], "anchor": f"{cid}:{ts}"}
        if scope == "related" and key in pulled:
            if len(pulled[key]) <= 1:                # 拉过了，但只有它自己：不在 thread 里
                out.append({**req, "kind": "window"})
            else:
                out.append({**req, "kind": "mark"})  # thread 已拉下来，只差标上锚点
        else:
            out.append({**req, "kind": "thread"})
    return out


def window_around(slack, cid, ts, each=CONTEXT_EACH, span=CONTEXT_SPAN):
    t = float(ts)
    r = slack.api("conversations.history", channel=cid, oldest=f"{t - span:.6f}", latest=f"{t + span:.6f}",
                  inclusive="true", limit=200)
    msgs = sorted(r.get("messages", []) if r.get("ok") else [], key=lambda m: float(m["ts"]))
    return [m for m in msgs if float(m["ts"]) < t][-each:] + [m for m in msgs if float(m["ts"]) > t][:each]


def add_context(slack, me, hits, selected, convs, scanned, pulled, todo, budget=CONTEXT_FETCHES):
    """给命中带上上下文，结果直接写进 hits（上下文消息带 `_context_of`）。`todo` 进来时是上一轮留下的请求，
    出去时是本轮没拉完的（请求数超过 budget）。"""
    def put(cid, c, msgs, anchor):
        for x in msgs:
            c0, m0, why = hits.setdefault((cid, x["ts"]), (c, x, set()))
            if f"{cid}:{x['ts']}" == anchor:
                continue
            # 同 thread 里别的命中（含我自己的回复）也标上锚点：没勾选的频道里，核心靠它留下我的回复，
            # 「待我回复」才知道已经回过；它们本身 @我 / 我发的，核心照样会先按自己的规则放行
            why.add("context")
            hits[(cid, x["ts"])] = (c0, {**m0, "_context_of": anchor}, why)

    queue = list(todo) + context_requests(hits, me, selected, pulled)
    todo.clear()
    done = set()
    stale = time.time() - THREAD_LOOKBACK_DAYS * 86400
    for req in queue:
        cid, kind = req["channel"]["id"], req["kind"]
        if float(req["ts"]) < stale:
            continue                                 # 积压太久的（比如连续多轮都拉不完）就不补了
        c = convs.get(cid) or req["channel"]
        if kind == "mark":
            put(cid, c, pulled.get((cid, req["tts"]), []), req["anchor"])
            continue
        tag = f"context:{cid}:{req['tts'] if kind == 'thread' else req['ts']}"
        if tag in scanned or tag in done:
            continue                                 # 同一 thread 多个命中 / 另一个 workspace 已经拉过
        if budget <= 0:
            todo.append(req)
            continue
        budget -= 1
        done.add(tag)
        if kind == "thread":
            r = slack.api("conversations.replies", channel=cid, ts=req["tts"], limit=200)
            msgs = r.get("messages", []) if r.get("ok") else []
            if len(msgs) > 1:
                put(cid, c, msgs, req["anchor"])
                continue
            if budget <= 0:                          # 不在 thread 里，改拉前后几条（下一轮再拉）
                todo.append({**req, "kind": "window"})
                continue
            budget -= 1
        put(cid, c, window_around(slack, cid, req["ts"]), req["anchor"])
    scanned.update(done)


NETWORK_ERRORS = (urllib.error.URLError, TimeoutError, ConnectionError)


def main():
    try:
        run()
    except NETWORK_ERRORS as e:
        # 断网 / 超时：报一条错误，不输出游标，下一轮从原位置重试（已输出的事件核心照常去重入库）
        emit({"type": "error", "message": f"网络不可用：{e}"})
        sys.exit(1)
    except RateLimited as e:          # 同上：不推进游标，下一轮重试
        emit({"type": "error", "message": f"Slack 限流：{e}"})
        sys.exit(1)
    except StaleToken as e:           # 快速轮没验证缓存的 token：报错退出，完整轮会重新取
        emit({"type": "error", "message": str(e)})
        sys.exit(1)


class StaleToken(Exception):
    pass


def run():
    begun = time.monotonic()
    cursor = json.loads(os.environ.get("MEMLOG_CURSOR") or "null") or {}
    started = datetime.now(timezone.utc)
    since = since_for(started, cursor)
    scopes = load_scopes()
    # 快速轮（get_unread 现查）：缓存的 token 不先验证（省一次 auth.test）、不限速（总共只有几次请求）、
    # 不交游标。还没跑过完整轮就没什么可快的，照常跑完整轮
    quick = os.environ.get("MEMLOG_QUICK") == "1" and bool(cursor.get("last_run")) and BACKFILL_DAYS <= 0
    try:
        cookie = d_cookie()
        only = configured_workspaces()
        tokens = (load_cached_tokens(only) if quick else None) or get_tokens(cookie, only)
    except AuthError as e:
        emit({"type": "error", "message": str(e)})
        emit({"type": "alert", "key": "auth",
              "message": "Slack 采集已停，请重新登录 Slack 桌面端；在此之前可让 agent 用 Slack MCP 实时查"})
        sys.exit(1)
    except NoWorkspace as e:          # 配置写错了，不是登录问题：不报「请重新登录」
        emit({"type": "error", "message": f"{e}，检查 config.toml 的 [slack] workspaces"})
        sys.exit(1)

    first_run = not cursor.get("last_run") or BACKFILL_DAYS > 0
    watched = prune_watched(cursor.get("watched", {}), time.time())
    context_todo = list(cursor.get("context_todo") or [])
    seen, scanned, users, throttle = set(), set(), load_users_cache(), Throttle()
    if quick:
        throttle.DEFAULT_GAP = 0.0
    stats, latest, skipped = CallStats(), {}, set()
    reported: set[str] = set()
    # 补历史最晚到整轮超时的六成为止：最后一页可能还要拉上百个 thread，留出余量，别被核心杀掉丢了游标
    history = {"days": 0.0 if quick else configured_backfill_days(), "state": dict(cursor.get("backfill") or {}),
               "until": begun + 0.6 * float(os.environ.get("MEMLOG_TIMEOUT") or 600)}
    try:
        _collect_all(tokens, cookie, started, since, scopes, first_run, watched,
                     seen, scanned, users, throttle, stats, latest, skipped, reported, context_todo, quick=quick,
                     history=history)
    finally:
        print(stats.summary(workspaces=len(tokens), selected=len(scopes), skipped=len(skipped), events=len(seen),
                            context_left=len(context_todo), **({"quick": 1} if quick else {})),
              file=sys.stderr, flush=True)


def _setup(slack):
    """一个 workspace 开头的三次请求（我是谁、有哪些会话、各会话的最新 / 已读时间）同时发：
    互不依赖，串行要约 2.8 秒，并行约 1.1 秒。"""
    def conversations():
        return {c["id"]: c for c in slack.paged(
            "users.conversations", "channels",
            types="public_channel,private_channel,mpim,im", exclude_archived="true", limit=200)}
    with ThreadPoolExecutor(max_workers=3) as pool:
        jobs = [pool.submit(slack.api, "auth.test"), pool.submit(conversations), pool.submit(fetch_counts, slack)]
        return [j.result() for j in jobs]


def _collect_all(tokens, cookie, started, since, scopes, first_run, watched,
                 seen, scanned, users, throttle, stats, latest, skipped, reported, context_todo, quick=False,
                 history=None):
    # 先把所有 workspace 的会话和最后消息时间都拿到：企业版私聊在几个 workspace 间共享，
    # 第一个 workspace 扫到的私聊，它的 latest 可能只出现在后面的 workspace 里
    spaces, read = [], {}
    for token in tokens:
        slack = Slack(token, cookie, users=users, throttle=throttle, stats=stats)
        auth, convs, counts = _setup(slack)
        if quick and not auth.get("ok"):           # 完整轮的 token 在 get_tokens 里验证过了
            raise StaleToken(f"Slack token 失效（{auth.get('error')}），等下一个完整轮重新取")
        for cid, ts in latest_by_conversation(slack, counts).items():
            latest[cid] = max(ts, latest.get(cid, 0.0))
        merge_read_state(read, read_state(counts))
        spaces.append((slack, auth, convs))
    if read:
        # 已读位置先交出去：后面拉消息时断网，这份照样留下。接口没给（出错）时不交，保留上一轮的
        emit({"type": "meta", "key": "read", "value": {"at": started.isoformat(), "conversations": read}})
    for slack, auth, convs in spaces:
        if not quick:
            warm_dm_names(slack, convs)
            for cid, c in convs.items():
                if cid in reported:
                    continue
                reported.add(cid)
                emit({"type": "conversation", "conversation": conversation_of(c, slack.name)})
        for (cid, ts), (c, m, reasons) in collect(slack, auth["user_id"], since, first_run, watched, scanned, convs,
                                                  scopes, latest, skipped, context_todo, quick=quick).items():
            if (cid, ts) in seen or m.get("subtype") in ("channel_join", "channel_leave"):
                continue   # 企业版下私聊在多个 workspace 间共享
            seen.add((cid, ts))
            emit({"type": "event", "event": to_event(m, c, auth["user_id"], auth["team"], slack.name, reasons)})
    state = (history or {}).get("state") or {}
    if history and history["days"] > 0:
        deadline = min(time.monotonic() + BACKFILL_SECONDS, history["until"])
        added = sum(backfill(slack, auth["user_id"], auth["team"], convs, scopes, state, history["days"],
                             started, deadline, seen) for slack, auth, convs in spaces)
        left = {cid for _, _, convs in spaces for cid in backfill_pending(state, scopes, convs, history["days"])}
        if added or left:
            print(f"[slack] 补历史 {added} 条，还有 {len(left)} 个会话没补完", file=sys.stderr, flush=True)
    save_users_cache(users)
    if not quick:                                  # 快速轮不交游标：下一个完整轮照常从原位置采
        emit({"type": "cursor", "value": {"last_run": started.isoformat(), "watched": watched,
                                          "context_todo": context_todo, **({"backfill": state} if state else {})}})


if __name__ == "__main__":
    main()
