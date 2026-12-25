"""Windows 跨平台兼容单元测试（全部使用虚构数据，可在 macOS 上通过 monkeypatch 验证）。"""
from __future__ import annotations

import importlib.util
import json
import os
import signal
import socket
import sqlite3
import subprocess
import sys
import threading
from datetime import datetime, timezone
from pathlib import Path
from types import SimpleNamespace
from xml.etree import ElementTree

import numpy as np
import pytest

from memlog import agents, audit, config, deja_bridge, doctor, filters, fsutil, notify, ocr, paths, refresh, wiring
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
    # 正斜杠：Git Bash / PowerShell / cmd 都认；这个路径不存在，换不了 8.3 短路径，退回加引号
    assert cmd.startswith('"C:/Demo App/.venv/Scripts/python.exe"')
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
    monkeypatch.setattr(slack_api, "SLACK_DIR", str(tmp_path / "no-slack"))   # 没有 Slack 桌面端文件
    monkeypatch.delenv("MEMLOG_STATE_DIR", raising=False)
    monkeypatch.delenv("MEMLOG_SLACK_COOKIE", raising=False)
    monkeypatch.delenv("MEMLOG_SLACK_TOKENS", raising=False)
    monkeypatch.delenv("MEMLOG_SLACK_TOKEN", raising=False)

    try:
        slack_api.d_cookie()
    except slack_api.AuthError as e:
        assert "MEMLOG_SLACK_COOKIE" in str(e)       # 读不到就提示手动设置
    else:
        raise AssertionError("expected AuthError on win32 without cookie")

    monkeypatch.setenv("MEMLOG_SLACK_COOKIE", "fake-cookie")
    monkeypatch.setenv("MEMLOG_SLACK_TOKENS", "xoxc-fake-1, xoxc-fake-2")
    assert slack_api.d_cookie() == "fake-cookie"
    assert slack_api.workspace_tokens("fake-cookie") == ["xoxc-fake-1", "xoxc-fake-2"]


def _fake_schtasks(monkeypatch, tmp_path, fail: str | None = None):
    from memlog import cli

    monkeypatch.setenv("MEMLOG_HOME", str(tmp_path / "home dir"))
    monkeypatch.setenv("USERDOMAIN", "DEMO")
    monkeypatch.setenv("USERNAME", "tester & co")
    monkeypatch.setattr(cli, "sys", _win_sys(r"C:\中文 目录\.venv\Scripts\python.exe"))
    calls, xml = [], []

    def run(cmd, **kw):
        calls.append(cmd)
        if "/XML" in cmd:
            xml.append(Path(cmd[cmd.index("/XML") + 1]).read_text(encoding="utf-16"))
        bad = cmd[1] == fail
        return SimpleNamespace(returncode=int(bad), stdout=b"", stderr="拒绝访问。".encode() if bad else b"")

    monkeypatch.setattr(cli.subprocess, "run", run)
    return cli, calls, xml


def test_install_service_registers_per_user_logon_task_and_starts_it(monkeypatch, tmp_path):
    cli, calls, xml = _fake_schtasks(monkeypatch, tmp_path)
    assert cli.install_service() == 0
    assert [c[1] for c in calls] == ["/End", "/Create", "/Run"]
    root = ElementTree.fromstring(xml[0].split("?>", 1)[1])
    ns = {"t": "http://schemas.microsoft.com/windows/2004/02/mit/task"}
    assert root.findtext(".//t:LogonTrigger/t:UserId", namespaces=ns) == "DEMO\\tester & co"   # 只限自己登录：不要管理员
    assert root.findtext(".//t:ExecutionTimeLimit", namespaces=ns) == "PT0S"
    assert root.findtext(".//t:DisallowStartIfOnBatteries", namespaces=ns) == "false"
    assert "中文 目录" in root.findtext(".//t:Command", namespaces=ns)
    args = root.findtext(".//t:Arguments", namespaces=ns)
    assert args.startswith("-m memlog.cli run --log ") and '"' in args and "core.log" in args    # 带空格的日志路径加了引号
    assert not (tmp_path / "home dir" / "state" / "memlog-core.xml").exists()


