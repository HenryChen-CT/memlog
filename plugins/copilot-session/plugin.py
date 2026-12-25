"""agent session 插件：只读、增量读取 GitHub Copilot（CLI + VS Code Copilot Chat）的本地会话记录。

已核实并覆盖的本地数据源：
1. Copilot CLI (`~/.copilot/`):
   - `session-state/<sid>/events.jsonl`（主来源，含 `session.start` / `user.message` / `assistant.message` / `tool.execution_start`）
     与同目录 `workspace.yaml`（cwd、branch、name 元数据）
   - `session-store.db`（只读 `mode=ro`，仅补充未出现在 `session-state/<sid>/events.jsonl` 中的历史会话 `sessions` / `turns`，按 session_id 去重）
2. VS Code Copilot Chat (`~/Library/Application Support/Code/User/`):
   - `workspaceStorage/<ws_id>/chatSessions/*.json` 与 `*.jsonl`（新版 VS Code 的增量日志，见 load_vscode_session；配合 `workspace.json` 的 folder URI 归属项目）
   - `globalStorage/emptyWindowChatSessions/*.json`、`*.jsonl`（无工作区目录的窗口聊天）
   - 仅采集属于 GitHub Copilot 的会话（`responderUsername == "GitHub Copilot"` 或请求 `agent` 属于 `GitHub.copilot-chat`），避免混入非 Copilot 扩展的聊天。

未覆盖说明：
- JetBrains Copilot (`~/.config/github-copilot/copilot-intellij.db` 本机 `state` 表 0 行，无已核实聊天格式，不猜测)
"""
import hashlib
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
from memlog.fsutil import normalize_cwd, replace_file  # noqa: E402
from memlog.filters import session_project_excluded as excluded  # noqa: E402  开发 memlog 的会话不进索引

def default_vscode_user_dir() -> str:
    if sys.platform == "win32":
        appdata = os.environ.get("APPDATA")
        if appdata:
            return str(Path(appdata) / "Code" / "User")
        return str(Path.home() / "AppData" / "Roaming" / "Code" / "User")
    return os.path.expanduser("~/Library/Application Support/Code/User")


DEFAULT_CLI_DIR = os.path.expanduser("~/.copilot")
DEFAULT_VSCODE_USER_DIR = default_vscode_user_dir()
BACKFILL_DAYS = float(os.environ.get("MEMLOG_BACKFILL_DAYS", "1"))
SQLITE_TIMEOUT = float(os.environ.get("MEMLOG_COPILOT_SQLITE_TIMEOUT", "5"))
MAX_CHARS = 8000
MAX_ACTIONS = 30
# 游标经 MEMLOG_CURSOR 环境变量传入（macOS ARG_MAX 约 1MB，且所有 env 共用），
# 超过阈值时将大状态溢写到 MEMLOG_STATE_DIR 下的不可变版本文件，保留最后已确认版本，
# 核心未确认写入新游标时旧指针仍指向完整旧快照，失败重跑不丢事件。
MAX_INLINE_CURSOR_BYTES = 16384
COPILOT_STATE_PREFIX = "copilot-session-state-"
MAX_STATE_FILES = 4

# 系统注入 / 中断噪声前缀（与 claude-session / cursor-session 对齐）
SKIP_PREFIXES = (
    "<",
    "Base directory for this skill:",
    "This session is being continued from a previous conversation",
    "[Request interrupted by user",
)
SLACK_ANGLE_PREFIXES = ("<http://", "<https://", "<@", "<#", "<mailto:")
COPILOT_USER_SKIP_SOURCES = {"memory", "system", "internal", "subagent"}

# 有副作用动作抽取（与 claude-session / cursor-session 对齐）
CLI_EDIT_TOOLS = {"edit", "create", "write", "edit_file", "write_file", "replace_string", "multi_replace_string"}
CLI_SHELL_TOOLS = {"bash", "shell", "run_in_terminal", "powershell"}
VSC_EDIT_TOOLS = {
    "copilot_replaceString", "copilot_multiReplaceString", "copilot_createFile",
    "copilot_editFile", "copilot_insertEdit",
}
VSC_SHELL_TOOLS = {"run_in_terminal", "copilot_runInTerminal"}

GIT_ACTION = re.compile(r"\b(git\s+(push|merge|cherry-pick|rebase|tag|revert)|gh\s+pr\s+(create|merge|edit))\b")
COMMIT_MSG = re.compile(r"git\s+commit\b.*?-m\s+(?:\"([^\"]+)\"|'([^']+)')", re.S)
COMMIT_HEREDOC = re.compile(r"git\s+commit\b.*?<<-?\s*'?EOF'?\s*\n\s*(.+)", re.S)
MCP_WRITE = re.compile(r"(post|put|patch|create|update|merge|push|delete|transition|add_.*comment)", re.I)
COMMAND_END = re.compile(r"\s(?:&&|\|\||\||;|2>&1|>)\s|\s--body(?:-file)?\b|\$\(|\n")
COPILOT_AGENT_PREFIXES = ("github.copilot",)


