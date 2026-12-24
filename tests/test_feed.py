import io
import json
from datetime import datetime, timezone

from memlog import feed, paths
from memlog.cli import main
from memlog.events import parse_event
from memlog.people import link, lookup
from memlog.store import Store


def put(s, id, text, conv="kai", name="kai", kind="private", actor="u_kai", actor_name="kai", me=False,
        ts="2026-12-10T08:00:00+00:00", source="qqdb", extra=None, thread_id=None):
    s.upsert(parse_event({"id": id, "conversation": {"id": conv, "name": name, "kind": kind}, "ts": ts,
                          "actor": {"id": actor, "name": actor_name, "is_me": me}, "text": text,
                          "thread_id": thread_id, "extra": extra or {}}, source=source))


def prefixes(*keys):
    paths.home().mkdir(parents=True, exist_ok=True)
    (paths.home() / "config.toml").write_text(f"[refs]\nprefixes = {json.dumps(list(keys))}\n", encoding="utf-8")


def test_events_new_messages_since_cursor_with_person_and_refs(memlog_env):
    prefixes("PRJ")
    s = Store()
    put(s, "c-1", "早上那条", ts="2026-12-10T01:00:00+00:00")
    s.db.execute("update events set first_seen='2026-12-10T01:00:05+00:00' where id='c-1'")
    s.db.commit()
    put(s, "c-2", "PRJ-18840 帮我发 UAT，SHA-256 不是票", ts="2026-12-10T08:00:00+00:00")
    put(s, "c-3", "好的", me=True, actor="me", actor_name="Rowan", ts="2026-12-10T08:01:00+00:00")
    put(s, "g-1", "群里的", conv="后端群", name="后端群", kind="group", ts="2026-12-10T08:02:00+00:00")
    link(s.db, "qqdb", "u_kai", "Kai Xu")

    got = feed.events(s.db, "qq", seen_after="2026-12-10T01:00:05+00:00", dm=True)       # 调用方叫 qq，库里是 qqdb
    assert [e["id"] for e in got] == ["c-2", "c-3"]
    first = got[0]
    assert (first["person"], first["refs"], first["dm"], first["is_me"]) == ("Kai Xu", ["PRJ-18840"], True, False)
    assert [e["id"] for e in feed.events(s.db, "qq", mine=True)] == ["c-3"]
    assert [e["id"] for e in feed.events(s.db, "qq", mine=False, dm=True)] == ["c-1", "c-2"]


def test_events_context_before_a_message(memlog_env):
    s = Store()
    for i in range(5):
        put(s, f"c-{i}", f"第 {i} 条", ts=f"2026-12-10T08:0{i}:00+00:00")
    got = feed.events(s.db, "qq", conversation="kai", before="2026-12-10T08:04:00+00:00",
                      after="2026-12-10T08:00:30+00:00", limit=2, newest_first=True)
    assert [e["text"] for e in got] == ["第 3 条", "第 2 条"]


def test_conversations_lists_dms_with_who_is_on_the_other_side(memlog_env):
    s = Store()
    put(s, "c-1", "在吗", ts="2026-12-01T08:00:00+00:00")
    put(s, "b-1", "看下", conv="dana", name="dana", actor="u_dana", actor_name="Dana",
        ts="2026-12-09T08:00:00+00:00")
    put(s, "b-2", "好", conv="dana", name="dana", me=True, actor="me", ts="2026-12-09T09:00:00+00:00")
    put(s, "g-1", "群", conv="后端群", name="后端群", kind="group")
    link(s.db, "qqdb", "u_dana", "Dana Wu")
    got = feed.conversations(s.db, "qq", dm=True, days=3, now=datetime(2026, 12, 10, tzinfo=timezone.utc))
    assert [(c["conv_id"], c["person"], c["recent"], c["theirs"]) for c in got] == [
        ("dana", "Dana Wu", 2, 1), ("kai", None, 0, 1)]


def test_person_carries_slack_workspace_of_each_account(memlog_env):
    s = Store()
    put(s, "s1", "x", conv="D1", name="dm:Kai Xu", kind="dm", actor="U1", actor_name="Kai Xu",
        source="slack", extra={"team": "Acme"})
    put(s, "s2", "y", conv="C2", name="chat", kind="public", actor="U2", actor_name="kaixu",
        source="slack", extra={"team": "Globex"})
    link(s.db, "slack", "U2", "Kai Xu")
    accounts = {a["actor_id"]: a["team"] for a in lookup(s.db, "slack", "U2")["accounts"]}
    assert accounts == {"U1": "Acme", "U2": "Globex"}


