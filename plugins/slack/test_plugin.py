import importlib.util
import json
import sys
import time
from datetime import datetime, timedelta, timezone
from pathlib import Path

HERE = Path(__file__).parent
sys.path.insert(0, str(HERE))
spec = importlib.util.spec_from_file_location("slack_plugin", HERE / "plugin.py")
sp = importlib.util.module_from_spec(spec)
spec.loader.exec_module(sp)

NAMES = {"U1": "Rowan Park", "U2": "Kai Xu"}


def _slack_with_names():
    s = sp.Slack("t", "c", users=dict(NAMES))
    return s


def test_channel_message_in_thread():
    c = {"id": "C9", "name": "team-chat", "is_private": False}
    m = {"ts": "1792462580.000100", "thread_ts": "1792462000.000001", "user": "U2", "text": "<@U1> 发 UAT 吗"}
    e = sp.to_event(m, c, me="U1", team="Acme", name_of=_slack_with_names().name, reasons={"mention"},
                    team_id="T01ACME")
    assert e["id"] == "C9:1792462580.000100"
    assert e["conversation"] == {"id": "C9", "name": "team-chat", "kind": "public"}
    assert e["thread_id"] == "C9:1792462000.000001"
    assert e["text"] == "@Rowan Park 发 UAT 吗"
    assert e["actor"] == {"id": "U2", "name": "Kai Xu", "is_me": False}
    assert e["extra"]["reasons"] == ["mention"]
    assert e["extra"]["team_id"] == "T01ACME"


def test_dm_and_bot():
    c = {"id": "D1", "is_im": True, "user": "U2"}
    m = {"ts": "1.0", "bot_id": "B1", "username": "Jira", "text": "x"}
    e = sp.to_event(m, c, me="U1", team="Acme", name_of=_slack_with_names().name, reasons={"dm"})
    assert e["conversation"]["name"] == "dm:Kai Xu" and e["conversation"]["kind"] == "dm"
    assert e["actor"]["name"] == "Jira" and e["extra"]["is_bot"] is True
    assert e["thread_id"] is None


def test_conversation_of_does_not_need_users_info(tmp_path, monkeypatch):
    """列名单不能为几百个私聊逐个调 users.info：没有缓存就用 id。"""
    monkeypatch.setenv("MEMLOG_SCOPE_FILE", str(tmp_path / "empty.json"))
    (tmp_path / "empty.json").write_text("{}")
    s = _slack_with_names()
    called = []
    s.api = lambda method, **kw: called.append(method) or {}
    conv = sp.conversation_of({"id": "D9", "is_im": True, "user": "U404"}, s.name)
    assert conv == {"id": "D9", "name": "dm:U404", "kind": "dm"}
    assert called == []


def test_load_scopes(tmp_path, monkeypatch):
    f = tmp_path / "scope.json"
    f.write_text(json.dumps({"C1": "all", "C2": "related", "C3": "off", "C4": "weird"}))
    assert sp.load_scopes(str(f)) == {"C1": "all", "C2": "related"}
    assert sp.load_scopes(str(tmp_path / "missing.json")) == {}
    (tmp_path / "bad.json").write_text("{not json")
    assert sp.load_scopes(str(tmp_path / "bad.json")) == {}


def test_lookback_only_on_first_run():
    since = datetime(2026, 10, 20, tzinfo=timezone.utc)
    assert sp.history_start(since, first_run=True) == since - timedelta(days=sp.THREAD_LOOKBACK_DAYS)
    assert sp.history_start(since, first_run=False) == since


def test_watched_threads_pruned_after_lookback():
    now = 1_800_000_000.0
    watched = {"C1:1.0": now - 3600, "C2:2.0": now - 8 * 86400}
    pruned = sp.prune_watched(watched, now)
    assert set(pruned) == {"C1:1.0"}
    assert pruned["C1:1.0"] == {"at": now - 3600, "checked": 0.0, "mine": True, "replies": 1}


def test_throttle_is_per_method():
    clock = {"t": 100.0}
    slept = []
    th = sp.Throttle(now=lambda: clock["t"],
                     sleep=lambda s: (slept.append(round(s, 2)), clock.__setitem__("t", clock["t"] + s)))
    th.wait("conversations.history")
    th.wait("users.info")                 # 不同接口，不用等
    th.wait("conversations.history")      # 同一接口，补足间隔
    assert slept == [sp.Throttle.DEFAULT_GAP]


def test_backfill_days_override_cursor():
    started = datetime(2026, 10, 21, tzinfo=timezone.utc)
    cursor = {"last_run": "2026-10-20T00:00:00+00:00"}
    assert sp.since_for(started, cursor, 11) == started - timedelta(days=11)
    assert sp.since_for(started, cursor) == datetime.fromisoformat(cursor["last_run"]) - timedelta(hours=1)
    assert sp.since_for(started, None) == started - timedelta(hours=24)


def test_configured_backfill_days_does_not_widen_the_incremental_window(tmp_path, monkeypatch):
    # 安装时选「近 3 个月」写进 config.toml：历史由 backfill 按会话分批补，增量轮的窗口不变
    # （整轮回填 90 天会跑满超时，一条都存不下）
    monkeypatch.setenv("MEMLOG_STATE_DIR", str(tmp_path / "state"))
    (tmp_path / "config.toml").write_text("[slack]\nbackfill_days = 90\n")
    started = datetime(2026, 10, 21, tzinfo=timezone.utc)
    assert sp.configured_backfill_days() == 90
    assert sp.since_for(started, None) == started - timedelta(hours=24)
    (tmp_path / "config.toml").write_text("[slack]\nbackfill_days = \"很多\"\n")
    assert sp.configured_backfill_days() == 0
    (tmp_path / "config.toml").write_text("")
    assert sp.configured_backfill_days() == 0


class HistorySlack:
    """conversations.history 按 latest / oldest 从新往旧分页（每页 `page` 条），和真接口一样带 has_more。"""

    def __init__(self, history, replies=None, page=2, broken=()):
        self.history, self.replies, self.page, self.broken = history, replies or {}, page, set(broken)
        self.calls = []

    def api(self, method, **kw):
        self.calls.append((method, kw["channel"]))
        if kw["channel"] in self.broken:
            return {"ok": False, "error": "channel_not_found"}
        if method == "conversations.replies":
            return {"ok": True, "messages": self.replies.get((kw["channel"], kw["ts"]), [])}
        inside = sorted((m for m in self.history.get(kw["channel"], [])
                         if float(kw["oldest"]) < float(m["ts"]) < float(kw["latest"])),
                        key=lambda m: -float(m["ts"]))
        return {"ok": True, "messages": inside[:self.page], "has_more": len(inside) > self.page}

    def name(self, uid):
        return NAMES.get(uid)


def _backfilled(capsys):
    return [json.loads(line)["event"] for line in capsys.readouterr().out.splitlines()]


def test_backfill_pages_back_through_history_and_resumes_next_round(capsys):
    started = datetime(2026, 10, 21, tzinfo=timezone.utc)
    day = lambda n: started - timedelta(days=n)
    convs = {"C-all": {"id": "C-all", "name": "team-chat"}, "C-rel": {"id": "C-rel", "name": "alerts"},
             "D1": {"id": "D1", "is_im": True, "user": "U2"}}
    scopes = {"C-all": "all", "C-rel": "related", "D1": "related", "C-gone": "all"}
    parent = {**_msg(day(3), text="带回复的"), "reply_count": 1}
    parent["thread_ts"] = parent["ts"]
    reply = {**_msg(day(2), text="回复"), "thread_ts": parent["ts"]}
    history = {"C-all": [_msg(day(1), text="一"), parent, _msg(day(20), text="三"), _msg(day(40), text="窗口外")],
               "C-rel": [_msg(day(2), text="告警")],
               "D1": [_msg(day(5), text="私聊")]}
    replies = {("C-all", parent["ts"]): [parent, reply]}
    slack = HistorySlack(history, replies)
    state, seen = {}, set()

    # 第一轮：翻完第一页就到点了，进度记下来
    ticks = iter([0, 100])
    n = sp.backfill(slack, "U1", "Acme", convs, scopes, state, 30, started, deadline=50, seen=seen,
                    clock=lambda: next(ticks))
    first = _backfilled(capsys)
    assert n == 3 and [e["text"] for e in first] == ["一", "带回复的", "回复"]
    assert first[2]["thread_id"] == f"C-all:{parent['ts']}" and first[2]["extra"]["reasons"] == ["all", "thread"]
    assert state == {"C-all": {"pos": parent["ts"]}}

    # 第二轮：从记下的位置接着翻，30 天以外的不要；私聊也补；「与我相关」的频道不翻历史
    n = sp.backfill(slack, "U1", "Acme", convs, scopes, state, 30, started, deadline=50, seen=seen,
                    clock=lambda: 0)
    assert [e["text"] for e in _backfilled(capsys)] == ["三", "私聊"] and n == 2
    assert state == {"C-all": {"done": 30}, "D1": {"done": 30}}
    assert "C-rel" not in {cid for _, cid in slack.calls}

    # 补完了：下一轮一次请求都不发；把天数调大，就按新的天数重新翻
    slack.calls.clear()
    assert sp.backfill(slack, "U1", "Acme", convs, scopes, state, 30, started, 50, seen, clock=lambda: 0) == 0
    assert slack.calls == []
    sp.backfill(slack, "U1", "Acme", convs, scopes, state, 60, started, 50, set(), clock=lambda: 0)
    assert "窗口外" in [e["text"] for e in _backfilled(capsys)] and state["C-all"] == {"done": 60}


