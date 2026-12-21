"""菜单栏回归测试：用真实序列化链路与隔离虚构数据验证源码契约、白名单拉黑/解除、首次写入重试请求单与原生离屏渲染。"""
import json
import os
import subprocess
from datetime import datetime, timedelta, timezone
from pathlib import Path

from memlog import doctor, paths, refresh, settings
from memlog.events import parse_event
from memlog.health import Health
from memlog.plugin import Manifest
from memlog.store import Store
from memlog.whitelist import Whitelist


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

    # 关键能力与隐私保护契约必须存在
    for required in (
        "cursor-session",
        "copilot-session",
        "mention_anywhere_sources",
        "whitelist-mentions",
        "requestSourceRetry",
        "atomicWrite",
        "applyFirstSetup(source:",
        "解除「",
        "未勾选也采 @我",
        "完全不记录",
        "只停止记录（保留历史）",
        "p.standardError = out",
    ):
        assert required in src, f"missing required contract in menubar.swift: {required}"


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
    assert json.loads(paths.allow_file("slack").read_text()) == ["C01"]
    assert json.loads(paths.scope_file("slack").read_text()) == {"C01": "all"}
    md = (paths.vault_memlog_dir() / "白名单.md").read_text()
    assert "random-noise" not in md
    assert "C02" not in md

    # 2) 菜单栏专用 whitelist.json 含 C02 且严格标记 deny / allowed=False / new=False
    menu = {i["id"]: i for i in json.loads(paths.whitelist_state().read_text())["slack"]}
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
    assert json.loads(paths.allow_file("slack").read_text()) == ["C01"]

    # 5) 解除拉黑（deny -> off）回到 pending：不进 allow/scope，但重新出现在未记录清单和 Markdown
    wl.set("slack", "C02", "off")
    assert wl.status("slack", "C02") == "pending"
    assert json.loads(paths.allow_file("slack").read_text()) == ["C01"]
    assert json.loads(paths.scope_file("slack").read_text()) == {} or json.loads(paths.scope_file("slack").read_text()) == {"C01": "all"}
    assert "- [ ] random-noise <!-- slack:C02 -->" in (paths.vault_memlog_dir() / "白名单.md").read_text()
    menu2 = {i["id"]: i for i in json.loads(paths.whitelist_state().read_text())["slack"]}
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

    env = {**os.environ, "MEMLOG_HOME": str(home)}

    # 1) 验证 requestSourceRetry 在 state/refresh/ 和目标 .request 文件均不存在时能首次原子写入，且被 refresh.claim 正常认领
    req_file = paths.state_dir() / "refresh" / "slack.request"
    assert not req_file.exists()
    r1 = subprocess.run([str(binary), "--selftest-retry", "slack"], env=env, capture_output=True, text=True)
    assert r1.returncode == 0, f"first retry failed: {r1.stderr}"
    assert req_file.is_file()
    rid1 = refresh.claim("slack")
    assert rid1 and len(rid1) == 32
    assert not req_file.exists()

    # 2) 目标已存在时再次写入也能原子覆盖
    req_file.write_text("old-rid")
    r2 = subprocess.run([str(binary), "--selftest-retry", "slack"], env=env, capture_output=True, text=True)
    assert r2.returncode == 0, f"overwrite retry failed: {r2.stderr}"
    rid2 = refresh.claim("slack")
    assert rid2 and rid2 != "old-rid"

    # 3) 真实序列化数据驱动原生界面渲染（主面板 + Slack 范围含已拉黑区展开）
    for spec, fname, extra in (
        ("home", "home.png", []),
        ("scope:slack", "scope-denied.png", ["denied"]),
    ):
        out = home / fname
        r = subprocess.run([str(binary), "--render", spec, str(out), *extra], env=env, capture_output=True, text=True)
        assert r.returncode == 0, f"render {spec} failed: {r.stderr}"
        assert out.is_file() and out.stat().st_size > 1000
