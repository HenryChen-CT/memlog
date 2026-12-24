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
- Thread 采集机制（2026-12-16，B + C + D 组合）：
  - **B（全 scope 活跃 thread 追踪表 `watched`）**：覆盖 `all` / `related` / DM / Group DM。我发的消息、
    `@` 我的消息（含 `reply_count=0`，候选期 48h）以及 `all` / DM / Group DM 中已有回复的 thread
    （含 `backfill` 补到的近 7 天 thread）都记入 `watched`；按最后活跃时间分级轮询（24h 内每轮、
    1–3 天每 1h、3–7 天每 4h），上限 `WATCHED_MAX` 条、单轮上限 `WATCHED_POLL_LIMIT` 次；
    `conversations.replies` 支持翻页，不截断 200+ 回复的长 thread。
  - **C（`all` 频道单页探针 + 解耦 `users.counts` 跳过）**：`users.counts.latest < since` 只跳过主消息
    增量拉取，不阻断 `watched` 检查；对非 DM 的 `all` 频道，活跃但本轮不足 `PROBE_LIMIT` 条时顺手拉最近
    `PROBE_LIMIT` 条单页（绝不翻页），安静频道按 `PROBE_INTERVAL`（60m）冷却低频探 1 页，发现旧父消息
    的 `latest_reply` 更新。
  - **D（`search.messages` `is:thread` 辅助）**：每 workspace 每轮 1 页 `is:thread after:<yesterday>`，
    发现 `all` 频道里超老父消息的新回复并转入 `watched`。