def test_person_by_name_is_strict_and_says_when_ambiguous(memlog_env, capsys):
    from memlog.people import lookup_name
    s = Store()
    put(s, "s1", "x", conv="D1", name="dm:Kai Xu", kind="dm", actor="U1", actor_name="Kai Xu", source="slack")
    put(s, "q1", "y", actor="u_kai", actor_name="kai")
    link(s.db, "qqdb", "u_kai", "Kai Xu")
    got = lookup_name(s.db, "kai")                                         # QQ 昵称也认
    assert (got["name"], {a["source"] for a in got["accounts"]}) == ("Kai Xu", {"slack", "qqdb"})
    assert got["accounts"][0]["last"]
    assert lookup_name(s.db, "night")["status"] == "unknown"                  # 只是名字的一部分：不认
    put(s, "s2", "z", conv="D2", name="dm:Kai Li", kind="dm", actor="U9", actor_name="kai", source="slack")
    assert lookup_name(s.db, "kai")["status"] == "ambiguous"
    assert main(["person", "--name", "Kai Xu"]) == 0
    assert json.loads(capsys.readouterr().out)["name"] == "Kai Xu"
    assert main(["person"]) == 2


def test_read_state_passes_client_positions_and_badge_floor(memlog_env):
    s = Store()
    f = paths.meta_file("qqdb", "read")
    f.parent.mkdir(parents=True, exist_ok=True)
    f.write_text(json.dumps({"at": "2026-12-10T08:00:00+00:00",
                             "conversations": {"kai": {"last_read": "2026-12-10T07:59:00+00:00"}}}), encoding="utf-8")
    paths.meta_file("qqdb", "badge").write_text(json.dumps({"clear_at": "2026-12-10T07:50:00+00:00", "seen_number": True}), encoding="utf-8")
    got = feed.read_state(s.db, "qq")
    assert got["conversations"] == {"kai": "2026-12-10T07:59:00+00:00"}
    assert (got["badge_floor"], got["as_of"][:19]) == ("2026-12-10T07:50:00+00:00", "2026-12-10T08:00:00")
    assert feed.read_state(s.db, "slack")["conversations"] == {}


def test_refresh_says_why_it_could_not(memlog_env):
    s = Store()
    assert feed.refresh(s.db, "qq", force=True) == {"ok": False, "status": "核心没在运行", "stored": None}
    assert feed.refresh(s.db, "qq")["status"].startswith("核心没在运行")


def test_cli_refs_and_events(memlog_env, capsys, monkeypatch):
    prefixes("PRJ")
    assert main(["refs", "看下 PRJ-19013，ISO-8601 不算"]) == 0
    assert json.loads(capsys.readouterr().out) == ["PRJ-19013"]
    monkeypatch.setattr("sys.stdin", io.StringIO("第一行\nPRJ-1 和 PRJ-2"))
    assert main(["refs"]) == 0
    assert json.loads(capsys.readouterr().out) == ["PRJ-1", "PRJ-2"]
    put(Store(), "c-1", "在吗")
    assert main(["events", "--source", "qq", "--dm", "--theirs"]) == 0
    assert [e["id"] for e in json.loads(capsys.readouterr().out)] == ["c-1"]
    assert main(["refresh", "qq", "--force"]) == 1
    assert json.loads(capsys.readouterr().out)["ok"] is False


