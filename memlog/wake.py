"""休眠感知（2026-11-02）。

合盖后 macOS 每 15 分钟左右 DarkWake 一次（几秒到一分钟），核心跟着醒来：这时网络多半不通，
Slack / Jira 每轮都失败；整理周期又看到「已 1251 分钟没有成功」，整个周末弹了二十多条提醒。
数据其实没丢（失败不推进游标，完全醒来后十几分钟就补上），这些都是误报。

- 怎么知道刚睡过：墙钟（time.time）休眠时照走，time.monotonic（mach_absolute_time）休眠时不走。
  两次检查之间墙钟比 monotonic 多走了 SLEEP_GAP 以上，就是中间睡过一觉（DarkWake 也算）。
- 刚睡过的 WAKE_GRACE 之内：要联网的来源先看网络通不通，不通就推迟，不算失败；也不发「没有成功」的提醒。
"""
import json
import os
import socket
import threading
import time
from pathlib import Path

from memlog import paths
from memlog.fsutil import replace_file

SLEEP_GAP = 60          # 墙钟比 monotonic 多走这么多秒，算睡过一次
WAKE_GRACE = 20 * 60    # 醒来后这么久之内不报「没有成功」：11-02 完全醒来后 Slack 16 分钟追上
PROBE_HOST, PROBE_PORT, PROBE_TIMEOUT = "slack.com", 443, 3.0
PROBE_CACHE = 30        # 网络探测结果缓存这么多秒，同一时刻几个来源只探一次
SLEEP_HISTORY_DAYS = 30
MAX_SLEEP_RECORDS = 2000


def state_path() -> Path:
    return paths.state_dir() / "wake.json"


def _normalize_sleeps(raw) -> list[tuple[float, float]]:
    """清洗并合并重叠的休眠区间，保证按开始时间升序且互不重叠。"""
    pairs: list[tuple[float, float]] = []
    for item in raw or ():
        if not isinstance(item, (list, tuple)) or len(item) != 2:
            continue
        try:
            start, end = float(item[0]), float(item[1])
        except (TypeError, ValueError):
            continue
        if end > start:
            pairs.append((start, end))
    if not pairs:
        return []
    pairs.sort()
    merged: list[tuple[float, float]] = [pairs[0]]
    for start, end in pairs[1:]:
        prev_start, prev_end = merged[-1]
        if start <= prev_end:
            merged[-1] = (prev_start, max(prev_end, end))
        else:
            merged.append((start, end))
    return merged[-MAX_SLEEP_RECORDS:]


def sleep_overlap(start: float, end: float, sleeps: list[tuple[float, float]] | None) -> float:
    """[start, end] 与已记录的真实系统休眠区间重合的总秒数。"""
    if not sleeps or end <= start:
        return 0.0
    total = 0.0
    for s_start, s_end in sleeps:
        if s_end <= start:
            continue
        if s_start >= end:
            break
        lo = start if start > s_start else s_start
        hi = end if end < s_end else s_end
        if hi > lo:
            total += hi - lo
    return total


def awake_elapsed(since_ts: float, now_ts: float, sleeps: list[tuple[float, float]] | None) -> float:
    """从 since_ts 到 now_ts 之间，扣除真实系统休眠后的清醒经过秒数。"""
    if now_ts <= since_ts:
        return 0.0
    return max(0.0, (now_ts - since_ts) - sleep_overlap(since_ts, now_ts, sleeps))


