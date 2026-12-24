"""菜单栏回归测试：用真实序列化链路与隔离虚构数据验证源码契约、白名单拉黑/解除、首次写入重试请求单、独立搜索只读链路与原生离屏渲染。"""
import json
import os
import struct
import subprocess
import sys
import zlib
from datetime import datetime, timedelta, timezone
from pathlib import Path

from memlog import doctor, paths, refresh, settings
from memlog.events import parse_event
from memlog.health import Health
from memlog.plugin import Manifest
from memlog.store import Store
from memlog.whitelist import Whitelist


def _make_sample_png(path: Path, w: int = 240, h: int = 120) -> None:
    raw = bytearray()
    for y in range(h):
        raw.append(0)
        for x in range(w):
            raw.extend((37, 99, 235) if (12 <= y <= 36 and 16 <= x <= 140) else (244, 246, 250))

    def chunk(tag: bytes, data: bytes) -> bytes:
        return struct.pack("!I", len(data)) + tag + data + struct.pack("!I", zlib.crc32(tag + data) & 0xFFFFFFFF)

    ihdr = struct.pack("!IIBBBBB", w, h, 8, 2, 0, 0, 0)
    png = b"\x89PNG\r\n\x1a\n" + chunk(b"IHDR", ihdr) + chunk(b"IDAT", zlib.compress(bytes(raw), 6)) + chunk(b"IEND", b"")
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_bytes(png)


def _memlog_cli_path() -> str:
    candidate = Path(sys.executable).parent / "memlog"
    if candidate.is_file() and os.access(candidate, os.X_OK):
        return str(candidate)
    return str(paths.REPO / ".venv" / "bin" / "memlog")


def test_menubar_source_contracts():
    src = (paths.REPO / "sensors" / "menubar.swift").read_text(encoding="utf-8")

    # 已砍入口与 Obsidian 耦合不得回归
    for forbidden in (
        "UnreadTab",
        "loadUnread",
        "pending_people",
        "list_people",
        "打开状态页",
        "打开白名单文件",
        "退出菜单栏",
        "NSApp.terminate",
        "obsidian://",
        "obsidian.json",
        "obsidianHasVault",
        "replaceItemAt",
    ):
        assert forbidden not in src, f"unexpected entry in menubar.swift: {forbidden}"

    # 关键能力、v5 视觉与搜索隐私契约必须存在
    for required in (
        "cursor-session",
        "copilot-session",
        "mention_anywhere_sources",
        "whitelist-mentions",
        "requestSourceRetry",
        "retryNudgeTargetPID",
        "core.heartbeat",
        "atomicWrite",
        "applyFirstSetup(source:",
        "解除「",
        "未勾选也采 @我",
        "完全不记录",
        "只停止记录（保留历史）",
        "p.standardError = out",
        # v5 独立搜索、托盘精修、向内弹层、只读桥接与防过期契约
        "makeRefinedTrayIcon",
        "SoftStatusPill",
        "InwardHeaderMenu",
        "SearchRecordsView",
        "SearchContextView",
        "ImageLightbox",
        "popoverDidClose",
        "clearSearchState",
        "backToSearchResults",
        "setRecordSourceFilter",
        "contextMissingAnchor",
        "searchGen",
        "contextGen",
        "highlightedText",
        "runBridgeJSON",
        "memlog._menubar_bridge",
        "\"context\", \"--source\"",
        "AdaptiveScrollContainer",
        "MeasureScrollContent",
        "maxPanelHeight",
        ".preferredContentSize",
        "syncPopoverSize",
        # 休息时间设置契约
        "quiet_hours_enabled",
        "quiet_hours_start",
        "quiet_hours_end",
        "saveQuietHoursRange",
        "normalizeQuietHHMM",
        "休息时间降频",
        "跨午夜",
    ):
        assert required in src, f"missing required contract in menubar.swift: {required}"

    # 绝不回归读取不存在的 state/heartbeat.json
    assert "/heartbeat.json" not in src
    # 绝不回归 ±6h 取最早 12 条或 suffix(7) 兜底无关内容
    assert "sorted.suffix(7)" not in src
    assert "3600 * 6" not in src
    # 绝不回归把 ScrollView / Panel 撑满整份文档高度导致顶栏裁剪且不可滚动
    assert "}\n            .fixedSize(horizontal: false, vertical: true)" not in src
    # 绝不回归仅设 .intrinsicContentSize 而丢失 .preferredContentSize（会导致 NSPopover 退回 320x320 裁剪左右与底部）
    assert "hosting.sizingOptions = [.intrinsicContentSize]" not in src


