import json
import re
import threading
import urllib.error
import urllib.parse
import urllib.request
from datetime import datetime, timezone

import pytest

from memlog import paths, pause, settings, web_ui
from memlog.cli import main
from memlog.events import parse_event
from memlog.store import Store
from memlog.whitelist import Whitelist


@pytest.fixture
def ui_server(memlog_env):
    """启动绑定随机本机端口的测试 Web UI 服务器，使用隔离的 MEMLOG_HOME / MEMLOG_VAULT。"""
    server = web_ui.create_server(host="127.0.0.1", port=0, auto_port=False, token="test-csrf-token")
    port = server.server_address[1]
    thread = threading.Thread(target=server.serve_forever, kwargs={"poll_interval": 0.05}, daemon=True)
    thread.start()
    base = f"http://127.0.0.1:{port}"
    try:
        yield base, server.csrf_token
    finally:
        server.shutdown()
        server.server_close()
        thread.join(timeout=2)


def _req(url: str, *, method: str = "GET", body: dict | None = None,
         headers: dict[str, str] | None = None) -> tuple[int, dict | str, dict]:
    data = None
    hdrs = dict(headers or {})
    if body is not None:
        data = json.dumps(body).encode("utf-8")
        hdrs.setdefault("Content-Type", "application/json")
    req = urllib.request.Request(url, data=data, headers=hdrs, method=method)
    try:
        with urllib.request.urlopen(req, timeout=5) as resp:
            raw = resp.read().decode("utf-8")
            ctype = resp.headers.get("Content-Type", "")
            parsed = json.loads(raw) if "application/json" in ctype else raw
            return resp.status, parsed, dict(resp.headers)
    except urllib.error.HTTPError as e:
        raw = e.read().decode("utf-8")
        try:
            parsed = json.loads(raw)
        except ValueError:
            parsed = raw
        return e.code, parsed, dict(e.headers)


def test_index_serves_html_with_token_and_csp(ui_server):
    base, token = ui_server
    code, body, headers = _req(f"{base}/")
    assert code == 200
    assert isinstance(body, str)
    assert "<title>memlog 控制台</title>" in body
    m = re.search(r'<meta name="memlog-token" content="([^"]+)">', body)
    assert m and m.group(1) == token
    assert "Content-Security-Policy" in headers
    assert "frame-ancestors 'none'" in headers["Content-Security-Policy"]


def test_status_running_paused_and_offline(ui_server):
    base, token = ui_server
    # 无 status.json -> 核心未运行
    code, data, _ = _req(f"{base}/api/status")
    assert code == 200
    assert data["state"] == "offline"
    assert data["stale"] is True

    # 写入新鲜 status.json -> 运行中
    paths.state_dir().mkdir(parents=True, exist_ok=True)
    now_iso = datetime.now(timezone.utc).isoformat()
    (paths.state_dir() / "status.json").write_text(json.dumps({
        "updated": now_iso,
        "paused": None,
        "recovery": None,
        "sources": [{"name": "slack", "ok": True, "last": now_iso, "today": 5, "error": None,
                     "enabled": True, "state": "ok"}],
        "pending_people": 1,
    }), encoding="utf-8")

    code, data, _ = _req(f"{base}/api/status")
    assert code == 200
    assert data["state"] == "running"
    assert data["stale"] is False
    assert data["pending_people"] == 1

    # 暂停 15m -> 已暂停
    code, data, _ = _req(f"{base}/api/pause", method="POST",
                         body={"duration": "15m"}, headers={"X-Memlog-Token": token})
    assert code == 200 and data["ok"] is True
    assert data["status"]["state"] == "paused"
    assert pause.current() is not None

    # 暂停 forever -> until 为 None
    code, data, _ = _req(f"{base}/api/pause", method="POST",
                         body={"duration": "forever"}, headers={"X-Memlog-Token": token})
    assert code == 200 and data["paused"]["until"] is None

    # 恢复 -> 运行中
    code, data, _ = _req(f"{base}/api/resume", method="POST",
                         body={}, headers={"X-Memlog-Token": token})
    assert code == 200 and data["status"]["state"] == "running"
    assert pause.current() is None


