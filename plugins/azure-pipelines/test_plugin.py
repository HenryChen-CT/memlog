"""全部用虚构数据；HTTP 走本机假服务，不联网。"""
import importlib.util
import json
import threading
import urllib.parse
from datetime import datetime, timedelta, timezone
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path

import pytest

from memlog import paths
from memlog.plugin import load_manifest, run_poll
from memlog.store import Store
from memlog.whitelist import Whitelist

HERE = Path(__file__).resolve().parent
spec = importlib.util.spec_from_file_location("azure_pipelines_plugin", HERE / "plugin.py")
ap = importlib.util.module_from_spec(spec)
spec.loader.exec_module(ap)

NOW = datetime.now(timezone.utc)


def _iso(minutes_ago):
    return (NOW - timedelta(minutes=minutes_ago)).strftime("%Y-%m-%dT%H:%M:%S.1234567Z")


def _build(bid, branch="develop", status="completed", result="succeeded", ended=30, definition=7, who="rowan"):
    b = {"id": bid, "buildNumber": f"20261020.{bid}", "status": status, "queueTime": _iso(ended + 13),
         "startTime": _iso(ended + 12), "sourceBranch": f"refs/heads/{branch}", "sourceVersion": "abc123",
         "definition": {"id": definition, "name": {7: "order-service", 8: "menu-site"}[definition]},
         "requestedFor": {"id": f"u-{who}", "displayName": who.title(), "uniqueName": f"{who}@example.com"}}
    if status == "completed":
        b |= {"result": result, "finishTime": _iso(ended)}
    return b


class FakeApi:
    """只实现插件用到的四个接口。"""

    def __init__(self):
        self.builds, self.requests, self.mode, self.page = [], [], "ok", 100
        self.definitions = [{"id": 7, "name": "order-service", "path": "\\backend"},
                            {"id": 8, "name": "menu-site", "path": "\\backend\\web"},
                            {"id": 9, "name": "other-team", "path": "\\backend-old"}]
        self.timeline = {"records": [
            {"type": "Stage", "name": "Deploy", "order": 2, "state": "completed", "result": "succeeded"},
            {"type": "Stage", "name": "Build", "order": 1, "state": "completed", "result": "succeeded"},
            {"type": "Job", "name": "noise", "order": 1, "state": "completed", "result": "failed"}]}

    def answer(self, path, q):
        name = path.split("/_apis/build/")[1]
        if name == "definitions":
            return {"value": self.definitions}, None
        if name.endswith("/timeline"):
            return self.timeline, None
        if name.endswith("/changes"):
            return {"value": [{"message": "PRJ-104: 修复下单超时\n\n细节"}, {"message": "PRJ-104: 修复下单超时"}]}, None
        assert name == "builds"
        ids = set(map(int, q["definitions"].split(",")))
        rows = [b for b in self.builds if b["definition"]["id"] in ids
                and b["status"] in q["statusFilter"].split(",")]
        if "minTime" in q:
            rows = sorted((b for b in rows if ap.parse_time(b["finishTime"]) >= ap.parse_time(q["minTime"])),
                          key=lambda b: b["finishTime"])
        start = int(q.get("continuationToken") or 0)
        more = start + self.page < len(rows)
        return {"value": rows[start:start + self.page]}, str(start + self.page) if more else None


@pytest.fixture
def api(tmp_path, monkeypatch):
    monkeypatch.setenv("MEMLOG_HOME", str(tmp_path / "home"))
    monkeypatch.setenv("MEMLOG_VAULT", str(tmp_path / "vault"))
    monkeypatch.setenv("MEMLOG_OLLAMA_URL", "http://127.0.0.1:9")
    monkeypatch.delenv("MEMLOG_AZURE_DEVOPS_TOKEN", raising=False)
    fake = FakeApi()

    class Handler(BaseHTTPRequestHandler):
        def log_message(self, *a):
            pass

        def do_GET(self):
            url = urllib.parse.urlparse(self.path)
            q = {k: v[0] for k, v in urllib.parse.parse_qs(url.query).items()}
            fake.requests.append((url.path, q, self.headers.get("Authorization")))
            code, ctype, token, body = 200, "application/json; charset=utf-8", None, b"{}"
            if fake.mode == "login":
                code, ctype, body = 203, "text/html", b"<html>Sign in</html>"
            elif isinstance(fake.mode, int):
                code = fake.mode
            else:
                data, token = fake.answer(url.path, q)
                body = json.dumps(data).encode()
            self.send_response(code)
            self.send_header("Content-Type", ctype)
            self.send_header("Content-Length", str(len(body)))
            if token:
                self.send_header("x-ms-continuationtoken", token)
            self.end_headers()
            self.wfile.write(body)

    server = ThreadingHTTPServer(("127.0.0.1", 0), Handler)
    threading.Thread(target=server.serve_forever, kwargs={"poll_interval": 0.05}, daemon=True).start()
    fake.base = f"http://127.0.0.1:{server.server_address[1]}"
    paths.ensure_dirs()
    _config()
    yield fake
    server.shutdown()
    server.server_close()