def test_backfill_gives_up_on_a_conversation_it_cannot_read(capsys):
    started = datetime(2026, 10, 21, tzinfo=timezone.utc)
    convs = {"C1": {"id": "C1", "name": "left-channel"}}
    slack = HistorySlack({}, broken={"C1"})
    state = {}
    for _ in range(3):
        sp.backfill(slack, "U1", "Acme", convs, {"C1": "all"}, state, 30, started, 50, set(), clock=lambda: 0)
    assert state == {"C1": {"done": 30}} and len(slack.calls) == 3
    assert _backfilled(capsys) == []


# ── collect：按 scope 只拉选中的会话 ──────────────────────────────────────

def _msg(ts, user="U2", text="hi"):
    return {"ts": f"{ts.timestamp():.6f}", "user": user, "text": text}


class FakeSlack:
    def __init__(self, history=None, replies=None, search_results=None, probe_history=None):
        self.history = history or {}
        self.probe_history = probe_history if probe_history is not None else self.history
        self.replies = replies or {}
        self.search_results = search_results or {}   # {"mention"|"mine"|"thread_hint": [搜索命中]}
        self.users = {}
        self.searches = []
        self.history_calls = []
        self.probe_calls = []
        self.reply_calls = []

    def paged(self, method, key, **kw):
        assert method == "conversations.history"
        self.history_calls.append(kw["channel"])
        yield from self.history.get(kw["channel"], [])

    def api(self, method, **kw):
        if method == "conversations.replies":
            self.reply_calls.append((kw["channel"], kw["ts"]))
            return {"ok": True, "messages": self.replies.get((kw["channel"], kw["ts"]), [])}
        if method == "conversations.history" and "oldest" not in kw:
            self.probe_calls.append(kw["channel"])
            return {"ok": True, "messages": self.probe_history.get(kw["channel"], [])[:kw.get("limit", 200)]}
        return {"ok": True, "messages": []}

    def search(self, q, max_pages=10):
        self.searches.append((q, max_pages))
        key = "mine" if q.startswith("from:") else ("thread_hint" if q.startswith("is:thread") else "mention")
        return iter(self.search_results.get(key, []))

    def name(self, uid):
        return self.users.get(uid)


def _hit(cid, ts, user="U2", text="hi", name="dev"):
    return {**_msg(ts, user=user, text=text), "channel": {"id": cid, "name": name, "is_private": False}}


def test_collect_scopes_all_related_dm_and_unselected():
    since = datetime.now(timezone.utc) - timedelta(hours=1)
    convs = {
        "C-all": {"id": "C-all", "name": "random", "is_private": False},
        "C-rel": {"id": "C-rel", "name": "dev", "is_private": False},
        "C-dm": {"id": "C-dm", "is_im": True, "user": "U2"},
        "C-off": {"id": "C-off", "name": "noise", "is_private": False},
    }
    scopes = {"C-all": "all", "C-rel": "related", "C-dm": "related"}
    history = {
        "C-all": [_msg(since + timedelta(minutes=5), text="随便聊"),
                  _msg(since + timedelta(minutes=10), text="另一条")],
        "C-rel": [_msg(since + timedelta(minutes=5), text="跟我无关")],
        "C-dm": [_msg(since + timedelta(minutes=8), text="私聊内容")],
    }
    t = lambda m: f"{(since + timedelta(minutes=m)).timestamp():.6f}"
    search_results = {
        "mention": [_hit("C-rel", since + timedelta(minutes=6), text="<@U1> 看下"),
                    _hit("C-off", since + timedelta(minutes=9), text="<@U1> 噪声频道里 @ 我", name="noise"),
                    _hit("C-rel", since - timedelta(minutes=30), text="<@U1> 太旧")],
        "mine": [_hit("C-rel", since + timedelta(minutes=7), user="U1", text="我发的"),
                 _hit("C-off", since + timedelta(minutes=11), user="U1", text="没勾选频道里我发的", name="noise")],
    }
    slack = FakeSlack(history=history, search_results=search_results)
    scanned = set()
    watched = {}
    hits = sp.collect(slack, "U1", since, first_run=False, watched=watched, scanned=scanned,
                      convs=convs, scopes=scopes)
    got = {(cid, ts): reasons for (cid, ts), (c, m, reasons) in hits.items()}
    assert sorted(slack.history_calls) == ["C-all", "C-dm"]       # related 频道不翻历史，没勾选的更不翻（并发拉，顺序不定）
    assert got[("C-all", t(5))] == {"all"} and got[("C-all", t(10))] == {"all"}
    assert got[("C-rel", t(6))] == {"mention"}
    assert got[("C-rel", t(7))] == {"mine"}
    assert ("C-rel", t(5)) not in got                              # 无关消息不采
    assert got[("C-dm", t(8))] == {"dm"}
    assert got[("C-off", t(9))] == {"mention"}                     # 没勾选频道里 @我：输出，由核心决定留不留
    assert ("C-off", t(11)) not in got                             # 没勾选频道里我发的：不输出
    assert len(slack.searches) == 3                                # mention + mine + is:thread（有 all 频道时）
    assert set(watched) == {f"C-rel:{t(6)}", f"C-rel:{t(7)}", f"C-dm:{t(8)}"}  # related + DM 候选都进追踪表


def test_mpim_name_and_dm_name_cache(tmp_path, monkeypatch):
    assert sp.mpim_name("mpdm-danawu--rowanpark--owenzhang-1") == "danawu, rowanpark, owenzhang"
    assert sp.mpim_name("weird") == "weird"
    assert sp.name_kind({"id": "G1", "is_mpim": True, "name": "mpdm-a--b-1"}, None) == ("a, b", "group-dm")
    monkeypatch.setenv("MEMLOG_STATE_DIR", str(tmp_path))
    assert sp.load_users_cache() == {}
    s = sp.Slack("t", "c", users={})
    looked = []
    s.api = lambda method, **kw: looked.append(kw["user"]) or {"user": {"profile": {"real_name": "Dana " + kw["user"]}}}
    convs = {f"D{i}": {"id": f"D{i}", "is_im": True, "user": f"U{i}"} for i in range(5)}
    assert sp.warm_dm_names(s, convs, limit=3) == 3 and looked == ["U0", "U1", "U2"]   # 每轮有上限
    sp.save_users_cache(s.users)
    assert sp.load_users_cache() == {"U0": "Dana U0", "U1": "Dana U1", "U2": "Dana U2"}
    s2 = sp.Slack("t", "c", users=sp.load_users_cache())
    assert sp.conversation_of(convs["D1"], s2.name)["name"] == "dm:Dana U1"           # 下一轮直接用缓存


