"""agent session 插件：增量读取 Claude Code 的会话记录。"""
import glob
import json
import os
import re
import sys
import time
from datetime import datetime
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[2]))
from memlog.fsutil import long_path   # noqa: E402
from memlog.filters import session_project_excluded as excluded   # noqa: E402  开发 memlog 的会话不进索引

ROOT = os.environ.get("MEMLOG_CLAUDE_ROOT") or os.path.expanduser("~/.claude/projects")
BACKFILL_DAYS = float(os.environ.get("MEMLOG_BACKFILL_DAYS", "1"))
MAX_CHARS = 8000
SKIP_PREFIXES = (
    "<",
    "Base directory for this skill:",
    "This session is being continued from a previous conversation",
    "[Your SOUL.md was updated",
    "Look around: find what is waiting on your owner",
    "Name this chat from the user's first request.",
    "[Your previous response had no visible output.",
    "[Request interrupted by user",
    "## Page contract — read before your first publish",
)
# Slack 转发正文常以 <https://...|...> 或 <@U...|name> 开头，不是 Claude 的 <system-reminder> 类标签
SLACK_ANGLE_PREFIXES = ("<http://", "<https://", "<@", "<#", "<mailto:")


def is_skipped(text: str) -> bool:
    """整条跳过的系统提示 / 标记（采集和一次性清理共用同一套判断）。"""
    if not text:
        return True
    if text.startswith("<"):
        return not text.startswith(SLACK_ANGLE_PREFIXES)
    return text.startswith(SKIP_PREFIXES)
SKILL_EXPAND_RE = re.compile(r"^# /[^\s]+ —")
ORCA_MAIL_RE = re.compile(r"(?:^|\n)(────\s*From:.*)", re.S)
ORCA_SLACK_HEADER_RE = re.compile(
    r"(?:^|\n)(\[Orca:\s*Slack\s*·[^\n]+\])"
)
ORCA_SLACK_FROM_RE = re.compile(r"from\s+<@[^|>\s]+\|([^>]+)>")
ORCA_SLACK_MSG_RE = re.compile(r"\[Orca:\s*their message\]\s*\n<<<\n([\s\S]*?)\n>>>")
ORCA_ORCH_MSG_RE = re.compile(r"^You have \d+ orchestration message", re.I)
ORCA_WORKER_PREFIX = "You are working inside Orca"
ORCA_BLOCK_RE = re.compile(
    r"(?:^|\n\n)(?:\[(?:Orca|Your |[^\]\n]{1,60}:)[\s\S]*?(?:\]|>>>)|<<<[\s\S]*?>>>)(?=\n\n|\Z)"
)
ORCA_SILENT_TAIL = "NO_REPLY to stay silent. If your owner needs a message, write it without the marker."
ORCA_NO_MSG_TAIL = "They mentioned you with no message:"


def _parse_orca_slack(text: str) -> tuple[str | None, dict | None]:
    """解析 Orca 转发到 bot 会话里的 Slack 消息（可能前面还套了其它 [Orca: ...] 注入或 thread 上下文）。"""
    headers = list(ORCA_SLACK_HEADER_RE.finditer(text))
    if not headers:
        return None, None
    # 多条合并时取最后一条主头；若有多个 [Orca: their message] 块则拼起来
    last_header = headers[-1].group(1)
    is_owner = "not your owner" not in last_header
    msgs = [m.group(1).strip() for m in ORCA_SLACK_MSG_RE.finditer(text) if m.group(1).strip()]
    if not msgs:
        return None, None
    body = "\n\n".join(msgs)
    if is_owner:
        return body, {"id": "me", "name": "我", "is_me": True}
    fm = ORCA_SLACK_FROM_RE.search(last_header)
    name = fm.group(1).strip() if fm else "Orca"
    return body, {"id": "orca", "name": name or "Orca", "is_me": False}


def clean_user_text(text: str) -> tuple[str | None, dict | None]:
    """去掉 Orca 注入到用户消息前面的系统提示，返回 (清理后的正文, actor)。

    actor 为 None 表示跳过不存。
    """
    if SKILL_EXPAND_RE.match(text):
        return None, None
    if ORCA_ORCH_MSG_RE.match(text):
        return None, None
    if text.startswith(ORCA_WORKER_PREFIX):
        return text, {"id": "orca", "name": "Orca", "is_me": False}
    if text.startswith("──── From:") or text.startswith("────\tFrom:"):
        return text, {"id": "orca", "name": "Orca", "is_me": False}
    if not text.startswith("[Orca") and not text.startswith("[Your MEMORY.md"):
        return text, {"id": "me", "name": "我", "is_me": True}
    if "[Orca: Slack" in text:
        body, actor = _parse_orca_slack(text)
        return (body, actor) if body else (None, None)
    m = ORCA_MAIL_RE.search(text)
    if m:
        return m.group(1).strip(), {"id": "orca", "name": "Orca", "is_me": False}
    last_end = -1
    for m in ORCA_BLOCK_RE.finditer(text):
        last_end = m.end()
    if last_end == -1:
        return None, None
    tail = text[last_end:].strip()
    if not tail or tail.endswith(ORCA_SILENT_TAIL) or tail.startswith(ORCA_NO_MSG_TAIL):
        return None, None
    if tail.startswith("Look around: find what is waiting on your owner"):
        return None, None
    if tail.startswith("## First run\n"):
        if tail.endswith("Start your first-run setup."):
            return None, None
        parts = tail.split("\n\n")
        if len(parts) >= 3:
            return "\n\n".join(parts[2:]).strip(), {"id": "me", "name": "我", "is_me": True}
        return None, None
    return tail, {"id": "me", "name": "我", "is_me": True}


