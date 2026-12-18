"""把「以前默认全采」的来源迁移成统一白名单的已勾选状态。

背景（统一白名单计划 Task 4）：Task 2 上线后所有来源默认不采，而 Slack / Jira /
agent session 以前是隐式全采。迁移按库里已有事件给每个采集单元登记 `allowed`，
避免重启核心后这些源停采。

- Slack：重点频道 `team-chat`、`team-backend` → `all`；其余频道 → `related`；私聊 → `all`
- Jira：每个项目前缀 → `all`
- agent session：每个工作目录 → `all`
- QQ / 微信 / qqdb 等自己带白名单的来源不动，已有勾选原样保留

一次性且幂等；执行前自动备份 `memlog.db` 到 `state/backup-<时间>-before-whitelist.db`。
"""
from __future__ import annotations

import sqlite3
from datetime import datetime
from pathlib import Path

from memlog import paths
from memlog.filters import SESSION_SOURCES
from memlog.related import is_dm
from memlog.store import Store
from memlog.whitelist import Whitelist

# 以前不走白名单（默认 allowed）的来源
MIGRATE_SOURCES = ("slack", "jira", "claude-session")
FOCUS_SLACK = ("team-chat", "team-backend")


def backup_db(store: Store) -> Path:
    """用 SQLite backup API 做一致性备份（WAL 模式下直接 copy 可能拿到半截 WAL）。"""
    dest = paths.state_dir() / f"backup-{datetime.now().strftime('%Y%m%d-%H%M%S')}-before-whitelist.db"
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


def unit_descriptor(source: str, unit_id: str, conv_name: str | None, conv_kind: str | None) -> dict:
    """事件来源 + 单元 id → 采集单元描述（写进 conversations 表的那一行）。"""
    if source == "jira":
        return {"id": unit_id, "name": unit_id, "kind": "project"}
    if source in SESSION_SOURCES:
        parts = [p for p in Path(unit_id).parts if p != "/"]
        name = " · ".join(parts[-2:]) if parts else unit_id
        return {"id": unit_id, "name": name, "kind": "directory"}
    return {"id": unit_id, "name": conv_name or unit_id, "kind": conv_kind or "group"}


def scope_for(source: str, unit_id: str, conv_kind: str | None,
              conv_name: str | None = None) -> str:
    if source == "slack":
        if is_dm(source, conv_kind):                    # 私聊（dm / group-dm）全部采；private 是私有频道
            return "all"
        # 重点频道按显示名认（Slack 的 unit id 是频道 ID，不是名字）
        return "all" if (conv_name or "") in FOCUS_SLACK else "related"
    return "all"


# 这些来源在旧模型里 conversations 行是「会话」（ticket / session），不是「采集单元」；
# 迁移时先清掉旧行，再按 events.unit_id 重建（Jira=项目、session=工作目录）
UNIT_ONLY_SOURCES = ("jira", *SESSION_SOURCES)


def migrate(store: Store, sources=MIGRATE_SOURCES) -> dict[str, int]:
    """返回 {source: 放行的单元数}。幂等：重复运行结果一致。"""
    summary: dict[str, int] = {}
    for source in sources:
        if source in UNIT_ONLY_SOURCES:
            store.db.execute("delete from conversations where source=?", (source,))
            store.db.commit()
        event_units = {r["unit_id"] for r in store.db.execute(
            "select distinct unit_id from events where source=? and unit_id is not null and unit_id<>''",
            (source,))}
        # Slack 的单元=会话：会话表里已有的行也要一起迁移（旧代码可能已经登记过）
        conv_ids = set()
        if source not in UNIT_ONLY_SOURCES:
            conv_ids = {r["conv_id"] for r in store.db.execute(
                "select conv_id from conversations where source=?", (source,))}
        allowed = 0
        for unit_id in sorted(event_units | conv_ids):
            latest = store.db.execute(
                "select conv_id, conv_name, conv_kind from events where source=? and unit_id=? "
                "order by ts desc limit 1", (source, unit_id)).fetchone()
            conv_row = store.db.execute(
                "select name, kind from conversations where source=? and conv_id=?",
                (source, unit_id)).fetchone()
            name = (conv_row["name"] if conv_row else None) or (latest["conv_name"] if latest else None)
            kind = (conv_row["kind"] if conv_row else None) or (latest["conv_kind"] if latest else None)
            unit = unit_descriptor(source, unit_id, name, kind)
            store.touch_conversation(source, unit, "pending")
            store.set_conversation(source, unit_id, status="allowed",
                                   scope=scope_for(source, unit_id, kind, name))
            allowed += 1
        summary[source] = allowed
    # 立刻下发 allow / scope / 菜单清单，别等下一轮 sync（sync 会读旧文件，反而可能误标 denied）
    Whitelist(store)._write()
    return summary


def run(store: Store | None = None, *, with_backup: bool = True) -> tuple[dict[str, int], Path | None]:
    """CLI / Task 8 用入口：先备份再迁移。"""
    store = store or Store()
    backup = backup_db(store) if with_backup else None
    return migrate(store), backup
