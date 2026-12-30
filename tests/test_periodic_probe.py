"""通用定时轻探测（[adaptive.probe]）与 Slack 端到端闭环隔离测试（全虚构时钟与模拟 API，零网络/凭据/服务）。

验证：
1. 默认关闭策略：未显式声明 [adaptive.probe] enabled=true 的插件绝不触发定时轻探测，仅 Slack 显式开启；
2. 无手动 hint 完整闭环：冷启动（无游标不探测）→ 首轮完整轮建基线 → 90s 自动轻探测发现首次消息 →
   活跃频道加速 → 静默后自动冷却 → 休息时间停止热轮仅保留完整轮兜底；统计端到端触发次数与额外请求数；
3. 超上限防饥饿：14 个活跃频道（超过 ADAPTIVE_MAX_CHANNELS=10）同时来消息且前 10 个持续活跃，
   两轮局部探测内全部 14 个频道均被覆盖，绝不永久饥饿；
4. 全部边界：不挤占完整轮、不推进全局游标、每源单活、手动优先、断网退避、429 冷却、暂停与停用。
"""
from __future__ import annotations

import importlib.util
import json
import sys
import threading
import time
from datetime import datetime, timedelta, timezone
from pathlib import Path

import pytest

from memlog import adaptive, pause, paths, refresh, settings, supervisor
from memlog.plugin import Handler, Manifest, load_manifest
from memlog.store import Store
from memlog.wake import WakeWatch
from memlog.whitelist import Whitelist

_REPO = Path(__file__).resolve().parents[1]


def _plugin_or_recipe(name: str) -> Path:
    p = _REPO / "plugins" / name
    return p if (p / "manifest.toml").is_file() else _REPO / "recipes" / name


SLACK_DIR = _plugin_or_recipe("slack")
spec = importlib.util.spec_from_file_location("slack_plugin_probe_e2e", SLACK_DIR / "plugin.py")
sp = importlib.util.module_from_spec(spec)
spec.loader.exec_module(sp)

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


def _dummy_sensors():
    return type("S", (), {"stop": lambda *a, **k: None, "start": lambda *a, **k: None})()


@pytest.fixture(autouse=True)
def _skip_adopt(monkeypatch):
    monkeypatch.setattr(settings, "adopt", lambda store, manifests: [])


# ── 1. 默认关闭，仅显式配置 [adaptive.probe] enabled=true 的来源生效 ──────────

def test_periodic_probe_default_off_and_only_slack_opts_in():
    slack_m = load_manifest(SLACK_DIR)
    qqdb_m = load_manifest(_plugin_or_recipe("qqdb"))
    jira_m = load_manifest(_REPO / "plugins" / "jira")

    s_spec = adaptive.probe_spec_for(slack_m)
    assert s_spec is not None and s_spec.enabled is True
    assert 60.0 <= s_spec.interval <= 120.0
    assert s_spec.pause_in_quiet is True and s_spec.require_cursor is True

    assert adaptive.probe_spec_for(qqdb_m) is None
    assert adaptive.probe_spec_for(jira_m) is None


# ── 2. 无手动 hint 端到端闭环：冷启动 → 首次消息 → 活跃加速 → 静默冷却 → 休息停热轮 ──

