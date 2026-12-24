import json
from datetime import datetime, timedelta, timezone
from pathlib import Path

from memlog import doctor, pause, settings, supervisor
from memlog.health import Health
from memlog.plugin import Manifest, run_poll
from memlog.store import Store
from memlog.wake import WAKE_GRACE, WakeWatch, awake_elapsed, load_state, state_path
from memlog.whitelist import Whitelist


class Clock:
    def __init__(self, wall=1_780_000_000.0, mono=50.0):
        self.wall, self.mono = wall, mono

    def awake(self, s):
        self.wall += s
        self.mono += s

    def sleep(self, s):                          # 休眠时墙钟照走，monotonic 不走
        self.wall += s

    def iso(self):
        return datetime.fromtimestamp(self.wall, timezone.utc).isoformat()


def _watch(state_file=None, probe=None):
    c = Clock()
    return c, WakeWatch(clock=lambda: c.wall, mono=lambda: c.mono, probe=probe, state_file=state_file)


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


def test_does_not_infer_sleep_from_idle_or_slow_awake_gap():
    """长时间清醒无消息或主循环卡顿（wall 和 monotonic 同步前进）绝不能误判成休眠。"""
    c, w = _watch()
    c.awake(3600)
    assert w.check() is False
    assert w.recently_woke() is False
    assert w.sleep_intervals() == []
    assert w.slept_between(c.wall - 3600, c.wall) is False


def test_sleep_intervals_persist_and_subtract_multi_day_sleep(memlog_env):
    """跨夜与多天休眠（含 DarkWake 多次短醒）持久化到 state/wake.json，扣除休眠后不误报故障。"""
    sf = state_path()
    c, w = _watch(state_file=sf)
    last_ok_ts = c.wall
    last_ok_iso = c.iso()

    # 模拟 3 天合盖：每天多次休眠 + DarkWake 短醒 30 秒
    for _ in range(6):
        c.sleep(12 * 3600)
        c.awake(30)
        assert w.check() is True

    saved = load_state(sf)
    assert saved["last_wake"] == c.wall
    assert len(saved["sleeps"]) == 6
    # 清醒经过时间仅约 6 * 30s = 180s，而非 72 小时
    awake = awake_elapsed(last_ok_ts, c.wall, saved["sleeps"])
    assert 175 <= awake <= 185

    # 健康评估、status.json、doctor 均不将 3 天休眠误判为故障
    s = Store()
    m = Manifest(name="slack", kind="poll", command=["true"], dir=Path("."), stale_after=3600, network=True)
    s.health_update("slack", last_ok=last_ok_iso)
    sent = []
    h = Health(s, [m], notify=lambda t, msg: sent.append(msg))
    h.evaluate(woke_recently=w.recently_woke(), sleeps=w.sleep_intervals(), now_ts=c.wall)
    assert sent == []

    h.write_status_json(paused=None, woke_recently=w.recently_woke(), sleeps=w.sleep_intervals(), now_ts=c.wall)
    st = json.loads((memlog_env[0] / "state/status.json").read_text(encoding="utf-8"))
    assert st["sources"][0]["ok"] is True

    checks = {ck.name: ck for ck in doctor.check_sources(s, [m], wake_state=saved, now_ts=c.wall)}
    assert checks["来源 slack"].status == doctor.OK
    assert "休眠" in checks["来源 slack"].detail


