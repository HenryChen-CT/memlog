"""v0.3.0 第一阶段自适应采集与休息时间隔离测试（全虚构数据，不触碰真实库/配置/服务）。"""
from __future__ import annotations

import json
import threading
import time
from datetime import datetime, timedelta, timezone
from pathlib import Path

import pytest

from memlog import adaptive, doctor, pause, paths, refresh, settings, supervisor
from memlog.cli import main as cli_main
from memlog.health import Health
from memlog.plugin import Manifest, load_manifest, run_poll
from memlog.store import Store
from memlog.wake import WakeWatch
from memlog.whitelist import Whitelist

TZ_PLUS8 = timezone(timedelta(hours=8))


class FakeClock:
    def __init__(self, wall: float, mono: float = 100.0):
        self.wall = wall
        self.mono = mono

    def advance(self, seconds: float) -> None:
        self.wall += seconds
        self.mono += seconds

    def sleep(self, seconds: float) -> None:
        self.wall += seconds


def _ts(hour: int, minute: int, day: int = 20, tz=TZ_PLUS8) -> float:
    return datetime(2026, 12, day, hour, minute, 0, tzinfo=tz).timestamp()


def _inline_plugin(tmp_path: Path, name: str, code: str, *, capabilities=None,
                   quiet_interval=None, adaptive_cfg=None, interval: int = 900,
                   timeout: int = 60, network: bool = False) -> Manifest:
    d = tmp_path / f"plugin_{name}"
    d.mkdir(parents=True, exist_ok=True)
    script = d / "plugin.py"
    script.write_text(code, encoding="utf-8")
    lines = [
        f'name = "{name}"',
        'kind = "poll"',
        'command = ["{python}", "-I", "plugin.py"]',
        f"interval = {interval}",
        f"timeout = {timeout}",
        'whitelist = "required"',
        f"stale_after = {interval * 2}",
        f"network = {'true' if network else 'false'}",
    ]
    if quiet_interval is not None:
        lines.append(f"quiet_interval = {quiet_interval}")
    if capabilities is not None:
        caps_str = ", ".join(f'"{c}"' for c in capabilities)
        lines.append(f"capabilities = [{caps_str}]")
    if adaptive_cfg:
        lines.append("[adaptive]")
        for k, v in adaptive_cfg.items():
            lines.append(f"{k} = {v}")
    (d / "manifest.toml").write_text("\n".join(lines) + "\n", encoding="utf-8")
    return load_manifest(d)


def _dummy_sensors():
    return type("S", (), {"stop": lambda *a, **k: None, "start": lambda *a, **k: None})()


@pytest.fixture(autouse=True)
def _skip_adopt(monkeypatch):
    monkeypatch.setattr(settings, "adopt", lambda store, manifests: [])


# ── 1. 跨夜休息时间边界 & 设置入口 ──────────────────────────────────────────

def test_quiet_hours_overnight_and_same_day_boundaries():
    cfg_off = {"enabled": False, "start": "22:00", "end": "08:00"}
    assert adaptive.is_quiet_hours(_ts(23, 0), config=cfg_off, tz=TZ_PLUS8) is False

    cfg = {"enabled": True, "start": "22:00", "end": "08:00"}
    assert adaptive.is_quiet_hours(_ts(21, 59), config=cfg, tz=TZ_PLUS8) is False
    assert adaptive.is_quiet_hours(_ts(22, 0), config=cfg, tz=TZ_PLUS8) is True
    assert adaptive.is_quiet_hours(_ts(23, 59), config=cfg, tz=TZ_PLUS8) is True
    assert adaptive.is_quiet_hours(_ts(0, 0, day=21), config=cfg, tz=TZ_PLUS8) is True
    assert adaptive.is_quiet_hours(_ts(7, 59, day=21), config=cfg, tz=TZ_PLUS8) is True
    assert adaptive.is_quiet_hours(_ts(8, 0, day=21), config=cfg, tz=TZ_PLUS8) is False

    same_day = {"enabled": True, "start": "13:00", "end": "14:00"}
    assert adaptive.is_quiet_hours(_ts(12, 59), config=same_day, tz=TZ_PLUS8) is False
    assert adaptive.is_quiet_hours(_ts(13, 0), config=same_day, tz=TZ_PLUS8) is True
    assert adaptive.is_quiet_hours(_ts(13, 59), config=same_day, tz=TZ_PLUS8) is True
    assert adaptive.is_quiet_hours(_ts(14, 0), config=same_day, tz=TZ_PLUS8) is False


