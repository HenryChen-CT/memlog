import json
from datetime import datetime, timezone

from memlog import paths
from memlog.events import parse_event
from memlog.events import Event
from memlog.people import (candidate_hint, known_people, link, pending, person_name, resolve, suggest,
                           unlinked)
from memlog.store import Store


def ev(id, source, actor, conv="后端群", kind="group", actor_id=None, text="x",
       ts="2026-10-20T02:00:00+00:00", bot=False):
    return Event(id=id, source=source, conversation={"id": conv, "name": conv, "kind": kind}, ts=ts,
                 actor={"id": actor_id or actor, "name": actor}, text=text, extra={"is_bot": True} if bot else {})


def ids(s, person):
    from memlog.filters import event_where
    where, args = event_where(person=person)
    return {r[0] for r in s.db.execute(f"select id from events where {where}", args)}


def test_slack_and_jira_accounts_get_a_person_automatically(memlog_env):
    s = Store()
    s.upsert(ev("s1", "slack", "Quinn Li", conv="C1", kind="private", actor_id="U1"))
    s.upsert(ev("q1", "qqdb", "quinn", actor_id="u_quinn"))
    pid = s.db.execute("select person_id from events where id='s1'").fetchone()[0]
    assert person_name(s.db, pid) == "Quinn Li"
    assert s.db.execute("select person_id from events where id='q1'").fetchone()[0] is None   # QQ 要确认


def test_suggests_by_given_name_once(memlog_env):
    s = Store()
    s.upsert(ev("s1", "slack", "Quinn Li", conv="C1", kind="private", actor_id="U1"))
    s.upsert(ev("q1", "qqdb", "quinn", actor_id="u_quinn"))
    s.upsert(ev("q2", "qqdb", "先森，你几分？", actor_id="u_x"))
    assert {(p["nickname"], p["target"]) for p in suggest(s.db)} == {("quinn", "Quinn Li")}
    assert suggest(s.db) == []                       # 已经建议过的不重复
    assert [c["actor_id"] for c in pending(s.db)] == ["u_quinn"]
    assert [c["actor_id"] for c in unlinked(s.db)] == ["u_x"]


def test_ambiguous_nickname_is_not_suggested(memlog_env):
    s = Store()
    s.upsert(ev("s1", "slack", "Quinn Li", conv="C1", kind="private", actor_id="U1"))
    s.upsert(ev("s2", "slack", "Quinn Ho", conv="C1", kind="private", actor_id="U2"))
    s.upsert(ev("q1", "qqdb", "quinn", actor_id="u_quinn"))
    assert suggest(s.db) == []


def test_link_is_by_account_so_new_chats_and_nicknames_follow(memlog_env):
    # 2026-11-05：以前按（来源, 会话, 昵称）记，新群要重新确认；同一个 uid 换了群名片要确认两次
    s = Store()
    s.upsert(ev("s1", "slack", "Owen Zhao", conv="C1", kind="public", actor_id="U1", text="template 同步"))
    s.upsert(ev("q1", "qqdb", "Owen", conv="群A", actor_id="u_owen", text="template 同步 A"))
    assert link(s.db, "qqdb", "u_owen", "owen zhao") == "Owen Zhao"
    s.upsert(ev("q2", "qqdb", "路人甲", conv="群B", actor_id="u_owen", text="template 同步 B"))   # 新群、新名片
    assert ids(s, "Owen Zhao") == {"s1", "q1", "q2"}
    assert ids(s, "路人甲") == {"s1", "q1", "q2"}


def test_reject_removes_from_person_and_stops_suggesting(memlog_env):
    s = Store()
    s.upsert(ev("s1", "slack", "Quinn Li", conv="C1", kind="private", actor_id="U1"))
    s.upsert(ev("q1", "qqdb", "quinn", actor_id="u_quinn"))
    link(s.db, "qqdb", "u_quinn", "Quinn Li")
    assert ids(s, "Quinn Li") == {"s1", "q1"}
    link(s.db, "qqdb", "u_quinn", None)
    assert ids(s, "Quinn Li") == {"s1"}
    assert suggest(s.db) == [] and pending(s.db) == [] and unlinked(s.db) == []