def emit(obj):
    print(json.dumps(obj, ensure_ascii=False))


def text_of(content):
    if isinstance(content, str):
        return content
    return "\n".join(b.get("text", "") for b in content or [] if isinstance(b, dict) and b.get("type") == "text")


def session_name(cwd, branch, project, home=None):
    """会话的可读名字：仓库 · 工作区 · 分支（工作区和分支相同时只写一次）。

    原来直接用 Claude Code 的目录名（-Users-me-code-atlas-service--claude-worktrees-PRJ-105），
    难读。没有 cwd 时退回目录名。工作区名常带 ticket 号，不能丢。
    """
    branch = (branch or "").split("/", 1)[-1] if "/" in (branch or "") else (branch or "")
    if branch == "HEAD":
        branch = ""
    if not cwd:
        return f"{project} · {branch}" if branch else project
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
    return " · ".join([repo, *labels])


def unit_of(cwd, session_id):
    """采集单元 = 工作目录（同一目录下的所有 session 一起勾选）。"""
    unit_id = cwd or session_id
    parts = [p for p in (unit_id or "").replace("\\", "/").split("/") if p]
    name = " · ".join(parts[-2:]) if parts else (unit_id or "")
    return {"id": unit_id, "name": name, "kind": "directory"}


# 记下会改东西的动作（改文件、提交、推送、写 Jira / GitHub），挂到随后那条 agent 文字回复上：
# 日报和 session 概览要写「做了什么 → 结果」，光有对话文字分不清哪些真的做完了（2026-10-23）
EDIT_TOOLS = {"Edit", "Write", "MultiEdit", "NotebookEdit"}
GIT_ACTION = re.compile(r"\b(git\s+(push|merge|cherry-pick|rebase|tag|revert)|gh\s+pr\s+(create|merge|edit))\b")
COMMIT_MSG = re.compile(r"git\s+commit\b.*?-m\s+(?:\"([^\"]+)\"|'([^']+)')", re.S)
COMMIT_HEREDOC = re.compile(r"git\s+commit\b.*?<<-?\s*'?EOF'?\s*\n\s*(.+)", re.S)
MCP_WRITE = re.compile(r"(post|put|patch|create|update|merge|push|delete|transition|add_.*comment)", re.I)
MAX_ACTIONS = 30
COMMAND_END = re.compile(r"\s(?:&&|\|\||\||;|2>&1|>)\s|\s--body(?:-file)?\b|\$\(|\n")


def short_command(cmd: str) -> str:
    """只留动作本身：截到第一个管道 / && / 重定向 / PR 正文之前（PR 正文、tail 这些对「做了什么」没用）。"""
    return " ".join(COMMAND_END.split(cmd, 1)[0].split())[:120]


def actions_of(o) -> list[dict]:
    if o.get("type") != "assistant" or o.get("isSidechain") or excluded(o.get("cwd") or ""):
        return []
    content = (o.get("message") or {}).get("content")
    out = []
    for b in content if isinstance(content, list) else []:
        if not isinstance(b, dict) or b.get("type") != "tool_use":
            continue
        name, inp = b.get("name") or "", b.get("input") or {}
        if name in EDIT_TOOLS:
            target = inp.get("file_path") or inp.get("notebook_path")
            if target:
                out.append({"kind": "edit", "target": target})
        elif name == "Bash":
            cmd = inp.get("command") or ""
            m = COMMIT_MSG.search(cmd) or COMMIT_HEREDOC.search(cmd)
            if m:
                msg = next(g for g in m.groups() if g)
                out.append({"kind": "commit", "target": msg.strip().splitlines()[0][:200]})
            elif (g := GIT_ACTION.search(cmd)):
                out.append({"kind": "command", "target": short_command(cmd[g.start():])})
        elif name.startswith("mcp__") and MCP_WRITE.search(name.split("__")[-1]):
            hint = inp.get("path") or inp.get("title") or inp.get("issue_number") or ""
            out.append({"kind": "tool", "target": f"{name} {hint}".strip()[:200]})
    return out


