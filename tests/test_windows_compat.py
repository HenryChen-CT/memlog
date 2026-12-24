"""Windows 跨平台兼容单元测试（全部使用虚构数据，可在 macOS 上通过 monkeypatch 验证）。"""
from __future__ import annotations

import importlib.util
import signal
import socket
import threading
from pathlib import Path
from types import SimpleNamespace

from memlog import agents, audit, deja_bridge, doctor, notify, ocr, paths, refresh, wiring
from memlog.supervisor import Supervisor


def _load_plugin(rel_path: str, mod_name: str):
    path = Path(__file__).resolve().parents[1] / rel_path
    spec = importlib.util.spec_from_file_location(mod_name, path)
    assert spec and spec.loader
    mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)
    return mod


def _win_sys(executable: str = r"C:\Demo App\.venv\Scripts\python.exe"):
    return SimpleNamespace(platform="win32", executable=executable)


def test_paths_windows_default_and_env_override(monkeypatch, tmp_path):
    monkeypatch.setattr(paths, "sys", _win_sys())
    monkeypatch.delenv("MEMLOG_HOME", raising=False)
    monkeypatch.setenv("LOCALAPPDATA", str(tmp_path / "LocalAppData"))
    assert paths.home() == Path(tmp_path / "LocalAppData") / "memlog"

    monkeypatch.delenv("LOCALAPPDATA", raising=False)
    monkeypatch.setattr(Path, "home", classmethod(lambda cls: tmp_path / "UserHome"))
    assert paths.home() == tmp_path / "UserHome" / "AppData" / "Local" / "memlog"

    custom = tmp_path / "CustomHome"
    monkeypatch.setenv("MEMLOG_HOME", str(custom))
    assert paths.home() == custom


def test_notify_and_agents_noop_off_darwin(monkeypatch):
    calls = []
    monkeypatch.setattr(notify, "sys", _win_sys())
    monkeypatch.setattr(notify.subprocess, "run", lambda *a, **kw: calls.append(a))
    notify.notify("t", "m")
    assert calls == []

    monkeypatch.setattr(agents, "sys", _win_sys())
    monkeypatch.setattr(agents.subprocess, "run", lambda *a, **kw: calls.append(a))
    agents.Sensors().stop()
    agents.Sensors().start()
    assert calls == []


def test_deja_bridge_and_ocr_graceful_degrade(monkeypatch, tmp_path):
    monkeypatch.delattr(socket, "AF_UNIX", raising=False)
    stop = threading.Event()
    assert deja_bridge.query_bridge("demo") is None
    deja_bridge.serve(str(tmp_path / "deja.sock"), None, stop)  # type: ignore[arg-type]

    try:
        audit.latest_snapshot("qq", "snapshot")
    except RuntimeError as e:
        assert "not supported" in str(e)
    else:
        raise AssertionError("expected RuntimeError when AF_UNIX is unavailable")

    helper = tmp_path / "memlog-image-ocr"
    helper.write_text("#!/bin/sh\n", encoding="utf-8")
    monkeypatch.setattr(ocr, "sys", _win_sys())
    client = ocr.VisionOcrClient(helper=helper)
    assert client.disabled is True
    assert client.ocr_bytes(b"fake-png") is None


def test_refresh_nudge_returns_false_without_sigusr1(monkeypatch, tmp_path):
    monkeypatch.setenv("MEMLOG_HOME", str(tmp_path))
    monkeypatch.delattr(signal, "SIGUSR1", raising=False)
    refresh.beat(["slack"], wake=True)
    assert refresh.nudge() is False


def test_doctor_check_core_non_darwin(monkeypatch, tmp_path):
    monkeypatch.setenv("MEMLOG_HOME", str(tmp_path))
    monkeypatch.setattr(doctor, "sys", _win_sys())

    chk = doctor.check_core()
    assert chk.status == doctor.FAIL
    assert "memlog run" in chk.detail

    refresh.beat([], wake=False)
    chk_ok = doctor.check_core()
    assert chk_ok.status == doctor.OK
    assert "运行中" in chk_ok.detail


def test_wiring_windows_bin_and_hook_command(monkeypatch):
    monkeypatch.setattr(wiring, "sys", _win_sys(r"C:\Demo App\.venv\Scripts\python.exe"))
    assert wiring.memlog_bin().endswith("memlog.exe")
    cmd = wiring.hook_command("session-start", r"C:\Demo App\.venv\Scripts\python.exe")
    assert cmd.startswith('"C:\\Demo App\\.venv\\Scripts\\python.exe"')
    assert cmd.endswith("-I -m memlog.hook session-start")