def emit(obj: dict) -> None:
    print(json.dumps(obj, ensure_ascii=False))


def cli_dir() -> Path:
    explicit = os.environ.get("MEMLOG_COPILOT_CLI_DIR")
    return Path(explicit).expanduser() if explicit else Path(DEFAULT_CLI_DIR)


def cli_db_path() -> Path:
    explicit = os.environ.get("MEMLOG_COPILOT_CLI_DB")
    return Path(explicit).expanduser() if explicit else cli_dir() / "session-store.db"


def vscode_user_dir() -> Path:
    explicit = os.environ.get("MEMLOG_COPILOT_VSCODE_USER_DIR")
    return Path(explicit).expanduser() if explicit else Path(default_vscode_user_dir())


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


def short_command(cmd: str) -> str:
    return " ".join(COMMAND_END.split(cmd, 1)[0].split())[:120]


def _shell_actions(cmd: str) -> list[dict]:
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


def _mcp_write_action(name: str, inp: dict | None = None) -> list[dict]:
    if not name:
        return []
    tail = ""
    if name.startswith("mcp__"):
        tail = name.split("__")[-1]
    elif name.startswith("mcp_") or name.startswith("mcp-"):
        tail = name.split("_", 2)[-1] if "_" in name else name.split("-", 2)[-1]
    else:
        return []
    if not MCP_WRITE.search(tail):
        return []
    inp = inp if isinstance(inp, dict) else {}
    hint = inp.get("path") or inp.get("title") or inp.get("issue_number") or ""
    return [{"kind": "tool", "target": f"{name} {hint}".strip()[:200]}]


def merge_actions(pending: list[dict], new: list[dict]) -> list[dict]:
    for a in new:
        if a not in pending:
            pending.append(a)
    return pending[-MAX_ACTIONS:]


def parse_ts(value) -> tuple[str, float] | None:
    if isinstance(value, str) and value.strip():
        try:
            dt = datetime.fromisoformat(value.strip().replace("Z", "+00:00"))
            if dt.tzinfo is None:
                dt = dt.replace(tzinfo=timezone.utc)
            return dt.astimezone(timezone.utc).isoformat(), dt.timestamp()
        except ValueError:
            return None
    if isinstance(value, (int, float)) and value > 0:
        # 毫秒时间戳与秒时间戳区分
        sec = value / 1000.0 if value > 1e11 else float(value)
        dt = datetime.fromtimestamp(sec, tz=timezone.utc)
        return dt.isoformat(), dt.timestamp()
    return None


def session_name(cwd: str, branch: str, title: str, fallback_id: str, home: str | None = None) -> str:
    """会话可读名：仓库 · 工作区 · 分支（与 claude-session / cursor-session 对齐）。"""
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


def _build_event(event_id: str, conv_id: str, cwd: str, branch: str, title: str,
                 ts_iso: str, text: str, *, is_me: bool, client: str,
                 actions: list[dict] | None = None) -> dict:
    extra: dict = {
        "cwd": cwd or None,
        "branch": branch,
        "title": title or None,
        "client": client,
        "truncated": len(text) > MAX_CHARS,
    }
    if actions:
        extra["actions"] = actions
    return {
        "id": event_id,
        "conversation": {
            "id": conv_id,
            "name": session_name(cwd, branch, title, conv_id),
            "kind": "agent-session",
            "unit": unit_of(cwd, conv_id),
        },
        "ts": ts_iso,
        "actor": {"id": "me", "name": "我", "is_me": True} if is_me else {"id": "agent", "name": "agent", "is_me": False},
        "text": text[:MAX_CHARS],
        "thread_id": conv_id,
        "capture": "file",
        "extra": extra,
    }


def _emit_with_unit(ev: dict, reported_units: set[str]) -> None:
    unit = ev["conversation"]["unit"]
    if unit["id"] not in reported_units:
        reported_units.add(unit["id"])
        emit({"type": "conversation", "conversation": unit})
    emit({"type": "event", "event": ev})


# ---------------------------------------------------------------------------
# 1. Copilot CLI: ~/.copilot/session-state/<sid>/events.jsonl + workspace.yaml
# ---------------------------------------------------------------------------

def parse_simple_yaml(path: Path) -> dict[str, str]:
    """解析 workspace.yaml 顶层 key: value 标量字段，无第三方依赖。"""
    out: dict[str, str] = {}
    if not path.is_file():
        return out
    try:
        raw = path.read_text(encoding="utf-8", errors="ignore")
    except OSError:
        return out
    for line in raw.splitlines():
        if not line or line.startswith((" ", "\t", "#")) or ":" not in line:
            continue
        k, v = line.split(":", 1)
        k = k.strip()
        v = v.strip()
        if len(v) >= 2 and v[0] == v[-1] and v[0] in ("'", '"'):
            v = v[1:-1]
        if k and v:
            out[k] = v
    return out


