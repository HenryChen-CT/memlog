import json
import os
import select
import signal
import subprocess
import sys
import threading
import time
from datetime import datetime, timezone

from memlog import adaptive, local_watch, pause, paths, refresh, settings
from memlog.bigram import sync as bigram_sync
from memlog.agents import Sensors
from memlog.fsutil import no_window
from memlog.health import Health
from memlog.retention import apply_retention
from memlog.plugin import Handler, Manifest, discover, plugin_env, run_poll
from memlog.store import Store, now
from memlog.deja import binary as deja_bin, deja_env
from memlog.deja_bridge import DejaMCP, serve as serve_deja, sock_path as deja_sock
from memlog.vector import maintain_embeddings
from memlog.wake import WAKE_GRACE, WakeWatch, state_path as wake_state_path
from memlog.whitelist import Whitelist

STABLE_AFTER = 600
TICK = 1.0
HOUSEKEEPING_EVERY = 60
HOUSEKEEPING_SLOW = 10   # 整理一轮超过这么多秒，就把各步用时写进 daemon.log
STATUS_HEARTBEAT_EVERY = 60  # 主循环至少每这么久刷新一次 status.json，避免慢整理拖过期导致菜单栏误报「核心未运行」
BIGRAM_EVERY = 600       # 两字词索引多久核对一次
OPTIMIZE_EVERY = 3600    # pragma optimize 多久跑一次
WAKE_STAGGER = 15        # 唤醒后错峰补采间隔（秒），避免所有源同一秒并发风暴
WAKE_MAX_CONCURRENT = 2  # 唤醒恢复窗口内最多同时跑几个自动 poll，防止网络与本地 I/O 并发风暴
WAKE_INTERRUPTED_RETRY = 15  # 睡前在途任务被休眠打断后，唤醒快速重跑（不记失败、不退避）
STREAM_SLEEP_EXIT_WINDOW = 60  # stream 退出前这么久内发生过真实休眠，才视为休眠打断而非崩溃


def backoff_seconds(failures: int) -> int:
    return min(5 * 2 ** failures, 300)


POLL_RETRY_FIRST = 60      # poll 失败后第一次重试等多久；之后翻倍，最长等到原定间隔
POLL_PARTIAL_RETRY = 30    # 只完成一部分（进度已保存）时，很快接着做


def poll_retry_seconds(failures: int, interval: int) -> int:
    """连续失败第 failures 次之后，隔多久再试：1、2、4、8… 分钟，不超过插件自己的采集间隔。

    电脑休眠醒来时网络常常还没恢复（DNS 失败），第一轮必然失败；固定等一个间隔（15 分钟）太慢。
    """
    return min(POLL_RETRY_FIRST * 2 ** max(failures - 1, 0), interval)