def test_topic_collects_direct_thread_and_session_in_order(memlog_env, capsys):
    prefixes("PRJ")
    s = Store()
    # Jira 本身
    put(s, "PRJ-42:status:1", "PRJ-42 状态：Open → In Progress", conv="PRJ-42", name="PRJ-42 Fix", kind="ticket",
        actor="j1", actor_name="Rowan Park", ts="2026-12-10T07:00:00+00:00", source="jira", thread_id="PRJ-42")
    # Slack 直接提到 + 同 thread 的回复（回复正文没提票号）
    put(s, "sl-1", "PRJ-42 看看这个报错", conv="C1", name="backend", kind="public", actor="U1", actor_name="Quinn",
        ts="2026-12-10T08:00:00+00:00", source="slack", thread_id="t1")
    put(s, "sl-2", "我复现了", conv="C1", name="backend", kind="public", actor="U2", actor_name="Dana",
        ts="2026-12-10T08:05:00+00:00", source="slack", thread_id="t1")
    # 会话名带票号（正文没提票号），extra 里有 cwd / branch
    put(s, "cs-1", "先跑一遍测试", conv="sess-1", name="atlas · prj-42-fix", kind="agent-session",
        actor="me", actor_name="我", me=True, ts="2026-12-10T07:30:00+00:00", source="claude-session",
        thread_id="sess-1", extra={"cwd": "/work/atlas/prj-42-fix", "branch": "PRJ-42"})
    # 无关消息
    put(s, "sl-9", "别的讨论", conv="C1", name="backend", kind="public", actor="U1", actor_name="Quinn",
        ts="2026-12-10T08:10:00+00:00", source="slack", thread_id="t9")

    got = feed.topic(s.db, "prj-42")
    assert [(e["id"], e["how"]) for e in got] == [
        ("PRJ-42:status:1", "direct"),
        ("cs-1", "direct"),
        ("sl-1", "direct"),
        ("sl-2", "thread"),
    ]
    assert (got[1]["cwd"], got[1]["branch"]) == ("/work/atlas/prj-42-fix", "PRJ-42")
    assert (got[0]["cwd"], got[0]["branch"]) == (None, None)
    assert (got[2]["cwd"], got[2]["branch"]) == (None, None)

    # --after / --limit / 未知票号
    assert [e["id"] for e in feed.topic(s.db, "PRJ-42", after="2026-12-10T07:30:00+00:00", limit=1)] == ["sl-1"]
    assert feed.topic(s.db, "UNKNOWN-1") == []
    assert feed.topic(s.db, "not-a-ticket") == []

    # CLI
    assert main(["topic", "PRJ-42", "--json"]) == 0
    assert [e["id"] for e in json.loads(capsys.readouterr().out)] == ["PRJ-42:status:1", "cs-1", "sl-1", "sl-2"]
    assert main(["topic", "NOPE-99", "--json"]) == 0
    assert json.loads(capsys.readouterr().out) == []


def test_tickets_normal_not_found_timeout_and_mine(memlog_env, capsys, monkeypatch):
    import urllib.error
    from memlog import jira_client

    s = Store()
    # 库里已有一条 is_me=1 的 jira 事件 → 识别我的 accountId
    put(s, "PRJ-1:status:1", "PRJ-1 状态：Open → Done", conv="PRJ-1", name="PRJ-1", kind="ticket",
        actor="acc_me", actor_name="Rowan Park", me=True, source="jira")

    class FakeJira:
        email = "rowan@example.com"

        def get(self, path, **kw):
            raise AssertionError(f"unexpected get: {path}")

        def issue(self, key):
            if key == "PRJ-10":
                return {
                    "key": "PRJ-10", "title": "Fix cache", "status": "In Progress",
                    "assignee": "Rowan Park", "assignee_id": "acc_me", "assignee_email": "rowan@example.com",
                    "reporter": "Quinn Li", "updated": "2026-12-10T08:00:00.000+0000",
                    "due": "2026-12-20", "sprint_end": "2026-12-26T02:24:37.000Z",
                    "parent": "PRJ-1",
                    "links": [{"key": "PRJ-2", "type": "Blocks", "direction": "outward"}],
                    "url": "https://example.atlassian.net/browse/PRJ-10",
                }
            if key == "PRJ-11":
                return {
                    "key": "PRJ-11", "title": "Other task", "status": "In QA",
                    "assignee": "Dana Wu", "assignee_id": "acc_dana", "assignee_email": None,
                    "reporter": "Quinn Li", "updated": "2026-12-10T09:00:00.000+0000",
                    "due": None, "url": "https://example.atlassian.net/browse/PRJ-11",
                }
            if key == "PRJ-404":
                cause = urllib.error.HTTPError("https://x", 404, "Not Found", {}, None)
                raise jira_client.JiraError("Jira 请求失败：HTTPError") from cause
            if key == "PRJ-504":
                cause = TimeoutError("timed out")
                raise jira_client.JiraError("Jira 请求失败：TimeoutError") from cause
            raise AssertionError(key)

    got = feed.tickets(s.db, ["prj-10", "PRJ-404", "PRJ-504", "PRJ-11"], client=FakeJira())
    assert [x["key"] for x in got] == ["PRJ-10", "PRJ-404", "PRJ-504", "PRJ-11"]
    assert got[0] == {
        "key": "PRJ-10", "title": "Fix cache", "status": "In Progress",
        "assignee": "Rowan Park", "reporter": "Quinn Li",
        "updated": "2026-12-10T08:00:00.000+0000", "due": "2026-12-20",
        "sprint_end": "2026-12-26T02:24:37.000Z",
        "parent": "PRJ-1",
        "links": [{"key": "PRJ-2", "type": "Blocks", "direction": "outward"}],
        "mine": True, "url": "https://example.atlassian.net/browse/PRJ-10",
    }
    assert got[1] == {"key": "PRJ-404", "error": "not_found"}
    assert got[2] == {"key": "PRJ-504", "error": "timeout"}
    assert got[3]["mine"] is False and got[3]["due"] is None
    assert got[3]["parent"] is None and got[3]["links"] == []
    assert "parent" not in got[1] and "links" not in got[1]

    # CLI 路径
    monkeypatch.setattr(jira_client, "JiraClient", FakeJira)
    assert main(["ticket", "PRJ-10", "PRJ-404", "--json"]) == 0
    cli_out = json.loads(capsys.readouterr().out)
    assert [x["key"] for x in cli_out] == ["PRJ-10", "PRJ-404"]
    assert cli_out[0]["mine"] is True and cli_out[1] == {"key": "PRJ-404", "error": "not_found"}