def test_real_failure_while_awake_is_not_masked_by_past_sleep(memlog_env):
    """曾经休眠过但醒来后持续失败超过 stale_after，健康评估与 doctor 必须照常报警/报错。"""
    c, w = _watch(state_file=state_path())
    s = Store()
    m = Manifest(name="slack", kind="poll", command=["true"], dir=Path("."), stale_after=1800, network=True)
    s.health_update("slack", last_ok=c.iso())

    c.sleep(8 * 3600)          # 跨夜睡 8 小时
    c.awake(10)
    assert w.check() is True

    # 醒来后持续清醒 40 分钟仍未成功且出错
    c.awake(40 * 60)
    w.check()
    assert w.recently_woke() is False
    s.health_update("slack", last_error="auth invalid", last_error_at=c.iso())

    sent = []
    h = Health(s, [m], notify=lambda t, msg: sent.append(msg))
    h.evaluate(woke_recently=w.recently_woke(), sleeps=w.sleep_intervals(), now_ts=c.wall)
    assert len(sent) == 1 and "auth invalid" in sent[0]

    checks = {ck.name: ck for ck in doctor.check_sources(s, [m], wake_state=load_state(), now_ts=c.wall)}
    assert checks["来源 slack"].status == doctor.FAIL
    assert "auth invalid" in checks["来源 slack"].detail


def test_in_flight_poll_interrupted_by_sleep_preserves_cursor_and_avoids_fault(memlog_env, tmp_path):
    """睡前在途 poll 因真实系统休眠中断退出：不推进游标、不污染 last_error、不弹告警，唤醒后从原游标恢复。"""
    import sys
    c, w = _watch(state_file=state_path())
    s = Store()
    s.set_cursor("fake_net", {"seq": 42})
    s.health_update("fake_net", last_ok=c.iso())
    alerts = []

    code = (
        'import json, sys\n'
        'print(json.dumps({"type":"error","message":"网络不可用：sleep reset"}))\n'
        'print(json.dumps({"type":"alert","key":"net","message":"should not fire"}))\n'
        'print(json.dumps({"type":"cursor","value":{"seq":99}}))\n'
        'sys.exit(1)\n'
    )
    m = Manifest(name="fake_net", kind="poll", command=[sys.executable, "-I", "-c", code],
                 dir=tmp_path, timeout=10, network=True)

    # 模拟进程执行期间发生真实系统休眠：clock 第一次取开始时间，第二次进入休眠后唤醒
    calls = {"n": 0}

    def stepped_clock():
        calls["n"] += 1
        if calls["n"] == 2:
            c.sleep(3600)
            c.awake(2)
        return c.wall

    res = run_poll(m, s, Whitelist(s), alert=lambda k, msg: alerts.append((k, msg)),
                   clock=stepped_clock, mono=lambda: c.mono,
                   was_interrupted_by_sleep=w.slept_between)
    assert res["outcome"] == "sleep_interrupted"
    assert s.get_cursor("fake_net") == {"seq": 42}        # 绝不推进游标
    assert alerts == []                                    # 不弹误报提醒
    row = next(r for r in s.health() if r["plugin"] == "fake_net")
    assert row["last_error"] is None                       # 不污染故障状态


def test_real_poll_failure_without_sleep_records_error_and_keeps_cursor(memlog_env, tmp_path):
    """未发生休眠的真实失败：必须记录错误、触发告警且不推进游标。"""
    import sys
    c, w = _watch(state_file=state_path())
    s = Store()
    s.set_cursor("fake_net", {"seq": 42})
    alerts = []

    code = (
        'import json, sys\n'
        'print(json.dumps({"type":"error","message":"HTTP 500"}))\n'
        'print(json.dumps({"type":"alert","key":"net","message":"real alert"}))\n'
        'print(json.dumps({"type":"cursor","value":{"seq":99}}))\n'
        'sys.exit(1)\n'
    )
    m = Manifest(name="fake_net", kind="poll", command=[sys.executable, "-I", "-c", code],
                 dir=tmp_path, timeout=10, network=True)
    res = run_poll(m, s, Whitelist(s), alert=lambda k, msg: alerts.append((k, msg)),
                   clock=lambda: c.wall, mono=lambda: c.mono,
                   was_interrupted_by_sleep=w.slept_between)
    assert res["outcome"] == "failed"
    assert s.get_cursor("fake_net") == {"seq": 42}
    assert alerts == [("fake_net:net", "real alert")]
    row = next(r for r in s.health() if r["plugin"] == "fake_net")
    assert "HTTP 500" in row["last_error"]


