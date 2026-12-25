"""agent session 插件：只读、增量读取 Cursor（Chat / Composer / Agent）的会话记录。

数据源：~/Library/Application Support/Cursor/User/globalStorage/state.vscdb（SQLite WAL 模式，
只读 URI mode=ro 打开，不写 WAL/SHM，避免与运行中的 Cursor 产生写锁冲突）。
- 会话头：composerHeaders 表（含 workspaceId、isSubagent、createdAt/lastUpdatedAt/checkpointAt、标题）
- 会话元数据：cursorDiskKV['composerData:<cid>']（workspaceIdentifier.uri.fsPath、trackedGitRepos 分支）
- 消息气泡：cursorDiskKV 主键前缀范围扫描 bubbleId:<cid>: .. bubbleId:<cid>;（走主键索引）
  - type=1 为用户消息，type=2 为 AI 消息（正文、thinking、toolFormerData 分属不同子 bubble）
- subagent：跳过 isSubagent=1，与 claude-session 跳过 isSidechain / subagent 目录保持一致。
"""
import json
import os
import re
import sqlite3
import sys
import time
from datetime import datetime, timezone
from pathlib import Path
from urllib.parse import unquote, urlparse

sys.path.insert(0, str(Path(__file__).resolve().parents[2]))
from memlog.fsutil import normalize_cwd  # noqa: E402
from memlog.filters import session_project_excluded as excluded  # noqa: E402  开发 memlog 的会话不进索引

def default_user_dir() -> str:
    if sys.platform == "win32":
        appdata = os.environ.get("APPDATA")
        if appdata:
            return str(Path(appdata) / "Cursor" / "User")
        return str(Path.home() / "AppData" / "Roaming" / "Cursor" / "User")
    return os.path.expanduser("~/Library/Application Support/Cursor/User")


DEFAULT_USER_DIR = default_user_dir()
BACKFILL_DAYS = float(os.environ.get("MEMLOG_BACKFILL_DAYS", "1"))
SQLITE_TIMEOUT = float(os.environ.get("MEMLOG_CURSOR_SQLITE_TIMEOUT", "5"))
MAX_CHARS = 8000
MAX_ACTIONS = 30

# Cursor 在用户气泡里注入的系统通知 / 标签
SKIP_PREFIXES = (
    "<",
    "Base directory for this skill:",
    "This session is being continued from a previous conversation",
    "[Request interrupted by user",
)
SLACK_ANGLE_PREFIXES = ("<http://", "<https://", "<@", "<#", "<mailto:")
LEADING_TS_TAG_RE = re.compile(r"^\s*<timestamp>[\s\S]*?</timestamp>\s*", re.I)
USER_QUERY_RE = re.compile(r"<user_query>\s*([\s\S]*?)\s*</user_query>", re.I)
SYSTEM_NOTIFICATION_RE = re.compile(r"^\s*<system_notification\b", re.I)

# 与 claude-session 对齐的有副作用动作抽取
EDIT_TOOLS = {"edit_file_v2", "edit_file", "write_file", "StrReplace", "Write", "Edit", "MultiEdit"}
SHELL_TOOLS = {"run_terminal_command_v2", "run_terminal_command", "Shell", "Bash"}
GIT_ACTION = re.compile(r"\b(git\s+(push|merge|cherry-pick|rebase|tag|revert)|gh\s+pr\s+(create|merge|edit))\b")
COMMIT_MSG = re.compile(r"git\s+commit\b.*?-m\s+(?:\"([^\"]+)\"|'([^']+)')", re.S)
COMMIT_HEREDOC = re.compile(r"git\s+commit\b.*?<<-?\s*'?EOF'?\s*\n\s*(.+)", re.S)
MCP_WRITE = re.compile(r"(post|put|patch|create|update|merge|push|delete|transition|add_.*comment)", re.I)
COMMAND_END = re.compile(r"\s(?:&&|\|\||\||;|2>&1|>)\s|\s--body(?:-file)?\b|\$\(|\n")


def emit(obj: dict) -> None:
    print(json.dumps(obj, ensure_ascii=False))


def db_path() -> Path:
    explicit = os.environ.get("MEMLOG_CURSOR_DB")
    if explicit:
        return Path(explicit).expanduser()
    user_dir = os.environ.get("MEMLOG_CURSOR_USER_DIR") or default_user_dir()
    return Path(user_dir).expanduser() / "globalStorage" / "state.vscdb"


def workspace_storage_dir(state_db: Path) -> Path:
    explicit = os.environ.get("MEMLOG_CURSOR_WORKSPACE_DIR")
    if explicit:
        return Path(explicit).expanduser()
    return state_db.parent.parent / "workspaceStorage"


