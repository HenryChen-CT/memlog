import json
from pathlib import Path

import pytest

from memlog.plugin import load_manifest
from memlog.store import Store
from memlog.supervisor import StreamProcess, backoff_seconds
from memlog.whitelist import Whitelist

FLAKY = Path(__file__).parent / "fixtures/plugins/flaky"


@pytest.fixture(autouse=True)
def sources_already_turned_on(request, monkeypatch):
    """这里测的是调度：假设用户已经把这些来源打开了。全新安装只跑 agent session 的规则另测（见文件末尾）。"""
    if "fresh_install" not in request.keywords:
        from memlog import settings
        monkeypatch.setattr(settings, "adopt", lambda store, manifests: [])


def test_backoff_grows_and_caps():
    assert [backoff_seconds(n) for n in (0, 1, 2, 10)] == [5, 10, 20, 300]


def test_stream_process_records_restarts(memlog_env):
    s = Store()
    sp = StreamProcess(load_manifest(FLAKY), s, Whitelist(s, set()), alert=lambda *a: None)
    sp.start_once()
    sp.wait(timeout=10)
    row = s.health()[0]
    assert row["last_heartbeat"] is not None
    assert len(json.loads(row["restarts"])) == 1


def test_pause_stops_everything_and_resume_catches_up(memlog_env, monkeypatch):
    from memlog import pause, supervisor
    monkeypatch.setattr(supervisor, "discover", lambda: [])
    calls = []

    class FakeSensors:
        def stop(self, labels=None): calls.append("stop")
        def start(self, labels=None): calls.append("start")

    sup = supervisor.Supervisor(sensors=FakeSensors())
    stopped = []
    sup.streams = [type("S", (), {"m": type("M", (), {"name": "qq"})(), "stop": lambda self: stopped.append(1),
                                  "ensure": lambda self: calls.append("ensure")})()]
    sup.next_poll = {"slack": 10**12}

    pause.start(minutes=15)
    sup.tick(); sup.tick()
    assert calls.count("stop") == 1 and stopped == [1] and "ensure" not in calls   # 只卸载一次，不再拉起

    pause.resume()
    sup.tick()
    assert calls[-2:] == ["start", "ensure"] and sup.next_poll["slack"] == 0       # 恢复后立即补跑


def test_disabled_source_stops_its_stream_poll_and_sensor(memlog_env, monkeypatch):
    from memlog import settings, supervisor
    from memlog.plugin import Manifest
    wechat = Manifest(name="wechat", kind="stream", command=["true"], dir=Path("."), sensors=["sensor.screen"])
    slack = Manifest(name="slack", kind="poll", command=["true"], dir=Path("."))
    monkeypatch.setattr(supervisor, "discover", lambda: [wechat, slack])
    calls = []

    class FakeSensors:
        def stop(self, labels=None): calls.append(("stop", tuple(labels or ())))
        def start(self, labels=None): calls.append(("start", tuple(labels or ())))

    sup = supervisor.Supervisor(sensors=FakeSensors())
    ran = []
    monkeypatch.setattr(sup, "_run_poll", lambda m, rid=None: ran.append(m.name))
    sp = sup.streams[0]
    monkeypatch.setattr(sp, "ensure", lambda: calls.append("ensure-wechat"))
    monkeypatch.setattr(sp, "stop", lambda: calls.append("stop-wechat"))

    settings.set_source("wechat", False)
    settings.set_source("slack", False)
    sup.tick()
    assert ("stop", ("sensor.screen",)) in calls and "stop-wechat" in calls and "ensure-wechat" not in calls
    assert ran == []

    calls.clear()
    settings.set_source("wechat", True)
    settings.set_source("slack", True)
    sup.next_poll["slack"] = 10**12
    sup.tick()
    for t in list(sup.running_polls.values()):
        t.join(timeout=5)
    assert ("start", ("sensor.screen",)) in calls and "ensure-wechat" in calls
    assert ran == ["slack"]                                       # 重新打开立即补跑，不等下一个周期