def test_lookup_answers_who_an_account_is_for_other_programs(memlog_env):
    from memlog.people import lookup
    s = Store()
    s.upsert(ev("s1", "slack", "Quinn Li", conv="C1", kind="private", actor_id="U1"))
    s.upsert(ev("q1", "qqdb", "quinn", actor_id="u_quinn"))
    s.upsert(ev("q2", "qqdb", "路人", actor_id="u_x"))
    assert lookup(s.db, "qq", "u_quinn")["status"] == "unknown"             # 还没建议、没确认
    suggest(s.db)
    assert lookup(s.db, "qq", "u_quinn") == {"person_id": None, "name": None, "status": "suggested",
                                             "accounts": [], "suggested": "Quinn Li"}
    link(s.db, "qqdb", "u_quinn", "Quinn Li")
    got = lookup(s.db, "qq", "u_quinn")                                      # 别的程序叫 qq，memlog 里是 qqdb
    assert (got["name"], got["status"]) == ("Quinn Li", "confirmed")
    assert {(a["source"], a["actor_id"]) for a in got["accounts"]} == {("slack", "U1"), ("qqdb", "u_quinn")}
    assert lookup(s.db, "slack", "U1")["person_id"] == got["person_id"]
    link(s.db, "qqdb", "u_x", None)
    assert lookup(s.db, "qqdb", "u_x")["status"] == "rejected"


def test_link_to_someone_without_slack_creates_a_person(memlog_env):
    s = Store()
    s.upsert(ev("q1", "qqdb", "YI", actor_id="u_yi"))
    s.upsert(ev("q2", "qqdb", "yi", conv="群B", actor_id="u_yi2"))
    link(s.db, "qqdb", "u_yi", "Yi Zhang")
    link(s.db, "qqdb", "u_yi2", "yi zhang")
    assert ids(s, "Yi Zhang") == {"q1", "q2"}
    assert len(resolve(s.db, "Yi Zhang")) == 1


def jev(id, source, actor_id, name, conv="C1", kind="private"):
    return Event(id=id, source=source, conversation={"id": conv, "name": conv, "kind": kind},
                 ts="2026-10-20T02:00:00+00:00", actor={"id": actor_id, "name": name}, text="x")


def merged(s):
    # 同一人：Slack 叫 Rowan Park，Jira 叫 Rowan Pak；Kai Li / Kai Xu 邮箱不同，是两个人
    s.upsert(jev("s1", "slack", "U1", "Rowan Park"))
    s.upsert(jev("j1", "jira", "acc1", "Rowan Pak", conv="PRJ-1", kind="ticket"))
    s.upsert(jev("s2", "slack", "U2", "Kai Xu"))
    s.upsert(jev("j2", "jira", "acc2", "Kai Li", conv="PRJ-1", kind="ticket"))
    s.upsert_identity("slack", "U1", "Rowan Park", "Rowan.Park@example.com")
    s.upsert_identity("jira", "acc1", "Rowan Pak", " rowan.park@EXAMPLE.com ")
    s.upsert_identity("slack", "U2", "Kai Xu", "kai.xu@example.com")
    s.upsert_identity("jira", "acc2", "Kai Li", "kai.li@example.com")


def test_identity_keeps_only_email_hash(memlog_env):
    s = Store()
    merged(s)
    rows = [tuple(r) for r in s.db.execute("select * from identities")]
    assert len(rows) == 4 and not any("@" in str(v) for r in rows for v in r)


def test_person_filter_spans_sources_by_email(memlog_env):
    s = Store()
    merged(s)
    assert ids(s, "Rowan Pak") == {"s1", "j1"}
    assert ids(s, "Rowan Park") == {"s1", "j1"}
    assert ids(s, "rowan") == {"s1", "j1"}
    assert ids(s, "Kai Li") == {"j2"}           # 完全相同的名字优先，不把 Kai Xu 也带上


def test_identity_reported_before_any_message(memlog_env):
    s = Store()
    s.upsert_identity("jira", "acc1", "Rowan Pak", "rowan.park@example.com")
    s.upsert_identity("slack", "U1", "Rowan Park", "rowan.park@example.com")
    s.upsert(jev("j1", "jira", "acc1", "Rowan Pak", conv="PRJ-1", kind="ticket"))
    s.upsert(jev("s1", "slack", "U1", "Rowan Park"))
    assert ids(s, "Rowan Pak") == {"s1", "j1"}
    assert s.db.execute("select count(*) from persons").fetchone()[0] == 1


