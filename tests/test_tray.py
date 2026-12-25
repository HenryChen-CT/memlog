import struct
import subprocess
import sys

import pytest

from memlog import app_window, pause, refresh, tray, web_ui
from memlog.cli import main

win_only = pytest.mark.skipif(sys.platform != "win32", reason="Win32 API")


def _source(name="slack", **kw):
    return {"name": name, "label": name.title(), "enabled": True, "state": "ok", "today": 3, "last": None,
            "kind": "poll", **kw}


def _flat(menu):
    for item in menu:
        if item is None:
            continue
        if isinstance(item[0], list):
            yield from _flat(item[0])
        else:
            yield item


def _ids(menu):
    return {item[0] for item in _flat(menu)}


# ---- 应用窗口 ----

def test_window_command_uses_own_profile(memlog_env):
    cmd = app_window.window_command("browser", "http://127.0.0.1:1", (500, 600), (10, 20))
    assert cmd[:2] == ["browser", "--app=http://127.0.0.1:1"]
    assert "--window-size=500,600" in cmd and "--window-position=10,20" in cmd
    assert any(a.startswith("--user-data-dir=") and str(memlog_env[0]) in a for a in cmd)


def test_find_browser_honours_override(tmp_path, monkeypatch):
    exe = tmp_path / "my browser.exe"
    exe.write_bytes(b"")
    monkeypatch.setenv("MEMLOG_BROWSER", str(exe))
    assert app_window.find_browser() == str(exe)
    monkeypatch.setenv("MEMLOG_BROWSER", str(tmp_path / "missing.exe"))
    assert app_window.find_browser() is None


@pytest.mark.parametrize("browser", [None, "broken"])
def test_open_window_falls_back_to_default_browser(memlog_env, monkeypatch, browser):
    opened = []

    def refuse(*a, **kw):
        raise OSError("cannot start")

    monkeypatch.setattr(app_window, "find_browser", lambda: browser)
    monkeypatch.setattr(app_window.subprocess, "Popen", refuse)
    monkeypatch.setattr(app_window.webbrowser, "open", opened.append)
    assert app_window.open_window("http://127.0.0.1:1") is None
    assert opened == ["http://127.0.0.1:1"]


def test_ui_window_flag_reaches_serve(monkeypatch):
    seen = {}
    monkeypatch.setattr(web_ui, "serve", lambda **kw: seen.update(kw) or 0)
    assert main(["ui", "--window"]) == 0
    assert seen["window"] is True and seen["open_browser"] is True


# ---- 菜单与状态 ----

def test_menu_switches_between_pause_and_resume():
    running = _ids(tray.build_menu({"state": "running", "label": "运行中", "paused": None}, [_source()], False))
    assert {tray.CMD_PAUSE_15, tray.CMD_PAUSE_60, tray.CMD_PAUSE_FOREVER} <= running
    assert tray.CMD_RESUME not in running
    paused = _ids(tray.build_menu({"state": "paused", "label": "已暂停", "paused": {"until": None}}, [], False))
    assert tray.CMD_RESUME in paused and tray.CMD_PAUSE_15 not in paused


def test_menu_lists_only_enabled_sources_and_autostart_check():
    menu = tray.build_menu({"label": "运行中"}, [_source("slack"), _source("jira", enabled=False)], True)
    texts = [text for _, text, _ in _flat(menu)]
    assert any(t.startswith("Slack") for t in texts) and not any(t.startswith("Jira") for t in texts)
    assert next(checked for cmd, _, checked in _flat(menu) if cmd == tray.CMD_AUTOSTART) is True


def test_icon_state_marks_source_errors_but_not_while_paused():
    bad = [_source(state="error")]
    assert tray.icon_state({"state": "running"}, bad) == "error"
    assert tray.icon_state({"state": "running"}, [_source(state="error", enabled=False)]) == "running"
    assert tray.icon_state({"state": "paused"}, bad) == "paused"
    assert tray.icon_state({"state": "whatever"}, []) == "offline"