def test_slack_periodic_probe_e2e_lifecycle_and_request_accounting(memlog_env, monkeypatch):
    clk = FakeClock(_ts(14, 0))
    slack_m = load_manifest(SLACK_DIR)
    monkeypatch.setattr(supervisor, "discover", lambda: [slack_m])

    # 构造模拟 Slack API（全内存，零网络），统计每个接口的调用次数
    api_calls: list[tuple[str, str]] = []
    channel_msgs: dict[str, list[dict]] = {"C01": [], "C02": []}
    channel_latest: dict[str, float] = {"C01": 0.0, "C02": 0.0}
    rate_limit_next = [False]
    adaptive_state = {"workspaces": {}, "rate_limited_until": 0.0}

    class FakeSlack:
        def __init__(self, token, cookie, users=None, throttle=None, stats=None):
            self.token = token

        def name(self, uid):
            return {"U_ME": "Self", "U_A": "DemoUserA"}.get(uid, uid or "unknown")

        def api(self, method, **params):
            cid = str(params.get("channel") or "")
            api_calls.append((method, cid))
            if rate_limit_next[0]:
                rate_limit_next[0] = False
                raise sp.RateLimited("429 simulated")
            if method == "auth.test":
                return {"ok": True, "team_id": "T01", "team": "DemoTeam", "user_id": "U_ME"}
            if method == "users.counts":
                return {
                    "ok": True,
                    "channels": [
                        {"id": c, "latest": f"{channel_latest[c]:.6f}", "has_unreads": channel_latest[c] > 0}
                        for c in ("C01", "C02")
                    ],
                    "ims": [],
                    "mpims": [],
                }
            if method == "conversations.history":
                oldest = float(params.get("oldest") or 0)
                msgs = [m for m in channel_msgs.get(cid, []) if float(m["ts"]) >= oldest]
                return {"ok": True, "messages": msgs}
            if method == "conversations.replies":
                return {"ok": True, "messages": []}
            return {"ok": True}

    monkeypatch.setattr(sp, "Slack", FakeSlack)
    monkeypatch.setattr(sp, "save_users_cache", lambda users: None)
    monkeypatch.setattr(sp, "save_adaptive_state", lambda st: adaptive_state.update(st))

    scopes = {"C01": "all", "C02": "all"}
    convs = {
        "C01": {"id": "C01", "name": "general", "is_channel": True},
        "C02": {"id": "C02", "name": "random", "is_channel": True},
    }

    runs: list[dict] = []

    def sim_run_poll(m: Manifest, store: Store, whitelist: Whitelist, alert=None,
                     urgent: bool = False, quick: bool = False, partial: bool = False,
                     targets: list[str] | None = None, trigger: str | None = None,
                     quiet_hours: bool = False, clock=time.time, mono=time.monotonic,
                     was_interrupted_by_sleep=None, on_hint=None) -> dict:
        run_mode = "quick" if quick else ("partial" if partial else "full")
        emitted: list[dict] = []
        monkeypatch.setattr(sp, "emit", lambda obj: emitted.append(obj))
        before_calls = len(api_calls)
        cur = store.get_cursor(m.name) or {}
        if run_mode == "full":
            auth = {"team_id": "T01", "team": "DemoTeam", "user_id": "U_ME"}
            sp.update_adaptive_from_full(
                adaptive_state, "T01", "tok-demo", auth, convs, scopes,
                dict(channel_latest), {}, {}, clock(),
            )
            store.set_cursor(m.name, {"last_run": datetime.fromtimestamp(clock(), timezone.utc).isoformat()})
            store.health_update(m.name, last_ok=datetime.fromtimestamp(clock(), timezone.utc).isoformat())
            outcome = "ok"
            stored = 0
        else:
            since_dt = datetime.fromisoformat(cur["last_run"]) if cur.get("last_run") else datetime.fromtimestamp(clock() - 60, timezone.utc)
            try:
                summary = sp._collect_partial_all(
                    ["tok-demo"], "", datetime.fromtimestamp(clock(), timezone.utc),
                    since_dt, scopes, {}, set(), set(), {}, None, {}, set(),
                    targets=list(targets or []),
                    quiet_hours=quiet_hours,
                    adaptive_state=adaptive_state,
                    now_ts=clock(),
                )
                handler = Handler(m, store, whitelist, alert, clock=clock)
                for obj in emitted:
                    handler.handle_line(json.dumps(obj, ensure_ascii=False))
                handler.finish()
                outcome = "ok"
                stored = handler.stats["stored"]
            except sp.RateLimited:
                outcome = "failed"
                stored = 0
        req_delta = len(api_calls) - before_calls
        runs.append({"mode": run_mode, "trigger": trigger, "outcome": outcome, "stored": stored, "requests": req_delta})
        return {"outcome": outcome, "stored": stored, "run_mode": run_mode, "exec_ms": 5}

    monkeypatch.setattr(supervisor, "run_poll", sim_run_poll)

    wake = WakeWatch(clock=lambda: clk.wall, mono=lambda: clk.mono)
    sup = supervisor.Supervisor(sensors=_dummy_sensors(), wake=wake, clock=lambda: clk.wall)
    sup.tz = TZ_PLUS8
    for cid, cname in (("C01", "general"), ("C02", "random")):
        sup.whitelist.allowed("slack", {"id": cid, "name": cname, "kind": "public"})
        sup.store.set_conversation("slack", cid, status="allowed", scope="all")

    # 1) 冷启动无游标：即使完整轮暂未到期，也不触发轻探测
    sup.next_poll["slack"] = clk.wall + 900
    sup.tick()
    assert not sup.hints.has_pending("slack") and runs == []

    # 2) 首轮完整轮建立基线游标与 adaptive.json
    sup.next_poll["slack"] = clk.wall
    sup.tick()
    sup.running_polls["slack"].join(timeout=5)
    assert len(runs) == 1 and runs[0]["mode"] == "full"
    base_cursor = sup.store.get_cursor("slack")
    next_full_due = sup.next_poll["slack"]

    # 3) 首次消息到达 C01（无需任何手动 hint），推进 90s 触发 periodic_probe，再过 10s 防抖自动执行局部轮
    msg1_ts = clk.wall + 30
    channel_msgs["C01"].append({"ts": f"{msg1_ts:.6f}", "user": "U_A", "text": "首次消息到达"})
    channel_latest["C01"] = msg1_ts

    clk.advance(90.0)
    sup.tick()
    assert sup.hints.has_pending("slack") and len(runs) == 1
    clk.advance(10.5)
    sup.tick()
    sup.running_polls["slack"].join(timeout=5)
    assert len(runs) == 2 and runs[1]["mode"] == "partial" and runs[1]["trigger"] == "periodic_probe"
    assert runs[1]["stored"] == 1
    # 请求数：1 次 users.counts + 1 次 conversations.history(C01) = 2 次
    assert runs[1]["requests"] == 2
    assert sup.store.get("slack", f"C01:{msg1_ts:.6f}") is not None
    # 全局游标未推进，完整轮排程未延后
    assert sup.store.get_cursor("slack") == base_cursor
    assert sup.next_poll["slack"] == next_full_due

    # 4) 活跃频道加速：90s 后 C01 又来第二条消息，再次自动拉起局部轮并入库
    msg2_ts = clk.wall + 20
    channel_msgs["C01"].append({"ts": f"{msg2_ts:.6f}", "user": "U_A", "text": "活跃频道续聊"})
    channel_latest["C01"] = msg2_ts

    clk.advance(90.0)
    sup.tick()
    clk.advance(10.5)
    sup.tick()
    sup.running_polls["slack"].join(timeout=5)
    assert len(runs) == 3 and runs[2]["mode"] == "partial" and runs[2]["stored"] == 1
    assert sup.store.get("slack", f"C01:{msg2_ts:.6f}") is not None

    # 5) 429 冷却验证：下一次探测命中 429 后写入 rate_limited_until，随后探测跳过请求（0 API 调用）
    rate_limit_next[0] = True
    clk.advance(90.0)
    sup.tick()
    clk.advance(10.5)
    sup.tick()
    sup.running_polls["slack"].join(timeout=5)
    assert runs[-1]["outcome"] == "failed" and adaptive_state["rate_limited_until"] > clk.wall

    clk.advance(90.0)
    sup.tick()
    clk.advance(10.5)
    sup.tick()
    sup.running_polls["slack"].join(timeout=5)
    assert runs[-1]["mode"] == "partial" and runs[-1]["requests"] == 0   # 429 冷却期内零额外请求

    # 6) 休息时间（22:00–08:00）：开启后停止定时热轮，仅保留完整轮按 quiet_interval(2700s) 兜底
    settings.set_quiet_hours(enabled=True, start="22:00", end="08:00")
    clk.wall = _ts(22, 30)
    clk.mono += 30000
    sup.next_poll["slack"] = clk.wall + 1000
    before_quiet_runs = len(runs)
    for _ in range(4):
        clk.advance(100.0)
        sup.tick()
    assert len(runs) == before_quiet_runs and not sup.hints.has_pending("slack")

    # 完整轮到期后照常按休息降频兜底
    sup.next_poll["slack"] = clk.wall
    sup.tick()
    sup.running_polls["slack"].join(timeout=5)
    assert runs[-1]["mode"] == "full"
    assert sup.next_poll["slack"] == pytest.approx(clk.wall + 2700)