def test_known_people_merges_by_email_preferring_slack_name(memlog_env):
    s = Store()
    merged(s)
    assert set(known_people(s.db).values()) == {"Rowan Park", "Kai Xu", "Kai Li"}


def projects(*keys):
    f = paths.meta_file("jira", "projects")
    f.parent.mkdir(parents=True, exist_ok=True)
    f.write_text(json.dumps(list(keys)), encoding="utf-8")


def test_bots_are_not_targets_and_shared_tickets_count(memlog_env):
    # 2026-10-23：机器人被当成候选人（Iris → Standup Bot）；名字不像时靠共同 ticket
    projects("PRJ")
    s = Store()
    now = datetime.now(timezone.utc).isoformat()
    s.upsert(ev("b1", "slack", "Standup Bot", "C1", "public", text="PRJ-1 PRJ-2 PRJ-3", ts=now, bot=True))
    s.upsert(ev("s1", "slack", "Luca Hu", "C1", "public", text="PRJ-1 PRJ-2 PRJ-3 上 UAT", ts=now))
    s.upsert(ev("s2", "slack", "Seth Ortiz", "C1", "public", text="PRJ-9", ts=now))
    s.upsert(ev("q1", "qqdb", "c", "c", "private", text="PRJ-1 PRJ-2 PRJ-3 看下", ts=now))
    s.upsert(ev("q2", "qqdb", "seth", "seth", "private", text="好的", ts=now))
    got = {p["nickname"]: p for p in suggest(s.db)}
    assert got["c"]["target"] == "Luca Hu" and "共同提到 PRJ-1、PRJ-2、PRJ-3" in got["c"]["reason"]
    assert got["seth"]["target"] == "Seth Ortiz" and got["seth"]["reason"] == "名字相近"
    assert all(p["target"] != "Standup Bot" for p in got.values())


def test_link_person_tool_and_person_filter_uses_it(memlog_env):
    from memlog import mcp_server
    from memlog.raw_search import search_raw
    s = Store()
    s.upsert(ev("s1", "slack", "Luca Hu", "C1", "public", text="template 同步上线了"))
    s.upsert(ev("q1", "qqdb", "c", "c", "private", text="template 同步什么时候上"))
    assert [h["id"] for h in search_raw(s.db, "template 同步", person="Luca Hu")] == ["s1"]
    assert "已记下" in mcp_server.link_person("c", "Luca Hu", source="qq")
    assert sorted(h["id"] for h in search_raw(s.db, "template 同步", person="Luca Hu")) == ["q1", "s1"]
    assert sorted(h["id"] for h in search_raw(s.db, "template 同步", person="c")) == ["q1", "s1"]


def test_link_person_tool_asks_when_nickname_is_two_accounts(memlog_env):
    from memlog import mcp_server
    s = Store()
    s.upsert(ev("q1", "qqdb", "Yan", conv="群A", actor_id="u_1"))
    s.upsert(ev("q2", "qqdb", "Yan", conv="群B", actor_id="u_2"))
    assert "2 个账号" in mcp_server.link_person("Yan", "Yan Wu", source="qq")
    assert "已记下" in mcp_server.link_person("Yan", "Yan Wu", source="qq", actor_id="u_2")
    assert ids(s, "Yan Wu") == {"q2"}


def test_candidate_hint_when_asking_about_someone(memlog_env):
    # 2026-11-05 用户：问 Bram 相关的发言时，把候选账号直接给我确认
    from memlog import mcp_server
    s = Store()
    s.upsert(ev("s1", "slack", "Bram Ho", "C1", "public", text="上线 template"))
    for conv in ("Data Sync", "OPS & PRJ", "Acme Portal"):
        s.upsert(ev(f"q-{conv}", "qqdb", "Bram", conv=conv, actor_id="u_bram", text="template 怎么样"))
    hint = candidate_hint(s.db, "Bram")
    assert "待确认的人员对应" in hint and "3 个会话" in hint and "actor_id=u_bram" in hint and "Bram Ho" in hint
    out = mcp_server.search_memory("template", person="Bram Ho")
    assert out.startswith("【待确认的人员对应")
    suggest(s.db)                                   # 有建议以后同样提示，理由写建议的理由
    assert "名字相近" in candidate_hint(s.db, "bram ho")
    mcp_server.link_person("Bram", "Bram Ho", source="qq")
    assert candidate_hint(s.db, "Bram Ho") == ""
    assert not mcp_server.search_memory("template", person="Bram Ho").startswith("【待确认")


