"""memlog 最小虚构示例插件（poll）。

读取本地 JSONL 样本（默认同目录 sample_feed.jsonl，可用 MEMLOG_MINIMAL_NOTES_FEED 覆盖），
演示第三方插件必须遵守的核心契约（兼容 v0.2.x 已发布核心与 v0.3.0 待发布自适应调度扩展）：
- stdout 仅输出 JSONL，诊断信息写 stderr；
- 先上报 conversation，再按 MEMLOG_ALLOW_FILE 只读取已放行单元；
- 未放行单元不推进游标，用户勾选白名单后仍可补采历史；
- 使用 (updated_at, id) 复合游标支持增量、编辑覆盖与 delete 撤回；
- 支持 MEMLOG_QUICK=1（不推进游标）与超时预算（exit 75 分块续采）；
- 支持 v0.3.0 可选局部轮（MEMLOG_RUN_MODE=partial + MEMLOG_TARGETS）：仅扫描命中目标且已放行的单元，
  不推进全局游标；在未提供 MEMLOG_RUN_MODE 的 v0.2.x 核心上默认回退为 full 模式。
"""
from __future__ import annotations

import json
import os
import sys
import time
from pathlib import Path

PARTIAL_EXIT = 75
DEFAULT_BATCH = 500
TIME_MARGIN_SECONDS = 5.0


def emit(obj: dict) -> None:
    print(json.dumps(obj, ensure_ascii=False), flush=True)


def feed_path() -> Path:
    raw = os.environ.get("MEMLOG_MINIMAL_NOTES_FEED")
    if raw:
        return Path(raw)
    return Path(__file__).resolve().parent / "sample_feed.jsonl"


def allowed_units() -> set[str]:
    """读取核心下发的放行单元列表；未提供或文件不存在时默认不采任何单元。"""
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
    """读取 v0.3.0 局部轮目标单元列表；未设置或为空列表时返回 None（由调用方按全部已放行单元处理）。"""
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


def load_records(path: Path) -> list[dict]:
    records: list[dict] = []
    with path.open(encoding="utf-8") as fh:
        for line_no, raw in enumerate(fh, 1):
            line = raw.strip()
            if not line:
                continue
            try:
                item = json.loads(line)
            except json.JSONDecodeError as exc:
                print(f"[minimal-notes] skip malformed line {line_no}: {exc}", file=sys.stderr)
                continue
            if isinstance(item, dict):
                records.append(item)
    return records


def unit_of(rec: dict) -> dict:
    return {
        "id": str(rec["channel_id"]),
        "name": str(rec["channel_name"]),
        "kind": str(rec.get("channel_kind") or "group"),
    }


def to_event(rec: dict) -> dict:
    conv = unit_of(rec)
    event = {
        "id": str(rec["id"]),
        "conversation": conv,
        "ts": str(rec["ts"]),
        "actor": {
            "id": str(rec.get("author_id") or "unknown"),
            "name": str(rec.get("author_name") or "Unknown"),
            "is_me": bool(rec.get("is_me", False)),
        },
        "text": str(rec.get("text") or ""),
        "capture": "file",
        "confidence": 1.0,
        "extra": {
            "updated_at": str(rec.get("updated_at") or rec["ts"]),
        },
    }
    if rec.get("thread_id"):
        event["thread_id"] = str(rec["thread_id"])
    if rec.get("order_key"):
        event["extra"]["order_key"] = str(rec["order_key"])
    return event


def main() -> int:
    for _stream in (sys.stdout, sys.stderr):
        if hasattr(_stream, "reconfigure"):
            try:
                _stream.reconfigure(encoding="utf-8", errors="replace")
            except (OSError, ValueError):
                pass
    started = time.monotonic()
    timeout = float(os.environ.get("MEMLOG_TIMEOUT") or 120)
    deadline = started + max(1.0, timeout - TIME_MARGIN_SECONDS)
    batch_limit = int(os.environ.get("MEMLOG_MINIMAL_NOTES_BATCH") or DEFAULT_BATCH)
    run_mode = os.environ.get("MEMLOG_RUN_MODE") or ("quick" if os.environ.get("MEMLOG_QUICK") == "1" else "full")
    quick = run_mode == "quick" or os.environ.get("MEMLOG_QUICK") == "1"
    partial_mode = run_mode == "partial"

    src = feed_path()
    if not src.is_file():
        msg = f"数据源文件不存在：{src}"
        print(f"[minimal-notes] {msg}", file=sys.stderr)
        emit({"type": "error", "message": msg})
        return 1

    try:
        records = load_records(src)
    except OSError as exc:
        msg = f"读取数据源失败：{exc}"
        print(f"[minimal-notes] {msg}", file=sys.stderr)
        emit({"type": "error", "message": msg})
        return 1

    # 1. 完整轮上报所有发现的采集单元，让核心在白名单中展示它们；局部轮只关注已授权目标
    if not partial_mode:
        seen_units: dict[str, dict] = {}
        for rec in records:
            if rec.get("channel_id") and rec.get("channel_name"):
                u = unit_of(rec)
                seen_units[u["id"]] = u
        for u in seen_units.values():
            emit({"type": "conversation", "conversation": u})

    # 2. 按核心下发的白名单只采集已放行单元；局部轮进一步收窄到 MEMLOG_TARGETS ∩ allowed_units
    allowed = allowed_units()
    targets = load_targets() if partial_mode else None
    active_units = (allowed & targets) if targets is not None else allowed

    cursor = load_cursor()
    unit_cursors: dict[str, dict] = dict(cursor.get("units") or {})

    # 按 (updated_at, id) 稳定排序，确保分批与断点续采不漏不重
    def sort_key(rec: dict) -> tuple[str, str]:
        return (str(rec.get("updated_at") or rec.get("ts") or ""), str(rec.get("id") or ""))

    emitted = 0
    chunk_incomplete = False
    for rec in sorted(records, key=sort_key):
        uid = str(rec.get("channel_id") or "")
        rid = str(rec.get("id") or "")
        ver = str(rec.get("updated_at") or rec.get("ts") or "")
        if not uid or not rid or not ver:
            continue
        if uid not in active_units:
            continue
        prev = unit_cursors.get(uid) or {}
        prev_key = (str(prev.get("updated_at") or ""), str(prev.get("id") or ""))
        if (ver, rid) <= prev_key:
            continue

        if emitted >= batch_limit or time.monotonic() >= deadline:
            chunk_incomplete = True
            break

        if rec.get("deleted"):
            emit({"type": "delete", "id": rid})
        else:
            emit({"type": "event", "event": to_event(rec)})

        unit_cursors[uid] = {"updated_at": ver, "id": rid}
        emitted += 1

    # 3. 局部轮（partial）和快速轮（quick）绝不推进全局游标；常规完整轮或分块轮提交游标
    if not quick and not partial_mode:
        emit({"type": "cursor", "value": {"version": 1, "units": unit_cursors}})

    if chunk_incomplete and not partial_mode:
        return PARTIAL_EXIT
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