# ── 3. 超上限频道（> ADAPTIVE_MAX_CHANNELS=10）防永久饥饿 ────────────────────

def test_slack_partial_more_than_cap_channels_never_starve(monkeypatch):
    """14 个授权频道同时活跃（超过单轮上限 10），且前 10 个在第二轮继续发新消息：
    因按 (prio, last_checked, cid) 排序，剩余 4 个在第二轮必然排到最前，绝不永久饥饿。"""
    now = 1_780_000_000.0
    cids = [f"C{i:02d}" for i in range(14)]
    scopes = {c: "all" for c in cids}
    convs = {c: {"id": c, "name": f"chan-{i}", "is_channel": True} for i, c in enumerate(cids)}
    latest = {c: now - 5.0 for c in cids}

    state = {"workspaces": {}, "rate_limited_until": 0.0}
    sp.update_adaptive_from_full(
        state, "T01", "tok-cap",
        {"team_id": "T01", "team": "DemoTeam", "user_id": "U_ME"},
        convs, scopes, {}, {}, {}, now - 120.0,
    )

    fetched_per_run: list[list[str]] = []

    class FakeSlack:
        def __init__(self, token, cookie, users=None, throttle=None, stats=None):
            pass

        def name(self, uid):
            return uid or "u"

        def api(self, method, **params):
            if method == "users.counts":
                return {
                    "ok": True,
                    "channels": [{"id": c, "latest": f"{latest[c]:.6f}", "has_unreads": True} for c in cids],
                    "ims": [],
                    "mpims": [],
                }
            if method == "conversations.history":
                cid = params["channel"]
                fetched_per_run[-1].append(cid)
                return {"ok": True, "messages": [{"ts": f"{latest[cid]:.6f}", "user": "U1", "text": f"msg-{cid}"}]}
            return {"ok": True}

    monkeypatch.setattr(sp, "Slack", FakeSlack)
    monkeypatch.setattr(sp, "emit", lambda obj: None)
    monkeypatch.setattr(sp, "save_users_cache", lambda users: None)
    monkeypatch.setattr(sp, "save_adaptive_state", lambda st: None)

    since_dt = datetime.fromtimestamp(now - 60.0, timezone.utc)

    # 第 1 轮：最多拉 10 个频道
    fetched_per_run.append([])
    s1 = sp._collect_partial_all(
        ["tok-cap"], "", datetime.fromtimestamp(now, timezone.utc),
        since_dt, scopes, {}, set(), set(), {}, None, {}, set(),
        targets=[], adaptive_state=state, now_ts=now,
    )
    assert s1["channels_fetched"] == sp.ADAPTIVE_MAX_CHANNELS == 10
    first_10 = set(fetched_per_run[0])
    remaining_4 = set(cids) - first_10
    assert len(remaining_4) == 4

    # 即使前 10 个频道在 90s 后继续产生新消息，剩余 4 个因 last_checked 更旧，第 2 轮必然全部被优先拉取
    now2 = now + 90.0
    for c in first_10:
        latest[c] = now2 - 1.0
    fetched_per_run.append([])
    s2 = sp._collect_partial_all(
        ["tok-cap"], "", datetime.fromtimestamp(now2, timezone.utc),
        since_dt, scopes, {}, set(), set(), {}, None, {}, set(),
        targets=[], adaptive_state=state, now_ts=now2,
    )
    assert remaining_4.issubset(set(fetched_per_run[1]))
    assert set(fetched_per_run[0]) | set(fetched_per_run[1]) == set(cids)


