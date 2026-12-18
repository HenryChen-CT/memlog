"""一次性清理 claude-session 旧事件里的注入文本（系统提示、Orca 注入、技能展开等）。

直接复用 ``plugins/claude-session/plugin.py`` 里的 ``SKIP_PREFIXES`` 和 ``clean_user_text``，
不另写第二套规则。只处理 ``source='claude-session'``，不动 Slack / QQ / Jira / murmur 等其他来源。

- 纯注入的整行 → 删除（含派生表；FTS5 和 embeddings / embed_todo 由触发器自动同步，bigram 显式同步）
- 夹着注入段的行 → 只去掉注入段、保留正文（同时修正被 Orca 注入掩盖的 actor）
- 仅需修正归属（actor）的旧行（例如裸 ``──── From:`` 来信、``You are working inside Orca``）→ 只改 actor
- 真跑之前先用 SQLite backup API 自动备份到 ``state/backup-<时间>-before-clean-injected.db``
- 幂等：跑第二遍返回 0 条变更
"""
from __future__ import annotations

import importlib.util
import json
import sqlite3
from datetime import datetime
from functools import lru_cache
from pathlib import Path

from memlog import bigram, paths
from memlog.redact import redact
from memlog.refs import extract_refs
from memlog.store import Store, now


@lru_cache(maxsize=1)
def _load_claude_session_plugin():
    """加载 plugins/claude-session/plugin.py（目录名含连字符，不能直接 import）。"""
    plugin_path = paths.REPO / "plugins" / "claude-session" / "plugin.py"
    spec = importlib.util.spec_from_file_location("memlog_claude_session_plugin", plugin_path)
    if spec is None or spec.loader is None:
        raise RuntimeError(f"无法加载插件：{plugin_path}")
    mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)
    return mod


def backup_db(store: Store) -> Path:
    """用 SQLite backup API 做一致性备份（WAL 模式下直接 copy 可能拿到半截 WAL）。"""
    dest = paths.state_dir() / f"backup-{datetime.now().strftime('%Y%m%d-%H%M%S')}-before-clean-injected.db"
    dest.parent.mkdir(parents=True, exist_ok=True)
    src = sqlite3.connect(store.path)
    dst = sqlite3.connect(dest)
    try:
        with dst:
            src.backup(dst)
    finally:
        src.close()
        dst.close()
    return dest


def classify_row(row) -> tuple[str, str | None, dict | None]:
    """用 claude-session 插件的同一套规则判定一条旧行。

    返回 ``(action, new_text, new_actor)``：
    - ``("delete", None, None)``：纯注入 / 系统提示整行，应删除
    - ``("trim", new_text, new_actor)``：正文里夹着注入段，应裁剪正文（并按需更新 actor）
    - ``("reattribute", None, new_actor)``：正文不变，但旧规则把 Orca 来信 / worker 说明记成了 ``me``
    - ``("keep", None, None)``：无需改动
    """
    cs = _load_claude_session_plugin()
    raw = row["text"] or ""
    stripped = raw.strip()
    if cs.is_skipped(stripped):
        return "delete", None, None
    if row["actor_id"] == "agent":
        return "keep", None, None

    new_text, new_actor = cs.clean_user_text(stripped)
    if not new_text or new_actor is None:
        return "delete", None, None

    new_text = redact(new_text[:cs.MAX_CHARS])
    # 之前采集时已经按 [Orca: Slack ...] 剥离掉注入头并标成外部发送人（actor_id='orca'）的行，
    # 再跑 clean_user_text 时看不到原始头会默认返回 me/我——保留它已有的非本人归属，保证幂等。
    keep_existing_actor = (
        new_text == stripped
        and new_actor.get("id") == "me"
        and row["actor_id"] not in (None, "", "me")
    )
    if keep_existing_actor:
        effective_actor = {
            "id": row["actor_id"],
            "name": row["actor_name"],
            "is_me": bool(row["is_me"]),
        }
    else:
        effective_actor = new_actor

    actor_changed = (
        effective_actor.get("id") != row["actor_id"]
        or effective_actor.get("name") != row["actor_name"]
        or int(bool(effective_actor.get("is_me"))) != int(row["is_me"])
    )

    # 只差首尾空白（例如 8000 字截断落在了尾部空格）不算注入段，不无谓触发向量重算
    if new_text != stripped:
        return "trim", new_text, effective_actor
    if actor_changed:
        return "reattribute", None, effective_actor
    return "keep", None, None


