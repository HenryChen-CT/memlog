import json
import os
import select
import signal
import subprocess
import threading
import time

from memlog import pause, paths, refresh, settings
from memlog.bigram import sync as bigram_sync
from memlog.agents import Sensors
from memlog.health import Health
from memlog.retention import apply_retention
from memlog.plugin import Handler, Manifest, discover, plugin_env, run_poll
from memlog.store import Store, now
from memlog.deja import binary as deja_bin, deja_env
from memlog.deja_bridge import DejaMCP, serve as serve_deja, sock_path as deja_sock
from memlog.vector import maintain_embeddings
from memlog.wake import WakeWatch
from memlog.whitelist import Whitelist

STABLE_AFTER = 600
TICK = 1.0
HOUSEKEEPING_EVERY = 60
HOUSEKEEPING_SLOW = 10   # 整理一轮超过这么多秒，就把各步用时写进 daemon.log
BIGRAM_EVERY = 600       # 两字词索引多久核对一次
OPTIMIZE_EVERY = 3600    # pragma optimize 多久跑一次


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
    def __init__(self, m: Manifest, store: Store, whitelist: Whitelist, alert):
        self.m, self.store, self.whitelist, self.alert = m, store, whitelist, alert
        self.proc = None
        self.thread = None
        self.failures = 0
        self.next_start = 0.0
        self.started = 0.0

    def start_once(self) -> None:
        handler = Handler(self.m, self.store, self.whitelist, self.alert)
        log = open(paths.log_dir() / f"{self.m.name}.log", "a")
        self.started = time.time()
        self.proc = subprocess.Popen(self.m.command, cwd=self.m.dir, env=plugin_env(self.m, None),
                                     stdout=subprocess.PIPE, stderr=log, text=True, bufsize=1)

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
        stable = time.time() - self.started > STABLE_AFTER
        self.failures = 0 if stable else self.failures + 1
        self.next_start = time.time() + backoff_seconds(self.failures)
        row = next((r for r in self.store.health() if r["plugin"] == self.m.name), {})
        restarts = [t for t in json.loads(row.get("restarts") or "[]") if time.time() - t < 3600] + [time.time()]
        self.store.health_update(self.m.name, restarts=json.dumps(restarts),
                                 last_error=f"exited with {self.proc.returncode}", last_error_at=now())

    def running(self) -> bool:
        return self.proc is not None and self.proc.poll() is None

    def ensure(self) -> None:
        idle = not self.running() and (self.thread is None or not self.thread.is_alive())
        if idle and time.time() >= self.next_start:
            self.start_once()

    def wait(self, timeout=None) -> None:
        if self.thread:
            self.thread.join(timeout)

    def stop(self) -> None:
        if self.running():
            self.proc.send_signal(signal.SIGTERM)
            try:
                self.proc.wait(timeout=10)
            except subprocess.TimeoutExpired:
                self.proc.kill()