def test_run_reports_all_conversations(tmp_path, monkeypatch, capsys):
    scope = tmp_path / "scope.json"
    scope.write_text(json.dumps({"C1": "all"}))
    monkeypatch.setenv("MEMLOG_SCOPE_FILE", str(scope))
    monkeypatch.setenv("MEMLOG_CURSOR", "null")
    channels = [{"id": "C1", "name": "general", "is_private": False},
                {"id": "C2", "name": "random", "is_private": False},
                {"id": "D1", "is_im": True, "user": "U2"}]

    class FakeClient:
        def __init__(self, *a, **kw):
            self.users = {"U2": "Kai Xu"}

        def api(self, method, **kw):
            if method == "auth.test":
                return {"user_id": "U1", "team": "Acme"}
            return {"ok": True, "messages": []}

        def paged(self, method, key, **kw):
            if method == "users.conversations":
                yield from channels
                return
            yield from []

        def name(self, uid):
            return self.users.get(uid)

        def search(self, q, max_pages=10):
            return iter(())

    monkeypatch.setattr(sp, "Slack", FakeClient)
    monkeypatch.setattr(sp, "d_cookie", lambda: "xoxd")
    monkeypatch.setattr(sp, "workspace_tokens", lambda cookie, only=None: ["xoxp"])
    sp.run()
    msgs = [json.loads(x) for x in capsys.readouterr().out.splitlines()]
    convs = {m["conversation"]["id"]: m["conversation"] for m in msgs if m["type"] == "conversation"}
    assert convs["C1"]["name"] == "general" and convs["C1"]["kind"] == "public"
    assert convs["C2"]["name"] == "random"              # 没选中的也必须出现在列表里
    assert convs["D1"] == {"id": "D1", "name": "dm:Kai Xu", "kind": "dm"}
    assert msgs[-1]["type"] == "cursor"


def test_network_error_reports_cleanly_without_cursor(monkeypatch, capsys):
    import urllib.error

    import pytest

    def offline(*a, **kw):
        raise urllib.error.URLError("nodename nor servname provided")

    monkeypatch.setattr(sp, "d_cookie", lambda: "xoxd-test")
    monkeypatch.setattr(sp, "workspace_tokens", offline)
    with pytest.raises(SystemExit) as exc:
        sp.main()
    assert exc.value.code == 1
    out = [json.loads(x) for x in capsys.readouterr().out.splitlines()]
    assert [m["type"] for m in out] == ["error"]
    assert "网络" in out[0]["message"]


def test_name_lookup_emits_identity(capsys):
    s = sp.Slack("t", "c", throttle=None)
    s.api = lambda method, **kw: {"user": {"profile": {"display_name": "Rowan Park", "email": "u@x.com"}}} \
        if kw["user"] == "U1" else {"user": {"name": "datadog", "profile": {}}}
    assert s.name("U1") == "Rowan Park" and s.name("U1") == "Rowan Park" and s.name("B1") == "datadog"
    out = [json.loads(line) for line in capsys.readouterr().out.splitlines()]
    assert out == [{"type": "identity", "actor_id": "U1", "name": "Rowan Park", "email": "u@x.com"}]


def test_throttle_never_sleeps_negative():
    """2026-10-22 线上：两次 now() 之间跨过 gap，sleep(负数) 抛 ValueError。"""
    calls = {"n": 0}

    def now():
        calls["n"] += 1
        return 100.0 + 0.3 * calls["n"]      # 两次 wait 之间不足 gap：第二次要等

    slept = []
    th = sp.Throttle(now=now, sleep=lambda s: slept.append(s))
    th.wait("conversations.history")         # 第一次没有 prev
    th.wait("conversations.history")         # 现在每次 wait 只取一次时间，等待时长不会是负数
    assert all(s >= 0 for s in slept) and slept


def test_collect_incremental_does_not_look_back_seven_days():
    """迁移后 159 个频道：all 档每轮拉 7 天会跑满 900 秒超时。增量轮只从 since 附近拉。"""
    since = datetime.now(timezone.utc) - timedelta(hours=1)
    convs = {"C-all": {"id": "C-all", "name": "random", "is_private": False}}
    scopes = {"C-all": "all"}
    seen = []

    class Fake:
        def paged(self, method, key, **kw):
            seen.append(kw.get("oldest"))
            yield from []

        def api(self, method, **kw):
            return {"ok": True, "messages": []}

        def search(self, q, max_pages=10):
            return iter(())

        def name(self, uid):
            return self.users.get(uid) if hasattr(self, "users") else None

    sp.collect(Fake(), "U1", since, first_run=False, watched={}, scanned=set(),
               convs=convs, scopes=scopes)
    assert seen and float(seen[0]) >= (since - timedelta(minutes=1)).timestamp()


def test_collect_skips_conversations_quiet_since_last_run():
    """users.counts 说最后一条消息早于 since 的会话不拉历史；没拿到时间的照常拉（宁可多拉）。"""
    since = datetime.now(timezone.utc) - timedelta(hours=1)
    convs = {
        "D-quiet": {"id": "D-quiet", "is_im": True, "user": "U2"},
        "D-new": {"id": "D-new", "is_im": True, "user": "U3"},
        "D-unknown": {"id": "D-unknown", "is_im": True, "user": "U4"},
        "C-quiet": {"id": "C-quiet", "name": "ops", "is_private": True},
    }
    scopes = {cid: "all" for cid in convs}
    latest = {"D-quiet": (since - timedelta(days=3)).timestamp(),
              "D-new": (since + timedelta(minutes=5)).timestamp(),
              "C-quiet": (since - timedelta(hours=2)).timestamp()}
    history = {"D-new": [_msg(since + timedelta(minutes=5), text="新消息")]}
    slack = FakeSlack(history=history)
    skipped = set()
    hits = sp.collect(slack, "U1", since, first_run=False, watched={}, scanned=set(),
                      convs=convs, scopes=scopes, latest=latest, skipped=skipped)
    assert sorted(slack.history_calls) == ["D-new", "D-unknown"]
    assert skipped == {"D-quiet", "C-quiet"}
    assert any(cid == "D-new" for cid, _ in hits)


def test_quick_round_only_pulls_conversations_known_to_have_news():
    """快速轮（get_unread 现查）：只拉 users.counts 说有新消息的会话，不搜索、不跟 thread。"""
    since = datetime.now(timezone.utc) - timedelta(hours=1)
    convs = {
        "D-new": {"id": "D-new", "is_im": True, "user": "U3"},
        "D-quiet": {"id": "D-quiet", "is_im": True, "user": "U2"},
        "D-unknown": {"id": "D-unknown", "is_im": True, "user": "U4"},
        "C-new": {"id": "C-new", "name": "team-chat", "is_private": False},
        "C-related": {"id": "C-related", "name": "alerts", "is_private": False},
    }
    scopes = {"D-new": "all", "D-quiet": "all", "D-unknown": "all", "C-new": "all", "C-related": "related"}
    fresh = (since + timedelta(minutes=5)).timestamp()
    latest = {"D-new": fresh, "C-new": fresh, "C-related": fresh, "D-quiet": (since - timedelta(days=3)).timestamp()}
    history = {"D-new": [_msg(since + timedelta(minutes=5), text="私聊新消息")],
               "C-new": [_msg(since + timedelta(minutes=5), text="频道新消息")]}
    slack = FakeSlack(history=history)
    watched = {"C-related:1.0": time.time()}
    hits = sp.collect(slack, "U1", since, first_run=False, watched=watched, scanned=set(),
                      convs=convs, scopes=scopes, latest=latest, quick=True)
    assert sorted(slack.history_calls) == ["C-new", "D-new"]
    assert sorted(cid for cid, _ in hits) == ["C-new", "D-new"]
    assert slack.searches == []


def test_first_run_never_skips():
    since = datetime.now(timezone.utc) - timedelta(hours=1)
    convs = {"D-quiet": {"id": "D-quiet", "is_im": True, "user": "U2"}}
    slack = FakeSlack()
    sp.collect(slack, "U1", since, first_run=True, watched={}, scanned=set(), convs=convs,
               scopes={"D-quiet": "all"}, latest={"D-quiet": (since - timedelta(days=3)).timestamp()})
    assert slack.history_calls == ["D-quiet"]


def test_latest_by_conversation_keeps_only_real_timestamps():
    class Fake:
        def api(self, method, **kw):
            assert method == "users.counts"
            return {"ok": True,
                    "channels": [{"id": "C1", "latest": "1792693570.534289"}, {"id": "C2", "latest": "0000000000.000000"}],
                    "ims": [{"id": "D1", "latest": "1757584813.505899"}, {"id": "D2"}],
                    "mpims": [{"id": "G1", "latest": None}]}
    assert sp.latest_by_conversation(Fake()) == {"C1": 1792693570.534289, "D1": 1757584813.505899}

    class Broken:
        def api(self, method, **kw):
            return {"ok": False, "error": "team_is_restricted"}
    assert sp.latest_by_conversation(Broken()) == {}