def load_workspace_folders(ws_dir: Path) -> dict[str, str]:
    """workspaceStorage/<id>/workspace.json 的 folder URI → 本地路径映射（composerData 缺 fsPath 时的兜底）。"""
    mapping: dict[str, str] = {}
    if not ws_dir.is_dir():
        return mapping
    for entry in ws_dir.iterdir():
        wj = entry / "workspace.json"
        if not wj.is_file():
            continue
        try:
            data = json.loads(wj.read_text(encoding="utf-8"))
        except (OSError, ValueError):
            continue
        folder = data.get("folder") if isinstance(data, dict) else None
        if isinstance(folder, str) and folder:
            mapping[entry.name] = uri_to_path(folder)
    return mapping


def uri_to_path(uri: str) -> str:
    if not uri:
        return ""
    if uri.startswith("file://"):
        parsed = urlparse(uri)
        path = unquote(parsed.path)
        if re.match(r"^/[A-Za-z]:/", path):
            path = path[1:]
        return path
    return uri


def is_skipped(text: str) -> bool:
    if not text:
        return True
    if text.startswith("<"):
        return not text.startswith(SLACK_ANGLE_PREFIXES)
    return text.startswith(SKIP_PREFIXES)


def clean_user_text(text: str) -> str | None:
    """清理 Cursor 注入到用户气泡里的 <timestamp> / <system_notification> / <user_query> 包装。"""
    s = (text or "").strip()
    if not s:
        return None
    s = LEADING_TS_TAG_RE.sub("", s).strip()
    if not s or SYSTEM_NOTIFICATION_RE.match(s):
        return None
    m = USER_QUERY_RE.search(s)
    if m:
        s = m.group(1).strip()
    if is_skipped(s):
        return None
    return s


def short_command(cmd: str) -> str:
    return " ".join(COMMAND_END.split(cmd, 1)[0].split())[:120]


def _parse_tool_args(tfd: dict) -> dict:
    for key in ("params", "rawArgs"):
        val = tfd.get(key)
        if isinstance(val, dict):
            return val
        if isinstance(val, str) and val.strip():
            try:
                parsed = json.loads(val)
                if isinstance(parsed, dict):
                    return parsed
            except ValueError:
                continue
    return {}


def actions_of_bubble(bubble: dict) -> list[dict]:
    if bubble.get("type") != 2:
        return []
    tfd = bubble.get("toolFormerData")
    if not isinstance(tfd, dict):
        return []
    name = tfd.get("name") or ""
    if not name:
        return []
    inp = _parse_tool_args(tfd)
    if name in EDIT_TOOLS:
        target = (
            inp.get("relativeWorkspacePath")
            or inp.get("file_path")
            or inp.get("targetFile")
            or inp.get("path")
        )
        if target:
            return [{"kind": "edit", "target": str(target)}]
        return []
    if name in SHELL_TOOLS:
        cmd = str(inp.get("command") or "")
        if not cmd:
            return []
        m = COMMIT_MSG.search(cmd) or COMMIT_HEREDOC.search(cmd)
        if m:
            msg = next(g for g in m.groups() if g)
            return [{"kind": "commit", "target": msg.strip().splitlines()[0][:200]}]
        g = GIT_ACTION.search(cmd)
        if g:
            return [{"kind": "command", "target": short_command(cmd[g.start():])}]
        return []
    if name.startswith("mcp-") or name.startswith("mcp__"):
        tail = name.split("__")[-1] if "__" in name else name.split("-", 2)[-1]
        if MCP_WRITE.search(tail):
            hint = inp.get("path") or inp.get("title") or inp.get("issue_number") or ""
            return [{"kind": "tool", "target": f"{name} {hint}".strip()[:200]}]
    return []


def merge_actions(pending: list[dict], new: list[dict]) -> list[dict]:
    for a in new:
        if a not in pending:
            pending.append(a)
    return pending[-MAX_ACTIONS:]