def _plan(db) -> dict:
    """只读扫描 source='claude-session' 的事件，返回待处理计划。"""
    rows = db.execute(
        "select rowid, id, conv_name, actor_id, actor_name, is_me, text "
        "from events where source='claude-session'"
    ).fetchall()
    to_delete: list[dict] = []
    to_trim: list[dict] = []
    to_reattribute: list[dict] = []
    for r in rows:
        action, new_text, new_actor = classify_row(r)
        if action == "delete":
            to_delete.append({"rowid": r["rowid"], "id": r["id"], "text": r["text"]})
        elif action == "trim":
            to_trim.append({
                "rowid": r["rowid"], "id": r["id"], "conv_name": r["conv_name"],
                "old_text": r["text"], "new_text": new_text, "actor": new_actor,
            })
        elif action == "reattribute":
            to_reattribute.append({
                "rowid": r["rowid"], "id": r["id"], "conv_name": r["conv_name"],
                "text": r["text"], "actor": new_actor,
            })
    return {
        "scanned": len(rows),
        "delete": to_delete,
        "trim": to_trim,
        "reattribute": to_reattribute,
    }


def clean_injected(store: Store | None = None, *, dry_run: bool = False,
                   with_backup: bool = True) -> dict:
    """扫描并（非 dry_run 时）清理 claude-session 中的旧注入文本。"""
    own_store = store is None
    store = store or Store()
    try:
        plan = _plan(store.db)
        delete_items = plan["delete"]
        trim_items = plan["trim"]
        reattr_items = plan["reattribute"]
        total = len(delete_items) + len(trim_items) + len(reattr_items)
        result = {
            "dry_run": dry_run,
            "scanned": plan["scanned"],
            "deleted": len(delete_items),
            "trimmed": len(trim_items),
            "reattributed": len(reattr_items),
            "total": total,
            "backup": None,
            "samples": {
                "delete": [x["text"][:80] for x in delete_items[:3]],
                "trim": [{"before": x["old_text"][:80], "after": x["new_text"][:80]} for x in trim_items[:3]],
                "reattribute": [x["text"][:80] for x in reattr_items[:3]],
            },
        }
        if dry_run or total == 0:
            return result

        if with_backup:
            result["backup"] = str(backup_db(store))

        # 1. 删除纯注入整行（连同派生表；events_ad / embeddings_ad / embed_todo_ad 触发器自动同步）
        if delete_items:
            store.delete_events("claude-session", [x["id"] for x in delete_items])

        # 2. 裁剪夹带注入段的行 + 修正 actor；同时同步 refs / bigram 索引
        #    update events set text=... 会触发 events_au（更新 FTS5）、embeddings_au（删旧向量）、
        #    embed_todo_au（排进后台补算队列）
        ts_now = now()
        if trim_items or reattr_items:
            with store.lock:
                for x in trim_items:
                    actor = x["actor"]
                    refs = json.dumps(extract_refs(x["new_text"], x["conv_name"]))
                    store.db.execute(
                        "update events set text=?, actor_id=?, actor_name=?, is_me=?, refs=?, "
                        "content_hash='', version=version+1, updated_at=? where rowid=?",
                        (x["new_text"], actor["id"], actor["name"], int(bool(actor.get("is_me"))),
                         refs, ts_now, x["rowid"]),
                    )
                    bigram.index_row(store.db, x["rowid"], "", x["new_text"], x["conv_name"], actor["name"])
                for x in reattr_items:
                    actor = x["actor"]
                    store.db.execute(
                        "update events set actor_id=?, actor_name=?, is_me=?, "
                        "content_hash='', version=version+1, updated_at=? where rowid=?",
                        (actor["id"], actor["name"], int(bool(actor.get("is_me"))), ts_now, x["rowid"]),
                    )
                    bigram.index_row(store.db, x["rowid"], "", x["text"], x["conv_name"], actor["name"])
                store.db.commit()

        # 3. 清理已删除行在 events_bigram / events_bigram_src 里的残留（不依赖后台整理周期）
        if delete_items:
            with store.lock:
                for x in delete_items:
                    store.db.execute("delete from events_bigram where rowid = ?", (x["rowid"],))
                    store.db.execute("delete from events_bigram_src where rowid = ?", (x["rowid"],))
                store.db.commit()

        return result
    finally:
        if own_store:
            store.close_thread()


def format_report(res: dict) -> str:
    prefix = "[dry-run] " if res["dry_run"] else ""
    lines = [
        f"{prefix}扫描 claude-session：{res['scanned']} 条",
        f"{prefix}{'将删除' if res['dry_run'] else '已删除'}纯注入整行：{res['deleted']} 条",
        f"{prefix}{'将裁剪' if res['dry_run'] else '已裁剪'}夹带注入段的行：{res['trimmed']} 条",
        f"{prefix}{'将修正' if res['dry_run'] else '已修正'}仅归属（actor）的行：{res['reattributed']} 条",
        f"{prefix}合计受影响：{res['total']} 条",
    ]
    if res.get("backup"):
        lines.append(f"备份：{res['backup']}")
    return "\n".join(lines)