def test_wake_staggers_polls_waits_for_network_and_respects_pause_and_disabled(memlog_env, monkeypatch):
    """短睡/长睡唤醒后：
    1) 错峰启动、限制并发，避免并发风暴；
    2) 断网期间网络源推迟不算失败，联网后按游标恢复；
    3) 停用源与手动暂停保持原样，不越权采集。"""
    c, w = _watch(state_file=state_path())
    net_state = {"online": False}
    w._default_probe = lambda: net_state["online"]

    manifests = [
        Manifest(name="local_a", kind="poll", command=["true"], dir=Path("."), interval=300),
        Manifest(name="local_b", kind="poll", command=["true"], dir=Path("."), interval=300),
        Manifest(name="net_a", kind="poll", command=["true"], dir=Path("."), interval=900, network=True),
        Manifest(name="net_b", kind="poll", command=["true"], dir=Path("."), interval=900, network=True),
        Manifest(name="off_src", kind="poll", command=["true"], dir=Path("."), interval=300),
    ]
    monkeypatch.setattr(supervisor, "discover", lambda: manifests)
    monkeypatch.setattr(settings, "adopt", lambda store, ms: [])
    settings.set_source("off_src", False)

    fake_sensors = type("S", (), {"stop": lambda *a, **k: None, "start": lambda *a, **k: None})()
    sup = supervisor.Supervisor(sensors=fake_sensors, wake=w, clock=lambda: c.wall)
    for m in manifests:
        sup.next_poll[m.name] = c.wall - 10     # 假设睡前均已到期

    ran = []
    monkeypatch.setattr(supervisor, "run_poll", lambda m, *a, **k: ran.append((m.name, c.wall)) or {"outcome": "ok"})

    # 1. 手动暂停期间发生休眠唤醒：绝不启动任何采集
    pause.start(minutes=60, now=datetime.fromtimestamp(c.wall, timezone.utc))
    c.sleep(1800)
    c.awake(5)
    sup.tick()
    assert ran == []

    # 解除暂停并再次经历短睡（5 分钟）唤醒
    pause.resume()
    sup.tick()
    for t in list(sup.running_polls.values()):
        t.join(timeout=5)
    ran.clear()
    for m in manifests:
        sup.next_poll[m.name] = c.wall - 10

    c.sleep(300)
    c.awake(1)
    wake_t = c.wall
    sup.tick()
    for t in list(sup.running_polls.values()):
        t.join(timeout=5)
    # 唤醒第 0 秒仅启动排第一的本地源，其余错峰排程
    assert [name for name, _ in ran] == ["local_a"]
    assert sup.next_poll["local_b"] == wake_t + supervisor.WAKE_STAGGER
    assert sup.next_poll["net_a"] == wake_t + 2 * supervisor.WAKE_STAGGER
    assert sup.next_poll["net_b"] == wake_t + 3 * supervisor.WAKE_STAGGER

    # 推进到第 1、2、3 错峰点：此时仍断网，local_b 跑完，net_a/net_b 推迟且失败计数为 0
    for _ in range(3):
        c.awake(supervisor.WAKE_STAGGER)
        sup.tick()
        for t in list(sup.running_polls.values()):
            t.join(timeout=5)
    assert [name for name, _ in ran] == ["local_a", "local_b"]
    assert sup.poll_failures["net_a"] == 0 and sup.poll_failures["net_b"] == 0

    # 网络恢复后，推进到推迟点：net_a / net_b 恢复采集，off_src 始终未跑
    net_state["online"] = True
    c.awake(supervisor.POLL_RETRY_FIRST + 5)
    sup.tick()
    for t in list(sup.running_polls.values()):
        t.join(timeout=5)
    assert set(name for name, _ in ran) == {"local_a", "local_b", "net_a", "net_b"}
    assert "off_src" not in [name for name, _ in ran]