def test_resume_after_pause_only_starts_enabled_sensors(memlog_env, monkeypatch):
    from memlog import pause, settings, supervisor
    from memlog.plugin import Manifest
    wechat = Manifest(name="wechat", kind="poll", command=["true"], dir=Path("."), sensors=["sensor.screen"])
    monkeypatch.setattr(supervisor, "discover", lambda: [wechat])
    calls = []

    class FakeSensors:
        def stop(self, labels=None): calls.append(("stop", labels))
        def start(self, labels=None): calls.append(("start", tuple(labels or ())))

    sup = supervisor.Supervisor(sensors=FakeSensors())
    monkeypatch.setattr(sup, "_run_poll", lambda m, rid=None: None)
    settings.set_source("wechat", False)
    sup.tick()
    pause.start(minutes=15)
    sup.tick()
    pause.resume()
    calls.clear()
    sup.tick()
    assert ("start", ("sensor.screen",)) not in calls


def test_poll_retry_seconds_backs_off_up_to_interval():
    from memlog.supervisor import poll_retry_seconds
    assert [poll_retry_seconds(n, 900) for n in (1, 2, 3, 4, 5)] == [60, 120, 240, 480, 900]
    assert poll_retry_seconds(9, 900) == 900


def test_failed_poll_retries_soon_and_success_resets(memlog_env, monkeypatch):
    import time
    from memlog import supervisor
    from memlog.plugin import Manifest
    slack = Manifest(name="slack", kind="poll", command=["true"], dir=Path("."), interval=900)
    monkeypatch.setattr(supervisor, "discover", lambda: [slack])
    sup = supervisor.Supervisor(sensors=type("S", (), {"stop": lambda *a, **k: None,
                                                       "start": lambda *a, **k: None})())
    outcomes = iter(["failed", "timeout", "partial", "ok", "killed"])
    monkeypatch.setattr(supervisor, "run_poll", lambda *a, **k: {"outcome": next(outcomes)})

    def run_once():
        sup.next_poll["slack"] = time.time() + 900               # tick 里排好的原定下一轮
        sup._run_poll(slack)
        return sup.next_poll["slack"] - time.time()

    assert 55 < run_once() <= 60                                  # 第一次失败：1 分钟后重试（醒来时网络没好）
    assert 115 < run_once() <= 120                                # 超时也算失败，退避翻倍
    assert 25 < run_once() <= 30                                  # 只做了一部分：很快接着做，不算失败
    assert sup.poll_failures["slack"] == 2
    assert run_once() > 890 and sup.poll_failures["slack"] == 0  # 成功：恢复原间隔，失败计数清零
    assert run_once() > 890                                       # 被结束（核心退出 / 手工）不算失败


def test_refresh_request_runs_poll_now_and_reports(memlog_env, monkeypatch):
    # MCP「立刻采一轮」：不等周期，核心认领请求马上跑，跑完写结果；正在跑时等它结束再认领
    import threading
    import time
    from memlog import refresh, supervisor
    from memlog.plugin import Manifest
    qqdb = Manifest(name="qqdb", kind="poll", command=["true"], dir=Path("."), interval=900)
    monkeypatch.setattr(supervisor, "discover", lambda: [qqdb])
    sup = supervisor.Supervisor(sensors=type("S", (), {"stop": lambda *a, **k: None,
                                                       "start": lambda *a, **k: None})())
    monkeypatch.setattr(supervisor, "run_poll", lambda *a, **k: {"outcome": "ok", "stored": 3})
    sup.next_poll["qqdb"] = time.time() + 900                    # 周期还没到
    busy = threading.Thread(target=time.sleep, args=(0.3,))
    busy.start()
    sup.running_polls["qqdb"] = busy                              # 有一轮正在跑
    rid = refresh.request("qqdb")
    sup.tick()
    assert refresh.pending("qqdb")                                # 正在跑的那一轮不算，请求留着
    busy.join()
    sup.tick()
    sup.running_polls["qqdb"].join(timeout=5)
    done = refresh.wait({"qqdb": rid}, timeout=1)["qqdb"]
    assert done["outcome"] == "ok" and done["stored"] == 3 and not refresh.pending("qqdb")
    assert sup.next_poll["qqdb"] > time.time() + 800              # 跑过就重新计周期


