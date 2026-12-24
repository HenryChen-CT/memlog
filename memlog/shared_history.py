"""按文件增量导入对话，只接收可见消息。"""

import datetime as dt
import hashlib
import json
import os
import re
import time
from pathlib import Path

from memlog.filters import session_project_excluded

SECRET = re.compile(
    r'(?i)\b(?:sk-[\w-]{16,}|gh[pousr]_[\w-]+|glpat-[\w-]+|bearer\s+[\w.-]+|(?:password|secret|token|api[_-]?key|user_code|flow_id)["\x27 ]*[:=]\s*["\x27]?[^\s"\x27&,]+)|https://[^/\s]+/open-apis/bot/v2/hook/[^\s]+|-----BEGIN [^-]*PRIVATE KEY-----.*?-----END [^-]*PRIVATE KEY-----',
    re.DOTALL,
)


def emit(kind, **data):
    print(json.dumps(dict(type=kind, **data), ensure_ascii=False))


def save(cursor):
    if os.getenv("MEMLOG_QUICK") != "1" and os.getenv("MEMLOG_RUN_MODE") != "partial":
        emit("cursor", value=cursor)


def event(cid, name, key, ts, role, text):
    if not isinstance(text, str) or not text.strip():
        return
    try:
        stamp = dt.datetime.fromisoformat(ts)
    except (TypeError, ValueError):
        return
    if not stamp.tzinfo:
        return
    emit(
        "event",
        event={
            "id": f"{cid}:{key}",
            "ts": stamp.isoformat(),
            "conversation": {
                "id": cid,
                "name": name,
                "kind": "session",
                "unit": unit(),
            },
            "actor": {"id": role, "name": role, "is_me": role == "user"},
            "capture": "file",
            "text": SECRET.sub("[REDACTED]", text.strip()),
        },
    )


def codex(r):
    p = r.get("payload") or {}
    if (
        r.get("type") != "response_item"
        or not isinstance(p, dict)
        or p.get("type") != "message"
    ):
        return
    role = p.get("role")
    if role not in ("user", "assistant") or p.get("phase") == "commentary":
        return
    text = "\n".join(
        x.get("text", "")
        for x in (p.get("content") or [])
        if isinstance(x, dict) and isinstance(x.get("text"), str)
        if x.get("type") in ("input_text", "output_text")
        and not x.get("text", "")
        .lstrip()
        .startswith(
            (
                "# AGENTS.md instructions",
                "<environment_context",
                "<permissions instructions",
                "<subagent_notification",
                "<turn_aborted",
                "<local-command",
                "<context_summary",
            )
        )
    )
    return r.get("timestamp"), role, text


def gravity(r):
    role = {"PLANNER_RESPONSE": "assistant", "USER_INPUT": "user"}.get(r.get("type"))
    text = r.get("content")
    if not role or not isinstance(text, str):
        return
    if role == "user" and "<USER_REQUEST>" in text:
        text = text.split("<USER_REQUEST>", 1)[1].split("</USER_REQUEST>", 1)[0]
    return r.get("created_at"), role, text


def collect(source, root=None):
    try:
        return _collect(source, root)
    except OSError:
        emit("error", message=f"{source} 会话读取中断，请检查本地文件权限")
        return 1


def _collect(source, root):
    root = root or Path.home()
    cursor = json.loads(os.getenv("MEMLOG_CURSOR", "null")) or {}
    end = time.monotonic() + max(1, int(os.getenv("MEMLOG_TIMEOUT", "300")) - 10)
    if source == "Codex":
        base = Path(os.getenv("CODEX_HOME") or root / ".codex")
        files = [
            p
            for d in ("sessions", "archived_sessions")
            for p in (base / d).rglob("rollout-*.jsonl")
        ]
        parse = codex
    else:
        files = [
            p
            for d in ("antigravity", "antigravity-ide", "antigravity-cli")
            for p in (root / ".gemini" / d / "brain").glob(
                "*/.system_generated/logs/transcript.jsonl"
            )
        ]
        parse = gravity
    for path in sorted(files, key=lambda x: x.stat().st_mtime, reverse=True):
        if path.is_symlink():
            continue
        cid = path.stem[-36:] if source == "Codex" else path.parents[2].name
        key = hashlib.sha256(str(path).encode()).hexdigest()[:16]
        st = path.stat()
        offset, mtime, ino = cursor.get(key, [0, 0, 0])
        if [st.st_size, st.st_mtime_ns, st.st_ino] == [offset, mtime, ino]:
            continue
        if st.st_ino != ino or st.st_size <= offset:
            offset = 0
        with path.open("rb") as f:
            label = source + " " + cid[:8]
            if source == "Codex":
                try:
                    meta = json.loads(f.readline())
                except ValueError:
                    meta = {}
                if isinstance(meta, dict) and meta.get("type") == "session_meta":
                    payload = meta.get("payload") or {}
                    if isinstance(payload, dict):
                        cwd = payload.get("cwd")
                        if isinstance(cwd, str) and cwd:
                            if session_project_excluded(cwd):
                                continue
                            label = source + " · " + Path(cwd).name + " · " + cid[:8]
            f.seek(offset)
            while f.tell() < st.st_size:
                if time.monotonic() > end:
                    cursor[key] = [f.tell(), st.st_mtime_ns, st.st_ino]
                    save(cursor)
                    return 75
                pos = f.tell()
                line = f.readline()
                if not line:
                    break
                try:
                    r = json.loads(line)
                except (ValueError, UnicodeError):
                    if not line.endswith(b"\n"):
                        f.seek(pos)
                        break
                    continue
                if not isinstance(r, dict):
                    continue
                msg = parse(r)
                if msg:
                    event(cid, label, r.get("step_index", pos), *msg)
            cursor[key] = [f.tell(), st.st_mtime_ns, st.st_ino]
    save(cursor)
    return 0


def unit():
    return {"id": "history", "name": "全部可访问历史", "kind": "history"}


def allowed():
    emit("conversation", conversation=unit())
    try:
        ids = json.loads(Path(os.environ["MEMLOG_ALLOW_FILE"]).read_text())
    except (KeyError, OSError, ValueError):
        return False
    return isinstance(ids, list) and "history" in ids
