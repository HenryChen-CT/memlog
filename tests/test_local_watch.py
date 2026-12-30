"""Supervisor 托管的轻量本地变化提示与 QQ 真实调度链集成测试（全虚构数据，不触碰真实库/凭据/服务）。

验证：
1. 真实调度链：Supervisor.tick() 检测虚构 nt_msg.db-wal 变化 → 无需手动 refresh.hint() →
   防抖后拉起 qqdb 局部轮（仅正文与 [图片] 占位入库，不推进全局游标）→
   图片晚到后完整轮兜底 OCR 幂等更新同一条事件（不重复、不丢消息）；
2. 无变化、密集噪声（-shm、重复抖动）不反复拉起插件；
3. 重启恢复：新 Supervisor 实例启动后，依据游标 sig 基线自动发现重启期间发生的变化；
4. 边界区分：首次无游标、休眠唤醒窗口、显式暂停、来源停用、白名单为空、权限不可用（PermissionError）指数退避；
5. 隐私与撤销授权：pending_ocr.json 与 watch_state.json 不持久化会话名或正文；撤销白名单授权后待补写 OCR 被清理且不再回写。
"""
from __future__ import annotations

import json
import os
import sqlite3
import sys
import time
from datetime import datetime, timedelta, timezone
from pathlib import Path

import pytest

from memlog import adaptive, local_watch, pause, paths, settings, supervisor
from memlog.plugin import Handler, Manifest, load_manifest, run_poll
from memlog.store import Store
from memlog.wake import WakeWatch
from memlog.whitelist import Whitelist

_REPO = Path(__file__).resolve().parents[1]
QQDB_DIR = _REPO / "plugins" / "qqdb"
if not (QQDB_DIR / "plugin.py").is_file():
    QQDB_DIR = _REPO / "recipes" / "qqdb"
if str(QQDB_DIR) not in sys.path:
    sys.path.insert(0, str(QQDB_DIR))

import adaptive_local  # noqa: E402
import db as qqdb_db   # noqa: E402
import ocr as qqdb_ocr # noqa: E402
from test_adaptive_local import (  # noqa: E402
    MD5_A,
    ME,
    _append_group_msg,
    _create_fake_account,
    _drop_image,
    _make_fake_ocr_helper,
    body,
    content,
)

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


def _dummy_sensors():
    return type("S", (), {"stop": lambda *a, **k: None, "start": lambda *a, **k: None})()


@pytest.fixture(autouse=True)
def _skip_adopt(monkeypatch):
    monkeypatch.setattr(settings, "adopt", lambda store, manifests: [])


def _make_qqdb_manifest() -> Manifest:
    m = load_manifest(QQDB_DIR)
    # 验证 manifest 声明了 [adaptive.watch]
    spec = local_watch.watch_spec_for(m)
    assert spec is not None
    assert spec.cursor_root == "account"
    assert spec.files == ("nt_db/nt_msg.db", "nt_db/nt_msg.db-wal")
    return m


