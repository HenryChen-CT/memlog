"""菜单栏专用内部只读桥接（不对外暴露为 CLI/MCP 契约）。

职责：
1. `context`：按精确 `(source, id)` 锚定事件，复用 `memlog.context.event_context` 取相邻消息
   （自动兼顾非 session 的 thread、同时间戳 rowid 顺序、QQ/微信 `extra.order_key`、跨来源同 ID），
   并附带 `memlog.context.image_paths` 解析出的本机原图路径。找不到锚点时返回
   `{"found": false, "anchor": {...}, "events": []}`，绝不兜底无关内容。
2. `search`：复用 `memlog.feed.search` 按来源独立检索（传入 `--source` 时直接走该来源检索，
   不会只过滤跨源前 30 条导致错报无结果）。

本模块仅以只读方式打开 SQLite，不触发采集，不记录搜索词或原文日志。
"""
import argparse
import json
import sys

from memlog import feed
from memlog.context import event_context, image_paths
from memlog.store import open_readonly


def fetch_event_context(db, source: str, event_id: str, radius: int = 3) -> dict:
    """按精确 (source, id) 锚定取前后文与本机原图路径；锚点缺失时返回 found=False 且 events=[]。"""
    src = (source or "").strip()
    eid = (event_id or "").strip()
    if not src or not eid:
        return {"found": False, "anchor": {"source": src, "id": eid}, "events": []}

    row = db.execute("select * from events where source=? and id=?", (src, eid)).fetchone()
    if row is None:
        return {"found": False, "anchor": {"source": src, "id": eid}, "events": []}

    ctx_rows = event_context(db, row, radius=max(1, min(int(radius), 20)))
    events = []
    for r in ctx_rows:
        events.append({
            "source": r["source"],
            "id": r["id"],
            "ts": r["ts"] or "",
            "conv_id": r["conv_id"],
            "conv_name": r["conv_name"],
            "actor_name": r["actor_name"],
            "is_me": bool(r["is_me"]),
            "text": r["text"] or "",
            "images": image_paths(r),
            "thread_id": r.get("thread_id"),
        })
    return {
        "found": True,
        "anchor": {"source": src, "id": eid},
        "events": events,
    }


def run_search(db, query: str, source: str | None = None, limit: int = 30) -> dict:
    """只读检索：显式指定 source 时直接在该来源内检索，避免跨源前 30 条截断导致漏结果。"""
    src = (source or "").strip()
    if src == "all":
        src = ""
    return feed.search(db, query, source=src or None, limit=max(1, min(int(limit), 100)))


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(prog="python -m memlog._menubar_bridge", add_help=False)
    sub = parser.add_subparsers(dest="cmd", required=True)

    p_ctx = sub.add_parser("context")
    p_ctx.add_argument("--source", required=True)
    p_ctx.add_argument("--id", required=True)
    p_ctx.add_argument("--radius", type=int, default=3)

    p_search = sub.add_parser("search")
    p_search.add_argument("--source", default=None)
    p_search.add_argument("--limit", type=int, default=30)

    args = parser.parse_args(argv)
    db = open_readonly()
    try:
        if args.cmd == "context":
            out = fetch_event_context(db, args.source, args.id, radius=args.radius)
        else:
            query = sys.stdin.read()
            out = run_search(db, query, source=args.source, limit=args.limit)
    finally:
        db.close()

    print(json.dumps(out, ensure_ascii=False))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
