import json
import os
import re
import subprocess
import sys
import time
import tomllib
from dataclasses import dataclass, field
from datetime import datetime
from pathlib import Path

from memlog import adaptive, paths, related, settings
from memlog.events import EventError, parse_event
from memlog.fsutil import no_window
from memlog.store import Store, now
from memlog.whitelist import Whitelist

META_KEY_RE = re.compile(r"^[\w-]+$")
# poll 插件「只做了一部分」的退出码（EX_TEMPFAIL）：时间不够或中途断网时，插件先输出已采的事件和
# 截至此处的游标再退出；核心照常保存游标（下一轮接着做），记一条错误，并很快重试
PARTIAL_EXIT = 75
PARTIAL_ERROR_MSG = "本轮只完成一部分，已保存进度"
KNOWN_CAPABILITIES = frozenset({"partial_refresh", "change_hint"})


@dataclass
class Manifest:
    name: str
    kind: str
    command: list[str]
    dir: Path
    interval: int = 900
    timeout: int = 600
    whitelist: str = "none"
    stale_after: int = 1800
    permissions: list[str] = field(default_factory=list)
    enabled: bool = True
    sensors: list[str] = field(default_factory=list)   # 依赖的读取程序 LaunchAgent；菜单栏停用该源时一起卸载
    retention_days: int | None = None                  # 原始事件只保留这么多天（核心每天清理一次）；None = 永久
    network: bool = False                              # 要联网才能采（Slack / Jira）：刚睡醒没网时推迟，不算失败
    quiet_interval: int | None = None                  # 可选：休息时间内的完整轮间隔（秒）；None = 按默认降频规则计算
    capabilities: list[str] = field(default_factory=list)  # 可选能力声明，如 ["partial_refresh", "change_hint"]
    adaptive: dict = field(default_factory=dict)       # 可选 [adaptive] 策略参数（防抖、局部轮最小间隔、小时配额、超时）


def _python() -> str:
    """跑插件用的解释器。Windows 后台核心由 pythonw.exe 启动，插件仍用 python.exe（要有标准输出）。"""
    exe = Path(sys.executable)
    if sys.platform == "win32" and exe.name.lower() == "pythonw.exe":
        return str(exe.with_name("python.exe"))
    return sys.executable


def load_manifest(plugin_dir: Path) -> Manifest:
    plugin_dir = Path(plugin_dir)
    raw = tomllib.loads((plugin_dir / "manifest.toml").read_text(encoding="utf-8"))
    command = [_python() if c == "{python}" else c.replace("{repo}", str(paths.REPO)) for c in raw["command"]]
    if raw["kind"] not in ("poll", "stream"):
        raise ValueError(f"{plugin_dir}: kind must be poll or stream")
    raw_caps = raw.get("capabilities", [])
    caps = [str(c).strip() for c in raw_caps if isinstance(c, str) and str(c).strip()] if isinstance(raw_caps, list) else []
    raw_qi = raw.get("quiet_interval")
    quiet_interval = int(raw_qi) if isinstance(raw_qi, int) and not isinstance(raw_qi, bool) and raw_qi > 0 else None
    raw_adaptive = raw.get("adaptive")
    adaptive_cfg = dict(raw_adaptive) if isinstance(raw_adaptive, dict) else {}
    return Manifest(name=raw["name"], kind=raw["kind"], command=command, dir=plugin_dir,
                    interval=raw.get("interval", 900), timeout=raw.get("timeout", 600),
                    whitelist=raw.get("whitelist", "none"), stale_after=raw.get("stale_after", 1800),
                    permissions=raw.get("permissions", []), enabled=bool(raw.get("enabled", True)),
                    sensors=raw.get("sensors", []), retention_days=raw.get("retention_days"),
                    network=bool(raw.get("network", False)), quiet_interval=quiet_interval,
                    capabilities=caps, adaptive=adaptive_cfg)


def discover(root: Path | None = None) -> list[Manifest]:
    root = root or paths.REPO / "plugins"
    if not root.exists():
        return []
    manifests = (load_manifest(d) for d in sorted(root.iterdir()) if (d / "manifest.toml").exists())
    return [m for m in manifests if m.enabled]