class StreamProcess:
    def __init__(self, m: Manifest, store: Store, whitelist: Whitelist, alert,
                 was_interrupted_by_sleep=None, clock=time.time, on_hint=None):
        self.m, self.store, self.whitelist, self.alert = m, store, whitelist, alert
        self.was_interrupted_by_sleep = was_interrupted_by_sleep
        self.clock = clock
        self.on_hint = on_hint
        self.proc = None
        self.thread = None
        self.failures = 0
        self.next_start = 0.0
        self.started = 0.0

    def start_once(self) -> None:
        handler = Handler(self.m, self.store, self.whitelist, self.alert,
                          on_hint=self.on_hint, clock=self.clock)
        log = open(paths.log_dir() / f"{self.m.name}.log", "a", encoding="utf-8", errors="replace")
        self.started = self.clock()
        self.proc = subprocess.Popen(self.m.command, cwd=self.m.dir, env=plugin_env(self.m, None),
                                     stdout=subprocess.PIPE, stderr=log, text=True,
                                     encoding="utf-8", errors="replace", bufsize=1, **no_window())

        def pump():
            for line in self.proc.stdout:
                if line.strip():
                    handler.handle_line(line)
            self.proc.wait()
            log.close()
            self._exited()

        self.thread = threading.Thread(target=pump, name=f"stream-{self.m.name}", daemon=True)
        self.thread.start()

    def _exited(self) -> None:
        ended = self.clock()
        slept = False
        if self.was_interrupted_by_sleep is not None:
            try:
                window_start = max(self.started, ended - STREAM_SLEEP_EXIT_WINDOW)
                slept = bool(self.was_interrupted_by_sleep(window_start, ended))
            except Exception:
                slept = False
        if slept:
            self.failures = 0
            self.next_start = ended + 2.0
            return
        stable = ended - self.started > STABLE_AFTER
        self.failures = 0 if stable else self.failures + 1
        self.next_start = ended + backoff_seconds(self.failures)
        row = next((r for r in self.store.health() if r["plugin"] == self.m.name), {})
        restarts = [t for t in json.loads(row.get("restarts") or "[]") if ended - t < 3600] + [ended]
        self.store.health_update(self.m.name, restarts=json.dumps(restarts),
                                 last_error=f"exited with {self.proc.returncode}", last_error_at=now())

    def running(self) -> bool:
        return self.proc is not None and self.proc.poll() is None

    def ensure(self) -> None:
        idle = not self.running() and (self.thread is None or not self.thread.is_alive())
        if idle and self.clock() >= self.next_start:
            self.start_once()

    def wait(self, timeout=None) -> None:
        if self.thread:
            self.thread.join(timeout)

    def stop(self) -> None:
        if self.running():
            if sys.platform == "win32":
                self.proc.terminate()
            else:
                self.proc.send_signal(signal.SIGTERM)
            try:
                self.proc.wait(timeout=10)
            except subprocess.TimeoutExpired:
                self.proc.kill()