def test_menubar_bridge_exact_context_and_source_search(memlog_env):
    """验证内部只读桥接与编译后二进制的真实返回内容：
    1) 密集会话（远超 12 条）按精确 (source, id) 锚定取前后各 3 条，不偏到最早 12 条；
    2) 同时间戳多条消息按 rowid 顺序稳定锚定；
    3) QQ extra.order_key 顺序正确（即使 ts 相同或乱序）；
    4) Slack thread 消息按 thread_id 返回整串上下文，不受非 thread 噪声干扰；
    5) 跨来源同 ID（slack:dup-1 vs qqdb:dup-1）严格按 (source, id) 隔离；
    6) 本地原图路径正确随前后文返回；
    7) 锚点缺失时返回 found=False 且 events=[]，绝不兜底展示无关消息；
    8) 按来源筛选在跨源前 30 条之外仍能独立检索命中，不会错报无结果。"""
    home, _vault = memlog_env
    store = Store()
    base_ts = datetime(2026, 12, 20, 10, 0, 0, tzinfo=timezone.utc)

    # 1) 密集会话：40 条消息（远超 12 条），命中在最后段 idx=35，且紧邻的 idx=36 带本地图片
    dense_conv = {"id": "C-DENSE", "name": "#dense-ops", "kind": "public"}
    img_path = home / "attachments" / "slack" / "dense-hit.png"
    _make_sample_png(img_path)
    for i in range(40):
        atts = (
            [{"type": "image", "local_path": str(img_path), "width": 240, "height": 120, "name": "dense-hit.png"}]
            if i == 36 else []
        )
        store.upsert(parse_event({
            "id": f"dense-{i:02d}",
            "conversation": dense_conv,
            "ts": (base_ts + timedelta(seconds=i * 30)).isoformat(),
            "actor": {"id": f"u{i%3}", "name": f"User{i%3}"},
            "text": f"密集日志第 {i:02d} 条" + (" 目标锚点词" if i == 35 else ""),
            "attachments": atts,
        }, source="slack"))

    # 2) 同时间戳：7 条消息完全相同 ts，锚定中间第 3 条（same-3）
    same_conv = {"id": "C-SAME-TS", "name": "#burst-chat", "kind": "public"}
    burst_ts = (base_ts + timedelta(hours=2)).isoformat()
    for i in range(7):
        store.upsert(parse_event({
            "id": f"same-{i}",
            "conversation": same_conv,
            "ts": burst_ts,
            "actor": {"id": "u1", "name": "BurstUser"},
            "text": f"同秒消息 #{i}",
        }, source="slack"))

    # 3) QQ order_key 顺序：ts 相同，order_key 决定真实先后（ok-01 -> ok-02 -> ok-03 -> ok-04 -> ok-05）
    qq_conv = {"id": "Q-ORDER", "name": "秩序群", "kind": "group"}
    qq_ts = (base_ts + timedelta(hours=3)).isoformat()
    for eid, okey in (("q-3", "0003"), ("q-1", "0001"), ("q-5", "0005"), ("q-2", "0002"), ("q-4", "0004")):
        store.upsert(parse_event({
            "id": eid,
            "conversation": qq_conv,
            "ts": qq_ts,
            "actor": {"id": "q1", "name": "林工"},
            "text": f"QQ 排序测试 {eid}",
            "extra": {"order_key": okey},
        }, source="qqdb"))

    # 4) Slack thread：2 条同 thread + 夹杂 3 条频道非 thread 噪声
    th_conv = {"id": "C-TH", "name": "#thread-room", "kind": "public"}
    for idx, (eid, th, txt) in enumerate((
        ("th-1", "T-99", "线程根消息"),
        ("noise-1", None, "无关频道消息 1"),
        ("noise-2", None, "无关频道消息 2"),
        ("th-2", "T-99", "线程内跟进回复"),
        ("noise-3", None, "无关频道消息 3"),
    )):
        store.upsert(parse_event({
            "id": eid,
            "conversation": th_conv,
            "ts": (base_ts + timedelta(hours=4, minutes=idx)).isoformat(),
            "thread_id": th,
            "actor": {"id": "u9", "name": "Threader"},
            "text": txt,
        }, source="slack"))

    # 5) 跨来源同 ID：slack:shared-id 与 qqdb:shared-id 内容完全不同
    store.upsert(parse_event({
        "id": "shared-id",
        "conversation": {"id": "C-CROSS", "name": "#cross-slack", "kind": "public"},
        "ts": (base_ts + timedelta(hours=5)).isoformat(),
        "actor": {"id": "us", "name": "SlackPerson"},
        "text": "来自 Slack 的同名 ID 消息",
    }, source="slack"))
    store.upsert(parse_event({
        "id": "shared-id",
        "conversation": {"id": "Q-CROSS", "name": "跨源 QQ 群", "kind": "group"},
        "ts": (base_ts + timedelta(hours=5)).isoformat(),
        "actor": {"id": "uq", "name": "QQPerson"},
        "text": "来自 QQ 的同名 ID 消息",
    }, source="qqdb"))

    # 6) 来源筛选不截断验证：在 slack 放入 35 条包含「跨源筛选暗号」的消息，在 copilot-session 放 1 条
    # 即使跨源 top-30 全被 chat 占满，按 source=copilot-session 检索仍必须命中该条
    for i in range(35):
        store.upsert(parse_event({
            "id": f"flood-{i:02d}",
            "conversation": {"id": "C-FLOOD", "name": "#flood", "kind": "public"},
            "ts": (base_ts + timedelta(hours=6, seconds=i)).isoformat(),
            "actor": {"id": "uf", "name": "Flooder"},
            "text": f"跨源筛选暗号 批量消息 {i:02d}",
        }, source="slack"))
    store.upsert(parse_event({
        "id": "cp-hidden-1",
        "conversation": {"id": "cp-ws-9", "name": "copilot-hidden-ws", "kind": "session"},
        "ts": (base_ts + timedelta(hours=1)).isoformat(),
        "actor": {"id": "me", "name": "我", "is_me": True},
        "text": "跨源筛选暗号 仅在 Copilot 中出现的记录",
    }, source="copilot-session"))

    # 先通过内部只读桥接 Python 入口直接断言
    from memlog._menubar_bridge import fetch_event_context, run_search
    from memlog.store import open_readonly

    db = open_readonly()
    try:
        # 密集会话：返回 dense-32..dense-38，共 7 条，dense-36 含本机图片路径
        r_dense = fetch_event_context(db, "slack", "dense-35", radius=3)
        assert r_dense["found"] is True
        assert [e["id"] for e in r_dense["events"]] == [f"dense-{i:02d}" for i in range(32, 39)]
        img_ev = next(e for e in r_dense["events"] if e["id"] == "dense-36")
        assert img_ev["images"] == [str(img_path)]

        # 同时间戳：稳定锚定 same-3，前后各 3 条
        r_same = fetch_event_context(db, "slack", "same-3", radius=3)
        assert r_same["found"] is True
        assert [e["id"] for e in r_same["events"]] == [f"same-{i}" for i in range(7)]

        # QQ order_key：按 0001..0005 排列
        r_qq = fetch_event_context(db, "qqdb", "q-3", radius=3)
        assert r_qq["found"] is True
        assert [e["id"] for e in r_qq["events"]] == ["q-1", "q-2", "q-3", "q-4", "q-5"]

        # Slack thread：只含线程内 th-1 / th-2，不含噪声
        r_th = fetch_event_context(db, "slack", "th-2", radius=3)
        assert r_th["found"] is True
        assert [e["id"] for e in r_th["events"]] == ["th-1", "th-2"]

        # 跨来源同 ID 严格隔离
        r_sl = fetch_event_context(db, "slack", "shared-id", radius=3)
        r_qb = fetch_event_context(db, "qqdb", "shared-id", radius=3)
        assert r_sl["found"] is True and [e["text"] for e in r_sl["events"]] == ["来自 Slack 的同名 ID 消息"]
        assert r_qb["found"] is True and [e["text"] for e in r_qb["events"]] == ["来自 QQ 的同名 ID 消息"]

        # 锚点缺失：found=False 且 events=[]，绝不兜底无关消息
        r_miss = fetch_event_context(db, "slack", "non-existent-id-999", radius=3)
        assert r_miss["found"] is False
        assert r_miss["events"] == []

        # 按来源筛选：即使 Slack 有 35 条命中，指定 copilot-session 仍能准确命中 cp-hidden-1
        r_cp = run_search(db, "跨源筛选暗号", source="copilot-session", limit=30)
        assert [h["id"] for h in r_cp["hits"]] == ["cp-hidden-1"]
        assert all(h["source"] == "copilot-session" for h in r_cp["hits"])
    finally:
        db.close()

    # 若本地已编译 bin/memlog-menubar，端到端校验 Swift 二进制（含超时保护避免旧二进制挂死）
    binary = paths.REPO / "bin" / "memlog-menubar"
    if not (binary.is_file() and os.access(binary, os.X_OK)):
        return

    env = {
        **os.environ,
        "MEMLOG_HOME": str(home),
        "MEMLOG_CLI": _memlog_cli_path(),
        "MEMLOG_PYTHON": sys.executable,
    }

    def _run_bin(args: list[str]) -> dict:
        proc = subprocess.run([str(binary), *args], env=env, capture_output=True, text=True, timeout=20)
        assert proc.returncode == 0, f"binary {args} failed: {proc.stderr}"
        return json.loads(proc.stdout)

    b_dense = _run_bin(["--selftest-context", "slack", "dense-35"])
    assert b_dense["found"] is True and b_dense["missing_anchor"] is False
    assert [e["id"] for e in b_dense["events"]] == [f"dense-{i:02d}" for i in range(32, 39)]
    assert next(e for e in b_dense["events"] if e["id"] == "dense-36")["images"] == [str(img_path)]

    b_same = _run_bin(["--selftest-context", "slack", "same-3"])
    assert b_same["found"] is True
    assert [e["id"] for e in b_same["events"]] == [f"same-{i}" for i in range(7)]

    b_qq = _run_bin(["--selftest-context", "qqdb", "q-3"])
    assert [e["id"] for e in b_qq["events"]] == ["q-1", "q-2", "q-3", "q-4", "q-5"]

    b_miss = _run_bin(["--selftest-context", "slack", "non-existent-id-999"])
    assert b_miss["found"] is False and b_miss["missing_anchor"] is True and b_miss["events"] == []

    b_cp = _run_bin(["--selftest-search", "跨源筛选暗号", "source:copilot-session"])
    assert [h["id"] for h in b_cp["hits"]] == ["cp-hidden-1"]
    assert b_cp["source_filter"] == "copilot-session"

    # 长列表（20+ 条命中）原生 NSPopover（初始 320x320）尺寸传播、左右边界、滚到底、进出详情往返及受限屏高断言
    b_layout = _run_bin(["--selftest-layout", "跨源筛选暗号", "624", "bottom"])
    assert abs(b_layout["home_width"] - 448.0) <= 1.0
    assert abs(b_layout["home_preferred_width"] - 448.0) <= 1.0
    assert b_layout["home_height"] >= 180.0
    assert b_layout["home_min_x"] >= -0.5 and b_layout["home_max_x"] <= 448.5
    assert b_layout["home_switches_in_bounds"] is True
    assert abs(b_layout["host_width"] - 448.0) <= 1.0
    assert b_layout["hits_count"] >= 20
    assert b_layout["textfield_visible"] is True
    assert b_layout["scrollable"] is True
    assert b_layout["scrolled_to"] > 200
    assert b_layout["detail_height"] < 624
    assert b_layout["back_textfield_visible"] is True
    assert b_layout["back_scrollable"] is True

    b_compact = _run_bin(["--selftest-layout", "跨源筛选暗号", "420", "bottom"])
    assert abs(b_compact["home_width"] - 448.0) <= 1.0
    assert b_compact["host_height"] <= 420.5
    assert b_compact["textfield_visible"] is True
    assert b_compact["scrollable"] is True
    assert b_compact["scrolled_to"] > 200
    assert b_compact["back_textfield_visible"] is True
    assert b_compact["back_scrollable"] is True