class Handler:
    """把插件输出的一行行 JSON 落到存储里。poll 和 stream 共用。"""

    def __init__(self, m: Manifest, store: Store, whitelist: Whitelist, alert=None,
                 batch_threads: set[str] | None = None, on_hint=None, clock=time.time):
        self.m, self.store, self.whitelist = m, store, whitelist
        self.alert = alert or (lambda key, msg: None)
        self.on_hint = on_hint
        self.clock = clock
        self.cursor = None
        # poll 插件的输出在进程结束后一次性处理：先收集「本批里我发过言的 thread」，
        # 逐条判断「与我相关」时才不会漏掉「别人的回复排在我的回复前面」的消息。
        self.batch_threads = set(batch_threads or ())
        self.stats = {"stored": 0, "unchanged": 0, "dropped": 0, "invalid": 0, "filtered": 0, "deleted": 0}
        self.saw_error = False
        self.error = ""              # 插件报的最近一条错误（如「网络不可用：…」），写进每轮日志
        self.deferred: list[dict] = []   # 锚点还没入库的上下文事件，本批结束时（finish）再判
        self.finishing = False
        self.ingest_lags_ms: list[float] = []  # 本轮新入库事件的真实延迟（入库时刻 - 事件 ts），脱敏后写指标
        self.hints: list[dict] = []            # 插件在 stdout 吐出的可选 change_hint 提示

    def handle_line(self, line: str) -> None:
        try:
            msg = json.loads(line)
        except json.JSONDecodeError:
            self.stats["invalid"] += 1
            return
        if not isinstance(msg, dict):
            self.stats["invalid"] += 1
            return
        kind = msg.get("type")
        if kind == "event":
            self._event(msg.get("event") or {})
        elif kind == "conversation":
            conv = msg.get("conversation") or {}
            unit = conv.get("unit") if isinstance(conv.get("unit"), dict) else conv
            if unit.get("id") and unit.get("name") and unit.get("kind"):
                allowed, _ = self.whitelist.allowed_unit(self.m.name, unit)
                if (allowed and conv.get("id") != unit["id"]
                        and all(isinstance(conv.get(k), str) and conv[k] for k in ("id", "name", "kind"))):
                    self.store.touch_conversation(self.m.name, conv, "allowed")
        elif kind == "delete":
            # 插件删自己之前交过的事件（如 Murmur 重新转写后消失的句子）。只能删自己这个来源的；
            # 不看白名单：删自己的数据不涉及隐私边界，取消勾选之后也该删得掉。
            ids = msg["ids"] if "ids" in msg else [msg.get("id")]
            if isinstance(ids, list) and ids and all(isinstance(i, str) and i for i in ids):
                self.stats["deleted"] += self.store.delete_events(self.m.name, ids)
            else:
                self.stats["invalid"] += 1
        elif kind == "cursor":
            self.cursor = msg.get("value")
        elif kind == "heartbeat":
            self.store.health_update(self.m.name, last_heartbeat=now())
        elif kind == "error":
            self.saw_error = True
            self.error = str(msg.get("message"))[:500]
            self.store.health_update(self.m.name, last_error=self.error, last_error_at=now())
        elif kind == "alert":
            self.alert(f"{self.m.name}:{msg.get('key')}", str(msg.get("message", "")))
        elif kind == "identity" and msg.get("actor_id") and msg.get("name") and msg.get("email"):
            self.store.upsert_identity(self.m.name, str(msg["actor_id"]), str(msg["name"]), str(msg["email"]))
        elif kind == "meta" and META_KEY_RE.match(str(msg.get("key", ""))):
            f = paths.meta_file(self.m.name, msg["key"])
            f.parent.mkdir(parents=True, exist_ok=True)
            f.write_text(json.dumps(msg.get("value"), ensure_ascii=False), encoding="utf-8")
        elif kind == "hint":
            # 插件（特别是后续的 stream/watcher）可输出变化提示：{"type":"hint","targets":[...],"reason":"..."}
            raw_targets = msg.get("targets")
            if raw_targets is None:
                raw_targets = msg.get("conversations")
            if isinstance(raw_targets, str):
                raw_targets = [raw_targets]
            targets = [t.strip() for t in (raw_targets or [])
                       if isinstance(t, str) and t.strip()][:adaptive.MAX_HINT_TARGETS]
            hint_payload = {
                "source": self.m.name,
                "ts": float(self.clock()),
                "targets": targets,
                "reason": adaptive.sanitize_reason(msg.get("reason"), default="hint"),
            }
            self.hints.append(hint_payload)
            if self.on_hint is not None:
                self.on_hint(self.m.name, hint_payload)
        else:
            self.stats["invalid"] += 1

    def _mention_anywhere(self, unit: dict, e) -> bool:
        """没勾选的会话里 @我 的那一条消息照样写盘（用户 2026-10-23 同意放宽隐私边界，只放这一条）。
        要求：该来源开了 mention_anywhere_sources；会话没被拉黑；正文里确实 @ 了我的名字（核心自己判断，
        不信插件给的原因）。"""
        if not settings.mention_anywhere(self.m.name):
            return False
        if self.whitelist.status(self.m.name, unit["id"]) == "denied":
            return False
        return related.mentions_me(e.text, related.my_names(self.store.db, self.m.name))

    def _context_of(self, unit: dict, e, selected: bool) -> bool | None:
        """插件标了 `extra.context_of`（锚点事件 id）的上下文：@我 / 我发的那条消息前后的消息、所在 thread
        （用户 2026-10-30 同意：与我相关的消息带上下文入库，没勾选的会话也算，拉黑的除外）。
        核心自己核对锚点，不信插件：锚点必须在同一会话、已入库，且本身是我发的或正文 @ 了我。
        返回 True 放行、False 不放行、None 锚点还没入库（先挂起，本批结束再判）。"""
        anchor_id = e.extra.get("context_of")
        if not isinstance(anchor_id, str) or not anchor_id:
            return False
        if self.whitelist.status(self.m.name, unit["id"]) == "denied":
            return False
        if not selected and not settings.mention_anywhere(self.m.name):
            return False
        anchor = self.store.get(self.m.name, anchor_id)
        if anchor is None:
            return None
        if anchor["conv_id"] != e.conversation.get("id"):
            return False
        return bool(anchor["is_me"]) or related.mentions_me(
            anchor["text"], related.my_names(self.store.db, self.m.name))

    def _admit_context(self, raw: dict, unit: dict, e, selected: bool) -> str:
        """"yes" 入库；"later" 已挂起；"no" 不要。"""
        ok = self._context_of(unit, e, selected)
        if ok is None and not self.finishing:
            self.deferred.append(raw)
            return "later"
        return "yes" if ok else "no"

    def finish(self) -> None:
        """处理挂起的上下文事件：这时本批的锚点都已入库，还找不到锚点的就丢。"""
        self.finishing = True
        pending, self.deferred = self.deferred, []
        for raw in pending:
            self._event(raw)

    def _event(self, raw: dict) -> None:
        try:
            e = parse_event(raw, source=self.m.name)
        except EventError:
            self.stats["invalid"] += 1
            return
        conv = e.conversation
        unit = conv.get("unit") if isinstance(conv.get("unit"), dict) else conv
        allowed, scope = self.whitelist.allowed_unit(self.m.name, unit)
        if not allowed and not self._mention_anywhere(unit, e):
            admit = self._admit_context(raw, unit, e, selected=False)
            if admit != "yes":
                if admit == "no":
                    self.stats["dropped"] += 1   # 不在白名单：只在内存里出现过，不写盘
                return
        if allowed and scope == "related" and not related.is_related(
                self.store.db, e, batch_threads=self.batch_threads):
            admit = self._admit_context(raw, unit, e, selected=True)
            if admit != "yes":
                if admit == "no":
                    self.stats["filtered"] += 1  # 「与我相关」范围：内容只在内存里出现过，不写盘
                return
        result = self.store.upsert(e)
        self.stats["stored" if result in ("inserted", "updated") else "unchanged"] += 1
        if result == "inserted":
            try:
                ev_ts = datetime.fromisoformat(e.ts).timestamp()
                lag_ms = max(0.0, (float(self.clock()) - ev_ts) * 1000.0)
                self.ingest_lags_ms.append(lag_ms)
            except (TypeError, ValueError):
                pass
        self.store.health_update(self.m.name, last_event=now())


