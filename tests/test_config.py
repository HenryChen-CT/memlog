from memlog import config


def test_defaults_when_no_file(memlog_env):
    assert config.load()["hook"]["exclude_sources"] == []


def test_file_overrides_defaults(memlog_env):
    home, _ = memlog_env
    home.mkdir(parents=True, exist_ok=True)
    (home / "config.toml").write_text('[hook]\nexclude_sources = ["murmur"]\n[qq]\nmy_names = ["Rowan"]\n', encoding="utf-8")
    cfg = config.load()
    assert cfg["hook"]["exclude_sources"] == ["murmur"]
    assert cfg["qq"]["my_names"] == ["Rowan"]
