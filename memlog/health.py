import json
import threading
import time
from datetime import datetime, timezone

from memlog import adaptive, paths, settings
from memlog.fsutil import replace_file
from memlog.notify import notify as system_notify
from memlog.plugin import PARTIAL_ERROR_MSG, Manifest
from memlog.store import Store
from memlog.wake import awake_elapsed, sleep_overlap

ALERT_COOLDOWN = 3600
ALERT_LOG_SIZE = 50
CRASH_WINDOW, CRASH_LIMIT = 600, 5
PENDING_EVERY = 600        # 待确认账号数多久重算一次


def _parse_ts(ts: str | None) -> float | None:
    if not ts:
        return None
    try:
        return datetime.fromisoformat(ts).timestamp()
    except ValueError:
        return None


def _age(ts: str | None, *, now_ts: float | None = None,
         sleeps: list[tuple[float, float]] | None = None) -> float:
    """距 ts 的有效经过秒数：提供 sleeps 时扣除真实系统休眠时长；否则按墙钟计算。"""
    if not ts:
        return float("inf")
    cur = time.time() if now_ts is None else now_ts
    since = datetime.fromisoformat(ts).timestamp()
    if sleeps:
        return awake_elapsed(since, cur, sleeps)
    return cur - since


def _slept_since(ts: str | None, *, now_ts: float | None = None,
                 sleeps: list[tuple[float, float]] | None = None) -> float:
    if not ts or not sleeps:
        return 0.0
    cur = time.time() if now_ts is None else now_ts
    return sleep_overlap(datetime.fromisoformat(ts).timestamp(), cur, sleeps)


def active_error(r: dict) -> str | None:
    """还没恢复的错误：错误发生在最近一次成功之后才算。成功之后旧错误不再显示（status 一直挂着
    「timeout after 900s」其实早就好了，2026-10-23）。"""
    err, err_at, ok = r.get("last_error"), r.get("last_error_at"), r.get("last_ok")
    if not err:
        return None
    if ok and err_at and err_at <= ok:         # 不知道错误什么时候发生的，宁可照常显示
        return None
    return err


