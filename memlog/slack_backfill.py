"""Slack 历史图片补采：为白名单内最近 N 天的旧 Slack 带图事件补下载原图、跑 Vision OCR 并写回库。

用法：
    memlog backfill-slack-images --days 30 --dry-run
    memlog backfill-slack-images --days 30
"""
from __future__ import annotations

import importlib.util
import json
import re
import sys
from collections import defaultdict
from datetime import datetime, timedelta, timezone
from pathlib import Path

from memlog import paths
from memlog.store import Store, open_readonly

IMG_MARK_RE = re.compile(r"\[图片(?: ×(\d+))?\]")


def _resolve_slack_dir() -> Path:
    """优先使用用户已安装到 plugins/slack 的版本，未安装时退回 recipes/slack 蓝图目录。"""
    installed = paths.REPO / "plugins" / "slack"
    if (installed / "plugin.py").is_file():
        return installed
    return paths.REPO / "recipes" / "slack"


def _load_slack_modules():
    slack_dir = _resolve_slack_dir()
    if str(slack_dir) not in sys.path:
        sys.path.insert(0, str(slack_dir))
    plugin_spec = importlib.util.spec_from_file_location("_memlog_slack_plugin", slack_dir / "plugin.py")
    images_spec = importlib.util.spec_from_file_location("_memlog_slack_images", slack_dir / "images.py")
    assert plugin_spec and plugin_spec.loader and images_spec and images_spec.loader
    plugin_mod = importlib.util.module_from_spec(plugin_spec)
    images_mod = importlib.util.module_from_spec(images_spec)
    plugin_spec.loader.exec_module(plugin_mod)
    images_spec.loader.exec_module(images_mod)
    return plugin_mod, images_mod


def find_candidates(db, *, days: int = 30, now: datetime | None = None) -> list[dict]:
    """查出白名单内最近 N 天、含 `[图片` 且 `attachments = '[]'` 的 Slack 历史事件。"""
    now = now or datetime.now(timezone.utc)
    since = (now - timedelta(days=days)).isoformat()
    rows = db.execute(
        """
        select e.id, e.conv_id, e.conv_name, e.conv_kind, e.ts, e.thread_id, e.text, e.extra
        from events e
        join conversations c on c.source = e.source and c.conv_id = e.conv_id
        where e.source = 'slack'
          and c.status = 'allowed'
          and e.ts >= ?
          and e.attachments = '[]'
          and e.text like '%[图片%'
        order by e.ts asc
        """,
        (since,),
    ).fetchall()
    return [dict(r) for r in rows]


def _estimate_images(rows: list[dict]) -> int:
    total = 0
    for r in rows:
        m = IMG_MARK_RE.search(r.get("text") or "")
        total += int(m.group(1)) if (m and m.group(1)) else 1
    return total


def _replace_image_mark(old_text: str, image_marks: list[str]) -> str:
    if not image_marks:
        return old_text
    replacement = "\n".join(image_marks)
    if IMG_MARK_RE.search(old_text):
        return IMG_MARK_RE.sub(lambda _m: replacement, old_text, count=1)
    return f"{old_text}\n{replacement}".strip()


def _build_spaces(plugin_mod) -> list[tuple[object, dict, dict]]:
    cookie = plugin_mod.d_cookie()
    only = plugin_mod.configured_workspaces()
    tokens = plugin_mod.get_tokens(cookie, only)
    users = plugin_mod.load_users_cache()
    throttle = plugin_mod.Throttle()
    spaces = []
    for token in tokens:
        slack = plugin_mod.Slack(token, cookie, users=users, throttle=throttle)
        auth = slack.api("auth.test")
        if not auth.get("ok"):
            continue
        convs = {
            c["id"]: c for c in slack.paged(
                "users.conversations", "channels",
                types="public_channel,private_channel,mpim,im", exclude_archived="true", limit=200,
            )
        }
        spaces.append((slack, auth, convs))
    return spaces


def _pick_slack(spaces: list[tuple[object, dict, dict]], conv_id: str, extra: dict):
    for slack, _auth, convs in spaces:
        if conv_id in convs:
            return slack
    team_id = extra.get("team_id")
    team = extra.get("team")
    for slack, auth, _convs in spaces:
        if (team_id and auth.get("team_id") == team_id) or (team and auth.get("team") == team):
            return slack
    # 有明确的 team_id / team 但未匹配到任何 workspace 时，不再错用 spaces[0]（多 workspace 避免跨区拉错）
    if team_id or team:
        return None
    return spaces[0][0] if spaces else None


