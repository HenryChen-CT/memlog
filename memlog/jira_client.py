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
        with open(os.path.expanduser("~/.claude.json")) as f:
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

    def _normalize(self, issue, description=False) -> dict:
        key = issue["key"]
        fields = issue.get("fields") or {}
        status = (fields.get("status") or {}).get("name")
        assignee = (fields.get("assignee") or {}).get("displayName")
        reporter = (fields.get("reporter") or {}).get("displayName")
        text = f"{key} · 状态 {status or '未知'}"
        if assignee:
            text += f" · assignee {assignee}"
        return {
            "layer": "jira", "uid": f"jira:{key}", "id": key, "key": key,
            "title": fields.get("summary") or key,
            "status": status, "assignee": assignee, "reporter": reporter,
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
        data = self.get(f"/rest/api/3/issue/{urllib.parse.quote(key)}",
                        fields="summary,status,assignee,reporter,updated,description")
        return self._normalize(data, description=True)
