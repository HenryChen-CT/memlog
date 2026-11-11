"""休眠感知（2026-11-02）。

合盖后 macOS 每 15 分钟左右 DarkWake 一次（几秒到一分钟），核心跟着醒来：这时网络多半不通，
Slack / Jira 每轮都失败；整理周期又看到「已 1251 分钟没有成功」，整个周末弹了二十多条提醒。
数据其实没丢（失败不推进游标，完全醒来后十几分钟就补上），这些都是误报。

- 怎么知道刚睡过：墙钟（time.time）休眠时照走，time.monotonic（mach_absolute_time）休眠时不走。
  两次检查之间墙钟比 monotonic 多走了 SLEEP_GAP 以上，就是中间睡过一觉（DarkWake 也算）。
- 刚睡过的 WAKE_GRACE 之内：要联网的来源先看网络通不通，不通就推迟，不算失败；也不发「没有成功」的提醒。
"""
import socket
import threading
import time

SLEEP_GAP = 60          # 墙钟比 monotonic 多走这么多秒，算睡过一次
WAKE_GRACE = 20 * 60    # 醒来后这么久之内不报「没有成功」：11-02 完全醒来后 Slack 16 分钟追上
PROBE_HOST, PROBE_PORT, PROBE_TIMEOUT = "slack.com", 443, 3.0
PROBE_CACHE = 30        # 网络探测结果缓存这么多秒，同一时刻几个来源只探一次


class WakeWatch:
    def __init__(self, clock=time.time, mono=time.monotonic):
        self.clock, self.mono = clock, mono
        self._wall, self._mono = clock(), mono()
        self.last_wake: float | None = None      # 最近一次检测到睡醒的墙钟时间
        self._probe: tuple[float, bool] | None = None

    def check(self) -> bool:
        """每个 tick 调一次。返回这次是否刚睡醒。"""
        wall, mono = self.clock(), self.mono()
        slept = (wall - self._wall) - (mono - self._mono) > SLEEP_GAP
        self._wall, self._mono = wall, mono
        if slept:
            self.last_wake = wall
            self._probe = None                   # 睡前的探测结果作废
        return slept

    def recently_woke(self) -> bool:
        return self.last_wake is not None and self.clock() - self.last_wake < WAKE_GRACE

    def online(self, probe=None) -> bool:
        """能连上 slack.com:443 就算有网。DNS 解析没有超时参数，放在线程里限时。"""
        now = self.clock()
        if self._probe and now - self._probe[0] < PROBE_CACHE:
            return self._probe[1]
        ok = (probe or _probe)()
        self._probe = (now, ok)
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