def _fetch_messages_for_conv(slack, conv_id: str, rows: list[dict], fetch_replies_fn) -> dict[str, dict]:
    """按 thread 分组拉取 `conversations.replies`，顶层消息按 ts 精准拉取 `conversations.history`。"""
    found: dict[str, dict] = {}
    threads: set[str] = set()
    standalone_ts: list[str] = []

    for r in rows:
        _, _, msg_ts = r["id"].partition(":")
        tid = r.get("thread_id")
        if tid and ":" in tid:
            _, _, tts = tid.partition(":")
            threads.add(tts)
        elif msg_ts:
            standalone_ts.append(msg_ts)

    for tts in sorted(threads):
        res = fetch_replies_fn(slack, conv_id, tts)
        if res.get("ok"):
            for m in res.get("messages") or []:
                if m.get("ts"):
                    found[str(m["ts"])] = m

    for ts in standalone_ts:
        if ts in found:
            continue
        res = slack.api("conversations.history", channel=conv_id, latest=ts, oldest=ts, inclusive="true", limit=1)
        if res.get("ok"):
            for m in res.get("messages") or []:
                if m.get("ts"):
                    found[str(m["ts"])] = m
    return found


def backfill_slack_images(*, days: int = 30, dry_run: bool = False, now: datetime | None = None,
                          store: Store | None = None, spaces: list[tuple[object, dict, dict]] | None = None,
                          image_processor=None) -> dict:
    """补采白名单内最近 `days` 天的 Slack 历史图片。

    `dry_run=True` 时只用只读连接统计待补采的频道数、事件数和估算图片数，不调网络、不写库、不落盘。
    """
    if dry_run:
        db = store.db if store is not None else open_readonly()
        try:
            candidates = find_candidates(db, days=days, now=now)
        finally:
            if store is None:
                db.close()
        convs = sorted({r["conv_id"] for r in candidates})
        return {
            "dry_run": True,
            "days": days,
            "conversations": len(convs),
            "events": len(candidates),
            "estimated_images": _estimate_images(candidates),
        }

    plugin_mod, images_mod = _load_slack_modules()
    own_store = store is None
    st = store or Store()
    candidates = find_candidates(st.db, days=days, now=now)
    by_conv: dict[str, list[dict]] = defaultdict(list)
    for r in candidates:
        by_conv[r["conv_id"]].append(r)

    summary = {
        "dry_run": False,
        "days": days,
        "conversations": len(by_conv),
        "events": len(candidates),
        "updated": 0,
        "skipped": 0,
        "not_found": 0,
        "images_downloaded": 0,
        "images_hit": 0,
        "images_ocr": 0,
        "images_failed": 0,
    }
    if not candidates:
        if own_store:
            st.close_thread()
        return summary

    own_proc = image_processor is None
    proc = None
    try:
        active_spaces = spaces if spaces is not None else _build_spaces(plugin_mod)
        proc = image_processor if image_processor is not None else images_mod.SlackImageProcessor(
            state_dir=paths.state_dir(),
            quick=False,
            max_new=max(1000, _estimate_images(candidates) + 50),
        )
        for conv_id, rows in by_conv.items():
            try:
                extra0 = json.loads(rows[0].get("extra") or "{}")
            except (TypeError, ValueError):
                extra0 = {}
            slack = _pick_slack(active_spaces, conv_id, extra0 if isinstance(extra0, dict) else {})
            if slack is None:
                summary["skipped"] += len(rows)
                continue
            msgs = _fetch_messages_for_conv(slack, conv_id, rows, plugin_mod.fetch_replies)
            for r in rows:
                _, _, msg_ts = r["id"].partition(":")
                m = msgs.get(msg_ts)
                if not m:
                    summary["not_found"] += 1
                    continue
                attachments, marks = proc.process_message(m, downloader=getattr(slack, "download", None))
                img_marks = [mk for mk in marks if mk.startswith("[图片")]
                if not attachments:
                    summary["skipped"] += 1
                    continue
                new_text = _replace_image_mark(r["text"], img_marks)
                if st.set_text_and_attachments("slack", r["id"], new_text, attachments):
                    summary["updated"] += 1
                else:
                    summary["skipped"] += 1
    finally:
        if proc is not None:
            if own_proc:
                proc.close()
            else:
                proc.save()
        if own_store:
            st.close_thread()

    summary["images_downloaded"] = proc.stats.get("downloaded", 0)
    summary["images_hit"] = proc.stats.get("hit", 0)
    summary["images_ocr"] = proc.stats.get("ocr", 0)
    summary["images_failed"] = proc.stats.get("failed", 0)
    return summary


def format_report(res: dict) -> str:
    if res.get("dry_run"):
        return (
            f"[dry-run] 最近 {res['days']} 天白名单内待补采 Slack 图片："
            f"{res['conversations']} 个会话，{res['events']} 条事件（估算 {res['estimated_images']} 张图）"
        )
    return (
        f"最近 {res['days']} 天 Slack 历史图片补采完成："
        f"候选 {res['conversations']} 个会话 {res['events']} 条，"
        f"更新 {res['updated']} 条，跳过 {res['skipped']} 条，未拉到原消息 {res['not_found']} 条；"
        f"图片 新下载 {res['images_downloaded']} / 缓存命中 {res['images_hit']} / "
        f"OCR {res['images_ocr']} / 失败 {res['images_failed']}"
    )