class Health:
    def __init__(self, store: Store, manifests: list[Manifest], notify=system_notify):
        self.store, self.manifests, self._notify = store, {m.name: m for m in manifests}, notify
        self.last_sent: dict[str, float] = {}
        self._pending: tuple[float, int] = (0.0, 0)      # (算的时间, 待确认账号数)
        self._status_lock = threading.Lock()

    def alert(self, key: str, message: str) -> None:
        if time.time() - self.last_sent.get(key, 0) < ALERT_COOLDOWN:
            return
        self.last_sent[key] = time.time()
        if settings.load()["notifications"]:       # 菜单栏关掉通知后只记录，不弹
            self._notify("memlog", message)
        self._log_alert(key, message)

    def _log_alert(self, key: str, message: str) -> None:
        """菜单栏「最近提醒」读这个文件；系统通知点掉之后还能回看。只保留最近 ALERT_LOG_SIZE 条。"""
        f = paths.state_dir() / "alerts.jsonl"
        f.parent.mkdir(parents=True, exist_ok=True)
        lines = f.read_text(encoding="utf-8").splitlines() if f.exists() else []
        lines.append(json.dumps({"ts": datetime.now(timezone.utc).isoformat(), "key": key, "message": message},
                                ensure_ascii=False))
        f.write_text("\n".join(lines[-ALERT_LOG_SIZE:]) + "\n", encoding="utf-8")

    def evaluate(self, paused: bool = False, woke_recently: bool = False,
                 sleeps: list[tuple[float, float]] | None = None,
                 now_ts: float | None = None,
                 catching_up: set[str] | None = None,
                 tz=None,
                 quiet_left_at: float | None = None) -> None:
        """woke_recently：刚睡醒（memlog/wake.py）。睡着时各源本来就采不了，扣除真实休眠时间并给醒来宽限期，
        这段时间不报「没有成功」；崩溃提醒照报。catching_up：正在分块续采且无真实错误的源。"""
        if paused:                                # 暂停期间各源本来就不采集，不报「停了」
            return
        cur = time.time() if now_ts is None else now_ts
        rows = {r["plugin"]: r for r in self.store.health()}
        disabled = set(settings.load()["disabled_sources"])
        active_catchup = catching_up or set()
        quiet_cfg = settings.quiet_hours()
        for name, m in self.manifests.items():
            if name in disabled:                  # 用户在菜单栏停用的源，不报「停了」
                continue
            r = rows.get(name, {})
            last = r.get("last_heartbeat") if m.kind == "stream" else r.get("last_ok")
            age = _age(last, now_ts=cur, sleeps=sleeps)
            stale_after = adaptive.effective_stale_after(
                m, now_ts=cur, config=quiet_cfg, tz=tz, last_ok_ts=_parse_ts(last),
                quiet_left_at=quiet_left_at,
            )
            err = active_error(r)
            in_clean_catchup = name in active_catchup and (err is None or err == PARTIAL_ERROR_MSG)
            if age > stale_after and not woke_recently and not in_clean_catchup:
                minutes = "从未成功" if age == float("inf") else f"已 {int(age // 60)} 分钟没有成功"
                detail = f"（最近错误：{err}）" if err else ""
                self.alert(f"{name}:stale", f"{name} 采集{minutes}{detail}")
            restarts = [t for t in json.loads(r.get("restarts") or "[]") if cur - t < CRASH_WINDOW]
            if len(restarts) >= CRASH_LIMIT:
                self.alert(f"{name}:crash", f"{name} 插件 10 分钟内崩溃了 {len(restarts)} 次")

    def today_counts(self) -> dict[str, int]:
        """各来源今天新增的条数。状态页和状态文件都要用，整理周期里只数一遍。"""
        today = datetime.now(timezone.utc).replace(hour=0, minute=0, second=0, microsecond=0).isoformat()
        return {name: self.store.count_since(name, today) for name in self.manifests}

    def write_status_json(self, paused: dict | None, counts: dict[str, int] | None = None,
                          woke_recently: bool = False,
                          sleeps: list[tuple[float, float]] | None = None,
                          now_ts: float | None = None,
                          recovery: dict | None = None,
                          source_states: dict[str, str] | None = None,
                          tz=None,
                          quiet_left_at: float | None = None) -> None:
        """菜单栏程序读的状态文件（每次整理周期或恢复状态变化时写一次）。"""
        cur = time.time() if now_ts is None else now_ts
        counts = self.today_counts() if counts is None else counts
        rows = {r["plugin"]: r for r in self.store.health()}
        disabled = set(settings.load()["disabled_sources"])
        quiet_cfg = settings.quiet_hours()
        states = source_states or {}
        sources = []
        for name, m in self.manifests.items():
            r = rows.get(name, {})
            last = r.get("last_heartbeat") if m.kind == "stream" else r.get("last_ok")
            enabled = name not in disabled
            age = _age(last, now_ts=cur, sleeps=sleeps)
            stale_after = adaptive.effective_stale_after(
                m, now_ts=cur, config=quiet_cfg, tz=tz, last_ok_ts=_parse_ts(last),
                quiet_left_at=quiet_left_at,
            )
            err = active_error(r)
            s_state = states.get(name) if (enabled and paused is None) else None
            clean_partial = (err == PARTIAL_ERROR_MSG and s_state == "syncing")
            shown_err = None if clean_partial else err
            recovering = enabled and paused is None and shown_err is None and (
                s_state in ("syncing", "waiting_network")
                or (woke_recently and last is not None)
            )
            ok = not enabled or age <= stale_after or recovering
            if not enabled:
                final_state = "disabled"
            elif s_state in ("syncing", "waiting_network") and shown_err is None:
                final_state = s_state
            elif not ok:
                final_state = "error"
            else:
                final_state = "ok"
            sources.append({"name": name, "ok": ok, "last": last,
                            "today": counts.get(name, 0), "error": shown_err,
                            "enabled": enabled, "state": final_state})
        effective_recovery = None if paused is not None else recovery
        data = {"updated": datetime.fromtimestamp(cur, timezone.utc).isoformat(), "paused": paused,
                "recovery": effective_recovery,
                "quiet_hours": adaptive.quiet_status(now_ts=cur, config=quiet_cfg, tz=tz),
                "sources": sources,
                "pending_people": self.pending_people()}              # 菜单栏显示「N 个账号待确认是谁」
        f = paths.state_dir() / "status.json"
        with self._status_lock:
            f.parent.mkdir(parents=True, exist_ok=True)
            tmp = f.with_suffix(".tmp")
            tmp.write_text(json.dumps(data, ensure_ascii=False), encoding="utf-8")
            replace_file(tmp, f)

    def pending_people(self) -> int:
        """待确认的账号数。要把 QQ 的事件过一遍（库的大半），而建议一小时才更新一次：十分钟算一次就够，
        不用每分钟都算。"""
        from memlog import people
        at, n = self._pending
        if time.time() - at >= PENDING_EVERY:
            n = people.pending_count(self.store.db)
            self._pending = (time.time(), n)
        return n

    def write_status_page(self, counts: dict[str, int] | None = None) -> None:
        """本地 Markdown 状态页。表格内容没变就不写：避免每分钟只因为「更新于」时间变化而重复落盘。"""
        counts = self.today_counts() if counts is None else counts
        rows = {r["plugin"]: r for r in self.store.health()}
        head = ["# memlog 状态", "", f"更新于 {datetime.now().strftime('%Y-%m-%d %H:%M')}", ""]
        lines = ["| 源 | 最近成功 / 心跳 | 最近事件 | 今日新增 | 最近错误 |", "|---|---|---|---|---|"]
        disabled = set(settings.load()["disabled_sources"])
        for name, m in self.manifests.items():
            r = rows.get(name, {})
            ok = r.get("last_heartbeat") if m.kind == "stream" else r.get("last_ok")
            label = f"{name}（已停用）" if name in disabled else name
            lines.append(f"| {label} | {_fmt(ok)} | {_fmt(r.get('last_event'))} | "
                         f"{counts.get(name, 0)} | {(active_error(r) or '')[:60]} |")
        f = paths.vault_memlog_dir() / "状态.md"
        f.parent.mkdir(parents=True, exist_ok=True)
        table = "\n".join(lines) + "\n"
        try:
            if f.read_text(encoding="utf-8").endswith("\n\n" + table):
                return
        except OSError:
            pass
        f.write_text("\n".join(head + lines) + "\n", encoding="utf-8")


def _fmt(ts):
    if not ts:
        return "—"
    return datetime.fromisoformat(ts).astimezone().strftime("%m-%d %H:%M")