def test_quiet_hours_cli_and_settings_validation(memlog_env):
    assert settings.quiet_hours() == {"enabled": False, "start": "22:00", "end": "08:00"}
    # 先写入其他偏好，确认保存休息时间绝不覆盖其他设置
    settings.set_value("notifications", False)
    settings.set_source("slack", False)
    settings.set_default_all("claude-session", True)
    settings.set_default_dm("qqdb", True)
    settings.set_mention_anywhere("slack", False)

    assert cli_main(["setting", "quiet_hours_enabled", "on"]) == 0
    assert cli_main(["setting", "quiet_hours_start", "23:30"]) == 0
    assert cli_main(["setting", "quiet_hours_end", "7:15"]) == 0
    assert settings.quiet_hours() == {"enabled": True, "start": "23:30", "end": "07:15"}

    # 复合键值 quiet_hours 一次原子更新起止（支持跨午夜）
    assert cli_main(["setting", "quiet_hours", "22:30-07:30"]) == 0
    assert settings.quiet_hours() == {"enabled": True, "start": "22:30", "end": "07:30"}

    # 非法格式或起止相同必须拒绝，且保持原值
    assert cli_main(["setting", "quiet_hours_start", "25:00"]) == 1
    assert cli_main(["setting", "quiet_hours_end", "22:30"]) == 1
    assert cli_main(["setting", "quiet_hours", "22:00-22:00"]) == 1
    assert settings.quiet_hours() == {"enabled": True, "start": "22:30", "end": "07:30"}

    # 其他偏好完好无损
    loaded = settings.load()
    assert loaded["notifications"] is False
    assert "slack" in loaded["disabled_sources"]
    assert loaded["default_all_sources"] == ["claude-session"]
    assert loaded["default_dm_sources"] == ["qqdb"]
    assert loaded["mention_anywhere_sources"] == []


def test_quiet_hours_mid_window_toggle_off_and_exit_recover_without_false_alert(memlog_env, monkeypatch):
    """休息时间中途手动关闭或调整时间退出：立即可按正常周期恢复采集，且过渡期内不误报过期。"""
    clk = FakeClock(_ts(22, 30))
    m = Manifest(name="demo", kind="poll", command=["true"], dir=Path("."), interval=900, stale_after=1800)
    monkeypatch.setattr(supervisor, "discover", lambda: [m])
    settings.set_quiet_hours(enabled=True, start="22:00", end="08:00")

    wake = WakeWatch(clock=lambda: clk.wall, mono=lambda: clk.mono)
    sup = supervisor.Supervisor(sensors=_dummy_sensors(), wake=wake, clock=lambda: clk.wall)
    sup.tz = TZ_PLUS8
    ran = []

    def fake_run(mm, *a, **k):
        ran.append((clk.wall, k.get("quiet_hours")))
        sup.store.health_update("demo", last_ok=datetime.fromtimestamp(clk.wall, timezone.utc).isoformat())
        return {"outcome": "ok"}

    monkeypatch.setattr(supervisor, "run_poll", fake_run)

    # 22:30 休息时间内跑一轮：下一轮被排到 22:30 + 2700s (23:15)
    sup.tick()
    sup.running_polls["demo"].join(timeout=5)
    assert len(ran) == 1 and ran[0][1] is True
    assert sup.next_poll["demo"] == pytest.approx(clk.wall + 2700)

    # 23:05（距上次成功 35 分钟 > 正常 stale_after 30 分钟）：中途关闭休息时间
    clk.advance(35 * 60)
    settings.set_quiet_hours(enabled=False)

    # tick 识别离开休息时间：因已距上次成功 35m > 正常 15m，立刻补采并将下轮恢复为正常 900s
    # 同时在补采完成前的健康评估不因 35m > 30m 误报
    sup._quiet_left_at = clk.wall
    sent = []
    h = Health(sup.store, [m], notify=lambda t, msg: sent.append(msg))
    h.evaluate(now_ts=clk.wall, tz=TZ_PLUS8, quiet_left_at=sup._quiet_left_at)
    assert sent == []
    h.write_status_json(paused=None, now_ts=clk.wall, tz=TZ_PLUS8, quiet_left_at=sup._quiet_left_at)
    st = json.loads((paths.state_dir() / "status.json").read_text(encoding="utf-8"))
    assert st["sources"][0]["ok"] is True

    sup.tick()
    sup.running_polls["demo"].join(timeout=5)
    assert len(ran) == 2 and ran[1][1] is None
    assert sup.next_poll["demo"] == pytest.approx(clk.wall + 900)