def _make_inprocess_qqdb_runner(monkeypatch, account: Path, helper: Path):
    """用虚构 SQLite + 假 OCR 在同进程执行真实 plugins/qqdb/plugin.py::main()，
    保持与 core.run_poll 完全一致的环境变量、Handler 白名单、游标保护与指标输出，不触碰真实 QQ 库或钥匙串。"""
    import importlib.util
    import io

    spec = importlib.util.spec_from_file_location("qqdb_plugin_e2e", QQDB_DIR / "plugin.py")
    qp = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(qp)

    monkeypatch.setattr(qqdb_db, "account_dir", lambda: account)
    monkeypatch.setattr(qqdb_db, "key", lambda: "fake-key")
    monkeypatch.setattr(qqdb_db, "open_encrypted", lambda path, k: sqlite3.connect(path))
    monkeypatch.setattr(qqdb_ocr, "HELPER", helper)

    runs: list[dict] = []

    def fake_run_poll(m: Manifest, store: Store, whitelist: Whitelist, alert=None,
                      urgent: bool = False, quick: bool = False, partial: bool = False,
                      targets: list[str] | None = None, trigger: str | None = None,
                      quiet_hours: bool = False, clock=time.time, mono=time.monotonic,
                      was_interrupted_by_sleep=None, on_hint=None) -> dict:
        run_mode = "quick" if quick else ("partial" if partial else "full")
        cursor = store.get_cursor(m.name)
        env_backup = dict(os.environ)
        buf = io.StringIO()
        started = mono()
        try:
            os.environ["MEMLOG_STATE_DIR"] = str(paths.state_dir())
            os.environ["MEMLOG_ALLOW_FILE"] = str(paths.allow_file(m.name))
            os.environ["MEMLOG_SCOPE_FILE"] = str(paths.scope_file(m.name))
            os.environ["MEMLOG_CURSOR"] = json.dumps(cursor)
            os.environ["MEMLOG_RUN_MODE"] = run_mode
            os.environ["MEMLOG_QUIET_HOURS"] = "1" if quiet_hours else "0"
            if partial:
                os.environ["MEMLOG_TARGETS"] = json.dumps(list(targets or []))
            else:
                os.environ.pop("MEMLOG_TARGETS", None)
            os.environ.pop("MEMLOG_QUICK", None)
            old_stdout = sys.stdout
            sys.stdout = buf
            try:
                rc = qp.main()
            finally:
                sys.stdout = old_stdout
        finally:
            os.environ.clear()
            os.environ.update(env_backup)

        handler = Handler(m, store, whitelist, alert, clock=clock)
        for line in buf.getvalue().splitlines():
            if line.strip():
                handler.handle_line(line)
        handler.finish()
        allow_cursor = not partial and not quick
        if rc == 0:
            if allow_cursor and handler.cursor is not None:
                store.set_cursor(m.name, handler.cursor)
            if run_mode == "full":
                store.health_update(m.name, last_ok=datetime.fromtimestamp(clock(), timezone.utc).isoformat())
            outcome = "ok"
        else:
            outcome = "failed"
        exec_ms = max(0, int(round((mono() - started) * 1000)))
        runs.append({"mode": run_mode, "trigger": trigger, "outcome": outcome, "stored": handler.stats["stored"]})
        return {
            **handler.stats,
            "outcome": outcome,
            "run_mode": run_mode,
            "exec_ms": exec_ms,
            "ingest_lag_ms": adaptive.summarize_ingest_lags(handler.ingest_lags_ms),
        }

    return runs, fake_run_poll


# ── 1. 端到端真实调度链：文件变化 → 无需手动 hint → 正文入库 → 延后 OCR 幂等更新 ──

