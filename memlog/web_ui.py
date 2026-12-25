"""零依赖跨平台本地网页控制台（`memlog ui`）。

纯 Python 标准库（http.server / ThreadingHTTPServer）+ 内嵌单页 HTML/CSS/JS，
无 npm / 构建步骤、无外部 CDN 请求，兼容 Windows / macOS / Linux。

安全边界：
- 默认仅绑定 127.0.0.1（拒绝非本机 Host 或非本机 Origin 的写操作）。
- 每次启动生成随机 CSRF token 注入页面，所有写接口校验 `X-Memlog-Token`。
- 仅暴露只读检索、精确上下文查看和既有本机控制操作，不提供任意文件读写或命令执行。
"""
from __future__ import annotations

import hmac
import ipaddress
import json
import secrets
import signal
import socket
import sqlite3
import sys
import threading
import urllib.parse
import webbrowser
from datetime import datetime, timezone
from http import HTTPStatus
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from typing import Any

from memlog import adaptive, app_window, paths, pause, refresh, settings
from memlog._menubar_bridge import fetch_event_context, run_search
from memlog.plugin import discover
from memlog.related import is_dm
from memlog.store import Store, open_readonly
from memlog.whitelist import Whitelist, row_state

DEFAULT_HOST = "127.0.0.1"
DEFAULT_PORT = 18421
MAX_PORT_SCAN = 20
STATUS_STALE_AFTER = 300
MAX_BODY_BYTES = 256 * 1024
MAX_ALERTS = 20

SOURCE_LABELS: dict[str, str] = {
    "slack": "Slack",
    "qqdb": "QQ",
    "qq": "QQ（读屏）",
    "wechat": "微信",
    "claude-session": "Claude Code",
    "cursor-session": "Cursor",
    "copilot-session": "Copilot",
    "murmur": "录音（Murmur）",
    "jira": "Jira",
}
SOURCE_ORDER = [
    "slack",
    "qqdb",
    "claude-session",
    "cursor-session",
    "copilot-session",
    "murmur",
    "jira",
    "qq",
    "wechat",
]
CHAT_SOURCES = frozenset({"slack", "qqdb", "qq", "wechat"})
RULE_ONLY_SOURCES = frozenset({"jira"})
PAUSE_DURATIONS: dict[str, int | None] = {"15m": 15, "1h": 60, "forever": None}
WHITELIST_STATES = frozenset({"off", "all", "related", "deny"})

CSP_HEADER = (
    "default-src 'self'; "
    "script-src 'unsafe-inline'; "
    "style-src 'unsafe-inline'; "
    "img-src 'self' data:; "
    "connect-src 'self'; "
    "frame-ancestors 'none'; "
    "base-uri 'none'"
)


def _source_sort_key(name: str) -> tuple[int, str]:
    try:
        return (SOURCE_ORDER.index(name), name)
    except ValueError:
        return (len(SOURCE_ORDER), name)