def test_install_service_reports_failure(monkeypatch, tmp_path, capsys):
    cli, calls, _ = _fake_schtasks(monkeypatch, tmp_path, fail="/Create")
    assert cli.install_service() == 1
    out = capsys.readouterr().out
    assert "拒绝访问" in out and "installed" not in out
    assert "/Run" not in [c[1] for c in calls]


def test_hook_command_uses_short_path_when_it_has_spaces(monkeypatch):
    monkeypatch.setattr(wiring, "sys", _win_sys())
    monkeypatch.setattr(wiring, "_short_path", lambda v: v.replace("Demo App", "DEMOAP~1"))
    cmd = wiring.hook_command("prompt", r"C:\Demo App\.venv\Scripts\python.exe")
    assert cmd == "C:/DEMOAP~1/.venv/Scripts/python.exe -I -m memlog.hook prompt"


def test_hook_reads_and_writes_utf8_whatever_the_locale(tmp_path):
    env = {**os.environ, "PYTHONIOENCODING": "gbk", "MEMLOG_HOME": str(tmp_path)}
    code = ("import sys\nfrom memlog import hook\n"
            "hook.build = lambda event, p: ('原文：' + p['prompt'], ['DEMO-1'])\n"
            "sys.exit(hook.main(['prompt']))")
    r = subprocess.run([sys.executable, "-c", code], env=env, capture_output=True, cwd=paths.REPO,
                       input=json.dumps({"prompt": "看下 DEMO-1 的进度"}, ensure_ascii=False).encode("utf-8"))
    out = json.loads(r.stdout.decode("utf-8"))
    assert out["hookSpecificOutput"]["additionalContext"] == "原文：看下 DEMO-1 的进度"


def test_replace_and_unlink_retry_only_on_windows(monkeypatch, tmp_path):
    src, dst = tmp_path / "a", tmp_path / "b"
    real, left = os.replace, [2]

    def flaky(a, b):
        if left[0]:
            left[0] -= 1
            raise PermissionError(13, "in use")
        real(a, b)

    monkeypatch.setattr(fsutil.os, "replace", flaky)
    monkeypatch.setattr(fsutil.time, "sleep", lambda s: None)
    src.write_text("x", encoding="utf-8")
    monkeypatch.setattr(fsutil, "sys", _win_sys())
    fsutil.replace_file(src, dst)
    assert dst.read_text(encoding="utf-8") == "x"

    left[0] = 1
    monkeypatch.setattr(fsutil, "sys", SimpleNamespace(platform="darwin"))
    with pytest.raises(PermissionError):
        fsutil.replace_file(dst, src)
    assert left[0] == 0


def test_core_survives_locked_heartbeat_and_request(monkeypatch, tmp_path):
    def locked(*a, **kw):
        raise PermissionError(13, "in use")

    monkeypatch.setenv("MEMLOG_HOME", str(tmp_path))
    monkeypatch.setattr(refresh, "sys", _win_sys())
    rid = refresh.request("demo-src")
    with monkeypatch.context() as m:
        m.setattr(refresh, "replace_file", locked)
        m.setattr(refresh, "unlink_file", locked)
        refresh.beat([])                                # 不抛异常
        assert refresh.claim("demo-src") is None        # 删不掉就先不认领，免得同一张请求跑两遍
    assert refresh.claim("demo-src") == rid


def test_path_helpers(monkeypatch):
    monkeypatch.setattr(fsutil, "sys", SimpleNamespace(platform="darwin"))
    assert fsutil.long_path("/work/demo") == "/work/demo" and fsutil.no_window() == {}
    monkeypatch.setattr(fsutil, "sys", _win_sys())
    assert fsutil.long_path(r"C:\work\demo").startswith("\\\\?\\C:")
    assert fsutil.normalize_cwd("c:/work/demo") == fsutil.normalize_cwd("c:\\work\\demo\\") == r"C:\work\demo"
    assert fsutil.normalize_cwd("d:/") == "D:\\"
    assert fsutil.normalize_cwd("/Users/x/demo") == "/Users/x/demo" and fsutil.normalize_cwd("") == ""