def load_state(path: Path | None = None) -> dict:
    """只读读取 state/wake.json（供 doctor / status 判断是否含休眠）。损坏或不存在时返回空状态。"""
    target = path or state_path()
    try:
        data = json.loads(target.read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return {"last_wake": None, "last_sleep_duration": 0.0, "sleeps": []}
    if not isinstance(data, dict):
        return {"last_wake": None, "last_sleep_duration": 0.0, "sleeps": []}
    last_wake = data.get("last_wake")
    try:
        last_wake = float(last_wake) if last_wake is not None else None
    except (TypeError, ValueError):
        last_wake = None
    try:
        last_dur = float(data.get("last_sleep_duration") or 0.0)
    except (TypeError, ValueError):
        last_dur = 0.0
    return {
        "last_wake": last_wake,
        "last_sleep_duration": max(0.0, last_dur),
        "sleeps": _normalize_sleeps(data.get("sleeps")),
    }


class WakeWatch:
    def __init__(self, clock=time.time, mono=time.monotonic, probe=None, state_file: Path | None = None):
        self.clock, self.mono = clock, mono
        self._default_probe = probe
        self._lock = threading.Lock()
        self._wall, self._mono = clock(), mono()
        self.last_wake: float | None = None      # 最近一次检测到睡醒的墙钟时间
        self.last_sleep_duration: float = 0.0
        self.sleeps: list[tuple[float, float]] = []
        self._probe: tuple[float, bool] | None = None
        self.state_file: Path | None = None
        if state_file is not None:
            self.attach(state_file)

    def attach(self, state_file: Path) -> None:
        """绑定持久化文件并加载历史休眠区间（重启后 doctor / health 仍知晓睡前的休眠）。"""
        target = Path(state_file)
        saved = load_state(target)
        with self._lock:
            self.state_file = target
            if saved["sleeps"]:
                self.sleeps = _normalize_sleeps([*saved["sleeps"], *self.sleeps])
            if self.last_wake is None and saved["last_wake"] is not None:
                self.last_wake = saved["last_wake"]
                self.last_sleep_duration = saved["last_sleep_duration"]

    def _prune_sleeps(self, now_ts: float) -> None:
        cutoff = now_ts - SLEEP_HISTORY_DAYS * 86400
        self.sleeps = [s for s in self.sleeps if s[1] >= cutoff][-MAX_SLEEP_RECORDS:]

    def _save_payload(self, target: Path, payload: dict) -> None:
        try:
            target.parent.mkdir(parents=True, exist_ok=True)
            tmp = target.with_suffix(".tmp")
            tmp.write_text(json.dumps(payload, ensure_ascii=False), encoding="utf-8")
            replace_file(tmp, target)
        except OSError:
            pass

    def sleep_intervals(self) -> list[tuple[float, float]]:
        with self._lock:
            return list(self.sleeps)

    def check(self) -> bool:
        """每个 tick 调一次。仅当墙钟相对 monotonic 跳跃超过 SLEEP_GAP 时判定为真实休眠。"""
        to_save: tuple[Path, dict] | None = None
        with self._lock:
            wall, mono = self.clock(), self.mono()
            gap = (wall - self._wall) - (mono - self._mono)
            slept = gap > SLEEP_GAP
            prev_wall = self._wall
            self._wall, self._mono = wall, mono
            if slept:
                sleep_start = max(prev_wall, wall - gap)
                self.sleeps = _normalize_sleeps([*self.sleeps, (sleep_start, wall)])
                self._prune_sleeps(wall)
                self.last_wake = wall
                self.last_sleep_duration = gap
                self._probe = None                   # 睡前的探测结果作废
                if self.state_file is not None:
                    to_save = (self.state_file, {
                        "last_wake": self.last_wake,
                        "last_sleep_duration": self.last_sleep_duration,
                        "sleeps": [[s, e] for s, e in self.sleeps],
                    })
        if to_save is not None:
            self._save_payload(*to_save)
        return slept

    def recently_woke(self, now_ts: float | None = None) -> bool:
        with self._lock:
            if self.last_wake is None:
                return False
            cur = self.clock() if now_ts is None else now_ts
            if cur < self.last_wake:
                return False
            return awake_elapsed(self.last_wake, cur, self.sleeps) < WAKE_GRACE

    def slept_between(self, start: float, end: float) -> bool:
        """[start, end] 期间是否发生过真实系统休眠（用于区分睡前在途任务被休眠打断 vs 真故障）。"""
        self.check()
        with self._lock:
            return sleep_overlap(start, end, self.sleeps) > 0

    def awake_since(self, since_ts: float, now_ts: float | None = None) -> float:
        with self._lock:
            cur = self.clock() if now_ts is None else now_ts
            return awake_elapsed(since_ts, cur, self.sleeps)

    def online(self, probe=None) -> bool:
        """能连上 slack.com:443 就算有网。DNS 解析没有超时参数，放在线程里限时。"""
        with self._lock:
            now = self.clock()
            if self._probe and now - self._probe[0] < PROBE_CACHE:
                return self._probe[1]
            fn = probe or self._default_probe or _probe
        ok = fn()
        with self._lock:
            self._probe = (self.clock(), ok)
        return ok


def _probe() -> bool:
    result = [False]

    def run():
        try:
            socket.create_connection((PROBE_HOST, PROBE_PORT), timeout=PROBE_TIMEOUT).close()
            result[0] = True
        except OSError:
            pass

    t = threading.Thread(target=run, daemon=True)
    t.start()
    t.join(PROBE_TIMEOUT + 1)
    return result[0]