def test_read_state_from_counts():
    """已读位置给核心算未读：时间和事件 ts 同一种写法；没有已读位置的会话不收。"""
    counts = {"ok": True,
              "channels": [{"id": "C1", "last_read": "1792462000.000001", "latest": "1792462580.000100",
                            "has_unreads": True, "mention_count": 2},
                           {"id": "C2", "last_read": "1792462580.000100", "latest": "1792462580.000100",
                            "has_unreads": False, "mention_count": 0},
                           {"id": "C3", "last_read": "0000000000.000000", "latest": "1792462580.000100",
                            "has_unreads": True}],
              "ims": [{"id": "D1", "last_read": "1792462000.000001", "latest": "1792462580.000100",
                       "has_unreads": True, "dm_count": 1}],
              "mpims": [{"id": "G1", "last_read": "1792462000.000001", "latest": "1792462580.000100",
                         "unread_count": 0, "mention_count": 0},
                        {"id": "G2", "last_read": "1792462000.000001", "latest": "1792462580.000100"}]}
    read = sp.read_state(counts)
    assert sorted(read) == ["C1", "C2", "D1", "G1", "G2"]
    assert read["C1"] == {"last_read": "2026-10-20T02:06:40.000001+00:00", "has_unread": True, "mentions": 2}
    # 和事件的 ts 同一种写法：读到的那条消息本身不能算未读
    event = sp.to_event({"ts": "1792462000.000001", "user": "U2", "text": "x"}, {"id": "C1", "name": "c"},
                        me="U1", team="W", name_of=_slack_with_names().name, reasons=set())
    assert event["ts"] == read["C1"]["last_read"]
    assert [read[c]["has_unread"] for c in ("C2", "D1", "G1", "G2")] == [False, True, False, True]
    assert sp.read_state({}) == {}


def test_merge_read_state_keeps_the_furthest_read():
    into = {"D1": {"last_read": "2026-10-18T22:06:40+00:00", "has_unread": True, "mentions": 0}}
    sp.merge_read_state(into, {"D1": {"last_read": "2026-10-18T23:00:00+00:00", "has_unread": False, "mentions": 0},
                               "C1": {"last_read": "2026-10-18T21:00:00+00:00", "has_unread": True, "mentions": 1}})
    assert into["D1"]["last_read"] == "2026-10-18T23:00:00+00:00" and into["D1"]["has_unread"] is False
    assert into["C1"]["mentions"] == 1
    sp.merge_read_state(into, {"D1": {"last_read": "2026-10-18T22:00:00+00:00", "has_unread": True, "mentions": 0}})
    assert into["D1"]["last_read"] == "2026-10-18T23:00:00+00:00"


def test_call_stats_summary_and_live_slow_log(capsys):
    clock = iter([0.0, 100.0])
    stats = sp.CallStats(clock=lambda: next(clock))
    stats.record("conversations.history", 1.2, 0.3)
    stats.record("conversations.history", 1.2, 6.0)
    stats.record("search.messages", 3.0, 0.5)
    assert "慢调用 conversations.history 6.0s" in capsys.readouterr().err
    line = stats.summary(skipped=40)
    assert line.startswith("[slack] 本轮 100s skipped=40")
    assert "conversations.history 2次 等2s 网络6s" in line
    assert "('conversations.history', 6.0)" in line


# ── 限流 ──────────────────────────────────────────────────────────────────────

import io            # noqa: E402
import urllib.error  # noqa: E402

import slack_api     # noqa: E402


def _http_429(retry_after=None):
    headers = {"Retry-After": str(retry_after)} if retry_after is not None else {}
    return urllib.error.HTTPError("https://slack.com/api/x", 429, "Too Many Requests", headers, io.BytesIO(b""))


class _Resp(io.BytesIO):
    def __enter__(self):
        return self

    def __exit__(self, *a):
        return False


def _urlopen(responses):
    """按顺序返回 / 抛出 responses 里的东西。"""
    it = iter(responses)

    def fake(req, timeout=None):
        x = next(it)
        if isinstance(x, Exception):
            raise x
        return _Resp(json.dumps(x).encode())
    return fake


def test_call_retries_http_429_after_retry_after(capsys):
    slept = []
    r = slack_api.call("conversations.history", "t", "c", channel="C1",
                       _urlopen=_urlopen([_http_429(7), {"ok": True, "messages": []}]), _sleep=slept.append)
    assert r == {"ok": True, "messages": []}
    assert slept == [7]
    assert "限流 conversations.history，等 7s" in capsys.readouterr().err


def test_call_retries_body_ratelimited_and_caps_retry_after():
    slept = []
    r = slack_api.call("x", "t", "c", _urlopen=_urlopen([{"ok": False, "error": "ratelimited"}, _http_429(9999),
                                                         {"ok": True}]), _sleep=slept.append)
    assert r == {"ok": True}
    assert slept == [slack_api.DEFAULT_RETRY_AFTER, slack_api.MAX_RETRY_AFTER]


def test_call_gives_up_after_retries_and_other_http_errors_raise():
    import pytest
    with pytest.raises(slack_api.RateLimited):
        slack_api.call("x", "t", "c", _urlopen=_urlopen([_http_429(1)] * 10), _sleep=lambda s: None)
    err = urllib.error.HTTPError("u", 500, "boom", {}, io.BytesIO(b""))
    with pytest.raises(urllib.error.HTTPError):
        slack_api.call("x", "t", "c", _urlopen=_urlopen([err]), _sleep=lambda s: None)


def test_rate_limited_run_reports_error_without_cursor(monkeypatch, capsys):
    def boom():
        raise slack_api.RateLimited("conversations.history 连续 6 次被限流")
    monkeypatch.setattr(sp, "run", boom)
    import pytest
    with pytest.raises(SystemExit):
        sp.main()
    out = [json.loads(x) for x in capsys.readouterr().out.splitlines()]
    assert out == [{"type": "error", "message": "Slack 限流：conversations.history 连续 6 次被限流"}]


# ── 并发与 workspace 过滤 ─────────────────────────────────────────────────────

def test_throttle_shared_across_threads_keeps_rate():
    """多线程同时要同一接口：预订的时间槽依次相隔 gap，总速率不超。"""
    import threading as th_mod
    clock = {"t": 0.0}
    slots = []
    lock = th_mod.Lock()
    throttle = sp.Throttle(now=lambda: clock["t"], sleep=lambda s: (lock.acquire(), slots.append(s), lock.release()))
    workers = [th_mod.Thread(target=throttle.wait, args=("conversations.history",)) for _ in range(5)]
    for w in workers:
        w.start()
    for w in workers:
        w.join()
    gap = sp.Throttle.DEFAULT_GAP
    assert sorted(round(x, 6) for x in slots) == [round(gap * k, 6) for k in range(1, 5)]


def test_fetch_all_keeps_order_and_raises():
    import pytest
    assert sp.fetch_all(lambda x: x * 2, [3, 1, 2], workers=3) == [6, 2, 4]

    def boom(x):
        if x == 2:
            raise ConnectionError("down")
        return x
    with pytest.raises(ConnectionError):
        sp.fetch_all(boom, [1, 2, 3], workers=3)


def test_workspace_filter_matches_name_id_or_domain():
    assert slack_api.wanted(None, "Acme")
    assert slack_api.wanted({"acme"}, "Acme", "T0DDDDDDD04", "acme-corp")
    assert slack_api.wanted({"acme-corp"}, "Acme", "T0DDDDDDD04", "acme-corp")
    assert not slack_api.wanted({"acme"}, "Acme Announcements", "T0AAAAAAA01", "acme-announcements")
    assert not slack_api.wanted({"acme"}, "atlas agent", "T0BBBBBBB02", "atlasagent")