def session_name(cwd: str, branch: str, title: str, fallback_id: str, home: str | None = None) -> str:
    """会话可读名：仓库 · 工作区 · 分支（与 claude-session 对齐），无 cwd 时退回标题或会话 ID。"""
    branch = (branch or "").split("/", 1)[-1] if "/" in (branch or "") else (branch or "")
    if branch == "HEAD":
        branch = ""
    title = (title or "").strip()
    if not cwd:
        base = title or fallback_id
        return f"{base} · {branch}" if branch and branch.lower() != base.lower() else base
    cwd_norm = cwd.replace("\\", "/")
    home_norm = (home or os.path.expanduser("~")).replace("\\", "/").rstrip("/")
    workspace = ""
    if "/.claude/worktrees/" in cwd_norm:
        root, rest = cwd_norm.split("/.claude/worktrees/", 1)
        repo, workspace = os.path.basename(root.rstrip("/")), rest.split("/")[0]
    elif cwd_norm.startswith(f"{home_norm}/orca/workspaces/"):
        parts = cwd_norm[len(f"{home_norm}/orca/workspaces/"):].split("/")
        repo, workspace = parts[0], parts[1] if len(parts) > 1 else ""
    else:
        repo = "~" if cwd_norm.rstrip("/") == home_norm else os.path.basename(cwd_norm.rstrip("/"))
    labels = [x for x in (workspace, branch) if x]
    if len(labels) == 2 and labels[0].lower() == labels[1].lower():
        labels = labels[:1]
    if title and title.lower() not in {repo.lower(), *(x.lower() for x in labels)}:
        labels.append(title[:60])
    return " · ".join([repo, *labels])


def unit_of(cwd: str, session_id: str) -> dict:
    unit_id = cwd or session_id
    parts = [p for p in (unit_id or "").replace("\\", "/").split("/") if p]
    name = " · ".join(parts[-2:]) if parts else (unit_id or "")
    return {"id": unit_id, "name": name, "kind": "directory"}


def parse_ts(value: str | None, fallback_ms: int | None = None) -> tuple[str, float] | None:
    if isinstance(value, str) and value.strip():
        try:
            dt = datetime.fromisoformat(value.strip().replace("Z", "+00:00"))
            if dt.tzinfo is None:
                dt = dt.replace(tzinfo=timezone.utc)
            return dt.astimezone(timezone.utc).isoformat(), dt.timestamp()
        except ValueError:
            pass
    if isinstance(fallback_ms, (int, float)) and fallback_ms > 0:
        dt = datetime.fromtimestamp(fallback_ms / 1000.0, tz=timezone.utc)
        return dt.isoformat(), dt.timestamp()
    return None


def _decode_json(val) -> dict | None:
    if val is None:
        return None
    if isinstance(val, bytes):
        val = val.decode("utf-8", "ignore")
    if not isinstance(val, str) or not val:
        return None
    try:
        obj = json.loads(val)
    except ValueError:
        return None
    return obj if isinstance(obj, dict) else None


def _extract_meta(composer_data: dict | None, header_val: dict | None,
                  ws_id: str, ws_folders: dict[str, str]) -> tuple[str, str, str]:
    """返回 (cwd, branch, title)。"""
    cwd = ""
    branch = ""
    title = ""
    if composer_data:
        title = str(composer_data.get("name") or "").strip()
        ws_ident = composer_data.get("workspaceIdentifier")
        if isinstance(ws_ident, dict):
            uri = ws_ident.get("uri")
            if isinstance(uri, dict):
                cwd = str(uri.get("fsPath") or "") or uri_to_path(str(uri.get("external") or ""))
        repos = composer_data.get("trackedGitRepos")
        if isinstance(repos, list) and repos:
            first = repos[0]
            if isinstance(first, dict):
                if not cwd and first.get("repoPath"):
                    cwd = str(first["repoPath"])
                branches = first.get("branches")
                if isinstance(branches, list) and branches:
                    best = max(
                        (b for b in branches if isinstance(b, dict) and b.get("branchName")),
                        key=lambda b: b.get("lastInteractionAt") or 0,
                        default=None,
                    )
                    if best:
                        branch = str(best["branchName"])
    if not title and header_val:
        title = str(header_val.get("name") or "").strip()
    if not cwd and header_val:                     # 新版 Cursor 有的会话只在会话头里记工作目录
        ws_ident = header_val.get("workspaceIdentifier")
        uri = ws_ident.get("uri") if isinstance(ws_ident, dict) else None
        if isinstance(uri, dict):
            cwd = str(uri.get("fsPath") or "") or uri_to_path(str(uri.get("external") or ""))
    if not cwd and ws_id and ws_id in ws_folders:
        cwd = ws_folders[ws_id]
    return normalize_cwd(cwd), branch, title


def _open_readonly(path: Path) -> sqlite3.Connection:
    conn = sqlite3.connect(f"{path.as_uri()}?mode=ro", uri=True, timeout=SQLITE_TIMEOUT)
    conn.execute("pragma query_only = on")
    return conn


def _table_columns(conn: sqlite3.Connection, table: str) -> set[str]:
    try:
        return {r[1] for r in conn.execute(f"pragma table_info({table})").fetchall()}
    except sqlite3.Error:
        return set()


