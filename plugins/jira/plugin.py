"""Jira 插件：ticket 的状态变化和评论。

采什么由核心下发的范围文件（MEMLOG_SCOPE_FILE）决定，单元有两种（2026-10-22 用户定）：
- 项目（如 PRJ）：勾了的项目里，和我相关的 ticket（经办 / 报告 / 关注 / 评论过）
- `@assigned`「指派给我过的 ticket」：任何项目里曾经指派给我的 ticket
同一张 ticket 两边都命中时归到项目单元，只输出一次。
"""
import json
import os
import sys
import urllib.error
from datetime import datetime, timedelta, timezone
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[2]))
from memlog.jira_client import JiraClient, adf_to_text, base_url, parse_ts  # noqa: E402

RELATED = ("(assignee = currentUser() OR reporter = currentUser() OR watcher = currentUser() "
           "OR comment ~ currentUser())")
RECENT = 'updated >= "-{minutes}m" ORDER BY updated ASC'
ASSIGNED_UNIT = {"id": "@assigned", "name": "指派给我过的 ticket", "kind": "filter"}
BACKFILL_DAYS = float(os.environ.get("MEMLOG_BACKFILL_DAYS") or 0)


def since_for(started, cursor, backfill_days=None):
    days = BACKFILL_DAYS if backfill_days is None else backfill_days
    if days > 0:
        return started - timedelta(days=days)
    last = (cursor or {}).get("last_run")
    return datetime.fromisoformat(last) - timedelta(hours=1) if last else started - timedelta(days=1)


def emit(obj):
    print(json.dumps(obj, ensure_ascii=False), flush=True)


def unit_of(key: str) -> dict:
    """采集单元 = 项目前缀（PRJ-105 → PRJ）。"""
    prefix = key.split("-", 1)[0]
    return {"id": prefix, "name": prefix, "kind": "project"}


def read_scopes() -> dict | None:
    """核心下发的 {单元 id: all|related}；没有范围文件（老核心）时返回 None。"""
    path = os.environ.get("MEMLOG_SCOPE_FILE")
    if not path or not os.path.exists(path):
        return None
    try:
        return json.loads(Path(path).read_text(encoding="utf-8"))
    except (OSError, json.JSONDecodeError):
        return None


def queries(scopes: dict | None, minutes: int) -> list[tuple[str, str]]:
    """[(名字, JQL)]：勾了的项目查和我相关的；勾了 @assigned 再查指派给我过的。"""
    recent = RECENT.format(minutes=minutes)
    if scopes is None:
        return [("legacy", f"{RELATED} AND {recent}")]
    out = []
    projects = sorted(k for k in scopes if k != ASSIGNED_UNIT["id"])
    if projects:
        keys = ", ".join(f'"{k}"' for k in projects)
        out.append(("projects", f"project in ({keys}) AND {RELATED} AND {recent}"))
    if ASSIGNED_UNIT["id"] in scopes:
        out.append(("assigned", f"assignee WAS currentUser() AND {recent}"))
    return out


def unit_for(key: str, assigned: bool, scopes: dict | None) -> dict:
    unit = unit_of(key)
    if assigned and scopes is not None and unit["id"] not in scopes:
        return ASSIGNED_UNIT
    return unit


def events_from_issue(issue, comments, since, me_id, unit=None):
    key, summary = issue["key"], issue["fields"]["summary"]
    conv = {"id": key, "name": f"{key} {summary}", "kind": "ticket", "unit": unit or unit_of(key)}

    def actor(a):
        return {"id": a.get("accountId"), "name": a.get("displayName"), "is_me": a.get("accountId") == me_id}

    out = []
    for h in (issue.get("changelog") or {}).get("histories", []):
        created = parse_ts(h["created"])
        if created < since:
            continue
        for item in h["items"]:
            field = item.get("field")
            if field == "status":
                out.append({"id": f"{key}:status:{h['id']}", "conversation": conv, "ts": created.isoformat(),
                            "actor": actor(h.get("author", {})), "thread_id": key,
                            "text": f"{key} 状态：{item.get('fromString')} → {item.get('toString')}"})
            elif field == "assignee":
                old = item.get("fromString") or "无"
                new = item.get("toString") or "无"
                out.append({"id": f"{key}:assignee:{h['id']}", "conversation": conv, "ts": created.isoformat(),
                            "actor": actor(h.get("author", {})), "thread_id": key,
                            "text": f"{key} 经办人：{old} → {new}"})
    for c in comments:
        updated = parse_ts(c["updated"])
        if updated < since:
            continue
        out.append({"id": f"{key}:comment:{c['id']}", "conversation": conv, "ts": updated.isoformat(),
                    "actor": actor(c.get("author", {})), "thread_id": key, "text": adf_to_text(c["body"]).strip()})
    return out


