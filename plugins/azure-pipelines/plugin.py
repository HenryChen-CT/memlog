"""Azure DevOps 发布 pipeline 插件：哪个服务、什么时候、带着哪些提交跑了 QA / UAT 的 pipeline，结果如何。

- 采集单元 = 环境（QA、UAT），按分支判断：默认 develop → QA，master → UAT。PR 校验等其他分支的运行不采。
- 会话 = 环境 + pipeline；一次运行一条事件，id 固定，运行中先写一条，结束后原地更新成结果。
- 提交说明一起存，里面的 ticket 号会被核心识别，查 ticket 时能看到它随哪次运行发出去。
- 只读：令牌只需要 Build → Read。

配置（<MEMLOG_HOME>/config.toml）：

    [azure-pipelines]
    organization = "acme"
    project = "Shop"
    folder = "\\\\backend"          # 可选，只看这个 pipeline 目录（含子目录）
    token = "..."                   # 或环境变量 MEMLOG_AZURE_DEVOPS_TOKEN
    backfill_days = 14              # 可选，第一次放行某个环境时往回补多少天
    me = "me@example.com"           # 可选，标记哪些运行是我触发的

    [azure-pipelines.environments]  # 可选，环境 = [分支]；支持通配符，标签写全 refs/tags/...
    QA = ["develop"]
    UAT = ["master", "refs/tags/uat-*"]
"""
from __future__ import annotations

import base64
import fnmatch
import json
import os
import sys
import time
import tomllib
import urllib.error
import urllib.parse
import urllib.request
from concurrent.futures import ThreadPoolExecutor
from datetime import datetime, timedelta, timezone
from pathlib import Path

SOURCE = "azure-pipelines"
PARTIAL_EXIT = 75
TIME_MARGIN = 15.0
HTTP_TIMEOUT = 30
MAX_RETRY_AFTER = 30
PAGE = 100
DEFINITIONS_PER_QUERY = 100
MAX_COMMITS = 10
WORKERS = 6                             # 每次运行要多查两个接口，一条条查太慢；再多容易撞限流
OVERLAP = timedelta(minutes=2)          # 结束时间落库有延迟，往回多看一点；重复的会被核心去重
DEFAULT_ENVIRONMENTS = {"QA": ["develop"], "UAT": ["master"]}

RESULTS = {"succeeded": "成功", "partiallySucceeded": "部分成功", "failed": "失败", "canceled": "已取消"}
STAGE_RESULTS = {**RESULTS, "succeededWithIssues": "成功（有警告）", "abandoned": "已放弃"}


class PluginError(RuntimeError):
    def __init__(self, message: str, alert: bool = False):
        super().__init__(message)
        self.alert = alert              # 需要用户处理（令牌失效、没有权限）才弹通知


def emit(obj: dict) -> None:
    print(json.dumps(obj, ensure_ascii=False), flush=True)


def _json_env(name: str, default):
    try:
        value = json.loads(os.environ.get(name) or "null")
    except ValueError:
        return default
    return value if isinstance(value, type(default)) else default


def load_config() -> dict:
    path = Path(os.environ["MEMLOG_STATE_DIR"]).parent / "config.toml"
    try:
        cfg = tomllib.loads(path.read_text(encoding="utf-8-sig")).get(SOURCE) or {}
    except FileNotFoundError:
        cfg = {}
    except tomllib.TOMLDecodeError as e:
        raise PluginError(f"config.toml 格式有误：{e}") from e
    cfg = {**cfg, "token": os.environ.get("MEMLOG_AZURE_DEVOPS_TOKEN") or cfg.get("token") or ""}
    cfg["environments"] = {str(env): [branches] if isinstance(branches, str) else list(branches)
                           for env, branches in (cfg.get("environments") or DEFAULT_ENVIRONMENTS).items()}
    missing = [k for k in ("organization", "project", "token") if not cfg.get(k)]
    if missing:
        raise PluginError(f"config.toml 的 [{SOURCE}] 缺少：{'、'.join(missing)}")
    return cfg


