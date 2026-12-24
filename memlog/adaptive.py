"""自适应采集核心（v0.3.0 第一阶段）：休息时间、变化提示防抖合并、局部刷新预算、熔断回退与脱敏指标。

设计原则：
- 休息时间（本地时区，支持跨夜如 22:00–08:00）：默认关闭；开启后仅降频不停止，不覆盖显式暂停。
- 变化提示：只触发声明了 ``partial_refresh`` 能力的插件的局部轮；旧插件优雅忽略，仍按完整轮采集。
- 局部轮约束：不推进全局游标、不延后完整轮、不写 last_ok、仅在原授权白名单范围内。
- 资源预算与回退：每源单活、防抖合并、最小间隔 + 小时配额、连续失败自动熔断回退到完整轮。
- 指标脱敏：仅记录轮次/触发原因/执行耗时/排队等待/真实入库延迟分位数与条数统计，不保留任何消息正文或会话名。
"""
from __future__ import annotations

import json
import os
import re
import threading
import time
from collections import deque
from dataclasses import dataclass
from datetime import datetime, timezone
from pathlib import Path
from typing import Any

from memlog import paths, settings
from memlog.fsutil import replace_file

PROTOCOL_VERSION = "2"

QUIET_INTERVAL_MULTIPLIER = 3
QUIET_MAX_INTERVAL = 3600
QUIET_STALE_MULTIPLIER = 2

DEFAULT_LOCAL_DEBOUNCE = 2.0
DEFAULT_NETWORK_DEBOUNCE = 5.0
DEFAULT_MAX_DEBOUNCE = 15.0
DEFAULT_LOCAL_MIN_PARTIAL_INTERVAL = 10.0
DEFAULT_NETWORK_MIN_PARTIAL_INTERVAL = 30.0
DEFAULT_LOCAL_MAX_PARTIALS_PER_HOUR = 120
DEFAULT_NETWORK_MAX_PARTIALS_PER_HOUR = 60
DEFAULT_PARTIAL_TIMEOUT = 60

MAX_CONCURRENT_PARTIALS = 2
MAX_HINT_TARGETS = 50
PARTIAL_CIRCUIT_LIMIT = 3
METRICS_MAX_LINES = 2000

_REASON_RE = re.compile(r"[^A-Za-z0-9_.:-]+")


def _clamp_float(val: Any, default: float, lo: float, hi: float) -> float:
    try:
        f = float(val)
    except (TypeError, ValueError):
        return default
    return max(lo, min(hi, f))


def _clamp_int(val: Any, default: int, lo: int, hi: int) -> int:
    try:
        i = int(val)
    except (TypeError, ValueError):
        return default
    return max(lo, min(hi, i))


def sanitize_reason(reason: Any, default: str = "hint") -> str:
    """将触发原因清洗为短标签，避免误把消息正文或路径写进指标/环境。"""
    if not isinstance(reason, str):
        return default
    cleaned = _REASON_RE.sub("_", reason.strip()).strip("_")
    return (cleaned[:48] or default)


@dataclass(frozen=True)
class AdaptivePolicy:
    debounce_seconds: float
    max_debounce_seconds: float
    min_partial_interval: float
    max_partials_per_hour: int
    partial_timeout: int


@dataclass(frozen=True)
class ProbeSpec:
    enabled: bool
    interval: float
    pause_in_quiet: bool = True
    require_cursor: bool = True


def probe_spec_for(m) -> ProbeSpec | None:
    """解析 manifest 可选的 [adaptive.probe] 定时轻探测配置；默认关闭，未显式启用返回 None。"""
    if not supports_partial(m):
        return None
    raw_adaptive = getattr(m, "adaptive", None)
    if not isinstance(raw_adaptive, dict):
        return None
    raw = raw_adaptive.get("probe")
    if not isinstance(raw, dict) or not bool(raw.get("enabled", False)):
        return None
    interval = _clamp_float(raw.get("interval"), 90.0, 30.0, 600.0)
    return ProbeSpec(
        enabled=True,
        interval=interval,
        pause_in_quiet=bool(raw.get("pause_in_quiet", True)),
        require_cursor=bool(raw.get("require_cursor", True)),
    )