def test_quiet_hours_slows_down_without_stopping_and_recovers_on_exit(memlog_env, monkeypatch):
    clk = FakeClock(_ts(22, 30))
    m = Manifest(name="demo", kind="poll", command=["true"], dir=Path("."), interval=900, stale_after=1800)
    monkeypatch.setattr(supervisor, "discover", lambda: [m])
    settings.set_quiet_hours(enabled=True, start="22:00", end="08:00")

    wake = WakeWatch(clock=lambda: clk.wall, mono=lambda: clk.mono)
    sup = supervisor.Supervisor(sensors=_dummy_sensors(), wake=wake, clock=lambda: clk.wall)
    sup.tz = TZ_PLUS8
    ran = []
    monkeypatch.setattr(supervisor, "run_poll", lambda mm, *a, **k: ran.append(k.get("quiet_hours")) or {"outcome": "ok"})

    # 休息时间内照常跑，但下一轮周期降频为 3 倍（2700s）
    sup.tick()
    sup.running_polls["demo"].join(timeout=5)
    assert ran == [True]
    assert sup.next_poll["demo"] == pytest.approx(clk.wall + 2700)

    # 离开休息时间（08:00）：假设上一轮刚在 07:55 跑完（排到 08:40 = +2700s），收回至 08:10（07:55 + 900s）
    sup.next_poll["demo"] = _ts(7, 55, day=21) + 2700
    clk.wall = _ts(8, 0, day=21)
    clk.mono += 34200
    sup.tick()
    assert sup.next_poll["demo"] == pytest.approx(_ts(7, 55, day=21) + 900)


def test_quiet_hours_health_avoids_false_stale_but_keeps_real_failures(memlog_env):
    settings.set_quiet_hours(enabled=True, start="22:00", end="08:00")
    s = Store()
    m = Manifest(name="demo", kind="poll", command=["true"], dir=Path("."), interval=900, stale_after=1800)
    now_t = _ts(23, 30)
    # 上次成功在 45 分钟前：超过正常 stale_after(30m)，但在休息降频阈值(2700*2=90m)内 → 不误报
    s.health_update("demo", last_ok=datetime.fromtimestamp(now_t - 45 * 60, timezone.utc).isoformat())
    sent = []
    h = Health(s, [m], notify=lambda t, msg: sent.append(msg))
    h.evaluate(now_ts=now_t, tz=TZ_PLUS8)
    assert sent == []
    h.write_status_json(paused=None, now_ts=now_t, tz=TZ_PLUS8)
    st = json.loads((paths.state_dir() / "status.json").read_text(encoding="utf-8"))
    assert st["sources"][0]["ok"] is True
    assert st["quiet_hours"] == {"enabled": True, "active": True, "start": "22:00", "end": "08:00"}
    checks = {c.name: c for c in doctor.check_sources(s, [m], wake_state={"sleeps": []}, now_ts=now_t, tz=TZ_PLUS8)}
    assert checks["来源 demo"].status == doctor.OK and "休息时间降频" in checks["来源 demo"].detail

    # 真故障：超过降频阈值(95m > 90m)且带报错 → 必须照常报警与标红
    s.health_update(
        "demo",
        last_ok=datetime.fromtimestamp(now_t - 95 * 60, timezone.utc).isoformat(),
        last_error="auth_failed",
        last_error_at=datetime.fromtimestamp(now_t - 5 * 60, timezone.utc).isoformat(),
    )
    h.evaluate(now_ts=now_t, tz=TZ_PLUS8)
    assert len(sent) == 1 and "auth_failed" in sent[0]
    h.write_status_json(paused=None, now_ts=now_t, tz=TZ_PLUS8)
    st2 = json.loads((paths.state_dir() / "status.json").read_text(encoding="utf-8"))
    assert st2["sources"][0]["ok"] is False and st2["sources"][0]["error"] == "auth_failed"
    checks2 = {c.name: c for c in doctor.check_sources(s, [m], wake_state={"sleeps": []}, now_ts=now_t, tz=TZ_PLUS8)}
    assert checks2["来源 demo"].status == doctor.FAIL and "auth_failed" in checks2["来源 demo"].detail


