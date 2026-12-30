"""QQ 本地采集自适应阶段隔离测试（全虚构数据，不触碰真实库、密钥或系统权限）。

覆盖：
1. manifest 能力与 [adaptive] 策略解析；
2. 轻量变化判断与去噪：暂停态、噪声文件(-shm)、空变化、主库 mtime 轻触冷却、失败指数退避与恢复；
3. 空轮零解密跳过、局部快速正文入库（不推进全局游标、遵守白名单与 targets 交集、同签名去重）；
4. 图片晚到场景：局部轮快速落占位 → 图片尚未落盘时完整轮保留重试并退避 → 图片晚到后幂等补写 OCR 且不产生重复事件；
5. 完整轮兜底与恢复：局部轮连续失败触发退避/熔断后完整轮重置并补全未覆盖会话；
6. 隔离合成基准：实测空轮 / 局部快速轮 / 完整含 OCR 轮耗时对比。
"""
from __future__ import annotations

import sys
import pytest

pytestmark = pytest.mark.skipif(sys.platform != "darwin", reason="macOS-only plugin")

import importlib.util
import json
import os
import sqlite3
import sys
import time
from datetime import datetime, timedelta, timezone
from pathlib import Path

import pytest

HERE = Path(__file__).parent
if str(HERE) not in sys.path:
    sys.path.insert(0, str(HERE))

import adaptive_local  # noqa: E402
import db              # noqa: E402
import ocr             # noqa: E402
from test_render import body, content  # noqa: E402

spec = importlib.util.spec_from_file_location("qqdb_plugin_adaptive", HERE / "plugin.py")
qp = importlib.util.module_from_spec(spec)
spec.loader.exec_module(qp)

from memlog import adaptive, paths, plugin as core_plugin, whitelist as core_whitelist  # noqa: E402
from memlog.store import Store  # noqa: E402

MD5_A = "aaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaa"
MD5_B = "bbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbb"
ME = "u_self"


def _create_fake_account(root: Path, *, now: int) -> tuple[Path, Path]:
    """创建隔离的虚构 QQ 账号目录：剥头后的标准 SQLite（测试里用 monkeypatch 绕过 SQLCipher）。"""
    account = root / "nt_qq_fake"
    nt_db = account / "nt_db"
    nt_db.mkdir(parents=True)

    # 主消息库（标准 SQLite + 1024 字节自定义头）
    raw_msg = root / "raw_msg.sqlite"
    conn = sqlite3.connect(raw_msg)
    conn.execute(
        'CREATE TABLE group_msg_table('
        '"40001" INTEGER, "40050" INTEGER, "40020" TEXT, "40090" TEXT, "40093" TEXT, '
        '"40011" INTEGER, "40012" INTEGER, "40800" BLOB, "40021" TEXT, "40027" INTEGER, '
        '"40003" INTEGER, "40013" INTEGER)'
    )
    conn.execute(
        'CREATE TABLE c2c_msg_table('
        '"40001" INTEGER, "40050" INTEGER, "40020" TEXT, '
        '"40011" INTEGER, "40012" INTEGER, "40800" BLOB, "40021" TEXT, "40027" INTEGER, '
        '"40003" INTEGER)'
    )
    conn.execute('CREATE TABLE msg_unread_info_table("48901" TEXT, "48902" BLOB)')
    conn.commit()
    conn.close()

    # 群信息库与好友信息库
    raw_group = root / "raw_group.sqlite"
    gconn = sqlite3.connect(raw_group)
    gconn.execute('CREATE TABLE group_list("60001" INTEGER, "60007" TEXT, "60026" TEXT, "60252" INTEGER)')
    gconn.execute("INSERT INTO group_list VALUES (10001, '项目群', '', 1)")
    gconn.execute("INSERT INTO group_list VALUES (10002, '未授权群', '', 1)")
    gconn.execute("INSERT INTO group_list VALUES (10003, '研发群', '', 1)")
    gconn.commit()
    gconn.close()

    raw_profile = root / "raw_profile.sqlite"
    pconn = sqlite3.connect(raw_profile)
    pconn.execute('CREATE TABLE profile_info_v6("1000" TEXT, "20002" TEXT, "20009" TEXT)')
    pconn.execute("INSERT INTO profile_info_v6 VALUES ('u_alice', 'DemoNickA', 'DemoUserA')")
    pconn.execute("INSERT INTO profile_info_v6 VALUES ('u_bob', 'DemoNickB', 'DemoUserB')")
    pconn.commit()
    pconn.close()

    _write_with_header(raw_msg, nt_db / "nt_msg.db")
    _write_with_header(raw_group, nt_db / "group_info.db")
    _write_with_header(raw_profile, nt_db / "profile_info.db")
    (nt_db / "nt_msg.db-wal").write_bytes(b"wal-init")
    return account, raw_msg