class PeriodicProbeScheduler:
    """可选、默认关闭的通用定时轻探测调度器（纯内存，由 Supervisor.tick() 托管）。

    仅对在 manifest [adaptive.probe] 中显式设置 enabled=true 的来源生效：
    - 休息时间默认停止热轮（pause_in_quiet=true），保留完整轮兜底；
    - 冷启动未建游标前不探测（require_cursor=true）；
    - 即将到期执行完整轮时不挤占完整轮；
    - 每次产出标准变化提示交给 HintCoordinator，统一受防抖、最小间隔、小时预算与熔断约束。
    """

    def __init__(self) -> None:
        self._last_at: dict[str, float] = {}

    def reset(self, source: str) -> None:
        self._last_at.pop(source, None)

    def mark_full_done(self, source: str, now_t: float) -> None:
        """完整轮刚跑完，重置探测计时起点，避免刚跑完完整轮立刻重复轻探测。"""
        self._last_at[source] = float(now_t)

    def poll(
        self,
        m,
        now_t: float,
        *,
        quiet_active: bool = False,
        has_cursor: bool = False,
        next_full_at: float = 0.0,
    ) -> tuple[dict | None, str]:
        spec = probe_spec_for(m)
        if spec is None:
            return None, "disabled"
        if spec.pause_in_quiet and quiet_active:
            return None, "quiet_hours"
        if spec.require_cursor and not has_cursor:
            return None, "no_cursor"
        # 完整轮即将到期（<= min(15s, interval * 0.25)）时不发轻探测，绝不挤占完整轮
        guard = min(15.0, spec.interval * 0.25)
        if next_full_at <= now_t + guard:
            return None, "full_imminent"
        last = self._last_at.get(m.name)
        if last is None:
            self._last_at[m.name] = float(now_t)
            return None, "armed"
        if (now_t - last) < spec.interval:
            return None, "interval"
        self._last_at[m.name] = float(now_t)
        return {
            "source": m.name,
            "ts": float(now_t),
            "targets": [],
            "reason": "periodic_probe",
        }, "due"


def policy_for(m) -> AdaptivePolicy:
    """根据 manifest 的 network 标记与可选 [adaptive] 配置生成安全钳位后的策略。"""
    raw = getattr(m, "adaptive", None) or {}
    net = bool(getattr(m, "network", False))
    debounce = _clamp_float(
        raw.get("debounce_seconds"),
        DEFAULT_NETWORK_DEBOUNCE if net else DEFAULT_LOCAL_DEBOUNCE,
        0.5, 60.0,
    )
    max_debounce = _clamp_float(
        raw.get("max_debounce_seconds"),
        max(DEFAULT_MAX_DEBOUNCE, debounce),
        debounce, 120.0,
    )
    min_interval = _clamp_float(
        raw.get("min_partial_interval"),
        DEFAULT_NETWORK_MIN_PARTIAL_INTERVAL if net else DEFAULT_LOCAL_MIN_PARTIAL_INTERVAL,
        1.0, 600.0,
    )
    max_per_hour = _clamp_int(
        raw.get("max_partials_per_hour"),
        DEFAULT_NETWORK_MAX_PARTIALS_PER_HOUR if net else DEFAULT_LOCAL_MAX_PARTIALS_PER_HOUR,
        1, 600,
    )
    partial_timeout = _clamp_int(
        raw.get("partial_timeout"),
        DEFAULT_PARTIAL_TIMEOUT,
        5, min(int(getattr(m, "timeout", 600)), 300),
    )
    return AdaptivePolicy(
        debounce_seconds=debounce,
        max_debounce_seconds=max_debounce,
        min_partial_interval=min_interval,
        max_partials_per_hour=max_per_hour,
        partial_timeout=partial_timeout,
    )


def supports_partial(m) -> bool:
    caps = getattr(m, "capabilities", ()) or ()
    return "partial_refresh" in caps


# ── 休息时间（本地时区，支持跨夜）──────────────────────────────────────────

def _hhmm_to_minutes(hhmm: str) -> int:
    h, m = settings.normalize_hhmm(hhmm).split(":")
    return int(h) * 60 + int(m)


