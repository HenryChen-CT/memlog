import pytest

from memlog import paths, settings


def test_defaults_when_no_file(memlog_env):
    s = settings.load()
    assert s == {"disabled_sources": ["jira"], "notifications": True,
                 "default_all_sources": [], "default_dm_sources": [],
                 "mention_anywhere_sources": ["slack"]}
    assert settings.source_enabled("wechat") is True


def test_set_and_reload(memlog_env):
    settings.set_source("wechat", False)
    settings.set_value("notifications", False)
    s = settings.load()
    # 停用一个来源，不能顺带把默认停用的 Jira 打开
    assert s["disabled_sources"] == ["jira", "wechat"] and s["notifications"] is False
    assert settings.source_enabled("wechat") is False and settings.source_enabled("slack") is True
    settings.set_source("wechat", True)
    assert settings.load()["disabled_sources"] == ["jira"]
    settings.set_source("jira", True)
    assert settings.load()["disabled_sources"] == []


ALL = ["claude-session", "jira", "qqdb", "slack"]


def test_fresh_install_only_runs_agent_sessions(memlog_env):
    assert settings.adopt_sources(ALL) == ["qqdb", "slack"]          # jira 本来就停用
    assert settings.load()["disabled_sources"] == ["jira", "qqdb", "slack"]
    assert settings.source_enabled("claude-session") is True
    assert settings.adopt_sources(ALL) == []                          # 第二次不再动


def test_sources_the_user_turned_on_stay_on(memlog_env):
    settings.adopt_sources(ALL)
    settings.set_source("slack", True)
    assert settings.adopt_sources(ALL) == []
    assert settings.load()["disabled_sources"] == ["jira", "qqdb"]


def test_a_plugin_added_later_starts_disabled(memlog_env):
    settings.adopt_sources(ALL)
    settings.set_source("slack", True)
    assert settings.adopt_sources(ALL + ["wechat"]) == ["wechat"]
    assert settings.load()["disabled_sources"] == ["jira", "qqdb", "wechat"]


def test_upgrade_keeps_sources_that_already_worked(memlog_env):
    """旧版本升级上来：settings.json 里没有 known_sources。采到过数据的来源保持原样，没成功过的才停用。"""
    settings.set_source("wechat", False)
    settings.set_source("jira", True)                                 # 旧安装：用户接了 Jira，停了微信
    assert settings.load()["disabled_sources"] == ["wechat"]
    off = settings.adopt_sources(ALL + ["wechat"], worked={"slack", "jira", "claude-session", "wechat"})
    assert off == ["qqdb"]                                            # 从没成功过的 QQ 插件不再每轮空跑
    assert settings.load()["disabled_sources"] == ["qqdb", "wechat"]


def test_adopt_reads_the_health_table(memlog_env):
    from types import SimpleNamespace as NS
    rows = [{"plugin": "slack", "last_ok": "2026-12-01T00:00:00+00:00", "last_heartbeat": None},
            {"plugin": "murmur", "last_ok": None, "last_heartbeat": "2026-12-01T00:00:00+00:00"},
            {"plugin": "qqdb", "last_ok": None, "last_heartbeat": None}]
    store = NS(health=lambda: rows)
    off = settings.adopt(store, [NS(name=n) for n in ("claude-session", "murmur", "qqdb", "slack")])
    assert off == ["qqdb"] and settings.load()["disabled_sources"] == ["jira", "qqdb"]


def test_rejects_unknown_keys_and_values(memlog_env):
    for key in ("model", "summary_enabled", "daily_at", "llm_provider"):
        with pytest.raises(ValueError):
            settings.set_value(key, "x")
    with pytest.raises(ValueError):
        settings.set_value("notifications", "maybe")


def test_corrupt_file_falls_back_to_defaults(memlog_env):
    paths.home().mkdir(parents=True, exist_ok=True)
    settings.path().write_text("{oops")
    assert settings.load()["notifications"] is True


def test_keys_left_by_older_versions_are_ignored(memlog_env):
    paths.home().mkdir(parents=True, exist_ok=True)
    settings.path().write_text('{"summary_enabled": true, "llm_provider": "copilot", "notifications": false}')
    assert settings.load() == {**settings.DEFAULTS, "notifications": False}
