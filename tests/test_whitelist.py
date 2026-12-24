import json

import pytest

from memlog import paths
from memlog.events import parse_event
from memlog.store import Store
from memlog.whitelist import Whitelist

G1 = {"id": "后端群", "name": "后端群", "kind": "group"}
G2 = {"id": "午饭", "name": "午饭", "kind": "group"}
G3 = {"id": "dev-notifier 产品反馈群", "name": "dev-notifier 产品反馈群", "kind": "group"}
SLACK_C1 = {"id": "C1", "name": "team-chat", "kind": "public"}
JIRA_PROJECT = {"id": "PRJ", "name": "PRJ", "kind": "project"}


def _event(source, conv, msg_id="m1", text="hi", ts="2026-10-22T00:00:00+00:00"):
    return parse_event({"id": msg_id, "conversation": conv, "ts": ts,
                        "actor": {"id": "u1", "name": "Alice"}, "text": text}, source=source)


def _md():
    return (paths.vault_memlog_dir() / "白名单.md").read_text(encoding="utf-8")


def test_all_sources_default_to_pending(memlog_env):
    w = Whitelist(Store())
    assert w.allowed("qq", G1) is False
    assert w.allowed("slack", SLACK_C1) is False
    assert w.allowed_unit("qq", G1) == (False, "all")


def test_three_states_file_and_delivered_files(memlog_env):
    s = Store()
    w = Whitelist(s)
    w.allowed("qq", G1)
    w.allowed("qq", G2)
    w.allowed("qq", G3)
    w.set("qq", G1["id"], "all")
    w.set("qq", G2["id"], "related")

    text = _md()
    assert "- [x] 后端群 <!-- qq:后端群 -->" in text
    assert "- [~] 午饭 <!-- qq:午饭 -->" in text
    assert "- [ ] dev-notifier 产品反馈群 <!-- qq:dev-notifier 产品反馈群 -->" in text
    assert json.loads(paths.allow_file("qq").read_text(encoding="utf-8")) == ["午饭", "后端群"]
    assert json.loads(paths.scope_file("qq").read_text(encoding="utf-8")) == {"后端群": "all", "午饭": "related"}
    assert w.allowed_unit("qq", G2) == (True, "related")
    assert w.allowed_unit("qq", G3) == (False, "all")


def test_legacy_file_syntax_is_accepted(memlog_env):
    s = Store()
    w = Whitelist(s)
    w.allowed("qq", G1)
    w.allowed("qq", G2)
    w.sync()
    lines = _md().splitlines()
    lines = [line.replace("- [ ] 后端群", "- [X] 后端群") for line in lines]
    lines = [line for line in lines if "- [x] " not in line]      # 旧文件只有 [ ] / [X]
    (paths.vault_memlog_dir() / "白名单.md").write_text("\n".join(lines) + "\n", encoding="utf-8")
    w.sync()
    assert w.allowed("qq", G1) is True
    assert w.allowed_unit("qq", G1) == (True, "all")
    assert w.allowed("qq", G2) is False


def test_deleted_line_denies_and_readding_re_enables(memlog_env):
    s = Store()
    w = Whitelist(s)
    w.allowed("qq", G1)
    w.allowed("qq", G2)
    w.sync()
    text = "\n".join(line for line in _md().splitlines() if "午饭" not in line)
    (paths.vault_memlog_dir() / "白名单.md").write_text(text + "\n", encoding="utf-8")
    w.sync()
    assert w.allowed("qq", G2) is False
    assert "午饭" not in _md()
    # 用户手动把行加回来 → 重新可勾选
    text = _md() + "\n- [x] 午饭 <!-- qq:午饭 -->\n"
    (paths.vault_memlog_dir() / "白名单.md").write_text(text, encoding="utf-8")
    w.sync()
    assert w.allowed("qq", G2) is True
    assert json.loads(paths.allow_file("qq").read_text(encoding="utf-8")) == ["午饭"]


def test_set_accepts_legacy_bool_and_rejects_unknowns(memlog_env):
    s = Store()
    w = Whitelist(s)
    w.allowed("qq", G1)
    w.set("qq", G1["id"], True)
    assert w.allowed_unit("qq", G1) == (True, "all")
    w.set("qq", G1["id"], False)
    assert w.allowed("qq", G1) is False
    with pytest.raises(KeyError):
        w.set("qq", "不存在", "all")
    with pytest.raises(ValueError):
        w.set("qq", G1["id"], "sometimes")