# ── 2. 局部轮契约、游标重放与授权范围 ────────────────────────────────────────

def test_partial_poll_does_not_advance_cursor_or_delay_full_and_enforces_whitelist(memlog_env, tmp_path):
    """局部轮不推进全局游标、不写 last_ok、仅在原白名单授权范围内入库；随后完整轮从原游标重放补全。"""
    code = r'''
import json, os, sys
if hasattr(sys.stdout, "reconfigure"):
    sys.stdout.reconfigure(encoding="utf-8", errors="replace")
mode = os.environ.get("MEMLOG_RUN_MODE", "full")
cursor = json.loads(os.environ.get("MEMLOG_CURSOR", "null")) or {"seq": 0}
targets = json.loads(os.environ.get("MEMLOG_TARGETS", "[]")) if "MEMLOG_TARGETS" in os.environ else []
# 故意在局部轮也吐出新游标和未授权会话事件，验证核心强制拦截
events = [
    {"id": "e1", "conversation": {"id": "c_allowed", "name": "允许群", "kind": "group"},
     "ts": "2026-12-20T09:59:50+00:00", "actor": {"id": "u1", "name": "DemoUserA"}, "text": "局部新消息"},
    {"id": "e_unauth", "conversation": {"id": "c_secret", "name": "未勾选群", "kind": "group"},
     "ts": "2026-12-20T09:59:55+00:00", "actor": {"id": "u2", "name": "DemoUserB"}, "text": "不应入库"},
]
if mode == "full":
    events.append(
        {"id": "e_full_only", "conversation": {"id": "c_other", "name": "另一允许群", "kind": "group"},
         "ts": "2026-12-20T09:59:58+00:00", "actor": {"id": "u3", "name": "DemoUserC"}, "text": "完整轮补全"}
    )
for ev in events:
    print(json.dumps({"type": "event", "event": ev}, ensure_ascii=False))
print(json.dumps({"type": "cursor", "value": {"seq": cursor["seq"] + 1, "mode": mode, "targets": targets}}))
'''
    m = _inline_plugin(tmp_path, "demo", code, capabilities=["partial_refresh"])
    s = Store()
    s.set_cursor("demo", {"seq": 10})
    w = Whitelist(s, required={"demo"})
    w.allowed("demo", {"id": "c_allowed", "name": "允许群", "kind": "group"})
    w.allowed("demo", {"id": "c_other", "name": "另一允许群", "kind": "group"})
    s.set_conversation("demo", "c_allowed", status="allowed", scope="all")
    s.set_conversation("demo", "c_other", status="allowed", scope="all")

    clk = FakeClock(datetime(2026, 12, 20, 10, 0, 0, tzinfo=timezone.utc).timestamp())
    res_p = run_poll(
        m, s, w,
        partial=True,
        targets=["c_allowed", "c_secret"],
        trigger="db_change",
        clock=lambda: clk.wall,
        mono=lambda: clk.mono,
    )
    assert res_p["outcome"] == "ok" and res_p["run_mode"] == "partial"
    assert s.get("demo", "e1") is not None
    assert s.get("demo", "e_unauth") is None          # 未授权会话绝不入库
    assert s.get_cursor("demo") == {"seq": 10}        # 局部轮绝不推进全局游标
    assert not any(r["last_ok"] for r in s.health() if r["plugin"] == "demo")
    # 真实入库延迟与执行耗时分开统计：事件时间 09:59:50 vs 入库 10:00:00 = 10000ms
    assert res_p["ingest_lag_ms"] == {"count": 1, "min": 10000, "p50": 10000, "max": 10000}

    # 随后完整轮从原游标 seq=10 重放：补齐 e_full_only 且 e1 幂等不重复，游标推进到 11
    res_f = run_poll(m, s, w, clock=lambda: clk.wall, mono=lambda: clk.mono)
    assert res_f["outcome"] == "ok" and res_f["run_mode"] == "full"
    assert s.get("demo", "e_full_only") is not None
    assert s.get_cursor("demo")["seq"] == 11
    assert next(r for r in s.health() if r["plugin"] == "demo")["last_ok"] is not None