def test_events_by_id_found_and_missing(memlog_env, capsys):
    s = Store()
    put(s, "PRJ-9:comment:123", "第一行\n第二行完整正文", conv="PRJ-9", name="PRJ-9 Task", kind="ticket",
        actor="j1", actor_name="Quinn", source="jira")
    put(s, "cs-9", "会话里的话", conv="sess-9", name="repo · prj-9", kind="agent-session",
        actor="me", actor_name="我", me=True, source="claude-session",
        extra={"cwd": "/work/repo", "branch": "prj-9"})

    assert main(["events", "--source", "jira", "--id", "PRJ-9:comment:123"]) == 0
    got = json.loads(capsys.readouterr().out)
    assert len(got) == 1
    assert got[0]["id"] == "PRJ-9:comment:123"
    assert got[0]["text"] == "第一行\n第二行完整正文"
    assert (got[0]["cwd"], got[0]["branch"]) == (None, None)

    assert main(["events", "--source", "claude-session", "--id", "cs-9"]) == 0
    got_cs = json.loads(capsys.readouterr().out)
    assert len(got_cs) == 1 and (got_cs[0]["cwd"], got_cs[0]["branch"]) == ("/work/repo", "prj-9")

    assert main(["events", "--source", "jira", "--id", "PRJ-9:comment:999"]) == 0
    assert json.loads(capsys.readouterr().out) == []


def test_event_dict_carries_slack_team_id_and_null_elsewhere(memlog_env):
    s = Store()
    put(s, "sl-new", "新消息", conv="C1", name="dev", kind="public", actor="U1", actor_name="Quinn",
        source="slack", extra={"team": "Acme", "team_id": "T01ACME"})
    put(s, "sl-old", "老消息", conv="C1", name="dev", kind="public", actor="U1", actor_name="Quinn",
        source="slack", extra={"team": "Acme"})
    put(s, "qq-1", "私聊", source="qqdb")

    got_new = feed.events(s.db, "slack", event_id="sl-new")[0]
    got_old = feed.events(s.db, "slack", event_id="sl-old")[0]
    got_qq = feed.events(s.db, "qq", event_id="qq-1")[0]
    assert (got_new["team"], got_new["team_id"]) == ("Acme", "T01ACME")
    assert (got_old["team"], got_old["team_id"]) == ("Acme", None)
    assert got_qq["team_id"] is None


def test_sprint_end_selection_and_configurable_field(memlog_env, monkeypatch):
    from memlog import jira_client

    # active 优先于 future 和 closed
    sprints = [
        {"id": 1, "state": "closed", "endDate": "2026-11-30T00:00:00.000Z"},
        {"id": 2, "state": "future", "endDate": "2027-01-10T00:00:00.000Z"},
        {"id": 3, "state": "active", "endDate": "2026-12-26T02:00:00.000Z"},
    ]
    assert jira_client.sprint_end_of(sprints) == "2026-12-26T02:00:00.000Z"

    # 没有 active 取最近一个 future
    future_only = [
        {"id": 1, "state": "closed", "endDate": "2026-11-30T00:00:00.000Z"},
        {"id": 2, "state": "future", "endDate": "2027-01-20T00:00:00.000Z"},
        {"id": 3, "state": "future", "endDate": "2027-01-05T00:00:00.000Z"},
    ]
    assert jira_client.sprint_end_of(future_only) == "2027-01-05T00:00:00.000Z"

    # 只有 closed 或 None → None
    assert jira_client.sprint_end_of([{"id": 1, "state": "closed", "endDate": "2026-11-30T00:00:00.000Z"}]) is None
    assert jira_client.sprint_end_of(None) is None

    # 可通过 config.toml [jira] sprint_field 覆盖字段名
    paths.home().mkdir(parents=True, exist_ok=True)
    (paths.home() / "config.toml").write_text('[jira]\nsprint_field = "customfield_99999"\n', encoding="utf-8")
    assert jira_client.sprint_field() == "customfield_99999"
    c = jira_client.JiraClient(base="acme", email="rowan@example.com", token="tok")
    norm = c._normalize({"key": "PRJ-1", "fields": {
        "summary": "S", "status": {"name": "Open"},
        "customfield_99999": [{"state": "active", "endDate": "2026-12-31T00:00:00.000Z"}],
    }})
    assert norm["sprint_end"] == "2026-12-31T00:00:00.000Z"