def is_quiet_hours(now_ts: float | None = None, config: dict | None = None, tz=None) -> bool:
    """判断给定时刻（按本地时区或指定 tz）是否处于休息时间窗口内。

    边界约定：[start, end) 左闭右开。
    - 同日窗口（start < end，如 13:00–14:00）：start <= t < end
    - 跨夜窗口（start > end，如 22:00–08:00）：t >= start or t < end
    """
    cfg = settings.quiet_hours() if config is None else config
    if not cfg.get("enabled"):
        return False
    try:
        start_m = _hhmm_to_minutes(cfg.get("start", settings.QUIET_DEFAULT_START))
        end_m = _hhmm_to_minutes(cfg.get("end", settings.QUIET_DEFAULT_END))
    except ValueError:
        return False
    if start_m == end_m:
        return False
    ts = time.time() if now_ts is None else now_ts
    dt = datetime.fromtimestamp(ts, tz=tz) if tz is not None else datetime.fromtimestamp(ts).astimezone()
    cur_m = dt.hour * 60 + dt.minute
    if start_m < end_m:
        return start_m <= cur_m < end_m
    return cur_m >= start_m or cur_m < end_m


def quiet_status(now_ts: float | None = None, config: dict | None = None, tz=None) -> dict:
    cfg = settings.quiet_hours() if config is None else config
    return {
        "enabled": bool(cfg.get("enabled", False)),
        "active": is_quiet_hours(now_ts=now_ts, config=cfg, tz=tz),
        "start": cfg.get("start", settings.QUIET_DEFAULT_START),
        "end": cfg.get("end", settings.QUIET_DEFAULT_END),
    }


def quiet_interval_for(m) -> int:
    """某来源在休息时间内的降频周期（降频不停止）。"""
    explicit = getattr(m, "quiet_interval", None)
    base = max(1, int(getattr(m, "interval", 900)))
    if isinstance(explicit, int) and explicit > 0:
        return max(base, explicit)
    return min(base * QUIET_INTERVAL_MULTIPLIER, max(base, QUIET_MAX_INTERVAL))


def effective_interval(m, now_ts: float | None = None, config: dict | None = None, tz=None) -> int:
    """当前时刻生效的完整轮采集间隔。"""
    base = max(1, int(getattr(m, "interval", 900)))
    if is_quiet_hours(now_ts=now_ts, config=config, tz=tz):
        return quiet_interval_for(m)
    return base


def effective_stale_after(m, now_ts: float | None = None, config: dict | None = None, tz=None,
                          last_ok_ts: float | None = None,
                          quiet_left_at: float | None = None) -> int:
    """健康判定生效的过期阈值：休息时间降频不触发误报，但连续失败超过降频阈值照常报警。

    规则：
    - 当前处于休息时间，或刚刚离开/中途关闭休息时间（距离开未满一个正常周期，且上次成功在离开之前）：
      返回 max(m.stale_after, quiet_interval_for(m) * QUIET_STALE_MULTIPLIER)。
    - 未开启休息时间且不在刚刚关闭的过渡期内：原样返回 m.stale_after。
    - stream 插件不走 poll 降频，始终使用原 stale_after。
    """
    base_stale = int(getattr(m, "stale_after", 1800))
    if getattr(m, "kind", "poll") != "poll":
        return base_stale
    ts = time.time() if now_ts is None else now_ts
    base_iv = max(1, int(getattr(m, "interval", 900)))
    if (quiet_left_at is not None and ts >= quiet_left_at
            and (ts - quiet_left_at) < base_iv
            and last_ok_ts is not None and last_ok_ts <= quiet_left_at):
        return max(base_stale, quiet_interval_for(m) * QUIET_STALE_MULTIPLIER)
    cfg = settings.quiet_hours() if config is None else config
    if not cfg.get("enabled"):
        return base_stale
    in_quiet = is_quiet_hours(now_ts=ts, config=cfg, tz=tz)
    just_left_quiet = False
    if not in_quiet and last_ok_ts is not None and ts > last_ok_ts:
        # 刚出休息时间一个正常周期内，且上次成功在休息时间内：给一次正常轮次追上，不误报
        if is_quiet_hours(now_ts=last_ok_ts, config=cfg, tz=tz) and is_quiet_hours(now_ts=ts - base_iv, config=cfg, tz=tz):
            just_left_quiet = True
    if in_quiet or just_left_quiet:
        return max(base_stale, quiet_interval_for(m) * QUIET_STALE_MULTIPLIER)
    return base_stale


# ── 变化提示防抖合并 + 资源预算 + 熔断 ─────────────────────────────────────

@dataclass
class PendingHint:
    first_at: float
    last_at: float
    targets: list[str]
    reason: str
    count: int


@dataclass
class PartialPlan:
    targets: list[str]
    reason: str
    first_hint_at: float
    hint_count: int