def _write_with_header(src: Path, dst: Path) -> None:
    dst.write_bytes(b"H" * db.HEADER_SIZE + src.read_bytes())


def _append_group_msg(raw_msg: Path, account: Path, *, msg_id: int, ts: int, group_code: str,
                      sender: str, blob: bytes, seq: int = 1) -> None:
    conn = sqlite3.connect(raw_msg)
    conn.execute(
        "INSERT INTO group_msg_table VALUES (?,?,?,?,?,?,?,?,?,?,?,?)",
        (msg_id, ts, sender, "Member", "Member", 2, 0, blob, group_code, int(group_code), seq, 0),
    )
    conn.commit()
    conn.close()
    _write_with_header(raw_msg, account / "nt_db" / "nt_msg.db")
    wal = account / "nt_db" / "nt_msg.db-wal"
    wal.write_bytes(wal.read_bytes() + f"-{msg_id}".encode())
    st = (account / "nt_db" / "nt_msg.db").stat()
    os.utime(account / "nt_db" / "nt_msg.db", ns=(st.st_atime_ns, st.st_mtime_ns + 1_000_000_000))


def _make_fake_ocr_helper(tmp_path: Path, delay_s: float = 0.0) -> Path:
    helper = tmp_path / "fake_ocr_helper.py"
    helper.write_text(
        f"#!{sys.executable}\n"
        "import json, struct, sys, time\n"
        "while True:\n"
        "    head = sys.stdin.buffer.read(4)\n"
        "    if len(head) < 4:\n"
        "        break\n"
        "    data = sys.stdin.buffer.read(struct.unpack('>I', head)[0])\n"
        f"    if {delay_s} > 0:\n"
        f"        time.sleep({delay_s})\n"
        "    sys.stdout.write(json.dumps({'lines': [data.decode('utf-8', 'ignore')], 'ms': 1}) + '\\n')\n"
        "    sys.stdout.flush()\n",
        encoding="utf-8",
    )
    helper.chmod(0o755)
    return helper


def _drop_image(account: Path, md5: str, payload: bytes, month: str = "2026-12") -> Path:
    ori = account / "nt_data" / "Pic" / month / "Ori"
    ori.mkdir(parents=True, exist_ok=True)
    p = ori / f"{md5}.png"
    p.write_bytes(payload)
    return p


def _run_plugin_main(monkeypatch, *, state_dir: Path, allow_file: Path, cursor: dict,
                     run_mode: str = "full", targets: list[str] | None = None,
                     quick: bool = False) -> tuple[int, list[dict]]:
    lines: list[dict] = []
    monkeypatch.setenv("MEMLOG_STATE_DIR", str(state_dir))
    monkeypatch.setenv("MEMLOG_ALLOW_FILE", str(allow_file))
    monkeypatch.setenv("MEMLOG_CURSOR", json.dumps(cursor))
    monkeypatch.setenv("MEMLOG_RUN_MODE", run_mode)
    if targets is not None:
        monkeypatch.setenv("MEMLOG_TARGETS", json.dumps(targets))
    else:
        monkeypatch.delenv("MEMLOG_TARGETS", raising=False)
    if quick:
        monkeypatch.setenv("MEMLOG_QUICK", "1")
    else:
        monkeypatch.delenv("MEMLOG_QUICK", raising=False)
    monkeypatch.setattr(qp, "emit", lambda obj: lines.append(obj))
    rc = qp.main()
    return rc, lines


# ── 1. Manifest 能力声明 ─────────────────────────────────────────────────────

