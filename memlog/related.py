"""「与我相关」的唯一实现（所有聊天源共用，议题 7 / 统一白名单计划）。

一条消息满足任一条就算相关：

1. 会话是私聊（按来源判断：Slack 是 `dm` / `group-dm`，它的 `private` 是私有频道、不是私聊；
   QQ / qqdb / 微信的私聊是 `private`）；
2. 我发的（`actor.is_me`）；
3. 正文里 `@我的名字`（名字 = 该源历史上 `is_me=1` 的发送人名 + `config.toml [<source>] my_names`）；
4. 所在 thread 里有我发的消息（库里已有的，或同一批插件输出里的）。

插件自己的预筛选（例如 Slack 只拉我参与的 thread）可以保留，作为省请求的优化；最终取舍以这里为准。
"""
from __future__ import annotations

import tomllib

from memlog import paths

DM_KINDS = {"dm", "private"}                 # 没单独列出的来源
SOURCE_DM_KINDS = {"slack": {"dm", "group-dm"}}   # Slack 的 private = 私有频道（2026-10-22 迁移时误当成私聊）


def is_dm(source: str, kind: str | None) -> bool:
    return (kind or "") in SOURCE_DM_KINDS.get(source, DM_KINDS)
MAX_NAMES = 200


def config_names(source: str) -> set[str]:
    try:
        cfg = tomllib.loads((paths.home() / "config.toml").read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return set()
    return {str(x) for x in cfg.get(source, {}).get("my_names", []) if str(x).strip()}


def my_names(db, source: str) -> set[str]:
    """该源里「我」可能显示的名字：配置 + 历史里 is_me=1 的发送人名。"""
    names = config_names(source)
    for row in db.execute(
            "select distinct actor_name from events where source=? and is_me=1 "
            "and actor_name is not null and actor_name<>'' limit ?", (source, MAX_NAMES)):
        names.add(row[0])
    return names


def mentions_me(text: str, names: set[str]) -> bool:
    return any(f"@{name}" in (text or "") for name in names if name)


def thread_has_me(db, source: str, thread_id: str) -> bool:
    return db.execute(
        "select 1 from events where source=? and thread_id=? and is_me=1 limit 1",
        (source, thread_id)).fetchone() is not None


def is_related(db, event, *, batch_threads: set[str] | None = None,
               names: set[str] | None = None) -> bool:
    conv = event.conversation or {}
    if is_dm(event.source, conv.get("kind")):
        return True
    if event.actor.get("is_me"):
        return True
    if names is None:
        names = my_names(db, event.source)
    if mentions_me(event.text, names):
        return True
    thread_id = event.thread_id
    if thread_id:
        if batch_threads and thread_id in batch_threads:
            return True
        if thread_has_me(db, event.source, thread_id):
            return True
    return False
