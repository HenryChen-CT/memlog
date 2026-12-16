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
    assert s["disabled_sources"] == ["wechat"] and s["notifications"] is False
    assert settings.source_enabled("wechat") is False and settings.source_enabled("slack") is True
    settings.set_source("wechat", True)
    assert settings.load()["disabled_sources"] == []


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