def test_configured_workspaces_env_then_config(tmp_path, monkeypatch):
    state = tmp_path / "state"
    state.mkdir()
    monkeypatch.setenv("MEMLOG_STATE_DIR", str(state))
    monkeypatch.delenv("MEMLOG_SLACK_WORKSPACES", raising=False)
    assert sp.configured_workspaces() is None
    (tmp_path / "config.toml").write_text('[slack]\nworkspaces = ["Acme"]\n')
    assert sp.configured_workspaces() == ["Acme"]
    monkeypatch.setenv("MEMLOG_SLACK_WORKSPACES", "Acme, atlas agent")
    assert sp.configured_workspaces() == ["Acme", "atlas agent"]


def test_no_matching_workspace_is_config_error_not_auth_alert(monkeypatch, capsys):
    import pytest
    monkeypatch.setenv("MEMLOG_CURSOR", "null")
    monkeypatch.setattr(sp, "d_cookie", lambda: "xoxd")

    def none(cookie, only=None):
        raise slack_api.NoWorkspace("没有 workspace 符合配置 ['wondr']")
    monkeypatch.setattr(sp, "workspace_tokens", none)
    with pytest.raises(SystemExit):
        sp.run()
    out = [json.loads(x) for x in capsys.readouterr().out.splitlines()]
    assert [m["type"] for m in out] == ["error"]               # 没有 auth 提醒
    assert "[slack] workspaces" in out[0]["message"]


def test_collect_fetches_watched_threads_while_pulling_history():
    # 三段串行时一轮 50 秒：已知要跟的 thread 和搜索要和拉历史同时跑（拉历史时等不到 replies 就失败）
    import threading
    since = datetime.now(timezone.utc) - timedelta(hours=1)
    convs = {"C-all": {"id": "C-all", "name": "random", "is_private": False},
             "C-rel": {"id": "C-rel", "name": "dev", "is_private": False}}
    old = f"{(since - timedelta(days=1)).timestamp():.6f}"
    reply = _msg(since + timedelta(minutes=3), text="旧 thread 的新回复")
    replied = threading.Event()

    class Slow(FakeSlack):
        def paged(self, method, key, **kw):
            assert replied.wait(5), "拉历史时 watched thread 没有同时在拉"
            yield from super().paged(method, key, **kw)

        def api(self, method, **kw):
            if method == "conversations.replies":
                replied.set()
            return super().api(method, **kw)

    slack = Slow(history={"C-all": [_msg(since + timedelta(minutes=5), text="频道消息")]},
                 replies={("C-rel", old): [reply]})
    watched = {f"C-rel:{old}": time.time()}
    hits = sp.collect(slack, "U1", since, first_run=False, watched=watched, scanned=set(),
                      convs=convs, scopes={"C-all": "all", "C-rel": "related"})
    got = {(cid, ts): reasons for (cid, ts), (c, m, reasons) in hits.items()}
    assert got[("C-rel", reply["ts"])] == {"watched", "thread"}
    assert any(cid == "C-all" for cid, _ in got)


# ── 上下文（2026-10-30）─────────────────────────────────────────────────────

def test_readable_rewrites_groups_and_here():
    name_of = _slack_with_names().name
    assert sp.readable("<!subteam^S0EEEEEEE05|@prj-oncall> 看下", name_of) == "@prj-oncall 看下"
    assert sp.readable("<!subteam^S0EEEEEEE05> 看下", name_of) == "@S0EEEEEEE05 看下"
    assert sp.readable("<!here> <!channel|@channel> <@U1>", name_of) == "@here @channel @Rowan Park"


class ContextSlack(FakeSlack):
    """conversations.history 带 oldest/latest 时按时间窗返回（上下文用）；记录每次 api 调用。"""
    def __init__(self, window=None, **kw):
        super().__init__(**kw)
        self.window = window or {}
        self.calls = []

    def api(self, method, **kw):
        self.calls.append((method, kw.get("channel"), kw.get("ts")))
        if method == "conversations.history":
            if "oldest" in kw and "latest" in kw:
                lo, hi = float(kw["oldest"]), float(kw["latest"])
                return {"ok": True, "messages": [m for m in self.window.get(kw["channel"], [])
                                                 if lo <= float(m["ts"]) <= hi]}
            return {"ok": True, "messages": self.probe_history.get(kw["channel"], [])[:kw.get("limit", 200)]}
        return super().api(method, **kw)


def _ctx_of(hits):
    return {key: m.get("_context_of") for key, (c, m, why) in hits.items() if m.get("_context_of")}


def test_context_for_mention_in_unselected_channel_thread_and_window():
    since = datetime.now(timezone.utc) - timedelta(hours=1)
    t = lambda minutes: since + timedelta(minutes=minutes)
    ts = lambda minutes: f"{t(minutes).timestamp():.6f}"
    convs = {"C-off": {"id": "C-off", "name": "app-support", "is_private": False}}
    in_thread = {**_hit("C-off", t(10), text="<@U1> 这个订单怎么回事", name="app-support"),
                 "permalink": f"https://x/archives/C-off/p1?thread_ts={ts(5)}"}
    alone = _hit("C-off", t(40), text="<@U1> 再看个", name="app-support")
    replies = {("C-off", ts(5)): [_msg(t(5), text="原帖"), _msg(t(10), text="<@U1> 这个订单怎么回事"),
                                  _msg(t(12), text="补充截图"), _msg(t(14), user="U1", text="我看下哈")]}
    window = {"C-off": [_msg(t(40) - timedelta(minutes=i)) for i in range(1, 30)]       # 前 29 条
              + [_msg(t(40) + timedelta(minutes=i)) for i in range(1, 4)]               # 后 3 条
              + [_msg(t(40) - timedelta(hours=3))]}                                      # 超出 2 小时
    slack = ContextSlack(window=window, replies=replies, search_results={"mention": [in_thread, alone]})
    todo = []
    hits = sp.collect(slack, "U1", since, first_run=False, watched={}, scanned=set(),
                      convs=convs, scopes={}, context_todo=todo)
    ctx = _ctx_of(hits)
    assert ctx[("C-off", ts(5))] == f"C-off:{ts(10)}" and ctx[("C-off", ts(12))] == f"C-off:{ts(10)}"
    assert ctx[("C-off", ts(14))] == f"C-off:{ts(10)}"                                # 我自己的回复也跟着锚点留下
    assert ("C-off", ts(10)) not in ctx and ("C-off", ts(40)) not in ctx             # 锚点自己不是上下文
    around = [k for k, a in ctx.items() if a == f"C-off:{ts(40)}"]
    assert len(around) == sp.CONTEXT_EACH + 3                                         # 前 20 + 后 3，2 小时外的不要
    assert todo == []


def test_context_in_related_channel_marks_fetched_thread_and_skips_all_and_dm():
    since = datetime.now(timezone.utc) - timedelta(hours=1)
    t = lambda minutes: since + timedelta(minutes=minutes)
    ts = lambda minutes: f"{t(minutes).timestamp():.6f}"
    convs = {"C-rel": {"id": "C-rel", "name": "team-ops", "is_private": False},
             "C-all": {"id": "C-all", "name": "team-chat", "is_private": True},
             "D1": {"id": "D1", "is_im": True, "user": "U2"}}
    scopes = {"C-rel": "related", "C-all": "all", "D1": "all"}
    at = {**_hit("C-rel", t(10), text="<@U1> 怎么配"), "permalink": f"https://x/p?thread_ts={ts(5)}"}
    replies = {("C-rel", ts(5)): [_msg(t(5), text="原帖"), _msg(t(10), text="<@U1> 怎么配"),
                                  _msg(t(15), text="别人的回复")]}
    history = {"C-all": [_msg(t(20), text="<@U1> 全部频道")], "D1": [_msg(t(25), text="私聊")]}
    slack = ContextSlack(history=history, replies=replies, search_results={"mention": [at]})
    hits = sp.collect(slack, "U1", since, first_run=False, watched={}, scanned=set(),
                      convs=convs, scopes=scopes, context_todo=[])
    assert _ctx_of(hits) == {("C-rel", ts(5)): f"C-rel:{ts(10)}", ("C-rel", ts(15)): f"C-rel:{ts(10)}"}
    assert [c for c in slack.calls if c[0] == "conversations.replies"] == [("conversations.replies", "C-rel", ts(5))]