def test_config_with_bom_and_backslash_project_exclusion(monkeypatch, tmp_path):
    monkeypatch.setenv("MEMLOG_HOME", str(tmp_path))
    (tmp_path / "config.toml").write_text('[refs]\nprefixes = ["DEMO"]\n', encoding="utf-8-sig")
    assert config.load()["refs"]["prefixes"] == ["DEMO"]
    parent, repo = paths.REPO.parent.name, paths.REPO.name
    assert filters.session_project_excluded(f"C:\\code\\{parent}\\{repo}")
    assert not filters.session_project_excluded("C:\\code\\other-app")


@pytest.mark.skipif(sys.platform != "win32", reason="Windows MAX_PATH")
def test_claude_session_reads_paths_over_260_chars(tmp_path):
    root = tmp_path / "projects"
    folder = root / ("C--work-" + "x" * 180)
    path = str(folder / f"{'a' * 60}.jsonl")
    assert len(path) > 260
    os.makedirs(fsutil.long_path(folder))
    line = {"type": "user", "uuid": "u1", "sessionId": "s1", "cwd": r"C:\work\demo",
            "timestamp": datetime.now(timezone.utc).isoformat(), "message": {"content": "虚构的提问"}}
    with open(fsutil.long_path(path), "w", encoding="utf-8") as f:
        f.write(json.dumps(line, ensure_ascii=False) + "\n")
    env = {**os.environ, "MEMLOG_CLAUDE_ROOT": str(root), "MEMLOG_CURSOR": "null", "PYTHONUTF8": "1"}
    r = subprocess.run([sys.executable, str(paths.REPO / "plugins/claude-session/plugin.py")], env=env,
                       capture_output=True, text=True, encoding="utf-8")
    msgs = [json.loads(x) for x in r.stdout.splitlines()]
    assert r.returncode == 0, r.stderr
    assert [m["event"]["text"] for m in msgs if m["type"] == "event"] == ["虚构的提问"]
    assert list(msgs[-1]["value"]["files"]) == [path]          # 游标里还是普通路径


def test_vector_rebuild_when_other_process_maps_old_files(monkeypatch, tmp_path):
    from memlog import vector_index as vi

    db = sqlite3.connect(tmp_path / "t.db")
    db.executescript("create table events(source text, id text);"
                     "create table embeddings(source text, id text, model text, vector blob);")
    vi.ensure_log(db)
    for i, vec in enumerate(([1, 0], [0, 1])):
        db.execute("insert into events values ('demo', ?)", (str(i),))
        db.execute("insert into embeddings values ('demo', ?, 'm', ?)", (str(i), np.array(vec, dtype=np.float32).tobytes()))
    db.commit()
    index = vi.VectorIndex(db, "m", tmp_path)
    index.refresh()
    real = vi.replace_file

    old_files = {index.vec_path, index.ids_path}

    def mapped(tmp, path, *a):
        if path in old_files:
            raise PermissionError(13, "mapped")
        real(tmp, path)

    with monkeypatch.context() as m:
        m.setattr(vi, "sys", _win_sys())
        m.setattr(vi, "replace_file", mapped)
        index.rebuild()
    reader = vi.VectorIndex(db, "m", tmp_path)                 # 另一个进程按 .json 找到新文件
    assert reader.top(np.array([0, 1], dtype=np.float32), [1, 2], 1, 0.5) == [(2, 1.0)]
    assert ".g" in reader.vec_path.name
    vi._close_cached()
    monkeypatch.setattr(vi, "sys", _win_sys())
    index.rebuild()                                            # 不再被占用：换回固定名字并清掉旧文件
    assert sorted(p.name for p in tmp_path.glob("m*.*")) == ["m.ids", "m.json", "m.lock", "m.vec"]