class Supervisor:
    def __init__(self, sensors=None):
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
        self.stopping = threading.Event()
        self.sensors = sensors or Sensors()   # 暂停时卸载读取程序
        self.paused = False
        self.disabled: set[str] = set()       # 已按菜单栏设置停用的源（已停掉它的流 / 读取程序）
        self.deja = DejaMCP([deja_bin(), "mcp"], env=deja_env())   # memlog 独立的 deja 索引
        self.wake = WakeWatch()               # 休眠感知：刚睡醒没网不采、不报「没有成功」
        self.last_run: dict[str, float] = {}  # 整理周期里不用每分钟都跑的步骤：上次什么时候跑的

    def _due(self, name: str, every: float) -> bool:
        """这一步距上次超过 every 秒才跑（启动后第一轮照跑）。"""
        if time.time() - self.last_run.get(name, 0.0) < every:
            return False
        self.last_run[name] = time.time()
        return True

    def _run_poll(self, m: Manifest, refresh_id: str | None = None) -> None:
        result = {}
        try:
            result = run_poll(m, self.store, self.whitelist, self.health.alert, urgent=bool(refresh_id),
                              quick=refresh.is_quick(refresh_id))
            outcome = result.get("outcome", "ok")
        except Exception as e:  # 单个插件失败不能拖垮核心
            try:
                self.store.health_update(m.name, last_error=repr(e)[:500], last_error_at=now())
            except Exception:
                # 库被锁住时连错误也记不下（2026-12-01：三轮采集的线程因此带着异常退出，没有安排重试）
                print(f"[core] {now()} {m.name} 这一轮失败，错误也没记进库：{e!r}"[:400], flush=True)
            outcome = "failed"
            result = {"outcome": outcome, "error": repr(e)[:300]}
        finally:
            self.store.close_thread()           # 每轮一个新线程，用完马上关掉它的数据库连接
        if refresh_id:
            refresh.finish(m.name, refresh_id, result)
        if not refresh.is_quick(refresh_id):       # 快速轮不算一轮采集：不重置失败计数，也不触发重试
            self._schedule_after(m, outcome)

    def _schedule_after(self, m: Manifest, outcome: str) -> None:
        """成功：按原间隔；只做了一部分：很快接着做；失败 / 超时：退避重试（自动重连）。
        killed（核心退出或手工结束）不算失败。只会把下一轮提前，不会推后。"""
        if outcome in ("ok", "killed"):
            if outcome == "ok":
                self.poll_failures[m.name] = 0
            return
        if outcome == "partial":
            delay = POLL_PARTIAL_RETRY
        else:
            self.poll_failures[m.name] = self.poll_failures.get(m.name, 0) + 1
            delay = poll_retry_seconds(self.poll_failures[m.name], m.interval)
        self.next_poll[m.name] = min(self.next_poll.get(m.name, 0.0), time.time() + delay)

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
        if pause.current():                       # 暂停全部采集（菜单栏或 memlog pause）
            if not self.paused:
                self.paused = True
                for sp in self.streams:
                    sp.stop()
                self.sensors.stop()
            return
        if self.paused:                           # 手动恢复或到期：读取程序回来（停用的源除外），poll 立即补跑
            self.paused = False
            self.disabled = set(settings.load()["disabled_sources"]) & {m.name for m in self.manifests}
            enabled = {m.name for m in self.manifests} - self.disabled
            self.sensors.start(self._sensor_labels(enabled))
            self.next_poll = {name: 0.0 for name in self.next_poll}
        self._apply_source_switches()
        for sp in self.streams:
            if sp.m.name not in self.disabled:
                sp.ensure()
        for m in self.polls:
            if m.name in self.disabled:
                continue
            busy = self.running_polls.get(m.name)
            if busy and busy.is_alive():
                continue
            rid = refresh.claim(m.name)               # MCP「立刻采一轮」：不管周期，马上跑
            if not rid and time.time() >= self.next_poll[m.name] and self._offline_after_wake(m):
                self.next_poll[m.name] = time.time() + POLL_RETRY_FIRST   # 推迟，不算失败、不退避
                continue
            if rid or time.time() >= self.next_poll[m.name]:
                if not refresh.is_quick(rid):           # 快速轮不顶替、也不推迟定时的完整轮
                    self.next_poll[m.name] = time.time() + m.interval
                t = threading.Thread(target=self._run_poll, args=(m, rid), name=f"poll-{m.name}", daemon=True)
                self.running_polls[m.name] = t
                t.start()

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
        step("health", self.health.evaluate, paused=self.paused, woke_recently=self.wake.recently_woke())
        try:
            from memlog import badge
            step("badge", badge.sample_all)          # QQ 的 Dock 角标：修正「手机上读过」的未读（memlog/badge.py）
        except Exception as e:
            self.store.health_update("housekeeping", last_error=repr(e)[:500], last_error_at=now())
        try:
            from memlog.people import maybe_suggest
            step("people", maybe_suggest, self.store.db)    # 人员对应建议，每小时一次；不推送
        except Exception as e:
            self.store.health_update("people", last_error=repr(e)[:500], last_error_at=now())
        counts = step("counts", self.health.today_counts)       # 状态页和状态文件共用，只数一遍
        step("status_page", self.health.write_status_page, counts)
        step("status_json", self.health.write_status_json, pause.current(), counts)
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
                self.housekeeping()
            except Exception as e:                        # 整理失败不能拖垮核心，下一轮再试
                self.store.health_update("housekeeping", last_error=repr(e)[:500], last_error_at=now())
            self.stopping.wait(HOUSEKEEPING_EVERY)

    def run(self) -> None:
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
        # 常驻 deja：给 memlog 的 MCP 服务提供 session 搜索；启动后先预热一次（首次加载约 5 秒）
        (paths.state_dir() / "sock").mkdir(parents=True, exist_ok=True)
        threading.Thread(target=serve_deja, args=(deja_sock(), self.deja, self.stopping),
                         name="deja-bridge", daemon=True).start()
        threading.Thread(target=self.deja.recall, args=("warmup",), name="deja-warm", daemon=True).start()
        threading.Thread(target=self._housekeeping_loop, name="housekeeping", daemon=True).start()
        try:
            while not self.stopping.is_set() and not stop_requested:
                self.tick()
                refresh.beat([name for name, t in self.running_polls.items() if t.is_alive()], wake=True)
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