def cli_actions_of(obj: dict) -> list[dict]:
    """从 Copilot CLI 的 tool.execution_start / assistant.message.toolRequests 抽取写操作。"""
    etype = obj.get("type")
    data = obj.get("data")
    if not isinstance(data, dict):
        return []
    if data.get("parentToolCallId") or data.get("agentTaskId"):
        return []
    tools: list[tuple[str, dict]] = []
    if etype == "tool.execution_start":
        name = str(data.get("toolName") or "")
        args = data.get("arguments")
        if name:
            tools.append((name, args if isinstance(args, dict) else {}))
    elif etype == "assistant.message":
        for tr in data.get("toolRequests") or []:
            if not isinstance(tr, dict):
                continue
            name = str(tr.get("name") or "")
            args = tr.get("arguments")
            if isinstance(args, str):
                try:
                    args = json.loads(args)
                except ValueError:
                    args = {}
            if name:
                tools.append((name, args if isinstance(args, dict) else {}))
    out: list[dict] = []
    for name, inp in tools:
        low = name.lower()
        if low in CLI_EDIT_TOOLS:
            target = inp.get("path") or inp.get("file_path") or inp.get("targetFile") or inp.get("file")
            if target:
                out.append({"kind": "edit", "target": str(target)})
        elif low in CLI_SHELL_TOOLS:
            cmd = str(inp.get("command") or "")
            out.extend(_shell_actions(cmd))
        else:
            out.extend(_mcp_write_action(name, inp))
    return out


def _collect_cli_events_jsonl(state_root: Path, files_state: dict, pending_state: dict,
                              cutoff: float, reported_units: set[str]) -> set[str]:
    """增量扫描 ~/.copilot/session-state/<sid>/events.jsonl，返回已由 events.jsonl 覆盖的 session_id 集合。"""
    covered: set[str] = set()
    if not state_root.is_dir():
        return covered
    try:
        entries = sorted(state_root.iterdir())
    except OSError:
        return covered

    for entry in entries:
        if not entry.is_dir():
            continue
        ej = entry / "events.jsonl"
        if not ej.is_file():
            continue
        sid = entry.name
        covered.add(sid)

        ws = parse_simple_yaml(entry / "workspace.yaml")
        cwd = normalize_cwd(ws.get("cwd") or ws.get("git_root") or "")
        branch = ws.get("branch") or ""
        title = ws.get("name") or ""

        key = str(ej)
        try:
            size = ej.stat().st_size
            mtime = ej.stat().st_mtime
        except OSError:
            continue

        start = files_state.get(key)
        first_read = start is None
        if first_read:
            if mtime < cutoff:
                files_state[key] = size
                continue
            start = 0
        if size < start:
            # 文件被截断 / 重写：从头重读并清旧 pending
            start = 0
            pending_state.pop(key, None)
        if size == start:
            continue

        if cwd and excluded(cwd):
            files_state[key] = size
            pending_state.pop(key, None)
            continue

        try:
            with ej.open("rb") as f:
                f.seek(start)
                data = f.read()
        except OSError:
            continue
        end = data.rfind(b"\n") + 1
        if end <= 0:
            continue

        pending = list(pending_state.get(key) or [])
        line_offset = start
        for raw in data[:end].splitlines(keepends=True):
            this_offset = line_offset
            line_offset += len(raw)
            try:
                obj = json.loads(raw)
            except ValueError:
                continue
            if not isinstance(obj, dict):
                continue
            etype = obj.get("type")
            d = obj.get("data")
            if not isinstance(d, dict):
                continue

            if etype == "session.start":
                ctx = d.get("context")
                if isinstance(ctx, dict):
                    cwd = cwd or normalize_cwd(str(ctx.get("cwd") or ctx.get("gitRoot") or ""))
                    branch = branch or str(ctx.get("branch") or "")
                    if cwd and excluded(cwd):
                        files_state[key] = start + end
                        pending_state.pop(key, None)
                        break
                continue

            # 子代理事件跳过，与 claude-session / cursor-session 一致
            if d.get("parentToolCallId") or d.get("agentTaskId"):
                continue

            acts = cli_actions_of(obj)
            if acts:
                pending = merge_actions(pending, acts)

            if etype not in ("user.message", "assistant.message"):
                continue
            if etype == "user.message":
                src = d.get("source")
                if isinstance(src, str) and src.lower() in COPILOT_USER_SKIP_SOURCES:
                    continue

            content = str(d.get("content") or "").strip()
            if not content or is_skipped(content):
                continue

            ts_info = parse_ts(obj.get("timestamp"))
            if not ts_info:
                continue
            ts_iso, ts_epoch = ts_info

            if cwd and excluded(cwd):
                continue

            is_me = etype == "user.message"
            ev_actions = None
            if not is_me and pending:
                ev_actions = pending
                pending = []

            if first_read and ts_epoch < cutoff:
                continue

            ev_id = str(obj.get("id") or d.get("messageId") or f"off:{this_offset}")
            ev = _build_event(
                f"cli:{sid}:{ev_id}", sid, cwd, branch, title, ts_iso, content,
                is_me=is_me, client="copilot-cli", actions=ev_actions,
            )
            _emit_with_unit(ev, reported_units)

        files_state[key] = start + end
        if pending:
            pending_state[key] = pending[-MAX_ACTIONS:]
        else:
            pending_state.pop(key, None)
    return covered