def test_web_ui_second_instance_moves_to_next_port():
    from memlog import web_ui

    first = web_ui.create_server(port=0)
    port = first.server_address[1]
    try:
        with pytest.raises(OSError):
            web_ui.create_server(port=port, auto_port=False)
    finally:
        first.server_close()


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


def test_cursor_cwd_falls_back_to_header_and_is_normalized():
    cursor = _load_plugin("plugins/cursor-session/plugin.py", "cursor_header_test")
    header = {"name": "虚构会话", "workspaceIdentifier": {"uri": {"fsPath": "c:\\work\\demo-app"}}}
    assert cursor._extract_meta({"name": ""}, header, "", {}) == (r"C:\work\demo-app", "", "虚构会话")
    assert cursor._extract_meta(None, None, "ws1", {"ws1": "d:/repos/sample"})[0] == r"D:\repos\sample"
    assert cursor._extract_meta(None, None, "ws1", {"ws1": "/Users/x/demo"})[0] == "/Users/x/demo"


def test_slack_expired_token_is_reported(monkeypatch, capsys):
    monkeypatch.syspath_prepend(str(paths.REPO / "plugins/slack"))
    slack = _load_plugin("plugins/slack/plugin.py", "slack_expired_test")

    def fail(message):
        def run():
            raise RuntimeError(message)
        return run

    monkeypatch.setattr(slack, "run", fail("users.conversations: invalid_auth"))
    with pytest.raises(SystemExit):
        slack.main()
    assert "登录失效（invalid_auth）" in json.loads(capsys.readouterr().out)["message"]
    monkeypatch.setattr(slack, "run", fail("users.conversations: fatal_error"))
    with pytest.raises(RuntimeError):
        slack.main()


def _load_win_cookie():
    return _load_plugin("plugins/slack/win_cookie.py", "win_cookie_test")


def test_win_cookie_decode_formats():
    import base64

    wc = _load_win_cookie()
    assert wc.strip_key_prefix(base64.b64encode(b"DPAPI" + b"raw-key").decode()) == b"raw-key"
    with pytest.raises(wc.CookieError):
        wc.strip_key_prefix(base64.b64encode(b"nope-raw-key").decode())

    v10, host_hash = b"v10" + b"n" * 12 + b"body", b"\xff" * 32
    # 值是 URL 编码存的：不还原的话发请求时会编码两次
    assert wc.decode_cookie(v10, b"k", 23, lambda *a: b"xoxd-a%2Fb", None) == "xoxd-a/b"
    assert wc.decode_cookie(v10, b"k", 24, lambda *a: host_hash + b"xoxd-a%2Fb", None) == "xoxd-a/b"
    assert wc.decode_cookie(b"\x01\x02old", b"k", 23, None, lambda b: b"xoxd-old") == "xoxd-old"
    with pytest.raises(wc.CookieError, match="v20"):
        wc.decode_cookie(b"v20" + b"n" * 12 + b"body", b"k", 24, None, None)
    with pytest.raises(wc.CookieError):                       # 格式变了要报清楚，不能崩
        wc.decode_cookie(v10, b"k", 23, lambda *a: host_hash, None)