def test_denied_roundtrip_only_in_menu_state_and_safe_doctor(memlog_env):
    """真实序列化链路：拉黑会话只进 state/whitelist.json（state=deny, allowed=False, new=False），
    绝不进 allow/scope/白名单.md，不影响 doctor 统计，且可经 set(..., 'off') 解除。"""
    store = Store()
    wl = Whitelist(store)
    c1 = {"id": "C01", "name": "team-chat", "kind": "public"}
    c2 = {"id": "C02", "name": "random-noise", "kind": "public"}
    wl.allowed_unit("slack", c1)
    wl.allowed_unit("slack", c2)
    store.upsert(parse_event({
        "id": "m1", "conversation": c2, "ts": "2026-12-20T00:00:00+00:00",
        "actor": {"id": "u1", "name": "Alice"}, "text": "lunch?",
    }, source="slack"))
    wl.set("slack", "C01", "all")
    wl.set("slack", "C02", "deny")

    # 1) allow / scope / 白名单.md 均不含被拉黑会话
    assert json.loads(paths.allow_file("slack").read_text(encoding="utf-8")) == ["C01"]
    assert json.loads(paths.scope_file("slack").read_text(encoding="utf-8")) == {"C01": "all"}
    md = (paths.vault_memlog_dir() / "白名单.md").read_text(encoding="utf-8")
    assert "random-noise" not in md
    assert "C02" not in md

    # 2) 菜单栏专用 whitelist.json 含 C02 且严格标记 deny / allowed=False / new=False
    menu = {i["id"]: i for i in json.loads(paths.whitelist_state().read_text(encoding="utf-8"))["slack"]}
    assert menu["C02"]["state"] == "deny"
    assert menu["C02"]["allowed"] is False
    assert menu["C02"]["new"] is False
    assert menu["C02"]["events"] == 1

    # 3) doctor 统计忽略已拉黑会话（不把它算入总会话或新发现）
    m_slack = Manifest(name="slack", kind="poll", command=["true"], dir=Path("."))
    checks = doctor.check_whitelist([m_slack])
    assert len(checks) == 1
    assert "已选 1 / 共 1" in checks[0].detail
    assert "新发现" not in checks[0].detail

    # 4) 再次 sync 后仍保持 denied，不会误放行
    wl.sync()
    assert wl.status("slack", "C02") == "denied"
    assert json.loads(paths.allow_file("slack").read_text(encoding="utf-8")) == ["C01"]

    # 5) 解除拉黑（deny -> off）回到 pending：不进 allow/scope，但重新出现在未记录清单和 Markdown
    wl.set("slack", "C02", "off")
    assert wl.status("slack", "C02") == "pending"
    assert json.loads(paths.allow_file("slack").read_text(encoding="utf-8")) == ["C01"]
    assert json.loads(paths.scope_file("slack").read_text(encoding="utf-8")) == {} or json.loads(paths.scope_file("slack").read_text(encoding="utf-8")) == {"C01": "all"}
    assert "- [ ] random-noise <!-- slack:C02 -->" in (paths.vault_memlog_dir() / "白名单.md").read_text(encoding="utf-8")
    menu2 = {i["id"]: i for i in json.loads(paths.whitelist_state().read_text(encoding="utf-8"))["slack"]}
    assert menu2["C02"]["state"] == "off"
    assert menu2["C02"]["allowed"] is False