def test_manifest_declares_partial_refresh_and_adaptive_policy():
    m = core_plugin.load_manifest(HERE)
    assert m.name == "qqdb"
    assert adaptive.supports_partial(m) is True
    pol = adaptive.policy_for(m)
    assert pol.debounce_seconds == 2.0
    assert pol.max_debounce_seconds == 10.0
    assert pol.min_partial_interval == 10.0
    assert pol.max_partials_per_hour == 120
    assert pol.partial_timeout == 45


# ── 2. 轻量变化判断、去噪、暂停与退避 ────────────────────────────────────────

def test_change_filter_denoise_pause_and_backoff(tmp_path):
    account = tmp_path / "acct"
    nt_db = account / "nt_db"
    nt_db.mkdir(parents=True)
    db_file = nt_db / "nt_msg.db"
    wal_file = nt_db / "nt_msg.db-wal"
    db_file.write_bytes(b"A" * 2048)
    wal_file.write_bytes(b"W" * 100)

    state = tmp_path / "state"
    work = state / "qqdb"
    cf = adaptive_local.ChangeFilter(work, noise_cooldown=5.0, backoff_base=10.0, backoff_max=60.0)
    t0 = 1_700_000_000.0

    # 仅 -shm 变动被视为噪声路径
    ok, reason, _ = cf.evaluate(account, state, now_ts=t0, changed_paths=[str(nt_db / "nt_msg.db-shm")])
    assert (ok, reason) == (False, "noise_path")

    # 首次真实 WAL 变化通过
    ok, reason, sig1 = cf.evaluate(account, state, now_ts=t0, changed_paths=[str(wal_file)])
    assert ok is True and reason == "wal_change"

    # 签名没变：直接抑制
    ok, reason, _ = cf.evaluate(account, state, now_ts=t0 + 1.0)
    assert (ok, reason) == (False, "unchanged")

    # 仅主库 mtime 轻触但大小和 WAL 都没变，在冷却窗内抑制
    st = db_file.stat()
    os.utime(db_file, ns=(st.st_atime_ns, st.st_mtime_ns + 1_000_000))
    ok, reason, _ = cf.evaluate(account, state, now_ts=t0 + 2.0)
    assert (ok, reason) == (False, "cooldown")

    # WAL 真实增长：立即通过
    wal_file.write_bytes(b"W" * 200)
    ok, reason, sig2 = cf.evaluate(account, state, now_ts=t0 + 3.0)
    assert ok is True and reason == "wal_change" and sig2 != sig1

    # 暂停态：抑制
    state.mkdir(parents=True, exist_ok=True)
    until = datetime.fromtimestamp(t0 + 600, tz=timezone.utc).isoformat()
    (state / "pause.json").write_text(json.dumps({"since": until, "until": until}), encoding="utf-8")
    wal_file.write_bytes(b"W" * 300)
    ok, reason, _ = cf.evaluate(account, state, now_ts=t0 + 10.0)
    assert (ok, reason) == (False, "paused")
    (state / "pause.json").unlink()

    # 连续失败指数退避：10s -> 20s，退避期内抑制，恢复成功后清零
    d1 = cf.record_failure(t0 + 20.0)
    assert d1 == 10.0
    ok, reason, _ = cf.evaluate(account, state, now_ts=t0 + 25.0)
    assert (ok, reason) == (False, "backoff")
    d2 = cf.record_failure(t0 + 31.0)
    assert d2 == 20.0
    ok, reason, _ = cf.evaluate(account, state, now_ts=t0 + 45.0)
    assert (ok, reason) == (False, "backoff")
    cf.record_success(sig2, t0 + 52.0)
    wal_file.write_bytes(b"W" * 400)
    ok, reason, _ = cf.evaluate(account, state, now_ts=t0 + 53.0)
    assert ok is True and reason == "wal_change"


# ── 3. 空轮 / 快速局部轮 / 图片晚到 / 完整轮兜底与去重 ───────────────────────