def test_status_json_recovery_waiting_network_partial_and_exit(memlog_env, monkeypatch):
    """验证核心 status.json 恢复态流转：
    1) 刚醒断网写入 waiting_network；
    2) Slack 多段 partial(75) 期间保持 syncing、ok=True、不暴露虚假 error 且不弹 stale 告警；
    3) 最后一段 ok 后立刻退出恢复态（recovery=None, state=ok）。"""
    from memlog.plugin import PARTIAL_ERROR_MSG
    c, w = _watch(state_file=state_path())
    online = {"ok": False}
    w._default_probe = lambda: online["ok"]

    slack = Manifest(name="slack", kind="poll", command=["true"], dir=Path("."), interval=900, stale_after=1800, network=True)
    monkeypatch.setattr(supervisor, "discover", lambda: [slack])
    monkeypatch.setattr(settings, "adopt", lambda store, ms: [])

    fake_sensors = type("S", (), {"stop": lambda *a, **k: None, "start": lambda *a, **k: None})()
    sup = supervisor.Supervisor(sensors=fake_sensors, wake=w, clock=lambda: c.wall)
    sup.store.health_update("slack", last_ok=c.iso())
    sup.next_poll["slack"] = c.wall - 10

    # 8h 休眠唤醒但断网
    c.sleep(8 * 3600)
    c.awake(2)
    sup.tick()
    st_file = memlog_env[0] / "state/status.json"
    st = json.loads(st_file.read_text(encoding="utf-8"))
    assert st["recovery"]["state"] == "waiting_network"
    assert st["sources"][0]["state"] == "waiting_network"
    assert st["sources"][0]["ok"] is True

    # 网络恢复，进入多段 partial 补采
    online["ok"] = True
    outcomes = iter(["partial", "partial", "ok"])

    def fake_poll(m, store, *a, **k):
        out = next(outcomes)
        if out == "partial":
            store.health_update(m.name, last_error=PARTIAL_ERROR_MSG, last_error_at=c.iso())
        else:
            store.health_update(m.name, last_ok=c.iso())
        return {"outcome": out}

    monkeypatch.setattr(supervisor, "run_poll", fake_poll)
    c.awake(supervisor.POLL_RETRY_FIRST + 5)
    sup.tick()
    sup.running_polls["slack"].join(timeout=5)
    st_p1 = json.loads(st_file.read_text(encoding="utf-8"))
    assert st_p1["recovery"]["state"] == "syncing"
    assert st_p1["sources"][0]["state"] == "syncing"
    assert st_p1["sources"][0]["ok"] is True
    assert st_p1["sources"][0]["error"] is None

    # 即使超过宽限期，只要仍在健康分块 partial 续采中，不弹 stale 误报
    alerts = []
    sup.health._notify = lambda t, msg: alerts.append(msg)
    sup.health.evaluate(paused=False, woke_recently=False, sleeps=w.sleep_intervals(),
                        now_ts=c.wall + 3600, catching_up=set(sup.partial_sources))
    assert alerts == []

    # 第 2 段 partial
    c.awake(supervisor.POLL_PARTIAL_RETRY + 2)
    sup.tick()
    sup.running_polls["slack"].join(timeout=5)
    st_p2 = json.loads(st_file.read_text(encoding="utf-8"))
    assert st_p2["recovery"]["state"] == "syncing"
    assert st_p2["sources"][0]["state"] == "syncing"

    # 第 3 段 ok：立刻退出恢复态
    c.awake(supervisor.POLL_PARTIAL_RETRY + 2)
    sup.tick()
    sup.running_polls["slack"].join(timeout=5)
    st_done = json.loads(st_file.read_text(encoding="utf-8"))
    assert st_done["recovery"] is None
    assert st_done["sources"][0]["state"] == "ok"
    assert st_done["sources"][0]["ok"] is True
    assert st_done["sources"][0]["error"] is None