def _header_mark(created_at, last_updated_at, checkpoint_at) -> int:
    vals = [int(v) for v in (created_at, last_updated_at, checkpoint_at) if isinstance(v, (int, float)) and v > 0]
    return max(vals) if vals else 0


def _collect_headers(conn: sqlite3.Connection) -> list[dict] | None:
    """读取会话头清单。缺少 composerHeaders 时尝试退回 cursorDiskKV 的 composerData:*。"""
    cols = _table_columns(conn, "composerHeaders")
    if cols and "composerId" in cols:
        wanted = ["composerId", "workspaceId", "createdAt", "lastUpdatedAt", "checkpointAt", "isSubagent", "value"]
        select_exprs = [c if c in cols else f"NULL AS {c}" for c in wanted]
        rows = conn.execute(f"select {', '.join(select_exprs)} from composerHeaders").fetchall()
        out = []
        for cid, wsid, cat, uat, ckat, sub, val in rows:
            if not cid:
                continue
            out.append({
                "cid": str(cid),
                "ws_id": str(wsid or ""),
                "created_at": cat,
                "mark": _header_mark(cat, uat, ckat),
                "is_subagent": bool(sub),
                "header_val": _decode_json(val),
            })
        return out
    kv_cols = _table_columns(conn, "cursorDiskKV")
    if not {"key", "value"} <= kv_cols:
        return None
    rows = conn.execute(
        "select key, value from cursorDiskKV where key >= 'composerData:' and key < 'composerData;'"
    ).fetchall()
    out = []
    for key, val in rows:
        obj = _decode_json(val)
        if not obj:
            continue
        cid = str(obj.get("composerId") or key.split(":", 1)[1])
        ws_ident = obj.get("workspaceIdentifier")
        ws_id = str(ws_ident.get("id") or "") if isinstance(ws_ident, dict) else ""
        out.append({
            "cid": cid,
            "ws_id": ws_id,
            "created_at": obj.get("createdAt"),
            "mark": _header_mark(
                obj.get("createdAt"),
                obj.get("lastUpdatedAt"),
                obj.get("conversationCheckpointLastUpdatedAt"),
            ),
            "is_subagent": bool(obj.get("isSubagent")),
            "header_val": obj,
        })
    return out


def to_event(bubble: dict, bubble_id: str, cid: str, cwd: str, branch: str, title: str,
             fallback_ms: int | None) -> dict | None:
    btype = bubble.get("type")
    if btype not in (1, 2):
        return None
    raw_text = (bubble.get("text") or "").strip()
    if not raw_text:
        return None
    if btype == 1:
        text = clean_user_text(raw_text)
        if not text:
            return None
        actor = {"id": "me", "name": "我", "is_me": True}
    else:
        if is_skipped(raw_text):
            return None
        text = raw_text
        actor = {"id": "agent", "name": "agent", "is_me": False}
    parsed = parse_ts(bubble.get("createdAt"), fallback_ms=fallback_ms)
    if not parsed:
        return None
    ts_iso, _ = parsed
    return {
        "id": f"{cid}:{bubble_id}",
        "conversation": {
            "id": cid,
            "name": session_name(cwd, branch, title, cid),
            "kind": "agent-session",
            "unit": unit_of(cwd, cid),
        },
        "ts": ts_iso,
        "actor": actor,
        "text": text[:MAX_CHARS],
        "thread_id": cid,
        "capture": "file",
        "extra": {
            "cwd": cwd or None,
            "branch": branch,
            "title": title or None,
            "truncated": len(text) > MAX_CHARS,
        },
    }


def _bubble_sort_key(item: tuple[str, dict, float]) -> tuple[float, str]:
    bid, _, ts_epoch = item
    return (ts_epoch, bid)