def test_quick_request_runs_now_without_touching_the_schedule(memlog_env, monkeypatch):
    # get_unread 的快速轮：马上跑、告诉插件 quick，不重排定时的完整轮，失败也不算进重试
    import time
    from memlog import refresh, supervisor
    from memlog.plugin import Manifest
    slack = Manifest(name="slack", kind="poll", command=["true"], dir=Path("."), interval=900)
    monkeypatch.setattr(supervisor, "discover", lambda: [slack])
    sup = supervisor.Supervisor(sensors=type("S", (), {"stop": lambda *a, **k: None,
                                                       "start": lambda *a, **k: None})())
    seen = []
    monkeypatch.setattr(supervisor, "run_poll",
                        lambda *a, **k: seen.append((k.get("urgent"), k.get("quick"))) or {"outcome": "failed"})
    due = time.time() + 600
    sup.next_poll["slack"] = due
    rid = refresh.request("slack", quick=True)
    assert refresh.is_quick(rid) and not refresh.is_quick(refresh.request("jira")) and not refresh.is_quick(None)
    sup.tick()
    sup.running_polls["slack"].join(timeout=5)
    assert seen == [(True, True)]
    assert refresh.wait({"slack": rid}, timeout=1)["slack"]["outcome"] == "failed"
    assert sup.next_poll["slack"] == due and sup.poll_failures["slack"] == 0


@pytest.mark.skipif(not hasattr(__import__("signal"), "SIGUSR1"), reason="SIGUSR1 is POSIX-only")
def test_nudge_only_signals_a_core_that_just_said_it_can_be_woken(memlog_env):
    import signal
    from memlog import refresh
    sent = []
    kill = lambda pid, sig: sent.append((pid, sig))
    assert refresh.nudge(kill=kill) is False                              # 没有心跳
    refresh.beat([], clock=lambda: 1000.0)
    assert refresh.nudge(clock=lambda: 1001.0, kill=kill) is False        # 旧版核心：没装处理函数，发了会把它结束掉
    refresh.beat([], clock=lambda: 1000.0, wake=True)
    assert refresh.nudge(clock=lambda: 1030.0, kill=kill) is False        # 心跳太旧：进程号可能已经是别人的
    assert refresh.nudge(clock=lambda: 1001.0, kill=kill) is True
    import os
    assert sent == [(os.getpid(), signal.SIGUSR1)]


def test_quick_poll_sets_env_and_leaves_last_ok_alone(memlog_env):
    from memlog.plugin import load_manifest, run_poll
    s = Store()
    m = load_manifest(Path(__file__).parent / "fixtures/plugins/echo")
    assert run_poll(m, s, Whitelist(s, set()), quick=True)["outcome"] == "ok"
    assert not any(r["last_ok"] for r in s.health() if r["plugin"] == "echo")
    run_poll(m, s, Whitelist(s, set()))
    assert next(r for r in s.health() if r["plugin"] == "echo")["last_ok"]


def test_refresh_wait_times_out_when_nobody_claims(memlog_env):
    from memlog import refresh
    rid = refresh.request("slack")
    ticks = iter(range(100))
    out = refresh.wait({"slack": rid}, timeout=3, clock=lambda: next(ticks), sleep=lambda s: None)
    assert out == {"slack": None} and refresh.pending("slack")


def test_core_state_tells_down_busy_idle_apart(memlog_env):
    # 请求没被认领时：没心跳 / 心跳过期 = down；插件上一轮还在跑 = busy；其余 = idle
    from memlog import refresh
    assert refresh.core_state("qqdb") == ("down", None)
    refresh.beat(["qqdb"], clock=lambda: 1000.0)
    assert refresh.core_state("qqdb", clock=lambda: 1005.0) == ("busy", 5.0)
    assert refresh.core_state("slack", clock=lambda: 1005.0) == ("idle", 5.0)
    assert refresh.core_state("qqdb", clock=lambda: 1000.0 + refresh.HEARTBEAT_STALE + 1)[0] == "down"