@pytest.mark.skipif(sys.platform != "darwin", reason="qqdb and Vision OCR helper are macOS-only")
def test_supervisor_local_watch_e2e_qqdb_text_then_deferred_ocr_and_restart(memlog_env, tmp_path, monkeypatch):
    now_i = int(time.time())
    clk = FakeClock(float(now_i))
    account, raw_msg = _create_fake_account(tmp_path, now=now_i)
    helper = _make_fake_ocr_helper(tmp_path, delay_s=0.01)

    m = _make_qqdb_manifest()
    monkeypatch.setattr(supervisor, "discover", lambda: [m])
    runs, fake_run_poll = _make_inprocess_qqdb_runner(monkeypatch, account, helper)
    monkeypatch.setattr(supervisor, "run_poll", fake_run_poll)

    wake = WakeWatch(clock=lambda: clk.wall, mono=lambda: clk.mono)
    sup = supervisor.Supervisor(sensors=_dummy_sensors(), wake=wake, clock=lambda: clk.wall)
    sup.tz = TZ_PLUS8

    # 预先放行「项目群」，写入 allow 文件（模拟白名单勾选）
    sup.whitelist.allowed("qqdb", {"id": "项目群", "name": "项目群", "kind": "group"})
    sup.store.set_conversation("qqdb", "项目群", status="allowed", scope="all")
    sup.whitelist.sync()

    # 1) 首次完整轮建立游标基线（此前无游标，local_watch 不误发提示）
    sup.tick()
    sup.running_polls["qqdb"].join(timeout=10)
    assert len(runs) == 1 and runs[0]["mode"] == "full"
    base_cursor = sup.store.get_cursor("qqdb")
    assert base_cursor and base_cursor["account"] == str(account)

    # 2) 无变化 + 密集 -shm 噪声：多次 tick 不再拉起插件
    shm = account / "nt_db" / "nt_msg.db-shm"
    for i in range(6):
        shm.write_bytes(b"shm-noise-" + str(i).encode())
        clk.advance(2.5)
        sup.tick()
    assert len(runs) == 1

    # 3) 真实写入一条带图片的新消息 + 写 nt_msg.db-wal → 无需手动 refresh.hint()
    msg_blob = body(content(ctype=1, text="先看正文"), content(ctype=2, img_w=800, img_h=600, md5=MD5_A))
    _append_group_msg(raw_msg, account, msg_id=501, ts=base_cursor["ts"] + 2,
                      group_code="10001", sender="u_alice", blob=msg_blob, seq=1)
    # 模拟未授权群同步写入，绝不能入库
    _append_group_msg(raw_msg, account, msg_id=502, ts=base_cursor["ts"] + 3,
                      group_code="10002", sender="u_bob",
                      blob=body(content(ctype=1, text="未授权消息")), seq=1)

    # 第一次 tick 探测到 WAL 变化并入防抖队列；推进 2.5s 过防抖窗后自动拉起局部轮
    clk.advance(2.5)
    sup.tick()
    assert len(runs) == 1 and sup.hints.has_pending("qqdb")
    clk.advance(2.5)
    sup.tick()
    sup.running_polls["qqdb"].join(timeout=10)
    assert len(runs) == 2 and runs[1]["mode"] == "partial"
    assert runs[1]["trigger"] in ("local_wal_change", "local_db_change")

    ev501 = sup.store.get("qqdb", "g-501")
    assert ev501 is not None and ev501["text"] == "先看正文\n[图片]"
    assert sup.store.get("qqdb", "g-502") is None
    assert sup.store.get_cursor("qqdb") == base_cursor     # 局部轮不推进全局游标

    # 验证持久化状态文件（pending_ocr.json / watch_state.json）不含明文会话名或消息正文
    pending_raw = (paths.state_dir() / "qqdb" / "pending_ocr.json").read_text(encoding="utf-8")
    watch_raw = (paths.state_dir() / "qqdb" / "watch_state.json").read_text(encoding="utf-8")
    for secret in ("项目群", "未授权群", "先看正文", "未授权消息"):
        assert secret not in pending_raw
        assert secret not in watch_raw

    # 4) 图片晚到 + 完整轮到期 → 自动 OCR 幂等更新同一条 g-501，不产生重复记录
    _drop_image(account, MD5_A, b"Deferred OCR Result")
    clk.advance(m.interval + 5)
    sup.tick()
    sup.running_polls["qqdb"].join(timeout=10)
    assert len(runs) == 3 and runs[2]["mode"] == "full"
    ev501_after = sup.store.get("qqdb", "g-501")
    assert "[图片 OCR] Deferred OCR Result" in ev501_after["text"]
    cnt = sup.store.db.execute("SELECT COUNT(*) FROM events WHERE source='qqdb' AND id='g-501'").fetchone()[0]
    assert cnt == 1
    assert adaptive_local.PendingOcrQueue(paths.state_dir() / "qqdb").items == {}

    # 5) 模拟核心进程重启：在停机期间写入新消息，新 Supervisor 启动后即使完整轮未到期也能发现变化
    cur_after = sup.store.get_cursor("qqdb")
    _append_group_msg(raw_msg, account, msg_id=503, ts=cur_after["ts"] + 2,
                      group_code="10001", sender="u_alice",
                      blob=body(content(ctype=1, text="重启期间到达")), seq=2)
    sup2 = supervisor.Supervisor(sensors=_dummy_sensors(), wake=wake, clock=lambda: clk.wall)
    sup2.tz = TZ_PLUS8
    sup2.next_poll["qqdb"] = clk.wall + 800     # 完整轮尚未到期
    clk.advance(2.5)
    sup2.tick()                                 # 对比游标 sig 基线，立即发现停机期间的变化
    assert sup2.hints.has_pending("qqdb")
    clk.advance(2.5)
    sup2.tick()
    sup2.running_polls["qqdb"].join(timeout=10)
    assert runs[-1]["mode"] == "partial"
    assert sup2.store.get("qqdb", "g-503") is not None