def plugin_env(m: Manifest, cursor, *, run_mode: str = "full",
               targets: list[str] | None = None, trigger: str | None = None,
               quiet_hours: bool = False, timeout: int | None = None) -> dict:
    env = dict(os.environ)
    eff_timeout = m.timeout if timeout is None else timeout
    env.update(
        PYTHONUTF8="1",
        PYTHONIOENCODING="utf-8",
        MEMLOG_CURSOR=json.dumps(cursor),
        MEMLOG_STATE_DIR=str(paths.state_dir()),
        MEMLOG_ALLOW_FILE=str(paths.allow_file(m.name)),
        MEMLOG_SCOPE_FILE=str(paths.scope_file(m.name)),
        MEMLOG_REPO=str(paths.REPO),
        MEMLOG_TIMEOUT=str(eff_timeout),           # 插件据此留出余量，到点前先交已完成的部分
        MEMLOG_PROTOCOL_VERSION=adaptive.PROTOCOL_VERSION,
        MEMLOG_RUN_MODE=run_mode,                  # full | partial | quick
        MEMLOG_QUIET_HOURS="1" if quiet_hours else "0",
    )
    if trigger:
        env["MEMLOG_TRIGGER"] = adaptive.sanitize_reason(trigger, default=run_mode)
    if targets is not None:
        env["MEMLOG_TARGETS"] = json.dumps(list(targets), ensure_ascii=False)
    else:
        env.pop("MEMLOG_TARGETS", None)
    return env


