import json
from datetime import datetime, timezone

import pytest

from memlog import mcp_server, paths, unread
from memlog.events import parse_event
from memlog.store import Store

NOW = datetime(2026, 11, 27, 6, 40, tzinfo=timezone.utc)
READ = "2026-11-27T05:00:00+00:00"


@pytest.fixture(autouse=True)
def all_plugins_installed(monkeypatch):
    """固定「装了哪些来源的插件」：结果不随这份代码旁边实际有哪些插件目录变。"""
    monkeypatch.setattr(unread, "installed", lambda: ["claude-session", "jira", "murmur", "qq", "qqdb", "slack", "wechat"])


def put(s, id, text, conv="D1", name="dm:Kai Xu", kind="dm", actor="Kai Xu", me=False,
        ts="2026-11-27T06:00:00+00:00", thread=None, source="slack"):
    s.upsert(parse_event({"id": id, "conversation": {"id": conv, "name": name, "kind": kind}, "ts": ts,
                          "thread_id": thread, "actor": {"id": actor, "name": actor, "is_me": me},
                          "text": text}, source=source))
    s.touch_conversation(source, {"id": conv, "name": name, "kind": kind}, "allowed")


def set_read(conversations, at="2026-11-27T06:38:00+00:00", source="slack"):
    f = paths.meta_file(source, "read")
    f.parent.mkdir(parents=True, exist_ok=True)
    f.write_text(json.dumps({"at": at, "conversations": conversations}), encoding="utf-8")


def state(last_read=READ, has_unread=True, mentions=0):
    return {"last_read": last_read, "has_unread": has_unread, "mentions": mentions}


def build(s, **kw):
    return unread.build(s.db, now=NOW, **kw)


def test_lists_messages_after_read_position(memlog_env, local_tz):
    s = Store()
    put(s, "D1:1", "昨天说过的", ts="2026-11-27T04:00:00+00:00")
    put(s, "D1:2", "那个 template 好了吗")
    put(s, "D1:3", "我自己发的不算", actor="Rowan", me=True, ts="2026-11-27T05:30:00+00:00")
    set_read({"D1": state()})
    text = build(s)
    assert "## Slack（1 个会话 1 条，已读位置截至 11-27 14:38）" in text
    assert "- dm:Kai Xu（私聊，1 条）" in text
    assert "11-27 14:00 Kai Xu：那个 template 好了吗  [id=slack:D1:2]" in text
    assert "昨天说过的" not in text and "我自己发的不算" not in text


def test_message_before_my_own_later_message_counts_as_read(memlog_env):
    # 已读位置是上一轮开头取的，之后我回过话的，之前的消息肯定看过
    s = Store()
    put(s, "D1:1", "在吗", ts="2026-11-27T06:00:00+00:00")
    put(s, "D1:2", "在", actor="Rowan", me=True, ts="2026-11-27T06:05:00+00:00")
    put(s, "D1:3", "帮忙看下 PRJ-1", ts="2026-11-27T06:10:00+00:00")
    set_read({"D1": state()})
    text = build(s)
    assert "帮忙看下 PRJ-1" in text and "在吗" not in text


def test_thread_replies_are_marked_and_dropped_once_i_reply_in_the_thread(memlog_env):
    s = Store()
    kw = dict(conv="C1", name="team-chat", kind="public")
    put(s, "C1:10", "发 UAT 吗", ts="2026-11-27T04:00:00+00:00", thread="C1:10", **kw)       # thread 第一条，已读
    put(s, "C1:11", "等 QA 回归", ts="2026-11-27T06:00:00+00:00", thread="C1:10", **kw)
    put(s, "C1:20", "另一个 thread 的回复", ts="2026-11-27T06:01:00+00:00", thread="C1:9", **kw)
    put(s, "C1:21", "收到", actor="Rowan", me=True, ts="2026-11-27T06:02:00+00:00", thread="C1:9", **kw)
    put(s, "C1:30", "频道里的新消息", ts="2026-11-27T06:03:00+00:00", **kw)
    set_read({"C1": state()})
    text = build(s)
    assert "Kai Xu（thread）：等 QA 回归" in text
    assert "Kai Xu：频道里的新消息" in text            # 我在 thread 里回话不代表看过频道里的
    assert "另一个 thread 的回复" not in text
    assert "team-chat（公开频道，2 条）" in text


def test_client_says_no_unread_keeps_only_thread_replies(memlog_env):
    s = Store()
    kw = dict(conv="C1", name="team-chat", kind="public")
    put(s, "C1:30", "已读位置之后的频道消息", ts="2026-11-27T06:03:00+00:00", **kw)
    put(s, "C1:11", "thread 里的回复", ts="2026-11-27T06:00:00+00:00", thread="C1:10", **kw)
    set_read({"C1": state(has_unread=False)})
    text = build(s)
    assert "thread 里的回复" in text and "已读位置之后的频道消息" not in text