# ── 2. 边界状态：首次、休眠、暂停、停用、白名单为空、权限不可用退避 ────────────

def test_local_watch_boundaries_and_permission_backoff(memlog_env, tmp_path, monkeypatch):
    clk = FakeClock(1_780_000_000.0)
    root = tmp_path / "acct"
    (root / "nt_db").mkdir(parents=True)
    db_file = root / "nt_db" / "nt_msg.db"
    wal_file = root / "nt_db" / "nt_msg.db-wal"
    db_file.write_bytes(b"a" * 2048)
    wal_file.write_bytes(b"w" * 512)

    m = Manifest(
        name="demo_local",
        kind="poll",
        command=["true"],
        dir=tmp_path,
        interval=900,
        capabilities=["partial_refresh"],
        adaptive={
            "debounce_seconds": 1.0,
            "watch": {
                "cursor_root": "account",
                "files": ["nt_db/nt_msg.db", "nt_db/nt_msg.db-wal"],
                "poll_interval": 2.0,
                "noise_cooldown": 3.0,
                "require_allow": True,
            },
        },
    )
    store = Store()
    mgr = local_watch.LocalWatchManager(store)

    # 首次无游标 → no_cursor
    assert mgr.poll(m, clk.wall)[1] == "no_cursor"

    # 有游标但 allow 为空 → no_allow
    store.set_cursor("demo_local", {"account": str(root)})
    clk.advance(3.0)
    assert mgr.poll(m, clk.wall)[1] == "no_allow"

    # 写入 allow 后首次建立基线 → baseline（不误发提示）
    paths.allow_file("demo_local").parent.mkdir(parents=True, exist_ok=True)
    paths.allow_file("demo_local").write_text(json.dumps(["群A"]), encoding="utf-8")
    clk.advance(3.0)
    assert mgr.poll(m, clk.wall)[1] == "baseline"

    # 仅主库 mtime 轻触但大小和 WAL 未变，且在 noise_cooldown 内 → cooldown 抑制
    st = db_file.stat()
    os.utime(db_file, ns=(st.st_atime_ns, st.st_mtime_ns + 5_000_000))
    mgr.state_for("demo_local").last_emit_at = clk.wall
    clk.advance(2.1)
    assert mgr.poll(m, clk.wall)[1] == "cooldown"

    # WAL 真实写入 → changed
    wal_file.write_bytes(b"w" * 1024)
    clk.advance(2.1)
    hint, status = mgr.poll(m, clk.wall)
    assert status == "changed" and hint is not None and hint["reason"] == "local_wal_change"
    assert str(root) not in json.dumps(hint)

    # 权限不可用（PermissionError）→ 指数退避
    real_stat = os.stat
    monkeypatch.setattr(local_watch.os, "stat", lambda p: (_ for _ in ()).throw(PermissionError("denied")))
    clk.advance(2.5)
    assert mgr.poll(m, clk.wall)[1] == "permission_denied"
    clk.advance(5.0)
    assert mgr.poll(m, clk.wall)[1] == "backoff"        # 15s 退避期内不再反复 stat
    monkeypatch.setattr(local_watch.os, "stat", real_stat)
    clk.advance(12.0)
    assert mgr.poll(m, clk.wall)[1] == "unchanged"      # 权限恢复后自动清零退避

    # Supervisor 层面：休眠唤醒窗口、显式暂停、停用来源都不触发 local_watch 局部轮
    monkeypatch.setattr(supervisor, "discover", lambda: [m])
    wake = WakeWatch(clock=lambda: clk.wall, mono=lambda: clk.mono)
    sup = supervisor.Supervisor(sensors=_dummy_sensors(), wake=wake, clock=lambda: clk.wall)
    sup.next_poll["demo_local"] = clk.wall + 900
    ran = []
    monkeypatch.setattr(supervisor, "run_poll", lambda *a, **k: ran.append(1) or {"outcome": "ok"})

    # 休眠刚醒窗口内不额外叠加局部轮
    clk.sleep(300)
    clk.advance(1)
    sup.wake.check()
    sup._last_staggered_wake = sup.wake.last_wake
    sup.next_poll["demo_local"] = clk.wall + 900
    wal_file.write_bytes(b"w" * 2048)
    sup.tick()
    assert not sup.hints.has_pending("demo_local") and ran == []

    # 暂停态清空并抑制
    pause.start(minutes=15, now=datetime.fromtimestamp(clk.wall, timezone.utc))
    sup.tick()
    assert sup.local_watch.state_for("demo_local") is None
    pause.resume()

    # 停用来源清空并抑制
    settings.set_source("demo_local", False)
    sup.tick()
    assert sup.local_watch.state_for("demo_local") is None