def test_ticket_parent_and_links_normalization_and_single_call(memlog_env):
    import urllib.error
    from memlog import jira_client

    s = Store()
    put(s, "PRJ-1:status:1", "PRJ-1 状态：Open → Done", conv="PRJ-1", name="PRJ-1", kind="ticket",
        actor="acc_me", actor_name="Rowan Park", me=True, source="jira")

    calls = []

    class FakeClient(jira_client.JiraClient):
        def __init__(self):
            super().__init__(base="acme", email="rowan@example.com", token="tok")

        def get(self, path, **params):
            calls.append((path, params))
            if path.endswith("/PRJ-20"):
                return {"key": "PRJ-20", "fields": {
                    "summary": "Child task", "status": {"name": "In Progress"},
                    "assignee": {"accountId": "acc_me", "displayName": "Rowan Park"},
                    "reporter": {"displayName": "Quinn Li"},
                    "updated": "2026-12-10T08:00:00.000+0000",
                    "parent": {"key": "PRJ-10"},
                    "issuelinks": [
                        {"type": {"name": "Blocks"}, "outwardIssue": {"key": "PRJ-21"}},
                        {"type": {"name": "Relates"}, "inwardIssue": {"key": "PRJ-19"}},
                    ],
                }}
            if path.endswith("/PRJ-22"):
                return {"key": "PRJ-22", "fields": {
                    "summary": "Standalone task", "status": {"name": "Open"},
                    "updated": "2026-12-10T09:00:00.000+0000",
                }}
            if path.endswith("/PRJ-404"):
                cause = urllib.error.HTTPError("https://x", 404, "Not Found", {}, None)
                raise jira_client.JiraError("Jira 请求失败：HTTPError") from cause
            raise AssertionError(path)

    got = feed.tickets(s.db, ["PRJ-20", "PRJ-22", "PRJ-404"], client=FakeClient())
    assert len(calls) == 3  # 每张票一次请求，不多调接口
    assert "parent" in calls[0][1]["fields"] and "issuelinks" in calls[0][1]["fields"]
    assert got[0]["parent"] == "PRJ-10"
    assert got[0]["links"] == [
        {"key": "PRJ-21", "type": "Blocks", "direction": "outward"},
        {"key": "PRJ-19", "type": "Relates", "direction": "inward"},
    ]
    assert got[1]["parent"] is None and got[1]["links"] == []
    assert got[2] == {"key": "PRJ-404", "error": "not_found"}


def test_search_fills_session_id_and_filters_sources(memlog_env, monkeypatch, capsys):
    """memlog search：语义层的 agent session 命中只带 thread_id，补成 conv_id；--source 之外的来源不要。"""
    from memlog import search as search_mod
    seen = {}

    def fake(db, query, since=None, until=None, source=None, exclude=(), **kw):
        seen.update(query=query, since=since, source=source, exclude=exclude)
        return {"hits": [
            {"source": "claude-session", "id": "e1", "ts": "2026-12-16T09:12:00+00:00", "conv_id": "s1",
             "conv_name": "md · PRJ-1", "actor_name": "agent", "is_me": 0, "text": "慢查询" * 300, "match": "partial"},
            {"source": "claude-session", "id": "e2", "ts": "2026-12-16T08:00:00+00:00", "thread_id": "s2",
             "conv_name": "md · PRJ-2", "actor_name": "我", "text": "拆表", "match": "semantic", "similarity": 0.6},
            {"source": "slack", "id": "e3", "conv_id": "C1", "text": "别的来源"}], "notes": []}

    monkeypatch.setattr(search_mod, "search_memory", fake)
    got = feed.search(Store().db, "Owen 慢查询", since="2026-12-15", source="claude-session", exclude="murmur")
    assert [(h["conv_id"], h["is_me"]) for h in got["hits"]] == [("s1", False), ("s2", True)]
    assert len(got["hits"][0]["text"]) == feed.SEARCH_TEXT_MAX
    assert seen == {"query": "Owen 慢查询", "since": "2026-12-15", "source": "claude-session", "exclude": ("murmur",)}

    assert main(["search", "拆表", "--source", "claude-session", "--limit", "1"]) in (0, None)
    out = json.loads(capsys.readouterr().out.strip().splitlines()[-1])
    assert [h["id"] for h in out["hits"]] == ["e1"]