def merge_actions(pending: list, new: list) -> list:
    for a in new:
        if a not in pending:                     # 同一文件改多次只记一次
            pending.append(a)
    return pending[-MAX_ACTIONS:]


def to_event(o, project):
    if o.get("type") not in ("user", "assistant") or o.get("isSidechain"):
        return None
    text = text_of((o.get("message") or {}).get("content")).strip()
    if is_skipped(text):
        return None
    if excluded(o.get("cwd") or ""):     # 会话开在别处、后来进入 memlog 仓库工作的部分也不采
        return None
    branch = o.get("gitBranch") or ""
    if o["type"] == "user":
        text, actor = clean_user_text(text)
        if not text or actor is None:
            return None
    else:
        actor = {"id": "agent", "name": "agent", "is_me": False}
    return {
        "id": o["uuid"],
        "conversation": {"id": o["sessionId"], "name": session_name(o.get("cwd"), branch, project),
                         "kind": "agent-session",
                         "unit": unit_of(o.get("cwd"), o["sessionId"])},
        "ts": datetime.fromisoformat(o["timestamp"].replace("Z", "+00:00")).isoformat(),
        "actor": actor,
        "text": text[:MAX_CHARS],
        "thread_id": o["sessionId"],
        "capture": "file",
        "extra": {"cwd": o.get("cwd"), "branch": branch, "truncated": len(text) > MAX_CHARS},
    }


def session_files(root: str) -> list[str]:
    """<root>/<项目>/<会话>.jsonl，只取一层，自动跳过 subagent 子目录。

    Windows 上路径常超过 260 个字符（项目目录名就是整个工作目录），逐层列目录都要用长路径写法；
    返回的仍是普通路径，游标里的键不受影响。"""
    if sys.platform != "win32":
        return glob.glob(f"{root}/*/*.jsonl")
    out = []
    try:
        projects = sorted(e.name for e in os.scandir(long_path(root)) if e.is_dir())
    except OSError:
        return out
    for project in projects:
        folder = os.path.join(root, project)
        try:
            out += sorted(os.path.join(folder, e.name) for e in os.scandir(long_path(folder))
                          if e.name.endswith(".jsonl") and e.is_file())
        except OSError:
            continue
    return out


def main():
    for _stream in (sys.stdout, sys.stderr):
        if hasattr(_stream, "reconfigure"):
            try:
                _stream.reconfigure(encoding="utf-8", errors="replace")
            except (OSError, ValueError):
                pass
    cursor = json.loads(os.environ.get("MEMLOG_CURSOR") or "null") or {"files": {}}
    offsets = cursor["files"]
    pending = cursor.get("pending") or {}         # 文件 → 还没挂到回复上的动作
    cutoff = time.time() - BACKFILL_DAYS * 86400
    reported_units = set()
    for path in session_files(os.path.normpath(ROOT)):
        if excluded(os.path.basename(os.path.dirname(path))):
            continue
        real = long_path(path)
        try:
            size, mtime = os.path.getsize(real), os.path.getmtime(real)
        except OSError:                                  # 刚被删掉：跳过这一个，不能让整个来源失败
            continue
        start = offsets.get(path)
        first_read = start is None
        if first_read:
            if mtime < cutoff:          # 首次运行不回填太早的文件
                offsets[path] = size
                continue
            start = 0
        if size < start:                                 # 文件被重写
            start = 0
        if size == start:
            continue
        try:
            with open(real, "rb") as f:
                f.seek(start)
                data = f.read()
        except OSError:
            continue
        end = data.rfind(b"\n") + 1                      # 只处理到最后一个完整行
        project = os.path.basename(os.path.dirname(path))
        for raw in data[:end].splitlines():
            try:
                o = json.loads(raw)
                e = to_event(o, project)
                acts = actions_of(o)
            except (json.JSONDecodeError, KeyError, ValueError, AttributeError):
                continue
            if acts:
                pending[path] = merge_actions(pending.get(path, []), acts)
            if e and not e["actor"]["is_me"] and pending.get(path):
                e["extra"]["actions"] = pending.pop(path)
            if e and not (first_read and datetime.fromisoformat(e["ts"]).timestamp() < cutoff):
                unit = e["conversation"]["unit"]
                if unit["id"] not in reported_units:   # 让白名单列表里先出现这个工作目录
                    reported_units.add(unit["id"])
                    emit({"type": "conversation", "conversation": unit})
                emit({"type": "event", "event": e})   # 首次读取的文件里，早于回填窗口的消息也跳过
        offsets[path] = start + end
    emit({"type": "cursor", "value": {"files": offsets, "pending": {k: v for k, v in pending.items() if v}}})


if __name__ == "__main__":
    main()