def _batch_threads(lines: list[str]) -> set[str]:
    """本批插件输出里，「我发过言」的 thread_id 集合（用于 related 判断）。"""
    threads: set[str] = set()
    for line in lines:
        try:
            msg = json.loads(line)
        except json.JSONDecodeError:
            continue
        if not isinstance(msg, dict) or msg.get("type") != "event":
            continue
        event = msg.get("event") or {}
        thread_id = event.get("thread_id")
        actor = event.get("actor") or {}
        if thread_id and actor.get("is_me"):
            threads.add(str(thread_id))
    return threads


TASKPOLICY = "/usr/sbin/taskpolicy"
# 按 App 的资源策略、最高吞吐 / 延迟档、磁盘不限速来跑
FOREGROUND = [TASKPOLICY, "-a", "-t", "0", "-l", "0", "-d", "default"]


def foreground(command: list[str]) -> list[str]:
    """核心由 launchd 以 ProcessType=Background 启动，插件和图片识别都受后台限速：只用能效核、磁盘读写限速，
    同样的活慢 5～8 倍（QQ 一轮 2 秒 → 40 秒，2026-10-28 实测）。进程自己 setpriority 解不掉（launchd
    用的是 QoS 上限，不是 PRIO_DARWIN_BG），用 taskpolicy 包一层启动才行（实测与 Standard 一样快）。
    定时采集保持后台，不和用户抢；agent 在等的「立刻采一轮」才这样跑。"""
    return FOREGROUND + list(command) if os.path.exists(TASKPOLICY) else list(command)


QUICK_TIMEOUT = 60          # 快速轮最多跑这么久