def test_caps_per_conversation_and_puts_dms_first(memlog_env):
    s = Store()
    for i in range(5):
        put(s, f"C1:{i}", f"频道消息{i}", conv="C1", name="backend", kind="public",
            ts=f"2026-11-27T06:3{i}:00+00:00")
    put(s, "D1:1", "私聊消息", ts="2026-11-27T06:00:00+00:00")
    set_read({"C1": state(), "D1": state()})
    text = build(s, per_conv=2)
    assert "backend（公开频道，共 5 条，列最近 2 条）" in text
    assert "频道消息4" in text and "频道消息3" in text and "频道消息2" not in text
    assert text.index("dm:Kai Xu") < text.index("backend")


def test_unread_elsewhere_is_only_counted_and_mentions_are_named(memlog_env):
    s = Store()
    s.touch_conversation("slack", {"id": "C7", "name": "alerts-errors", "kind": "public"}, "pending")
    s.touch_conversation("slack", {"id": "C8", "name": "random", "kind": "public"}, "pending")
    set_read({"C7": state(mentions=2), "C8": state(), "C9": state(has_unread=False)})
    text = build(s)
    assert "（没有）" in text
    assert "另有 2 个会话在 Slack 里有未读、库里没有对应消息" in text and "其中 @我 的：alerts-errors（2）。" in text


def test_no_state_yet_and_stale_state(memlog_env):
    s = Store()
    assert "还没有已读位置" in build(s)
    set_read({"D1": state()}, at="2026-11-27T05:50:00+00:00")
    assert "已超过 30 分钟，先 refresh_sources" in build(s)
    paths.meta_file("slack", "read").write_text("{broken", encoding="utf-8")
    assert "还没有已读位置" in build(s)


def test_source_filter(memlog_env):
    s = Store()
    set_read({})
    text = build(s, source="Slack")
    assert "## Slack" in text and "## QQ" not in text
    assert "## QQ" in build(s, source="qq") and "## Slack" not in build(s, source="qq")
    assert "## Slack" in build(s) and "## QQ" in build(s)
    assert "现在能查未读的是 Slack、QQ" in build(s, source="wechat")


def test_qq_section_uses_message_time_and_says_it_is_inferred(memlog_env, local_tz):
    s = Store()
    kw = dict(source="qqdb", conv="kai", name="kai", kind="private", actor="kai")
    put(s, "c-1", "PRJ-107 review下", ts="2026-11-27T05:00:00+00:00", **kw)       # 读到的就是这一条
    put(s, "c-2", "那project template的名字呢", ts="2026-11-27T06:00:00+00:00", **kw)
    set_read({"kai": state(last_read="2026-11-27T05:00:00+00:00")}, source="qqdb")
    text = build(s, source="qq")
    assert "## QQ（1 个会话 1 条" in text and "只记在这台电脑上读到哪" in text
    assert "读不到 QQ 的 Dock 角标" in text                              # 没有角标信息：只按本地库
    assert "- kai（私聊，1 条）" in text
    assert "那project template的名字呢  [id=qqdb:c-2]" in text and "review下" not in text


def test_as_of_takes_the_last_successful_poll(memlog_env, local_tz):
    # QQ 本地库没变化时插件整轮跳过、不重新交已读位置；那一轮成功就说明位置没变，不该提示「先 refresh」
    s = Store()
    set_read({}, at="2026-11-27T05:00:00+00:00", source="qqdb")
    assert "已超过 30 分钟" in build(s, source="qq")
    s.health_update("qqdb", last_ok="2026-11-27T06:35:00+00:00")
    text = build(s, source="qq")
    assert "已读位置截至 11-27 14:35）" in text and "已超过 30 分钟" not in text


def test_refresh_only_asks_for_sources_whose_read_position_is_old(memlog_env, monkeypatch, local_tz):
    from memlog import refresh
    s = Store()
    put(s, "D1:2", "那个 template 好了吗")
    set_read({"D1": state()}, at="2026-11-27T06:39:30+00:00")                 # 30 秒前：够新，不查
    set_read({}, at="2026-11-27T06:00:00+00:00", source="qqdb")               # 40 分钟前：先现查
    asked = []
    monkeypatch.setattr(refresh, "core_state", lambda name: ("idle", 0.2))
    monkeypatch.setattr(refresh, "request", lambda name, quick=False: asked.append((name, quick)) or "q-1")

    def done(rids, timeout, every):
        s.health_update("qqdb", last_heartbeat="2026-11-27T06:40:00+00:00")   # 快速轮跑完：库没变，只有心跳
        return {name: {"outcome": "ok", "finished_at": 0} for name in rids}
    monkeypatch.setattr(refresh, "wait", done)
    text = build(s, refresh=True)
    assert asked == [("qqdb", True)]
    assert "## QQ（0 个会话 0 条，已读位置截至 11-27 14:40）" in text
    # 开头说清这次查了哪些来源、各自怎么查的
    assert "本次检查的来源：Slack（30 秒前查过，没有重查）、QQ（现查，0.0 秒）" in text
    assert "那个 template 好了吗" in text


