from memlog.events import Event
from memlog.replies import candidates, mark_inferred, pending, refresh
from memlog.store import Store

ME = "Rowan Park"


def ev(id, ts, text, actor, me=False, conv="C04", kind="private", thread=None, extra=None, source="slack"):
    return Event(id=id, source=source, conversation={"id": conv, "name": "team-chat", "kind": kind},
                 ts=ts, actor={"id": actor, "name": actor, "is_me": me}, text=text, thread_id=thread,
                 extra=extra or {})


def seed(s):
    s.upsert(ev("mine-old", "2026-10-19T01:00:00+00:00", "早", ME, me=True))   # 让库里知道我的名字
    # Kai 在 thread 里 @我；我在频道顶层 @Kai 回复 → 已回复（验收题第 9 题）
    s.upsert(ev("k", "2026-10-20T02:16:20+00:00", "这两个ticket 麻烦帮忙发下uat哈 @Luca Hu @Rowan Park",
                "Kai Xu", thread="k"))
    s.upsert(ev("me", "2026-10-20T02:35:49+00:00", "@Kai Xu UAT 发布好了", ME, me=True))
    # Dana @我，之后没回 → 待回复
    s.upsert(ev("b", "2026-10-20T03:30:50+00:00", "@Rowan Park batch export 也需要支持", "Dana Wu",
                thread="b"))
    # 同 thread 的 "ok"：没有 @我，不是候选
    s.upsert(ev("ok", "2026-10-20T02:44:53+00:00", "ok", "Kai Xu", thread="k"))
    # 机器人私聊不算
    s.upsert(ev("jira", "2026-10-20T02:15:00+00:00", "Kai Li commented", "Jira", conv="D02", kind="dm",
                extra={"is_bot": True}))


def test_candidates_need_an_at_mention_or_dm(memlog_env):
    s = Store()
    seed(s)
    assert {r["id"] for r in candidates(s.db, since="2026-10-19T00:00:00+00:00")} == {"k", "b"}


def test_reply_in_channel_with_at_counts(memlog_env):
    s = Store()
    seed(s)
    refresh(s.db, now="2026-10-21T00:00:00+00:00")
    assert [r["id"] for r in pending(s.db)] == ["b"]


def test_reply_inside_the_thread_counts(memlog_env):
    s = Store()
    seed(s)
    s.upsert(ev("me2", "2026-10-20T04:00:00+00:00", "好的我看下", ME, me=True, thread="b"))
    refresh(s.db, now="2026-10-21T00:00:00+00:00")
    assert pending(s.db) == []


def test_dm_reply_counts(memlog_env):
    s = Store()
    seed(s)
    s.upsert(ev("dm1", "2026-10-20T05:00:00+00:00", "在吗", "Owen Zhao", conv="D9", kind="dm"))
    refresh(s.db, now="2026-10-21T00:00:00+00:00")
    assert {r["id"] for r in pending(s.db)} == {"b", "dm1"}
    s.upsert(ev("dm2", "2026-10-20T05:10:00+00:00", "在", ME, me=True, conv="D9", kind="dm"))
    refresh(s.db, now="2026-10-21T00:00:00+00:00")
    assert {r["id"] for r in pending(s.db)} == {"b"}


def test_qq_uses_configured_names(memlog_env):
    home, _ = memlog_env
    s = Store()
    (home / "config.toml").write_text('[qq]\nmy_names = ["Rowan"]\n')
    s.upsert(ev("q", "2026-10-20T05:00:00+00:00", "@Rowan 看下", "quinn", conv="g", kind="group", source="qq"))
    assert [r["id"] for r in candidates(s.db, since="2026-10-19T00:00:00+00:00")] == ["q"]


def test_inferred_reply_sticks(memlog_env):
    s = Store()
    seed(s)
    refresh(s.db, now="2026-10-21T00:00:00+00:00")
    mark_inferred(s.db, "slack", "b", "我在别的群里答复了")
    refresh(s.db, now="2026-10-21T01:00:00+00:00")
    assert pending(s.db) == []


def test_older_than_seven_days_is_ignored(memlog_env):
    s = Store()
    seed(s)
    refresh(s.db, now="2026-10-21T00:00:00+00:00")
    refresh(s.db, now="2026-10-30T00:00:00+00:00")
    assert pending(s.db) == []
    assert s.db.execute("select count(*) from replies").fetchone()[0] == 0
