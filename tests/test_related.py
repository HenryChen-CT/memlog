from memlog import related
from memlog.events import parse_event
from memlog.store import Store

CONV = {"id": "C1", "name": "general", "kind": "public"}


def ev(conv=None, *, text="hi", actor=None, thread=None, msg_id="m1", source="slack"):
    payload = {"id": msg_id, "conversation": conv or CONV, "ts": "2026-10-22T00:00:00+00:00",
               "actor": actor or {"id": "u2", "name": "Noah"}, "text": text}
    if thread:
        payload["thread_id"] = thread
    return parse_event(payload, source=source)


def test_private_chats_always_related(memlog_env):
    s = Store()
    assert related.is_related(s.db, ev({**CONV, "kind": "private"}, source="qqdb")) is True
    assert related.is_related(s.db, ev({**CONV, "kind": "dm"})) is True


def test_my_own_message_is_related(memlog_env):
    s = Store()
    assert related.is_related(s.db, ev(actor={"id": "me", "name": "Rowan", "is_me": True})) is True


def test_mention_from_config(memlog_env):
    home, _ = memlog_env
    s = Store()                                  # 先建目录
    (home / "config.toml").write_text('[slack]\nmy_names = ["Rowan"]\n', encoding="utf-8")
    assert related.is_related(s.db, ev(text="@Rowan 看下这个")) is True
    assert related.is_related(s.db, ev(text="Rowan 看下这个")) is False


def test_mention_uses_historical_is_me_names(memlog_env):
    s = Store()
    s.upsert(ev({"id": "other", "name": "x", "kind": "public"},
                actor={"id": "me", "name": "Rowan", "is_me": True}, msg_id="old"))
    assert related.is_related(s.db, ev(text="@Rowan 这个 PR")) is True


def test_thread_from_batch_and_from_db(memlog_env):
    s = Store()
    other = ev(thread="t1")
    assert related.is_related(s.db, other) is False            # 库里没有、批里没有
    assert related.is_related(s.db, other, batch_threads={"t1"}) is True
    s.upsert(ev({"id": "elsewhere", "name": "x", "kind": "public"},
                actor={"id": "me", "name": "Rowan", "is_me": True}, thread="t2", msg_id="mine"))
    assert related.is_related(s.db, ev(thread="t2")) is True


def test_unrelated_message(memlog_env):
    s = Store()
    assert related.is_related(s.db, ev(text="今天天气不错")) is False


def test_slack_private_channel_is_not_a_dm(memlog_env):
    # Slack 的 private 是私有频道，不是私聊；私聊是 dm / group-dm（多人私聊）
    from memlog.events import parse_event
    s = Store()
    base = {"id": "x", "ts": "2026-10-22T03:00:00+00:00", "actor": {"id": "a", "name": "a"}, "text": "告警"}
    chan = parse_event({**base, "conversation": {"id": "C1", "name": "alerts-warn", "kind": "private"}}, "slack")
    dm = parse_event({**base, "conversation": {"id": "D1", "name": "dm:a", "kind": "dm"}}, "slack")
    mpim = parse_event({**base, "conversation": {"id": "G1", "name": "mpdm", "kind": "group-dm"}}, "slack")
    qq_private = parse_event({**base, "conversation": {"id": "kai", "name": "kai", "kind": "private"}}, "qqdb")
    assert related.is_related(s.db, chan) is False
    assert related.is_related(s.db, dm) is True
    assert related.is_related(s.db, mpim) is True
    assert related.is_related(s.db, qq_private) is True