# ── 3. 旧插件兼容 + 并发变化提示合并防抖 + 资源预算限流 ───────────────────────

def test_legacy_plugin_ignores_hints_gracefully_and_records_fallback(memlog_env, monkeypatch):
    clk = FakeClock(_ts(14, 0))
    legacy = Manifest(name="legacy", kind="poll", command=["true"], dir=Path("."), interval=900)
    monkeypatch.setattr(supervisor, "discover", lambda: [legacy])
    wake = WakeWatch(clock=lambda: clk.wall, mono=lambda: clk.mono)
    sup = supervisor.Supervisor(sensors=_dummy_sensors(), wake=wake, clock=lambda: clk.wall)
    sup.next_poll["legacy"] = clk.wall + 600
    ran = []
    monkeypatch.setattr(supervisor, "run_poll", lambda *a, **k: ran.append(k) or {"outcome": "ok"})

    refresh.hint("legacy", targets=["c1"], reason="fs_watch", clock=lambda: clk.wall)
    clk.advance(5)
    sup.tick()
    assert ran == []
    lines = [json.loads(x) for x in adaptive.metrics_path().read_text(encoding="utf-8").splitlines()]
    assert lines[-1]["source"] == "legacy" and lines[-1]["fallback"] == "unsupported_partial"
    assert sup.next_poll["legacy"] == _ts(14, 0) + 600


def test_concurrent_hints_coalesce_with_debounce_and_budget(memlog_env, monkeypatch):
    clk = FakeClock(_ts(14, 0))
    m = Manifest(
        name="fast",
        kind="poll",
        command=["true"],
        dir=Path("."),
        interval=900,
        capabilities=["partial_refresh"],
        adaptive={
            "debounce_seconds": 2.0,
            "max_debounce_seconds": 6.0,
            "min_partial_interval": 15.0,
            "max_partials_per_hour": 2,
        },
    )
    monkeypatch.setattr(supervisor, "discover", lambda: [m])
    wake = WakeWatch(clock=lambda: clk.wall, mono=lambda: clk.mono)
    sup = supervisor.Supervisor(sensors=_dummy_sensors(), wake=wake, clock=lambda: clk.wall)
    due = clk.wall + 800
    sup.next_poll["fast"] = due

    calls = []

    def fake_run(mm, *a, **k):
        calls.append({"partial": k.get("partial", False), "targets": k.get("targets"), "trigger": k.get("trigger")})
        return {"outcome": "ok", "stored": 1, "exec_ms": 12, "ingest_lag_ms": {"count": 1, "min": 500, "p50": 500, "max": 500}}

    monkeypatch.setattr(supervisor, "run_poll", fake_run)

    # 并发投递 5 条变化提示（含重复 target）
    threads = [
        threading.Thread(target=refresh.hint, args=("fast",),
                         kwargs={"targets": [f"c{i % 3}"], "reason": "db_wal", "clock": lambda: clk.wall})
        for i in range(5)
    ]
    for t in threads:
        t.start()
    for t in threads:
        t.join()

    # 0s 时刚吸收提示，仍在 2s 防抖期内 → 不触发
    sup.tick()
    assert calls == []

    # 推进 2.5s → 合并为 1 次局部轮，不延后完整轮
    clk.advance(2.5)
    sup.tick()
    sup.running_polls["fast"].join(timeout=5)
    assert len(calls) == 1
    assert calls[0]["partial"] is True and sorted(calls[0]["targets"]) == ["c0", "c1", "c2"]
    assert sup.next_poll["fast"] == due

    # 冷却期内（< 15s）的新提示被限流，冷却后第 2 次放行
    clk.advance(5.0)
    refresh.hint("fast", targets=["c9"], reason="db_wal", clock=lambda: clk.wall)
    clk.advance(3.0)
    sup.tick()
    assert len(calls) == 1   # 距上次仅 8s < 15s，仍在冷却期

    clk.advance(10.0)        # 距上次 18s >= 15s
    sup.tick()
    sup.running_polls["fast"].join(timeout=5)
    assert len(calls) == 2

    # 小时配额已满（max_partials_per_hour=2）→ 第 3 次被预算拦截
    clk.advance(20.0)
    refresh.hint("fast", targets=["c10"], reason="db_wal", clock=lambda: clk.wall)
    clk.advance(3.0)
    sup.tick()
    assert len(calls) == 2

    # 脱敏指标校验：有 queue_wait_ms、exec_ms、ingest_lag_ms，且不含正文或会话 id
    raw_metrics = adaptive.metrics_path().read_text(encoding="utf-8")
    assert "c0" not in raw_metrics and "c10" not in raw_metrics
    entries = [json.loads(ln) for ln in raw_metrics.splitlines()]
    assert entries[0]["run_mode"] == "partial" and entries[0]["hint_count"] == 5
    assert entries[0]["queue_wait_ms"] >= 2000 and entries[0]["exec_ms"] == 12
    assert entries[0]["ingest_lag_ms"]["p50"] == 500