def run() -> None:
    cursor = json.loads(os.environ.get("MEMLOG_CURSOR") or "null") or {}
    sessions_state = dict(cursor.get("sessions") or {})
    cutoff = time.time() - BACKFILL_DAYS * 86400

    path = db_path()
    if not path.is_file():
        emit({"type": "cursor", "value": {"sessions": sessions_state}})
        return

    try:
        conn = _open_readonly(path)
    except sqlite3.Error as exc:
        emit({"type": "error", "message": f"无法只读打开 Cursor state.vscdb：{exc}"})
        return

    try:
        kv_cols = _table_columns(conn, "cursorDiskKV")
        if not {"key", "value"} <= kv_cols:
            emit({"type": "error", "message": "Cursor state.vscdb 缺少 cursorDiskKV 表，跳过本轮"})
            return
        headers = _collect_headers(conn)
        if headers is None:
            emit({"type": "error", "message": "Cursor state.vscdb 缺少会话表结构，跳过本轮"})
            return

        ws_folders = load_workspace_folders(workspace_storage_dir(path))
        reported_units: set[str] = set()

        for h in headers:
            if h["is_subagent"]:
                continue
            cid = h["cid"]
            mark = h["mark"]
            prev = sessions_state.get(cid)
            first_read = prev is None

            # 首次运行：会话最新时间早于回填窗口，直接记下 mark 跳过，不扫 bubbleId
            if first_read and mark and (mark / 1000.0) < cutoff:
                sessions_state[cid] = {"mark": mark, "last_ts": "", "seen_at_ts": [], "pending": []}
                continue

            # 增量跳过：头记录的时间戳没推进就不再扫 bubbleId
            if prev is not None and mark and mark <= (prev.get("mark") or 0):
                continue

            cd_row = conn.execute(
                "select value from cursorDiskKV where key = ?", (f"composerData:{cid}",)
            ).fetchone()
            composer_data = _decode_json(cd_row[0]) if cd_row else None
            if composer_data and composer_data.get("isSubagent"):
                continue

            cwd, branch, title = _extract_meta(composer_data, h["header_val"], h["ws_id"], ws_folders)
            if cwd and excluded(cwd):
                sessions_state[cid] = {"mark": mark, "last_ts": (prev or {}).get("last_ts", ""), "seen_at_ts": [], "pending": []}
                continue

            brows = conn.execute(
                "select key, value from cursorDiskKV where key >= ? and key < ?",
                (f"bubbleId:{cid}:", f"bubbleId:{cid};"),
            ).fetchall()

            if not brows:
                sessions_state[cid] = {
                    "mark": mark,
                    "last_ts": (prev or {}).get("last_ts", ""),
                    "seen_at_ts": list((prev or {}).get("seen_at_ts") or []),
                    "pending": list((prev or {}).get("pending") or []),
                }
                continue

            parsed_bubbles: list[tuple[str, dict, float]] = []
            for key, raw_val in brows:
                bubble = _decode_json(raw_val)
                if not bubble:
                    continue
                bid = key.split(":", 2)[2] if key.count(":") >= 2 else key
                ts_info = parse_ts(bubble.get("createdAt"), fallback_ms=h["created_at"])
                if not ts_info:
                    continue
                parsed_bubbles.append((bid, bubble, ts_info[1]))

            parsed_bubbles.sort(key=_bubble_sort_key)

            last_ts = (prev or {}).get("last_ts") or ""
            seen_at_ts = set((prev or {}).get("seen_at_ts") or [])
            pending = list((prev or {}).get("pending") or [])

            for bid, bubble, ts_epoch in parsed_bubbles:
                ts_iso, _ = parse_ts(bubble.get("createdAt"), fallback_ms=h["created_at"])
                if last_ts:
                    if ts_iso < last_ts:
                        continue
                    if ts_iso == last_ts and bid in seen_at_ts:
                        continue

                acts = actions_of_bubble(bubble)
                if acts:
                    pending = merge_actions(pending, acts)

                ev = to_event(bubble, bid, cid, cwd, branch, title, h["created_at"])
                if ev:
                    if not ev["actor"]["is_me"] and pending:
                        ev["extra"]["actions"] = pending
                        pending = []
                    if not (first_read and ts_epoch < cutoff):
                        unit = ev["conversation"]["unit"]
                        if unit["id"] not in reported_units:
                            reported_units.add(unit["id"])
                            emit({"type": "conversation", "conversation": unit})
                        emit({"type": "event", "event": ev})

                if ts_iso > last_ts:
                    last_ts = ts_iso
                    seen_at_ts = {bid}
                elif ts_iso == last_ts:
                    seen_at_ts.add(bid)

            sessions_state[cid] = {
                "mark": mark,
                "last_ts": last_ts,
                "seen_at_ts": sorted(seen_at_ts),
                "pending": pending[-MAX_ACTIONS:],
            }
    except sqlite3.Error as exc:
        emit({"type": "error", "message": f"读取 Cursor state.vscdb 失败：{exc}"})
        return
    finally:
        conn.close()

    emit({"type": "cursor", "value": {"sessions": sessions_state}})


if __name__ == "__main__":
    for _stream in (sys.stdout, sys.stderr):
        if hasattr(_stream, "reconfigure"):
            try:
                _stream.reconfigure(encoding="utf-8", errors="replace")
            except (OSError, ValueError):
                pass
    run()