def test_menubar_real_pipeline_retry_and_render(memlog_env):
    """用真实 Store / Whitelist / Health / settings 序列化产物驱动真实编译的 bin/memlog-menubar：
    验证首次写入 state/refresh/<source>.request（目标原本不存在）及二次覆盖，以及原生离屏渲染。"""
    binary = paths.REPO / "bin" / "memlog-menubar"
    if not (binary.is_file() and os.access(binary, os.X_OK)):
        return  # 未编译二进制的 CI 环境只跑上面的 Python 序列化与源码契约测试

    home, _vault = memlog_env
    store = Store()
    manifests = [
        Manifest(name="slack", kind="poll", command=["true"], dir=Path(".")),
        Manifest(name="qqdb", kind="poll", command=["true"], dir=Path(".")),
        Manifest(name="cursor-session", kind="poll", command=["true"], dir=Path(".")),
    ]
    settings.set_source("slack", True)
    settings.set_source("qqdb", True)
    settings.set_source("cursor-session", True)
    settings.set_default_all("cursor-session", True)
    settings.set_mention_anywhere("slack", True)

    wl = Whitelist(store)
    wl.allowed_unit("slack", {"id": "C01", "name": "team-chat", "kind": "public"})
    wl.allowed_unit("slack", {"id": "C02", "name": "random-noise", "kind": "public"})
    wl.allowed_unit("qqdb", {"id": "Q01", "name": "研发群", "kind": "group"})
    wl.set("slack", "C01", "all")
    wl.set("slack", "C02", "deny")

    now = datetime.now(timezone.utc).isoformat()
    store.health_update("slack", last_ok=now)
    store.health_update("qqdb", last_ok=now)
    store.health_update("cursor-session", last_ok=now)
    Health(store, manifests).write_status_json(paused=None)

    env = {
        **os.environ,
        "MEMLOG_HOME": str(home),
        "MEMLOG_CLI": _memlog_cli_path(),
        "MEMLOG_PYTHON": sys.executable,
    }

    # 1) 验证 requestSourceRetry 在 state/refresh/ 和目标 .request 文件均不存在时能首次原子写入，且被 refresh.claim 正常认领
    req_file = paths.state_dir() / "refresh" / "slack.request"
    assert not req_file.exists()
    r1 = subprocess.run([str(binary), "--selftest-retry", "slack"], env=env, capture_output=True, text=True, timeout=20)
    assert r1.returncode == 0, f"first retry failed: {r1.stderr}"
    assert req_file.is_file()
    rid1 = refresh.claim("slack")
    assert rid1 and len(rid1) == 32
    assert not req_file.exists()

    # 2) 目标已存在时再次写入也能原子覆盖
    req_file.write_text("old-rid", encoding="utf-8")
    r2 = subprocess.run([str(binary), "--selftest-retry", "slack"], env=env, capture_output=True, text=True, timeout=20)
    assert r2.returncode == 0, f"overwrite retry failed: {r2.stderr}"
    rid2 = refresh.claim("slack")
    assert rid2 and rid2 != "old-rid"

    # 3) 真实序列化数据驱动原生界面渲染（主面板、深浅色、窄屏、齿轮弹层、暂停态、Slack 范围含已拉黑、独立搜索与带图前后文）
    img_path = home / "attachments" / "slack" / "demo-chart.png"
    _make_sample_png(img_path)
    t_now = datetime.now(timezone.utc)
    for ev_id, mins_ago, source, conv, actor, text, atts in (
        (
            "sl-a", 16, "slack",
            {"id": "C01", "name": "#very-long-platform-release-ops-coordination-channel", "kind": "public"},
            {"id": "u1", "name": "Quinn"},
            "本周的发布窗口确定了吗？DEMO-204 回归刚通过。",
            [],
        ),
        (
            "sl-b", 12, "slack",
            {"id": "C01", "name": "#very-long-platform-release-ops-coordination-channel", "kind": "public"},
            {"id": "u2", "name": "Rowan"},
            "周四发布窗口定在 15:00–16:30，先走 10% 灰发。",
            [{"type": "image", "local_path": str(img_path), "width": 240, "height": 120, "name": "demo-chart.png"}],
        ),
        (
            "cp-a", 20, "copilot-session",
            {"id": "cp-1", "name": "copilot-workspace-long-demo-name", "kind": "session"},
            {"id": "me", "name": "我", "is_me": True},
            "检查发布窗口前的回滚脚本与镜像 tag。",
            [],
        ),
    ):
        store.upsert(parse_event({
            "id": ev_id, "conversation": conv,
            "ts": (t_now - timedelta(minutes=mins_ago)).isoformat(),
            "actor": actor, "text": text, "attachments": atts,
        }, source=source))

    env["MEMLOG_CLI"] = _memlog_cli_path()
    # 记录搜索前 state/logs 目录快照，验证搜索只读、不触发采集、不落搜索词或原文日志
    def _dir_snapshot(root: Path) -> dict[str, tuple[int, int]]:
        snap: dict[str, tuple[int, int]] = {}
        if not root.exists():
            return snap
        for p in root.rglob("*"):
            if p.is_file():
                st = p.stat()
                snap[str(p.relative_to(root))] = (st.st_size, st.st_mtime_ns)
        return snap

    before_state = _dir_snapshot(paths.state_dir())
    before_logs = _dir_snapshot(home / "logs")
    unique_query = "发布窗口"

    for spec, fname, extra in (
        ("home", "home-light.png", []),
        ("home", "home-dark.png", ["dark"]),
        ("home", "home-narrow.png", ["narrow"]),
        ("home", "home-gear.png", ["gear"]),
        ("scope:slack", "scope-denied.png", ["denied"]),
        ("search", "search-blank.png", []),
        ("search", "search-hits.png", [f"search:{unique_query}"]),
        ("search", "search-empty.png", ["search:不存在的虚构词"]),
        ("context", "context-image.png", [f"search:{unique_query}", "source:slack"]),
        ("context", "context-zoom.png", [f"search:{unique_query}", "source:slack", "zoom"]),
    ):
        out = home / fname
        r = subprocess.run([str(binary), "--render", spec, str(out), *extra], env=env, capture_output=True, text=True, timeout=25)
        assert r.returncode == 0, f"render {spec} ({extra}) failed: {r.stderr}"
        assert out.is_file() and out.stat().st_size > 1000

    # 搜索期间不得触发采集（无 refresh 请求）、不得修改核心状态文件、不得落搜索词或原文日志
    assert not list((paths.state_dir() / "refresh").glob("*.request")) if (paths.state_dir() / "refresh").exists() else True
    for core_name in ("status.json", "settings.json", "whitelist.json"):
        assert _dir_snapshot(paths.state_dir()).get(core_name) == before_state.get(core_name)
    assert _dir_snapshot(home / "logs") == before_logs
    for root in (paths.state_dir(), home / "logs"):
        if not root.exists():
            continue
        for f in root.rglob("*"):
            if f.is_file() and f.suffix not in (".vec", ".ids", ".lock"):
                body = f.read_text(encoding="utf-8", errors="ignore")
                assert unique_query not in body, f"search query leaked into {f}"
                assert "不存在的虚构词" not in body, f"search query leaked into {f}"
                assert "DEMO-204" not in body, f"raw text leaked into {f}"

    # 4) 暂停态渲染（顶部单恢复按钮、无重复提示条）
    paused = {"since": t_now.isoformat(), "until": (t_now + timedelta(minutes=30)).isoformat()}
    Health(store, manifests).write_status_json(paused=paused)
    for fname, extra in (("home-paused-light.png", []), ("home-paused-dark.png", ["dark"])):
        out = home / fname
        r = subprocess.run([str(binary), "--render", "home", str(out), *extra], env=env, capture_output=True, text=True, timeout=25)
        assert r.returncode == 0, f"render paused {extra} failed: {r.stderr}"
        assert out.is_file() and out.stat().st_size > 1000


