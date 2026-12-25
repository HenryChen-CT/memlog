"""Jira REST v3 客户端；插件、搜索和 MCP 共用。"""
import base64
import json
import os
import urllib.parse
import urllib.request
from datetime import datetime


class JiraError(RuntimeError):
    pass


def base_url(site: str) -> str:
    site = site.rstrip("/")
    if site.startswith("http"):
        return site
    return f"https://{site}" if "." in site else f"https://{site}.atlassian.net"


def creds() -> tuple[str, str, str]:
    if os.environ.get("MEMLOG_JIRA_TOKEN"):
        return (base_url(os.environ["MEMLOG_JIRA_SITE"]), os.environ["MEMLOG_JIRA_EMAIL"],
                os.environ["MEMLOG_JIRA_TOKEN"])
    from memlog import config                       # launchd 起的核心进程没有 shell 里的环境变量
    own = config.load().get("jira", {})
    if own.get("token"):
        return base_url(own["site"]), own["email"], own["token"]
    try:
        with open(os.path.expanduser("~/.claude.json"), encoding="utf-8-sig") as f:
            env = json.load(f)["mcpServers"]["jira"]["env"]
        return (base_url(env["ATLASSIAN_SITE_NAME"]), env["ATLASSIAN_USER_EMAIL"],
                env["ATLASSIAN_API_TOKEN"])
    except (OSError, KeyError, json.JSONDecodeError) as e:
        raise JiraError(f"Jira 凭据不可用：{type(e).__name__}") from e


def parse_ts(s: str) -> datetime:
    return datetime.strptime(s, "%Y-%m-%dT%H:%M:%S.%f%z")


def adf_to_text(node) -> str:
    if not isinstance(node, dict):
        return ""
    t = node.get("type")
    if t == "text":
        return node.get("text", "")
    if t == "mention":
        return node.get("attrs", {}).get("text", "")
    if t == "hardBreak":
        return "\n"
    inner = "".join(adf_to_text(c) for c in node.get("content", []))
    return inner + ("\n" if t in ("paragraph", "heading", "listItem") else "")


DEFAULT_SPRINT_FIELD = "customfield_10021"


def sprint_field() -> str:
    """Jira Sprint 自定义字段名：环境变量 > config.toml [jira] sprint_field > 默认 customfield_10021。"""
    if os.environ.get("MEMLOG_JIRA_SPRINT_FIELD"):
        return os.environ["MEMLOG_JIRA_SPRINT_FIELD"]
    try:
        from memlog import config
        val = config.load().get("jira", {}).get("sprint_field")
        if val:
            return str(val)
    except Exception:
        pass
    return DEFAULT_SPRINT_FIELD


def sprint_end_of(sprints) -> str | None:
    """从 Jira Sprint 列表里取 active sprint 的 endDate；没有 active 取最近一个 future 的 endDate；都没有返回 None。"""
    if not isinstance(sprints, list):
        return None
    active = [s.get("endDate") for s in sprints
              if isinstance(s, dict) and str(s.get("state") or "").lower() == "active" and s.get("endDate")]
    if active:
        return min(active)
    future = [s.get("endDate") for s in sprints
              if isinstance(s, dict) and str(s.get("state") or "").lower() == "future" and s.get("endDate")]
    if future:
        return min(future)
    return None


def links_of(raw_links) -> list[dict]:
    """把 Jira fields.issuelinks 转成 [{"key", "type", "direction"}]。"""
    if not isinstance(raw_links, list):
        return []
    out = []
    for item in raw_links:
        if not isinstance(item, dict):
            continue
        tname = (item.get("type") or {}).get("name") or ""
        for direction, field in (("inward", "inwardIssue"), ("outward", "outwardIssue")):
            target = (item.get(field) or {}).get("key")
            if target:
                out.append({"key": target, "type": tname, "direction": direction})
    return out


class JiraClient:
    def __init__(self, base=None, email=None, token=None, timeout=5.0):
        if base is None:
            base, email, token = creds()
        self.base = base_url(base)
        self.email, self.token, self.timeout = email, token, timeout
        self.auth = "Basic " + base64.b64encode(f"{email}:{token}".encode()).decode()

    def get(self, path, **params):
        url = f"{self.base}{path}"
        if params:
            url += "?" + urllib.parse.urlencode(params)
        req = urllib.request.Request(url, headers={"Authorization": self.auth,
                                                   "Accept": "application/json"})
        try:
            with urllib.request.urlopen(req, timeout=self.timeout) as r:
                return json.load(r)
        except Exception as e:
            raise JiraError(f"Jira 请求失败：{type(e).__name__}") from e

    def _normalize(self, issue, description=False, sprint_key: str | None = None) -> dict:
        key = issue["key"]
        fields = issue.get("fields") or {}
        status = (fields.get("status") or {}).get("name")
        assignee_obj = fields.get("assignee") or {}
        assignee = assignee_obj.get("displayName")
        reporter = (fields.get("reporter") or {}).get("displayName")
        text = f"{key} · 状态 {status or '未知'}"
        if assignee:
            text += f" · assignee {assignee}"
        skey = sprint_key or sprint_field()
        parent = (fields.get("parent") or {}).get("key")
        return {
            "layer": "jira", "uid": f"jira:{key}", "id": key, "key": key,
            "title": fields.get("summary") or key,
            "status": status, "assignee": assignee, "assignee_id": assignee_obj.get("accountId"),
            "assignee_email": assignee_obj.get("emailAddress"),
            "reporter": reporter, "due": fields.get("duedate"),
            "sprint_end": sprint_end_of(fields.get(skey)),
            "parent": parent,
            "links": links_of(fields.get("issuelinks")),
            "updated": fields.get("updated"), "text": text,
            "description": adf_to_text(fields.get("description")).strip() if description else "",
            "url": f"{self.base}/browse/{key}",
        }

    def search_text(self, text: str, limit: int = 5) -> list[dict]:
        q = text.replace("\\", "\\\\").replace('"', '\\"')
        data = self.get("/rest/api/3/search/jql",
                        jql=f'text ~ "{q}" ORDER BY updated DESC',
                        fields="summary,status,assignee,reporter,updated",
                        maxResults=limit)
        return [self._normalize(i) for i in data.get("issues", [])]

    def issue(self, key: str) -> dict:
        skey = sprint_field()
        data = self.get(f"/rest/api/3/issue/{urllib.parse.quote(key)}",
                        fields=f"summary,status,assignee,reporter,updated,duedate,{skey},parent,issuelinks,description")
        return self._normalize(data, description=True, sprint_key=skey)
