import json

from memlog import config


def test_defaults_when_no_file(memlog_env):
    cfg = config.load()
    assert cfg["summary"]["model"] == "claude-opus-5-5"
    assert cfg["summary"]["daily_at"] == "07:30"


def test_file_overrides_defaults(memlog_env):
    home, _ = memlog_env
    home.mkdir(parents=True, exist_ok=True)
    (home / "config.toml").write_text('[summary]\nmodel = "claude-sonnet-5-5"\n[qq]\nmy_names = ["Rowan"]\n')
    cfg = config.load()
    assert cfg["summary"]["model"] == "claude-sonnet-5-5"
    assert cfg["summary"]["daily_at"] == "07:30"        # 没写的键保留默认
    assert cfg["qq"]["my_names"] == ["Rowan"]


def test_vertex_settings_come_from_claude_code(memlog_env, tmp_path, monkeypatch):
    monkeypatch.setenv("HOME", str(tmp_path))
    for k in ("ANTHROPIC_VERTEX_PROJECT_ID", "CLOUD_ML_REGION", "GOOGLE_APPLICATION_CREDENTIALS"):
        monkeypatch.delenv(k, raising=False)
    (tmp_path / ".claude").mkdir()
    (tmp_path / ".claude/settings.json").write_text(json.dumps({"env": {
        "ANTHROPIC_VERTEX_PROJECT_ID": "proj", "CLOUD_ML_REGION": "global",
        "GOOGLE_APPLICATION_CREDENTIALS": "/x/sa.json"}}))
    assert config.vertex_settings() == {"project": "proj", "region": "global", "credentials": "/x/sa.json"}


def test_vertex_settings_config_file_wins(memlog_env, tmp_path, monkeypatch):
    monkeypatch.setenv("HOME", str(tmp_path))
    home, _ = memlog_env
    home.mkdir(parents=True, exist_ok=True)
    (home / "config.toml").write_text('[vertex]\nproject = "mine"\n')
    assert config.vertex_settings()["project"] == "mine"


def test_llm_provider_defaults_to_claude_code(memlog_env):
    assert config.load()["llm"]["provider"] == "claude-code"


def test_anthropic_key_config_file_wins(memlog_env, monkeypatch):
    monkeypatch.setenv("ANTHROPIC_API_KEY", "sk-ant-env")
    home, _ = memlog_env
    home.mkdir(parents=True, exist_ok=True)
    (home / "config.toml").write_text('[anthropic]\napi_key = "sk-ant-mine"\n')
    assert config.anthropic_api_key() == "sk-ant-mine"


def test_anthropic_key_falls_back_to_keychain(memlog_env, monkeypatch):
    import subprocess
    monkeypatch.delenv("ANTHROPIC_API_KEY", raising=False)
    monkeypatch.setattr(config, "claude_code_env", lambda: {})
    monkeypatch.setattr(subprocess, "run",
                        lambda *a, **k: subprocess.CompletedProcess(a, 0, "sk-ant-api-kc\n", ""))
    assert config.anthropic_api_key() == "sk-ant-api-kc"
    monkeypatch.setattr(subprocess, "run", lambda *a, **k: subprocess.CompletedProcess(a, 44, "", "not found"))
    assert config.anthropic_api_key() is None