def test_refresh_says_why_it_could_not_check(memlog_env, monkeypatch):
    from memlog import pause, refresh
    s = Store()
    set_read({"D1": state()}, at="2026-11-27T06:00:00+00:00")
    assert "核心没在运行，没有现查，下面是上一次采到的状态" in build(s, source="slack", refresh=True)   # 没有心跳
    monkeypatch.setattr(refresh, "core_state", lambda name: ("busy", 0.2))
    monkeypatch.setattr(refresh, "request", lambda name, quick=False: "q-1")
    monkeypatch.setattr(refresh, "wait", lambda rids, timeout, every: {name: None for name in rids})
    assert "10 秒内没查完" in build(s, source="slack", refresh=True)
    monkeypatch.setattr(refresh, "wait", lambda rids, timeout, every: {n: {"outcome": "failed"} for n in rids})
    assert "现查失败（failed）" in build(s, source="slack", refresh=True)
    pause.start(minutes=15)
    assert "采集已暂停，没有现查" in build(s, source="slack", refresh=True)


def test_as_data_matches_the_text_view(memlog_env):
    s = Store()
    put(s, "D1:2", "那个 template 好了吗")
    s.touch_conversation("slack", {"id": "C7", "name": "alerts-errors", "kind": "public"}, "pending")
    set_read({"D1": state(), "C7": state(mentions=2)})
    data = unread.as_data(s.db, now=NOW)
    slack, qq = data["sources"]
    assert (slack["label"], slack["total"], slack["elsewhere"]) == ("Slack", 1, 1)
    assert slack["conversations"] == [{"name": "dm:Kai Xu", "kind": "私聊", "count": 1, "messages": [
        {"ts": "2026-11-27T06:00:00+00:00", "actor": "Kai Xu", "thread": False, "text": "那个 template 好了吗"}]}]
    assert slack["mentions"] == [{"name": "alerts-errors", "count": 2}]
    assert qq["label"] == "QQ" and qq["as_of"] is None and "推断" in qq["caveat"]


def test_mcp_tool(memlog_env):
    s = Store()
    put(s, "D1:2", "那个 template 好了吗")
    set_read({"D1": state()})
    text = mcp_server.get_unread()
    assert "那个 template 好了吗" in text and "[id=slack:D1:2]" in text


def set_badge(label, clear_at=None, seen_number=True, at="2026-11-27T06:39:00+00:00"):
    f = paths.meta_file("qqdb", "badge")
    f.parent.mkdir(parents=True, exist_ok=True)
    f.write_text(json.dumps({"label": label, "at": at, "clear_at": clear_at, "seen_number": seen_number}), encoding="utf-8")


def qq_unread_setup(s):
    kw = dict(source="qqdb", kind="group", actor="Seth")
    put(s, "g-1", "手机上已经看过的", conv="Test automation", name="Test automation", ts="2026-11-27T05:30:00+00:00", **kw)
    put(s, "g-2", "角标清空之后才来的", conv="Test automation", name="Test automation", ts="2026-11-27T06:35:00+00:00", **kw)
    put(s, "g-3", "中午吃什么", conv="午饭", name="午饭", ts="2026-11-27T05:40:00+00:00", **kw)
    set_read({"Test automation": state(last_read="2026-11-27T05:00:00+00:00"),
              "午饭": {**state(last_read="2026-11-27T05:00:00+00:00"), "muted": True}}, source="qqdb")


def test_empty_dock_badge_means_read_on_another_device(memlog_env, local_tz):
    # 本地库只记电脑上读到哪；手机上读过之后只有角标知道。角标清空的时刻之前都算读过
    s = Store()
    qq_unread_setup(s)
    set_badge("", clear_at="2026-11-27T06:39:00+00:00")
    text = build(s, source="qq")
    assert "## QQ（0 个会话 0 条" in text and "Dock 角标是空的（11-27 14:39）" in text
    assert "手机上已经看过的" not in text and "角标清空之后才来的" not in text

    set_badge("2", clear_at="2026-11-27T06:00:00+00:00")                  # 14:00 清空过，之后又来了消息
    text = build(s, source="qq")
    assert "角标清空之后才来的" in text and "手机上已经看过的" not in text
    assert "Dock 角标是 2（11-27 14:39）。只列上次角标清空（11-27 14:00）之后到的消息" in text