def test_set_one_source_does_not_touch_other_source(memlog_env):
    """回归：只同步一个来源时，别的来源的行不能被当成「用户删除」标成 denied。"""
    s = Store()
    w = Whitelist(s)
    w.allowed("qq", G1)
    w.allowed("slack", SLACK_C1)
    w.sync()
    w.set("slack", SLACK_C1["id"], "all")
    for _ in range(3):
        w.sync()
    assert w.allowed("qq", G1) is False           # 仍是 pending，不是 denied
    assert w.allowed_unit("slack", SLACK_C1) == (True, "all")
    assert "- [ ] 后端群 <!-- qq:后端群 -->" in _md()
    assert "- [x] team-chat <!-- slack:C1 -->" in _md()
    assert [c for c in s.conversations() if c["status"] == "denied"] == []


def test_menu_state_fields(memlog_env):
    s = Store()
    w = Whitelist(s)
    w.allowed("qq", G1)
    s.upsert(_event("qq", G1))
    w.set("qq", G1["id"], "related")
    menu = json.loads(paths.whitelist_state().read_text(encoding="utf-8"))
    item = menu["qq"][0]
    assert item["id"] == "后端群" and item["name"] == "后端群"
    assert item["allowed"] is True and item["state"] == "related"
    assert item["events"] == 1
    assert item["new"] is False                    # 已勾选过的不算新发现


def test_new_flag_only_for_recent_pending(memlog_env):
    s = Store()
    w = Whitelist(s)
    w.allowed("qq", G1)
    w.sync()
    menu = json.loads(paths.whitelist_state().read_text(encoding="utf-8"))
    assert menu["qq"][0]["new"] is True
    assert menu["qq"][0]["state"] == "off"
    s.db.execute("update conversations set first_seen=? where source='qq' and conv_id=?",
                 ("2026-09-01T00:00:00+00:00", G1["id"]))
    s.db.commit()
    w.sync()
    menu = json.loads(paths.whitelist_state().read_text(encoding="utf-8"))
    assert menu["qq"][0]["new"] is False


def test_events_count_by_unit_id(memlog_env):
    """Jira 的单元是项目前缀：事件 conv_id 是 ticket，但计数按 unit_id 归到项目。"""
    s = Store()
    w = Whitelist(s)
    conv = {"id": "PRJ-105", "name": "登录问题", "kind": "ticket",
            "unit": {"id": "PRJ", "name": "PRJ", "kind": "project"}}
    assert w.allowed_unit("jira", JIRA_PROJECT) == (False, "all")
    w.set("jira", JIRA_PROJECT["id"], "all")
    s.upsert(_event("jira", conv))
    w.sync()
    menu = json.loads(paths.whitelist_state().read_text(encoding="utf-8"))
    jira_items = {i["id"]: i for i in menu["jira"]}
    assert jira_items["PRJ"]["events"] == 1
    assert json.loads(paths.allow_file("jira").read_text(encoding="utf-8")) == ["PRJ"]


def test_default_all_source_allows_new_units(memlog_env):
    from memlog import settings
    s = Store()
    w = Whitelist(s)
    settings.set_default_all("claude-session", True)
    assert w.allowed_unit("claude-session", {"id": "/repo/a", "name": "a", "kind": "workdir"}) == (True, "all")
    assert w.allowed_unit("slack", {"id": "C1", "name": "c", "kind": "public"})[0] is False   # 其他来源仍默认不采


def test_set_default_optionally_applies_to_existing_off_units(memlog_env):
    import json
    from memlog import settings
    s = Store()
    w = Whitelist(s)
    for i in range(3):
        w.allowed_unit("claude-session", {"id": f"/repo/{i}", "name": str(i), "kind": "workdir"})
    w.sync()
    md = paths.vault_memlog_dir() / "白名单.md"                            # 用户在文件里删掉的不动
    md.write_text("\n".join(x for x in md.read_text(encoding="utf-8").splitlines() if "claude-session:/repo/2" not in x), encoding="utf-8")
    w.sync()
    w.set_default("claude-session", True, apply_existing=False)
    assert settings.load()["default_all_sources"] == ["claude-session"]
    assert json.loads(paths.allow_file("claude-session").read_text(encoding="utf-8")) == []
    w.set_default("claude-session", True, apply_existing=True)
    assert json.loads(paths.allow_file("claude-session").read_text(encoding="utf-8")) == ["/repo/0", "/repo/1"]
    w.set_default("claude-session", False)
    assert settings.load()["default_all_sources"] == []
    assert json.loads(paths.allow_file("claude-session").read_text(encoding="utf-8")) == ["/repo/0", "/repo/1"]   # 关掉不回收