def _config(token="fictional-token", extra=""):
    (paths.home() / "config.toml").write_text(
        f'[azure-pipelines]\norganization = "acme"\nproject = "Shop"\nfolder = "\\\\backend"\ntoken = "{token}"\n'
        f'me = "rowan@example.com"\n{extra}', encoding="utf-8")


@pytest.fixture
def core(api, tmp_path):
    """真实的核心入口（run_poll）跑真实的插件进程，只把 Azure 的地址换成本机假服务。"""
    pdir = tmp_path / "azure-pipelines"
    pdir.mkdir()
    code = (HERE / "plugin.py").read_text(encoding="utf-8")
    assert code.count("https://dev.azure.com/") == 1
    (pdir / "plugin.py").write_text(code.replace("https://dev.azure.com/", f"{api.base}/"), encoding="utf-8")
    (pdir / "manifest.toml").write_text((HERE / "manifest.toml").read_text(encoding="utf-8"), encoding="utf-8")
    manifest, store = load_manifest(pdir), Store()
    wl = Whitelist(store)

    class Core:
        db = store

        def run(self, **kw):
            return run_poll(manifest, store, wl, **kw)

        def allow(self, unit, state="all"):
            wl.set("azure-pipelines", unit, state)

        def events(self):
            return store.db.execute("select * from events where source='azure-pipelines' order by ts").fetchall()

        def cursor(self):
            row = store.db.execute("select value from cursors where plugin='azure-pipelines'").fetchone()
            return json.loads(row[0]) if row else None

    yield Core()
    store.close_all()


# ---- 清单与纯函数 ----

def test_manifest_contract():
    m = load_manifest(HERE)
    assert m.name == HERE.name == "azure-pipelines" and m.kind == "poll"
    assert m.network is True and m.stale_after > m.interval


def test_event_text_has_result_stages_commits_and_link():
    e = ap.to_event("QA", _build(1), FakeApi().timeline["records"], [{"message": "PRJ-104: 修复"}], "https://x/Shop",
                    me="Rowan@example.com")
    first, *rest = e["text"].splitlines()
    assert first == "[QA] order-service pipeline 成功 · #20261020.1 · develop · 耗时 12 分钟"
    assert rest == ["阶段：Build 成功，Deploy 成功", "提交：", "- PRJ-104: 修复", "https://x/Shop/_build/results?buildId=1"]
    assert e["actor"]["is_me"] is True and e["conversation"]["unit"]["id"] == "QA"


@pytest.mark.parametrize("result,text", [("failed", "失败"), ("canceled", "已取消"), ("partiallySucceeded", "部分成功")])
def test_unsuccessful_results_are_not_reported_as_success(result, text):
    assert f"pipeline {text} " in ap.to_event("UAT", _build(1, result=result), [], [], "w")["text"]


def test_default_single_stage_is_hidden_and_ci_message_is_fallback():
    build = _build(1) | {"triggerInfo": {"ci.message": "PRJ-9 热修"}}
    text = ap.to_event("QA", build, [{"type": "Stage", "name": "__default", "state": "completed"}], [], "w")["text"]
    assert "阶段" not in text and "- PRJ-9 热修" in text


# ---- 通过核心端到端 ----

def test_nothing_is_fetched_or_stored_before_allowing(core, api):
    api.builds = [_build(1)]
    stats = core.run()
    assert stats["outcome"] == "ok" and stats["stored"] == 0 and stats["invalid"] == 0
    assert api.requests == [] and core.cursor() is None
    units = {r[0] for r in core.db.db.execute("select conv_id from conversations where source='azure-pipelines'")}
    assert units == {"QA", "UAT"}


def test_backfill_is_idempotent_and_ignores_other_branches_and_folders(core, api):
    core.run()
    core.allow("QA")
    api.builds = [_build(1, ended=60), _build(2, definition=8, ended=50), _build(3, "master"), _build(4, "feature/x"),
                  _build(5, ended=60 * 24 * 40)]                      # 5 超出补采范围
    first = core.run()
    assert first["stored"] == 2 and first["invalid"] == 0
    assert {e["id"] for e in core.events()} == {"build:1", "build:2"}
    assert all("9" not in q.get("definitions", "").split(",") for _, q, _ in api.requests)     # \backend-old 不算子目录
    assert core.run()["stored"] == 0 and len(core.events()) == 2


def test_environment_allowed_later_still_gets_history(core, api):
    core.run()
    core.allow("QA")
    api.builds = [_build(1), _build(2, "master", ended=300)]
    core.run()
    assert "UAT" not in core.cursor()["units"]
    core.allow("UAT")
    core.run()
    assert {e["id"] for e in core.events()} == {"build:1", "build:2"}


def test_running_build_is_updated_in_place(core, api):
    core.run()
    core.allow("QA")
    api.builds = [_build(1, status="inProgress", ended=0)]
    core.run()
    assert "运行中" in core.events()[0]["text"]
    api.builds = [_build(1, result="failed", ended=0)]
    core.run()
    (event,) = core.events()
    assert "pipeline 失败" in event["text"] and event["version"] == 2