def test_readonly_commands_do_not_block_on_active_write_transaction(memlog_env, capsys, monkeypatch):
    """别的连接正持有写事务（模拟 daemon 写库 / housekeeping）时，所有只读出口都应立刻返回。"""
    import sqlite3
    import threading
    import time
    from memlog import vector

    prefixes("PRJ")
    s = Store()
    put(s, "m1", "PRJ-42 排查慢查询", conv="quinn", name="quinn", kind="private",
        actor="u_quinn", actor_name="Quinn Li", ts="2026-12-10T08:00:00+00:00")
    link(s.db, "qqdb", "u_quinn", "Quinn Li")
    db_path = s.path
    s.close_thread()

    # 避免 search 调本机 Ollama（search.py 直接导入了 embed 符号）
    from memlog import search as search_mod
    monkeypatch.setattr(vector, "embed", lambda *a, **kw: [])
    monkeypatch.setattr(search_mod, "embed", lambda *a, **kw: [])

    locked = threading.Event()
    release = threading.Event()
    err = []

    def hold_write():
        try:
            conn = sqlite3.connect(db_path, timeout=30)
            conn.execute("begin immediate")
            conn.execute("insert or replace into cursors(plugin, value, updated_at) values ('w', '1', '2026-12-10T00:00:00+00:00')")
            locked.set()
            release.wait(timeout=10)
            conn.commit()
            conn.close()
        except Exception as e:
            err.append(e)
            locked.set()

    t = threading.Thread(target=hold_write)
    t.start()
    assert locked.wait(timeout=5)
    assert not err
    try:
        commands = [
            ["events", "--source", "qq", "--limit", "10"],
            ["topic", "PRJ-42", "--json"],
            ["conversations", "--source", "qq"],
            ["person", "--name", "Quinn Li"],
            ["read-state", "qq"],
            ["search", "慢查询"],
        ]
        t0 = time.monotonic()
        for cmd in commands:
            assert main(cmd) in (0, None)
            capsys.readouterr()
        elapsed = time.monotonic() - t0
        assert elapsed < 2.0, f"只读命令在写事务期间耗时过长: {elapsed:.2f}s"
    finally:
        release.set()
        t.join(timeout=5)


