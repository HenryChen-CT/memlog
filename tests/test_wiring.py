import json
import tomllib

import pytest

from memlog import wiring

BIN = "/opt/memlog/.venv/bin/memlog"
PY = "/opt/memlog/.venv/bin/python"


@pytest.fixture
def home(tmp_path):
    for d in (".claude", ".cursor", ".codex"):
        (tmp_path / d).mkdir()
    return tmp_path


def install(home, agents=None, **kw):
    return wiring.install(agents, env={}, home=home, command=BIN, python=PY, **kw)


def load(path):
    return json.loads(path.read_text(encoding="utf-8"))


def test_install_wires_all_three_agents(home):
    lines = install(home)
    assert [line[:1] for line in lines if not line.startswith(" ")] == ["✅", "✅", "✅"]

    claude = load(home / ".claude.json")["mcpServers"]["memlog"]
    assert claude == {"type": "stdio", "command": BIN, "args": ["mcp"], "env": {}}
    hooks = load(home / ".claude/settings.json")["hooks"]
    assert hooks["SessionStart"] == [{"hooks": [{"type": "command", "timeout": 5,
                                                 "command": f"{PY} -I -m memlog.hook session-start"}]}]
    assert hooks["UserPromptSubmit"][0]["hooks"][0]["command"] == f"{PY} -I -m memlog.hook prompt"

    assert load(home / ".cursor/mcp.json")["mcpServers"]["memlog"] == {"command": BIN, "args": ["mcp"]}
    cursor = load(home / ".cursor/hooks.json")
    assert cursor["version"] == 1
    assert cursor["hooks"]["sessionStart"] == [{"command": f"{PY} -I -m memlog.hook session-start", "timeout": 5}]
    # Cursor 也读 Claude Code 的 hook，按命令字符串去重：两边必须一字不差
    assert cursor["hooks"]["beforeSubmitPrompt"][0]["command"] == hooks["UserPromptSubmit"][0]["hooks"][0]["command"]

    codex = tomllib.loads((home / ".codex/config.toml").read_text(encoding="utf-8"))["mcp_servers"]["memlog"]
    assert codex == {"command": BIN, "args": ["mcp"]}
    assert load(home / ".codex/hooks.json")["hooks"]["UserPromptSubmit"][0]["hooks"][0]["type"] == "command"

    for agent in wiring.AGENTS:
        st = wiring.status(agent, env={}, home=home)
        assert st.detected and st.hooks == "ok"
        assert st.mcp == "stale"                    # /opt/memlog 不存在：登记的程序不在了


def test_install_twice_changes_nothing(home):
    install(home)
    before = {p: p.read_text(encoding="utf-8") for p in home.rglob("*") if p.is_file()}
    lines = install(home)
    assert all("已经接好" in line for line in lines if line.startswith("✅"))
    assert {p: p.read_text(encoding="utf-8") for p in home.rglob("*") if p.is_file()} == before


def test_keeps_what_the_user_already_has(home):
    (home / ".claude.json").write_text(json.dumps({"numStartups": 7, "mcpServers": {"other": {"command": "x"}}}), encoding="utf-8")
    (home / ".claude/settings.json").write_text(json.dumps(
        {"model": "opus", "hooks": {"SessionStart": [{"hooks": [{"type": "command", "command": "deja hook-context"}]}]}}), encoding="utf-8")
    (home / ".cursor/hooks.json").write_text(json.dumps(
        {"version": 1, "hooks": {"stop": [{"command": "orca.sh"}], "beforeSubmitPrompt": [{"command": "orca.sh"}]}}), encoding="utf-8")
    (home / ".codex/config.toml").write_text('model = "x"\n\n[mcp_servers.deja]\ncommand = "/opt/homebrew/bin/deja"\n'
                                             'args = ["mcp"]\n\n[projects."/a b"]\ntrust_level = "trusted"\n', encoding="utf-8")
    (home / ".codex/hooks.json").write_text(json.dumps(
        {"hooks": {"SessionStart": [{"matcher": "startup|resume", "hooks": [{"type": "command", "command": "deja"}]}]}}), encoding="utf-8")
    install(home)

    claude = load(home / ".claude.json")
    assert claude["numStartups"] == 7 and set(claude["mcpServers"]) == {"other", "memlog"}
    settings = load(home / ".claude/settings.json")
    assert settings["model"] == "opus" and len(settings["hooks"]["SessionStart"]) == 2
    assert settings["hooks"]["SessionStart"][0]["hooks"][0]["command"] == "deja hook-context"
    cursor = load(home / ".cursor/hooks.json")["hooks"]
    assert cursor["stop"] == [{"command": "orca.sh"}] and len(cursor["beforeSubmitPrompt"]) == 2
    config = tomllib.loads((home / ".codex/config.toml").read_text(encoding="utf-8"))
    assert config["model"] == "x" and set(config["mcp_servers"]) == {"deja", "memlog"}
    assert config["projects"]["/a b"]["trust_level"] == "trusted"
    # Codex 按位置记信任：别人的 hook 位置不能动，memlog 的追加在后面
    assert load(home / ".codex/hooks.json")["hooks"]["SessionStart"][0]["matcher"] == "startup|resume"
    assert load(home / ".claude.json.memlog-bak")["mcpServers"] == {"other": {"command": "x"}}   # 改之前有备份

    wiring.uninstall(env={}, home=home)
    assert load(home / ".claude.json") == {"numStartups": 7, "mcpServers": {"other": {"command": "x"}}}
    assert load(home / ".claude/settings.json")["hooks"] == {
        "SessionStart": [{"hooks": [{"type": "command", "command": "deja hook-context"}]}]}
    assert load(home / ".cursor/hooks.json")["hooks"]["beforeSubmitPrompt"] == [{"command": "orca.sh"}]
    assert set(tomllib.loads((home / ".codex/config.toml").read_text(encoding="utf-8"))["mcp_servers"]) == {"deja"}
    assert all("本来就没接" in line for line in wiring.uninstall(env={}, home=home))