# ---------------------------------------------------------------------------
# 2. Copilot CLI fallback: ~/.copilot/session-store.db (只读, 仅补未在 events.jsonl 中的会话)
# ---------------------------------------------------------------------------

def _open_readonly(path: Path) -> sqlite3.Connection:
    conn = sqlite3.connect(f"{path.as_uri()}?mode=ro", uri=True, timeout=SQLITE_TIMEOUT)
    conn.execute("pragma query_only = on")
    return conn


def _table_columns(conn: sqlite3.Connection, table: str) -> set[str]:
    return {r[1] for r in conn.execute(f"pragma table_info({table})").fetchall()}


def _collect_cli_store_db(db_file: Path, covered_sids: set[str], db_state: dict,
                          cutoff: float, reported_units: set[str]) -> str | None:
    """只读采集 session-store.db 中未被 session-state/<sid>/events.jsonl 覆盖的会话。返回错误信息或 None。"""
    if not db_file.is_file():
        return None
    try:
        conn = _open_readonly(db_file)
    except sqlite3.Error as exc:
        return f"无法只读打开 Copilot session-store.db：{exc}"

    try:
        s_cols = _table_columns(conn, "sessions")
        t_cols = _table_columns(conn, "turns")
        if not {"id"} <= s_cols or not {"session_id", "turn_index", "user_message", "assistant_response"} <= t_cols:
            return None

        wanted = ["id", "cwd", "branch", "summary", "created_at", "updated_at"]
        exprs = [c if c in s_cols else f"NULL AS {c}" for c in wanted]
        sessions = conn.execute(f"select {', '.join(exprs)} from sessions").fetchall()

        for sid, cwd, branch, summary, created_at, updated_at in sessions:
            sid = str(sid or "")
            if not sid or sid in covered_sids:
                continue
            cwd = normalize_cwd(str(cwd or ""))
            branch = str(branch or "")
            title = str(summary or "").strip()

            mark = str(updated_at or created_at or "")
            prev = db_state.get(sid)
            first_read = prev is None

            if first_read and mark:
                ts_mark = parse_ts(mark)
                if ts_mark and ts_mark[1] < cutoff:
                    db_state[sid] = {"mark": mark, "last_turn": -1, "min_ts": cutoff}
                    continue

            if cwd and excluded(cwd):
                db_state[sid] = {"mark": mark, "last_turn": (prev or {}).get("last_turn", -1)}
                continue

            prev_last_turn = (prev or {}).get("last_turn", -1)
            prev_had_asst = bool((prev or {}).get("last_had_asst", False))
            min_ts = (prev or {}).get("min_ts")
            if first_read:
                min_ts = cutoff
            if prev is not None and mark and mark == prev.get("mark") and prev_had_asst:
                continue

            # 如果上一轮最后一条 turn 只有 user_message 还没有 assistant_response，本轮重查该 turn 补齐回复
            min_turn = prev_last_turn if (prev is not None and not prev_had_asst and prev_last_turn >= 0) else prev_last_turn + 1
            trows = conn.execute(
                "select turn_index, user_message, assistant_response, timestamp from turns "
                "where session_id = ? and turn_index >= ? order by turn_index asc",
                (sid, min_turn),
            ).fetchall()

            last_turn = prev_last_turn
            last_had_asst = prev_had_asst
            for turn_index, umsg, amsg, tts in trows:
                ti = int(turn_index)
                ts_info = parse_ts(tts) or parse_ts(updated_at) or parse_ts(created_at)
                if not ts_info:
                    continue
                ts_iso, ts_epoch = ts_info

                u_text = str(umsg or "").strip()
                a_text = str(amsg or "").strip()

                if not (min_ts is not None and ts_epoch < min_ts):
                    if u_text and not is_skipped(u_text) and ti > prev_last_turn:
                        ev = _build_event(
                            f"clidb:{sid}:t{ti}:u", sid, cwd, branch, title, ts_iso, u_text,
                            is_me=True, client="copilot-cli-db",
                        )
                        _emit_with_unit(ev, reported_units)
                    if a_text and not is_skipped(a_text):
                        ev = _build_event(
                            f"clidb:{sid}:t{ti}:a", sid, cwd, branch, title, ts_iso, a_text,
                            is_me=False, client="copilot-cli-db",
                        )
                        _emit_with_unit(ev, reported_units)

                last_turn = max(last_turn, ti)
                last_had_asst = bool(a_text)

            entry = {"mark": mark, "last_turn": last_turn, "last_had_asst": last_had_asst}
            if min_ts is not None:
                entry["min_ts"] = min_ts
            db_state[sid] = entry
    except sqlite3.Error as exc:
        return f"读取 Copilot session-store.db 失败：{exc}"
    finally:
        conn.close()
    return None