def test_events_updated_after_picks_up_late_ocr_and_edits_while_preserving_seen_after(memlog_env, capsys):
    """晚到 OCR 回写（upsert / set_text_and_attachments）与消息编辑会推进 updated_at，
    不推进 first_seen；--updated-after 能增量取到，--seen-after 与默认契约不受破坏。"""
    s = Store()
    put(s, "q-1", "[图片]", conv="quinn", name="quinn", kind="private",
        actor="u_quinn", actor_name="Quinn Li", ts="2026-12-10T08:00:00+00:00", source="qqdb")
    put(s, "s-1", "初版消息", conv="C1", name="backend", kind="public",
        actor="U1", actor_name="Dana", ts="2026-12-10T08:01:00+00:00", source="slack")
    s.db.execute("update events set first_seen='2026-12-10T08:00:05+00:00', updated_at='2026-12-10T08:00:05+00:00' where id='q-1'")
    s.db.execute("update events set first_seen='2026-12-10T08:01:05+00:00', updated_at='2026-12-10T08:01:05+00:00' where id='s-1'")
    s.db.commit()

    wm = "2026-12-10T08:02:00+00:00"
    # 1. 无变化重复写入不推进 updated_at
    assert s.upsert(parse_event({
        "id": "q-1", "conversation": {"id": "quinn", "name": "quinn", "kind": "private"},
        "ts": "2026-12-10T08:00:00+00:00",
        "actor": {"id": "u_quinn", "name": "Quinn Li", "is_me": False},
        "text": "[图片]", "extra": {},
    }, source="qqdb")) == "unchanged"
    assert feed.events(s.db, "qq,slack", updated_after=wm) == []

    # 2. QQ 晚到 OCR 回写（upsert）+ Slack 历史图片补采（set_text_and_attachments）
    assert s.upsert(parse_event({
        "id": "q-1", "conversation": {"id": "quinn", "name": "quinn", "kind": "private"},
        "ts": "2026-12-10T08:00:00+00:00",
        "actor": {"id": "u_quinn", "name": "Quinn Li", "is_me": False},
        "text": "[图片 OCR] 报错 502", "extra": {},
    }, source="qqdb")) == "updated"
    assert s.set_text_and_attachments("slack", "s-1", "初版消息\n[图片 OCR] 截图文字", [{"type": "image", "name": "a.png"}]) is True
    # set_text_and_attachments 重复写同样内容返回 False 且不重复更新
    row_before = s.get("slack", "s-1")
    assert s.set_text_and_attachments("slack", "s-1", "初版消息\n[图片 OCR] 截图文字", [{"type": "image", "name": "a.png"}]) is False
    assert s.get("slack", "s-1")["updated_at"] == row_before["updated_at"]

    # 旧契约：--seen-after 仍按 first_seen，看不到这两条旧消息的更新
    assert feed.events(s.db, "qq,slack", seen_after=wm) == []

    # 新契约：--updated-after 能同时取到两条更新，且输出包含 updated_at
    got = feed.events(s.db, "qq,slack", updated_after=wm)
    assert [(e["source"], e["id"]) for e in got] == [("qqdb", "q-1"), ("slack", "s-1")]
    assert got[0]["text"] == "[图片 OCR] 报错 502"
    assert got[0]["first_seen"] == "2026-12-10T08:00:05+00:00"
    assert got[0]["updated_at"] > wm
    assert got[1]["text"] == "初版消息\n[图片 OCR] 截图文字"
    assert got[1]["updated_at"] > wm

    # 来源过滤：只查 qq 不混入 slack
    only_qq = feed.events(s.db, "qq", updated_after=wm)
    assert [(e["source"], e["id"]) for e in only_qq] == [("qqdb", "q-1")]

    # CLI 出口核验
    assert main(["events", "--source", "qq,slack", "--updated-after", wm]) in (0, None)
    cli_out = json.loads(capsys.readouterr().out)
    assert [(e["source"], e["id"]) for e in cli_out] == [("qqdb", "q-1"), ("slack", "s-1")]
    assert all("updated_at" in e for e in cli_out)