def test_context_budget_carries_over_and_stale_requests_drop():
    since = datetime.now(timezone.utc) - timedelta(hours=1)
    t = lambda minutes: since + timedelta(minutes=minutes)
    convs = {"C-off": {"id": "C-off", "name": "alerts-errors", "is_private": True}}
    mentions = [_hit("C-off", t(i), text="<@U1> 告警", name="alerts-errors") for i in range(1, 6)]
    old = {"channel": {"id": "C-off"}, "ts": f"{time.time() - 8 * 86400:.6f}", "tts": "x",
           "anchor": "C-off:old", "kind": "window"}
    slack = ContextSlack(search_results={"mention": mentions})
    todo = [old]
    sp.add_context(slack, "U1", {}, {}, convs, set(), {}, todo, budget=0)
    assert todo == []                                                                  # 超过 7 天：丢
    hits = sp.collect(slack, "U1", since, first_run=False, watched={}, scanned=set(),
                      convs=convs, scopes={}, context_todo=todo)
    assert len(hits) == 5
    sent = [c for c in slack.calls if c[0] in ("conversations.replies", "conversations.history")]
    # 每个命中先试 thread（1 次）再拉前后（1 次）：5 个命中共 10 次，没超上限
    assert len(sent) == 10 and todo == []
    slack2 = ContextSlack(search_results={"mention": mentions})
    todo2 = []
    sp.add_context(slack2, "U1", {(("C-off", m["ts"])): (convs["C-off"], m, {"mention"}) for m in mentions},
                   {}, convs, set(), {}, todo2, budget=3)
    assert len(slack2.calls) == 3 and len(todo2) == 4                                  # 剩下的留到下一轮
    slack3 = ContextSlack()
    sp.add_context(slack3, "U1", {}, {}, convs, set(), {}, todo2, budget=30)
    assert todo2 == [] and len(slack3.calls) >= 4                                      # 下一轮接着拉完


def test_alert_text_comes_from_attachments():
    c = {"id": "C1", "name": "alerts-errors", "is_private": True}
    m = {"ts": "1.0", "bot_id": "B1", "username": "acme_prod_alert", "text": "",
         "attachments": [{"title": "ERROR", "text": "*internal-order-service*\naction: api:put:/v2/order"},
                         {"fallback": "第二段"}]}
    e = sp.to_event(m, c, me="U1", team="Acme", name_of=_slack_with_names().name, reasons={"context"})
    assert e["text"] == "ERROR\n*internal-order-service*\naction: api:put:/v2/order\n第二段"
    m2 = {"ts": "2.0", "user": "U2", "text": "正文优先", "attachments": [{"text": "链接预览"}]}
    assert sp.to_event(m2, c, me="U1", team="Acme", name_of=_slack_with_names().name,
                       reasons=set())["text"] == "正文优先"


def test_call_retries_truncated_response_then_reports_network_error(capsys):
    import http.client
    cut = lambda: http.client.IncompleteRead(b"{", 100)
    slept = []
    r = slack_api.call("users.counts", "t", "c", _urlopen=_urlopen([cut(), {"ok": True}]), _sleep=slept.append)
    assert r == {"ok": True} and slept == [slack_api.TRUNCATED_WAIT]
    assert "users.counts 响应传到一半断开" in capsys.readouterr().err
    try:
        slack_api.call("users.counts", "t", "c", _urlopen=_urlopen([cut(), cut(), cut()]), _sleep=slept.append)
    except ConnectionError as e:          # 插件按断网处理：报一条错误、不推进游标
        assert "连续 3 次" in str(e)
    else:
        raise AssertionError("应抛 ConnectionError")
    assert isinstance(ConnectionError(), sp.NETWORK_ERRORS)


# ---- token 缓存（取一次要 9.5 秒，2026-11-04）----

def _tok_env(tmp_path, monkeypatch):
    monkeypatch.setenv("MEMLOG_STATE_DIR", str(tmp_path / "state"))
    return Path(tmp_path / "state" / "slack" / "tokens.json")


def test_tokens_fetched_once_then_cached_with_private_permissions(tmp_path, monkeypatch):
    path = _tok_env(tmp_path, monkeypatch)
    fetched = []
    monkeypatch.setattr(sp, "workspace_tokens", lambda cookie, only=None: fetched.append(1) or ["xoxc-1"])
    monkeypatch.setattr(sp, "call", lambda m, t, c, **kw: {"ok": True})
    assert sp.get_tokens("ck", ["Acme"]) == ["xoxc-1"]
    assert sp.get_tokens("ck", ["Acme"]) == ["xoxc-1"]
    assert len(fetched) == 1                               # 第二次用缓存，不再抓网页
    assert oct(path.stat().st_mode & 0o777) == "0o600"
    assert "ck" not in path.read_text()                    # cookie 不落盘


def test_stale_cached_token_is_refetched_and_overwritten(tmp_path, monkeypatch):
    path = _tok_env(tmp_path, monkeypatch)
    sp.store_tokens(None, ["old"])
    monkeypatch.setattr(sp, "call", lambda m, t, c, **kw: {"ok": t != "old", "error": "invalid_auth"})
    monkeypatch.setattr(sp, "workspace_tokens", lambda cookie, only=None: ["new"])
    assert sp.get_tokens("ck", None) == ["new"]
    assert json.loads(path.read_text())["tokens"] == ["new"]


def test_cache_dropped_when_workspace_config_changes_and_when_unset(tmp_path, monkeypatch):
    _tok_env(tmp_path, monkeypatch)
    sp.store_tokens(["Acme"], ["t1"])
    assert sp.load_cached_tokens(["Acme"]) == ["t1"]
    assert sp.load_cached_tokens(["Other"]) is None        # 配置的 workspace 变了
    monkeypatch.delenv("MEMLOG_STATE_DIR")
    assert sp.load_cached_tokens(["Acme"]) is None       # 没有 state 目录（测试）就不缓存


def test_network_error_while_validating_keeps_the_cache(tmp_path, monkeypatch):
    import pytest
    path = _tok_env(tmp_path, monkeypatch)
    sp.store_tokens(None, ["t1"])

    def offline(*a, **kw):
        raise urllib.error.URLError("offline")
    monkeypatch.setattr(sp, "call", offline)
    monkeypatch.setattr(sp, "workspace_tokens", lambda *a, **kw: pytest.fail("断网不该重取 token"))
    with pytest.raises(urllib.error.URLError):
        sp.get_tokens("ck", None)
    assert json.loads(path.read_text())["tokens"] == ["t1"]


def test_files_are_marked_in_text():
    # 11-04：只发截图的消息原来存成空正文，秘书当成机器人卡片跳过了；多图逐张展示以对齐 attachments 与原图路径
    m = {"ts": "1.0", "user": "U2", "text": "",
         "files": [{"id": "F1", "mimetype": "image/png", "name": "a.png", "original_w": 800, "original_h": 600},
                   {"id": "F2", "mimetype": "image/jpeg", "original_w": 800, "original_h": 600},
                   {"mimetype": "application/pdf", "name": "spec.pdf"}, {"mode": "tombstone"}]}
    assert sp.file_marks(m) == "[图片]\n[图片]\n[文件 spec.pdf]"
    ev = sp.to_event(m, {"id": "D1", "is_im": True, "user": "U2"}, "U1", "Acme", lambda u: "Kai", set())
    assert ev["text"] == "[图片]\n[图片]\n[文件 spec.pdf]"
    assert len(ev["attachments"]) == 2
    assert ev["attachments"][0]["file_id"] == "F1" and ev["attachments"][0]["type"] == "image"
    ev = sp.to_event({**m, "text": "看下这个", "files": m["files"][:1]}, {"id": "D1", "is_im": True, "user": "U2"},
                     "U1", "Acme", lambda u: "Kai", set())
    assert ev["text"] == "看下这个\n[图片]"


# ── Thread 采集机制（B + C + D，2026-12-16）──────────────────────────────────