def test_badge_is_not_trusted_until_it_has_shown_a_number(memlog_env):
    # 用户可能在 QQ 里关了角标，那样它永远是空的：没见过数字之前不采信
    s = Store()
    qq_unread_setup(s)
    set_badge("", clear_at="2026-11-27T06:39:00+00:00", seen_number=False)
    text = build(s, source="qq")
    assert "手机上已经看过的" in text and "还没见过它出现数字" in text


def test_muted_groups_are_counted_not_listed(memlog_env):
    s = Store()
    qq_unread_setup(s)
    set_badge("", clear_at="2026-11-27T06:39:00+00:00")
    text = build(s, source="qq")
    assert "中午吃什么" not in text
    assert "另有 1 个免打扰的群有新消息，没有列出（QQ 的角标也不算它们）：午饭。" in text
    data = unread.as_data(s.db, now=NOW)["sources"][1]
    assert data["total"] == 0 and "午饭" in data["caveat"] and "角标是空的" in data["caveat"]


def test_badge_sampling_tracks_when_it_was_last_empty(memlog_env):
    from memlog import badge
    at = lambda hm: datetime(2026, 11, 27, *hm, tzinfo=timezone.utc)
    assert badge.sample("slack") is None                                   # 没有对应的应用
    st = badge.sample("qqdb", now=at((6, 0)), read=lambda b: None)         # QQ 没在运行
    assert (st["label"], st["clear_at"], st["seen_number"]) == (None, None, False) and badge.read_floor(st) is None
    st = badge.sample("qqdb", now=at((6, 1)), read=lambda b: "")
    assert st["clear_at"] == "2026-11-27T06:01:00+00:00" and badge.read_floor(st) is None   # 还没见过数字
    st = badge.sample("qqdb", now=at((6, 2)), read=lambda b: "3")
    assert st["seen_number"] and badge.read_floor(st) == "2026-11-27T06:01:00+00:00"        # 有数字时停在上次清空
    st = badge.sample("qqdb", now=at((6, 5)), read=lambda b: "")
    assert badge.read_floor(badge.load("qqdb")) == "2026-11-27T06:05:00+00:00"
    assert badge.parse_label('"StatusLabel"={ "label"="12" }\n') == "12"
    assert badge.parse_label('"StatusLabel"={ "label"="" }\n') == ""
    assert badge.parse_label("") is None                                   # 应用没在运行：没有输出


def test_says_which_sources_were_checked_and_which_were_not(memlog_env, monkeypatch, local_tz):
    # agent 拿到结果要知道：哪些来源查了（怎么查的），哪些来源根本不在结果里
    from memlog import settings
    settings.set_source("jira", True)
    s = Store()
    put(s, "D1:2", "那个 template 好了吗")
    set_read({"D1": state()})
    text = build(s)
    head = text.splitlines()[:4]
    assert head[1] == "本次检查的来源：Slack（没有现查，用的是 11-27 14:38 的状态）、QQ（还没有已读位置）"
    assert head[2].startswith("没有检查的来源：agent session（会话记录里没有已读状态）、Jira（")
    assert "录音（Murmur）" in head[2] and "微信" in head[2] and "不在下面的结果里" in head[2]

    settings.set_source("wechat", False)
    text = build(s, source="slack")                                   # 只要求查 Slack：QQ 算没查
    head = text.splitlines()
    assert head[1] == "本次检查的来源：Slack（没有现查，用的是 11-27 14:38 的状态）"
    assert "QQ（这次没有要求查）" in head[2] and "微信（已停用）" in head[2]

    monkeypatch.setattr(unread, "refresh_stale", lambda db, sources, now=None: ({"slack": "核心没在运行，没有现查"}, {}))
    assert "Slack（核心没在运行，没有现查，用的是 11-27 14:38 的状态）" in build(s, source="slack", refresh=True)

    data = unread.as_data(s.db, now=NOW)
    assert [c["label"] for c in data["checked"]] == ["Slack", "QQ"]
    assert data["checked"][0]["status"] == "没有现查，用的是 11-27 14:38 的状态"
    assert [u["label"] for u in data["unchecked"]][:2] == ["agent session", "Jira"]


def test_only_sources_with_a_plugin_are_reported(memlog_env, monkeypatch, local_tz):
    """没装 QQ 插件：不报「QQ 还没有已读位置」，问 QQ 的未读直接说查不了。"""
    monkeypatch.setattr(unread, "installed", lambda: ["slack", "jira"])
    s = Store()
    put(s, "D1:2", "在吗")
    set_read({"D1": state()})
    text = build(s)
    assert "QQ" not in text and "本次检查的来源：Slack（" in text
    assert "没有已读位置，现在能查未读的是 Slack" in build(s, source="qq")
    assert [c["label"] for c in unread.as_data(s.db, now=NOW)["checked"]] == ["Slack"]