class HintCoordinator:
    """每源变化提示的防抖合并、预算限流与连续失败熔断器（纯内存状态，线程安全）。"""

    def __init__(self) -> None:
        self._lock = threading.Lock()
        self._pending: dict[str, PendingHint] = {}
        self._last_partial_at: dict[str, float] = {}
        self._recent_partials: dict[str, deque[float]] = {}
        self._partial_failures: dict[str, int] = {}
        self._circuit_open: set[str] = set()

    def add_hints(self, source: str, hints: list[dict], now_t: float) -> int:
        """合并一批新到达的变化提示，返回新增计数。"""
        if not hints:
            return 0
        with self._lock:
            cur = self._pending.get(source)
            targets: list[str] = list(cur.targets) if cur else []
            seen = set(targets)
            reason = cur.reason if cur else "hint"
            first_at = cur.first_at if cur else now_t
            last_at = cur.last_at if cur else now_t
            count = cur.count if cur else 0
            for h in hints:
                if not isinstance(h, dict):
                    continue
                h_ts = h.get("ts")
                try:
                    ts_val = float(h_ts) if h_ts is not None else now_t
                except (TypeError, ValueError):
                    ts_val = now_t
                # 防止未来时间戳污染等待时长
                ts_val = min(ts_val, now_t)
                if ts_val < first_at:
                    first_at = ts_val
                if now_t > last_at:
                    last_at = now_t
                raw_targets = h.get("targets")
                if raw_targets is None:
                    raw_targets = h.get("conversations")
                if isinstance(raw_targets, str):
                    raw_targets = [raw_targets]
                if isinstance(raw_targets, list):
                    for t in raw_targets:
                        if isinstance(t, str) and t.strip() and t.strip() not in seen:
                            if len(targets) < MAX_HINT_TARGETS:
                                clean = t.strip()
                                targets.append(clean)
                                seen.add(clean)
                if h.get("reason"):
                    reason = sanitize_reason(h.get("reason"), default=reason)
                count += 1
            if count > (cur.count if cur else 0):
                self._pending[source] = PendingHint(
                    first_at=first_at,
                    last_at=last_at,
                    targets=targets,
                    reason=reason,
                    count=count,
                )
            return count - (cur.count if cur else 0)

    def has_pending(self, source: str) -> bool:
        with self._lock:
            return source in self._pending

    def clear_pending_before(self, source: str, cutoff_ts: float) -> None:
        """完整轮启动后，清掉启动之前已合并的提示（完整轮本身已覆盖它们）。"""
        with self._lock:
            cur = self._pending.get(source)
            if cur is not None and cur.last_at <= cutoff_ts:
                self._pending.pop(source, None)

    def drop_pending(self, source: str) -> PendingHint | None:
        with self._lock:
            return self._pending.pop(source, None)

    def is_circuit_open(self, source: str) -> bool:
        with self._lock:
            return source in self._circuit_open

    def record_partial_result(self, source: str, outcome: str) -> bool:
        """记录局部轮结果；返回是否刚刚触发熔断。"""
        with self._lock:
            if outcome in ("ok", "partial"):
                self._partial_failures[source] = 0
                return False
            if outcome in ("sleep_interrupted", "killed"):
                return False
            n = self._partial_failures.get(source, 0) + 1
            self._partial_failures[source] = n
            if n >= PARTIAL_CIRCUIT_LIMIT and source not in self._circuit_open:
                self._circuit_open.add(source)
                return True
            return False

    def record_full_ok(self, source: str) -> None:
        """完整轮成功后重置局部轮熔断状态。"""
        with self._lock:
            self._partial_failures[source] = 0
            self._circuit_open.discard(source)

    def try_claim_partial(self, m, now_t: float, *, quiet_active: bool = False) -> tuple[PartialPlan | None, str | None]:
        """判断某来源的合并提示是否已满足防抖 + 预算条件。

        返回 ``(plan, block_reason)``：
        - ``(plan, None)``：可以立刻发起局部轮（已扣除预算并消费待处理提示）。
        - ``(None, None)``：无待处理提示或仍在防抖窗口内等待合并。
        - ``(None, reason)``：被拦截（``unsupported_partial`` / ``circuit_open`` / ``cooldown`` / ``budget_exhausted``）。
        """
        source = m.name
        with self._lock:
            cur = self._pending.get(source)
            if cur is None:
                return None, None
            if not supports_partial(m):
                self._pending.pop(source, None)
                return None, "unsupported_partial"
            if source in self._circuit_open:
                self._pending.pop(source, None)
                return None, "circuit_open"

            pol = policy_for(m)
            # 防抖：距离最后一条提示满 debounce，或距离第一条提示满 max_debounce
            debounced = (now_t - cur.last_at) >= pol.debounce_seconds
            starved = (now_t - cur.first_at) >= pol.max_debounce_seconds
            if not (debounced or starved):
                return None, None

            # 预算：休息时间进一步放宽最小间隔、收紧小时配额
            min_iv = pol.min_partial_interval * (QUIET_INTERVAL_MULTIPLIER if quiet_active else 1)
            max_hr = max(1, pol.max_partials_per_hour // QUIET_INTERVAL_MULTIPLIER) if quiet_active else pol.max_partials_per_hour

            last_at = self._last_partial_at.get(source)
            if last_at is not None and (now_t - last_at) < min_iv:
                return None, "cooldown"

            q = self._recent_partials.setdefault(source, deque())
            cutoff = now_t - 3600.0
            while q and q[0] < cutoff:
                q.popleft()
            if len(q) >= max_hr:
                return None, "budget_exhausted"

            # 认领并记账
            self._pending.pop(source, None)
            self._last_partial_at[source] = now_t
            q.append(now_t)
            return PartialPlan(
                targets=list(cur.targets),
                reason=cur.reason,
                first_hint_at=cur.first_at,
                hint_count=cur.count,
            ), None


# ── 可脱敏指标记录 ──────────────────────────────────────────────────────────

_metrics_lock = threading.Lock()


def metrics_path() -> Path:
    return paths.state_dir() / "metrics" / "adaptive.jsonl"


def summarize_ingest_lags(lags_ms: list[float]) -> dict | None:
    """将单轮新入库事件的真实延迟（ms）汇总为脱敏统计，不含任何事件内容。"""
    clean = sorted(max(0, int(round(x))) for x in lags_ms if x is not None)
    if not clean:
        return None
    n = len(clean)
    mid = n // 2
    p50 = clean[mid] if n % 2 == 1 else int(round((clean[mid - 1] + clean[mid]) / 2))
    return {"count": n, "min": clean[0], "p50": p50, "max": clean[-1]}


def record_metric(
    *,
    source: str,
    run_mode: str,
    trigger: str,
    outcome: str,
    exec_ms: int,
    quiet_hours: bool = False,
    target_count: int = 0,
    hint_count: int = 0,
    queue_wait_ms: int | None = None,
    ingest_lag_ms: dict | None = None,
    stats: dict | None = None,
    fallback: str | None = None,
    now_ts: float | None = None,
) -> dict:
    """追加一条脱敏运行指标到 state/metrics/adaptive.jsonl（最多保留 METRICS_MAX_LINES 行）。"""
    ts = datetime.fromtimestamp(time.time() if now_ts is None else now_ts, timezone.utc).isoformat()
    s = stats or {}
    entry: dict[str, Any] = {
        "ts": ts,
        "source": str(source),
        "run_mode": str(run_mode),
        "trigger": sanitize_reason(trigger, default="scheduled"),
        "outcome": str(outcome),
        "quiet_hours": bool(quiet_hours),
        "target_count": max(0, int(target_count)),
        "hint_count": max(0, int(hint_count)),
        "exec_ms": max(0, int(exec_ms)),
        "queue_wait_ms": None if queue_wait_ms is None else max(0, int(queue_wait_ms)),
        "ingest_lag_ms": ingest_lag_ms,
        "stored": int(s.get("stored", 0)),
        "unchanged": int(s.get("unchanged", 0)),
        "dropped": int(s.get("dropped", 0)),
        "filtered": int(s.get("filtered", 0)),
        "deleted": int(s.get("deleted", 0)),
        "invalid": int(s.get("invalid", 0)),
        "fallback": fallback,
    }
    f = metrics_path()
    line = json.dumps(entry, ensure_ascii=False, separators=(",", ":"))
    with _metrics_lock:
        try:
            f.parent.mkdir(parents=True, exist_ok=True)
            lines = f.read_text(encoding="utf-8").splitlines() if f.exists() else []
            lines.append(line)
            if len(lines) > METRICS_MAX_LINES:
                lines = lines[-METRICS_MAX_LINES:]
            tmp = f.with_suffix(".jsonl.tmp")
            tmp.write_text("\n".join(lines) + "\n", encoding="utf-8")
            replace_file(tmp, f)
        except OSError:
            pass
    return entry