def test_end_to_end_empty_partial_late_image_recovery_and_dedup(tmp_path, monkeypatch):
    monkeypatch.setenv("MEMLOG_HOME", str(tmp_path / "memlog_home"))
    now = int(time.time())
    account, raw_msg = _create_fake_account(tmp_path, now=now)
    helper = _make_fake_ocr_helper(tmp_path, delay_s=0.05)

    # 隔离掉真实钥匙串与 SQLCipher，只用标准 SQLite 打开剥头后的虚构库
    open_calls = []
    monkeypatch.setattr(db, "account_dir", lambda: account)
    monkeypatch.setattr(db, "key", lambda: "fake-key")
    monkeypatch.setattr(db, "open_encrypted", lambda path, k: open_calls.append(Path(path).name) or sqlite3.connect(path))
    monkeypatch.setattr(ocr, "HELPER", helper)

    state = paths.state_dir()
    allow_file = paths.allow_file("qqdb")
    allow_file.parent.mkdir(parents=True, exist_ok=True)
    allow_file.write_text(json.dumps(["项目群", "研发群"], ensure_ascii=False), encoding="utf-8")

    store = Store()
    wl = core_whitelist.Whitelist(store, required={"qqdb"})
    for cid in ("项目群", "研发群"):
        store.touch_conversation("qqdb", {"id": cid, "name": cid, "kind": "group"}, "allowed")
        store.set_conversation("qqdb", cid, status="allowed", scope="all")
    manifest = core_plugin.load_manifest(HERE)

    def feed_to_store(lines: list[dict], *, allow_cursor: bool) -> dict:
        h = core_plugin.Handler(manifest, store, wl)
        for obj in lines:
            h.handle_line(json.dumps(obj, ensure_ascii=False))
        h.finish()
        if allow_cursor and h.cursor is not None:
            store.set_cursor("qqdb", h.cursor)
        return h.stats

    # 1) 初始完整轮建立基线游标
    _append_group_msg(raw_msg, account, msg_id=100, ts=now - 10, group_code="10001",
                      sender="u_alice", blob=body(content(ctype=1, text="基线消息")), seq=1)
    rc, lines = _run_plugin_main(monkeypatch, state_dir=state, allow_file=allow_file, cursor={}, run_mode="full")
    assert rc == 0
    stats = feed_to_store(lines, allow_cursor=True)
    assert stats["stored"] == 1
    base_cursor = store.get_cursor("qqdb")
    assert base_cursor and base_cursor["ts"] >= now - 10

    # 2) 空轮：源库未变 → 零解密跳过
    open_calls.clear()
    rc, lines = _run_plugin_main(monkeypatch, state_dir=state, allow_file=allow_file,
                                 cursor=base_cursor, run_mode="full")
    assert rc == 0 and open_calls == []
    assert [x["type"] for x in lines] == ["heartbeat"]

    # 3) 局部轮（partial）：新增三条消息——项目群图片消息（图未落盘）、研发群文字消息、未授权群消息
    #    targets=["项目群"] 时只采白名单内且命中目标的「项目群」，不推进全局游标
    img_blob = body(content(ctype=1, text="看截图"), content(ctype=2, img_w=800, img_h=600, md5=MD5_A))
    _append_group_msg(raw_msg, account, msg_id=101, ts=base_cursor["ts"] + 2, group_code="10001",
                      sender="u_alice", blob=img_blob, seq=2)
    _append_group_msg(raw_msg, account, msg_id=102, ts=base_cursor["ts"] + 3, group_code="10003",
                      sender="u_bob", blob=body(content(ctype=1, text="研发群新消息")), seq=1)
    _append_group_msg(raw_msg, account, msg_id=103, ts=base_cursor["ts"] + 4, group_code="10002",
                      sender="u_bob", blob=body(content(ctype=1, text="未授权不应入库")), seq=1)

    rc, lines = _run_plugin_main(monkeypatch, state_dir=state, allow_file=allow_file,
                                 cursor=base_cursor, run_mode="partial", targets=["项目群", "未授权群"])
    assert rc == 0
    assert not any(x["type"] == "cursor" for x in lines)       # 局部轮不输出游标
    assert not any(x["type"] == "conversation" for x in lines)  # 局部轮不报会话清单
    stats = feed_to_store(lines, allow_cursor=False)
    assert stats["stored"] == 1
    ev101 = store.get("qqdb", "g-101")
    assert ev101 is not None and ev101["text"] == "看截图\n[图片]"
    assert store.get("qqdb", "g-102") is None                  # 非 targets，留给完整轮兜底
    assert store.get("qqdb", "g-103") is None                  # 未授权绝不入库
    assert store.get_cursor("qqdb") == base_cursor             # 全局游标未推进

    # 同签名同目标再次触发局部轮：去噪空转（零解密）
    open_calls.clear()
    rc, lines = _run_plugin_main(monkeypatch, state_dir=state, allow_file=allow_file,
                                 cursor=base_cursor, run_mode="partial", targets=["项目群"])
    assert rc == 0 and open_calls == []

    # 4) 完整轮兜底（图片仍未落盘）：补齐研发群 g-102，推进全局游标，g-101 保留在待补写队列并进入退避
    rc, lines = _run_plugin_main(monkeypatch, state_dir=state, allow_file=allow_file,
                                 cursor=base_cursor, run_mode="full")
    assert rc == 0
    stats = feed_to_store(lines, allow_cursor=True)
    assert store.get("qqdb", "g-102") is not None
    assert store.get("qqdb", "g-103") is None
    new_cursor = store.get_cursor("qqdb")
    assert new_cursor["ts"] >= base_cursor["ts"] + 3
    q = adaptive_local.PendingOcrQueue(state / "qqdb")
    assert "g-101" in q.items and q.items["g-101"]["attempts"] >= 1

    # 5) 图片晚到：源库本身没有新消息，但图片落盘且重试时间到期 → 完整轮自动触发 OCR 幂等补写
    _drop_image(account, MD5_A, b"Late Arriving Screenshot Text")
    q.items["g-101"]["next_try_at"] = 0.0
    q._dirty = True
    q.save()
    open_calls.clear()
    rc, lines = _run_plugin_main(monkeypatch, state_dir=state, allow_file=allow_file,
                                 cursor=new_cursor, run_mode="full")
    assert rc == 0 and open_calls != []
    stats = feed_to_store(lines, allow_cursor=True)
    assert stats["stored"] == 1
    ev101_after = store.get("qqdb", "g-101")
    assert "[图片 OCR] Late Arriving Screenshot Text" in ev101_after["text"]
    # 验证幂等去重：只有一条 g-101，且队列已清空
    count_101 = store.db.execute("SELECT COUNT(*) FROM events WHERE source='qqdb' AND id='g-101'").fetchone()[0]
    assert count_101 == 1
    assert adaptive_local.PendingOcrQueue(state / "qqdb").items == {}

    # 6) 再次运行完整轮：既无库变化又无待补写图片 → 重新回到零解密空轮
    open_calls.clear()
    rc, lines = _run_plugin_main(monkeypatch, state_dir=state, allow_file=allow_file,
                                 cursor=store.get_cursor("qqdb"), run_mode="full")
    assert rc == 0 and open_calls == []