def test_sources_list_and_toggle(ui_server):
    base, token = ui_server
    code, data, _ = _req(f"{base}/api/sources")
    assert code == 200
    names = {s["name"] for s in data["sources"]}
    assert "jira" in names

    # 停用 jira
    code, data, _ = _req(f"{base}/api/sources", method="POST",
                         body={"name": "jira", "enabled": False},
                         headers={"X-Memlog-Token": token})
    assert code == 200 and data["ok"] is True
    assert settings.source_enabled("jira") is False

    # 重新启用 jira
    code, data, _ = _req(f"{base}/api/sources", method="POST",
                         body={"name": "jira", "enabled": True},
                         headers={"X-Memlog-Token": token})
    assert code == 200 and data["ok"] is True
    assert settings.source_enabled("jira") is True

    # 未知来源 -> 404
    code, _, _ = _req(f"{base}/api/sources", method="POST",
                      body={"name": "no-such-plugin", "enabled": True},
                      headers={"X-Memlog-Token": token})
    assert code == 404


def test_whitelist_query_and_mutations(ui_server):
    base, token = ui_server
    store = Store()
    wl = Whitelist(store)
    wl.allowed("slack", {"id": "C001", "name": "alpha-room", "kind": "public"})
    wl.allowed("slack", {"id": "D001", "name": "alex-dm", "kind": "dm"})
    wl.sync()

    # 查询全部
    code, data, _ = _req(f"{base}/api/whitelist?source=slack&state=all")
    assert code == 200
    assert {it["id"] for it in data["items"]} == {"C001", "D001"}

    # 切换 C001 为 related
    code, data, _ = _req(f"{base}/api/whitelist", method="POST",
                         body={"source": "slack", "id": "C001", "state": "related"},
                         headers={"X-Memlog-Token": token})
    assert code == 200 and data["ok"] is True
    assert json.loads(paths.scope_file("slack").read_text(encoding="utf-8")) == {"C001": "related"}

    # 拉黑 D001，默认列表不再展示，deny 筛选可见
    code, _, _ = _req(f"{base}/api/whitelist", method="POST",
                      body={"source": "slack", "id": "D001", "state": "deny"},
                      headers={"X-Memlog-Token": token})
    assert code == 200
    code, data, _ = _req(f"{base}/api/whitelist?source=slack&state=all")
    assert [it["id"] for it in data["items"]] == ["C001"]
    code, data, _ = _req(f"{base}/api/whitelist?source=slack&state=deny")
    assert [it["id"] for it in data["items"]] == ["D001"]

    # 默认全采和 @我 兜底开关
    code, data, _ = _req(f"{base}/api/whitelist", method="POST",
                         body={"source": "slack", "default_all": True},
                         headers={"X-Memlog-Token": token})
    assert code == 200 and settings.default_all("slack") is True

    code, data, _ = _req(f"{base}/api/whitelist", method="POST",
                         body={"source": "slack", "mention_anywhere": False},
                         headers={"X-Memlog-Token": token})
    assert code == 200 and settings.mention_anywhere("slack") is False

    # 关键词过滤
    code, data, _ = _req(f"{base}/api/whitelist?source=slack&state=all&q=alpha")
    assert [it["id"] for it in data["items"]] == ["C001"]


def test_settings_quiet_hours(ui_server):
    base, token = ui_server
    code, data, _ = _req(f"{base}/api/settings")
    assert code == 200
    assert data["quiet_hours"]["enabled"] is False

    code, data, _ = _req(f"{base}/api/settings", method="POST",
                         body={
                             "quiet_hours_enabled": True,
                             "quiet_hours_start": "23:00",
                             "quiet_hours_end": "07:30",
                         },
                         headers={"X-Memlog-Token": token})
    assert code == 200
    q = data["settings"]["quiet_hours"]
    assert (q["enabled"], q["start"], q["end"]) == (True, "23:00", "07:30")
    assert settings.quiet_hours() == {"enabled": True, "start": "23:00", "end": "07:30"}

    # 起止时间相同 -> 400
    code, _, _ = _req(f"{base}/api/settings", method="POST",
                      body={"quiet_hours_start": "09:00", "quiet_hours_end": "09:00"},
                      headers={"X-Memlog-Token": token})
    assert code == 400


