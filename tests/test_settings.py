import pytest

from memlog import config, paths, settings


def test_defaults_when_no_file(memlog_env):
    s = settings.load()
    assert s == {"disabled_sources": ["jira"], "notifications": True, "summary_enabled": False, "daily_at": "07:30",
                 "default_all_sources": [], "default_dm_sources": [],
                 "mention_anywhere_sources": ["slack"], "llm_provider": None, "llm_model": None}
    assert settings.source_enabled("wechat") is True


def test_set_and_reload(memlog_env):
    settings.set_source("wechat", False)
    settings.set_value("notifications", False)
    settings.set_value("daily_at", "08:00")
    s = settings.load()
    assert s["disabled_sources"] == ["wechat"] and s["notifications"] is False and s["daily_at"] == "08:00"
    assert settings.source_enabled("wechat") is False and settings.source_enabled("slack") is True
    settings.set_source("wechat", True)
    assert settings.load()["disabled_sources"] == []


def test_rejects_unknown_keys_and_values(memlog_env):
    with pytest.raises(ValueError):
        settings.set_value("model", "x")
    with pytest.raises(ValueError):
        settings.set_value("daily_at", "25:00")
    with pytest.raises(ValueError):
        settings.set_value("notifications", "maybe")


def test_corrupt_file_falls_back_to_defaults(memlog_env):
    paths.home().mkdir(parents=True, exist_ok=True)
    settings.path().write_text("{oops")
    assert settings.load()["notifications"] is True


def test_ui_daily_time_overrides_config_toml(memlog_env):
    paths.home().mkdir(parents=True, exist_ok=True)
    (paths.home() / "config.toml").write_text('[summary]\ndaily_at = "09:00"\n')
    assert config.load()["summary"]["daily_at"] == "09:00"        # 界面没设过：用 config.toml
    settings.set_value("daily_at", "07:00")
    assert config.load()["summary"]["daily_at"] == "07:00"        # 界面设过：界面优先