def run_poll(m: Manifest, store: Store, whitelist: Whitelist, alert=None, urgent: bool = False,
             quick: bool = False, partial: bool = False, targets: list[str] | None = None,
             trigger: str | None = None, quiet_hours: bool = False,
             clock=time.time, mono=time.monotonic,
             was_interrupted_by_sleep=None, on_hint=None) -> dict:
    """跑一轮 poll 插件。返回入库统计，另带 `outcome`：ok / partial / failed / timeout / killed / sleep_interrupted，
    以及 `run_mode`、`exec_ms`、`ingest_lag_ms` 供核心调度与脱敏指标使用。

    三种轮次：
    - full（默认）：正常完整轮或手动刷新（urgent=True 跳出后台限速）；成功推进游标并写 last_ok。
    - quick（quick=True）：get_unread 要的快速轮（MEMLOG_QUICK=1、MEMLOG_RUN_MODE=quick）；不推进全局游标、不写 last_ok。
    - partial（partial=True）：变化提示触发的局部轮（MEMLOG_RUN_MODE=partial、MEMLOG_TARGETS=[...]）；
      只允许在原授权白名单范围内入库（Handler 照常校验白名单与三档范围），严禁推进全局游标、不写 last_ok。

    was_interrupted_by_sleep：可选回调 (started_wall, ended_wall) -> bool；仅在真实系统休眠跨过本轮
    且本轮异常中止（failed/timeout/killed）时返回 sleep_interrupted，不推进游标、不污染故障状态。"""
    if quick and partial:
        partial = False
    run_mode = "quick" if quick else ("partial" if partial else "full")
    eff_trigger = trigger or ("manual_quick" if quick else ("manual" if urgent else ("hint" if partial else "scheduled")))
    handler = Handler(m, store, whitelist, alert, on_hint=on_hint, clock=clock)
    timed_out = False
    started = mono()
    started_wall = clock()
    pol = adaptive.policy_for(m) if partial else None
    timeout = m.timeout
    if quick:
        timeout = min(m.timeout, QUICK_TIMEOUT)
    elif partial and pol is not None:
        timeout = min(m.timeout, pol.partial_timeout)
    with open(paths.log_dir() / f"{m.name}.log", "a", encoding="utf-8", errors="replace") as log:
        # 只有手动/agent 在等的 urgent 或 quick 才切前台；后台变化提示触发的 partial 保持后台 QoS
        command = foreground(m.command) if urgent or quick else m.command
        env = plugin_env(
            m,
            store.get_cursor(m.name),
            run_mode=run_mode,
            targets=targets if partial else None,
            trigger=eff_trigger,
            quiet_hours=quiet_hours,
            timeout=timeout,
        )
        if quick:
            env["MEMLOG_QUICK"] = "1"
        else:
            env.pop("MEMLOG_QUICK", None)
        proc = subprocess.Popen(
            command, cwd=m.dir, env=env, stdout=subprocess.PIPE, stderr=log,
            text=True, encoding="utf-8", errors="replace", **no_window(),
        )
        try:
            out, _ = proc.communicate(timeout=timeout)
        except subprocess.TimeoutExpired:
            timed_out = True
            proc.kill()
            out, _ = proc.communicate()
    ended_wall = clock()
    exec_ms = max(0, int(round((mono() - started) * 1000)))
    sleep_interrupted = False
    if proc.returncode not in (0, PARTIAL_EXIT) and was_interrupted_by_sleep is not None:
        try:
            sleep_interrupted = bool(was_interrupted_by_sleep(started_wall, ended_wall))
        except Exception:
            sleep_interrupted = False
    lines = [line for line in out.splitlines() if line.strip()]
    handler.batch_threads = _batch_threads(lines)
    for line in lines:
        if sleep_interrupted:
            try:
                msg = json.loads(line)
                if isinstance(msg, dict) and msg.get("type") in ("error", "alert"):
                    continue   # 睡前在途任务因真实系统休眠被打断：不把断网报错写成故障或弹告警
            except json.JSONDecodeError:
                pass
        handler.handle_line(line)
    handler.finish()
    # 局部轮（partial）和快速轮（quick）绝不推进全局游标、不写 last_ok，避免漏掉未扫描会话或掩盖完整轮故障
    allow_cursor = not partial and not quick
    if proc.returncode == 0:
        if allow_cursor and handler.cursor is not None:
            store.set_cursor(m.name, handler.cursor)
        if run_mode == "full":
            store.health_update(m.name, last_ok=now())
        outcome = "ok"
    elif proc.returncode == PARTIAL_EXIT:
        if allow_cursor and handler.cursor is not None:
            store.set_cursor(m.name, handler.cursor)
        if not handler.saw_error and run_mode == "full":
            store.health_update(m.name, last_error=PARTIAL_ERROR_MSG, last_error_at=now())
        outcome = "partial"
    elif sleep_interrupted:
        # 真实休眠打断了睡前在途轮次：不推进游标、不写 last_error，唤醒后从原游标恢复
        outcome = "sleep_interrupted"
    elif timed_out:
        if run_mode == "full":
            store.health_update(m.name, last_error=f"timeout after {timeout}s", last_error_at=now())
        outcome = "timeout"
    elif proc.returncode > 0:
        # 插件已经报了原因（网络不可用 / 限流 / 登录失效）就保留它，不用「exit 1」盖掉（2026-11-02：
        # 周末 40 多次 Slack 失败只剩 exit 1，查不出是不是断网）
        reason = f"{handler.error}（exit {proc.returncode}）" if handler.error else f"exit {proc.returncode}"
        if run_mode == "full":
            store.health_update(m.name, last_error=reason[:500], last_error_at=now())
        outcome = "failed"
    else:
        outcome = "killed"
    # 每轮一行耗时：被核心超时杀掉的轮次插件自己来不及写，由核心补上（2026-10-23 Slack 跑满 900 秒查不到原因）
    stats = " ".join(f"{k}={v}" for k, v in handler.stats.items() if v)
    if handler.error and outcome not in ("ok", "sleep_interrupted"):
        stats = f"{stats} 原因：{handler.error}".strip()
    tag = "（快速）" if quick else ("（局部）" if partial else ("（立即采集）" if urgent else ""))
    with open(paths.log_dir() / f"{m.name}.log", "a", encoding="utf-8", errors="replace") as log:
        log.write(f"[core] {now()} {m.name}{tag} {outcome} 用时 {exec_ms / 1000:.1f}s {stats}\n")
    return {
        **handler.stats,
        "outcome": outcome,
        "run_mode": run_mode,
        "exec_ms": exec_ms,
        "ingest_lag_ms": adaptive.summarize_ingest_lags(handler.ingest_lags_ms),
    }
