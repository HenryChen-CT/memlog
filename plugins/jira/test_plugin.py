import importlib.util
import json
from datetime import datetime, timezone
from pathlib import Path

spec = importlib.util.spec_from_file_location("jira_plugin", Path(__file__).parent / "plugin.py")
jp = importlib.util.module_from_spec(spec)
spec.loader.exec_module(jp)


def test_status_change_and_comment_events():
    issue = {"key": "PRJ-1", "fields": {"summary": "Bug"}, "changelog": {"histories": [
        {"id": "10", "created": "2026-10-20T10:00:00.000+0800",
         "author": {"accountId": "me", "displayName": "Rowan Park"},
         "items": [{"field": "status", "fromString": "In QA", "toString": "In UAT"}, {"field": "priority"}]},
        {"id": "9", "created": "2026-10-01T10:00:00.000+0800", "author": {"accountId": "x"},
         "items": [{"field": "status", "fromString": "a", "toString": "b"}]},
    ]}}
    comments = [{"id": "77", "updated": "2026-10-20T11:00:00.000+0800",
                 "author": {"accountId": "noah", "displayName": "Noah"},
                 "body": {"type": "doc", "content": [{"type": "paragraph", "content": [
                     {"type": "text", "text": "看下 "}, {"type": "mention", "attrs": {"text": "@Rowan Park"}}]}]}}]
    evs = jp.events_from_issue(issue, comments, since=datetime(2026, 10, 19, tzinfo=timezone.utc), me_id="me")
    assert [e["id"] for e in evs] == ["PRJ-1:status:10", "PRJ-1:comment:77"]
    assert evs[0]["actor"]["is_me"] is True and "In QA → In UAT" in evs[0]["text"]
    assert evs[1]["text"] == "看下 @Rowan Park"
    assert evs[0]["conversation"] == {"id": "PRJ-1", "name": "PRJ-1 Bug", "kind": "ticket",
                                      "unit": {"id": "PRJ", "name": "PRJ", "kind": "project"}}


def test_site_name_forms():
    assert jp.base_url("acme") == "https://acme.atlassian.net"
    assert jp.base_url("example.atlassian.net") == "https://example.atlassian.net"
    assert jp.base_url("https://example.atlassian.net/") == "https://example.atlassian.net"


def test_backfill_days_override_cursor():
    from datetime import timedelta
    started = datetime(2026, 10, 21, tzinfo=timezone.utc)
    cursor = {"last_run": "2026-10-20T00:00:00+00:00"}
    assert jp.since_for(started, cursor, 11) == started - timedelta(days=11)
    assert jp.since_for(started, cursor) == datetime.fromisoformat(cursor["last_run"]) - timedelta(hours=1)
    assert jp.since_for(started, None) == started - timedelta(days=1)


def test_network_error_reports_cleanly(monkeypatch, capsys):
    import json as _json
    import urllib.error

    import pytest

    class Offline:
        def __init__(self, *a, **kw):
            raise urllib.error.URLError("nodename nor servname provided")

    monkeypatch.setattr(jp, "JiraClient", Offline, raising=False)
    monkeypatch.setattr(jp, "Jira", Offline, raising=False)
    with pytest.raises(SystemExit) as exc:
        jp.main()
    assert exc.value.code == 1
    out = [_json.loads(x) for x in capsys.readouterr().out.splitlines()]
    assert [m["type"] for m in out] == ["error"] and "网络" in out[0]["message"]


def test_identities_from_authors():
    issue = {"key": "PRJ-1", "fields": {"summary": "Bug"}, "changelog": {"histories": [
        {"id": "10", "created": "2026-10-20T10:00:00.000+0800", "items": [],
         "author": {"accountId": "a1", "displayName": "Rowan Pak", "emailAddress": "u@x.com"}}]}}
    comments = [{"id": "1", "author": {"accountId": "a1", "displayName": "Rowan Pak", "emailAddress": "u@x.com"}},
                {"id": "2", "author": {"accountId": "a2", "displayName": "Hidden"}}]
    assert jp.identities_from_issue(issue, comments) == [
        {"type": "identity", "actor_id": "a1", "name": "Rowan Pak", "email": "u@x.com"}]


def test_unit_of_project_prefix():
    assert jp.unit_of("PRJ-105") == {"id": "PRJ", "name": "PRJ", "kind": "project"}


def test_run_reports_all_projects(monkeypatch, capsys):
    class FakeJira:
        def __init__(self, *a, **kw):
            pass

        def get(self, path, **kw):
            if path == "/rest/api/3/myself":
                return {"accountId": "me"}
            if path == "/rest/api/3/project":
                return [{"key": "PRJ"}, {"key": "OPS"}]
            if path == "/rest/api/3/search/jql":
                return {"issues": []}
            raise AssertionError(path)

    monkeypatch.setattr(jp, "JiraClient", FakeJira)
    monkeypatch.setenv("MEMLOG_CURSOR", '{"last_run": "2026-10-21T00:00:00+00:00"}')
    jp.run()
    msgs = [json.loads(x) for x in capsys.readouterr().out.splitlines()]
    convs = [m["conversation"] for m in msgs if m["type"] == "conversation"]
    assert convs == [{"id": "OPS", "name": "OPS", "kind": "project"},
                     {"id": "PRJ", "name": "PRJ", "kind": "project"},
                     jp.ASSIGNED_UNIT]
    assert msgs[-1]["type"] == "cursor"
    assert msgs[-1]["value"]["projects"] == ["OPS", "PRJ"]
    assert any(m["type"] == "meta" and m["key"] == "projects" for m in msgs)