# ---------------------------------------------------------------------------
# 3. VS Code Copilot Chat: workspaceStorage/*/chatSessions/*.json + emptyWindowChatSessions/*.json
# ---------------------------------------------------------------------------

def load_vscode_workspace_folders(ws_root: Path) -> dict[str, str]:
    mapping: dict[str, str] = {}
    if not ws_root.is_dir():
        return mapping
    for entry in ws_root.iterdir():
        wj = entry / "workspace.json"
        if not wj.is_file():
            continue
        try:
            data = json.loads(wj.read_text(encoding="utf-8"))
        except (OSError, ValueError):
            continue
        if not isinstance(data, dict):
            continue
        folder = data.get("folder")
        if isinstance(folder, str) and folder:
            mapping[entry.name] = normalize_cwd(uri_to_path(folder))
    return mapping


def _content_fp(text: str, actions: list[dict] | None = None) -> str:
    """稳定的短内容指纹（SHA-256 前 16 位 hex），用于检测同长度改写与用户消息编辑。"""
    h = hashlib.sha256()
    h.update(text.encode("utf-8"))
    if actions:
        h.update(b"\x00")
        h.update(json.dumps(actions, sort_keys=True, ensure_ascii=False, separators=(",", ":")).encode("utf-8"))
    return h.hexdigest()[:16]


def _is_copilot_agent(ag: dict) -> bool:
    aid = str(ag.get("id") or "").lower()
    ext = ag.get("extensionId")
    ext_val = str(ext.get("value") if isinstance(ext, dict) else ext or "").lower()
    return aid.startswith(COPILOT_AGENT_PREFIXES) or ext_val == "github.copilot-chat"


def _is_copilot_vscode_request(req: dict, session_is_copilot: bool) -> bool:
    """判断单条 VS Code 请求是否属于 GitHub Copilot：
    - 若请求自身声明了 agent（id 或 extensionId 非空），必须匹配 Copilot，明确来自其他扩展的请求跳过；
    - 若请求未声明 agent，则继承会话级 responderUsername 判定。"""
    ag = req.get("agent")
    if isinstance(ag, dict):
        aid = str(ag.get("id") or "").strip()
        ext = ag.get("extensionId")
        ext_val = str(ext.get("value") if isinstance(ext, dict) else ext or "").strip()
        if aid or ext_val:
            return _is_copilot_agent(ag)
    return session_is_copilot


def _is_copilot_vscode_session(obj: dict) -> bool:
    responder = str(obj.get("responderUsername") or "").strip().lower()
    if responder == "github copilot":
        return True
    for req in obj.get("requests") or []:
        if isinstance(req, dict) and isinstance(req.get("agent"), dict) and _is_copilot_agent(req["agent"]):
            return True
    return False


def _apply_patch(root: dict, entry: dict) -> None:
    """把一行增量改动应用到会话对象上：kind 1 = 设置，2 = 数组追加（有 i 时先截断到 i），3 = 删除。"""
    keys = entry.get("k")
    if not isinstance(keys, list) or not keys:
        return
    node = root
    for key in keys[:-1]:
        node = node[key]
    last, kind = keys[-1], entry.get("kind")
    if kind == 1:
        if isinstance(node, list) and last == len(node):
            node.append(entry.get("v"))
        else:
            node[last] = entry.get("v")
    elif kind == 2:
        items = node.get(last) if isinstance(node, dict) else node[last]
        if not isinstance(items, list):
            items = node[last] = []
        if isinstance(entry.get("i"), int):
            del items[entry["i"]:]
        items.extend(entry.get("v") or [])
    elif kind == 3:
        if isinstance(node, dict):
            node.pop(last, None)
        else:
            del node[last]


def load_vscode_session(path: Path) -> dict | None:
    """读一个 VS Code 会话文件。`.json` 是整份会话；`.jsonl` 首行（kind 0）是初始状态，之后每行一个改动，
    按顺序重放得到当前会话。最后一行可能正写到一半：解析不了就停在那里，下一轮文件变大后再读。"""
    text = path.read_text(encoding="utf-8")
    if path.suffix != ".jsonl":
        obj = json.loads(text)
        return obj if isinstance(obj, dict) else None
    root = None
    for line in text.split("\n"):
        if not line.strip():
            continue
        try:
            entry = json.loads(line)
        except ValueError:
            break
        if not isinstance(entry, dict):
            continue
        if entry.get("kind") == 0:
            root = entry.get("v") if isinstance(entry.get("v"), dict) else None
        elif root is not None:
            try:
                _apply_patch(root, entry)
            except (KeyError, IndexError, TypeError, AttributeError):
                continue                       # 不认识的改动不影响其余内容
    return root