def test_partial_pause_and_failure_backoff_recovery(tmp_path, monkeypatch):
    """验证局部轮遵守暂停、失败退避，并在完整轮成功后恢复。"""
    now = int(time.time())
    account, raw_msg = _create_fake_account(tmp_path, now=now)
    state = tmp_path / "state"
    allow_file = tmp_path / "allow.json"
    allow_file.write_text(json.dumps(["项目群"], ensure_ascii=False), encoding="utf-8")

    monkeypatch.setattr(db, "account_dir", lambda: account)
    monkeypatch.setattr(db, "open_encrypted", lambda path, k: sqlite3.connect(path))

    # 暂停时直接返回 0 且不调用 db.key()
    key_calls = []
    monkeypatch.setattr(db, "key", lambda: key_calls.append(1) or "fake-key")
    state.mkdir(parents=True, exist_ok=True)
    until = (datetime.now(timezone.utc) + timedelta(minutes=10)).isoformat()
    (state / "pause.json").write_text(json.dumps({"since": until, "until": until}), encoding="utf-8")
    rc, lines = _run_plugin_main(monkeypatch, state_dir=state, allow_file=allow_file,
                                 cursor={}, run_mode="partial")
    assert rc == 0 and key_calls == [] and lines == [{"type": "heartbeat"}]
    (state / "pause.json").unlink()

    # 局部轮失败进入退避期，退避期内直接跳过不反复读钥匙串
    monkeypatch.setattr(db, "key", lambda: (_ for _ in ()).throw(RuntimeError("temp failure")))
    rc, lines = _run_plugin_main(monkeypatch, state_dir=state, allow_file=allow_file,
                                 cursor={}, run_mode="partial")
    assert rc == 1 and any(x["type"] == "error" for x in lines)

    key_calls.clear()
    monkeypatch.setattr(db, "key", lambda: key_calls.append(1) or "fake-key")
    rc, lines = _run_plugin_main(monkeypatch, state_dir=state, allow_file=allow_file,
                                 cursor={}, run_mode="partial")
    assert rc == 0 and key_calls == []

    # 完整轮不受局部轮退避阻断，成功后清除退避状态
    rc, lines = _run_plugin_main(monkeypatch, state_dir=state, allow_file=allow_file,
                                 cursor={}, run_mode="full")
    assert rc == 0 and len(key_calls) == 1
    cf = adaptive_local.ChangeFilter(state / "qqdb")
    assert cf.load().get("failures") == 0