def allowed_units() -> set[str]:
    path = os.environ.get("MEMLOG_ALLOW_FILE")
    try:
        data = json.loads(Path(path).read_text(encoding="utf-8")) if path else []
    except (OSError, ValueError):
        return set()
    return {str(x) for x in data} if isinstance(data, list) else set()


def parse_time(value: str) -> datetime:
    """Azure 的时间有 7 位小数，统一成带时区的 datetime。"""
    dt = datetime.fromisoformat(value)
    return dt if dt.tzinfo else dt.replace(tzinfo=timezone.utc)


class AzureDevOps:
    def __init__(self, organization: str, project: str, token: str, opener=urllib.request.urlopen, sleep=time.sleep):
        self.web = f"https://dev.azure.com/{urllib.parse.quote(organization)}/{urllib.parse.quote(project)}"
        self.auth = "Basic " + base64.b64encode(f":{token}".encode()).decode()
        self._open, self._sleep = opener, sleep

    def get(self, path: str, **params) -> tuple[dict, str | None]:
        """返回 (JSON, 下一页标记)。"""
        query = urllib.parse.urlencode({"api-version": "7.1", **{k.replace("_top", "$top"): v for k, v in params.items()}})
        req = urllib.request.Request(f"{self.web}/_apis/build/{path}?{query}",
                                     headers={"Authorization": self.auth, "Accept": "application/json"})
        for attempt in (0, 1):
            try:
                with self._open(req, timeout=HTTP_TIMEOUT) as r:
                    body = r.read()
                    # 令牌无效时 Azure 常常不回 401，而是 203 或 200 加一个 HTML 登录页
                    if r.status == 203 or "json" not in (r.headers.get("Content-Type") or ""):
                        raise PluginError("Azure DevOps 令牌无效或已过期，请重新创建（权限 Build → Read）", alert=True)
                    return json.loads(body), r.headers.get("x-ms-continuationtoken")
            except urllib.error.HTTPError as e:
                if e.code == 429 and attempt == 0:
                    raw = e.headers.get("Retry-After") or ""
                    self._sleep(min(float(raw) if raw.isdigit() else 5.0, MAX_RETRY_AFTER))
                    continue
                if e.code in (401, 403):
                    raise PluginError(f"Azure DevOps 拒绝访问（HTTP {e.code}）：令牌失效，或没有 Build → Read 权限",
                                      alert=True) from e
                raise
        raise AssertionError("unreachable")

    def definitions(self, folder: str = "") -> dict[int, str]:
        """{pipeline id: 名字}。接口的 path 参数不含子目录，所以取全部再按目录筛。"""
        want = "\\" + folder.replace("/", "\\").strip("\\").lower() if folder.strip("\\/ ") else ""
        out, token = {}, None
        while True:
            page, token = self.get("definitions", _top=1000, queryOrder="definitionNameAscending",
                                   **({"continuationToken": token} if token else {}))
            for d in page.get("value", []):
                path = str(d.get("path") or "\\").lower()
                if not want or path == want or path.startswith(want + "\\"):
                    out[int(d["id"])] = d["name"]
            if not token:
                return out

    def builds(self, definitions: list[int], branches: list[str], **params):
        """逐条产出符合条件的运行，自动翻页。接口的 branchName 不支持通配符，所以取回来再按分支筛。"""
        token = None
        while True:
            page, token = self.get("builds", definitions=",".join(map(str, definitions)),
                                   _top=PAGE, **params, **({"continuationToken": token} if token else {}))
            yield from (b for b in page.get("value", []) if on_branch(b, branches))
            if not token:
                return

    def optional(self, path: str, key: str, **params) -> list[dict]:
        """阶段和提交是补充信息，运行记录被清理时会 404，缺了不影响主体。"""
        try:
            return self.get(path, **params)[0].get(key) or []
        except urllib.error.HTTPError as e:
            if e.code == 404:
                return []
            raise