def _chat_files(folder: Path) -> list[Path]:
    """目录里的会话文件；同一会话升级成 .jsonl 后旧的 .json 可能还在，只取 .jsonl。"""
    files = {p.stem: p for p in sorted(folder.glob("*.json")) if p.is_file()}
    files.update({p.stem: p for p in sorted(folder.glob("*.jsonl")) if p.is_file()})
    return [files[stem] for stem in sorted(files)]


def _session_id_of_vscode_file(path: Path, prev: dict | None) -> str:
    """尽量获取真实的 sessionId（优先缓存的 prev['sid']，其次轻读 JSON 的 sessionId，最后退回文件名 stem）。"""
    if prev and prev.get("sid"):
        return str(prev["sid"])
    try:
        obj = load_vscode_session(path)
        if obj and obj.get("sessionId"):
            return str(obj["sessionId"])
    except (OSError, ValueError):
        pass
    return path.stem


def _seen_entry_of(raw) -> tuple[str | None, str | None, int | None]:
    """兼容旧版 seen（int 回复长度）与新版 seen（[user_fp, resp_fp] 或 {"u": ..., "a": ...}）。
    返回 (user_fp, resp_fp, legacy_resp_len)。"""
    if isinstance(raw, list) and len(raw) == 2:
        u = raw[0] if isinstance(raw[0], str) else None
        a = raw[1] if isinstance(raw[1], str) else None
        return u, a, None
    if isinstance(raw, dict):
        u = raw.get("u") if isinstance(raw.get("u"), str) else None
        a = raw.get("a") if isinstance(raw.get("a"), str) else None
        return u, a, None
    if isinstance(raw, int):
        return None, None, raw
    return None, None, None


def _vscode_response_text_and_actions(parts) -> tuple[str, list[dict]]:
    texts: list[str] = []
    actions: list[dict] = []
    for part in parts or []:
        if not isinstance(part, dict):
            continue
        kind = part.get("kind")
        if kind is None:
            val = part.get("value")
            if isinstance(val, str) and val.strip():
                texts.append(val)
        elif kind == "textEditGroup":
            uri = part.get("uri")
            target = ""
            if isinstance(uri, dict):
                target = str(uri.get("fsPath") or uri.get("path") or uri_to_path(str(uri.get("external") or "")))
            elif isinstance(uri, str):
                target = uri_to_path(uri)
            if target:
                actions = merge_actions(actions, [{"kind": "edit", "target": target}])
        elif kind == "toolInvocationSerialized":
            tid = str(part.get("toolId") or "")
            tsd = part.get("toolSpecificData")
            tsd = tsd if isinstance(tsd, dict) else {}
            if tid in VSC_SHELL_TOOLS:
                cmd = ""
                cl = tsd.get("commandLine")
                if isinstance(cl, dict):
                    cmd = str(cl.get("original") or cl.get("toolEdited") or "")
                elif isinstance(cl, str):
                    cmd = cl
                if not cmd:
                    cmd = str(tsd.get("command") or "")
                actions = merge_actions(actions, _shell_actions(cmd))
            elif tid in VSC_EDIT_TOOLS:
                # 具体文件路径通常由相邻的 textEditGroup 提供；若 invocationMessage 带路径文本也不重复猜测
                pass
            else:
                actions = merge_actions(actions, _mcp_write_action(tid))
    return "".join(texts).strip(), actions


def _iter_vscode_chat_files(vsc_user: Path) -> list[tuple[Path, str]]:
    """返回 [(json_path, cwd), ...]。"""
    out: list[tuple[Path, str]] = []
    ws_root = vsc_user / "workspaceStorage"
    ws_folders = load_vscode_workspace_folders(ws_root)
    if ws_root.is_dir():
        for ws_dir in sorted(ws_root.iterdir()):
            cs = ws_dir / "chatSessions"
            if not cs.is_dir():
                continue
            cwd = ws_folders.get(ws_dir.name, "")
            out += [(p, cwd) for p in _chat_files(cs)]
    empty_cs = vsc_user / "globalStorage" / "emptyWindowChatSessions"
    if empty_cs.is_dir():
        out += [(p, "") for p in _chat_files(empty_cs)]
    return out