# ── 4. 手动刷新优先、每源单活、暂停/停用、熔断回退、唤醒离线保护 ──────────────

def test_manual_refresh_preempts_hint_and_single_active_per_source(memlog_env, monkeypatch):
    clk = FakeClock(_ts(14, 0))
    m = Manifest(name="fast", kind="poll", command=["true"], dir=Path("."), interval=900,
                 capabilities=["partial_refresh"], adaptive={"debounce_seconds": 1.0})
    monkeypatch.setattr(supervisor, "discover", lambda: [m])
    wake = WakeWatch(clock=lambda: clk.wall, mono=lambda: clk.mono)
    sup = supervisor.Supervisor(sensors=_dummy_sensors(), wake=wake, clock=lambda: clk.wall)
    sup.next_poll["fast"] = clk.wall + 800

    seen = []
    monkeypatch.setattr(supervisor, "run_poll",
                        lambda mm, *a, **k: seen.append((k.get("urgent"), k.get("partial", False))) or {"outcome": "ok"})

    # 每源单活：已有轮次在跑时，提示不并发启动
    busy = threading.Event()
    t_busy = threading.Thread(target=busy.wait, args=(5.0,))
    t_busy.start()
    sup.running_polls["fast"] = t_busy
    refresh.hint("fast", targets=["c1"], reason="wal", clock=lambda: clk.wall)
    clk.advance(2.0)
    sup.tick()
    assert seen == []
    busy.set()
    t_busy.join(timeout=2)

    # 同时存在待处理提示与手动刷新请求 → 手动刷新优先，且完整手动刷新清掉旧提示
    rid = refresh.request("fast")
    sup.tick()
    sup.running_polls["fast"].join(timeout=5)
    assert seen == [(True, False)]
    assert refresh.wait({"fast": rid}, timeout=1)["fast"]["outcome"] == "ok"
    assert not sup.hints.has_pending("fast")


def test_pause_and_disabled_drop_hints_and_block_partial(memlog_env, monkeypatch):
    clk = FakeClock(_ts(14, 0))
    m = Manifest(name="fast", kind="poll", command=["true"], dir=Path("."), interval=900,
                 capabilities=["partial_refresh"], adaptive={"debounce_seconds": 1.0})
    monkeypatch.setattr(supervisor, "discover", lambda: [m])
    wake = WakeWatch(clock=lambda: clk.wall, mono=lambda: clk.mono)
    sup = supervisor.Supervisor(sensors=_dummy_sensors(), wake=wake, clock=lambda: clk.wall)
    sup.next_poll["fast"] = clk.wall + 800
    ran = []
    monkeypatch.setattr(supervisor, "run_poll", lambda *a, **k: ran.append(1) or {"outcome": "ok"})

    # 显式暂停覆盖休息时间与变化提示
    pause.start(minutes=30, now=datetime.fromtimestamp(clk.wall, timezone.utc))
    refresh.hint("fast", targets=["c1"], clock=lambda: clk.wall)
    clk.advance(2.0)
    sup.tick()
    assert ran == [] and refresh.pending_hints("fast") == 0 and not sup.hints.has_pending("fast")
    pause.resume()

    # 停用来源同样丢弃提示且不跑局部轮
    settings.set_source("fast", False)
    refresh.hint("fast", targets=["c2"], clock=lambda: clk.wall)
    clk.advance(2.0)
    sup.tick()
    assert ran == [] and refresh.pending_hints("fast") == 0 and not sup.hints.has_pending("fast")