def test_quick_request_does_not_overwrite_pending_full_request(memlog_env, monkeypatch):
    # 当 full 请求还在排队时，quick 请求写入独立文件，不覆盖 full 的 rid；认领时 full 优先于 quick，双方都能收到 done
    import time
    from memlog import refresh, supervisor
    from memlog.plugin import Manifest
    qqdb = Manifest(name="qqdb", kind="poll", command=["true"], dir=Path("."), interval=900)
    monkeypatch.setattr(supervisor, "discover", lambda: [qqdb])
    sup = supervisor.Supervisor(sensors=type("S", (), {"stop": lambda *a, **k: None,
                                                       "start": lambda *a, **k: None})())
    seen = []
    monkeypatch.setattr(supervisor, "run_poll",
                        lambda *a, **k: seen.append(bool(k.get("quick"))) or {"outcome": "ok", "stored": 1})
    sup.next_poll["qqdb"] = time.time() + 900
    full_rid = refresh.request("qqdb", quick=False)
    quick_rid = refresh.request("qqdb", quick=True)
    assert not refresh.is_quick(full_rid) and refresh.is_quick(quick_rid)
    assert refresh.pending("qqdb")

    sup.tick()
    sup.running_polls["qqdb"].join(timeout=5)
    assert refresh.wait({"qqdb": full_rid}, timeout=1)["qqdb"]["outcome"] == "ok"
    assert refresh.pending("qqdb")          # quick 请求仍在排队，未被丢失

    sup.tick()
    sup.running_polls["qqdb"].join(timeout=5)
    assert refresh.wait({"qqdb": quick_rid}, timeout=1)["qqdb"]["outcome"] == "ok"
    assert not refresh.pending("qqdb")
    assert seen == [False, True]


def _bare_supervisor(monkeypatch):
    from memlog import supervisor
    monkeypatch.setattr(supervisor, "discover", lambda: [])
    return supervisor.Supervisor(sensors=type("S", (), {"stop": lambda *a, **k: None,
                                                        "start": lambda *a, **k: None})())


def test_housekeeping_loop_survives_errors(memlog_env, monkeypatch):
    # 整理在单独线程里跑：一轮出错只记 health，下一轮照跑，不拖垮核心
    from memlog import supervisor
    sup = _bare_supervisor(monkeypatch)
    monkeypatch.setattr(supervisor, "HOUSEKEEPING_EVERY", 0)
    calls = []

    def housekeeping():
        calls.append(1)
        if len(calls) == 1:
            raise RuntimeError("boom")
        sup.stopping.set()
    monkeypatch.setattr(sup, "housekeeping", housekeeping)
    sup._housekeeping_loop()
    assert len(calls) == 2
    row = sup.store.db.execute("select last_error from health where plugin='housekeeping'").fetchone()
    assert "boom" in row[0]


def test_slow_housekeeping_logs_each_step(memlog_env, monkeypatch, capsys):
    from memlog import supervisor
    sup = _bare_supervisor(monkeypatch)
    monkeypatch.setenv("MEMLOG_EMBED", "0")
    for name in ("apply_retention", "bigram_sync"):
        monkeypatch.setattr(supervisor, name, lambda *a, **k: None)
    monkeypatch.setattr(supervisor, "HOUSEKEEPING_SLOW", 0)
    sup.housekeeping()
    out = capsys.readouterr().out
    assert "housekeeping 用时" in out and "bigram=" in out and "optimize=" in out
    monkeypatch.setattr(supervisor, "HOUSEKEEPING_SLOW", 3600)
    sup.housekeeping()
    assert capsys.readouterr().out == ""