class Supervisor:
    def __init__(self, sensors=None, wake: WakeWatch | None = None, clock=None):
        self.store = Store()
        self.manifests = discover()
        settings.adopt(self.store, self.manifests)     # 没见过的来源先停用，用户打开才采（agent session 除外）
        required = {m.name for m in self.manifests if m.whitelist == "required"}
        self.whitelist = Whitelist(self.store, required)
        self.health = Health(self.store, self.manifests)
        self.streams = [StreamProcess(m, self.store, self.whitelist, self.health.alert)
                        for m in self.manifests if m.kind == "stream"]
        self.polls = [m for m in self.manifests if m.kind == "poll"]
        self.next_poll = {m.name: 0.0 for m in self.polls}   # 启动即跑一次，补上睡眠期间错过的
        self.poll_failures = {m.name: 0 for m in self.polls}  # 连续失败次数，决定重试间隔
        self.running_polls: dict[str, threading.Thread] = {}
        self.running_modes: dict[str, str] = {}
        self.hints = adaptive.HintCoordinator()
        self.local_watch = local_watch.LocalWatchManager(self.store)
        self.probe_scheduler = adaptive.PeriodicProbeScheduler()
        self._quiet_active = False
        self._quiet_left_at: float | None = None
        self.tz = None
        self.stopping = threading.Event()
        self.sensors = sensors or Sensors()   # 暂停时卸载读取程序
        self.paused = False
        self.disabled: set[str] = set()       # 已按菜单栏设置停用的源（已停掉它的流 / 读取程序）
        self.partial_sources: set[str] = set()   # 正在分块续采（exit 75）的源
        self.waiting_network: set[str] = set()   # 刚睡醒等待网络恢复的源
        self.recovery_pending: set[str] = set()  # 刚睡醒尚未完成首轮补采的源
        self._last_status_flush: float = 0.0
        self._wake_override: WakeWatch | None = wake
        self.clock = clock or (wake.clock if wake is not None else time.time)
        self._last_staggered_wake: float | None = wake.last_wake if wake is not None else None
        for sp in self.streams:
            sp.on_hint = self._on_plugin_hint
        self.deja = DejaMCP([deja_bin(), "mcp"], env=deja_env())   # memlog 独立的 deja 索引
        self.wake = WakeWatch()               # 休眠感知：刚睡醒没网不采、不报「没有成功」
        self.last_run: dict[str, float] = {}  # 整理周期里不用每分钟都跑的步骤：上次什么时候跑的
        self.housekeeping_busy = False

    def _due(self, name: str, every: float) -> bool:
        """这一步距上次超过 every 秒才跑（启动后第一轮照跑）。"""
        if time.time() - self.last_run.get(name, 0.0) < every:
            return False
        self.last_run[name] = time.time()
        return True

    @property
    def wake(self) -> WakeWatch:
        return self._wake

    @wake.setter
    def wake(self, value: WakeWatch) -> None:
        override = getattr(self, "_wake_override", None)
        if override is not None:
            self._wake_override = None
            w = override
        else:
            w = value
            if w.state_file is None:
                w.attach(wake_state_path())
        self._wake = w
        self._last_staggered_wake = w.last_wake
        for sp in getattr(self, "streams", ()):
            sp.was_interrupted_by_sleep = w.slept_between
            sp.clock = self.clock

    def _on_plugin_hint(self, source: str, payload: dict) -> None:
        self.hints.add_hints(source, [payload], self.clock())

    def _run_poll(self, m: Manifest, refresh_id: str | None = None,
                  partial_plan: adaptive.PartialPlan | None = None,
                  quiet_active: bool | None = None) -> None:
        result = {}
        is_quick = refresh.is_quick(refresh_id)
        is_partial = partial_plan is not None and not refresh_id
        if quiet_active is None:
            quiet_active = self._quiet_active
        run_mode = "quick" if is_quick else ("partial" if is_partial else "full")
        trigger = ("manual_quick" if is_quick else ("manual" if refresh_id else (partial_plan.reason if is_partial else "scheduled")))
        started_wall = self.clock()
        started_mono = self.wake.mono()
        self.running_modes[m.name] = run_mode
        try:
            kwargs: dict = {
                "urgent": bool(refresh_id),
                "quick": is_quick,
                "clock": self.clock,
                "mono": self.wake.mono,
                "was_interrupted_by_sleep": self.wake.slept_between,
            }
            if is_partial:
                kwargs.update(
                    partial=True,
                    targets=partial_plan.targets,
                    trigger=partial_plan.reason,
                    quiet_hours=quiet_active,
                )
            elif quiet_active:
                kwargs["quiet_hours"] = True
            result = run_poll(m, self.store, self.whitelist, self.health.alert, **kwargs)
            outcome = result.get("outcome", "ok")
        except Exception as e:  # 单个插件失败不能拖垮核心
            if run_mode == "full":
                try:
                    self.store.health_update(m.name, last_error=repr(e)[:500], last_error_at=now())
                except Exception:
                    # 库被锁住时连错误也记不下（2026-12-01：三轮采集的线程因此带着异常退出，没有安排重试）
                    print(f"[core] {now()} {m.name} 这一轮失败，错误也没记进库：{e!r}"[:400], flush=True)
            outcome = "failed"
            result = {"outcome": outcome, "error": repr(e)[:300]}
        finally:
            self.running_modes.pop(m.name, None)
            self.store.close_thread()           # 每轮一个新线程，用完马上关掉它的数据库连接
        exec_ms = result.get("exec_ms")
        if exec_ms is None:
            exec_ms = max(0, int(round((self.wake.mono() - started_mono) * 1000)))
        fallback: str | None = None
        if refresh_id:
            refresh.finish(m.name, refresh_id, result)
        if is_partial:
            if self.hints.record_partial_result(m.name, outcome):
                fallback = "circuit_tripped"
        elif not is_quick:       # 快速轮和局部轮都不影响完整轮的排程和失败退避
            if outcome == "ok":
                self.hints.record_full_ok(m.name)
                now_done = self.clock()
                self.local_watch.sync_baseline(m.name, self.store.get_cursor(m.name), now_done)
                self.probe_scheduler.mark_full_done(m.name, now_done)
            self._schedule_after(m, outcome)
        queue_wait_ms = (
            max(0, int(round((started_wall - partial_plan.first_hint_at) * 1000)))
            if is_partial else None
        )
        adaptive.record_metric(
            source=m.name,
            run_mode=run_mode,
            trigger=trigger,
            outcome=outcome,
            exec_ms=exec_ms,
            quiet_hours=quiet_active,
            target_count=len(partial_plan.targets) if is_partial else 0,
            hint_count=partial_plan.hint_count if is_partial else 0,
            queue_wait_ms=queue_wait_ms,
            ingest_lag_ms=result.get("ingest_lag_ms"),
            stats=result,
            fallback=fallback,
            now_ts=self.clock(),
        )

    def _schedule_after(self, m: Manifest, outcome: str) -> None:
        """成功：按生效间隔；只做了一部分：很快接着做；休眠打断：很快重跑不算失败；失败 / 超时：退避重试（自动重连）。
        killed（核心退出或手工结束）不算失败。只会把下一轮提前，不会推后。"""
        changed = False
        if outcome == "ok":
            self.poll_failures[m.name] = 0
            if m.name in self.partial_sources or m.name in self.recovery_pending or m.name in self.waiting_network:
                self.partial_sources.discard(m.name)
                self.recovery_pending.discard(m.name)
                self.waiting_network.discard(m.name)
                changed = True
            if changed:
                self._flush_status_json(self.clock())
            return
        if outcome == "killed":
            return
        now_t = self.clock()
        if outcome == "sleep_interrupted":
            self.recovery_pending.add(m.name)
            delay = WAKE_INTERRUPTED_RETRY
            changed = True
        elif outcome == "partial":
            self.partial_sources.add(m.name)
            self.waiting_network.discard(m.name)
            delay = POLL_PARTIAL_RETRY
            changed = True
        else:
            self.poll_failures[m.name] = self.poll_failures.get(m.name, 0) + 1
            self.partial_sources.discard(m.name)
            self.recovery_pending.discard(m.name)
            self.waiting_network.discard(m.name)
            eff_interval = adaptive.effective_interval(m, now_ts=now_t, tz=self.tz)
            delay = poll_retry_seconds(self.poll_failures[m.name], eff_interval)
            changed = True
        self.next_poll[m.name] = min(self.next_poll.get(m.name, 0.0), now_t + delay)
        if changed:
            self._flush_status_json(now_t)

    def _recovery_snapshot(self, now_t: float) -> tuple[dict | None, dict[str, str]]:
        """计算当前恢复态（写入 status.json 供菜单栏展示）。不把普通空闲当睡眠，也不掩盖停用 / 暂停 / 真实失败。"""
        woke_recently = self.wake.recently_woke()
        if not woke_recently:
            self.waiting_network.clear()
            self.recovery_pending.clear()
        for off in self.disabled:
            self.partial_sources.discard(off)
            self.waiting_network.discard(off)
            self.recovery_pending.discard(off)
        if self.paused:
            return None, {}
        source_states: dict[str, str] = {}
        for m in self.polls:
            if m.name in self.disabled:
                continue
            if m.name in self.waiting_network and woke_recently:
                source_states[m.name] = "waiting_network"
            elif m.name in self.partial_sources or (m.name in self.recovery_pending and woke_recently):
                source_states[m.name] = "syncing"
        if not source_states:
            return None, {}
        waiting = sorted(k for k, v in source_states.items() if v == "waiting_network")
        syncing = sorted(k for k, v in source_states.items() if v == "syncing")
        running_sync = any(self.running_polls.get(k) and self.running_polls[k].is_alive() for k in syncing)
        overall = "waiting_network" if (waiting and not running_sync and not self.partial_sources) else "syncing"
        since_ts = self.wake.last_wake if (woke_recently and self.wake.last_wake is not None) else now_t
        until_ts = (self.wake.last_wake + WAKE_GRACE) if (woke_recently and self.wake.last_wake is not None) else (now_t + 300)
        recovery = {
            "state": overall,
            "since": datetime.fromtimestamp(since_ts, timezone.utc).isoformat(),
            "until": datetime.fromtimestamp(until_ts, timezone.utc).isoformat(),
            "sources": sorted(source_states),
        }
        return recovery, source_states

    def _flush_status_json(self, now_t: float) -> None:
        """在唤醒或恢复完成时立刻刷新 status.json，避免菜单栏在整理周期前看到过期时间戳。"""
        try:
            now_dt = datetime.fromtimestamp(now_t, timezone.utc)
            woke_recently = self.wake.recently_woke()
            sleeps = self.wake.sleep_intervals()
            recovery, source_states = self._recovery_snapshot(now_t)
            self.health.write_status_json(
                pause.current(now=now_dt),
                woke_recently=woke_recently,
                sleeps=sleeps,
                now_ts=now_t,
                recovery=recovery,
                source_states=source_states,
                tz=self.tz,
                quiet_left_at=self._quiet_left_at,
            )
            self._last_status_flush = now_t
        except Exception:
            pass

    def _stagger_after_wake(self, now_t: float) -> None:
        """刚从真实休眠醒来：把已到期的启用 poll 按本地优先、网络在后错峰排程，避免同一秒并发风暴。
        不改动停用源，不清空已有的未到期间隔，也不绕过手动暂停。"""
        due = [m for m in self.polls
               if m.name not in self.disabled and now_t >= self.next_poll.get(m.name, 0.0)]
        due.sort(key=lambda m: (1 if m.network else 0, m.name))
        for idx, m in enumerate(due):
            self.next_poll[m.name] = now_t + idx * WAKE_STAGGER
            self.recovery_pending.add(m.name)

    def _sensor_labels(self, names) -> list[str]:
        return sorted({label for m in self.manifests if m.name in names for label in m.sensors})

    def _apply_source_switches(self) -> None:
        """菜单栏开关数据源：停用时停掉它的流和读取程序；重新打开时拉起读取程序，poll 立即补跑。"""
        want = set(settings.load()["disabled_sources"]) & {m.name for m in self.manifests}
        if want == self.disabled:
            return
        off, on = want - self.disabled, self.disabled - want
        for sp in self.streams:
            if sp.m.name in off:
                sp.stop()
        if off:
            self.sensors.stop(self._sensor_labels(off))
        if on:
            labels = self._sensor_labels(on)
            if labels:
                self.sensors.start(labels)
            for name in on:
                if name in self.next_poll:
                    self.next_poll[name] = 0.0
        self.disabled = want

    def tick(self) -> None:
        self.wake.check()
        now_t = self.clock()
        now_dt = datetime.fromtimestamp(now_t, timezone.utc)
        if pause.current(now=now_dt):             # 暂停全部采集（菜单栏或 memlog pause）；优先级高于休息时间与提示
            if not self.paused:
                self.paused = True
                for sp in self.streams:
                    sp.stop()
                self.sensors.stop()
            for m in self.polls:
                refresh.drain_hints(m.name)
                self.hints.drop_pending(m.name)
                self.local_watch.reset(m.name)
                self.probe_scheduler.reset(m.name)
            return
        if self.paused:                           # 手动恢复或到期：读取程序回来（停用的源除外），poll 立即补跑
            self.paused = False
            self.disabled = set(settings.load()["disabled_sources"]) & {m.name for m in self.manifests}
            enabled = {m.name for m in self.manifests} - self.disabled
            self.sensors.start(self._sensor_labels(enabled))
            self.next_poll = {name: 0.0 for name in self.next_poll}
        self._apply_source_switches()
        quiet_now = adaptive.is_quiet_hours(now_ts=now_t, tz=self.tz)
        if self._quiet_active and not quiet_now:
            # 刚离开或中途关闭休息时间：按正常周期收回被拉长的下轮时间（已超过正常周期的立即补采）
            self._quiet_left_at = now_t
            for m in self.polls:
                if m.name in self.disabled:
                    continue
                cur_due = self.next_poll.get(m.name, 0.0)
                if cur_due > now_t:
                    q_iv = adaptive.quiet_interval_for(m)
                    recovered_due = (cur_due - q_iv) + m.interval
                    self.next_poll[m.name] = min(cur_due, max(now_t, recovered_due), now_t + m.interval)
        self._quiet_active = quiet_now
        woke_now = self.wake.last_wake is not None and self.wake.last_wake != self._last_staggered_wake
        if woke_now:
            self._last_staggered_wake = self.wake.last_wake
            self._stagger_after_wake(now_t)
            self._flush_status_json(now_t)
        for sp in self.streams:
            if sp.m.name not in self.disabled:
                sp.ensure()
        recently_woke = self.wake.recently_woke()
        active_polls = sum(1 for t in self.running_polls.values() if t.is_alive())
        active_partials = sum(
            1 for name, t in self.running_polls.items()
            if t.is_alive() and self.running_modes.get(name) == "partial"
        )
        status_dirty = False
        for m in self.polls:
            if m.name in self.disabled:
                refresh.drain_hints(m.name)
                self.hints.drop_pending(m.name)
                self.local_watch.reset(m.name)
                self.probe_scheduler.reset(m.name)
                continue
            drained = refresh.drain_hints(m.name)
            if drained:
                self.hints.add_hints(m.name, drained, now_t)
            busy = self.running_polls.get(m.name)
            if busy and busy.is_alive():
                continue                              # 每源单活：上一轮未结束不并发拉起
            # Supervisor 托管的轻量本地文件变化探测：仅对声明了 [adaptive.watch] 的启用 poll 做 stat，
            # 休眠刚醒窗口内让位于唤醒补采，不额外叠加局部轮。
            if not recently_woke and not self.hints.is_circuit_open(m.name):
                w_hint, w_status = self.local_watch.poll(m, now_t, quiet_active=quiet_now)
                if w_hint is not None:
                    self.hints.add_hints(m.name, [w_hint], now_t)
                elif w_status == "permission_denied":
                    adaptive.record_metric(
                        source=m.name,
                        run_mode="partial",
                        trigger="local_watch",
                        outcome="skipped",
                        exec_ms=0,
                        quiet_hours=quiet_now,
                        fallback="watch_permission_denied",
                        now_ts=now_t,
                    )
            # 可选、默认关闭的通用定时轻探测（[adaptive.probe] enabled=true）：
            # 休眠刚醒、离线、完整轮处于退避期或局部轮已熔断时均不触发，休息时间默认停止热轮。
            if (not recently_woke
                    and not self.hints.is_circuit_open(m.name)
                    and self.poll_failures.get(m.name, 0) == 0
                    and not self.hints.has_pending(m.name)
                    and not self._offline_after_wake(m)):
                p_hint, _p_status = self.probe_scheduler.poll(
                    m,
                    now_t,
                    quiet_active=quiet_now,
                    has_cursor=self.store.get_cursor(m.name) is not None,
                    next_full_at=self.next_poll.get(m.name, 0.0),
                )
                if p_hint is not None:
                    self.hints.add_hints(m.name, [p_hint], now_t)
            rid = refresh.claim(m.name)               # 手动刷新优先：不管周期/休息时间/局部预算，马上跑
            full_due = now_t >= self.next_poll[m.name]
            if not rid and full_due and self._offline_after_wake(m):
                self.next_poll[m.name] = now_t + POLL_RETRY_FIRST   # 推迟，不算失败、不退避
                if m.name not in self.waiting_network:
                    self.waiting_network.add(m.name)
                    status_dirty = True
                continue
            if not rid and recently_woke and active_polls >= WAKE_MAX_CONCURRENT:
                continue                              # 唤醒恢复期控制并发数，避免所有源一起冲
            if rid or full_due:
                if m.name in self.waiting_network:
                    self.waiting_network.discard(m.name)
                    status_dirty = True
                if not refresh.is_quick(rid):           # 快速轮不顶替、也不推迟定时的完整轮
                    eff_interval = adaptive.effective_interval(m, now_ts=now_t, tz=self.tz)
                    self.next_poll[m.name] = now_t + eff_interval
                    self.hints.clear_pending_before(m.name, now_t)
                t = threading.Thread(
                    target=self._run_poll,
                    args=(m, rid),
                    name=f"poll-{m.name}",
                    daemon=True,
                )
                self.running_polls[m.name] = t
                t.start()
                active_polls += 1
                continue
            # 变化提示触发的局部轮：不延后完整轮，不绕过断网保护，受防抖与资源预算约束
            if not self.hints.has_pending(m.name):
                continue
            if self._offline_after_wake(m):
                continue
            if active_partials >= adaptive.MAX_CONCURRENT_PARTIALS:
                continue
            plan, block_reason = self.hints.try_claim_partial(m, now_t, quiet_active=quiet_now)
            if block_reason in ("unsupported_partial", "circuit_open"):
                adaptive.record_metric(
                    source=m.name,
                    run_mode="partial",
                    trigger="hint",
                    outcome="skipped",
                    exec_ms=0,
                    quiet_hours=quiet_now,
                    fallback=block_reason,
                    now_ts=now_t,
                )
                continue
            if plan is not None:
                t = threading.Thread(
                    target=self._run_poll,
                    args=(m, None),
                    kwargs={"partial_plan": plan, "quiet_active": quiet_now},
                    name=f"partial-{m.name}",
                    daemon=True,
                )
                self.running_polls[m.name] = t
                t.start()
                active_polls += 1
                active_partials += 1
        if status_dirty or now_t - getattr(self, "_last_status_flush", 0.0) >= STATUS_HEARTBEAT_EVERY:
            self._flush_status_json(now_t)

    def _offline_after_wake(self, m: Manifest) -> bool:
        """刚睡醒（含夜里的 DarkWake）且没网：要联网的来源这一轮跑了也是失败，先不跑。平时不探测。"""
        return m.network and self.wake.recently_woke() and not self.wake.online()

    def housekeeping(self) -> None:
        timings: list[tuple[str, float]] = []

        def step(name, fn, *args, **kwargs):
            started = time.monotonic()
            try:
                return fn(*args, **kwargs)
            finally:
                timings.append((name, time.monotonic() - started))

        step("whitelist", self.whitelist.sync)
        try:
            step("retention", apply_retention, self.store, self.manifests)   # 每天一次；manifest 写了 retention_days 的来源
        except Exception as e:                            # 清理失败不能拖垮整理周期
            self.store.health_update("retention", last_error=repr(e)[:500], last_error_at=now())
        now_t = self.clock()
        woke_recently = self.wake.recently_woke()
        sleeps = self.wake.sleep_intervals()
        recovery, source_states = self._recovery_snapshot(now_t)
        step("health", self.health.evaluate, paused=self.paused, woke_recently=woke_recently,
             sleeps=sleeps, now_ts=now_t, catching_up=set(self.partial_sources), tz=self.tz,
             quiet_left_at=self._quiet_left_at)
        try:
            from memlog import badge
            step("badge", badge.sample_all)          # QQ 的 Dock 角标：修正「手机上读过」的未读（memlog/badge.py）
        except Exception as e:
            self.store.health_update("housekeeping", last_error=repr(e)[:500], last_error_at=now())
        counts = step("counts", self.health.today_counts)       # 状态页和状态文件共用，只数一遍
        step("status_page", self.health.write_status_page, counts)
        step("status_json", self.health.write_status_json,
             pause.current(now=datetime.fromtimestamp(now_t, timezone.utc)), counts,
             woke_recently=woke_recently, sleeps=sleeps, now_ts=now_t,
             recovery=recovery, source_states=source_states, tz=self.tz,
             quiet_left_at=self._quiet_left_at)
        self._last_status_flush = now_t
        try:
            from memlog.people import maybe_suggest
            step("people", maybe_suggest, self.store.db)    # 人员对应建议，每小时一次；不推送
        except Exception as e:
            self.store.health_update("people", last_error=repr(e)[:500], last_error_at=now())
        if os.environ.get("MEMLOG_EMBED", "1") != "0":
            step("embed", maintain_embeddings, self.store, budget_seconds=15.0)   # Ollama 没开时直接返回
        # 这两步原来每分钟都跑。两字词索引的核对要扫两遍全表，而新事件入库时已经顺手建了索引，这里只是给删除
        # 收尾、补漏，十分钟一次足够（检索时会连到 events 上，已删除的不会被搜出来）。optimize 可能跑 ANALYZE，
        # 期间拿着写锁（2026-12-01 有一次 66 秒），一小时一次
        if self._due("bigram", BIGRAM_EVERY):
            step("bigram", bigram_sync, self.store.db)    # 中文两字词索引补漏、清掉已删除的
        if self._due("optimize", OPTIMIZE_EVERY):
            step("optimize", self.store.optimize)         # 查询规划统计随数据增长按需更新
        total = sum(t for _, t in timings)
        if total >= HOUSEKEEPING_SLOW:
            detail = " ".join(f"{name}={t:.1f}s" for name, t in timings)
            print(f"[core] {now()} housekeeping 用时 {total:.1f}s {detail}", flush=True)

    def _housekeeping_loop(self) -> None:
        """整理周期单独一个线程：embedding、索引补漏、optimize 有时要跑几分钟，
        放在主循环里会让 tick 停摆，MCP「立刻采一轮」的请求就没人认领。"""
        while not self.stopping.is_set():
            try:
                self.housekeeping_busy = True
                self.housekeeping()
            except Exception as e:                        # 整理失败不能拖垮核心，下一轮再试
                self.store.health_update("housekeeping", last_error=repr(e)[:500], last_error_at=now())
            finally:
                self.housekeeping_busy = False
            self.stopping.wait(HOUSEKEEPING_EVERY)

    def _run_windows_loop(self) -> None:
        """Windows 主循环：无 SIGUSR1 / pipe+select，信号处理仅置位纯 Python 标志，避免 Event.set() 自死锁。"""
        stop_requested = False

        def _on_stop(*_) -> None:
            nonlocal stop_requested
            stop_requested = True

        signal.signal(signal.SIGTERM, _on_stop)
        if hasattr(signal, "SIGINT"):
            signal.signal(signal.SIGINT, _on_stop)
        try:
            while not self.stopping.is_set() and not stop_requested:
                self.tick()
                refresh.beat([name for name, t in self.running_polls.items() if t.is_alive()],
                             wake=False, housekeeping=self.housekeeping_busy)
                if stop_requested or self.stopping.is_set():
                    break
                deadline = time.monotonic() + TICK
                while not self.stopping.is_set() and not stop_requested:
                    remaining = deadline - time.monotonic()
                    if remaining <= 0:
                        break
                    time.sleep(min(0.2, remaining))
            self.stopping.set()
        finally:
            for sp in self.streams:
                sp.stop()
            self.deja.close()
            self.store.close_all()

    def run(self) -> None:
        # 常驻 deja：给 memlog 的 MCP 服务提供 session 搜索；启动后先预热一次（首次加载约 5 秒）
        (paths.state_dir() / "sock").mkdir(parents=True, exist_ok=True)
        threading.Thread(target=serve_deja, args=(deja_sock(), self.deja, self.stopping),
                         name="deja-bridge", daemon=True).start()
        threading.Thread(target=self.deja.recall, args=("warmup",), name="deja-warm", daemon=True).start()
        threading.Thread(target=self._housekeeping_loop, name="housekeeping", daemon=True).start()
        if sys.platform == "win32" or not hasattr(signal, "SIGUSR1"):
            self._run_windows_loop()
            return
        # 唤醒管道：signal handler 绝不能调 threading.Event.set()（里面拿不可重入锁，主线程正好在
        # wake.wait() / wake.clear() 持锁时收到 SIGUSR1 会当场自死锁）。os.write 写非阻塞管道是
        # async-signal-safe 的，主循环用 select 等它。
        wake_r, wake_w = os.pipe()
        os.set_blocking(wake_r, False)
        os.set_blocking(wake_w, False)
        stop_requested = False

        def _nudge_pipe() -> None:
            try:
                os.write(wake_w, b"\x00")
            except BlockingIOError:
                pass

        def _on_sigterm(*_) -> None:
            nonlocal stop_requested
            stop_requested = True
            _nudge_pipe()

        def _on_sigusr1(*_) -> None:
            _nudge_pipe()

        signal.signal(signal.SIGTERM, _on_sigterm)
        signal.signal(signal.SIGUSR1, _on_sigusr1)
        try:
            while not self.stopping.is_set() and not stop_requested:
                self.tick()
                refresh.beat([name for name, t in self.running_polls.items() if t.is_alive()],
                             wake=True, housekeeping=self.housekeeping_busy)
                if stop_requested or self.stopping.is_set():
                    break
                try:
                    ready, _, _ = select.select([wake_r], [], [], TICK)
                except InterruptedError:
                    ready = [wake_r]
                if ready:
                    try:
                        while os.read(wake_r, 4096):
                            pass
                    except BlockingIOError:
                        pass
            self.stopping.set()
        finally:
            os.close(wake_r)
            os.close(wake_w)
            for sp in self.streams:
                sp.stop()
            self.deja.close()
            self.store.close_all()