def on_branch(build: dict, patterns: list[str]) -> bool:
    ref = str(build.get("sourceBranch") or "")
    return any(fnmatch.fnmatchcase(ref, p if p.startswith("refs/") else f"refs/heads/{p}") for p in patterns)


def unit_of(env: str) -> dict:
    return {"id": env, "name": env, "kind": "environment"}


def stage_lines(records: list[dict]) -> list[str]:
    # 同一条 pipeline 往往列出所有环境的部署阶段，没跑的（skipped）只会让人误会
    stages = sorted((r for r in records if r.get("type") == "Stage" and r.get("result") != "skipped"), key=lambda r: r.get("order") or 0)
    out = []
    for s in stages:
        state = STAGE_RESULTS.get(s.get("result") or "", s.get("result")) if s.get("state") == "completed" else \
            "进行中" if s.get("state") == "inProgress" else "等待中"
        out.append(f"{s.get('name')} {state}")
    # 只有一个默认阶段时 Azure 起名 __default，没有信息量
    return [] if len(stages) == 1 and str(stages[0].get("name")).startswith("__") else out


def commit_lines(build: dict, changes: list[dict]) -> list[str]:
    messages = [c.get("message") for c in changes] or [(build.get("triggerInfo") or {}).get("ci.message")]
    out = []
    for m in messages:
        first = (m or "").strip().splitlines()[:1]
        if first and first[0] not in out:
            out.append(first[0][:200])
    return out[:MAX_COMMITS]


def to_event(env: str, build: dict, stages: list[dict], changes: list[dict], web: str, me: str = "") -> dict:
    name = build["definition"]["name"]
    done = build.get("status") == "completed"
    began = build.get("startTime") or build.get("queueTime")
    if done:
        status = RESULTS.get(build.get("result") or "", build.get("result") or "已结束")
    else:
        status = "运行中" if build.get("startTime") else "排队中"
    branch = str(build.get("sourceBranch") or "").removeprefix("refs/heads/").removeprefix("refs/tags/")
    head = [f"[{env}] {name} pipeline {status}", f"#{build.get('buildNumber')}", branch]
    if done and build.get("startTime") and build.get("finishTime"):
        minutes = (parse_time(build["finishTime"]) - parse_time(build["startTime"])).total_seconds() / 60
        head.append(f"耗时 {max(1, round(minutes))} 分钟")
    who = build.get("requestedFor") or {}
    lines = [" · ".join(x for x in head if x)]
    if stage_text := stage_lines(stages):
        lines.append("阶段：" + "，".join(stage_text))
    if commits := commit_lines(build, changes):
        lines += ["提交：", *(f"- {c}" for c in commits)]
    url = f"{web}/_build/results?buildId={build['id']}"
    lines.append(url)
    return {
        "id": f"build:{build['id']}",
        "conversation": {"id": f"{env}:{build['definition']['id']}", "name": f"{env} · {name}", "kind": "pipeline",
                         "unit": unit_of(env)},
        "ts": parse_time((build.get("finishTime") if done else None) or began).isoformat(),
        "thread_id": f"build:{build['id']}",
        "actor": {"id": str(who.get("id") or "unknown"), "name": who.get("displayName") or "Azure Pipelines",
                  "is_me": bool(me) and str(who.get("uniqueName") or "").lower() == me.lower()},
        "text": "\n".join(lines),
        "capture": "api",
        "extra": {"url": url, "environment": env, "status": build.get("status"), "result": build.get("result"),
                  "branch": branch, "commit": build.get("sourceVersion")},
    }