def test_voice_names_from_recordings_are_matched_to_slack_people(memlog_env):
    # 2026-11-03：录音里认出的说话人名也要能对上 Slack 上的同一个人；没认出的临时编号不建议
    s = Store()
    s.upsert(ev("s1", "slack", "Kai Xu", conv="C1", kind="private"))
    s.upsert(ev("m1", "murmur", "kai", conv="rec-20261030-100000", kind="audio", actor_id="voice:kai"))
    s.upsert(ev("m2", "murmur", "未识别说话人", conv="rec-20261030-100000", kind="audio",
                actor_id="voice:anon:rec-20261030-100000:S1"))
    assert {(p["source"], p["nickname"], p["target"]) for p in suggest(s.db)} == {("murmur", "kai", "Kai Xu")}
    assert unlinked(s.db) == []


def test_migrates_old_conversation_level_links(memlog_env):
    # 旧的 people 表按（来源, 会话, 昵称）记：迁移后按账号生效，以后的新群也算
    import sqlite3
    s = Store()
    s.upsert(ev("s1", "slack", "Owen Zhao", conv="C1", kind="public", actor_id="U1"))
    s.upsert(ev("q1", "qqdb", "Owen", conv="群A", actor_id="u_owen"))
    s.upsert(ev("q2", "qqdb", "Noah", conv="群A", actor_id="u_noah"))
    s.db.execute("delete from handles where source='qqdb'")
    s.db.execute("update events set person_id=null where source='qqdb'")
    s.db.execute("insert into people values ('qqdb','群A','Owen','Owen Zhao','confirmed','t','用户确认')")
    s.db.execute("insert into people values ('qqdb','群A','Noah','','rejected','t','用户确认')")
    s.db.execute("delete from cursors where plugin='people:persons-v1'")
    s.db.commit()
    s2 = Store()                                     # 再打开一次就迁移
    s2.upsert(ev("q3", "qqdb", "Owen", conv="群C", actor_id="u_owen"))
    assert ids(s2, "Owen Zhao") == {"s1", "q1", "q3"}
    assert s2.db.execute("select status from handles where actor_id='u_noah'").fetchone()[0] == "rejected"
    assert isinstance(s2.db, sqlite3.Connection)


def test_suggest_idempotent_and_empty_db(memlog_env):
    s = Store()
    assert suggest(s.db) == []
    now = datetime.now(timezone.utc).isoformat()
    projects("PRJ")
    s.upsert(ev("s1", "slack", "Noah Tan", "C1", "public", text="PRJ-1 PRJ-2 PRJ-3 ready", ts=now))
    s.upsert(ev("q1", "qqdb", "noah", "noah", "private", text="PRJ-1 PRJ-2 PRJ-3 check", ts=now))
    s.upsert(ev("q2", "qqdb", "mystery", "mystery", "private", text="hi", ts=now))
    first = suggest(s.db)
    second = suggest(s.db)
    assert len(first) == 1 and first[0]["target"] == "Noah Tan"
    assert second == []
    rows = s.db.execute("select status, count(*) from handles where source='qqdb' group by status").fetchall()
    assert [(r[0], r[1]) for r in rows] == [("suggested", 1)]


def test_missing_handle_names_are_filled_from_events(memlog_env):
    s = Store()
    s.upsert(parse_event({"id": "n1", "conversation": {"id": "g1", "name": "群", "kind": "group"},
                          "ts": "2026-10-20T03:00:00+00:00", "actor": {"id": "u1", "name": "小王", "is_me": False},
                          "text": "hi"}, source="qq"))
    for actor_id in ("u1", "nameless"):
        s.db.execute("insert into handles values ('qq', ?, null, 'rejected', null, null, '2026-10-20')", (actor_id,))
    s.db.commit()
    names = {r["actor_id"]: r["name"] for r in Store().db.execute("select actor_id, name from handles")}
    assert names == {"u1": "小王", "nameless": None}