"""
import hashlib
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
from images import SlackImageProcessor  # noqa: E402  会把仓库根目录加进 sys.path
from slack_api import AuthError, NoWorkspace, RateLimited, call, d_cookie, download_file, workspace_tokens  # noqa: E402
from memlog.fsutil import replace_file  # noqa: E402

THREAD_LOOKBACK_DAYS = 7
CANDIDATE_HOURS = 48        # 0 回复的候选父消息（我发的 / @我 / DM）保留多久等待首条回复
WATCHED_MAX = 200           # watched 活跃 thread 追踪表上限（优先保留与我相关和最近活跃的）
WATCHED_POLL_LIMIT = 30     # 单轮最多主动轮询多少条 watched thread，超额按最久未查留给下一轮
WATCHED_TIERS = (           # 按距最后活跃时间分级轮询：(活跃窗口秒数, 最小轮询间隔秒数)
    (24 * 3600, 0),         # 24h 内：每轮查
    (3 * 86400, 3600),      # 1–3 天：每 1 小时查一次
    (7 * 86400, 4 * 3600),  # 3–7 天：每 4 小时查一次
)
PROBE_LIMIT = 50            # all 频道单页 thread 探针拉最近多少条主消息（绝不翻页）
PROBE_INTERVAL = 3600       # 安静的 all 频道每隔多久做一次单页探针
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
MAX_CATCHUP_HOURS = float(os.environ.get("MEMLOG_SLACK_CATCHUP_HOURS") or 24)
PARTIAL_EXIT = 75
SCOPES = ("all", "related")

# 自适应定向增量（v2 partial_refresh）参数：
# - 活跃目标状态单独落在 state/slack/adaptive.json（按 workspace team_id 隔离），不推进全局游标。
# - 轻量首次探测依赖已有授权接口 users.counts（每 workspace 1 次调用），只覆盖主时间线最新消息与未读计数；
#   不覆盖老消息的 thread 回复（静默 thread / 老父消息编辑由完整轮兜底）。
# - 静默/休息降频：按活跃窗口分级冷却，同时受单轮预算与 429 退避优先约束。
ADAPTIVE_ACTIVE_WINDOW = 2 * 3600       # 2 小时内有变化的会话/线程视为活跃目标
ADAPTIVE_WARM_WINDOW = 12 * 3600        # 2–12 小时无新变化转入静默降频，超过则冷却退出局部追踪
ADAPTIVE_ACTIVE_COOLDOWN = 60           # 活跃目标最小定向检查间隔（秒）
ADAPTIVE_WARM_COOLDOWN = 300            # 静默降频目标最小定向检查间隔（秒）
ADAPTIVE_QUIET_MULTIPLIER = 3           # 休息时间内定向冷却乘数
ADAPTIVE_MAX_CHANNELS = 10              # 单轮局部增量最多拉取多少个活跃频道/私聊
ADAPTIVE_MAX_THREADS = 10               # 单轮局部增量最多拉取多少条活跃 thread
ADAPTIVE_MAX_REQUESTS = 24              # 单轮局部增量硬请求上限（含 users.counts / history / replies）
ADAPTIVE_HISTORY_LIMIT = 50             # 局部增量每频道最多拉最近 1 页（不翻多页，防放大）
ADAPTIVE_OVERLAP_SECONDS = 300          # 局部增量回看重叠 5 分钟，降低漏掉短时编辑/乱序消息概率
ADAPTIVE_RATE_LIMIT_BACKOFF = 300       # 命中 429 / RateLimited 后局部增量全局退避（秒），交由完整轮兜底
ADAPTIVE_MAX_TARGETS_PER_WS = 64        # 每个 workspace 最多保留多少活跃目标记录
ADAPTIVE_EDIT_LOOKBACK_PAGES = 1        # 局部增量只看单页最新历史；超过窗口的旧消息编辑由完整轮兜底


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

    def download(self, url, *, max_bytes=15 << 20, timeout=15.0):
        return download_file(url, self.token, self.cookie, max_bytes=max_bytes, timeout=timeout)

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
    if state:
        home = Path(state).parent
    else:
        from memlog import paths
        home = paths.home()
    try:
        value = tomllib.loads((home / "config.toml").read_text(encoding="utf-8-sig")).get("slack", {}).get("workspaces")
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
    replace_file(tmp, path)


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
    if sys.platform == "win32":
        with open(tmp, "w", encoding="utf-8") as f:
            json.dump({"only": sorted(only or []), "tokens": tokens}, f)
    else:
        fd = os.open(tmp, os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o600)
        with os.fdopen(fd, "w", encoding="utf-8") as f:
            json.dump({"only": sorted(only or []), "tokens": tokens}, f)
    replace_file(tmp, path)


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
    if state:
        home = Path(state).parent
    else:
        from memlog import paths
        home = paths.home()
    try:
        value = tomllib.loads((home / "config.toml").read_text(encoding="utf-8-sig")).get("slack", {}).get("backfill_days")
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


def catchup_window(started, cursor, backfill_days=None, max_hours: float = MAX_CATCHUP_HOURS):
    """计算本轮采样的 (since, window_end, more)。

    长时间休眠（如跨周末 / 多天）后，last_run 距 started 很远：如果一轮拉全部几天，
    conversations.history + thread 极易撞满超时、游标无法推进。按 max_hours 分块逐步追赶，
    每块推进游标到 window_end，并由调用方以 PARTIAL_EXIT(75) 交回核心在 30 秒后接续下一块。
    """
    since = since_for(started, cursor, backfill_days)
    days = BACKFILL_DAYS if backfill_days is None else backfill_days
    last = (cursor or {}).get("last_run")
    if days > 0 or not last or max_hours <= 0:
        return since, started, False
    last_dt = datetime.fromisoformat(last)
    if last_dt.tzinfo is None:
        last_dt = last_dt.replace(tzinfo=timezone.utc)
    span = started - last_dt
    step = timedelta(hours=max_hours)
    if span > step:
        return since, last_dt + step, True
    return since, started, False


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


def backfill(slack, me, team, convs, scopes, state, days, started, deadline, seen, clock=time.monotonic,
             watched=None, team_id=None, image_processor=None) -> int:
    """给选中的会话补 `days` 天历史（[slack] backfill_days），返回本轮输出的事件数。

    增量轮只看游标之后的消息，所以装好后才勾选的会话没有历史。这里按会话从新往旧一页一页翻
    （conversations.history 的 latest 往前挪），带回复的消息顺带拉 thread；每翻一页就输出，
    进度记在 `state`（游标的 backfill）：`{"pos": 翻到哪}` 或 `{"done": 补过多少天}`。
    到 `deadline` 就停，下一轮接着翻：三个月的全部频道一轮拉不完，整轮回填会跑满超时、一条都存不下。
    把 backfill_days 调大，补过的会话会按新的天数重新翻一遍（重复的事件核心会去重）。"""
    floor = f"{(started - timedelta(days=days)).timestamp():.6f}"
    watch_floor = started.timestamp() - THREAD_LOOKBACK_DAYS * 86400
    count = 0

    def out(c, m, reasons):
        nonlocal count
        key = (c["id"], m["ts"])
        if key in seen or m.get("subtype") in ("channel_join", "channel_leave"):
            return
        seen.add(key)
        count += 1
        emit({"type": "event", "event": to_event(
            m, c, me, team, slack.name, reasons, team_id=team_id,
            image_processor=image_processor, downloader=getattr(slack, "download", None))})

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
            threads = fetch_all(lambda m: fetch_replies(slack, cid, m["ts"]), parents)
            for m in messages:
                out(c, m, {why})
            for parent, t in zip(parents, threads):
                msgs = (t.get("messages") or []) if t.get("ok") else []
                for x in msgs[1:]:
                    out(c, x, {why, "thread"})
                if watched is not None:
                    last_at = max((_ts(x.get("ts")) for x in msgs),
                                  default=_ts(parent.get("latest_reply")) or _ts(parent["ts"]))
                    if last_at >= watch_floor:
                        touch_watched(watched, cid, parent["ts"], at=last_at,
                                      mine=is_anchor(parent, me) or any(is_anchor(x, me) for x in msgs),
                                      replies=max(int(parent.get("reply_count") or 0), max(0, len(msgs) - 1)),
                                      checked=started.timestamp())
            if not messages or not r.get("has_more"):
                state[cid] = {"done": days}
                break
            pos = min(messages, key=lambda m: float(m["ts"]))["ts"]
            state[cid] = {"pos": pos}
    return count


def fetch_replies(slack, cid, ts) -> dict:
    """拉取单个 thread 的全部消息（自动翻页，避免 200+ 回复的长 thread 被截断）。"""
    messages, cursor = [], ""
    while True:
        params = {"channel": cid, "ts": ts, "limit": 200}
        if cursor:
            params["cursor"] = cursor
        r = slack.api("conversations.replies", **params)
        if not r.get("ok"):
            return {"ok": True, "messages": messages} if messages else r
        messages.extend(r.get("messages") or [])
        cursor = (r.get("response_metadata") or {}).get("next_cursor") or ""
        if not cursor or not r.get("has_more"):
            return {"ok": True, "messages": messages}


def normalize_watched(raw) -> dict[str, dict]:
    """兼容旧游标格式 `{key: float_ts}` → `{key: {"at", "checked", "mine", "replies"}}`。"""
    out = {}
    if not isinstance(raw, dict):
        return out
    for k, v in raw.items():
        if isinstance(v, (int, float)):
            out[str(k)] = {"at": float(v), "checked": 0.0, "mine": True, "replies": 1}
        elif isinstance(v, dict):
            at = _ts(v.get("at"))
            if at > 0:
                out[str(k)] = {
                    "at": at,
                    "checked": _ts(v.get("checked")),
                    "mine": bool(v.get("mine")),
                    "replies": int(v.get("replies") or 0),
                }
    return out


def prune_watched(watched, now, limit=WATCHED_MAX) -> dict[str, dict]:
    """清理过期的追踪项（0 回复候选保留 CANDIDATE_HOURS，有回复保留 THREAD_LOOKBACK_DAYS）并按优先级截断上限。"""
    norm = normalize_watched(watched)
    kept = {}
    for k, entry in norm.items():
        ttl = THREAD_LOOKBACK_DAYS * 86400 if entry["replies"] > 0 else CANDIDATE_HOURS * 3600
        if now - entry["at"] < ttl:
            kept[k] = entry
    if len(kept) <= limit:
        return kept
    # 优先保留与我相关的，其次按最后活跃时间从新到旧
    ranked = sorted(kept.items(), key=lambda kv: (kv[1]["mine"], kv[1]["at"]), reverse=True)
    return dict(ranked[:limit])


def touch_watched(watched: dict, cid: str, tts: str, *, at: float, mine: bool = False,
                  replies: int = 0, checked: float | None = None) -> None:
    """新增或更新一条活跃 thread 追踪记录。"""
    key = f"{cid}:{tts}"
    prev = watched.get(key)
    if isinstance(prev, (int, float)):
        prev = {"at": float(prev), "checked": 0.0, "mine": True, "replies": 1}
    if prev:
        entry = {
            "at": max(prev["at"], float(at)),
            "checked": max(prev["checked"], float(checked)) if checked is not None else prev["checked"],
            "mine": prev["mine"] or bool(mine),
            "replies": max(prev["replies"], int(replies)),
        }
    else:
        entry = {
            "at": float(at),
            "checked": float(checked) if checked is not None else 0.0,
            "mine": bool(mine),
            "replies": int(replies),
        }
    watched[key] = entry


def due_watched(watched: dict, now: float, selected: dict, convs: dict, scanned: set,
                limit: int = WATCHED_POLL_LIMIT) -> list[tuple[str, str]]:
    """挑出本轮到期该轮询的 watched thread（全 scope：all / related / DM / Group DM），
    按衰减分级过滤、最久未查优先，单轮最多 limit 条。"""
    candidates = []
    for key, raw in watched.items():
        if ":" not in key:
            continue
        cid, tts = key.split(":", 1)
        if cid not in selected or cid not in convs or f"thread:{cid}:{tts}" in scanned:
            continue
        entry = raw if isinstance(raw, dict) else {"at": float(raw), "checked": 0.0, "mine": True, "replies": 1}
        age = max(0.0, now - entry["at"])
        interval = WATCHED_TIERS[-1][1]
        for window, step in WATCHED_TIERS:
            if age <= window:
                interval = step
                break
        if now - entry["checked"] < interval:
            continue
        # 与我相关且最久未查的优先
        candidates.append((0 if entry["mine"] else 1, entry["checked"], cid, tts))
    candidates.sort()
    chosen = [(cid, tts) for _, _, cid, tts in candidates[:limit]]
    for cid, tts in chosen:
        scanned.add(f"thread:{cid}:{tts}")
    return chosen


def prune_probed(probed, now) -> dict[str, float]:
    """清理过期的单页探针时间记录（保留最近 7 天，避免已删频道无限堆积）。"""
    if not isinstance(probed, dict):
        return {}
    return {str(k): float(v) for k, v in probed.items()
            if isinstance(v, (int, float)) and now - float(v) < THREAD_LOOKBACK_DAYS * 86400}


def thread_ts_of(match):
    q = urllib.parse.urlparse(match.get("permalink", "")).query
    return urllib.parse.parse_qs(q).get("thread_ts", [None])[0]


def to_event(m, c, me, team, name_of, reasons, team_id=None, image_processor=None, downloader=None):
    name, kind = name_kind(c, name_of)
    uid = m.get("user")
    tts = m.get("thread_ts")
    body = readable(m.get("text") or attachment_text(m), name_of)
    attachments: list[dict] = []
    if image_processor is not None:
        attachments, marks = image_processor.process_message(m, downloader=downloader)
        text = "\n".join([*( [body] if body else [] ), *marks]) if marks else body
    else:
        attachments = _image_attachments(m)
        text = with_files(body, m)
    return {
        "id": f"{c['id']}:{m['ts']}",
        "conversation": {"id": c["id"], "name": name, "kind": kind},
        "ts": datetime.fromtimestamp(float(m["ts"]), timezone.utc).isoformat(),
        "actor": {"id": uid or m.get("bot_id"),
                  "name": name_of(uid) or m.get("username") or m.get("bot_id") or "unknown",
                  "is_me": uid == me},
        "text": text,
        "thread_id": f"{c['id']}:{tts}" if tts else None,
        **({"attachments": attachments} if attachments else {}),
        "extra": {"team": team, **({"team_id": team_id} if team_id else {}),
                  "is_bot": bool(m.get("bot_id")) or m.get("subtype") == "bot_message",
                  "reasons": sorted(reasons), "reply_count": m.get("reply_count", 0),
                  **({"context_of": m["_context_of"]} if m.get("_context_of") else {})},
    }


def _image_attachments(m) -> list[dict]:
    files = [f for f in m.get("files") or [] if isinstance(f, dict) and f.get("mode") != "tombstone"]
    out = []
    for f in files:
        if not str(f.get("mimetype") or "").lower().startswith("image/"):
            continue
        att: dict = {"type": "image"}
        if f.get("id"):
            att["file_id"] = str(f["id"])
        fname = f.get("name") or f.get("title")
        if fname:
            att["filename"] = str(fname)
        if f.get("mimetype"):
            att["mimetype"] = str(f["mimetype"])
        w = f.get("original_w") or f.get("width")
        h = f.get("original_h") or f.get("height")
        if w:
            att["width"] = int(w)
        if h:
            att["height"] = int(h)
        if f.get("size"):
            att["filesize"] = int(f["size"])
        out.append(att)
    return out


def file_marks(m) -> str:
    """附件写进正文：每张图独立占一个 `[图片]`（不再合并成 `[图片 ×N]`），非图片文件写 `[文件 名字]`。"""
    files = [f for f in m.get("files") or [] if isinstance(f, dict) and f.get("mode") != "tombstone"]
    marks = []
    for f in files:
        if str(f.get("mimetype") or "").lower().startswith("image/"):
            marks.append("[图片]")
        else:
            marks.append(f"[文件 {f.get('name') or f.get('title') or '?'}]")
    return "\n".join(marks)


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
            context_todo=None, quick=False, probed=None, now=None, until=None):
    """返回 {(会话ID, ts): (会话, 消息, 原因集合)}。

    只处理 `scopes` 里选中的会话；`watched` 是全 scope（all / related / DM / Group DM）的活跃 thread
    追踪表（见模块说明）。`probed` 记录安静的 all 频道上次单页探针时间，避免每轮重探。
    `scanned` 在多个 workspace 之间共享：企业版下私聊等会话是同一批，只扫一次。
    `latest`：会话最后一条消息的时间；早于 since 的会话跳过主消息增量拉取（记进 `skipped`），
    但**不跳过**该会话在 `watched` 中的活跃 thread，且安静的 all 频道会按冷却做单页探针。
    `context_todo`：上一轮没拉完的上下文请求（游标里带过来）；本轮拉不完的原地留下，由调用方写回游标。
    `quick`：get_unread 要的快速轮。只拉 users.counts 明确说 since 之后有新消息的会话；不搜索、
    不跟 thread、不拉上下文，这些留给定时的完整轮。
    """
    latest = latest or {}
    probed = probed if probed is not None else {}
    now = time.time() if now is None else float(now)
    after = (since - timedelta(days=1)).strftime("%Y-%m-%d")

    def replies_of(t):
        return fetch_replies(slack, t[0], t[1])

    hits = {}
    threads = defaultdict(set)
    selected = {cid: scope for cid, scope in scopes.items() if cid in convs}

    def keep(cid, c, m, why):
        hits.setdefault((cid, m["ts"]), (c, m, set()))[2].add(why)
        if m.get("thread_ts") and m["thread_ts"] != m["ts"]:
            threads[(cid, m["thread_ts"])].add(why)
        elif has_new_replies(m, since):
            threads[(cid, m["ts"])].add(why)

    def track_history_msg(cid, c, m, kind):
        """把历史里的父消息 / 活跃 thread 写入全 scope 追踪表 watched。"""
        is_reply = bool(m.get("thread_ts") and m["thread_ts"] != m["ts"])
        if is_reply:
            touch_watched(watched, cid, m["thread_ts"], at=_ts(m["ts"]),
                          mine=is_anchor(m, me), replies=1)
            return
        rc = int(m.get("reply_count") or 0)
        if rc > 0:
            at = max(_ts(m.get("latest_reply")), _ts(m["ts"]))
            touch_watched(watched, cid, m["ts"], at=at, mine=is_anchor(m, me), replies=rc)
        elif kind == "dm" or is_anchor(m, me):
            # 0 回复的候选父消息（私聊/群私聊的全部消息，或 all 频道里我发/@我的消息）保留 48h 等首条回复
            touch_watched(watched, cid, m["ts"], at=_ts(m["ts"]), mine=is_anchor(m, me), replies=0)

    oldest = f"{since.timestamp():.6f}"
    latest_param = f"{until.timestamp():.6f}" if until is not None else None
    # 首轮回看 7 天找「旧 thread 里的新回复」；之后只看 since 之后的消息（否则每轮拉 7 天，
    # 迁移后选中 159 个频道时一轮会跑满 900 秒 poll 超时）
    lookback = f"{history_start(since, first_run).timestamp():.6f}"
    jobs, probe_cids = [], []
    has_all_channel = False
    for cid, scope in selected.items():
        if cid in scanned:
            continue
        scanned.add(cid)
        c = convs[cid]
        is_dm = bool(c.get("is_im") or c.get("is_mpim"))
        if not is_dm and scope == "all":
            has_all_channel = True
        if quick and cid not in latest:
            continue                                     # 不知道有没有新消息的会话留给完整轮
        if not first_run and cid in latest and latest[cid] < since.timestamp():
            if skipped is not None:
                skipped.add(cid)
            if not quick and not is_dm and scope == "all" and now - probed.get(cid, 0.0) >= PROBE_INTERVAL:
                probe_cids.append(cid)                   # 安静的 all 频道按冷却做单页探针，发现旧 thread 新回复
            continue
        if is_dm:
            # 私聊 / 群私聊：选中就全部拉（scope related 也按 all 处理，避免漏私聊）
            jobs.append((cid, c, oldest, "dm"))
        elif scope == "all":
            jobs.append((cid, c, lookback, "all"))
        # related：不翻历史，由下面的搜索 + watched thread 负责（见模块说明）

    def _history_params(job):
        p = {"channel": job[0], "oldest": job[2], "limit": 200}
        if latest_param is not None:
            p["latest"] = latest_param
        return p

    if quick:
        histories = fetch_all(lambda job: list(slack.paged("conversations.history", "messages", **_history_params(job))), jobs)
        for (cid, c, _, kind), messages in zip(jobs, histories):
            for m in messages:
                if kind == "dm" or float(m["ts"]) >= since.timestamp():
                    hits.setdefault((cid, m["ts"]), (c, m, set()))[2].add(kind)
        return hits

    # 到期该查的 watched thread（全 scope）和搜索、拉历史同时跑：
    # Throttle 按接口限速，三段串行时一轮 50 秒，并行后取最慢的一段（2026-10-28）
    early = due_watched(watched, now, selected, convs, scanned)
    before_clause = f" before:{(until + timedelta(days=1)).strftime('%Y-%m-%d')}" if until is not None else ""
    searches = [("mention", f"<@{me}> after:{after}{before_clause}", 10),
                ("mine", f"from:<@{me}> after:{after}{before_clause}", 10)]
    if has_all_channel:
        searches.append(("thread_hint", f"is:thread after:{after}{before_clause}", 1))

    def run_searches():
        return [(why, list(slack.search(q) if pages == 10 else slack.search(q, max_pages=pages)))
                for why, q, pages in searches]

    with ThreadPoolExecutor(max_workers=2) as stage:
        early_job = stage.submit(fetch_all, replies_of, early)
        search_job = stage.submit(run_searches)
        # 拉历史并发跑（总速率由共享 Throttle 控制）；结果按原顺序在主线程里处理
        histories = fetch_all(lambda job: list(slack.paged("conversations.history", "messages", **_history_params(job))), jobs)
        early_results, found = early_job.result(), search_job.result()

    for (cid, c, _, kind), messages in zip(jobs, histories):
        for m in messages:
            if kind == "dm":
                keep(cid, c, m, "dm")
                track_history_msg(cid, c, m, "dm")
            elif float(m["ts"]) >= since.timestamp():
                keep(cid, c, m, "all")
                track_history_msg(cid, c, m, "all")
            elif has_new_replies(m, since):
                threads[(cid, m["ts"])].add("all")
                track_history_msg(cid, c, m, "all")
            elif m.get("reply_count"):
                track_history_msg(cid, c, m, "all")
        # 活跃但本轮新消息不足一页的 all 频道：顺手做 1 页探针（绝不翻页），覆盖最近 50 条父消息的 latest_reply
        if not first_run and kind == "all" and len(messages) < PROBE_LIMIT:
            probe_cids.append(cid)

    # 机制 C：all 频道单页 thread 探针（绝不翻页，防高噪音告警频道爆炸）
    if probe_cids:
        probe_results = fetch_all(
            lambda cid: slack.api("conversations.history", channel=cid, limit=PROBE_LIMIT), probe_cids)
        for cid, r in zip(probe_cids, probe_results):
            probed[cid] = now
            if not r.get("ok"):
                continue
            for m in r.get("messages") or []:
                if has_new_replies(m, since):
                    threads[(cid, m["ts"])].add("all")
                    track_history_msg(cid, convs[cid], m, "all")
                elif m.get("reply_count"):
                    last_at = max(_ts(m.get("latest_reply")), _ts(m["ts"]))
                    if now - last_at < THREAD_LOOKBACK_DAYS * 86400:
                        track_history_msg(cid, convs[cid], m, "all")

    # 搜索：@我 不限频道（没勾选的频道由核心决定留不留）；我发的覆盖全部选中会话的 thread；
    # is:thread（机制 D，每 workspace 仅 1 页）兜底发现 all 频道里超老父消息的新回复。
    for why, matches in found:
        for m in matches:                                # 每个 workspace 各搜一次，重复的由 seen 去掉
            if float(m["ts"]) < since.timestamp():
                continue
            cid = m["channel"]["id"]
            if why == "thread_hint":
                c = convs.get(cid)
                if selected.get(cid) != "all" or not c or c.get("is_im") or c.get("is_mpim"):
                    continue
                tts = thread_ts_of(m) or m.get("thread_ts")
                if tts:
                    threads[(cid, tts)].add("all")
                    touch_watched(watched, cid, tts, at=_ts(m["ts"]), mine=is_anchor(m, me), replies=1)
                continue
            if why == "mine" and cid not in selected:
                continue
            c = convs.get(cid) or m["channel"]
            if why == "mention" or selected.get(cid) == "related":
                hits.setdefault((cid, m["ts"]), (c, m, set()))[2].add(why)
            if cid in selected:
                tts = thread_ts_of(m) or m.get("thread_ts") or m["ts"]
                if selected.get(cid) == "related" or tts != m["ts"]:
                    threads[(cid, tts)].add(why)
                touch_watched(watched, cid, tts, at=_ts(m["ts"]), mine=True,
                              replies=1 if tts != m["ts"] else int(m.get("reply_count") or 0))

    for cid, tts in early:
        threads[(cid, tts)].add("watched")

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
        has_real_reply = len(replies) > 1 or (len(replies) == 1 and replies[0]["ts"] != tts)
        if f"{cid}:{tts}" in watched or (cid in selected and has_real_reply):
            last_at = max((_ts(x["ts"]) for x in replies), default=_ts(tts))
            reply_cnt = max(0, len(replies) - 1) if (replies and replies[0]["ts"] == tts) else len(replies)
            touch_watched(watched, cid, tts, at=last_at,
                          mine=any(is_anchor(x, me) for x in replies) or bool(why & {"mine", "mention"}),
                          replies=reply_cnt, checked=now)
        if not has_real_reply or not any(float(x["ts"]) >= since.timestamp() for x in replies):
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
            r = fetch_replies(slack, cid, req["tts"])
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
    for _stream in (sys.stdout, sys.stderr):
        if hasattr(_stream, "reconfigure"):
            try:
                _stream.reconfigure(encoding="utf-8", errors="replace")
            except (OSError, ValueError):
                pass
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
    except RuntimeError as e:         # 手工填的 token / cookie（Windows）过期时说清原因，不要只剩 exit 1
        code = str(e).rsplit(": ", 1)[-1]
        if code not in AUTH_ERRORS:
            raise
        emit({"type": "error", "message": f"Slack 登录失效（{code}）：请更新 cookie / token"})
        sys.exit(1)


AUTH_ERRORS = {"invalid_auth", "not_authed", "token_revoked", "token_expired", "account_inactive"}


class StaleToken(Exception):
    pass


def _token_key(token: str) -> str:
    """用不可逆短哈希把 token 映射到已缓存的 workspace 元信息，绝不把明文 token 写入 adaptive.json。"""
    return hashlib.sha256(str(token).encode("utf-8")).hexdigest()[:16]


def adaptive_state_file() -> str | None:
    state = os.environ.get("MEMLOG_STATE_DIR")
    return os.path.join(state, "slack", "adaptive.json") if state else None


def load_adaptive_state() -> dict:
    path = adaptive_state_file()
    if not path:
        return {"workspaces": {}, "rate_limited_until": 0.0}
    try:
        with open(path, encoding="utf-8") as f:
            data = json.load(f)
    except (OSError, TypeError, ValueError):
        return {"workspaces": {}, "rate_limited_until": 0.0}
    if not isinstance(data, dict):
        return {"workspaces": {}, "rate_limited_until": 0.0}
    workspaces = data.get("workspaces")
    if not isinstance(workspaces, dict):
        workspaces = {}
    return {
        "workspaces": workspaces,
        "rate_limited_until": _ts(data.get("rate_limited_until")),
    }


def save_adaptive_state(state: dict) -> None:
    path = adaptive_state_file()
    if not path:
        return
    os.makedirs(os.path.dirname(path), exist_ok=True)
    tmp = path + ".tmp"
    with open(tmp, "w", encoding="utf-8") as f:
        json.dump(state, f, ensure_ascii=False, separators=(",", ":"))
    replace_file(tmp, path)


def _ws_entry(state: dict, ws_key: str) -> dict:
    workspaces = state.setdefault("workspaces", {})
    ws = workspaces.get(ws_key)
    if not isinstance(ws, dict):
        ws = {}
        workspaces[ws_key] = ws
    ws.setdefault("channels", {})
    ws.setdefault("threads", {})
    ws.setdefault("convs", {})
    ws.setdefault("token_keys", [])
    return ws


def _compact_conv(c: dict) -> dict:
    out = {"id": c["id"]}
    for k in ("name", "is_private", "is_im", "is_mpim", "user"):
        if k in c:
            out[k] = c[k]
    return out


def parse_partial_targets(raw: str | None) -> list[str]:
    """解析核心下发的 MEMLOG_TARGETS（JSON 字符串数组）；无效输入返回空列表。"""
    if not raw:
        return []
    try:
        data = json.loads(raw)
    except ValueError:
        return []
    if isinstance(data, str):
        data = [data]
    if not isinstance(data, list):
        return []
    out, seen = [], set()
    for item in data:
        if isinstance(item, str):
            clean = item.strip()
            if clean and clean not in seen:
                out.append(clean)
                seen.add(clean)
    return out


def parse_target_spec(spec: str) -> tuple[str | None, str, str | None]:
    """解析目标标识，支持 4 种格式：
    - ``C123``（频道/DM）
    - ``C123:1700000000.000100``（thread）
    - ``T123/C123``（限定 workspace 的频道/DM）
    - ``T123/C123:1700000000.000100``（限定 workspace 的 thread）
    """
    ws_id = None
    rest = spec.strip()
    if "/" in rest:
        ws_part, rest = rest.split("/", 1)
        ws_id = ws_part.strip() or None
        rest = rest.strip()
    if ":" in rest:
        cid, tts = rest.split(":", 1)
        return ws_id, cid.strip(), tts.strip() or None
    return ws_id, rest, None


def target_cooldown(last_activity: float, now_ts: float, *, quiet_hours: bool = False) -> float | None:
    """按目标最近活跃时间计算定向轮询冷却间隔；超过 ADAPTIVE_WARM_WINDOW 返回 None（已静默退出）。"""
    age = max(0.0, now_ts - last_activity)
    if age > ADAPTIVE_WARM_WINDOW:
        return None
    base = ADAPTIVE_ACTIVE_COOLDOWN if age <= ADAPTIVE_ACTIVE_WINDOW else ADAPTIVE_WARM_COOLDOWN
    return float(base * (ADAPTIVE_QUIET_MULTIPLIER if quiet_hours else 1))


def prune_adaptive_ws(ws: dict, now_ts: float, limit: int = ADAPTIVE_MAX_TARGETS_PER_WS) -> None:
    """裁剪单个 workspace 内过期或超限的活跃目标记录。"""
    for bucket in ("channels", "threads"):
        raw = ws.get(bucket)
        if not isinstance(raw, dict):
            ws[bucket] = {}
            continue
        kept = {}
        for k, v in raw.items():
            if not isinstance(v, dict):
                continue
            last_act = _ts(v.get("last_activity"))
            if last_act > 0 and (now_ts - last_act) <= ADAPTIVE_WARM_WINDOW:
                kept[str(k)] = v
        if len(kept) > limit:
            ranked = sorted(kept.items(), key=lambda kv: _ts(kv[1].get("last_activity")), reverse=True)
            kept = dict(ranked[:limit])
        ws[bucket] = kept


def update_adaptive_from_full(state: dict, ws_key: str, token: str, auth: dict, convs: dict,
                              scopes: dict, latest: dict[str, float], hits: dict,
                              watched: dict, now_ts: float) -> None:
    """完整轮结束后刷新该 workspace 的缓存元信息与活跃频道/线程表，供后续 partial 轮定向增量使用。"""
    ws = _ws_entry(state, ws_key)
    ws["team_id"] = auth.get("team_id") or ws_key
    ws["team"] = auth.get("team") or ""
    ws["user_id"] = auth.get("user_id") or ""
    tkey = _token_key(token)
    if tkey not in ws["token_keys"]:
        ws["token_keys"] = (ws["token_keys"] + [tkey])[-4:]
    ws["updated_at"] = now_ts

    # 只缓存当前授权选中的会话元信息，防止未授权会话被写入本地自适应状态
    selected_convs = {cid: _compact_conv(convs[cid]) for cid in scopes if cid in convs}
    ws["convs"] = selected_convs

    ch_map = ws["channels"]
    th_map = ws["threads"]
    for cid in selected_convs:
        lat = _ts(latest.get(cid))
        if lat > 0 and (now_ts - lat) <= ADAPTIVE_WARM_WINDOW:
            prev = ch_map.get(cid) if isinstance(ch_map.get(cid), dict) else {}
            ch_map[cid] = {
                "last_activity": max(_ts(prev.get("last_activity")), lat),
                "last_latest": max(_ts(prev.get("last_latest")), lat),
                "last_checked": now_ts,
                "last_ts": max(_ts(prev.get("last_ts")), lat),
            }
    for (cid, ts_str), (_, m, _) in hits.items():
        if cid not in selected_convs:
            continue
        t_val = _ts(ts_str)
        if t_val <= 0:
            continue
        prev = ch_map.get(cid) if isinstance(ch_map.get(cid), dict) else {}
        ch_map[cid] = {
            "last_activity": max(_ts(prev.get("last_activity")), t_val),
            "last_latest": max(_ts(prev.get("last_latest")), _ts(latest.get(cid)), t_val),
            "last_checked": now_ts,
            "last_ts": max(_ts(prev.get("last_ts")), t_val),
        }
        tts = m.get("thread_ts")
        if tts and (tts != ts_str or int(m.get("reply_count") or 0) > 0):
            tkey_str = f"{cid}:{tts}"
            tprev = th_map.get(tkey_str) if isinstance(th_map.get(tkey_str), dict) else {}
            th_map[tkey_str] = {
                "last_activity": max(_ts(tprev.get("last_activity")), t_val),
                "last_checked": now_ts,
                "last_ts": max(_ts(tprev.get("last_ts")), t_val),
            }
    for wkey, wentry in watched.items():
        if ":" not in wkey:
            continue
        cid, tts = wkey.split(":", 1)
        if cid not in selected_convs:
            continue
        at = _ts(wentry.get("at") if isinstance(wentry, dict) else wentry)
        if at > 0 and (now_ts - at) <= ADAPTIVE_WARM_WINDOW:
            tprev = th_map.get(wkey) if isinstance(th_map.get(wkey), dict) else {}
            th_map[wkey] = {
                "last_activity": max(_ts(tprev.get("last_activity")), at),
                "last_checked": max(_ts(tprev.get("last_checked")), _ts(wentry.get("checked") if isinstance(wentry, dict) else 0)),
                "last_ts": max(_ts(tprev.get("last_ts")), at),
            }
    prune_adaptive_ws(ws, now_ts)


def _message_edited_ts(m: dict) -> float:
    edited = m.get("edited")
    if isinstance(edited, dict):
        return _ts(edited.get("ts"))
    return 0.0


def _resolve_partial_workspace(state: dict, token: str) -> tuple[str | None, dict | None]:
    tkey = _token_key(token)
    for ws_key, ws in (state.get("workspaces") or {}).items():
        if isinstance(ws, dict) and tkey in (ws.get("token_keys") or []):
            return ws_key, ws
    return None, None


def _collect_partial_all(tokens, cookie, started, since, scopes, watched,
                         seen, scanned, users, throttle, stats, reported,
                         *, targets: list[str], quiet_hours: bool = False,
                         image_processor=None, adaptive_state: dict | None = None,
                         now_ts: float | None = None) -> dict:
    """v2 局部轮（MEMLOG_RUN_MODE=partial）：
    1. 严格按 workspace 隔离（`team_id`），绝不跨 workspace 复用频道元信息或重复拉取共享 DM。
    2. 优先检查 429 退避窗口与硬请求上限（ADAPTIVE_MAX_REQUESTS）：命中限流即刻记录退避并停止局部轮，
       不推进全局游标、不延后完整轮，由完整轮兜底。
    3. 轻量首次探测：每 workspace 1 次 `users.counts`（已有授权数据接口），发现授权范围内 `all`/DM/MPIM
       主时间线 `latest` 前进或出现新未读；不覆盖老父消息的 thread 回复与旧消息编辑（由完整轮兜底）。
    4. 定向增量：仅拉取授权白名单（`scopes`）内的目标频道（单页 `conversations.history`，回看
       `ADAPTIVE_OVERLAP_SECONDS` 覆盖短时编辑）和目标活跃 thread（`conversations.replies`）；
       不跑 `search.messages`、不跑 `users.conversations` 全量列举、不跑 backfill、不吐全局 cursor。
    5. OCR 保护：`image_processor` 以只读缓存模式运行（`quick=True`），绝不把完整轮已存好的 `[图片 OCR]`
       覆盖回 `[图片]`，也不在短超时局部轮里下载/重跑 OCR。
    """
    now = time.time() if now_ts is None else float(now_ts)
    state = adaptive_state if adaptive_state is not None else load_adaptive_state()
    summary = {
        "mode": "partial",
        "requests": 0,
        "channels_fetched": 0,
        "threads_fetched": 0,
        "cooldown_skipped": 0,
        "unauthorized_skipped": 0,
        "rate_limited": False,
        "backoff_skipped": False,
        "events": 0,
    }
    if _ts(state.get("rate_limited_until")) > now:
        summary["backoff_skipped"] = True
        return summary

    parsed_targets = [parse_target_spec(t) for t in targets]
    budget_left = ADAPTIVE_MAX_REQUESTS
    channels_left = ADAPTIVE_MAX_CHANNELS
    threads_left = ADAPTIVE_MAX_THREADS
    read_merged: dict[str, dict] = {}
    state_dirty = False

    def _consume(n: int = 1) -> bool:
        nonlocal budget_left
        if budget_left < n:
            return False
        budget_left -= n
        summary["requests"] += n
        return True

    def _emit_msg(c: dict, m: dict, auth: dict, slack, reasons: set[str]):
        cid = c["id"]
        ts_str = m.get("ts")
        if not ts_str or (cid, ts_str) in seen or m.get("subtype") in ("channel_join", "channel_leave"):
            return
        seen.add((cid, ts_str))
        summary["events"] += 1
        emit({"type": "event", "event": to_event(
            m, c, auth["user_id"], auth["team"], slack.name, reasons,
            team_id=auth.get("team_id"), image_processor=image_processor,
            downloader=None)})

    try:
        for token in tokens:
            if budget_left <= 0 or (channels_left <= 0 and threads_left <= 0):
                break
            slack = Slack(token, cookie, users=users, throttle=throttle, stats=stats)
            ws_key, ws = _resolve_partial_workspace(state, token)
            if ws is None or not ws.get("user_id") or not ws.get("convs"):
                if not _consume(1):
                    break
                auth = slack.api("auth.test")
                if not auth.get("ok"):
                    raise StaleToken(f"Slack token 失效（{auth.get('error')}），等下一个完整轮重新取")
                ws_key = auth.get("team_id") or auth.get("team") or _token_key(token)
                ws = _ws_entry(state, ws_key)
                ws["team_id"] = auth.get("team_id") or ws_key
                ws["team"] = auth.get("team") or ""
                ws["user_id"] = auth.get("user_id") or ""
                tkey = _token_key(token)
                if tkey not in ws["token_keys"]:
                    ws["token_keys"] = (ws["token_keys"] + [tkey])[-4:]
                state_dirty = True
            else:
                auth = {
                    "ok": True,
                    "team_id": ws.get("team_id") or ws_key,
                    "team": ws.get("team") or "",
                    "user_id": ws.get("user_id") or "",
                }

            ws_convs = ws.get("convs") if isinstance(ws.get("convs"), dict) else {}
            # 只允许本 workspace 已知且当前仍在 scopes 内的会话，绝不越权或跨 workspace 泄露
            authorized_convs = {cid: c for cid, c in ws_convs.items() if cid in scopes}
            if not authorized_convs:
                continue

            # 轻量首次探测：每 workspace 1 次 users.counts（已有授权接口）
            ws_latest: dict[str, float] = {}
            ws_counts: dict = {}
            if _consume(1):
                ws_counts = slack.api("users.counts", simple_unreads="true", mpim_aware="true")
                if not ws_counts.get("ok"):
                    if ws_counts.get("error") in ("invalid_auth", "token_revoked", "not_authed", "account_inactive"):
                        raise StaleToken(f"Slack token 失效（{ws_counts.get('error')}），等下一个完整轮重新取")
                    ws_counts = {}
                else:
                    ws_latest = latest_by_conversation(slack, ws_counts)
                    merge_read_state(read_merged, read_state(ws_counts))

            ch_state = ws.setdefault("channels", {})
            th_state = ws.setdefault("threads", {})
            explicit_channels: list[str] = []
            explicit_threads: list[tuple[str, str]] = []
            for t_ws, t_cid, t_tts in parsed_targets:
                if t_ws and t_ws != ws_key:
                    continue
                if t_cid not in scopes:
                    summary["unauthorized_skipped"] += 1
                    continue
                if t_cid not in authorized_convs:
                    continue
                if t_tts:
                    explicit_threads.append((t_cid, t_tts))
                else:
                    explicit_channels.append(t_cid)

            # 1) 组装本 workspace 待拉取的活跃频道（显式提示优先，其次 users.counts 探测到新主消息的授权频道，
            #    最后是活跃追踪表内已过冷却的频道；related 非 DM 频道仍不翻历史，避免高噪音告警频道放大）
            chan_candidates: list[tuple[int, float, str, bool]] = []   # (priority, last_checked, cid, changed)
            seen_cids: set[str] = set()
            for cid in explicit_channels:
                if cid in seen_cids or cid in scanned:
                    continue
                c = authorized_convs[cid]
                is_dm = bool(c.get("is_im") or c.get("is_mpim"))
                if not is_dm and scopes.get(cid) != "all":
                    continue
                seen_cids.add(cid)
                prev = ch_state.get(cid) if isinstance(ch_state.get(cid), dict) else {}
                prev_latest = _ts(prev.get("last_latest"))
                cur_latest = _ts(ws_latest.get(cid))
                changed = cur_latest > prev_latest
                chan_candidates.append((0, _ts(prev.get("last_checked")), cid, changed))

            for cid, c in authorized_convs.items():
                if cid in seen_cids or cid in scanned:
                    continue
                is_dm = bool(c.get("is_im") or c.get("is_mpim"))
                if not is_dm and scopes.get(cid) != "all":
                    continue
                prev = ch_state.get(cid) if isinstance(ch_state.get(cid), dict) else {}
                prev_latest = _ts(prev.get("last_latest"))
                cur_latest = _ts(ws_latest.get(cid))
                last_checked = _ts(prev.get("last_checked"))
                last_activity = max(_ts(prev.get("last_activity")), cur_latest)
                if cur_latest > prev_latest and cur_latest >= since.timestamp():
                    seen_cids.add(cid)
                    chan_candidates.append((1, last_checked, cid, True))
                elif not explicit_channels and not explicit_threads and last_activity > 0:
                    cd = target_cooldown(last_activity, now, quiet_hours=quiet_hours)
                    if cd is None:
                        continue
                    if (now - last_checked) < cd:
                        summary["cooldown_skipped"] += 1
                        continue
                    seen_cids.add(cid)
                    chan_candidates.append((2, last_checked, cid, False))

            chan_candidates.sort(key=lambda item: (item[0], item[1], item[2]))
            for prio, last_checked, cid, changed in chan_candidates:
                if channels_left <= 0 or budget_left <= 0:
                    break
                prev = ch_state.get(cid) if isinstance(ch_state.get(cid), dict) else {}
                if prio == 0 and not changed:
                    last_act = max(_ts(prev.get("last_activity")), _ts(ws_latest.get(cid)))
                    if last_act > 0:
                        cd = target_cooldown(last_act, now, quiet_hours=quiet_hours)
                        if cd is not None and (now - last_checked) < cd:
                            summary["cooldown_skipped"] += 1
                            continue
                if not _consume(1):
                    break
                scanned.add(cid)
                channels_left -= 1
                summary["channels_fetched"] += 1
                c = authorized_convs[cid]
                is_dm = bool(c.get("is_im") or c.get("is_mpim"))
                why = "dm" if is_dm else "all"
                prev_ts = _ts(prev.get("last_ts"))
                base_oldest = max(since.timestamp(), prev_ts - ADAPTIVE_OVERLAP_SECONDS) if prev_ts > 0 else since.timestamp()
                r = slack.api(
                    "conversations.history",
                    channel=cid,
                    oldest=f"{base_oldest:.6f}",
                    limit=ADAPTIVE_HISTORY_LIMIT,
                )
                state_dirty = True
                if not r.get("ok"):
                    if r.get("error") in ("invalid_auth", "token_revoked", "not_authed", "account_inactive"):
                        raise StaleToken(f"Slack token 失效（{r.get('error')}），等下一个完整轮重新取")
                    ch_state[cid] = {**prev, "last_checked": now}
                    continue
                msgs = r.get("messages") or []
                newest_ts = prev_ts
                newest_act = max(_ts(prev.get("last_activity")), _ts(ws_latest.get(cid)))
                for m in msgs:
                    m_ts = _ts(m.get("ts"))
                    ed_ts = _message_edited_ts(m)
                    if m_ts >= base_oldest or ed_ts >= base_oldest:
                        _emit_msg(c, m, auth, slack, {why, "partial"})
                    if m_ts > newest_ts:
                        newest_ts = m_ts
                    if max(m_ts, ed_ts) > newest_act:
                        newest_act = max(m_ts, ed_ts)
                    # 活跃频道中刚出现新回复的 thread，顺手排进本轮定向 thread 候选
                    if m.get("thread_ts") and m["thread_ts"] != m.get("ts"):
                        explicit_threads.append((cid, m["thread_ts"]))
                    elif has_new_replies(m, datetime.fromtimestamp(base_oldest, timezone.utc)):
                        explicit_threads.append((cid, m["ts"]))
                ch_state[cid] = {
                    "last_activity": newest_act or now,
                    "last_latest": max(_ts(prev.get("last_latest")), _ts(ws_latest.get(cid)), newest_ts),
                    "last_checked": now,
                    "last_ts": newest_ts,
                }

            # 2) 组装本 workspace 待拉取的活跃 thread（显式提示 / 刚从频道历史发现的优先，其次活跃表内过冷却的）
            thread_candidates: list[tuple[int, float, str, str]] = []
            seen_tkeys: set[tuple[str, str]] = set()
            for cid, tts in explicit_threads:
                t_tag = f"thread:{cid}:{tts}"
                if (cid, tts) in seen_tkeys or t_tag in scanned or cid not in authorized_convs:
                    continue
                seen_tkeys.add((cid, tts))
                tprev = th_state.get(f"{cid}:{tts}") if isinstance(th_state.get(f"{cid}:{tts}"), dict) else {}
                thread_candidates.append((0, _ts(tprev.get("last_checked")), cid, tts))

            if not explicit_channels and not explicit_threads:
                for key, tprev in list(th_state.items()):
                    if ":" not in key or not isinstance(tprev, dict):
                        continue
                    cid, tts = key.split(":", 1)
                    t_tag = f"thread:{cid}:{tts}"
                    if (cid, tts) in seen_tkeys or t_tag in scanned or cid not in authorized_convs:
                        continue
                    last_act = _ts(tprev.get("last_activity"))
                    cd = target_cooldown(last_act, now, quiet_hours=quiet_hours) if last_act > 0 else None
                    if cd is None:
                        continue
                    last_checked = _ts(tprev.get("last_checked"))
                    if (now - last_checked) < cd:
                        summary["cooldown_skipped"] += 1
                        continue
                    seen_tkeys.add((cid, tts))
                    thread_candidates.append((1, last_checked, cid, tts))

            thread_candidates.sort(key=lambda item: (item[0], item[1], item[2], item[3]))
            for prio, last_checked, cid, tts in thread_candidates:
                if threads_left <= 0 or budget_left <= 0:
                    break
                tkey_str = f"{cid}:{tts}"
                tprev = th_state.get(tkey_str) if isinstance(th_state.get(tkey_str), dict) else {}
                if prio == 0 and tprev:
                    last_act = _ts(tprev.get("last_activity"))
                    cd = target_cooldown(last_act, now, quiet_hours=quiet_hours) if last_act > 0 else None
                    if cd is not None and (now - last_checked) < cd and not any(
                        t_cid == cid and t_tts == tts for _, t_cid, t_tts in parsed_targets
                    ):
                        summary["cooldown_skipped"] += 1
                        continue
                if not _consume(1):
                    break
                scanned.add(f"thread:{cid}:{tts}")
                threads_left -= 1
                summary["threads_fetched"] += 1
                r = slack.api("conversations.replies", channel=cid, ts=tts, limit=200)
                state_dirty = True
                if not r.get("ok"):
                    if r.get("error") in ("invalid_auth", "token_revoked", "not_authed", "account_inactive"):
                        raise StaleToken(f"Slack token 失效（{r.get('error')}），等下一个完整轮重新取")
                    th_state[tkey_str] = {**tprev, "last_checked": now}
                    continue
                replies = r.get("messages") or []
                prev_ts = _ts(tprev.get("last_ts"))
                base_oldest = max(since.timestamp(), prev_ts - ADAPTIVE_OVERLAP_SECONDS) if prev_ts > 0 else since.timestamp()
                newest_ts = prev_ts
                newest_act = _ts(tprev.get("last_activity"))
                c = authorized_convs[cid]
                is_dm = bool(c.get("is_im") or c.get("is_mpim"))
                why = "dm" if is_dm else scopes.get(cid, "all")
                if any(max(_ts(x.get("ts")), _message_edited_ts(x)) >= base_oldest for x in replies):
                    for x in replies:
                        _emit_msg(c, x, auth, slack, {why, "thread", "partial"})
                        x_ts = _ts(x.get("ts"))
                        ed_ts = _message_edited_ts(x)
                        if x_ts > newest_ts:
                            newest_ts = x_ts
                        if max(x_ts, ed_ts) > newest_act:
                            newest_act = max(x_ts, ed_ts)
                th_state[tkey_str] = {
                    "last_activity": newest_act or _ts(tts),
                    "last_checked": now,
                    "last_ts": newest_ts,
                }

            prune_adaptive_ws(ws, now)
    except RateLimited:
        summary["rate_limited"] = True
        state["rate_limited_until"] = now + ADAPTIVE_RATE_LIMIT_BACKOFF
        save_adaptive_state(state)
        raise

    if read_merged:
        emit({"type": "meta", "key": "read", "value": {"at": started.isoformat(), "conversations": read_merged}})
    save_users_cache(users)
    if state_dirty:
        save_adaptive_state(state)
    return summary


def run():
    begun = time.monotonic()
    cursor = json.loads(os.environ.get("MEMLOG_CURSOR") or "null") or {}
    started = datetime.now(timezone.utc)
    run_mode = (os.environ.get("MEMLOG_RUN_MODE") or "").strip().lower()
    quiet_hours = os.environ.get("MEMLOG_QUIET_HOURS") == "1"
    # 兼容旧协议（无 MEMLOG_RUN_MODE）：保持 MEMLOG_QUICK=1 走快速轮，其余走完整轮
    quick = (
        (run_mode == "quick" or (not run_mode and os.environ.get("MEMLOG_QUICK") == "1"))
        and bool(cursor.get("last_run"))
        and BACKFILL_DAYS <= 0
    )
    partial_refresh = (
        run_mode == "partial"
        and not quick
        and bool(cursor.get("last_run"))
        and BACKFILL_DAYS <= 0
    )
    targets = parse_partial_targets(os.environ.get("MEMLOG_TARGETS")) if partial_refresh else []

    if quick or partial_refresh:
        since = since_for(started, cursor)
        if MAX_CATCHUP_HOURS > 0:
            floor = started - timedelta(hours=MAX_CATCHUP_HOURS)
            if since < floor:
                since = floor
        window_end, more = started, False
    else:
        since, window_end, more = catchup_window(started, cursor)
    scopes = load_scopes()
    try:
        cookie = d_cookie()
        only = configured_workspaces()
        tokens = (load_cached_tokens(only) if (quick or partial_refresh) else None) or get_tokens(cookie, only)
    except AuthError as e:
        emit({"type": "error", "message": str(e)})
        emit({"type": "alert", "key": "auth",
              "message": "Slack 采集已停，请重新登录 Slack 桌面端；在此之前可让 agent 用 Slack MCP 实时查"})
        sys.exit(1)
    except NoWorkspace as e:          # 配置写错了，不是登录问题：不报「请重新登录」
        emit({"type": "error", "message": f"{e}，检查 config.toml 的 [slack] workspaces"})
        sys.exit(1)

    first_run = not cursor.get("last_run") or BACKFILL_DAYS > 0
    now = time.time()
    watched = prune_watched(cursor.get("watched", {}), now)
    probed = prune_probed(cursor.get("probed", {}), now)
    context_todo = list(cursor.get("context_todo") or [])
    seen, scanned, users, throttle = set(), set(), load_users_cache(), Throttle()
    if quick:
        throttle.DEFAULT_GAP = 0.0
    stats, latest, skipped = CallStats(), {}, set()
    reported: set[str] = set()
    # 补历史最晚到整轮超时的六成为止：最后一页可能还要拉上百个 thread，留出余量，别被核心杀掉丢了游标
    total_timeout = float(os.environ.get("MEMLOG_TIMEOUT") or 600)
    history = {"days": 0.0 if (quick or partial_refresh or more) else configured_backfill_days(),
               "state": dict(cursor.get("backfill") or {}),
               "until": begun + 0.6 * total_timeout}
    # quick 与 partial 都以只读缓存模式运行图片处理器：带出已有 OCR，绝不覆盖完整轮已存结果，也不抢占短超时预算
    img_proc = SlackImageProcessor(
        state_dir=os.environ.get("MEMLOG_STATE_DIR") or None,
        quick=(quick or partial_refresh),
        deadline=begun + 0.85 * total_timeout,
    )
    partial_summary = None
    try:
        if partial_refresh:
            partial_summary = _collect_partial_all(
                tokens, cookie, started, since, scopes, watched,
                seen, scanned, users, throttle, stats, reported,
                targets=targets, quiet_hours=quiet_hours,
                image_processor=img_proc, now_ts=now,
            )
        else:
            _collect_all(tokens, cookie, started, since, scopes, first_run, watched,
                         seen, scanned, users, throttle, stats, latest, skipped, reported, context_todo, quick=quick,
                         history=history, probed=probed, image_processor=img_proc,
                         cursor_end=window_end, partial=more, quiet_hours=quiet_hours)
    finally:
        img_proc.close()
        if any(img_proc.stats.values()):
            print(f"[slack] 图片处理 {img_proc.stats}", file=sys.stderr, flush=True)
        extra = {
            "workspaces": len(tokens),
            "selected": len(scopes),
            "skipped": len(skipped),
            "events": len(seen),
            "watched": len(watched),
            "context_left": len(context_todo),
        }
        if quick:
            extra["quick"] = 1
        if partial_refresh:
            extra["partial"] = 1
            if partial_summary:
                extra["req"] = partial_summary["requests"]
                if partial_summary["cooldown_skipped"]:
                    extra["cooldown_skip"] = partial_summary["cooldown_skipped"]
                if partial_summary["backoff_skipped"]:
                    extra["backoff_skip"] = 1
        if quiet_hours:
            extra["quiet"] = 1
        if more:
            extra["catchup_more"] = 1
        print(stats.summary(**extra), file=sys.stderr, flush=True)
    if more:
        sys.exit(PARTIAL_EXIT)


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
                 history=None, probed=None, image_processor=None, cursor_end=None, partial=False,
                 quiet_hours=False):
    # 先把所有 workspace 的会话和最后消息时间都拿到：企业版私聊在几个 workspace 间共享，
    # 第一个 workspace 扫到的私聊，它的 latest 可能只出现在后面的 workspace 里
    probed = probed if probed is not None else {}
    effective_end = cursor_end or started
    spaces, read = [], {}
    for token in tokens:
        slack = Slack(token, cookie, users=users, throttle=throttle, stats=stats)
        auth, convs, counts = _setup(slack)
        if quick and not auth.get("ok"):           # 完整轮的 token 在 get_tokens 里验证过了
            raise StaleToken(f"Slack token 失效（{auth.get('error')}），等下一个完整轮重新取")
        ws_latest = latest_by_conversation(slack, counts)
        for cid, ts in ws_latest.items():
            latest[cid] = max(ts, latest.get(cid, 0.0))
        merge_read_state(read, read_state(counts))
        spaces.append((token, slack, auth, convs, ws_latest))
    if read:
        # 已读位置先交出去：后面拉消息时断网，这份照样留下。接口没给（出错）时不交，保留上一轮的
        emit({"type": "meta", "key": "read", "value": {"at": started.isoformat(), "conversations": read}})
    adaptive_state = None if quick else load_adaptive_state()
    full_now = time.time()
    for token, slack, auth, convs, ws_latest in spaces:
        if not quick:
            warm_dm_names(slack, convs)
            for cid, c in convs.items():
                if cid in reported:
                    continue
                reported.add(cid)
                emit({"type": "conversation", "conversation": conversation_of(c, slack.name)})
        hits = collect(slack, auth["user_id"], since, first_run, watched, scanned, convs,
                       scopes, latest, skipped, context_todo, quick=quick,
                       probed=probed, until=effective_end if partial else None)
        for (cid, ts), (c, m, reasons) in hits.items():
            if (cid, ts) in seen or m.get("subtype") in ("channel_join", "channel_leave"):
                continue   # 企业版下私聊在多个 workspace 间共享
            seen.add((cid, ts))
            emit({"type": "event", "event": to_event(
                m, c, auth["user_id"], auth["team"], slack.name, reasons,
                team_id=auth.get("team_id"), image_processor=image_processor,
                downloader=None if quick else slack.download)})
        if adaptive_state is not None:
            ws_key = auth.get("team_id") or auth.get("team") or _token_key(token)
            update_adaptive_from_full(
                adaptive_state, ws_key, token, auth, convs, scopes,
                {cid: latest.get(cid, ws_latest.get(cid, 0.0)) for cid in convs},
                hits, watched, full_now,
            )
    state = (history or {}).get("state") or {}
    if history and history["days"] > 0 and not quiet_hours:
        deadline = min(time.monotonic() + BACKFILL_SECONDS, history["until"])
        added = sum(backfill(slack, auth["user_id"], auth["team"], convs, scopes, state, history["days"],
                             started, deadline, seen, watched=watched, team_id=auth.get("team_id"),
                             image_processor=image_processor)
                    for _, slack, auth, convs, _ in spaces)
        left = {cid for _, _, _, convs, _ in spaces for cid in backfill_pending(state, scopes, convs, history["days"])}
        if added or left:
            print(f"[slack] 补历史 {added} 条，还有 {len(left)} 个会话没补完", file=sys.stderr, flush=True)
    save_users_cache(users)
    if not quick:                                  # 快速轮不交游标：下一个完整轮照常从原位置采
        now = time.time()
        if adaptive_state is not None:
            adaptive_state["rate_limited_until"] = 0.0
            save_adaptive_state(adaptive_state)
        watched_out = prune_watched(watched, now)
        probed_out = prune_probed(probed, now)
        emit({"type": "cursor", "value": {"last_run": effective_end.isoformat(), "watched": watched_out,
                                          "context_todo": context_todo,
                                          **({"probed": probed_out} if probed_out else {}),
                                          **({"backfill": state} if state else {})}})


if __name__ == "__main__":
    main()