def run(client_factory=AzureDevOps, clock=time.monotonic, now=lambda: datetime.now(timezone.utc)) -> int:
    deadline = clock() + max(1.0, float(os.environ.get("MEMLOG_TIMEOUT") or 300) - TIME_MARGIN)
    quick = os.environ.get("MEMLOG_QUICK") == "1" or os.environ.get("MEMLOG_RUN_MODE") in ("quick", "partial")
    cfg = load_config()
    for env in cfg["environments"]:
        emit({"type": "conversation", "conversation": unit_of(env)})
    allowed = allowed_units()
    active = {env: branches for env, branches in cfg["environments"].items() if env in allowed}
    cursors = dict(_json_env("MEMLOG_CURSOR", {}).get("units") or {})     # 没放行的环境保持原位，以后勾上还能补
    if not active:
        return 0

    api = client_factory(cfg["organization"], cfg["project"], cfg["token"])
    ids = sorted(api.definitions(str(cfg.get("folder") or "")))
    if not ids:
        raise PluginError(f"没有找到 pipeline，请检查 [{SOURCE}] 的 project 和 folder")
    groups = [ids[i:i + DEFINITIONS_PER_QUERY] for i in range(0, len(ids), DEFINITIONS_PER_QUERY)]
    me, people = str(cfg.get("me") or ""), set()

    def details(build: dict) -> tuple[list[dict], list[dict]]:
        return (api.optional(f"builds/{build['id']}/timeline", "records"),
                api.optional(f"builds/{build['id']}/changes", "value", _top=MAX_COMMITS))

    def report(env: str, builds: list[dict]) -> None:
        """并发查一批的详情，按原顺序输出；有一条查失败就整批不输出，游标也不动。"""
        with ThreadPoolExecutor(WORKERS) as pool:
            found = list(pool.map(details, builds))
        for build, (stages, changes) in zip(builds, found):
            report_one(env, build, stages, changes)

    def report_one(env: str, build: dict, stages: list[dict], changes: list[dict]) -> None:
        emit({"type": "event", "event": to_event(env, build, stages, changes, api.web, me)})
        who = build.get("requestedFor") or {}
        if "@" in str(who.get("uniqueName") or "") and who.get("id") and who["id"] not in people:
            people.add(who["id"])
            emit({"type": "identity", "actor_id": who["id"], "name": who.get("displayName") or who["uniqueName"],
                  "email": who["uniqueName"]})

    incomplete = False
    for env, branches in active.items():
        started = now()
        since = parse_time(cursors[env]) - OVERLAP if cursors.get(env) else \
            started - timedelta(days=float(cfg.get("backfill_days") or 14))
        # 多个分组合在一起按结束时间排，中途停下时游标才不会跳过没处理的
        finished = [b for group in groups
                    for b in api.builds(group, branches, statusFilter="completed", queryOrder="finishTimeAscending",
                                        minTime=since.isoformat().replace("+00:00", "Z")) if b.get("finishTime")]
        finished.sort(key=lambda b: (parse_time(b["finishTime"]), b["id"]))
        for i in range(0, len(finished), WORKERS):
            if clock() >= deadline:
                incomplete = True
                break
            batch = finished[i:i + WORKERS]
            report(env, batch)
            cursors[env] = parse_time(batch[-1]["finishTime"]).isoformat()
        if incomplete:
            break
        cursors[env] = started.isoformat()          # 都处理完了：下轮从这里看，不用反复翻很久没发布的环境
        for group in groups:
            report(env, list(api.builds(group, branches, statusFilter="inProgress,notStarted,cancelling",
                                        queryOrder="queueTimeDescending")))

    if quick:
        return 0
    emit({"type": "cursor", "value": {"version": 1, "units": cursors}})
    return PARTIAL_EXIT if incomplete else 0


def main() -> int:
    for stream in (sys.stdout, sys.stderr):
        if hasattr(stream, "reconfigure"):
            stream.reconfigure(encoding="utf-8", errors="replace")
    try:
        return run()
    except PluginError as e:
        emit({"type": "error", "message": str(e)})
        if e.alert:
            emit({"type": "alert", "key": f"{SOURCE}-auth", "message": str(e)})
    except urllib.error.HTTPError as e:
        emit({"type": "error", "message": f"Azure DevOps 请求失败：HTTP {e.code}"})
    except (urllib.error.URLError, TimeoutError, ConnectionError) as e:
        emit({"type": "error", "message": f"网络不可用：{e}"})
    return 1


if __name__ == "__main__":
    raise SystemExit(main())
