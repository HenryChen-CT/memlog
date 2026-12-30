"""跨平台 Markdown / Obsidian 笔记增量采集插件（L2 样板蓝图，纯标准库）。

契约要点：
- stdout 只输出 JSONL，诊断写 stderr；
- 按顶级子目录划分子单元（根目录文件归入 "root"），先上报 conversation，再仅读取
  MEMLOG_ALLOW_FILE 已放行的单元；
- 未放行单元不推进游标，后续勾选白名单时自动补采；
- 以 {unit_id: {rel_path: mtime_ns}} 做增量游标，支持新增、编辑覆盖与删除撤回（delete）；
- 支持 MEMLOG_QUICK=1 与 MEMLOG_RUN_MODE=partial + MEMLOG_TARGETS（均不推进全局游标）。
"""
from __future__ import annotations

import json
import os
import sys
import tomllib
from datetime import datetime, timezone
from pathlib import Path

SKIP_DIRS = {".git", ".obsidian", ".trash", ".venv", "__pycache__", "node_modules"}
DEFAULT_MAX_BYTES = 512 * 1024


def emit(obj: dict) -> None:
    print(json.dumps(obj, ensure_ascii=False), flush=True)


def _read_config() -> dict:
    """从 $MEMLOG_HOME/config.toml（或由 MEMLOG_STATE_DIR 推断的目录）读取 [markdown-notes] 段。"""
    home = os.environ.get("MEMLOG_HOME")
    if not home:
        state = os.environ.get("MEMLOG_STATE_DIR")
        if state:
            home = str(Path(state).resolve().parent)
    if not home:
        return {}
    cfg = Path(home) / "config.toml"
    if not cfg.is_file():
        return {}
    try:
        data = tomllib.loads(cfg.read_text(encoding="utf-8"))
    except (OSError, tomllib.TOMLDecodeError):
        return {}
    sec = data.get("markdown-notes")
    return sec if isinstance(sec, dict) else {}


def notes_dir(cfg: dict) -> Path | None:
    raw = (os.environ.get("MEMLOG_MARKDOWN_NOTES_DIR") or str(cfg.get("dir") or "")).strip()
    if not raw:
        return None
    return Path(raw).expanduser()