def test_supervisor_windows_loop_stops_cleanly(monkeypatch, tmp_path):
    monkeypatch.setenv("MEMLOG_HOME", str(tmp_path))
    monkeypatch.setattr("memlog.supervisor.sys", _win_sys())
    monkeypatch.setattr("memlog.supervisor.serve_deja", lambda *a, **kw: None)
    sup = Supervisor()
    ticks = []

    def fake_tick():
        ticks.append(1)
        sup.stopping.set()

    monkeypatch.setattr(sup, "tick", fake_tick)
    monkeypatch.setattr(sup.deja, "recall", lambda *a, **kw: "")
    monkeypatch.setattr(sup, "_housekeeping_loop", lambda: None)
    sup.run()
    assert len(ticks) == 1


def test_cursor_and_copilot_windows_paths(monkeypatch, tmp_path):
    cursor = _load_plugin("plugins/cursor-session/plugin.py", "cursor_win_test")
    copilot = _load_plugin("plugins/copilot-session/plugin.py", "copilot_win_test")
    claude = _load_plugin("plugins/claude-session/plugin.py", "claude_win_test")

    appdata = tmp_path / "AppData" / "Roaming"
    monkeypatch.setenv("APPDATA", str(appdata))
    monkeypatch.delenv("MEMLOG_CURSOR_USER_DIR", raising=False)
    monkeypatch.delenv("MEMLOG_CURSOR_DB", raising=False)
    monkeypatch.delenv("MEMLOG_COPILOT_VSCODE_USER_DIR", raising=False)
    monkeypatch.setattr(cursor, "sys", _win_sys())
    monkeypatch.setattr(copilot, "sys", _win_sys())

    assert cursor.default_user_dir() == str(appdata / "Cursor" / "User")
    assert copilot.default_vscode_user_dir() == str(appdata / "Code" / "User")
    assert cursor.uri_to_path("file:///C:/work/demo-app") == "C:/work/demo-app"
    assert copilot.uri_to_path("file:///D:/repos/sample") == "D:/repos/sample"

    assert cursor.unit_of(r"C:\work\demo-app", "s1")["name"] == "work · demo-app"
    assert copilot.unit_of(r"D:\repos\sample", "s2")["name"] == "repos · sample"
    assert claude.unit_of(r"C:\work\demo-app", "s3")["name"] == "work · demo-app"
    assert claude.session_name(r"C:\work\demo-app\.claude\worktrees\DEMO-1", "feat/DEMO-1", "proj") == "demo-app · DEMO-1"


def test_slack_api_windows_env_credentials(monkeypatch, tmp_path):
    slack_api = _load_plugin("plugins/slack/slack_api.py", "slack_api_win_test")
    monkeypatch.setenv("MEMLOG_HOME", str(tmp_path))
    monkeypatch.setattr(slack_api, "sys", _win_sys())
    monkeypatch.delenv("MEMLOG_SLACK_COOKIE", raising=False)
    monkeypatch.delenv("MEMLOG_SLACK_TOKENS", raising=False)
    monkeypatch.delenv("MEMLOG_SLACK_TOKEN", raising=False)

    try:
        slack_api.d_cookie()
    except slack_api.AuthError as e:
        assert "MEMLOG_SLACK_COOKIE" in str(e)
    else:
        raise AssertionError("expected AuthError on win32 without cookie")

    monkeypatch.setenv("MEMLOG_SLACK_COOKIE", "fake-cookie")
    monkeypatch.setenv("MEMLOG_SLACK_TOKENS", "xoxc-fake-1, xoxc-fake-2")
    assert slack_api.d_cookie() == "fake-cookie"
    assert slack_api.workspace_tokens("fake-cookie") == ["xoxc-fake-1", "xoxc-fake-2"]


def test_cli_install_service_windows_sets_utf8_codepage(monkeypatch, tmp_path):
    from memlog import cli

    monkeypatch.setenv("MEMLOG_HOME", str(tmp_path))
    monkeypatch.setattr(cli, "sys", _win_sys(r"C:\中文目录\.venv\Scripts\python.exe"))
    calls = []
    monkeypatch.setattr(cli.subprocess, "run", lambda cmd, **kw: calls.append(cmd))
    cli.install_service()
    launcher = tmp_path / "state" / "run-memlog.cmd"
    content = launcher.read_text(encoding="utf-8")
    assert "chcp 65001 >nul" in content
    assert r"C:\中文目录\.venv\Scripts\python.exe" in content
    assert calls and calls[0][0] == "schtasks"


def test_refresh_utf8_roundtrip_with_chinese_error(monkeypatch, tmp_path):
    monkeypatch.setenv("MEMLOG_HOME", str(tmp_path))
    rid = refresh.request("demo-src")
    assert refresh.claim("demo-src") == rid
    refresh.beat(["demo-src"], wake=False)
    state, _ = refresh.core_state("demo-src")
    assert state == "busy"
    refresh.finish("demo-src", rid, {"ok": False, "error": "模拟中文报错"})
    done = refresh.wait({"demo-src": rid}, timeout=0.5, every=0.05)
    assert done["demo-src"] is not None
    assert done["demo-src"]["error"] == "模拟中文报错"