def test_tooltip_fits_win32_limit():
    many = [_source(f"source-{i}", state="error") for i in range(40)]
    assert len(tray.tooltip({"label": "运行中"}, many)) <= 127
    assert "今日 3 条" in tray.tooltip({"label": "运行中"}, [_source(), _source("jira", enabled=False)])


def test_request_refresh_skips_disabled_and_non_poll(memlog_env, monkeypatch):
    asked = []
    monkeypatch.setattr(refresh, "request", lambda name, quick=False: asked.append((name, quick)))
    tray.request_refresh([_source("slack"), _source("jira", enabled=False), _source("qq", kind="stream")])
    assert asked == [("slack", False)]


def test_icon_bits_layout():
    bits = tray.icon_bits((10, 20, 30))
    size = tray.ICON_SIZE
    assert struct.unpack_from("<Iii", bits) == (40, size, size * 2)
    assert len(bits) == 40 + size * size * 4 + 4 * size
    assert bits[40 + 3] == 0                                     # 圆角外透明
    middle = 40 + (size // 2 * size + 3) * 4
    assert tuple(bits[middle:middle + 4]) == (30, 20, 10, 255)   # BGRA 底色


@pytest.mark.parametrize("scale", [1.0, 1.5, 2.0])
def test_panel_sits_in_bottom_right_of_work_area(scale):
    area = tuple(round(v * scale) for v in (0, 0, 1920, 1040))
    (w, h), (x, y) = tray.panel_position(area, scale)
    assert (w, h) == tray.PANEL_SIZE
    assert (x + w, y + h) == (1920 - tray.PANEL_MARGIN, 1040 - tray.PANEL_MARGIN)


def test_panel_shrinks_on_small_screen():
    (w, h), (x, y) = tray.panel_position((0, 0, 500, 400), 1.0)
    assert x >= 0 and y >= 0 and w <= 500 and h <= 400


@pytest.mark.parametrize("platform", ["darwin", "linux"])
def test_tray_points_elsewhere_on_other_platforms(monkeypatch, capsys, platform):
    monkeypatch.setattr(sys, "platform", platform)
    for args in ([], ["--install"], ["--uninstall"]):
        assert main(["tray", *args]) == 1
        assert "memlog ui --window" in capsys.readouterr().out


# ---- Win32 ----

@win_only
def test_autostart_round_trip(monkeypatch):
    import winreg
    key = r"Software\memlog-pytest"
    monkeypatch.setattr(tray, "RUN_KEY", key)
    try:
        assert tray.autostart_enabled() is False
        tray.set_autostart(True)
        assert tray.autostart_enabled() is True
        with winreg.OpenKey(winreg.HKEY_CURRENT_USER, key) as k:
            assert winreg.QueryValueEx(k, tray.RUN_VALUE)[0] == subprocess.list2cmdline(tray.launch_command())
        tray.set_autostart(False)
        tray.set_autostart(False)                                # 没有时再关一次不报错
        assert tray.autostart_enabled() is False
    finally:
        winreg.DeleteKey(winreg.HKEY_CURRENT_USER, key)


@win_only
def test_win32_accepts_icons_and_menu():
    win = tray._Win32()
    t = tray._Tray(win, "http://127.0.0.1:1")
    assert all(t._icon(state) for state in tray.COLORS)
    items = tray.build_menu({"label": "运行中"}, [_source()], True)
    menu = t._make_menu(items)
    assert win.user32.GetMenuItemCount(win.ctypes.c_void_p(menu)) == len(items)
    assert win.user32.DestroyMenu(menu)


@win_only
def test_menu_commands_change_state(memlog_env, monkeypatch):
    t = tray._Tray(tray._Win32(), "http://127.0.0.1:1")
    monkeypatch.setattr(t, "update_icon", lambda: None)
    t.handle(tray.CMD_PAUSE_15, [])
    assert pause.current()["until"]
    t.handle(tray.CMD_RESUME, [])
    assert pause.current() is None
    t.handle(tray.CMD_PAUSE_FOREVER, [])
    assert pause.current()["until"] is None