def _collect_vscode_chats(vsc_user: Path, vsc_state: dict, cutoff: float, reported_units: set[str]) -> None:
    if not vsc_user.is_dir():
        return
    # 先处理有工作区目录的 workspaceStorage，再处理 emptyWindowChatSessions；
    # 同一 sessionId 同时出现在两处时，仅保留工作区版本（带项目目录归属且通常更完整），
    # 无论工作区版本是正常采集、被项目排除还是早于首次 cutoff，空窗口副本都不应重复采集或绕开排除。
    seen_sids: set[str] = set()
    for path, cwd in _iter_vscode_chat_files(vsc_user):
        key = str(path)
        try:
            st = path.stat()
            mtime, size = st.st_mtime, st.st_size
        except OSError:
            continue

        prev = vsc_state.get(key)
        first_read = prev is None
        if prev is not None and prev.get("sid"):
            if prev["sid"] in seen_sids:
                continue
            seen_sids.add(prev["sid"])

        # 排除项目必须先拿到真实 sessionId 登记到 seen_sids，防止 emptyWindow 副本绕开项目排除
        if cwd and excluded(cwd):
            sid = _session_id_of_vscode_file(path, prev)
            vsc_state[key] = {
                "mtime": mtime, "size": size,
                "seen": dict((prev or {}).get("seen") or {}),
                "sid": sid,
                "min_ts": (prev or {}).get("min_ts"),
            }
            seen_sids.add(sid)
            continue

        # 首次运行文件 mtime 早于回填窗口：记录首次边界 min_ts=cutoff 与真实 sid，
        # 这样后续旧会话被追加新消息时，窗口前的旧消息仍会被 min_ts 挡住，不会越界补发。
        if first_read and mtime < cutoff:
            sid = _session_id_of_vscode_file(path, None)
            vsc_state[key] = {"mtime": mtime, "size": size, "seen": {}, "sid": sid, "min_ts": cutoff}
            seen_sids.add(sid)
            continue

        if prev is not None and mtime == prev.get("mtime") and size == prev.get("size"):
            continue

        try:
            obj = load_vscode_session(path)
        except (OSError, ValueError):
            continue
        if obj is None or not _is_copilot_vscode_session(obj):
            vsc_state[key] = {"mtime": mtime, "size": size, "seen": {}}
            continue

        sid = str(obj.get("sessionId") or path.stem)
        if sid in seen_sids and not (prev and prev.get("sid") == sid):
            vsc_state[key] = {"mtime": mtime, "size": size, "seen": {}, "sid": sid}
            continue
        seen_sids.add(sid)
        title = str(obj.get("customTitle") or "").strip()
        seen: dict = dict((prev or {}).get("seen") or {})
        min_ts = (prev or {}).get("min_ts")
        if first_read:
            min_ts = cutoff
        session_is_copilot = str(obj.get("responderUsername") or "").strip().lower() == "github copilot"
        reqs = obj.get("requests") or []
        if not isinstance(reqs, list):
            reqs = []

        # 文件被截断/重写且请求数变少时，仍按 requestId 原 ID 去重并支持用户/回复内容指纹更新
        for idx, req in enumerate(reqs):
            if not isinstance(req, dict):
                continue
            if not _is_copilot_vscode_request(req, session_is_copilot):
                continue
            req_id = str(req.get("requestId") or f"idx:{idx}")
            ts_info = parse_ts(req.get("timestamp")) or parse_ts(obj.get("lastMessageDate")) or parse_ts(obj.get("creationDate"))
            if not ts_info:
                continue
            ts_iso, ts_epoch = ts_info

            msg = req.get("message")
            user_text = ""
            if isinstance(msg, dict):
                user_text = str(msg.get("text") or "").strip()
            elif isinstance(msg, str):
                user_text = msg.strip()

            resp_text, resp_actions = _vscode_response_text_and_actions(req.get("response"))
            # 计算回复完成时间戳（若存在 timings.totalElapsed）
            resp_ts_iso = ts_iso
            result = req.get("result")
            if isinstance(result, dict):
                timings = result.get("timings")
                if isinstance(timings, dict) and isinstance(timings.get("totalElapsed"), (int, float)) and timings["totalElapsed"] > 0:
                    resp_ts_iso = datetime.fromtimestamp(ts_epoch + timings["totalElapsed"] / 1000.0, tz=timezone.utc).isoformat()

            u_valid = bool(user_text and not is_skipped(user_text))
            a_valid = bool(resp_text and not is_skipped(resp_text))
            u_fp = _content_fp(user_text) if u_valid else None
            a_fp = _content_fp(resp_text, resp_actions) if a_valid else None

            raw_prev = seen.get(req_id)
            prev_u, prev_a, legacy_len = _seen_entry_of(raw_prev)

            # 首次窗口边界（含首次因 mtime < cutoff 跳过后又被追加的场景）：
            # 凡早于 min_ts 的历史请求永不越界发出（无论首次跳过还是后续被编辑），仅跳过不采。
            if min_ts is not None and ts_epoch < min_ts:
                continue

            # 兼容旧版 seen[req_id] = int（仅存回复长度）：若未变则无缝升级为指纹且不重复发出
            if legacy_len is not None:
                user_changed = False
                resp_changed = a_valid and (len(resp_text) != legacy_len)
            else:
                user_changed = u_valid and (u_fp != prev_u)
                resp_changed = a_valid and (a_fp != prev_a)

            if user_changed:
                ev_u = _build_event(
                    f"vsc:{sid}:{req_id}:u", sid, cwd, "", title, ts_iso, user_text,
                    is_me=True, client="vscode-copilot",
                )
                _emit_with_unit(ev_u, reported_units)

            if resp_changed:
                ev_a = _build_event(
                    f"vsc:{sid}:{req_id}:a", sid, cwd, "", title, resp_ts_iso, resp_text,
                    is_me=False, client="vscode-copilot", actions=resp_actions or None,
                )
                _emit_with_unit(ev_a, reported_units)

            if u_valid or a_valid or raw_prev is not None:
                seen[req_id] = [u_fp if u_valid else prev_u, a_fp if a_valid else prev_a]

        entry_state: dict = {"mtime": mtime, "size": size, "seen": seen, "sid": sid}
        if min_ts is not None:
            entry_state["min_ts"] = min_ts
        vsc_state[key] = entry_state