def identities_from_issue(issue, comments):
    """作者里带邮箱的账号，供核心按邮箱合并 Slack / Jira 的同一个人（邮箱被隐私设置隐藏时跳过）。"""
    authors = [h.get("author") or {} for h in (issue.get("changelog") or {}).get("histories", [])]
    authors += [c.get("author") or {} for c in comments]
    out, seen = [], set()
    for a in authors:
        if a.get("accountId") and a.get("displayName") and a.get("emailAddress") and a["accountId"] not in seen:
            seen.add(a["accountId"])
            out.append({"type": "identity", "actor_id": a["accountId"], "name": a["displayName"],
                        "email": a["emailAddress"]})
    return out


NETWORK_ERRORS = (urllib.error.URLError, TimeoutError, ConnectionError)


def main():
    for _stream in (sys.stdout, sys.stderr):
        if hasattr(_stream, "reconfigure"):
            try:
                _stream.reconfigure(encoding="utf-8", errors="replace")
            except (OSError, ValueError):
                pass
    try:
        run()
    except NETWORK_ERRORS as e:
        # 断网 / 超时：报一条错误，不输出游标，下一轮从原位置重试
        emit({"type": "error", "message": f"网络不可用：{e}"})
        sys.exit(1)


def run():
    cursor = json.loads(os.environ.get("MEMLOG_CURSOR") or "null") or {}
    started = datetime.now(timezone.utc)
    since = since_for(started, cursor)
    jira = JiraClient(timeout=60)
    me = jira.get("/rest/api/3/myself")["accountId"]

    # 每轮输出全部项目：① 核心的白名单列表里要有全部单元 ② ticket 号识别用
    project_keys = sorted(p["key"] for p in jira.get("/rest/api/3/project"))
    emit({"type": "meta", "key": "projects", "value": project_keys})
    for key in project_keys:
        emit({"type": "conversation", "conversation": unit_of(key)})
    emit({"type": "conversation", "conversation": ASSIGNED_UNIT})

    scopes = read_scopes()
    minutes = int((started - since).total_seconds() // 60) + 1
    reported, done = set(), set()
    for name, jql in queries(scopes, minutes):
        token = None
        while True:
            params = {"jql": jql, "fields": "summary,status", "expand": "changelog", "maxResults": 50}
            if token:
                params["nextPageToken"] = token
            page = jira.get("/rest/api/3/search/jql", **params)
            for issue in page.get("issues", []):
                if issue["key"] in done:               # 两个查询都命中：前一个（项目）已输出
                    continue
                done.add(issue["key"])
                unit = unit_for(issue["key"], assigned=name == "assigned", scopes=scopes)
                comments = jira.get(f"/rest/api/3/issue/{issue['key']}/comment", orderBy="-created",
                                    maxResults=50).get("comments", [])
                for e in events_from_issue(issue, comments, since, me, unit):
                    emit({"type": "event", "event": e})
                for ident in identities_from_issue(issue, comments):
                    if ident["actor_id"] not in reported:
                        reported.add(ident["actor_id"])
                        emit(ident)
            token = page.get("nextPageToken")
            if not token:
                break

    emit({"type": "cursor", "value": {"last_run": started.isoformat(), "projects": project_keys}})


if __name__ == "__main__":
    main()