def test_menubar_sleep_wake_status_transitions(memlog_env):
    """验证编译后的菜单栏二进制在休眠唤醒、进程真停、等待网络、恢复完成与手动暂停下的状态判定。"""
    home, vault = memlog_env
    binary = paths.REPO / "bin" / "memlog-menubar"
    if not binary.is_file():
        return
    env = {**os.environ, "MEMLOG_HOME": str(home), "MEMLOG_VAULT": str(vault)}
    state_dir = paths.state_dir()
    state_dir.mkdir(parents=True, exist_ok=True)
    status_file = state_dir / "status.json"
    wake_file = state_dir / "wake.json"
    pause_file = state_dir / "pause.json"

    def probe(*args: str) -> dict:
        r = subprocess.run(
            [str(binary), "--selftest-status", *args],
            env=env, capture_output=True, text=True, timeout=15,
        )
        assert r.returncode == 0, f"selftest-status failed: {r.stderr}"
        return json.loads(r.stdout.strip())

    now = datetime.now(timezone.utc)
    stale_8h = (now - timedelta(hours=8)).isoformat()
    fresh = now.isoformat()

    def write_status(updated: str, recovery=None, source_state="ok", ok=True, error=None, paused=None):
        payload = {
            "updated": updated,
            "paused": paused,
            "recovery": recovery,
            "sources": [
                {"name": "slack", "ok": ok, "last": updated, "today": 3, "error": error,
                 "enabled": True, "state": source_state},
            ],
        }
        status_file.write_text(json.dumps(payload), encoding="utf-8")

    # 1) 8h 睡眠旧状态刚醒（daemon 尚未首次刷新）：限时显示「正在同步」，不误报核心未运行
    write_status(stale_8h)
    wake_file.unlink(missing_ok=True)
    pause_file.unlink(missing_ok=True)
    st = probe("wake_ago:5")
    assert st["core_down"] is False
    assert st["waking_first_screen"] is True
    assert st["is_recovering"] is True
    assert st["status_pill"] == "正在同步"

    # 1b) 二次/连续唤醒：wake.json 仅含昨日旧历史（尚未写入本轮），今日 8h 睡眠刚醒仍应显示「正在同步」
    now_ts = now.timestamp()
    wake_file.write_text(json.dumps({
        "last_wake": now_ts - 90000,
        "last_sleep_duration": 3600,
        "sleeps": [[now_ts - 93600, now_ts - 90000]],
    }), encoding="utf-8")
    st_second = probe("wake_ago:5")
    assert st_second["core_down"] is False
    assert st_second["waking_first_screen"] is True
    assert st_second["is_recovering"] is True
    assert st_second["status_pill"] == "正在同步"

    # 1c) 开盖通知先于时钟检查触发时，先按旧基准记录本轮睡眠区间（local_sleeps >= 1）再重置基准
    st_jump = probe("wake_ago:5", f"clock_jump:{8 * 3600}")
    assert st_jump["core_down"] is False
    assert st_jump["local_sleeps"] >= 1
    assert st_jump["status_pill"] == "正在同步"

    # 1d) 旧文件先于昨日旧唤醒（status.updated 在昨日睡前就已停机很久）：绝不能被今日唤醒掩盖
    write_status(datetime.fromtimestamp(now_ts - 95000, timezone.utc).isoformat())
    st_ancient = probe("wake_ago:5")
    assert st_ancient["core_down"] is True
    assert st_ancient["status_pill"] == "核心未运行"

    # 1e) 本轮本地测得睡前已停机 10 分钟（即使 wake.json 仅有昨日旧记录）：不能放行
    write_status(datetime.fromtimestamp(now_ts - 8 * 3600 - 600, timezone.utc).isoformat())
    st_local_pre_down = probe("wake_ago:5", f"sleep_start_ago:{8 * 3600}")
    assert st_local_pre_down["core_down"] is True
    assert st_local_pre_down["status_pill"] == "核心未运行"

    # 1f) 已知睡前核心已停机（pre_down）：刚醒也不得掩盖
    write_status(stale_8h)
    st_known_pre_down = probe("wake_ago:5", "pre_down")
    assert st_known_pre_down["core_down"] is True
    assert st_known_pre_down["status_pill"] == "核心未运行"

    # 1g) 宽限超时（>90s），即便存在昨日 wake.json 也必须报核心未运行
    st_second_expired = probe("wake_ago:120")
    assert st_second_expired["core_down"] is True
    assert st_second_expired["status_pill"] == "核心未运行"
    wake_file.unlink(missing_ok=True)

    # 2) 进程真停：无唤醒信号，或唤醒超过限时窗口仍未刷新，或睡前已停机很久 → 必须报核心未运行
    write_status(stale_8h)
    st_down = probe()
    assert st_down["core_down"] is True
    assert st_down["status_pill"] == "核心未运行"

    st_expired = probe("wake_ago:120")
    assert st_expired["core_down"] is True
    assert st_expired["status_pill"] == "核心未运行"

    # 睡前已停机 10 分钟，再睡 8h 刚醒（wake.json 覆盖本轮）：不能靠唤醒掩盖睡前真停机
    wake_ts = now_ts - 5
    sleep_start = wake_ts - 8 * 3600
    write_status((datetime.fromtimestamp(sleep_start - 600, timezone.utc)).isoformat())
    wake_file.write_text(json.dumps({
        "last_wake": wake_ts,
        "last_sleep_duration": 8 * 3600,
        "sleeps": [[sleep_start, wake_ts]],
    }), encoding="utf-8")
    st_pre_down = probe("wake_ago:5")
    assert st_pre_down["core_down"] is True
    assert st_pre_down["status_pill"] == "核心未运行"
    wake_file.unlink(missing_ok=True)

    # 3) 网络异常（等待网络）→ 顶部显示「等待网络」，不误报核心未运行；真故障仍正常进入 bad
    write_status(
        fresh,
        recovery={"state": "waiting_network", "since": fresh, "until": (now + timedelta(minutes=15)).isoformat(), "sources": ["slack"]},
        source_state="waiting_network",
        ok=True,
    )
    st_net = probe()
    assert st_net["core_down"] is False
    assert st_net["is_recovering"] is True
    assert st_net["is_waiting_network"] is True
    assert st_net["status_pill"] == "等待网络"

    # 真实故障（如授权失效）不能被掩盖
    write_status(fresh, recovery=None, source_state="error", ok=False, error="invalid_auth")
    st_err = probe()
    assert st_err["core_down"] is False
    assert st_err["is_recovering"] is False
    assert st_err["bad"] == ["slack"]

    # 4) 恢复完成：status 刷新且 recovery=None → 退出恢复态，回到「正在记录」
    write_status(fresh, recovery=None, source_state="ok", ok=True)
    st_ok = probe("wake_ago:5")
    assert st_ok["core_down"] is False
    assert st_ok["waking_first_screen"] is False
    assert st_ok["is_recovering"] is False
    assert st_ok["status_pill"] == "正在记录"

    # 5) 手动暂停：即便刚醒或旧状态，必须保留手动暂停态
    pause_payload = {"since": fresh, "until": (now + timedelta(minutes=30)).isoformat()}
    pause_file.write_text(json.dumps(pause_payload), encoding="utf-8")
    write_status(stale_8h, paused=pause_payload)
    st_paused = probe("wake_ago:5")
    assert st_paused["paused"] is True
    assert st_paused["is_recovering"] is False
    assert st_paused["status_pill"].startswith("暂停至 ")
    pause_file.unlink(missing_ok=True)