def test_benchmark_empty_partial_vs_full_with_ocr(tmp_path, monkeypatch):
    """合成基准：验证空轮 << 局部快速正文轮 < 完整含 OCR 轮（延迟显著下降）。"""
    now = int(time.time())
    account, raw_msg = _create_fake_account(tmp_path, now=now)
    helper = _make_fake_ocr_helper(tmp_path, delay_s=0.12)
    state = tmp_path / "state"
    allow_file = tmp_path / "allow.json"
    allow_file.write_text(json.dumps(["项目群"], ensure_ascii=False), encoding="utf-8")

    monkeypatch.setattr(db, "account_dir", lambda: account)
    monkeypatch.setattr(db, "key", lambda: "fake-key")
    monkeypatch.setattr(db, "open_encrypted", lambda path, k: sqlite3.connect(path))
    monkeypatch.setattr(ocr, "HELPER", helper)

    # 先跑一轮基线
    rc, lines = _run_plugin_main(monkeypatch, state_dir=state, allow_file=allow_file, cursor={}, run_mode="full")
    assert rc == 0
    base_cursor = next(x["value"] for x in lines if x["type"] == "cursor")

    # 1) 空轮耗时
    t0 = time.monotonic()
    rc, _ = _run_plugin_main(monkeypatch, state_dir=state, allow_file=allow_file, cursor=base_cursor, run_mode="full")
    empty_ms = (time.monotonic() - t0) * 1000
    assert rc == 0

    # 写入 3 条带图片消息（图片已在盘）
    for idx, md5 in enumerate((MD5_A, MD5_B, "c" * 32), start=1):
        _drop_image(account, md5, f"bench-img-{idx}".encode())
        blob = body(content(ctype=1, text=f"正文 {idx}"), content(ctype=2, img_w=800, img_h=600, md5=md5))
        _append_group_msg(raw_msg, account, msg_id=200 + idx, ts=base_cursor["ts"] + idx,
                          group_code="10001", sender="u_alice", blob=blob, seq=10 + idx)

    # 2) 局部快速正文轮耗时（跳过 OCR）
    t0 = time.monotonic()
    rc, partial_lines = _run_plugin_main(monkeypatch, state_dir=state, allow_file=allow_file,
                                         cursor=base_cursor, run_mode="partial", targets=["项目群"])
    partial_ms = (time.monotonic() - t0) * 1000
    assert rc == 0 and sum(1 for x in partial_lines if x["type"] == "event") == 3

    # 3) 完整轮含 OCR 耗时（3 张图 × 120ms OCR）
    t0 = time.monotonic()
    rc, full_lines = _run_plugin_main(monkeypatch, state_dir=state, allow_file=allow_file,
                                      cursor=base_cursor, run_mode="full")
    full_ms = (time.monotonic() - t0) * 1000
    assert rc == 0 and sum(1 for x in full_lines if x["type"] == "event") == 3
    assert empty_ms < partial_ms < full_ms