def test_all_channel_my_parent_gets_late_reply_without_mention():
    """验收 1：all 频道 T0 发 0 回复父消息 → T1 采走推进游标 → T2(>since) 他人在 thread 回复且不 @我 → T3 必须采到。"""
    t0 = datetime(2026, 12, 14, 7, 7, tzinfo=timezone.utc)
    t1 = t0 + timedelta(minutes=4)
    t2 = t0 + timedelta(hours=2)
    t3 = t2 + timedelta(minutes=15)
    convs = {"C-all": {"id": "C-all", "name": "team-chat", "is_private": False}}
    scopes = {"C-all": "all"}
    parent = _msg(t0, user="U1", text="PR 可以直接合吗")
    reply = {**_msg(t2, user="U2", text="没问题直接合"), "thread_ts": parent["ts"]}

    watched, probed = {}, {}
    # T1：采走 0 回复的父消息，写入 watched 候选
    slack1 = FakeSlack(history={"C-all": [parent]}, probe_history={"C-all": [parent]})
    sp.collect(slack1, "U1", t1 - timedelta(hours=1), first_run=False, watched=watched,
               scanned=set(), convs=convs, scopes=scopes, probed=probed, now=t1.timestamp())
    assert f"C-all:{parent['ts']}" in watched
    assert watched[f"C-all:{parent['ts']}"]["replies"] == 0

    # T3：since = t3 - 1h，父消息已超出 since，conversations.history 看不到它，但 watched 主动拉出回复
    since3 = t3 - timedelta(hours=1)
    slack3 = FakeSlack(history={"C-all": []}, probe_history={"C-all": []},
                       replies={("C-all", parent["ts"]): [parent, reply]})
    hits3 = sp.collect(slack3, "U1", since3, first_run=False, watched=watched,
                       scanned=set(), convs=convs, scopes=scopes, probed=probed, now=t3.timestamp())
    assert ("C-all", reply["ts"]) in hits3
    assert "thread" in hits3[("C-all", reply["ts"])][2]
    assert watched[f"C-all:{parent['ts']}"]["replies"] == 1


def test_all_channel_others_old_parent_discovered_by_probe_and_search():
    """验收 2：all 频道他人发的旧父消息（超出 since）后续有他人回复，单页探针和 is:thread 搜索都能采到。"""
    t0 = datetime(2026, 12, 14, 5, 0, tzinfo=timezone.utc)
    t_reply = t0 + timedelta(hours=3)
    t_run = t_reply + timedelta(minutes=10)
    since = t_run - timedelta(hours=1)
    convs = {"C-all": {"id": "C-all", "name": "team-chat", "is_private": False}}
    scopes = {"C-all": "all"}

    # 路径 1：单页探针发现最近 50 条里的旧父消息 latest_reply 更新
    parent = {**_msg(t0, user="U2", text="别人发起的讨论"), "reply_count": 1, "latest_reply": f"{t_reply.timestamp():.6f}"}
    reply = {**_msg(t_reply, user="U3", text="别人的回复"), "thread_ts": parent["ts"]}
    watched = {}
    slack = FakeSlack(history={"C-all": []}, probe_history={"C-all": [parent]},
                      replies={("C-all", parent["ts"]): [parent, reply]})
    hits = sp.collect(slack, "U1", since, first_run=False, watched=watched,
                      scanned=set(), convs=convs, scopes=scopes, probed={}, now=t_run.timestamp())
    assert ("C-all", reply["ts"]) in hits
    assert f"C-all:{parent['ts']}" in watched

    # 路径 2：超老父消息不在探针 50 条里，靠 is:thread 搜索（1 页）兜底发现
    ancient_ts = f"{(t0 - timedelta(days=30)).timestamp():.6f}"
    ancient_parent = {"ts": ancient_ts, "user": "U2", "text": "上个月的旧帖"}
    ancient_reply = {**_msg(t_reply, user="U3", text="挖坟回复"), "thread_ts": ancient_ts}
    hint = {**_hit("C-all", t_reply, user="U3", text="挖坟回复", name="team-chat"),
            "permalink": f"https://x/archives/C-all/p1?thread_ts={ancient_ts}"}
    watched2 = {}
    slack2 = FakeSlack(history={"C-all": []}, probe_history={"C-all": []},
                       search_results={"thread_hint": [hint]},
                       replies={("C-all", ancient_ts): [ancient_parent, ancient_reply]})
    hits2 = sp.collect(slack2, "U1", since, first_run=False, watched=watched2,
                       scanned=set(), convs=convs, scopes=scopes, probed={}, now=t_run.timestamp())
    assert ("C-all", ancient_reply["ts"]) in hits2
    assert f"C-all:{ancient_ts}" in watched2
    assert any(q.startswith("is:thread") and pages == 1 for q, pages in slack2.searches)


def test_quiet_all_channel_skipped_by_counts_still_checks_watched_and_probes():
    """验收 3：all 频道超过 2 小时无新主消息（users.counts.latest < since），watched 和冷却探针仍能抓到新回复。"""
    t0 = datetime(2026, 12, 14, 5, 0, tzinfo=timezone.utc)
    t_reply = t0 + timedelta(hours=3)
    t_run = t_reply + timedelta(minutes=10)
    since = t_run - timedelta(hours=1)
    convs = {"C-quiet": {"id": "C-quiet", "name": "ops", "is_private": False}}
    scopes = {"C-quiet": "all"}
    latest = {"C-quiet": (since - timedelta(hours=2)).timestamp()}

    # 场景 A：已在 watched 里的旧 thread 不受 skipped 影响
    parent = _msg(t0, user="U1", text="旧帖")
    reply = {**_msg(t_reply, user="U2", text="安静频道里的新回复"), "thread_ts": parent["ts"]}
    watched = {f"C-quiet:{parent['ts']}": {"at": t0.timestamp(), "checked": 0.0, "mine": True, "replies": 0}}
    probed = {"C-quiet": t_run.timestamp() - 60}       # 刚探过，本轮不重复探
    skipped = set()
    slack = FakeSlack(replies={("C-quiet", parent["ts"]): [parent, reply]})
    hits = sp.collect(slack, "U1", since, first_run=False, watched=watched, scanned=set(),
                      convs=convs, scopes=scopes, latest=latest, skipped=skipped,
                      probed=probed, now=t_run.timestamp())
    assert skipped == {"C-quiet"}
    assert slack.history_calls == []
    assert slack.probe_calls == []
    assert ("C-quiet", reply["ts"]) in hits

    # 场景 B：冷却时间到了（>= PROBE_INTERVAL），即使 skipped 也会做 1 次单页探针发现他人旧 thread
    parent2 = {**_msg(t0, user="U2", text="他人旧帖"), "reply_count": 1, "latest_reply": f"{t_reply.timestamp():.6f}"}
    reply2 = {**_msg(t_reply, user="U3", text="安静频道探针抓到的回复"), "thread_ts": parent2["ts"]}
    probed2 = {"C-quiet": t_run.timestamp() - sp.PROBE_INTERVAL - 10}
    slack2 = FakeSlack(probe_history={"C-quiet": [parent2]},
                       replies={("C-quiet", parent2["ts"]): [parent2, reply2]})
    hits2 = sp.collect(slack2, "U1", since, first_run=False, watched={}, scanned=set(),
                       convs=convs, scopes=scopes, latest=latest, skipped=set(),
                       probed=probed2, now=t_run.timestamp())
    assert slack2.probe_calls == ["C-quiet"]
    assert ("C-quiet", reply2["ts"]) in hits2


def test_dm_and_group_dm_late_thread_reply_collected():
    """验收 4：DM / Group DM 对 2 小时前的消息开 thread 回复（即使主时间线无新消息），必须采到。"""
    t0 = datetime(2026, 12, 14, 6, 0, tzinfo=timezone.utc)
    t1 = t0 + timedelta(minutes=5)
    t2 = t0 + timedelta(hours=2)
    t3 = t2 + timedelta(minutes=10)
    convs = {
        "D1": {"id": "D1", "is_im": True, "user": "U2"},
        "G1": {"id": "G1", "is_mpim": True, "name": "mpdm-a--b-1"},
    }
    scopes = {"D1": "all", "G1": "related"}
    dm_parent = _msg(t0, user="U2", text="私聊原消息")
    mpim_parent = _msg(t0, user="U2", text="群私聊原消息")
    dm_reply = {**_msg(t2, user="U2", text="私聊 thread 回复"), "thread_ts": dm_parent["ts"]}
    mpim_reply = {**_msg(t2, user="U3", text="群私聊 thread 回复"), "thread_ts": mpim_parent["ts"]}

    watched = {}
    # T1 采走父消息，两者均进入 watched 候选
    slack1 = FakeSlack(history={"D1": [dm_parent], "G1": [mpim_parent]})
    sp.collect(slack1, "U1", t1 - timedelta(hours=1), first_run=False, watched=watched,
               scanned=set(), convs=convs, scopes=scopes, now=t1.timestamp())
    assert {f"D1:{dm_parent['ts']}", f"G1:{mpim_parent['ts']}"} <= set(watched)

    # T3：users.counts.latest 仍停在 t0（< since），主消息跳过，但 watched 仍拉回两边的 thread 回复
    since3 = t3 - timedelta(hours=1)
    latest3 = {"D1": t0.timestamp(), "G1": t0.timestamp()}
    slack3 = FakeSlack(replies={("D1", dm_parent["ts"]): [dm_parent, dm_reply],
                                ("G1", mpim_parent["ts"]): [mpim_parent, mpim_reply]})
    hits3 = sp.collect(slack3, "U1", since3, first_run=False, watched=watched,
                       scanned=set(), convs=convs, scopes=scopes, latest=latest3, now=t3.timestamp())
    assert ("D1", dm_reply["ts"]) in hits3
    assert ("G1", mpim_reply["ts"]) in hits3