def test_queries_follow_scope():
    q = jp.queries({"PRJ": "all", "@assigned": "all"}, minutes=30)
    assert [name for name, _ in q] == ["projects", "assigned"]
    assert 'project in ("PRJ")' in q[0][1] and "currentUser()" in q[0][1]
    assert "assignee WAS currentUser()" in q[1][1] and "project" not in q[1][1]
    assert jp.queries({"PRJ": "all"}, 30)[0][0] == "projects" and len(jp.queries({"PRJ": "all"}, 30)) == 1
    assert [n for n, _ in jp.queries({"@assigned": "all"}, 30)] == ["assigned"]
    assert jp.queries({}, 30) == []                      # 什么都没勾：不查
    assert [n for n, _ in jp.queries(None, 30)] == ["legacy"]   # 没有范围文件（老核心）：沿用旧查询


def test_unit_for_issue_prefers_selected_project():
    assert jp.unit_for("PRJ-1", assigned=True, scopes={"PRJ": "all", "@assigned": "all"})["id"] == "PRJ"
    assert jp.unit_for("SUP-9", assigned=True, scopes={"PRJ": "all", "@assigned": "all"}) == jp.ASSIGNED_UNIT
    assert jp.unit_for("SUP-9", assigned=False, scopes={"PRJ": "all"})["id"] == "SUP"


def test_run_collects_assigned_tickets_once(monkeypatch, capsys, tmp_path):
    scope = tmp_path / "scope.json"
    scope.write_text(json.dumps({"PRJ": "all", "@assigned": "all"}), encoding="utf-8")
    issue = lambda key: {"key": key, "fields": {"summary": "s"}, "changelog": {"histories": [
        {"id": "1", "created": "2026-10-22T01:00:00.000+0000", "author": {"accountId": "me", "displayName": "H"},
         "items": [{"field": "status", "fromString": "A", "toString": "B"}]}]}}
    seen_jql = []

    class FakeJira:
        def __init__(self, *a, **kw):
            pass

        def get(self, path, **kw):
            if path == "/rest/api/3/myself":
                return {"accountId": "me"}
            if path == "/rest/api/3/project":
                return [{"key": "PRJ"}, {"key": "SUP"}]
            if path == "/rest/api/3/search/jql":
                seen_jql.append(kw["jql"])
                if "WAS" in kw["jql"]:
                    return {"issues": [issue("PRJ-1"), issue("SUP-9")]}
                return {"issues": [issue("PRJ-1")]}
            if path.endswith("/comment"):
                return {"comments": []}
            raise AssertionError(path)

    monkeypatch.setattr(jp, "JiraClient", FakeJira)
    monkeypatch.setenv("MEMLOG_CURSOR", '{"last_run": "2026-10-21T00:00:00+00:00"}')
    monkeypatch.setenv("MEMLOG_SCOPE_FILE", str(scope))
    jp.run()
    events = [json.loads(x)["event"] for x in capsys.readouterr().out.splitlines() if '"type": "event"' in x]
    assert len(seen_jql) == 2
    assert [(e["conversation"]["id"], e["conversation"]["unit"]["id"]) for e in events] == \
        [("PRJ-1", "PRJ"), ("SUP-9", "@assigned")]           # PRJ-1 两边都命中，只出一次，归 PRJ


def test_assignee_change_event_with_empty_sides():
    issue = {"key": "PRJ-73", "fields": {"summary": "Review task"}, "changelog": {"histories": [
        {"id": "20", "created": "2026-10-20T10:00:00.000+0800",
         "author": {"accountId": "quinn", "displayName": "Quinn Li"},
         "items": [{"field": "assignee", "fromString": "Quinn Li", "toString": "Rowan Park"}]},
        {"id": "21", "created": "2026-10-20T10:05:00.000+0800",
         "author": {"accountId": "quinn", "displayName": "Quinn Li"},
         "items": [{"field": "assignee", "fromString": None, "toString": "Dana Wu"}]},
        {"id": "22", "created": "2026-10-20T10:10:00.000+0800",
         "author": {"accountId": "me", "displayName": "Rowan Park"},
         "items": [{"field": "assignee", "fromString": "Dana Wu", "toString": ""}]},
    ]}}
    evs = jp.events_from_issue(issue, [], since=datetime(2026, 10, 19, tzinfo=timezone.utc), me_id="me")
    assert [e["id"] for e in evs] == ["PRJ-73:assignee:20", "PRJ-73:assignee:21", "PRJ-73:assignee:22"]
    assert [e["text"] for e in evs] == [
        "PRJ-73 经办人：Quinn Li → Rowan Park",
        "PRJ-73 经办人：无 → Dana Wu",
        "PRJ-73 经办人：Dana Wu → 无",
    ]
    assert evs[0]["actor"] == {"id": "quinn", "name": "Quinn Li", "is_me": False}
    assert evs[2]["actor"]["is_me"] is True

