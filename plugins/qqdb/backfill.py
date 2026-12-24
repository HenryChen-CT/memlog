"""一次性回填工具：把指定会话的历史消息从 nt_msg.db 补进 memlog。

和 poll 插件共用一套解析（pb/render/db），但**不使用核心的 qqdb 游标**，而是维护
自己的进度文件 `state/qqdb/backfill.json`，因此不会打乱日常增量采集的游标。

用法（在仓库根目录、-.venv 里跑）：

    .venv/bin/python -I plugins/qqdb/backfill.py --conversation kai --full
    .venv/bin/python -I plugins/qqdb/backfill.py                     # 默认：从库里已有该会话的最新消息之后补缺口
    .venv/bin/python -I plugins/qqdb/backfill.py --conversation kai --since 2026-09-01
    .venv/bin/python -I plugins/qqdb/backfill.py --conversation kai --dry-run
    .venv/bin/python -I plugins/qqdb/backfill.py --reset             # 清进度，重来

隐私：回填只写 memlog 自己的库；对源库只读；镜像仍是密文；只有 `allow/qqdb.json`
里的会话会被处理（写库前还会再过一遍 `Whitelist`）。
"""
from __future__ import annotations

import argparse
import json
import os
import sys
import time
from datetime import datetime, timezone
from pathlib import Path

HERE = Path(__file__).resolve().parent
sys.path.insert(0, str(HERE))
sys.path.insert(0, str(HERE.parents[1]))       # 仓库根：import memlog.*

import db          # noqa: E402
import ocr as image_ocr     # noqa: E402
import plugin as qqplugin   # noqa: E402
import render      # noqa: E402
from memlog import paths                     # noqa: E402
from memlog.plugin import Handler, load_manifest   # noqa: E402
from memlog.store import Store               # noqa: E402
from memlog.whitelist import Whitelist       # noqa: E402

DEFAULT_BATCH = 2000
DEFAULT_GAP_DAYS = 30          # 没有任何历史事件的会话，默认回填这么多天
GROUP_SQL = ('SELECT "40001" AS msg_id, "40050" AS ts, "40020" AS sender_uid, '
             '"40090" AS name_remark, "40093" AS name_card, "40011" AS msg_type, '
             '"40012" AS subtype, "40800" AS blob '
             'FROM group_msg_table WHERE "40021" = ? AND '
             '("40050" > ? OR ("40050" = ? AND "40001" > ?)) '
             'ORDER BY "40050", "40001" LIMIT ?')
C2C_SQL = ('SELECT "40001" AS msg_id, "40050" AS ts, "40020" AS sender_uid, '
           'NULL AS name_remark, NULL AS name_card, "40011" AS msg_type, '
           '"40012" AS subtype, "40800" AS blob '
           'FROM c2c_msg_table WHERE "40021" = ? AND '
           '("40050" > ? OR ("40050" = ? AND "40001" > ?)) '
           'ORDER BY "40050", "40001" LIMIT ?')


def log(msg: str) -> None:
    print(msg, file=sys.stderr, flush=True)


def parse_when(value: str) -> int:
    """'2026-09-01' 或完整 ISO 时间 → unix 秒（日期按 UTC 零点）。"""
    text = value.strip()
    try:
        if len(text) == 10:
            dt = datetime.strptime(text, "%Y-%m-%d").replace(tzinfo=timezone.utc)
        else:
            dt = datetime.fromisoformat(text)
            if dt.tzinfo is None:
                dt = dt.replace(tzinfo=timezone.utc)
    except ValueError as e:
        raise SystemExit(f"--since 解析失败: {value!r} ({e})")
    return int(dt.timestamp())