@pytest.mark.skipif(sys.platform != "win32", reason="DPAPI / CNG 仅 Windows")
def test_win_cookie_reads_a_synthetic_slack_profile(monkeypatch, tmp_path):
    """用虚构主密钥 + 虚构 cookie 造一个 Slack 目录，走完 Local State → DPAPI → AES-GCM → 缓存。"""
    AESGCM = pytest.importorskip("cryptography.hazmat.primitives.ciphers.aead").AESGCM
    import base64

    wc = _load_win_cookie()
    slack = tmp_path / "Slack"
    (slack / "Network").mkdir(parents=True)
    key, nonce = b"k" * 32, b"n" * 12
    local_state = {"os_crypt": {"encrypted_key": base64.b64encode(b"DPAPI" + wc.dpapi_protect(key)).decode()}}
    (slack / "Local State").write_text(json.dumps(local_state), encoding="utf-8")
    db = sqlite3.connect(slack / "Network" / "Cookies")
    db.execute("create table cookies(host_key text, name text, encrypted_value blob)")
    blob = b"v10" + nonce + AESGCM(key).encrypt(nonce, b"\xff" * 32 + b"xoxd-fic%2Ftional", None)
    db.execute("insert into cookies values ('.slack.com', 'd', ?)", (blob,))
    db.execute("insert into cookies values ('.slack.com', 'x', ?)", (b"v10" + nonce + b"other",))
    db.execute("create table meta(key text, value text)")
    db.execute("insert into meta values ('version', '24')")
    db.commit()
    db.close()

    assert wc.read_cookie(slack) == "xoxd-fic/tional"
    broken = bytearray(blob)
    broken[-1] ^= 1
    with pytest.raises(wc.CookieError):
        wc.aesgcm_decrypt(key, nonce, bytes(broken[15:]))

    slack_api = _load_plugin("plugins/slack/slack_api.py", "slack_api_cookie_test")
    # _win_d_cookie 按名字 import win_cookie：固定成同一个模块对象，下面才能替换 read_cookie
    monkeypatch.setitem(sys.modules, "win_cookie", wc)
    monkeypatch.setattr(slack_api, "SLACK_DIR", str(slack))
    monkeypatch.setenv("MEMLOG_HOME", str(tmp_path / "home"))
    monkeypatch.setenv("MEMLOG_STATE_DIR", str(tmp_path / "state"))
    monkeypatch.delenv("MEMLOG_SLACK_COOKIE", raising=False)
    assert slack_api.d_cookie() == "xoxd-fic/tional"
    cache = tmp_path / "state" / "slack" / "cookie.bin"
    assert cache.is_file() and b"xoxd" not in cache.read_bytes()       # 落盘的是 DPAPI 密文

    def locked(*a, **kw):
        raise wc.CookieLocked("in use")

    monkeypatch.setattr(wc, "read_cookie", locked)
    assert slack_api.d_cookie() == "xoxd-fic/tional"                    # Slack 开着：用缓存
    cache.unlink()
    with pytest.raises(slack_api.AuthError, match="退出 Slack"):
        slack_api.d_cookie()


def test_slow_cpu_backfill_makes_progress_with_smaller_batches(monkeypatch, tmp_path):
    from memlog import vector
    from memlog.events import parse_event
    from memlog.store import Store

    monkeypatch.setenv("MEMLOG_HOME", str(tmp_path))
    monkeypatch.setattr(vector, "_batch_limit", {})
    monkeypatch.setattr(vector, "SLOW_BATCH", -1.0)              # 每一批都算慢
    sizes = []

    def slow_embed(texts, model=None, timeout=5.0, url=None):
        if timeout < 30:
            return []                                           # 原来的 5 秒超时：整批作废，永远没有进展
        sizes.append(len(texts))
        return [np.ones(4, dtype=np.float32) for _ in texts]

    monkeypatch.setattr(vector, "embed", slow_embed)
    store = Store()
    try:
        for i in range(12):
            store.upsert(parse_event({
                "id": f"e{i}", "conversation": {"id": "c", "name": "虚构会话", "kind": "public"},
                "ts": "2026-01-01T00:00:00+00:00", "actor": {"id": "u", "name": "Demo", "is_me": False},
                "text": f"虚构消息 {i}", "capture": "api"}, source="demo"))
        assert vector.maintain_embeddings(store, batch=8, busy=lambda: False) == 12
        assert sizes == [8, 4]
        assert vector._batch_limit[vector.DEFAULT_MODEL] == 2    # 下一轮接着用小批
    finally:
        store.close_all()