def test_related_scope_keeps_only_my_runs(core, api):
    core.run()
    core.allow("QA", "related")
    api.builds = [_build(1, who="rowan"), _build(2, who="noah")]
    stats = core.run()
    assert [e["id"] for e in core.events()] == ["build:1"] and stats["filtered"] == 1


def test_paging(core, api):
    core.run()
    core.allow("QA")
    api.page, api.builds = 2, [_build(i, ended=100 - i) for i in range(1, 6)]
    assert core.run()["stored"] == 5


def test_quick_run_does_not_move_cursor(core, api):
    core.run()
    core.allow("QA")
    api.builds = [_build(1)]
    core.run(quick=True)
    assert len(core.events()) == 1 and core.cursor() is None


@pytest.mark.parametrize("mode,words", [("login", "令牌无效"), (401, "拒绝访问"), (500, "HTTP 500")])
def test_failures_are_explained_and_keep_cursor(core, api, mode, words):
    core.run()
    core.allow("QA")
    api.builds = [_build(1)]
    core.run()
    before = core.cursor()
    api.mode = mode
    assert core.run()["outcome"] != "ok"
    error = core.db.db.execute("select last_error from health where plugin='azure-pipelines'").fetchone()[0]
    assert words in error and "fictional-token" not in error
    assert core.cursor() == before


def test_missing_token_is_explained(core, api):
    _config(token="")
    core.run()
    assert "token" in core.db.db.execute("select last_error from health where plugin='azure-pipelines'").fetchone()[0]
    assert api.requests == []


def test_custom_environments(core, api):
    _config(extra='[azure-pipelines.environments]\nStaging = "release"\n')
    core.run()
    core.allow("Staging")
    api.builds = [_build(1, "release"), _build(2, "develop")]
    core.run()
    assert [e["id"] for e in core.events()] == ["build:1"]


def test_wildcards_and_tags(core, api):
    _config(extra='[azure-pipelines.environments]\nUAT = ["master", "refs/tags/uat-*"]\n')
    core.run()
    core.allow("UAT")
    tag, prod = _build(2), _build(3)
    tag["sourceBranch"], prod["sourceBranch"] = "refs/tags/uat-20261020", "refs/tags/prod-20261020"
    api.builds = [_build(1, "master"), tag, prod, _build(4, "master-old")]
    core.run()
    assert {e["id"] for e in core.events()} == {"build:1", "build:2"}
    assert "· uat-20261020 ·" in next(e["text"] for e in core.events() if e["id"] == "build:2")


def test_skipped_stages_are_hidden():
    stages = [{"type": "Stage", "name": "Release QA", "state": "completed", "result": "succeeded"},
              {"type": "Stage", "name": "Release PROD", "state": "completed", "result": "skipped"}]
    text = ap.to_event("QA", _build(1), stages, [], "w")["text"]
    assert "Release QA 成功" in text and "PROD" not in text


def test_deadline_saves_progress_and_resumes(api, monkeypatch, capsys):
    monkeypatch.setenv("MEMLOG_STATE_DIR", str(paths.state_dir()))
    allow = paths.home() / "allow.json"
    allow.write_text('["QA"]', encoding="utf-8")
    monkeypatch.setenv("MEMLOG_ALLOW_FILE", str(allow))
    monkeypatch.setenv("MEMLOG_TIMEOUT", "300")
    api.builds = [_build(1, ended=60), _build(2, ended=50), _build(3, ended=40)]

    def client(org, project, token):
        c = ap.AzureDevOps(org, project, token)
        c.web = f"{api.base}/{org}/{project}"
        return c

    def go(clock):
        code = ap.run(client, clock=clock)
        lines = [json.loads(x) for x in capsys.readouterr().out.splitlines()]
        return code, [x["event"]["id"] for x in lines if x["type"] == "event"], lines[-1]["value"]

    monkeypatch.setattr(ap, "WORKERS", 1)
    ticks = iter([0, 0, 1000])                                         # 处理完第一条就超时
    code, ids, cursor = go(lambda: next(ticks))
    assert code == ap.PARTIAL_EXIT and ids == ["build:1"]
    monkeypatch.setenv("MEMLOG_CURSOR", json.dumps(cursor))
    code, ids, _ = go(lambda: 0)
    assert code == 0 and ids[-2:] == ["build:2", "build:3"]


def test_rate_limit_waits_once(monkeypatch):
    import email.message
    import io
    import urllib.error
    slept, calls = [], []

    def opener(req, timeout):
        calls.append(req.full_url)
        headers = email.message.Message()
        if len(calls) == 1:
            headers["Retry-After"] = "3"
            raise urllib.error.HTTPError(req.full_url, 429, "slow down", headers, io.BytesIO())
        headers["Content-Type"] = "application/json"
        resp = io.BytesIO(b'{"value": []}')
        resp.status, resp.headers = 200, headers
        return resp

    assert ap.AzureDevOps("acme", "Shop", "t", opener=opener, sleep=slept.append).definitions() == {}
    assert slept == [3.0] and len(calls) == 2
