"""session 层：串联 deja CLI；没有 deja / 超时 / 报错都返回空。"""
import json
import re
import os
import shutil
import subprocess
import time
from datetime import datetime

from memlog import paths
from memlog.deja_bridge import query_bridge
from memlog.fsutil import no_window
from memlog.filters import dev_project, extra_excluded, session_project_excluded


def binary() -> str:
    # launchd 的默认 PATH 没有 /opt/homebrew/bin，核心进程里直接写 "deja" 会找不到
    return (os.environ.get("MEMLOG_DEJA_BIN") or shutil.which("deja")
            or next((p for p in ("/opt/homebrew/bin/deja", "/usr/local/bin/deja") if os.path.exists(p)), "deja"))


# memlog 自己那份 deja 索引里排除的项目（deja 的项目名，子串匹配）：开发 memlog 的会话含验收题答案。
# 其他要排除的项目写在 config.toml 的 [session] exclude（见 filters.extra_excluded）。
DEJA_EXCLUDED = (dev_project("/"),)


def deja_env() -> dict:
    """memlog 用独立的 deja 索引：和用户自己的 deja 共用索引时互相等锁（M2 验收里 deja ctx 等满 20 秒），
    并在源头排除开发会话。代价是多一份索引（约 80MB）。"""
    return {**os.environ, "DEJA_INDEX_DIR": str(paths.home() / "deja-index"),
            "DEJA_EXCLUDE_PROJECTS": ",".join((*DEJA_EXCLUDED, *extra_excluded()))}


def _log(msg: str) -> None:
    """deja 调用失败时留证据：M2 验收里 get_context(session:…) 间歇性返回空，事后复现不出来。"""
    try:
        paths.log_dir().mkdir(parents=True, exist_ok=True)
        with open(paths.log_dir() / "deja.log", "a", encoding="utf-8") as f:
            f.write(f"{datetime.now().isoformat(timespec='seconds')} {msg}\n")
    except OSError:
        pass


def _run(args: list[str], timeout: float):
    started = time.monotonic()
    try:
        p = subprocess.run([binary(), *args], capture_output=True, text=True, timeout=timeout,
                           encoding="utf-8", errors="replace",
                           stdin=subprocess.DEVNULL, env=deja_env(), **no_window())
    except subprocess.TimeoutExpired:
        _log(f"timeout after {timeout}s: deja {' '.join(args[:2])}")
        return None
    except OSError as e:
        _log(f"cannot run deja: {e}")
        return None
    if p.returncode != 0:
        _log(f"exit {p.returncode} in {time.monotonic() - started:.1f}s: deja {' '.join(args[:2])}: "
             f"{p.stderr.strip()[-300:]}")
        return None
    return p.stdout


def _hit_list(data) -> list:
    if isinstance(data, list):
        return data
    if isinstance(data, dict):
        return data.get("hits") or []
    return []


def _text_of(hit: dict) -> str:
    snippets = [s for s in (hit.get("snippets") or []) if isinstance(s, str)]
    if snippets:
        return "；".join(snippets)
    session = hit.get("session") or {}
    messages = session.get("messages") or hit.get("messages") or []
    texts = [m.get("text", "") for m in messages[:2] if isinstance(m, dict)]
    return "；".join(t for t in texts if t)


RECALL_HEAD_RE = re.compile(r"^\d+\. \[(?P<harness>[^\]]+)\] (?P<project>.+?) · (?P<id>[0-9a-f][0-9a-f-]{7,}) · ")


def parse_recall(text: str) -> list[dict]:
    """解析 deja MCP recall 的文本：每个会话一行「序号. [工具] 项目 · id · …」，下面若干行「- 片段」。"""
    hits, cur = [], None
    for line in (text or "").splitlines():
        m = RECALL_HEAD_RE.match(line.strip())
        if m:
            cur = {"id": m["id"], "project": m["project"], "harness": m["harness"], "snippets": []}
            hits.append(cur)
        elif cur and line.lstrip().startswith("- "):
            cur["snippets"].append(line.lstrip()[2:].lstrip("… ").strip())
    for h in hits:
        h["text"] = "；".join(h.pop("snippets"))
    return hits


def _cli_hits(query: str, limit: int, timeout: float) -> list[dict]:
    out = _run(["--json", "--limit", str(limit), query], timeout)
    try:
        data = json.loads(out) if out else []
    except json.JSONDecodeError:
        return []
    hits = []
    for hit in _hit_list(data):
        if not isinstance(hit, dict):
            continue
        session = hit.get("session") or {}
        sid = session.get("id") or hit.get("session_id") or hit.get("id")
        if sid:
            hits.append({"id": sid, "project": session.get("project") or "", "harness": session.get("harness"),
                         "text": _text_of(hit),
                         "title": session.get("title"), "ts": session.get("updated") or hit.get("updated"),
                         "score": float(hit.get("score") or 0.0)})
    return hits


def deja_search(query: str, limit: int = 5, timeout: float = 3.0, exclude_ids=(),
                skip_harnesses=()) -> list[dict]:
    """优先走核心进程里常驻的 deja（快），核心进程没在跑时退回命令行。

    exclude_ids：memlog 里被 forget 的 session；连同开发 memlog 的会话一起丢掉，避免经 deja 漏出。
    skip_harnesses：memlog 自己已经存了的工具（claude），只让 deja 补充其他工具的历史。
    """
    text = query_bridge(query, limit=limit + 5)       # 多取几条，过滤后仍有 limit 条
    raw = parse_recall(text) if text is not None else _cli_hits(query, limit + 5, timeout)
    hits = []
    for h in raw:
        if (h["id"] in exclude_ids or h.get("harness") in skip_harnesses
                or session_project_excluded(h.get("project") or "")):
            continue
        hits.append({"layer": "session", "uid": f"session:{h['id']}", "id": h["id"],
                     "title": h.get("title") or h.get("project") or h["id"], "text": h.get("text", ""),
                     "ts": h.get("ts"), "score": h.get("score", 0.0)})
    return hits[:limit]


def deja_ctx(session_id: str, timeout: float = 20.0) -> str:
    """取 session 摘要。属于下钻操作，允许慢一些：deja 正在刷新索引时 8 秒不够（M2 验收第 13 题）。"""
    out = _run(["ctx", session_id], timeout)
    return (out or "").strip()