def test_search_and_context(ui_server):
    base, _ = ui_server
    store = Store()
    conv = {"id": "C_DEMO", "name": "demo-channel", "kind": "public"}
    for idx, text in enumerate(["first sample message", "needle alpha keyword", "follow up note"], start=1):
        store.upsert(parse_event({
            "id": f"ev-{idx}",
            "conversation": conv,
            "ts": f"2026-12-01T0{idx}:00:00+00:00",
            "actor": {"id": "U_DEMO", "name": "Demo User"},
            "text": text,
        }, source="slack"))

    q = urllib.parse.urlencode({"q": "needle", "source": "slack"})
    code, data, _ = _req(f"{base}/api/search?{q}")
    assert code == 200
    assert any(h["id"] == "ev-2" for h in data["hits"])

    ctx_q = urllib.parse.urlencode({"source": "slack", "id": "ev-2", "radius": "1"})
    code, ctx, _ = _req(f"{base}/api/context?{ctx_q}")
    assert code == 200
    assert ctx["found"] is True
    assert [e["id"] for e in ctx["events"]] == ["ev-1", "ev-2", "ev-3"]

    miss_q = urllib.parse.urlencode({"source": "slack", "id": "missing-id"})
    code, miss, _ = _req(f"{base}/api/context?{miss_q}")
    assert code == 200
    assert miss["found"] is False
    assert miss["events"] == []


def test_csrf_and_origin_protection(ui_server):
    base, token = ui_server
    # 缺失 token -> 403
    code, data, _ = _req(f"{base}/api/pause", method="POST", body={"duration": "15m"})
    assert code == 403 and data["error"] == "invalid_csrf_token"

    # 错误 token -> 403
    code, data, _ = _req(f"{base}/api/resume", method="POST", body={},
                         headers={"X-Memlog-Token": "wrong-token"})
    assert code == 403 and data["error"] == "invalid_csrf_token"

    # 非本机 Origin -> 403
    code, data, _ = _req(f"{base}/api/resume", method="POST", body={},
                         headers={"X-Memlog-Token": token, "Origin": "https://evil.example"})
    assert code == 403 and data["error"] == "forbidden_origin"

    # 非本机 Host -> 403
    code, data, _ = _req(f"{base}/api/status", headers={"Host": "evil.example"})
    assert code == 403 and data["error"] == "forbidden_host"

    # 缺失 Host 头 -> 403
    import http.client
    parsed = urllib.parse.urlparse(base)
    conn = http.client.HTTPConnection(parsed.hostname, parsed.port, timeout=5)
    conn.putrequest("GET", "/api/status", skip_host=True)
    conn.endheaders()
    resp = conn.getresponse()
    body = json.loads(resp.read().decode("utf-8"))
    conn.close()
    assert resp.status == 403 and body["error"] == "forbidden_host"

    # Origin: null -> 403
    code, data, _ = _req(f"{base}/api/resume", method="POST", body={},
                         headers={"X-Memlog-Token": token, "Origin": "null"})
    assert code == 403 and data["error"] == "forbidden_origin"

    # chunked POST 无 Content-Length -> 411
    conn = http.client.HTTPConnection(parsed.hostname, parsed.port, timeout=5)
    conn.putrequest("POST", "/api/resume")
    conn.putheader("X-Memlog-Token", token)
    conn.putheader("Transfer-Encoding", "chunked")
    conn.endheaders()
    resp = conn.getresponse()
    body = json.loads(resp.read().decode("utf-8"))
    conn.close()
    assert resp.status == 411 and body["error"] == "chunked_not_supported"


def test_search_and_context_db_error_returns_503(ui_server, monkeypatch):
    import sqlite3
    base, _ = ui_server

    def boom():
        raise sqlite3.OperationalError("simulated lock")

    monkeypatch.setattr(web_ui, "open_readonly", boom)
    code, data, _ = _req(f"{base}/api/search?q=demo")
    assert code == 503 and data["error"] == "database_unavailable"

    code, data, _ = _req(f"{base}/api/context?source=slack&id=ev-1")
    assert code == 503 and data["error"] == "database_unavailable"


def test_refresh_endpoint_requests_poll_sources(ui_server):
    base, token = ui_server
    code, data, _ = _req(f"{base}/api/refresh", method="POST",
                         body={"source": "claude-session"}, headers={"X-Memlog-Token": token})
    assert code == 200 and data["ok"] is True
    assert (paths.state_dir() / "refresh" / "claude-session.request").exists()


def test_cli_ui_dispatches(memlog_env, monkeypatch):
    called = {}

    def fake_serve(host=web_ui.DEFAULT_HOST, port=web_ui.DEFAULT_PORT, open_browser=True, window=False):
        called.update(host=host, port=port, open_browser=open_browser)
        return 0

    monkeypatch.setattr(web_ui, "serve", fake_serve)
    assert main(["ui", "--port", "19999", "--no-open"]) == 0
    assert called == {"host": "127.0.0.1", "port": 19999, "open_browser": False}