def initial_start(*, full: bool, since_ts: int | None, progress: dict | None,
                  store_last_ts: int | None, now: int, gap_days: int = DEFAULT_GAP_DAYS) -> tuple[int, int]:
    """一个会话本轮的起读点 (ts, msg_id)。纯函数，方便单测。"""
    if progress and progress.get("ts") is not None:
        return int(progress["ts"]), int(progress.get("id") or 0)
    if full:
        return 0, 0
    if since_ts is not None:
        return int(since_ts), 0
    if store_last_ts is not None:          # 默认：补「已有历史」之后的缺口
        return int(store_last_ts) + 1, 0
    return now - gap_days * 86400, 0


def _reverse_unique(mapping: dict) -> dict:
    """name → id；重名时保留第一个并提示（白名单按名字匹配，重名本身就有歧义）。"""
    out = {}
    for k, name in mapping.items():
        out.setdefault(name, k)
    return out


def main(argv=None) -> int:
    p = argparse.ArgumentParser(description="QQ 本地库历史回填（一次性工具）")
    p.add_argument("--conversation", action="append", default=None,
                   help="会话名，可重复；默认 allow/qqdb.json 里的全部会话")
    p.add_argument("--full", action="store_true", help="从最早一条开始（全量）")
    p.add_argument("--since", help="从某个时间开始（YYYY-MM-DD 或 ISO 时间）")
    p.add_argument("--batch", type=int, default=DEFAULT_BATCH)
    p.add_argument("--dry-run", action="store_true", help="只统计条数，不写库")
    p.add_argument("--reset", action="store_true", help="清掉进度重新开始")
    p.add_argument("--gap-days", type=int, default=DEFAULT_GAP_DAYS,
                   help="没有历史事件的会话默认回填天数")
    p.add_argument("--no-ocr", action="store_true", help="不识别图片里的文字")
    args = p.parse_args(argv)
    if args.full and args.since:
        raise SystemExit("--full 与 --since 只能二选一")

    state_file = paths.state_dir() / "qqdb" / "backfill.json"
    state = {"convs": {}}
    if state_file.exists():
        try:
            state = json.loads(state_file.read_text(encoding="utf-8"))
        except ValueError:
            state = {"convs": {}}
    if args.reset:
        state = {"convs": {}}
        state_file.parent.mkdir(parents=True, exist_ok=True)
        state_file.write_text(json.dumps(state, ensure_ascii=False), encoding="utf-8")
        log("已清空回填进度")

    store = Store()
    wl = Whitelist(store, required={"qqdb"})
    manifest = load_manifest(HERE)
    handler = Handler(manifest, store, wl, alert=lambda k, m: log(f"ALERT {k}: {m}"))

    try:
        allowed = {str(x) for x in json.loads(paths.allow_file("qqdb").read_text(encoding="utf-8"))}
    except (OSError, ValueError):
        allowed = set()
    targets = args.conversation or sorted(allowed)
    if not targets:
        log("没有要回填的会话（allow/qqdb.json 为空）")
        return 1

    account = db.account_dir()
    if account is None:
        log("找不到 QQ 账号数据目录")
        return 1
    db_key = db.key()
    work = paths.state_dir() / "qqdb-backfill"
    clean, written, full_copy = db.prepare_mirror(account / "nt_db" / "nt_msg.db", work)
    log(f"镜像{'整份' if full_copy else '增量'}写 {written/1e6:.1f}MB")
    conn = db.open_encrypted(clean, db_key)
    now = int(time.time())
    since_ts = parse_when(args.since) if args.since else None
    ocr = None if args.no_ocr else image_ocr.ImageOcr(account)

    try:
        group_names = qqplugin.read_group_names(account, work, db_key)
        profile_names, remarks = qqplugin.read_profiles(account, work, db_key)
        by_group = _reverse_unique({code: name for code, name in group_names.items()})
        by_profile = _reverse_unique(profile_names)
        my_names = qqplugin.my_names()
        my_uid = (store.get_cursor("qqdb") or {}).get("my_uid") or qqplugin.detect_my_uid(conn)

        summary = {}
        for name in targets:
            if name not in allowed:
                log(f"跳过 {name!r}：不在 allow/qqdb.json")
                continue
            conv_row = next((c for c in store.conversations("qqdb") if c["conv_id"] == name), None)
            kind = conv_row["kind"] if conv_row else ("group" if name in by_group else "private")
            key = by_group.get(name) if kind == "group" else by_profile.get(name)
            if key is None:
                log(f"跳过 {name!r}：解析不出群号 / uid（可能已退群或名字变了）")
                continue
            table, sql = ("group_msg_table", GROUP_SQL) if kind == "group" else ("c2c_msg_table", C2C_SQL)
            conv = {"id": name, "name": name, "kind": kind}
            store_last = store.db.execute(
                "select max(ts) from events where conv_name=?", (name,)).fetchone()[0]
            store_last_ts = int(datetime.fromisoformat(store_last).timestamp()) if store_last else None
            start_ts, start_id = initial_start(
                full=args.full, since_ts=since_ts, progress=state["convs"].get(name),
                store_last_ts=store_last_ts, now=now, gap_days=args.gap_days)

            if args.dry_run:
                total = conn.execute(
                    f'SELECT COUNT(*) FROM {table} WHERE "40021"=? AND '
                    '("40050" > ? OR ("40050" = ? AND "40001" >= ?))',
                    (key, start_ts, start_ts, start_id)).fetchone()[0]
                summary[name] = {"kind": kind, "from": start_ts, "would_process": total}
                log(f"[dry] {name}: {kind}，从 {datetime.fromtimestamp(start_ts, timezone.utc)} 起约 {total} 条")
                continue

            written_events = 0
            last_ts, last_id = start_ts, start_id
            while True:
                rows = db.dict_rows(conn, sql, (key, last_ts, last_ts, last_id, args.batch))
                if not rows:
                    prev = state["convs"].get(name, {})
                    state["convs"][name] = {"ts": last_ts, "id": last_id, "done": True,
                                            "processed": int(prev.get("processed") or 0)}
                    state_file.parent.mkdir(parents=True, exist_ok=True)
                    state_file.write_text(json.dumps(state, ensure_ascii=False), encoding="utf-8")
                    break
                for row in rows:
                    event = render.message_event(conv, row, my_uid=my_uid, my_names=my_names, ocr=ocr,
                                                 remarks=remarks)
                    if event is not None:
                        handler.handle_line(json.dumps({"type": "event", "event": event}, ensure_ascii=False))
                        written_events += 1
                    last_ts, last_id = int(row["ts"]), int(row["msg_id"])
                processed = int(state["convs"].get(name, {}).get("processed") or 0) + len(rows)
                state["convs"][name] = {"ts": last_ts, "id": last_id, "done": False, "processed": processed}
                state_file.parent.mkdir(parents=True, exist_ok=True)
                state_file.write_text(json.dumps(state, ensure_ascii=False), encoding="utf-8")
                log(f"{name}: 已处理 {written_events} 条（store: inserted {handler.stats['stored']} / "
                    f"unchanged {handler.stats['unchanged']} / dropped {handler.stats['dropped']}），"
                    f"进度 {datetime.fromtimestamp(last_ts, timezone.utc):%Y-%m-%d %H:%M}")
            summary[name] = {"kind": kind, "from": start_ts, "processed": written_events,
                             "stats": dict(handler.stats)}
            log(f"完成 {name}: {written_events} 条；累计 stats={handler.stats}"
                + (f"；图片识别 {ocr.stats}" if ocr else ""))
        print(json.dumps(summary, ensure_ascii=False))
        return 0
    finally:
        if ocr:
            ocr.close()
        try:
            conn.close()
        except Exception:
            pass
        db.invalidate_mirror(work)      # 一次性工具：镜像用完删掉，避免多占 1.7GB


if __name__ == "__main__":
    sys.exit(main())