def test_tick_refreshes_status_json_during_slow_housekeeping(memlog_env, monkeypatch):
    from memlog import supervisor
    sup = _bare_supervisor(monkeypatch)
    now_t = 1_700_000_000.0
    monkeypatch.setattr(sup, "clock", lambda: now_t)
    flushed = []
    monkeypatch.setattr(sup.health, "write_status_json", lambda *a, **k: flushed.append(k.get("now_ts")))
    sup._last_status_flush = now_t - supervisor.STATUS_HEARTBEAT_EVERY - 1
    sup.tick()
    assert flushed == [now_t]
    # 未满周期不重复刷新
    now_t += 5.0
    sup.tick()
    assert flushed == [1_700_000_000.0]
    # 满周期后再次刷新，不依赖 housekeeping 线程完成
    now_t += supervisor.STATUS_HEARTBEAT_EVERY
    sup.tick()
    assert flushed == [1_700_000_000.0, now_t]


def test_housekeeping_writes_status_json_before_people(memlog_env, monkeypatch):
    from memlog import people, supervisor
    sup = _bare_supervisor(monkeypatch)
    order = []
    monkeypatch.setattr(sup.health, "write_status_json", lambda *a, **k: order.append("status_json"))
    monkeypatch.setattr(people, "maybe_suggest", lambda db: order.append("people"))
    monkeypatch.setattr(supervisor, "apply_retention", lambda *a, **k: None)
    monkeypatch.setattr(supervisor, "bigram_sync", lambda *a, **k: None)
    monkeypatch.setenv("MEMLOG_EMBED", "0")
    sup.housekeeping()
    assert order.index("status_json") < order.index("people")


def test_network_poll_deferred_while_offline_after_wake(memlog_env, monkeypatch):
    # 刚睡醒没网：要联网的来源推迟一分钟，不跑、不算失败；不联网的照常跑
    import time
    from memlog import supervisor
    from memlog.plugin import Manifest
    slack = Manifest(name="slack", kind="poll", command=["true"], dir=Path("."), interval=900, network=True)
    local = Manifest(name="claude-session", kind="poll", command=["true"], dir=Path("."), interval=300)
    monkeypatch.setattr(supervisor, "discover", lambda: [slack, local])
    sup = supervisor.Supervisor(sensors=type("S", (), {"stop": lambda *a, **k: None,
                                                       "start": lambda *a, **k: None})())
    ran = []
    monkeypatch.setattr(supervisor, "run_poll", lambda m, *a, **k: ran.append(m.name) or {"outcome": "ok"})
    monkeypatch.setattr(sup.wake, "recently_woke", lambda: True)
    monkeypatch.setattr(sup.wake, "online", lambda: False)
    sup.tick()
    for t in sup.running_polls.values():
        t.join(timeout=5)
    assert ran == ["claude-session"]
    assert 55 < sup.next_poll["slack"] - time.time() <= 60 and sup.poll_failures["slack"] == 0
    monkeypatch.setattr(sup.wake, "online", lambda: True)    # 网络回来了
    sup.next_poll["slack"] = 0
    sup.tick()
    sup.running_polls["slack"].join(timeout=5)
    assert ran[-1] == "slack"


@pytest.mark.skipif(not Path("/dev/fd").exists(), reason="/dev/fd is POSIX-only")
def test_poll_threads_do_not_leak_db_connections(memlog_env, monkeypatch):
    # 每轮采集一个新线程；线程结束不关连接，句柄积到 256 就崩（Too many open files，2026-10-26/27）
    import os
    from memlog import supervisor
    from memlog.plugin import Manifest
    slack = Manifest(name="slack", kind="poll", command=["true"], dir=Path("."), interval=900)
    monkeypatch.setattr(supervisor, "discover", lambda: [slack])
    sup = supervisor.Supervisor(sensors=type("S", (), {"stop": lambda *a, **k: None,
                                                       "start": lambda *a, **k: None})())

    def fake_run_poll(m, store, *a, **k):
        store.health_update(m.name, last_ok="2026-11-02T00:00:00+00:00")    # 用到本线程的连接
        return {"outcome": "ok"}
    monkeypatch.setattr(supervisor, "run_poll", fake_run_poll)
    import threading
    before = len(os.listdir("/dev/fd"))
    for _ in range(30):
        t = threading.Thread(target=sup._run_poll, args=(slack,))
        t.start()
        t.join()
    assert len(os.listdir("/dev/fd")) - before < 5