def test_no_backup_for_files_install_created_or_on_uninstall(home):
    install(home)
    wiring.uninstall(env={}, home=home)
    assert list(home.rglob("*.memlog-bak")) == []           # 文件是 install 新建的：没有可备份的；撤掉时也不备份


def test_moved_repo_updates_commands_in_place(home):
    install(home)
    text = (home / ".codex/config.toml").read_text(encoding="utf-8")
    (home / ".codex/config.toml").write_text(text + 'startup_timeout_sec = 30\n\n[mcp_servers.memlog.tools.search_memory]\n'
                                                    'approval_mode = "approve"\n', encoding="utf-8")
    wiring.install(env={}, home=home, command="/new/bin/memlog", python="/new/bin/python")
    assert load(home / ".cursor/mcp.json")["mcpServers"]["memlog"]["command"] == "/new/bin/memlog"
    hooks = load(home / ".claude/settings.json")["hooks"]
    assert len(hooks["SessionStart"]) == 1 and hooks["SessionStart"][0]["hooks"][0]["command"].startswith("/new/bin/python ")
    codex = tomllib.loads((home / ".codex/config.toml").read_text(encoding="utf-8"))["mcp_servers"]["memlog"]
    assert codex["command"] == "/new/bin/memlog" and codex["startup_timeout_sec"] == 30      # 用户加的设置还在
    assert codex["tools"]["search_memory"]["approval_mode"] == "approve"


def test_only_detected_agents_and_named_ones(tmp_path):
    (tmp_path / ".cursor").mkdir()
    assert wiring.detected(env={}, home=tmp_path) == ["cursor"]
    lines = install(tmp_path)
    assert len(lines) == 1 and "Cursor" in lines[0]
    assert not (tmp_path / ".claude.json").exists() and not (tmp_path / ".codex").exists()
    install(tmp_path, ["codex"], hooks=False)                   # 点名就装，目录不在也建
    assert (tmp_path / ".codex/config.toml").exists() and not (tmp_path / ".codex/hooks.json").exists()
    assert wiring.status("claude-code", env={}, home=tmp_path).detected is False


def test_config_dirs_follow_each_agents_env(tmp_path):
    env = {"CLAUDE_CONFIG_DIR": str(tmp_path / "c"), "CURSOR_CONFIG_DIR": str(tmp_path / "u"),
           "CODEX_HOME": str(tmp_path / "x")}
    wiring.install(list(wiring.AGENTS), env=env, home=tmp_path / "nohome", command=BIN, python=PY)
    assert (tmp_path / "c/.claude.json").exists() and (tmp_path / "c/settings.json").exists()
    assert (tmp_path / "u/mcp.json").exists() and (tmp_path / "x/config.toml").exists()
    assert not (tmp_path / "nohome").exists()


def test_unreadable_file_is_reported_and_left_alone(home):
    (home / ".cursor/hooks.json").write_text('{"version": 1, // 注释\n "hooks": {}}', encoding="utf-8")
    (home / ".codex/config.toml").write_text("mcp_servers = { deja = { command = \"deja\" } }\n", encoding="utf-8")
    lines = install(home)
    assert sum(line.startswith("❌") for line in lines) == 2 and sum(line.startswith("✅") for line in lines) == 1
    assert "注释" in (home / ".cursor/hooks.json").read_text(encoding="utf-8")
    assert (home / ".codex/config.toml").read_text(encoding="utf-8").startswith("mcp_servers = {")
    assert wiring.status("cursor", env={}, home=home).notes          # doctor 能看到原因


def test_codex_hooks_wait_for_trust(home):
    lines = install(home, ["codex"])
    assert any("确认" in line for line in lines)
    st = wiring.status("codex", env={}, home=home)
    assert st.hooks == "ok" and any("还没在 Codex 里确认" in n for n in st.notes)
    hooks_file = home / ".codex/hooks.json"
    with (home / ".codex/config.toml").open("a", encoding="utf-8") as f:
        for event in ("session_start", "user_prompt_submit"):
            f.write(f'\n[hooks.state."{hooks_file}:{event}:0:0"]\nenabled = true\ntrusted_hash = "sha256:abc"\n')
    assert not any("确认" in n for n in wiring.status("codex", env={}, home=home).notes)
    assert all("确认" not in line for line in install(home, ["codex"]))


def test_project_level_claude_registration_counts(home):
    (home / ".claude.json").write_text(json.dumps({"projects": {"/x": {"mcpServers": {"memlog": {"command": "memlog"}}}}}), encoding="utf-8")
    assert wiring.status("claude-code", env={}, home=home).mcp == "ok"