# ── 3. 撤销白名单授权后，待补写 OCR 队列立即清理且不再回写 ─────────────────────

def test_pending_ocr_respects_revoked_authorization_and_hides_conv_names(memlog_env, tmp_path, monkeypatch):
    now_i = int(time.time())
    account, raw_msg = _create_fake_account(tmp_path, now=now_i)
    helper = _make_fake_ocr_helper(tmp_path, delay_s=0.01)

    m = _make_qqdb_manifest()
    runs, fake_run_poll = _make_inprocess_qqdb_runner(monkeypatch, account, helper)
    store = Store()
    wl = Whitelist(store)
    wl.allowed("qqdb", {"id": "项目群", "name": "项目群", "kind": "group"})
    store.set_conversation("qqdb", "项目群", status="allowed", scope="all")
    wl.sync()

    # 先完整轮建游标
    fake_run_poll(m, store, wl)
    base_cursor = store.get_cursor("qqdb")

    # 写入图片消息并走局部轮入队待补写 OCR
    _append_group_msg(raw_msg, account, msg_id=601, ts=base_cursor["ts"] + 2,
                      group_code="10001", sender="u_alice",
                      blob=body(content(ctype=1, text="机密截图"), content(ctype=2, img_w=800, img_h=600, md5=MD5_A)), seq=1)
    fake_run_poll(m, store, wl, partial=True)
    q_file = paths.state_dir() / "qqdb" / "pending_ocr.json"
    assert q_file.is_file()
    raw_q = q_file.read_text(encoding="utf-8")
    assert "项目群" not in raw_q and "机密截图" not in raw_q
    assert "g-601" in adaptive_local.PendingOcrQueue(paths.state_dir() / "qqdb").items

    # 随后用户撤销「项目群」白名单授权，即使图片此时落盘，下一轮完整轮也绝不再回写 OCR 且清理队列
    wl.set("qqdb", "项目群", "off")
    _drop_image(account, MD5_A, b"Should Not Backfill After Revoke")
    fake_run_poll(m, store, wl)
    assert adaptive_local.PendingOcrQueue(paths.state_dir() / "qqdb").items == {}
    ev601 = store.get("qqdb", "g-601")
    assert "Should Not Backfill After Revoke" not in ev601["text"]