def test_menubar_quiet_hours_persistence_and_render(memlog_env):
    """验证菜单栏原生二进制可直接配置跨午夜休息起止时间、拒绝起止相同、不覆盖其他偏好，并完成齿轮菜单离屏渲染。"""
    home, vault = memlog_env
    binary = paths.REPO / "bin" / "memlog-menubar"
    if not binary.is_file():
        return
    # 预先写入其他偏好，确认 UI 写休息时间不会覆盖
    settings.set_value("notifications", False)
    settings.set_source("slack", False)
    settings.set_default_all("claude-session", True)
    settings.set_default_dm("qqdb", True)

    env = {
        **os.environ,
        "MEMLOG_HOME": str(home),
        "MEMLOG_VAULT": str(vault),
        "MEMLOG_CLI": _memlog_cli_path(),
        "PYTHONPATH": str(paths.REPO),
    }
    r = subprocess.run([str(binary), "--selftest-quiet"], env=env, capture_output=True, text=True, timeout=20)
    assert r.returncode == 0, f"selftest-quiet failed: {r.stderr}"
    res = json.loads(r.stdout.strip())
    assert res["init_enabled"] is False
    assert res["init_start"] == "22:00" and res["init_end"] == "08:00"
    assert res["overnight_ok"] is True
    assert res["after_start"] == "23:30" and res["after_end"] == "07:15"
    assert res["same_rejected"] is True and "相同" in res["same_error"]
    assert res["final_enabled"] is True
    assert res["final_start"] == "23:30" and res["final_end"] == "07:15"

    # CLI / settings.load 持久化一致，且原有其他偏好未被覆盖
    loaded = settings.load()
    assert loaded["quiet_hours_enabled"] is True
    assert loaded["quiet_hours_start"] == "23:30"
    assert loaded["quiet_hours_end"] == "07:15"
    assert loaded["notifications"] is False
    assert "slack" in loaded["disabled_sources"]
    assert loaded["default_all_sources"] == ["claude-session"]
    assert loaded["default_dm_sources"] == ["qqdb"]

    # 原生离屏渲染齿轮菜单（浅色 & 深色）
    store = Store()
    manifests = [
        Manifest(name="slack", kind="poll", command=["true"], dir=paths.REPO),
        Manifest(name="claude-session", kind="poll", command=["true"], dir=paths.REPO),
    ]
    Health(store, manifests).write_status_json(paused=None)
    for fname, extra in (("gear-quiet-light.png", ["gear"]), ("gear-quiet-dark.png", ["gear", "dark"])):
        out = home / fname
        rr = subprocess.run([str(binary), "--render", "home", str(out), *extra],
                            env=env, capture_output=True, text=True, timeout=25)
        assert rr.returncode == 0, f"render {fname} failed: {rr.stderr}"
        assert out.is_file() and out.stat().st_size > 1000


