from memlog.wake import WAKE_GRACE, WakeWatch


class Clock:
    def __init__(self):
        self.wall, self.mono = 1000.0, 50.0

    def awake(self, s):
        self.wall += s
        self.mono += s

    def sleep(self, s):                          # 休眠时墙钟照走，monotonic 不走
        self.wall += s


def _watch():
    c = Clock()
    return c, WakeWatch(clock=lambda: c.wall, mono=lambda: c.mono)


def test_detects_sleep_from_wall_vs_monotonic_gap():
    c, w = _watch()
    c.awake(1)
    assert not w.check() and not w.recently_woke()
    c.sleep(900)                                  # 一次 15 分钟的休眠（DarkWake 之间）
    c.awake(1)
    assert w.check() and w.recently_woke()
    c.awake(WAKE_GRACE - 10)
    w.check()
    assert w.recently_woke()
    c.awake(20)
    w.check()
    assert not w.recently_woke()                  # 宽限期过了


def test_online_probe_is_cached_and_reset_by_sleep():
    c, w = _watch()
    calls = []

    def probe():
        calls.append(1)
        return False

    assert w.online(probe) is False
    assert w.online(probe) is False and len(calls) == 1     # 30 秒内不重复探测
    c.sleep(900)
    w.check()
    assert w.online(lambda: True) is True                     # 睡醒后旧结果作废