def _read_json(path, default: Any = None) -> Any:
    try:
        return json.loads(path.read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return default


def _read_alerts(limit: int = MAX_ALERTS) -> list[dict]:
    f = paths.state_dir() / "alerts.jsonl"
    try:
        lines = f.read_text(encoding="utf-8").splitlines()
    except OSError:
        return []
    out: list[dict] = []
    for line in reversed(lines[-limit:]):
        try:
            item = json.loads(line)
        except ValueError:
            continue
        if isinstance(item, dict) and item.get("message"):
            out.append({"ts": item.get("ts", ""), "key": item.get("key", ""), "message": item["message"]})
    return out


def _is_local_hostname(host: str | None) -> bool:
    if not host:
        return False
    h = host.strip().lower()
    if h.startswith("["):
        end = h.find("]")
        if end == -1:
            return False
        h = h[1:end]
    else:
        if h.count(":") == 1:
            h = h.rsplit(":", 1)[0]
    if h == "localhost":
        return True
    try:
        return ipaddress.ip_address(h).is_loopback
    except ValueError:
        return False


def _is_local_origin(origin: str | None) -> bool:
    if not origin:
        return True
    parsed = urllib.parse.urlparse(origin)
    if parsed.scheme not in ("http", "https"):
        return False
    return _is_local_hostname(parsed.hostname)


def _parse_iso(ts: str | None) -> datetime | None:
    if not ts:
        return None
    try:
        dt = datetime.fromisoformat(ts)
    except ValueError:
        return None
    return dt if dt.tzinfo else dt.replace(tzinfo=timezone.utc)


def _load_whitelist_map() -> dict[str, list[dict]]:
    data = _read_json(paths.whitelist_state())
    if isinstance(data, dict):
        return {str(k): v for k, v in data.items() if isinstance(v, list)}
    db_file = paths.db_path()
    if not db_file.is_file():
        return {}
    try:
        db = open_readonly()
    except sqlite3.Error:
        return {}
    try:
        rows = db.execute("select * from conversations order by source, last_seen desc").fetchall()
        counts: dict[tuple[str, str], int] = {}
        try:
            for src, unit_id, cnt in db.execute(
                "select source, unit_id, count(*) from events group by source, unit_id"
            ):
                counts[(src, unit_id)] = int(cnt)
        except sqlite3.Error:
            pass
        out: dict[str, list[dict]] = {}
        for r in rows:
            src = r["source"]
            st = "deny" if r["status"] == "denied" else row_state(r)
            out.setdefault(src, []).append({
                "id": r["conv_id"],
                "name": r["name"],
                "allowed": st in ("all", "related"),
                "state": st,
                "dm": is_dm(src, r["kind"]),
                "new": False,
                "events": counts.get((src, r["conv_id"]), 0),
            })
        return out
    except sqlite3.Error:
        return {}
    finally:
        db.close()


def _summarize_items(items: list[dict]) -> dict[str, int]:
    counts = {"total": 0, "enabled": 0, "all": 0, "related": 0, "off": 0, "deny": 0, "new": 0}
    for it in items:
        st = it.get("state") or ("all" if it.get("allowed") else "off")
        if st not in WHITELIST_STATES:
            st = "off"
        counts[st] += 1
        if st != "deny":
            counts["total"] += 1
        if st in ("all", "related"):
            counts["enabled"] += 1
        if st == "off" and it.get("new"):
            counts["new"] += 1
    return counts


def _scope_summary(source: str, counts: dict[str, int], default_all: bool) -> str:
    if source in RULE_ONLY_SOURCES:
        return "按规则"
    total = counts["total"]
    enabled = counts["enabled"]
    if total == 0:
        return "默认全采" if default_all else "暂无会话"
    if enabled == total and counts["related"] == 0:
        return f"全采 ({enabled})"
    return f"{enabled}/{total}"


def build_status_payload() -> dict:
    raw = _read_json(paths.state_dir() / "status.json")
    cur_pause = pause.current()
    cfg = settings.load()
    quiet = adaptive.quiet_status(config=settings.quiet_hours())
    now_dt = datetime.now(timezone.utc)

    updated = raw.get("updated") if isinstance(raw, dict) else None
    updated_dt = _parse_iso(updated)
    stale = updated_dt is None or (now_dt - updated_dt).total_seconds() > STATUS_STALE_AFTER

    recovery = raw.get("recovery") if isinstance(raw, dict) else None
    raw_sources = raw.get("sources") if isinstance(raw, dict) and isinstance(raw.get("sources"), list) else []
    any_syncing = bool(recovery) or any(
        s.get("enabled", True) and s.get("state") in ("syncing", "waiting_network")
        for s in raw_sources
        if isinstance(s, dict)
    )

    if cur_pause is not None:
        state, label = "paused", "已暂停"
    elif stale:
        state, label = "offline", "核心未运行"
    elif any_syncing:
        state, label = "syncing", "正在同步"
    elif quiet.get("active"):
        state, label = "quiet", "休息中"
    else:
        state, label = "running", "运行中"

    return {
        "state": state,
        "label": label,
        "updated": updated,
        "stale": stale,
        "paused": cur_pause,
        "recovery": None if cur_pause is not None else recovery,
        "quiet_hours": quiet,
        "notifications": bool(cfg.get("notifications", True)),
        "pending_people": int(raw.get("pending_people", 0)) if isinstance(raw, dict) else 0,
        "alerts": _read_alerts(),
    }


def build_sources_payload() -> list[dict]:
    raw = _read_json(paths.state_dir() / "status.json")
    raw_map: dict[str, dict] = {}
    if isinstance(raw, dict) and isinstance(raw.get("sources"), list):
        for s in raw["sources"]:
            if isinstance(s, dict) and s.get("name"):
                raw_map[str(s["name"])] = s

    manifests = {m.name: m for m in discover()}
    cfg = settings.load()
    disabled = set(cfg.get("disabled_sources") or [])
    default_all_set = set(cfg.get("default_all_sources") or [])
    default_dm_set = set(cfg.get("default_dm_sources") or [])
    mention_set = set(cfg.get("mention_anywhere_sources") or [])
    wl_map = _load_whitelist_map()

    names = sorted(set(manifests) | set(raw_map), key=_source_sort_key)
    out: list[dict] = []
    for name in names:
        st = raw_map.get(name, {})
        enabled = name not in disabled
        items = wl_map.get(name, [])
        counts = _summarize_items(items)
        default_all = name in default_all_set
        final_state = st.get("state")
        if not enabled:
            final_state = "disabled"
        elif not final_state:
            final_state = "ok" if st.get("ok", True) else "error"
        out.append({
            "name": name,
            "label": SOURCE_LABELS.get(name, name),
            "enabled": enabled,
            "ok": bool(st.get("ok", enabled)),
            "state": final_state,
            "last": st.get("last"),
            "today": int(st.get("today", 0)),
            "error": st.get("error") if enabled else None,
            "is_chat": name in CHAT_SOURCES,
            "supports_scope": name not in RULE_ONLY_SOURCES,
            "scope_summary": _scope_summary(name, counts, default_all),
            "counts": counts,
            "default_all": default_all,
            "default_dm": name in default_dm_set,
            "mention_anywhere": name in mention_set,
            "kind": manifests[name].kind if name in manifests else None,
        })
    return out


def build_whitelist_payload(source: str, state_filter: str = "all", query: str = "") -> dict:
    wl_map = _load_whitelist_map()
    cfg = settings.load()
    items = wl_map.get(source, [])
    counts = _summarize_items(items)

    q = (query or "").strip().lower()
    sf = (state_filter or "all").strip().lower()

    filtered: list[dict] = []
    for it in items:
        st = it.get("state") or ("all" if it.get("allowed") else "off")
        if st not in WHITELIST_STATES:
            st = "off"
        is_new = bool(it.get("new")) and st == "off"
        if sf == "enabled" and st not in ("all", "related"):
            continue
        elif sf == "off" and st != "off":
            continue
        elif sf == "new" and not is_new:
            continue
        elif sf == "deny" and st != "deny":
            continue
        elif sf == "all" and st == "deny":
            continue
        name = str(it.get("name") or "")
        uid = str(it.get("id") or "")
        if q and q not in name.lower() and q not in uid.lower():
            continue
        filtered.append({
            "id": uid,
            "name": name,
            "state": st,
            "allowed": st in ("all", "related"),
            "dm": bool(it.get("dm")),
            "new": is_new,
            "events": int(it.get("events", 0)),
        })

    return {
        "source": source,
        "label": SOURCE_LABELS.get(source, source),
        "is_chat": source in CHAT_SOURCES,
        "supports_scope": source not in RULE_ONLY_SOURCES,
        "default_all": source in set(cfg.get("default_all_sources") or []),
        "default_dm": source in set(cfg.get("default_dm_sources") or []),
        "mention_anywhere": source in set(cfg.get("mention_anywhere_sources") or []),
        "counts": counts,
        "items": filtered,
    }


def build_settings_payload() -> dict:
    cfg = settings.load()
    return {
        "quiet_hours": adaptive.quiet_status(config=settings.quiet_hours()),
        "notifications": bool(cfg.get("notifications", True)),
        "default_all_sources": list(cfg.get("default_all_sources") or []),
        "default_dm_sources": list(cfg.get("default_dm_sources") or []),
        "mention_anywhere_sources": list(cfg.get("mention_anywhere_sources") or []),
    }


class WebUIServer(ThreadingHTTPServer):
    # Windows 的 SO_REUSEADDR 允许两个进程同时绑定同一端口（请求随机落到其中一个），端口顺延就失效了
    allow_reuse_address = sys.platform != "win32"
    daemon_threads = True

    def __init__(self, server_address, handler_cls, *, token: str | None = None):
        self.csrf_token = token or secrets.token_urlsafe(32)
        super().__init__(server_address, handler_cls)

    def server_bind(self) -> None:
        if sys.platform == "win32":
            self.socket.setsockopt(socket.SOL_SOCKET, socket.SO_EXCLUSIVEADDRUSE, 1)
        super().server_bind()


def make_handler():
    class MemlogUIHandler(BaseHTTPRequestHandler):
        server_version = "memlog-ui/1.0"

        def log_message(self, format: str, *args) -> None:  # noqa: A002
            # 不记录查询参数或搜索词到控制台日志
            return

        def _send_security_headers(self) -> None:
            self.send_header("X-Content-Type-Options", "nosniff")
            self.send_header("X-Frame-Options", "DENY")
            self.send_header("Referrer-Policy", "no-referrer")

        def _send_json(self, code: int, payload: Any) -> None:
            body = json.dumps(payload, ensure_ascii=False).encode("utf-8")
            self.send_response(code)
            self.send_header("Content-Type", "application/json; charset=utf-8")
            self.send_header("Content-Length", str(len(body)))
            self.send_header("Cache-Control", "no-store")
            self._send_security_headers()
            self.end_headers()
            self.wfile.write(body)

        def _send_html(self, html: str) -> None:
            body = html.encode("utf-8")
            self.send_response(HTTPStatus.OK)
            self.send_header("Content-Type", "text/html; charset=utf-8")
            self.send_header("Content-Length", str(len(body)))
            self.send_header("Cache-Control", "no-store")
            self.send_header("Content-Security-Policy", CSP_HEADER)
            self._send_security_headers()
            self.end_headers()
            self.wfile.write(body)

        def _check_host(self) -> bool:
            host = self.headers.get("Host")
            if not host or not _is_local_hostname(host):
                self._send_json(HTTPStatus.FORBIDDEN, {"error": "forbidden_host"})
                return False
            return True

        def _check_write_auth(self) -> bool:
            if not self._check_host():
                return False
            origin = self.headers.get("Origin")
            if origin and not _is_local_origin(origin):
                self._send_json(HTTPStatus.FORBIDDEN, {"error": "forbidden_origin"})
                return False
            token = self.headers.get("X-Memlog-Token") or ""
            expected = getattr(self.server, "csrf_token", "")
            if not token or not expected or not hmac.compare_digest(token, expected):
                self._send_json(HTTPStatus.FORBIDDEN, {"error": "invalid_csrf_token"})
                return False
            return True

        def _read_body_json(self) -> dict | None:
            te = (self.headers.get("Transfer-Encoding") or "").lower()
            if "chunked" in te and "Content-Length" not in self.headers:
                self._send_json(HTTPStatus.LENGTH_REQUIRED, {"error": "chunked_not_supported"})
                return None
            raw_len = self.headers.get("Content-Length") or "0"
            try:
                length = int(raw_len)
            except ValueError:
                self._send_json(HTTPStatus.BAD_REQUEST, {"error": "invalid_content_length"})
                return None
            if length < 0 or length > MAX_BODY_BYTES:
                self._send_json(HTTPStatus.REQUEST_ENTITY_TOO_LARGE, {"error": "payload_too_large"})
                return None
            if length == 0:
                return {}
            try:
                raw = self.rfile.read(length)
                self._body_read = True
                data = json.loads(raw.decode("utf-8"))
            except (UnicodeDecodeError, ValueError):
                self._send_json(HTTPStatus.BAD_REQUEST, {"error": "invalid_json"})
                return None
            if not isinstance(data, dict):
                self._send_json(HTTPStatus.BAD_REQUEST, {"error": "expected_json_object"})
                return None
            return data

        def do_GET(self) -> None:  # noqa: N802
            try:
                self._handle_get()
            except Exception as e:
                try:
                    self._send_json(HTTPStatus.INTERNAL_SERVER_ERROR, {"error": f"{type(e).__name__}: {e}"})
                except OSError:
                    pass

        def _handle_get(self) -> None:
            if not self._check_host():
                return
            parsed = urllib.parse.urlparse(self.path)
            path = parsed.path
            qs = urllib.parse.parse_qs(parsed.query, keep_blank_values=False)

            if path in ("/", "/index.html"):
                token = getattr(self.server, "csrf_token", "")
                self._send_html(HTML_TEMPLATE.replace("__CSRF_TOKEN__", token))
                return
            if path == "/favicon.ico":
                self.send_response(HTTPStatus.NO_CONTENT)
                self._send_security_headers()
                self.end_headers()
                return
            if path == "/api/status":
                self._send_json(HTTPStatus.OK, build_status_payload())
                return
            if path == "/api/sources":
                self._send_json(HTTPStatus.OK, {"sources": build_sources_payload()})
                return
            if path == "/api/settings":
                self._send_json(HTTPStatus.OK, build_settings_payload())
                return
            if path == "/api/whitelist":
                source = (qs.get("source") or [""])[0].strip()
                if not source:
                    self._send_json(HTTPStatus.BAD_REQUEST, {"error": "missing_source"})
                    return
                sf = (qs.get("state") or ["all"])[0]
                q = (qs.get("q") or [""])[0]
                self._send_json(HTTPStatus.OK, build_whitelist_payload(source, sf, q))
                return
            if path == "/api/search":
                q = (qs.get("q") or [""])[0]
                src = (qs.get("source") or [""])[0] or None
                try:
                    limit = int((qs.get("limit") or ["30"])[0])
                except ValueError:
                    limit = 30
                if not q.strip():
                    self._send_json(HTTPStatus.OK, {"hits": [], "notes": []})
                    return
                try:
                    db = open_readonly()
                except (sqlite3.Error, OSError):
                    self._send_json(HTTPStatus.SERVICE_UNAVAILABLE, {"error": "database_unavailable"})
                    return
                try:
                    out = run_search(db, q, source=src, limit=limit)
                except (sqlite3.Error, OSError):
                    self._send_json(HTTPStatus.SERVICE_UNAVAILABLE, {"error": "database_unavailable"})
                    return
                finally:
                    db.close()
                self._send_json(HTTPStatus.OK, out)
                return
            if path == "/api/context":
                src = (qs.get("source") or [""])[0].strip()
                eid = (qs.get("id") or [""])[0].strip()
                try:
                    radius = int((qs.get("radius") or ["3"])[0])
                except ValueError:
                    radius = 3
                if not src or not eid:
                    self._send_json(HTTPStatus.BAD_REQUEST, {"error": "missing_source_or_id"})
                    return
                try:
                    db = open_readonly()
                except (sqlite3.Error, OSError):
                    self._send_json(HTTPStatus.SERVICE_UNAVAILABLE, {"error": "database_unavailable"})
                    return
                try:
                    out = fetch_event_context(db, src, eid, radius=radius)
                except (sqlite3.Error, OSError):
                    self._send_json(HTTPStatus.SERVICE_UNAVAILABLE, {"error": "database_unavailable"})
                    return
                finally:
                    db.close()
                self._send_json(HTTPStatus.OK, out)
                return
            self._send_json(HTTPStatus.NOT_FOUND, {"error": "not_found"})

        def _discard_unread_body(self) -> None:
            """没读请求体就拒绝时，先半关闭再把剩下的读掉：带着未读数据直接关连接，Windows 会发 RST，
            客户端收到的是 WinError 10053 而不是 403。读多少、等多久都有上限。"""
            try:
                self.wfile.flush()
                self.connection.shutdown(socket.SHUT_WR)
                self.connection.settimeout(0.5)
                left = 4 * MAX_BODY_BYTES
                while left > 0:
                    chunk = self.connection.recv(65536)
                    if not chunk:
                        break
                    left -= len(chunk)
            except OSError:
                pass

        def do_POST(self) -> None:  # noqa: N802
            self._body_read = (self.headers.get("Content-Length") or "0").strip() == "0" \
                and not self.headers.get("Transfer-Encoding")
            try:
                self._handle_post()
            except Exception as e:
                try:
                    self._send_json(HTTPStatus.INTERNAL_SERVER_ERROR, {"error": f"{type(e).__name__}: {e}"})
                except OSError:
                    pass
            if not self._body_read:
                self._discard_unread_body()

        def _handle_post(self) -> None:
            if not self._check_write_auth():
                return
            parsed = urllib.parse.urlparse(self.path)
            path = parsed.path
            data = self._read_body_json()
            if data is None:
                return

            if path == "/api/pause":
                duration = data.get("duration")
                if duration is not None:
                    if duration not in PAUSE_DURATIONS:
                        self._send_json(HTTPStatus.BAD_REQUEST, {"error": "invalid_duration"})
                        return
                    minutes = PAUSE_DURATIONS[duration]
                elif "minutes" in data:
                    raw_m = data["minutes"]
                    if raw_m is None:
                        minutes = None
                    elif isinstance(raw_m, int) and not isinstance(raw_m, bool) and 1 <= raw_m <= 1440:
                        minutes = raw_m
                    else:
                        self._send_json(HTTPStatus.BAD_REQUEST, {"error": "invalid_minutes"})
                        return
                else:
                    minutes = 60
                p = pause.start(minutes)
                self._send_json(HTTPStatus.OK, {"ok": True, "paused": p, "status": build_status_payload()})
                return

            if path == "/api/resume":
                pause.resume()
                self._send_json(HTTPStatus.OK, {"ok": True, "paused": None, "status": build_status_payload()})
                return

            if path == "/api/refresh":
                req_source = (data.get("source") or "").strip()
                manifests = discover()
                disabled = set(settings.load().get("disabled_sources") or [])
                poll_names = [m.name for m in manifests if m.kind == "poll" and m.name not in disabled]
                if req_source and req_source != "all":
                    if req_source not in {m.name for m in manifests}:
                        self._send_json(HTTPStatus.NOT_FOUND, {"error": "unknown_source"})
                        return
                    targets = [req_source] if req_source in poll_names else []
                else:
                    targets = poll_names
                for name in targets:
                    refresh.request(name, quick=False)
                core_state = refresh.core_state(targets[0])[0] if targets else "idle"
                self._send_json(HTTPStatus.OK, {"ok": True, "requested": targets, "core": core_state})
                return

            if path == "/api/sources":
                name = str(data.get("name") or "").strip()
                if not name or "enabled" not in data or not isinstance(data["enabled"], bool):
                    self._send_json(HTTPStatus.BAD_REQUEST, {"error": "invalid_source_payload"})
                    return
                manifests = discover()
                store = Store()
                try:
                    settings.adopt(store, manifests)
                finally:
                    store.close_all()
                if name not in {m.name for m in manifests}:
                    self._send_json(HTTPStatus.NOT_FOUND, {"error": "unknown_source"})
                    return
                settings.set_source(name, data["enabled"])
                self._send_json(HTTPStatus.OK, {"ok": True, "sources": build_sources_payload()})
                return

            if path == "/api/settings":
                try:
                    if any(k in data for k in ("quiet_hours_enabled", "quiet_hours_start", "quiet_hours_end")):
                        q_en = data.get("quiet_hours_enabled")
                        if q_en is not None and not isinstance(q_en, bool):
                            raise ValueError("quiet_hours_enabled 必须为布尔值")
                        q_st = data.get("quiet_hours_start")
                        q_ed = data.get("quiet_hours_end")
                        settings.set_quiet_hours(enabled=q_en, start=q_st, end=q_ed)
                    if "notifications" in data:
                        if not isinstance(data["notifications"], bool):
                            raise ValueError("notifications 必须为布尔值")
                        settings.set_value("notifications", data["notifications"])
                except ValueError as e:
                    self._send_json(HTTPStatus.BAD_REQUEST, {"error": str(e)})
                    return
                self._send_json(HTTPStatus.OK, {"ok": True, "settings": build_settings_payload()})
                return

            if path == "/api/whitelist":
                source = str(data.get("source") or "").strip()
                if not source:
                    self._send_json(HTTPStatus.BAD_REQUEST, {"error": "missing_source"})
                    return
                store = Store()
                wl = Whitelist(store)
                changed = 0
                try:
                    if "default_all" in data:
                        if not isinstance(data["default_all"], bool):
                            raise ValueError("default_all 必须为布尔值")
                        changed = wl.set_default(
                            source,
                            data["default_all"],
                            apply_existing=bool(data.get("apply_existing", False)),
                            dm=False,
                        )
                    elif "default_dm" in data:
                        if not isinstance(data["default_dm"], bool):
                            raise ValueError("default_dm 必须为布尔值")
                        changed = wl.set_default(
                            source,
                            data["default_dm"],
                            apply_existing=bool(data.get("apply_existing", False)),
                            dm=True,
                        )
                    elif "mention_anywhere" in data:
                        if not isinstance(data["mention_anywhere"], bool):
                            raise ValueError("mention_anywhere 必须为布尔值")
                        settings.set_mention_anywhere(source, data["mention_anywhere"])
                    else:
                        unit_id = str(data.get("id") or "").strip()
                        state = str(data.get("state") or "").strip()
                        if not unit_id or state not in WHITELIST_STATES:
                            raise ValueError("参数错误：需要 id 与 state（off / all / related / deny）")
                        wl.set(source, unit_id, state)
                        if data.get("purge") and state in ("off", "deny"):
                            changed = store.purge_unit(source, unit_id)
                except KeyError:
                    self._send_json(HTTPStatus.NOT_FOUND, {"error": "unknown_conversation"})
                    return
                except ValueError as e:
                    self._send_json(HTTPStatus.BAD_REQUEST, {"error": str(e)})
                    return
                finally:
                    store.close_all()
                self._send_json(HTTPStatus.OK, {
                    "ok": True,
                    "changed": changed,
                    "whitelist": build_whitelist_payload(source),
                    "sources": build_sources_payload(),
                })
                return

            self._send_json(HTTPStatus.NOT_FOUND, {"error": "not_found"})

    return MemlogUIHandler


def create_server(host: str = DEFAULT_HOST, port: int = DEFAULT_PORT, *,
                  auto_port: bool = True, token: str | None = None) -> WebUIServer:
    """绑定本地 HTTP 服务；端口被占且 `auto_port=True` 时自动向后顺延。"""
    handler = make_handler()
    attempts = MAX_PORT_SCAN if (auto_port and port > 0) else 1
    last_err: OSError | None = None
    for offset in range(attempts):
        candidate = port + offset
        try:
            return WebUIServer((host, candidate), handler, token=token)
        except OSError as e:
            last_err = e
            continue
    assert last_err is not None
    raise last_err


def serve(host: str = DEFAULT_HOST, port: int = DEFAULT_PORT, *, open_browser: bool = True,
          window: bool = False) -> int:
    server = create_server(host=host, port=port, auto_port=True)
    bound_host, bound_port = server.server_address[:2]
    url = f"http://{bound_host}:{bound_port}"
    print(f"memlog 本地控制台已启动：{url}", flush=True)
    print("按 Ctrl+C 退出。", flush=True)

    stop_event = threading.Event()

    def _on_signal(_signum, _frame):
        if not stop_event.is_set():
            stop_event.set()
            threading.Thread(target=server.shutdown, daemon=True).start()

    try:
        signal.signal(signal.SIGINT, _on_signal)
        signal.signal(signal.SIGTERM, _on_signal)
    except ValueError:
        pass

    browser_timer = None
    if open_browser:
        opener = app_window.open_window if window else webbrowser.open
        browser_timer = threading.Timer(0.25, lambda: opener(url))
        browser_timer.start()

    try:
        server.serve_forever(poll_interval=0.25)
    except KeyboardInterrupt:
        pass
    finally:
        if browser_timer is not None:
            browser_timer.cancel()
        server.server_close()
    return 0


HTML_TEMPLATE = r"""<!doctype html>
<html lang="zh-CN">
<head>
<meta charset="utf-8">
<meta name="viewport" content="width=device-width,initial-scale=1">
<meta name="memlog-token" content="__CSRF_TOKEN__">
<title>memlog 控制台</title>
<link rel="icon" href="data:image/svg+xml,%3Csvg xmlns='http://www.w3.org/2000/svg' viewBox='0 0 100 100'%3E%3Crect width='100' height='100' rx='24' fill='%231a9c5b'/%3E%3Cpath d='M28 27h44v9H28zM28 45.5h44v9H28zM28 64h28v9H28z' fill='%23fff'/%3E%3C/svg%3E">
<style>
  :root {
    --bg: #f5f5f7;
    --surface: #ffffff;
    --surface-subtle: #f9f9fb;
    --surface-hover: #f0f1f4;
    --text: #1d1d1f;
    --text-muted: #6e6e73;
    --border: rgba(0, 0, 0, 0.08);
    --accent: #0066cc;
    --accent-soft: rgba(0, 102, 204, 0.1);
    --ok: #1a9c5b;
    --ok-soft: rgba(26, 156, 91, 0.12);
    --warn: #b7791f;
    --warn-soft: rgba(214, 158, 46, 0.16);
    --err: #d93025;
    --err-soft: rgba(217, 48, 37, 0.12);
    --muted-soft: rgba(110, 110, 115, 0.14);
    --shadow: 0 1px 3px rgba(0, 0, 0, 0.05), 0 8px 24px rgba(0, 0, 0, 0.04);
    --radius: 14px;
    --radius-sm: 9px;
  }
  @media (prefers-color-scheme: dark) {
    :root {
      --bg: #111113;
      --surface: #1c1c1f;
      --surface-subtle: #232327;
      --surface-hover: #2a2a2f;
      --text: #f2f2f7;
      --text-muted: #98989f;
      --border: rgba(255, 255, 255, 0.09);
      --accent: #4d9eff;
      --accent-soft: rgba(77, 158, 255, 0.16);
      --ok: #34c77b;
      --ok-soft: rgba(52, 199, 123, 0.16);
      --warn: #f0b44c;
      --warn-soft: rgba(240, 180, 76, 0.16);
      --err: #ff6961;
      --err-soft: rgba(255, 105, 97, 0.16);
      --muted-soft: rgba(152, 152, 159, 0.16);
      --shadow: 0 2px 10px rgba(0, 0, 0, 0.32);
    }
  }
  * { box-sizing: border-box; }
  html, body {
    margin: 0;
    padding: 0;
    background: var(--bg);
    color: var(--text);
    font-family: -apple-system, BlinkMacSystemFont, "Segoe UI", "PingFang SC", "Hiragino Sans GB", "Microsoft YaHei", sans-serif;
    font-size: 14px;
    line-height: 1.5;
    -webkit-font-smoothing: antialiased;
  }
  .shell {
    max-width: 960px;
    margin: 0 auto;
    padding: 20px 20px 56px;
  }
  header.topbar {
    display: flex;
    align-items: center;
    justify-content: space-between;
    gap: 12px;
    flex-wrap: wrap;
    margin-bottom: 20px;
  }
  .brand {
    display: flex;
    align-items: center;
    gap: 10px;
  }
  .logo {
    width: 28px;
    height: 28px;
    border-radius: 8px;
    background: var(--text);
    color: var(--surface);
    display: grid;
    place-items: center;
    font-weight: 700;
    font-size: 14px;
    letter-spacing: -0.02em;
  }
  .brand h1 {
    margin: 0;
    font-size: 17px;
    font-weight: 650;
    letter-spacing: -0.015em;
  }
  .pill {
    display: inline-flex;
    align-items: center;
    gap: 6px;
    padding: 4px 10px;
    border-radius: 999px;
    font-size: 12px;
    font-weight: 550;
    background: var(--muted-soft);
    color: var(--text-muted);
    white-space: nowrap;
  }
  .pill .dot {
    width: 7px;
    height: 7px;
    border-radius: 50%;
    background: currentColor;
  }
  .pill.running { background: var(--ok-soft); color: var(--ok); }
  .pill.syncing { background: var(--accent-soft); color: var(--accent); }
  .pill.quiet { background: var(--warn-soft); color: var(--warn); }
  .pill.paused { background: var(--warn-soft); color: var(--warn); }
  .pill.offline { background: var(--err-soft); color: var(--err); }
  .top-actions {
    display: flex;
    align-items: center;
    gap: 8px;
    flex-wrap: wrap;
  }
  button, select, input {
    font: inherit;
    color: inherit;
  }
  .btn {
    border: 1px solid var(--border);
    background: var(--surface);
    color: var(--text);
    padding: 6px 12px;
    border-radius: var(--radius-sm);
    cursor: pointer;
    font-size: 13px;
    font-weight: 500;
    transition: background 0.15s ease, border-color 0.15s ease, opacity 0.15s ease;
  }
  .btn:hover { background: var(--surface-hover); }
  .btn:disabled { opacity: 0.5; cursor: default; }
  .btn.primary {
    background: var(--accent);
    border-color: transparent;
    color: #fff;
  }
  .btn.primary:hover { filter: brightness(0.95); }
  .btn.ghost {
    border-color: transparent;
    background: transparent;
  }
  .btn.ghost:hover { background: var(--surface-hover); }
  .tabs {
    display: inline-flex;
    background: var(--surface-subtle);
    border: 1px solid var(--border);
    border-radius: 10px;
    padding: 3px;
    margin-bottom: 16px;
  }
  .tab {
    border: 0;
    background: transparent;
    color: var(--text-muted);
    padding: 6px 14px;
    border-radius: 7px;
    cursor: pointer;
    font-size: 13px;
    font-weight: 550;
  }
  .tab.active {
    background: var(--surface);
    color: var(--text);
    box-shadow: 0 1px 2px rgba(0, 0, 0, 0.06);
  }
  .card {
    background: var(--surface);
    border: 1px solid var(--border);
    border-radius: var(--radius);
    box-shadow: var(--shadow);
    overflow: hidden;
  }
  .card-head {
    padding: 14px 18px;
    border-bottom: 1px solid var(--border);
    display: flex;
    align-items: center;
    justify-content: space-between;
    gap: 10px;
    flex-wrap: wrap;
  }
  .card-head h2 {
    margin: 0;
    font-size: 14px;
    font-weight: 600;
  }
  .muted { color: var(--text-muted); }
  .small { font-size: 12px; }
  table.sources {
    width: 100%;
    border-collapse: collapse;
  }
  table.sources th, table.sources td {
    text-align: left;
    padding: 12px 18px;
    border-bottom: 1px solid var(--border);
    vertical-align: middle;
  }
  table.sources th {
    font-size: 12px;
    font-weight: 550;
    color: var(--text-muted);
    background: var(--surface-subtle);
  }
  table.sources tr:last-child td { border-bottom: 0; }
  table.sources tbody tr {
    cursor: pointer;
    transition: background 0.12s ease;
  }
  table.sources tbody tr:hover { background: var(--surface-hover); }
  .src-name {
    display: flex;
    align-items: center;
    gap: 10px;
    font-weight: 560;
  }
  .light {
    width: 8px;
    height: 8px;
    border-radius: 50%;
    flex-shrink: 0;
    background: var(--text-muted);
  }
  .light.ok { background: var(--ok); }
  .light.syncing, .light.waiting_network { background: var(--accent); }
  .light.error { background: var(--err); }
  .light.disabled { background: var(--text-muted); opacity: 0.45; }
  .err-hint {
    font-size: 11px;
    color: var(--err);
    margin-top: 2px;
    max-width: 280px;
    overflow: hidden;
    text-overflow: ellipsis;
    white-space: nowrap;
  }
  .switch {
    position: relative;
    display: inline-block;
    width: 36px;
    height: 20px;
    flex-shrink: 0;
  }
  .switch input { opacity: 0; width: 0; height: 0; }
  .slider {
    position: absolute;
    inset: 0;
    background: var(--muted-soft);
    border-radius: 999px;
    transition: background 0.18s ease;
    cursor: pointer;
  }
  .slider::before {
    content: "";
    position: absolute;
    width: 16px;
    height: 16px;
    left: 2px;
    top: 2px;
    background: #fff;
    border-radius: 50%;
    box-shadow: 0 1px 2px rgba(0, 0, 0, 0.2);
    transition: transform 0.18s ease;
  }
  .switch input:checked + .slider { background: var(--accent); }
  .switch input:checked + .slider::before { transform: translateX(16px); }
  .toolbar {
    display: flex;
    align-items: center;
    gap: 8px;
    flex-wrap: wrap;
  }
  .input, .select {
    border: 1px solid var(--border);
    background: var(--surface-subtle);
    border-radius: var(--radius-sm);
    padding: 6px 10px;
    font-size: 13px;
    outline: none;
  }
  .input:focus, .select:focus {
    border-color: var(--accent);
    background: var(--surface);
  }
  .seg {
    display: inline-flex;
    border: 1px solid var(--border);
    border-radius: 8px;
    background: var(--surface-subtle);
    padding: 2px;
    gap: 2px;
  }
  .seg button {
    border: 0;
    background: transparent;
    color: var(--text-muted);
    padding: 3px 8px;
    border-radius: 6px;
    font-size: 12px;
    cursor: pointer;
    white-space: nowrap;
  }
  .seg button.active {
    background: var(--surface);
    color: var(--text);
    box-shadow: 0 1px 2px rgba(0, 0, 0, 0.08);
    font-weight: 550;
  }
  .seg button.active.deny {
    color: var(--err);
  }
  .wl-list { divide: none; }
  .wl-row {
    display: flex;
    align-items: center;
    justify-content: space-between;
    gap: 12px;
    padding: 11px 18px;
    border-bottom: 1px solid var(--border);
    flex-wrap: wrap;
  }
  .wl-row:last-child { border-bottom: 0; }
  .wl-meta { min-width: 0; flex: 1; }
  .wl-title {
    font-weight: 540;
    display: flex;
    align-items: center;
    gap: 6px;
    flex-wrap: wrap;
  }
  .badge {
    display: inline-block;
    padding: 1px 6px;
    border-radius: 5px;
    font-size: 11px;
    font-weight: 550;
    background: var(--muted-soft);
    color: var(--text-muted);
  }
  .badge.new { background: var(--accent-soft); color: var(--accent); }
  .badge.deny { background: var(--err-soft); color: var(--err); }
  .defaults-bar {
    padding: 12px 18px;
    background: var(--surface-subtle);
    border-bottom: 1px solid var(--border);
    display: flex;
    align-items: center;
    gap: 18px;
    flex-wrap: wrap;
  }
  .toggle-label {
    display: inline-flex;
    align-items: center;
    gap: 8px;
    font-size: 13px;
    cursor: pointer;
  }
  .search-bar {
    display: flex;
    gap: 8px;
    flex-wrap: wrap;
    width: 100%;
  }
  .search-bar .input { flex: 1; min-width: 180px; }
  .hit {
    padding: 14px 18px;
    border-bottom: 1px solid var(--border);
    cursor: pointer;
    transition: background 0.12s ease;
  }
  .hit:last-child { border-bottom: 0; }
  .hit:hover { background: var(--surface-subtle); }
  .hit-meta {
    display: flex;
    align-items: center;
    gap: 8px;
    flex-wrap: wrap;
    font-size: 12px;
    color: var(--text-muted);
    margin-bottom: 4px;
  }
  .hit-text {
    white-space: pre-wrap;
    word-break: break-word;
    font-size: 13.5px;
  }
  .ctx-box {
    margin-top: 10px;
    padding: 10px 12px;
    border-radius: var(--radius-sm);
    background: var(--surface-subtle);
    border: 1px solid var(--border);
  }
  .ctx-msg {
    padding: 6px 8px;
    border-radius: 6px;
    margin-bottom: 4px;
  }
  .ctx-msg:last-child { margin-bottom: 0; }
  .ctx-msg.anchor {
    background: var(--accent-soft);
  }
  .empty {
    padding: 36px 20px;
    text-align: center;
    color: var(--text-muted);
    font-size: 13px;
  }
  .alerts-list {
    margin-top: 14px;
  }
  .alert-item {
    display: flex;
    gap: 10px;
    padding: 9px 18px;
    border-bottom: 1px solid var(--border);
    font-size: 12.5px;
  }
  .alert-item:last-child { border-bottom: 0; }
  dialog.modal {
    border: 1px solid var(--border);
    border-radius: var(--radius);
    background: var(--surface);
    color: var(--text);
    box-shadow: 0 20px 60px rgba(0, 0, 0, 0.25);
    padding: 0;
    width: min(400px, calc(100vw - 32px));
  }
  dialog.modal::backdrop { background: rgba(0, 0, 0, 0.35); backdrop-filter: blur(2px); }
  .modal-body { padding: 18px 20px; display: grid; gap: 14px; }
  .modal-foot {
    padding: 12px 20px;
    border-top: 1px solid var(--border);
    display: flex;
    justify-content: flex-end;
    gap: 8px;
  }
  .time-row {
    display: grid;
    grid-template-columns: 1fr 1fr;
    gap: 12px;
  }
  .field label {
    display: block;
    font-size: 12px;
    color: var(--text-muted);
    margin-bottom: 4px;
  }
  .field input { width: 100%; }
  .toast {
    position: fixed;
    left: 50%;
    bottom: 24px;
    transform: translateX(-50%);
    background: var(--text);
    color: var(--surface);
    padding: 8px 16px;
    border-radius: 999px;
    font-size: 13px;
    box-shadow: 0 8px 24px rgba(0, 0, 0, 0.2);
    opacity: 0;
    pointer-events: none;
    transition: opacity 0.18s ease;
    z-index: 50;
  }
  .toast.show { opacity: 1; }
  .hidden { display: none !important; }
  @media (max-width: 640px) {
    .shell { padding: 14px 12px 48px; }
    table.sources th:nth-child(4), table.sources td:nth-child(4) { display: none; }
    table.sources th, table.sources td { padding: 10px 12px; }
    .wl-row { padding: 10px 12px; }
  }
</style>
</head>
<body>
<div class="shell">
  <header class="topbar">
    <div class="brand">
      <div class="logo">m</div>
      <h1>memlog</h1>
      <span id="status-pill" class="pill"><span class="dot"></span><span id="status-text">加载中</span></span>
      <span id="pause-meta" class="small muted"></span>
    </div>
    <div class="top-actions">
      <select id="pause-select" class="select" aria-label="暂停或恢复采集">
        <option value="">暂停…</option>
        <option value="15m">暂停 15 分钟</option>
        <option value="1h">暂停 1 小时</option>
        <option value="forever">暂停直到恢复</option>
      </select>
      <button id="resume-btn" class="btn primary hidden" type="button">恢复采集</button>
      <button id="refresh-btn" class="btn" type="button">刷新</button>
      <button id="quiet-btn" class="btn" type="button">休息时间</button>
    </div>
  </header>

  <nav class="tabs" aria-label="视图切换">
    <button class="tab active" data-tab="sources" type="button">数据源</button>
    <button class="tab" data-tab="search" type="button">搜索记录</button>
  </nav>

  <section id="view-sources">
    <div class="card">
      <div class="card-head">
        <h2>数据源总览</h2>
        <span id="sources-updated" class="small muted"></span>
      </div>
      <table class="sources">
        <thead>
          <tr>
            <th>数据源</th>
            <th>范围</th>
            <th>今日</th>
            <th>最近同步</th>
            <th style="width:72px">启用</th>
          </tr>
        </thead>
        <tbody id="sources-tbody"></tbody>
      </table>
    </div>
    <div id="alerts-card" class="card alerts-list hidden">
      <div class="card-head"><h2>最近提醒</h2></div>
      <div id="alerts-list"></div>
    </div>
  </section>

  <section id="view-whitelist" class="hidden">
    <div class="card">
      <div class="card-head">
        <div class="toolbar">
          <button id="wl-back" class="btn ghost" type="button">← 返回</button>
          <h2 id="wl-title">白名单</h2>
          <span id="wl-count" class="small muted"></span>
        </div>
        <div class="toolbar">
          <input id="wl-search" class="input" type="search" placeholder="筛选会话名称或 ID">
          <select id="wl-filter" class="select" aria-label="状态筛选">
            <option value="all">全部</option>
            <option value="enabled">已启用</option>
            <option value="off">未启用</option>
            <option value="new">新发现</option>
            <option value="deny">已拉黑</option>
          </select>
        </div>
      </div>
      <div id="wl-defaults" class="defaults-bar"></div>
      <div id="wl-list" class="wl-list"></div>
    </div>
  </section>

  <section id="view-search" class="hidden">
    <div class="card">
      <div class="card-head">
        <form id="search-form" class="search-bar">
          <input id="search-input" class="input" type="search" placeholder="搜索本地记忆关键词…">
          <select id="search-source" class="select" aria-label="来源筛选">
            <option value="">全部来源</option>
          </select>
          <button class="btn primary" type="submit">搜索</button>
        </form>
      </div>
      <div id="search-notes" class="small muted" style="padding:0 18px"></div>
      <div id="search-results"><div class="empty">输入关键词开始只读检索</div></div>
    </div>
  </section>
</div>

<dialog id="quiet-modal" class="modal">
  <div class="card-head">
    <h2>休息时间</h2>
    <button id="quiet-close" class="btn ghost" type="button">关闭</button>
  </div>
  <form id="quiet-form">
    <div class="modal-body">
      <label class="toggle-label">
        <label class="switch">
          <input id="quiet-enabled" type="checkbox">
          <span class="slider"></span>
        </label>
        <span>开启休息时间（降频采集，不停止）</span>
      </label>
      <div class="time-row">
        <div class="field">
          <label for="quiet-start">开始时间</label>
          <input id="quiet-start" class="input" type="time" required>
        </div>
        <div class="field">
          <label for="quiet-end">结束时间</label>
          <input id="quiet-end" class="input" type="time" required>
        </div>
      </div>
      <div id="quiet-error" class="small" style="color:var(--err)"></div>
    </div>
    <div class="modal-foot">
      <button id="quiet-cancel" class="btn" type="button">取消</button>
      <button class="btn primary" type="submit">保存</button>
    </div>
  </form>
</dialog>

<div id="toast" class="toast" role="status" aria-live="polite"></div>

<script>
(() => {
  const TOKEN = document.querySelector('meta[name="memlog-token"]')?.content || "";
  let activeSource = null;
  let sourcesCache = [];
  let wlTimer = null;

  const $ = (id) => document.getElementById(id);

  function toast(msg) {
    const el = $("toast");
    el.textContent = msg;
    el.classList.add("show");
    clearTimeout(toast._t);
    toast._t = setTimeout(() => el.classList.remove("show"), 2200);
  }

  async function api(path, opts = {}) {
    const headers = Object.assign({}, opts.headers || {});
    if (opts.method && opts.method !== "GET") {
      headers["Content-Type"] = "application/json";
      headers["X-Memlog-Token"] = TOKEN;
    }
    const res = await fetch(path, Object.assign({}, opts, { headers }));
    let data = {};
    try { data = await res.json(); } catch (_) {}
    if (!res.ok) {
      throw new Error(data.error || `HTTP ${res.status}`);
    }
    return data;
  }

  function fmtTime(iso) {
    if (!iso) return "—";
    const d = new Date(iso);
    if (Number.isNaN(d.getTime())) return "—";
    const pad = (n) => String(n).padStart(2, "0");
    return `${pad(d.getMonth() + 1)}-${pad(d.getDate())} ${pad(d.getHours())}:${pad(d.getMinutes())}`;
  }

  function showTab(tab) {
    document.querySelectorAll(".tab").forEach((b) => {
      b.classList.toggle("active", b.dataset.tab === tab);
    });
    $("view-sources").classList.toggle("hidden", tab !== "sources");
    $("view-whitelist").classList.toggle("hidden", tab !== "whitelist");
    $("view-search").classList.toggle("hidden", tab !== "search");
  }

  function renderStatus(st) {
    const pill = $("status-pill");
    pill.className = "pill " + (st.state || "");
    $("status-text").textContent = st.label || "未知";
    $("sources-updated").textContent = st.updated ? `更新于 ${fmtTime(st.updated)}` : "尚无核心心跳";

    const isPaused = Boolean(st.paused);
    $("pause-select").classList.toggle("hidden", isPaused);
    $("resume-btn").classList.toggle("hidden", !isPaused);
    if (isPaused) {
      $("pause-meta").textContent = st.paused.until ? `至 ${fmtTime(st.paused.until)}` : "手动恢复";
    } else if (st.quiet_hours && st.quiet_hours.enabled) {
      $("pause-meta").textContent = `休息 ${st.quiet_hours.start}–${st.quiet_hours.end}`;
    } else {
      $("pause-meta").textContent = "";
    }

    const alerts = st.alerts || [];
    const card = $("alerts-card");
    const list = $("alerts-list");
    card.classList.toggle("hidden", alerts.length === 0);
    list.textContent = "";
    alerts.slice(0, 8).forEach((a) => {
      const row = document.createElement("div");
      row.className = "alert-item";
      const t = document.createElement("span");
      t.className = "muted";
      t.style.whiteSpace = "nowrap";
      t.textContent = fmtTime(a.ts);
      const m = document.createElement("span");
      m.textContent = a.message;
      row.append(t, m);
      list.append(row);
    });
  }

  function renderSources(sources) {
    sourcesCache = sources;
    const tbody = $("sources-tbody");
    tbody.textContent = "";
    if (!sources.length) {
      const tr = document.createElement("tr");
      const td = document.createElement("td");
      td.colSpan = 5;
      td.className = "empty";
      td.textContent = "未发现数据源";
      tr.append(td);
      tbody.append(tr);
      return;
    }

    sources.forEach((s) => {
      const tr = document.createElement("tr");
      tr.addEventListener("click", () => {
        if (!s.supports_scope) {
          toast("该数据源按规则过滤，无需逐会话勾选");
          return;
        }
        openWhitelist(s.name);
      });

      const tdName = document.createElement("td");
      const wrap = document.createElement("div");
      wrap.className = "src-name";
      const light = document.createElement("span");
      light.className = "light " + (s.state || "ok");
      const lbl = document.createElement("span");
      lbl.textContent = s.label;
      wrap.append(light, lbl);
      tdName.append(wrap);
      if (s.error) {
        const err = document.createElement("div");
        err.className = "err-hint";
        err.textContent = s.error;
        err.title = s.error;
        tdName.append(err);
      }

      const tdScope = document.createElement("td");
      tdScope.className = s.enabled ? "" : "muted";
      tdScope.textContent = s.enabled ? s.scope_summary : "已停用";

      const tdToday = document.createElement("td");
      tdToday.textContent = String(s.today || 0);

      const tdLast = document.createElement("td");
      tdLast.className = "muted small";
      tdLast.textContent = fmtTime(s.last);

      const tdToggle = document.createElement("td");
      tdToggle.addEventListener("click", (e) => e.stopPropagation());
      const sw = document.createElement("label");
      sw.className = "switch";
      const input = document.createElement("input");
      input.type = "checkbox";
      input.checked = Boolean(s.enabled);
      input.setAttribute("aria-label", `启用 ${s.label}`);
      input.addEventListener("change", async () => {
        const want = input.checked;
        input.disabled = true;
        try {
          const res = await api("/api/sources", {
            method: "POST",
            body: JSON.stringify({ name: s.name, enabled: want }),
          });
          renderSources(res.sources);
          toast(`${s.label} 已${want ? "启用" : "停用"}`);
        } catch (err) {
          input.checked = !want;
          toast(`操作失败：${err.message}`);
        } finally {
          input.disabled = false;
        }
      });
      const slider = document.createElement("span");
      slider.className = "slider";
      sw.append(input, slider);
      tdToggle.append(sw);

      tr.append(tdName, tdScope, tdToday, tdLast, tdToggle);
      tbody.append(tr);
    });

    const sel = $("search-source");
    const prev = sel.value;
    sel.textContent = "";
    const allOpt = document.createElement("option");
    allOpt.value = "";
    allOpt.textContent = "全部来源";
    sel.append(allOpt);
    sources.forEach((s) => {
      const opt = document.createElement("option");
      opt.value = s.name;
      opt.textContent = s.label;
      sel.append(opt);
    });
    sel.value = prev;
  }

  async function refreshAll() {
    try {
      const [st, sr] = await Promise.all([api("/api/status"), api("/api/sources")]);
      renderStatus(st);
      renderSources(sr.sources || []);
    } catch (err) {
      toast(`加载失败：${err.message}`);
    }
  }

  async function openWhitelist(source) {
    activeSource = source;
    $("wl-search").value = "";
    $("wl-filter").value = "all";
    showTab("whitelist");
    await loadWhitelist();
  }

  function makeDefaultSwitch(labelText, checked, onChange) {
    const wrap = document.createElement("label");
    wrap.className = "toggle-label";
    const sw = document.createElement("label");
    sw.className = "switch";
    const inp = document.createElement("input");
    inp.type = "checkbox";
    inp.checked = Boolean(checked);
    inp.addEventListener("change", () => onChange(inp.checked, inp));
    const sl = document.createElement("span");
    sl.className = "slider";
    sw.append(inp, sl);
    const txt = document.createElement("span");
    txt.textContent = labelText;
    wrap.append(sw, txt);
    return wrap;
  }

  function renderWhitelist(data) {
    $("wl-title").textContent = `${data.label} 白名单`;
    const c = data.counts || {};
    $("wl-count").textContent = `${c.enabled || 0}/${c.total || 0} 已启用` + (c.deny ? ` · ${c.deny} 已拉黑` : "");

    const defBar = $("wl-defaults");
    defBar.textContent = "";
    defBar.append(makeDefaultSwitch("新发现默认全采", data.default_all, async (val, inp) => {
      inp.disabled = true;
      try {
        await api("/api/whitelist", {
          method: "POST",
          body: JSON.stringify({ source: data.source, default_all: val }),
        });
        toast(`已${val ? "开启" : "关闭"}新发现默认全采`);
        loadWhitelist();
      } catch (err) {
        inp.checked = !val;
        toast(`失败：${err.message}`);
      } finally {
        inp.disabled = false;
      }
    }));
    if (data.is_chat) {
      defBar.append(makeDefaultSwitch("未勾选会话 @我 兜底", data.mention_anywhere, async (val, inp) => {
        inp.disabled = true;
        try {
          await api("/api/whitelist", {
            method: "POST",
            body: JSON.stringify({ source: data.source, mention_anywhere: val }),
          });
          toast(`已${val ? "开启" : "关闭"} @我 兜底`);
          loadWhitelist();
        } catch (err) {
          inp.checked = !val;
          toast(`失败：${err.message}`);
        } finally {
          inp.disabled = false;
        }
      }));
    }

    const list = $("wl-list");
    list.textContent = "";
    const items = data.items || [];
    if (!items.length) {
      const empty = document.createElement("div");
      empty.className = "empty";
      empty.textContent = "没有匹配的会话";
      list.append(empty);
      return;
    }

    const choices = data.is_chat
      ? [["off", "不采"], ["related", "与我相关"], ["all", "全部"], ["deny", "拉黑"]]
      : [["off", "不采"], ["all", "全部"], ["deny", "拉黑"]];

    items.forEach((it) => {
      const row = document.createElement("div");
      row.className = "wl-row";

      const meta = document.createElement("div");
      meta.className = "wl-meta";
      const title = document.createElement("div");
      title.className = "wl-title";
      const name = document.createElement("span");
      name.textContent = it.name || it.id;
      title.append(name);
      if (it.new) {
        const b = document.createElement("span");
        b.className = "badge new";
        b.textContent = "新";
        title.append(b);
      }
      if (it.dm) {
        const b = document.createElement("span");
        b.className = "badge";
        b.textContent = "私聊";
        title.append(b);
      }
      if (it.state === "deny") {
        const b = document.createElement("span");
        b.className = "badge deny";
        b.textContent = "已拉黑";
        title.append(b);
      }
      const sub = document.createElement("div");
      sub.className = "small muted";
      sub.textContent = `${it.id} · ${it.events || 0} 条`;
      meta.append(title, sub);

      const seg = document.createElement("div");
      seg.className = "seg";
      choices.forEach(([val, label]) => {
        const btn = document.createElement("button");
        btn.type = "button";
        btn.textContent = label;
        if (it.state === val) {
          btn.classList.add("active");
          if (val === "deny") btn.classList.add("deny");
        }
        btn.addEventListener("click", async () => {
          if (it.state === val) return;
          try {
            const res = await api("/api/whitelist", {
              method: "POST",
              body: JSON.stringify({ source: data.source, id: it.id, state: val }),
            });
            if (res.sources) renderSources(res.sources);
            loadWhitelist();
          } catch (err) {
            toast(`修改失败：${err.message}`);
          }
        });
        seg.append(btn);
      });

      row.append(meta, seg);
      list.append(row);
    });
  }

  async function loadWhitelist() {
    if (!activeSource) return;
    const sf = $("wl-filter").value;
    const q = $("wl-search").value.trim();
    const params = new URLSearchParams({ source: activeSource, state: sf });
    if (q) params.set("q", q);
    try {
      const data = await api(`/api/whitelist?${params.toString()}`);
      renderWhitelist(data);
    } catch (err) {
      toast(`加载白名单失败：${err.message}`);
    }
  }

  async function doSearch() {
    const q = $("search-input").value.trim();
    const src = $("search-source").value;
    const box = $("search-results");
    const notes = $("search-notes");
    if (!q) {
      notes.textContent = "";
      box.innerHTML = '<div class="empty">输入关键词开始只读检索</div>';
      return;
    }
    box.innerHTML = '<div class="empty">检索中…</div>';
    const params = new URLSearchParams({ q, limit: "30" });
    if (src) params.set("source", src);
    try {
      const data = await api(`/api/search?${params.toString()}`);
      notes.textContent = (data.notes || []).join(" · ");
      const hits = data.hits || [];
      box.textContent = "";
      if (!hits.length) {
        const empty = document.createElement("div");
        empty.className = "empty";
        empty.textContent = "未找到匹配记录";
        box.append(empty);
        return;
      }
      hits.forEach((h) => {
        const el = document.createElement("div");
        el.className = "hit";
        const meta = document.createElement("div");
        meta.className = "hit-meta";
        const srcBadge = document.createElement("span");
        srcBadge.className = "badge";
        srcBadge.textContent = h.source || "";
        const conv = document.createElement("span");
        conv.textContent = h.conv_name || h.conv_id || "";
        const who = document.createElement("span");
        who.textContent = h.is_me ? "我" : (h.actor_name || "");
        const ts = document.createElement("span");
        ts.textContent = fmtTime(h.ts);
        meta.append(srcBadge, conv, who, ts);
        const body = document.createElement("div");
        body.className = "hit-text";
        body.textContent = h.text || "";
        el.append(meta, body);

        let ctxEl = null;
        el.addEventListener("click", async () => {
          if (ctxEl) {
            ctxEl.remove();
            ctxEl = null;
            return;
          }
          ctxEl = document.createElement("div");
          ctxEl.className = "ctx-box";
          ctxEl.textContent = "加载上下文…";
          el.append(ctxEl);
          try {
            const p = new URLSearchParams({ source: h.source, id: h.id, radius: "3" });
            const ctx = await api(`/api/context?${p.toString()}`);
            ctxEl.textContent = "";
            if (!ctx.found || !(ctx.events || []).length) {
              ctxEl.textContent = "未找到上下文";
              return;
            }
            ctx.events.forEach((ev) => {
              const m = document.createElement("div");
              m.className = "ctx-msg" + (ev.id === h.id && ev.source === h.source ? " anchor" : "");
              const hm = document.createElement("div");
              hm.className = "small muted";
              hm.textContent = `${ev.is_me ? "我" : (ev.actor_name || "未知")} · ${fmtTime(ev.ts)}`;
              const ht = document.createElement("div");
              ht.className = "hit-text";
              ht.textContent = ev.text || "";
              m.append(hm, ht);
              ctxEl.append(m);
            });
          } catch (err) {
            ctxEl.textContent = `加载失败：${err.message}`;
          }
        });
        box.append(el);
      });
    } catch (err) {
      box.textContent = "";
      const empty = document.createElement("div");
      empty.className = "empty";
      empty.textContent = `检索失败：${err.message}`;
      box.append(empty);
    }
  }

  document.querySelectorAll(".tab").forEach((btn) => {
    btn.addEventListener("click", () => showTab(btn.dataset.tab));
  });

  $("wl-back").addEventListener("click", () => showTab("sources"));
  $("wl-filter").addEventListener("change", loadWhitelist);
  $("wl-search").addEventListener("input", () => {
    clearTimeout(wlTimer);
    wlTimer = setTimeout(loadWhitelist, 180);
  });

  $("pause-select").addEventListener("change", async (e) => {
    const dur = e.target.value;
    e.target.value = "";
    if (!dur) return;
    try {
      const res = await api("/api/pause", {
        method: "POST",
        body: JSON.stringify({ duration: dur }),
      });
      renderStatus(res.status);
      toast("已暂停采集");
    } catch (err) {
      toast(`暂停失败：${err.message}`);
    }
  });

  $("resume-btn").addEventListener("click", async () => {
    try {
      const res = await api("/api/resume", { method: "POST", body: "{}" });
      renderStatus(res.status);
      toast("已恢复采集");
    } catch (err) {
      toast(`恢复失败：${err.message}`);
    }
  });

  $("refresh-btn").addEventListener("click", async () => {
    const btn = $("refresh-btn");
    btn.disabled = true;
    try {
      await api("/api/refresh", { method: "POST", body: "{}" });
      await refreshAll();
      toast("已请求刷新");
    } catch (err) {
      toast(`刷新失败：${err.message}`);
    } finally {
      btn.disabled = false;
    }
  });

  const modal = $("quiet-modal");
  $("quiet-btn").addEventListener("click", async () => {
    $("quiet-error").textContent = "";
    try {
      const s = await api("/api/settings");
      const q = s.quiet_hours || {};
      $("quiet-enabled").checked = Boolean(q.enabled);
      $("quiet-start").value = q.start || "22:00";
      $("quiet-end").value = q.end || "08:00";
    } catch (err) {
      $("quiet-error").textContent = err.message;
    }
    modal.showModal();
  });
  $("quiet-close").addEventListener("click", () => modal.close());
  $("quiet-cancel").addEventListener("click", () => modal.close());
  $("quiet-form").addEventListener("submit", async (e) => {
    e.preventDefault();
    $("quiet-error").textContent = "";
    try {
      await api("/api/settings", {
        method: "POST",
        body: JSON.stringify({
          quiet_hours_enabled: $("quiet-enabled").checked,
          quiet_hours_start: $("quiet-start").value,
          quiet_hours_end: $("quiet-end").value,
        }),
      });
      modal.close();
      await refreshAll();
      toast("休息时间已保存");
    } catch (err) {
      $("quiet-error").textContent = err.message;
    }
  });

  $("search-form").addEventListener("submit", (e) => {
    e.preventDefault();
    doSearch();
  });

  refreshAll();
  setInterval(() => {
    if (!$("view-sources").classList.contains("hidden")) {
      refreshAll();
    }
  }, 15000);
})();
</script>
</body>
</html>
"""