def test_high_volume_alert_channel_skips_redundant_probe_and_watched_tiers_cap():
    """性能与配额安全：高噪音频道满页新消息不发额外探针；watched 分级衰减与单轮上限生效。"""
    now = 1_800_000_000.0
    since = datetime.fromtimestamp(now - 3600, timezone.utc)
    convs = {"C-alert": {"id": "C-alert", "name": "alerts", "is_private": True}}
    scopes = {"C-alert": "all"}
    # 满 PROBE_LIMIT 条告警消息（无回复、非我发）：不进 watched，也不触发额外探针
    alerts = [_msg(since + timedelta(seconds=i), user="B1", text=f"alert {i}") for i in range(sp.PROBE_LIMIT)]
    watched = {}
    slack = FakeSlack(history={"C-alert": alerts})
    sp.collect(slack, "U1", since, first_run=False, watched=watched, scanned=set(),
               convs=convs, scopes=scopes, now=now)
    assert slack.probe_calls == []
    assert watched == {}

    # 分级衰减：24h 内每轮查；1–3 天 1h 内不重复查；3–7 天 4h 内不重复查；0 回复候选超过 48h 淘汰
    w = {
        "C-alert:1": {"at": now - 1000, "checked": now - 60, "mine": True, "replies": 1},      # 24h 内：到期
        "C-alert:2": {"at": now - 2 * 86400, "checked": now - 600, "mine": True, "replies": 1},  # 2 天前刚查过：跳过
        "C-alert:3": {"at": now - 2 * 86400, "checked": now - 4000, "mine": False, "replies": 1},  # 2 天前 >1h 未查：到期
        "C-alert:4": {"at": now - 5 * 86400, "checked": now - 7200, "mine": False, "replies": 1},  # 5 天前 2h 前查过：跳过
        "C-alert:5": {"at": now - 50 * 3600, "checked": 0.0, "mine": True, "replies": 0},      # 0 回复超 48h：淘汰
    }
    pruned = sp.prune_watched(w, now)
    assert "C-alert:5" not in pruned
    due = sp.due_watched(pruned, now, scopes, convs, set(), limit=10)
    assert due == [("C-alert", "1"), ("C-alert", "3")]


def test_fetch_replies_paginates_long_threads():
    """超过 200 条回复的长 thread 自动翻页，不截断末尾新回复。"""
    pages = [
        {"ok": True, "messages": [{"ts": "1.0"}, {"ts": "2.0"}], "has_more": True,
         "response_metadata": {"next_cursor": "p2"}},
        {"ok": True, "messages": [{"ts": "3.0"}], "has_more": False, "response_metadata": {}},
    ]
    calls = []

    class PagedSlack:
        def api(self, method, **kw):
            calls.append(kw.get("cursor", ""))
            return pages[len(calls) - 1]

    r = sp.fetch_replies(PagedSlack(), "C1", "1.0")
    assert r["ok"] and [m["ts"] for m in r["messages"]] == ["1.0", "2.0", "3.0"]
    assert calls == ["", "p2"]


def test_catchup_window_chunks_multi_day_sleep_without_skipping():
    """多天休眠后按固定时间块逐步追赶，每块只推进游标到块末，不跳过也不重复漏采。"""
    t0 = datetime(2026, 12, 10, 0, 0, tzinfo=timezone.utc)
    started = t0 + timedelta(days=3)
    cursor = {"last_run": t0.isoformat()}

    # 第 1 块：t0 - 1h .. t0 + 24h，more=True
    s1, e1, m1 = sp.catchup_window(started, cursor, max_hours=24)
    assert s1 == t0 - timedelta(hours=1)
    assert e1 == t0 + timedelta(hours=24)
    assert m1 is True

    # 第 2 块：从 e1 接着追
    s2, e2, m2 = sp.catchup_window(started, {"last_run": e1.isoformat()}, max_hours=24)
    assert s2 == e1 - timedelta(hours=1)
    assert e2 == t0 + timedelta(hours=48)
    assert m2 is True

    # 第 3 块：到达 started，more=False
    s3, e3, m3 = sp.catchup_window(started, {"last_run": e2.isoformat()}, max_hours=24)
    assert s3 == e2 - timedelta(hours=1)
    assert e3 == started
    assert m3 is False


def test_collect_passes_latest_bound_during_chunked_catchup():
    """分块追赶时 conversations.history 传入 latest 上界，避免单块拉满多天消息。"""
    t0 = datetime(2026, 12, 10, 0, 0, tzinfo=timezone.utc)
    until = t0 + timedelta(hours=24)
    seen_params = []

    class BoundSlack(FakeSlack):
        def paged(self, method, key, **kw):
            seen_params.append((method, kw))
            yield from []

    convs = {"C1": {"id": "C1", "name": "general", "is_private": False}}
    sp.collect(BoundSlack(), "U1", t0, first_run=False, watched={}, scanned=set(),
               convs=convs, scopes={"C1": "all"}, until=until)
    hist_calls = [kw for m, kw in seen_params if m == "conversations.history"]
    assert len(hist_calls) == 1
    assert hist_calls[0]["latest"] == f"{until.timestamp():.6f}"


def test_quick_poll_over_24h_caps_window_and_never_advances_cursor(monkeypatch, capsys):
    """休眠超过 24h 时手动快速轮只拉最近 24h 且不输出游标，后续完整轮仍从原游标分块补采。"""
    t0 = datetime(2026, 12, 10, 0, 0, tzinfo=timezone.utc)
    now_dt = t0 + timedelta(days=3)
    captured = {}

    class FixedDateTime(datetime):
        @classmethod
        def now(cls, tz=None):
            return now_dt

    def fake_collect_all(tokens, cookie, started, since, *args, **kwargs):
        captured["since"] = since
        captured["quick"] = kwargs.get("quick")
        captured["partial"] = kwargs.get("partial")
        captured["cursor_end"] = kwargs.get("cursor_end")

    monkeypatch.setattr(sp, "datetime", FixedDateTime)
    monkeypatch.setattr(sp, "d_cookie", lambda: "cookie")
    monkeypatch.setattr(sp, "configured_workspaces", lambda: None)
    monkeypatch.setattr(sp, "load_cached_tokens", lambda only: ["tok"])
    monkeypatch.setattr(sp, "load_scopes", lambda: {"C1": "all"})
    monkeypatch.setattr(sp, "_collect_all", fake_collect_all)
    monkeypatch.setenv("MEMLOG_CURSOR", json.dumps({"last_run": t0.isoformat()}))
    monkeypatch.setenv("MEMLOG_QUICK", "1")

    sp.run()
    out = [json.loads(x) for x in capsys.readouterr().out.splitlines() if x.strip()]
    assert not any(m.get("type") == "cursor" for m in out)
    assert captured["quick"] is True
    assert captured["partial"] is False
    assert captured["since"] == now_dt - timedelta(hours=sp.MAX_CATCHUP_HOURS)

    # 原游标未被推进，后续正常完整轮仍从 t0 开始分块补采
    s1, e1, m1 = sp.catchup_window(now_dt, {"last_run": t0.isoformat()})
    assert s1 == t0 - timedelta(hours=1)
    assert e1 == t0 + timedelta(hours=sp.MAX_CATCHUP_HOURS)
    assert m1 is True