def test_default_dm_source_allows_new_private_chats_only(memlog_env):
    from memlog import settings
    w = Whitelist(Store())
    settings.set_default_dm("qqdb", True)
    assert w.allowed_unit("qqdb", {"id": "seth", "name": "seth", "kind": "private"}) == (True, "all")
    assert w.allowed_unit("qqdb", G1)[0] is False                                     # 群仍默认不采
    assert w.allowed_unit("qq", {"id": "noah", "name": "noah", "kind": "private"})[0] is False   # 其他来源不受影响
    settings.set_default_dm("slack", True)                                             # Slack 的 private 是私有频道
    assert w.allowed_unit("slack", {"id": "C9", "name": "secret", "kind": "private"})[0] is False
    assert w.allowed_unit("slack", {"id": "D1", "name": "alice", "kind": "dm"})[0] is True


def test_set_default_dm_applies_to_existing_private_chats_only(memlog_env):
    from memlog import settings
    s = Store()
    w = Whitelist(s)
    for name in ("seth", "owen", "luca"):
        w.allowed_unit("qqdb", {"id": name, "name": name, "kind": "private"})
    w.allowed_unit("qqdb", G1)
    w.sync()
    md = paths.vault_memlog_dir() / "白名单.md"                            # 用户在文件里删掉的不动
    md.write_text("\n".join(x for x in md.read_text(encoding="utf-8").splitlines() if "qqdb:luca" not in x), encoding="utf-8")
    w.sync()
    assert w.set_default("qqdb", True, apply_existing=True, dm=True) == 2
    assert settings.load()["default_dm_sources"] == ["qqdb"]
    assert settings.load()["default_all_sources"] == []
    assert json.loads(paths.allow_file("qqdb").read_text(encoding="utf-8")) == ["owen", "seth"]
    menu = {i["id"]: i for i in json.loads(paths.whitelist_state().read_text(encoding="utf-8"))["qqdb"]}
    assert menu["seth"]["dm"] is True and menu[G1["id"]]["dm"] is False
    w.set("qqdb", "seth", "off")                                         # 单独关掉的私聊不会被默认值改回来
    assert w.allowed_unit("qqdb", {"id": "seth", "name": "seth", "kind": "private"})[0] is False
    w.set_default("qqdb", False, dm=True)
    assert settings.load()["default_dm_sources"] == []
    assert json.loads(paths.allow_file("qqdb").read_text(encoding="utf-8")) == ["owen"]   # 关掉不回收


def test_deny_blocks_and_can_be_undone(memlog_env):
    s = Store()
    w = Whitelist(s)
    ch = {"id": "C0CCCCCCC03", "name": "alerts-warn", "kind": "private"}
    w.allowed_unit("slack", ch)
    w.set("slack", ch["id"], "related")
    w.set("slack", ch["id"], "deny")
    assert w.status("slack", ch["id"]) == "denied"
    assert w.allowed_unit("slack", ch)[0] is False
    assert "alerts-warn" not in _md()                                    # 拉黑的不再列出、不再提示
    assert json.loads(paths.allow_file("slack").read_text(encoding="utf-8")) == []
    assert json.loads(paths.scope_file("slack").read_text(encoding="utf-8")) == {}
    menu = {i["id"]: i for i in json.loads(paths.whitelist_state().read_text(encoding="utf-8"))["slack"]}
    assert menu[ch["id"]]["state"] == "deny"
    assert menu[ch["id"]]["allowed"] is False
    assert menu[ch["id"]]["new"] is False
    w.sync()
    assert w.status("slack", ch["id"]) == "denied"                         # 同步文件后仍是拉黑
    w.set("slack", ch["id"], "off")                                        # 菜单解除拉黑回到不记录
    assert w.status("slack", ch["id"]) == "pending"
    assert w.allowed_unit("slack", ch)[0] is False
    assert "- [ ] alerts-warn <!-- slack:C0CCCCCCC03 -->" in _md()
    w.set("slack", ch["id"], "all")                                        # 可以改回来
    assert w.allowed_unit("slack", ch) == (True, "all")
    with pytest.raises(ValueError):
        w.set("slack", ch["id"], "nope")