def test_partial_circuit_breaker_falls_back_to_full_and_resets_on_full_ok(memlog_env, monkeypatch):
    clk = FakeClock(_ts(14, 0))
    m = Manifest(name="fast", kind="poll", command=["true"], dir=Path("."), interval=900,
                 capabilities=["partial_refresh"],
                 adaptive={"debounce_seconds": 1.0, "min_partial_interval": 1.0})
    monkeypatch.setattr(supervisor, "discover", lambda: [m])
    wake = WakeWatch(clock=lambda: clk.wall, mono=lambda: clk.mono)
    sup = supervisor.Supervisor(sensors=_dummy_sensors(), wake=wake, clock=lambda: clk.wall)
    sup.next_poll["fast"] = clk.wall + 900

    mode_outcomes = iter(["failed", "timeout", "failed", "ok", "ok"])
    ran_modes = []

    def fake_run(mm, *a, **k):
        ran_modes.append("partial" if k.get("partial") else "full")
        return {"outcome": next(mode_outcomes)}

    monkeypatch.setattr(supervisor, "run_poll", fake_run)

    # 连续 3 次局部轮失败 → 触发熔断，不污染完整轮失败计数
    for _ in range(adaptive.PARTIAL_CIRCUIT_LIMIT):
        refresh.hint("fast", targets=["c1"], clock=lambda: clk.wall)
        sup.tick()
        clk.advance(2.0)
        sup.tick()
        sup.running_polls["fast"].join(timeout=5)
    assert sup.hints.is_circuit_open("fast") is True
    assert sup.poll_failures["fast"] == 0

    # 熔断后新提示被跳过（回退到完整轮）
    refresh.hint("fast", targets=["c2"], clock=lambda: clk.wall)
    sup.tick()
    clk.advance(2.0)
    sup.tick()
    assert len(ran_modes) == adaptive.PARTIAL_CIRCUIT_LIMIT

    # 完整轮到期并成功 → 自动解除熔断，后续提示重新生效
    sup.next_poll["fast"] = clk.wall
    sup.tick()
    sup.running_polls["fast"].join(timeout=5)
    assert ran_modes[-1] == "full" and sup.hints.is_circuit_open("fast") is False

    refresh.hint("fast", targets=["c3"], clock=lambda: clk.wall)
    sup.tick()
    clk.advance(2.0)
    sup.tick()
    sup.running_polls["fast"].join(timeout=5)
    assert ran_modes[-1] == "partial"


def test_wake_offline_defers_network_partial_without_tripping_circuit(memlog_env, monkeypatch):
    clk = FakeClock(_ts(14, 0))
    net = Manifest(name="remote", kind="poll", command=["true"], dir=Path("."), interval=900,
                   network=True, capabilities=["partial_refresh"], adaptive={"debounce_seconds": 1.0})
    monkeypatch.setattr(supervisor, "discover", lambda: [net])
    wake = WakeWatch(clock=lambda: clk.wall, mono=lambda: clk.mono, probe=lambda: False)
    sup = supervisor.Supervisor(sensors=_dummy_sensors(), wake=wake, clock=lambda: clk.wall)
    sup.next_poll["remote"] = clk.wall + 900
    ran = []
    monkeypatch.setattr(supervisor, "run_poll", lambda *a, **k: ran.append(k.get("partial", False)) or {"outcome": "ok"})

    # 真实休眠唤醒且离线
    clk.sleep(300)
    clk.advance(1)
    sup.wake.check()
    sup._last_staggered_wake = sup.wake.last_wake
    sup.next_poll["remote"] = clk.wall + 900

    refresh.hint("remote", targets=["C1"], clock=lambda: clk.wall)
    sup.tick()
    clk.advance(2.0)
    sup.tick()
    assert ran == [] and sup.hints.is_circuit_open("remote") is False
    assert sup.hints.has_pending("remote") is True   # 提示保留，待网络恢复后继续

    # 网络恢复后执行局部轮
    monkeypatch.setattr(sup.wake, "online", lambda: True)
    sup.tick()
    sup.running_polls["remote"].join(timeout=5)
    assert ran == [True]