def test_menubar_retry_nudge_guardrails(memlog_env):
    """隔离 mock 回归：requestSourceRetry 仅在 state/refresh/core.heartbeat 满足 wake=True、
    时间新鲜（<=5s）且 PID>1 时通知 nudge；无法确认时只写请求单等轮询，绝不给真实服务发信号。"""
    binary = paths.REPO / "bin" / "memlog-menubar"
    if not (binary.is_file() and os.access(binary, os.X_OK)):
        return

    home, _vault = memlog_env
    rdir = paths.state_dir() / "refresh"
    rdir.mkdir(parents=True, exist_ok=True)
    hb_file = rdir / "core.heartbeat"
    legacy_wrong = paths.state_dir() / "heartbeat.json"
    env = {**os.environ, "MEMLOG_HOME": str(home)}

    def run_mock_retry() -> dict:
        r = subprocess.run(
            [str(binary), "--selftest-retry", "slack", "mock-nudge"],
            env=env, capture_output=True, text=True, timeout=20,
        )
        assert r.returncode == 0, f"mock-nudge failed: {r.stderr}"
        rid = refresh.claim("slack")
        assert rid and len(rid) == 32
        return json.loads(r.stdout.strip())

    # 1) 无 core.heartbeat（即便旧错误路径 state/heartbeat.json 存在）→ 不发信号，只写请求单
    legacy_wrong.write_text(json.dumps({"at": datetime.now(timezone.utc).timestamp(), "pid": 42424, "wake": True}), encoding="utf-8")
    res_missing = run_mock_retry()
    assert res_missing == {"ok": True, "nudged": False, "pid": None}
    legacy_wrong.unlink(missing_ok=True)

    # 2) wake=False → 不发信号
    now_ts = datetime.now(timezone.utc).timestamp()
    hb_file.write_text(json.dumps({"at": now_ts, "pid": 42424, "wake": False}), encoding="utf-8")
    assert run_mock_retry() == {"ok": True, "nudged": False, "pid": None}

    # 3) 心跳过期（>5s）→ 不发信号（避免 PID 重用误杀）
    hb_file.write_text(json.dumps({"at": now_ts - 12.0, "pid": 42424, "wake": True}), encoding="utf-8")
    assert run_mock_retry() == {"ok": True, "nudged": False, "pid": None}

    # 4) 无效 PID（<=1）→ 不发信号
    for bad_pid in (-1, 0, 1):
        hb_file.write_text(json.dumps({"at": now_ts, "pid": bad_pid, "wake": True}), encoding="utf-8")
        assert run_mock_retry() == {"ok": True, "nudged": False, "pid": None}

    # 5) core.heartbeat 齐全（wake=True、新鲜、PID>1）→ mock 捕获目标 PID，未发真实信号
    hb_file.write_text(json.dumps({"at": datetime.now(timezone.utc).timestamp(), "pid": 42424, "wake": True}), encoding="utf-8")
    assert run_mock_retry() == {"ok": True, "nudged": True, "pid": 42424}