@pytest.mark.skipif(not Path("/dev/fd").exists(), reason="/dev/fd is POSIX-only")
def test_store_closes_connections_left_by_finished_threads(memlog_env):
    import os
    import threading
    from memlog.store import Store
    s = Store()
    before = len(os.listdir("/dev/fd"))
    for _ in range(30):                           # 线程用完不调 close_thread
        t = threading.Thread(target=lambda: s.db.execute("select 1").fetchall())
        t.start()
        t.join()
    assert len(os.listdir("/dev/fd")) - before < 5


@pytest.mark.fresh_install
def test_fresh_install_only_polls_agent_sessions(memlog_env, monkeypatch):
    # 全新安装：只有 agent session 装上就采；Slack、QQ 这些要用户自己打开，之前一轮都不跑
    from memlog import settings, supervisor
    from memlog.plugin import Manifest
    names = ("claude-session", "qqdb", "slack")
    monkeypatch.setattr(supervisor, "discover", lambda: [
        Manifest(name=n, kind="poll", command=["true"], dir=Path("."), interval=900) for n in names])
    sup = supervisor.Supervisor(sensors=type("S", (), {"stop": lambda *a, **k: None,
                                                       "start": lambda *a, **k: None})())
    ran = []
    monkeypatch.setattr(supervisor, "run_poll", lambda m, *a, **k: ran.append(m.name) or {"outcome": "ok"})
    sup.tick()
    for t in list(sup.running_polls.values()):
        t.join(timeout=5)
    assert ran == ["claude-session"]
    settings.set_source("slack", True)                     # 用户打开 Slack：下一拍就采
    sup.tick()
    for t in list(sup.running_polls.values()):
        t.join(timeout=5)
    assert sorted(ran) == ["claude-session", "slack"]


@pytest.mark.skipif(not hasattr(__import__("signal"), "SIGUSR1"), reason="SIGUSR1 is POSIX-only")
def test_run_wakes_on_sigusr1_storm_without_deadlock(memlog_env, monkeypatch):
    """高频 SIGUSR1 打在主循环等待窗口里不能自死锁，SIGTERM 能干净退出。"""
    import os
    import signal
    import threading
    import time
    from memlog import supervisor

    sup = _bare_supervisor(monkeypatch)
    monkeypatch.setattr(supervisor, "serve_deja", lambda *a, **k: None)
    monkeypatch.setattr(sup.deja, "recall", lambda *a, **k: None)
    monkeypatch.setattr(sup.deja, "close", lambda *a, **k: None)
    monkeypatch.setattr(sup, "_housekeeping_loop", lambda: None)
    monkeypatch.setattr(supervisor, "TICK", 10.0)

    ticks = []
    monkeypatch.setattr(sup, "tick", lambda: ticks.append(time.monotonic()))

    old_usr1 = signal.getsignal(signal.SIGUSR1)
    old_term = signal.getsignal(signal.SIGTERM)
    pid = os.getpid()

    def hammer():
        deadline = time.monotonic() + 2.0
        while len(ticks) < 1 and time.monotonic() < deadline:
            time.sleep(0.01)
        for _ in range(50):
            os.kill(pid, signal.SIGUSR1)
            time.sleep(0.002)
        os.kill(pid, signal.SIGTERM)

    t = threading.Thread(target=hammer, daemon=True)
    t.start()
    try:
        started = time.monotonic()
        sup.run()
        elapsed = time.monotonic() - started
    finally:
        signal.signal(signal.SIGUSR1, old_usr1)
        signal.signal(signal.SIGTERM, old_term)
        t.join(timeout=2)

    assert elapsed < 3.0, f"SIGUSR1 唤醒或 SIGTERM 退出耗时异常：{elapsed:.2f}s"
    assert len(ticks) >= 2
    assert sup.stopping.is_set()