def test_supervisor_quick_partial_full_cursors_concurrent_doctor_and_clean_exit(memlog_env, monkeypatch):
    """端到端回归：验证完整轮/局部轮/快速轮游标隔离、并发 doctor 只读不锁库，以及退出释放写锁。"""
    import sqlite3
    import sys
    from memlog import doctor, paths

    home_dir, _vault_dir = memlog_env
    plugin_dir = home_dir / "fake_poll"
    plugin_dir.mkdir(parents=True, exist_ok=True)
    script = plugin_dir / "plugin.py"
    script.write_text(
        "import json, os, sys\n"
        "mode = os.environ.get('MEMLOG_RUN_MODE', 'full')\n"
        "cur = json.loads(os.environ.get('MEMLOG_CURSOR') or 'null') or {'seq': 0}\n"
        "seq = int(cur.get('seq', 0)) + 1\n"
        "ev = {'id': f'{mode}-{seq}', 'ts': '2026-12-22T08:00:00+00:00',\n"
        "      'conversation': {'id': 'c-demo', 'name': 'demo-room', 'kind': 'group'},\n"
        "      'actor': {'id': 'u-demo', 'name': 'Riley Park'}, 'text': f'msg {mode} {seq}'}\n"
        "print(json.dumps({'type': 'event', 'event': ev}))\n"
        "print(json.dumps({'type': 'cursor', 'value': {'seq': seq}}))\n",
        encoding="utf-8",
    )
    m = Manifest(
        name="demo",
        kind="poll",
        command=[sys.executable, str(script)],
        dir=plugin_dir,
        interval=900,
        timeout=30,
        capabilities=["partial_refresh"],
        adaptive={"debounce_seconds": 0.5, "min_partial_interval": 1.0, "partial_timeout": 15},
    )
    clk = FakeClock(_ts(14, 0))
    monkeypatch.setattr(supervisor, "discover", lambda: [m])
    monkeypatch.setattr(doctor, "discover", lambda: [m])
    monkeypatch.setattr(doctor, "check_core", lambda: doctor.Check(doctor.OK, "核心进程", "运行中"))
    monkeypatch.setattr(doctor, "check_agents", lambda: [])
    monkeypatch.setattr(doctor, "check_qq_tools", lambda: [])
    monkeypatch.setattr("memlog.vector.embed", lambda texts, timeout=3: [[1.0, 0.0]])

    wake = WakeWatch(clock=lambda: clk.wall, mono=lambda: clk.mono, probe=lambda: True)
    sup = supervisor.Supervisor(sensors=_dummy_sensors(), wake=wake, clock=lambda: clk.wall)
    settings.set_source("demo", True)

    # 1. 完整轮：推进全局游标 seq=1
    sup.tick()
    sup.running_polls["demo"].join(timeout=5)
    assert sup.store.get_cursor("demo") == {"seq": 1}

    # 2. 局部轮：入库但不推进全局游标
    refresh.hint("demo", targets=["c-demo"], reason="local_wal_change", clock=lambda: clk.wall)
    sup.tick()
    clk.advance(1.0)
    sup.tick()
    sup.running_polls["demo"].join(timeout=5)
    assert sup.store.get_cursor("demo") == {"seq": 1}

    # 3. 快速轮：入库但不推进全局游标
    rid = refresh.request("demo", quick=True)
    sup.tick()
    sup.running_polls["demo"].join(timeout=5)
    assert sup.store.get_cursor("demo") == {"seq": 1}
    done = refresh.wait({"demo": rid}, timeout=1.0)
    assert done["demo"] is not None and done["demo"]["outcome"] == "ok"

    # 4. 并发 doctor：即使主连接有未提交读/写，doctor 仍通过只读连接正常返回
    checks = doctor.run_checks()
    assert any(c.name == "来源 demo" and c.status == doctor.OK for c in checks)

    # 5. 退出释放写锁：close_all 后外部连接可立即 begin immediate
    sup.store.db.execute("begin immediate")
    sup.store.db.execute("update health set last_error=last_error")
    sup.store.close_all()
    ext = sqlite3.connect(paths.db_path(), timeout=0.2)
    try:
        ext.execute("begin immediate")
        ext.rollback()
    finally:
        ext.close()