def allowed_units() -> set[str]:
    path = os.environ.get("MEMLOG_ALLOW_FILE")
    if not path:
        return set()
    try:
        data = json.loads(Path(path).read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return set()
    return {str(x) for x in data} if isinstance(data, list) else set()


def load_cursor() -> dict:
    try:
        raw = json.loads(os.environ.get("MEMLOG_CURSOR") or "null")
    except ValueError:
        return {}
    return raw if isinstance(raw, dict) else {}


def load_targets() -> set[str] | None:
    raw = os.environ.get("MEMLOG_TARGETS")
    if not raw:
        return None
    try:
        data = json.loads(raw)
    except ValueError:
        return None
    if not isinstance(data, list):
        return None
    cleaned = {str(x).strip() for x in data if isinstance(x, str) and str(x).strip()}
    return cleaned or None


def scan_markdown_files(root: Path) -> dict[str, list[tuple[str, Path, os.stat_result]]]:
    """扫描 root 下所有非隐藏 .md 文件，按顶级子目录分组返回 {unit_id: [(rel_posix, path, stat), ...]}。"""
    root_resolved = root.resolve()
    grouped: dict[str, list[tuple[str, Path, os.stat_result]]] = {}
    for dirpath, dirnames, filenames in os.walk(root_resolved, followlinks=False):
        dirnames[:] = sorted(
            d for d in dirnames
            if not d.startswith(".")
            and d not in SKIP_DIRS
            and not (Path(dirpath) / d).is_symlink()
        )
        cur = Path(dirpath)
        for fname in sorted(filenames):
            if fname.startswith(".") or not fname.lower().endswith(".md"):
                continue
            fpath = cur / fname
            if fpath.is_symlink():
                try:
                    resolved = fpath.resolve()
                    resolved.relative_to(root_resolved)
                except (OSError, ValueError):
                    continue
            try:
                st = fpath.stat()
            except OSError:
                continue
            if not fpath.is_file():
                continue
            rel = fpath.relative_to(root_resolved)
            rel_posix = rel.as_posix()
            unit_id = rel.parts[0] if len(rel.parts) > 1 else "root"
            grouped.setdefault(unit_id, []).append((rel_posix, fpath, st))
    return grouped


def _extract_title(rel_posix: str, content: str) -> str:
    for line in content.splitlines():
        s = line.strip()
        if s.startswith("# "):
            title = s[2:].strip()
            if title:
                return title
    return Path(rel_posix).stem


def to_event(unit_id: str, rel_posix: str, st: os.stat_result, content: str, author_name: str) -> dict:
    ts = datetime.fromtimestamp(st.st_mtime, tz=timezone.utc).isoformat()
    title = _extract_title(rel_posix, content)
    text = f"# {title}\n\n{content.strip()}" if not content.lstrip().startswith("# ") else content.strip()
    return {
        "id": rel_posix,
        "conversation": {"id": unit_id, "name": unit_id, "kind": "group"},
        "ts": ts,
        "actor": {"id": "me", "name": author_name, "is_me": True},
        "text": text,
        "capture": "file",
        "confidence": 1.0,
        "extra": {
            "path": rel_posix,
            "title": title,
            "mtime_ns": st.st_mtime_ns,
        },
    }


def main() -> int:
    cfg = _read_config()
    root = notes_dir(cfg)
    if root is None:
        print("[markdown-notes] notes directory not configured (set MEMLOG_MARKDOWN_NOTES_DIR or [markdown-notes].dir)",
              file=sys.stderr)
        return 1
    if not root.is_dir():
        print(f"[markdown-notes] notes directory not found: {root}", file=sys.stderr)
        return 1

    max_bytes = int(cfg.get("max_bytes") or DEFAULT_MAX_BYTES)
    author_name = str(cfg.get("author_name") or "Me")

    raw_mode = (os.environ.get("MEMLOG_RUN_MODE") or "").strip().lower()
    quick = raw_mode == "quick" or (not raw_mode and os.environ.get("MEMLOG_QUICK") == "1")
    partial = raw_mode == "partial"
    targets = load_targets() if partial else None

    grouped = scan_markdown_files(root)
    cursor = load_cursor()
    prev_units = cursor.get("units") if isinstance(cursor.get("units"), dict) else {}
    new_units: dict[str, dict[str, int]] = {
        str(uid): {str(k): int(v) for k, v in files.items()}
        for uid, files in prev_units.items()
        if isinstance(files, dict)
    }

    # 先上报所有发现的单元（partial 模式不上报全量列表）
    if not partial:
        all_unit_ids = sorted(set(grouped.keys()) | set(new_units.keys()))
        for uid in all_unit_ids:
            emit({"type": "conversation", "conversation": {"id": uid, "name": uid, "kind": "group"}})

    allowed = allowed_units()
    scan_ids = sorted((set(grouped.keys()) | set(new_units.keys())) & allowed)
    if partial and targets is not None:
        scan_ids = [uid for uid in scan_ids if uid in targets]

    for uid in scan_ids:
        prev_map = dict(new_units.get(uid, {}))
        curr_map: dict[str, int] = {}
        for rel_posix, fpath, st in grouped.get(uid, []):
            if st.st_size > max_bytes:
                print(f"[markdown-notes] skip oversized file ({st.st_size}B): {rel_posix}", file=sys.stderr)
                continue
            if prev_map.get(rel_posix) == st.st_mtime_ns:
                curr_map[rel_posix] = st.st_mtime_ns
                continue
            try:
                content = fpath.read_text(encoding="utf-8", errors="replace")
            except OSError as exc:
                print(f"[markdown-notes] skip unreadable file {rel_posix}: {exc}", file=sys.stderr)
                if rel_posix in prev_map:
                    curr_map[rel_posix] = prev_map[rel_posix]
                continue
            curr_map[rel_posix] = st.st_mtime_ns
            emit({"type": "event", "event": to_event(uid, rel_posix, st, content, author_name)})

        # 已跟踪文件被删 → 发出 delete 撤回
        for gone in sorted(set(prev_map.keys()) - set(curr_map.keys())):
            emit({"type": "delete", "id": gone})

        if not quick and not partial:
            if curr_map:
                new_units[uid] = curr_map
            else:
                new_units.pop(uid, None)

    if not quick and not partial:
        emit({"type": "cursor", "value": {"units": new_units}})
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