def test_events_updated_after_boundaries_same_timestamp_paging_and_reread(memlog_env, capsys):
    """覆盖：严格大于时间边界、带时区偏移入参、完整 (updated_at, source, id) 游标跨页（含同时间戳 >1000 条不漏不重）、
    重复读、非法 key 参数报错、以及 OCR/编辑不改变 source/id/ts/first_seen。"""
    s = Store()
    t1 = "2026-12-10T09:00:00+00:00"
    t2 = "2026-12-10T09:00:05+00:00"
    t3 = "2026-12-10T09:00:10+00:00"
    specs = [
        ("qqdb", "m-1", t1),
        ("qqdb", "m-2", t2),
        ("qqdb", "m-3", t2),
        ("slack", "C1:100.1", t2),
        ("slack", "C1:100.2", t3),
    ]
    for idx, (src, eid, upd) in enumerate(specs):
        put(s, eid, f"msg {eid}", conv="c1", name="c1", kind="private" if src == "qqdb" else "dm",
            actor="u1", actor_name="Quinn Li", ts=f"2026-12-10T08:0{idx}:00+00:00", source=src)
        s.db.execute("update events set first_seen=?, updated_at=? where source=? and id=?", (t1, upd, src, eid))
    s.db.commit()

    # 1. 时间边界：updated_after == t1 为严格大于，不包含 m-1；支持非 UTC 时区偏移
    assert [e["id"] for e in feed.events(s.db, "qq,slack", updated_after=t1)] == ["m-2", "m-3", "C1:100.1", "C1:100.2"]
    assert [e["id"] for e in feed.events(s.db, "qq,slack", updated_after="2026-12-10T17:00:00+08:00")] == [
        "m-2", "m-3", "C1:100.1", "C1:100.2"
    ]
    assert feed.events(s.db, "qq,slack", updated_after=t3) == []

    # 2. 三元组游标 (updated_at, source, id) 逐页续读（limit=2，含 id 自带冒号的 Slack 事件）
    cursor_ts = "2026-12-10T08:59:59+00:00"
    cursor_key = None
    collected = []
    while True:
        page = feed.events(s.db, "qq,slack", updated_after=cursor_ts, updated_after_key=cursor_key, limit=2)
        if not page:
            break
        collected.extend((e["source"], e["id"]) for e in page)
        if len(page) < 2:
            break
        cursor_ts = page[-1]["updated_at"]
        cursor_key = f"{page[-1]['source']}:{page[-1]['id']}"
    assert collected == [(src, eid) for src, eid, _ in specs]

    # 3. 幂等重复读：同一游标重复调用结果完全一致
    again = feed.events(s.db, "qq,slack", updated_after=t2, updated_after_key="qqdb:m-2", limit=10)
    assert [(e["source"], e["id"]) for e in again] == [("qqdb", "m-3"), ("slack", "C1:100.1"), ("slack", "C1:100.2")]
    assert feed.events(s.db, "qq,slack", updated_after=t2, updated_after_key="qqdb:m-2", limit=10) == again

    # 4. 非法参数与非法组合全部返回退出码 2（不搜空、不整库返回）
    invalid_cases = [
        (["events", "--source", "qq", "--updated-after", t1, "--newest-first"], "newest_first"),
        (["events", "--source", "qq", "--updated-after", ""], "updated_after"),
        (["events", "--source", "qq", "--updated-after", "   "], "updated_after"),
        (["events", "--source", "qq", "--updated-after", "not-a-timestamp"], "updated_after"),
        (["events", "--source", "qq", "--updated-after-key", ""], "updated_after_key"),
        (["events", "--source", "qq", "--updated-after-key", "qqdb:m-1"], "updated_after_key"),
        (["events", "--source", "qq", "--updated-after", t1, "--updated-after-key", ""], "updated_after_key"),
        (["events", "--source", "qq", "--updated-after", t1, "--updated-after-key", "   "], "updated_after_key"),
        (["events", "--source", "qq", "--updated-after", t1, "--updated-after-key", "badkey"], "updated_after_key"),
        (["events", "--source", "qq", "--updated-after", t1, "--updated-after-key", "qqdb:"], "updated_after_key"),
        (["events", "--source", "qq", "--updated-after", t1, "--updated-after-key", ":m-1"], "updated_after_key"),
    ]
    for argv, expected_msg in invalid_cases:
        assert main(argv) == 2, f"expected rc=2 for {argv}"
        captured = capsys.readouterr()
        assert captured.out == ""
        assert expected_msg in captured.err

    # 5. 旧命令倒序（--newest-first 不带 --updated-after）行为不受影响
    assert main(["events", "--source", "qq,slack", "--newest-first", "--limit", "2"]) in (0, None)
    newest = json.loads(capsys.readouterr().out)
    assert [e["id"] for e in newest] == ["C1:100.2", "C1:100.1"]


def test_events_updated_after_same_timestamp_over_1000_rows_no_loss_no_dup(memlog_env):
    """同 updated_at 超过 LIMIT_MAX（1000 条）时，按 (updated_at, source, id) 完整游标分页不漏不重。"""
    s = Store()
    same_u = "2026-12-10T10:00:00+00:00"
    total = 1050
    rows = [
        ("qqdb", f"bulk-{i:04d}", "2026-12-10T09:00:00+00:00", None, "quinn", "quinn", "private",
         "u1", "Quinn Li", 0, f"msg {i}", None, "poll", 1.0, "[]", "[]", "{}", f"h-{i}", 1,
         same_u, same_u, "quinn", None)
        for i in range(total)
    ]
    s.db.executemany(
        "insert into events(source, id, ts, ts_end, conv_id, conv_name, conv_kind, actor_id, actor_name, is_me, "
        "text, thread_id, capture, confidence, attachments, refs, extra, content_hash, version, first_seen, "
        "updated_at, unit_id, person_id) values (?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)",
        rows,
    )
    s.db.commit()

    cursor_ts = "2026-12-10T09:59:59+00:00"
    cursor_key = None
    got_keys = []
    pages = 0
    while True:
        batch = feed.events(s.db, "qq", updated_after=cursor_ts, updated_after_key=cursor_key, limit=1000)
        if not batch:
            break
        pages += 1
        got_keys.extend((e["source"], e["id"]) for e in batch)
        if len(batch) < 1000:
            break
        cursor_ts = batch[-1]["updated_at"]
        cursor_key = f"{batch[-1]['source']}:{batch[-1]['id']}"

    assert pages == 2
    assert len(got_keys) == total
    assert len(set(got_keys)) == total
    assert got_keys == [("qqdb", f"bulk-{i:04d}") for i in range(total)]