def _state_dir_path() -> Path | None:
    sdir = os.environ.get("MEMLOG_STATE_DIR")
    return Path(sdir) if sdir else None


def _load_cursor() -> tuple[dict, str | None]:
    """返回 (展开后的状态字典, 上一轮已确认的 state_file 路径或 None)。"""
    raw = json.loads(os.environ.get("MEMLOG_CURSOR") or "null") or {}
    if isinstance(raw, dict) and raw.get("state_file"):
        sf = str(raw["state_file"])
        p = Path(sf)
        if p.is_file():
            try:
                loaded = json.loads(p.read_text(encoding="utf-8"))
                if isinstance(loaded, dict):
                    return loaded, sf
            except (OSError, ValueError):
                pass
        return {}, sf
    return (raw if isinstance(raw, dict) else {}), None


def _prune_state_files(sdir: Path, keep_paths: set[Path]) -> None:
    """限制状态目录中 copilot-session-state-*.json 文件数，始终保留当前已确认版本与新写入版本。"""
    try:
        candidates = sorted(
            (p for p in sdir.glob(f"{COPILOT_STATE_PREFIX}*.json") if p.is_file()),
            key=lambda p: (p.stat().st_mtime_ns, p.name),
            reverse=True,
        )
    except OSError:
        return
    resolved_keep = {p.resolve() for p in keep_paths}
    kept = 0
    for p in candidates:
        is_protected = p.resolve() in resolved_keep
        if is_protected or kept < MAX_STATE_FILES:
            kept += 1
            continue
        try:
            p.unlink()
        except OSError:
            pass


def _save_cursor(state: dict, prev_state_file: str | None = None) -> dict:
    """游标小的时候直接内联返回；超过 MAX_INLINE_CURSOR_BYTES 且存在 MEMLOG_STATE_DIR 时，
    按内容摘要写入不可变版本文件并在游标里只留轻量指针，绝不覆盖上一轮已确认的旧文件。"""
    encoded = json.dumps(state, ensure_ascii=False, separators=(",", ":")).encode("utf-8")
    sdir = _state_dir_path()
    if sdir is not None and len(encoded) > MAX_INLINE_CURSOR_BYTES:
        sdir.mkdir(parents=True, exist_ok=True)
        digest = hashlib.sha256(encoded).hexdigest()[:16]
        target = sdir / f"{COPILOT_STATE_PREFIX}{digest}.json"
        if not target.is_file():
            tmp = sdir / f".{COPILOT_STATE_PREFIX}{digest}.{os.getpid()}.tmp"
            tmp.write_bytes(encoded)
            replace_file(tmp, target)
        keep = {target}
        if prev_state_file:
            keep.add(Path(prev_state_file))
        _prune_state_files(sdir, keep)
        return {
            "v": 2,
            "state_file": str(target),
            "bytes": len(encoded),
            "updated_at": int(time.time()),
        }
    return state


def run() -> None:
    cursor, prev_state_file = _load_cursor()
    cli_files = dict(cursor.get("cli_files") or {})
    cli_pending = dict(cursor.get("cli_pending") or {})
    cli_db_state = dict(cursor.get("cli_db") or {})
    vsc_state = dict(cursor.get("vscode") or {})

    cutoff = time.time() - BACKFILL_DAYS * 86400
    reported_units: set[str] = set()

    # 1. Copilot CLI events.jsonl
    covered_sids = _collect_cli_events_jsonl(
        cli_dir() / "session-state", cli_files, cli_pending, cutoff, reported_units
    )

    # 2. Copilot CLI session-store.db（仅补未在 events.jsonl 里的会话）
    db_err = _collect_cli_store_db(cli_db_path(), covered_sids, cli_db_state, cutoff, reported_units)

    # 3. VS Code Copilot Chat
    _collect_vscode_chats(vscode_user_dir(), vsc_state, cutoff, reported_units)

    if db_err:
        emit({"type": "error", "message": db_err})

    out_state = {
        "cli_files": cli_files,
        "cli_pending": {k: v for k, v in cli_pending.items() if v},
        "cli_db": cli_db_state,
        "vscode": vsc_state,
    }
    emit({"type": "cursor", "value": _save_cursor(out_state, prev_state_file=prev_state_file)})


if __name__ == "__main__":
    for _stream in (sys.stdout, sys.stderr):
        if hasattr(_stream, "reconfigure"):
            try:
                _stream.reconfigure(encoding="utf-8", errors="replace")
            except (OSError, ValueError):
                pass
    run()