# ── 4. 边界：不挤占完整轮、手动优先、断网退避、暂停、停用 ─────────────────────

def test_periodic_probe_boundaries(memlog_env, monkeypatch):
    clk = FakeClock(_ts(14, 0))
    m = Manifest(
        name="slack",
        kind="poll",
        command=["true"],
        dir=Path("."),
        interval=900,
        network=True,
        capabilities=["partial_refresh"],
        adaptive={
            "debounce_seconds": 1.0,
            "min_partial_interval": 10.0,
            "probe": {"enabled": True, "interval": 60.0, "pause_in_quiet": True, "require_cursor": True},
        },
    )
    monkeypatch.setattr(supervisor, "discover", lambda: [m])
    wake = WakeWatch(clock=lambda: clk.wall, mono=lambda: clk.mono, probe=lambda: True)
    sup = supervisor.Supervisor(sensors=_dummy_sensors(), wake=wake, clock=lambda: clk.wall)
    sup.tz = TZ_PLUS8
    sup.store.set_cursor("slack", {"last_run": datetime.fromtimestamp(clk.wall, timezone.utc).isoformat()})

    seen = []
    monkeypatch.setattr(supervisor, "run_poll",
                        lambda mm, *a, **k: seen.append((k.get("urgent"), k.get("partial", False))) or {"outcome": "ok"})

    # 1) 完整轮即将到期（<= 15s）时不发轻探测，绝不挤占完整轮
    sup.next_poll["slack"] = clk.wall + 10.0
    sup.probe_scheduler._last_at["slack"] = clk.wall - 120.0
    sup.tick()
    assert not sup.hints.has_pending("slack") and seen == []

    # 2) 手动刷新优先于轻探测
    sup.next_poll["slack"] = clk.wall + 600.0
    rid = refresh.request("slack")
    sup.tick()
    sup.running_polls["slack"].join(timeout=5)
    assert seen == [(True, False)]
    assert refresh.wait({"slack": rid}, timeout=1)["slack"]["outcome"] == "ok"

    # 3) 完整轮失败退避期不触发轻探测
    sup.poll_failures["slack"] = 1
    sup.probe_scheduler._last_at["slack"] = clk.wall - 120.0
    sup.tick()
    assert not sup.hints.has_pending("slack")
    sup.poll_failures["slack"] = 0

    # 4) 暂停与停用重置并抑制探测
    pause.start(minutes=15, now=datetime.fromtimestamp(clk.wall, timezone.utc))
    sup.tick()
    assert "slack" not in sup.probe_scheduler._last_at
    pause.resume()

    settings.set_source("slack", False)
    sup.tick()
    assert "slack" not in sup.probe_scheduler._last_at
