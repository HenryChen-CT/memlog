import json
from memlog.cli import main
from memlog.events import parse_event
from memlog.store import Store


def test_forget_dry_run_and_real(memlog_env, capsys):
    s = Store()
    s.upsert(parse_event({"id": "m1", "conversation": {"id": "g1", "name": "群", "kind": "group"},
                          "ts": "2026-10-20T03:00:00+00:00", "actor": {}, "text": "x"}, source="qq"))
    assert main(["forget", "--source", "qq", "--conversation", "g1", "--dry-run"]) == 0
    assert "1" in capsys.readouterr().out
    assert Store().get("qq", "m1") is not None
    assert main(["forget", "--source", "qq", "--conversation", "g1"]) == 0
    assert Store().get("qq", "m1") is None


def test_person_command_prints_json(memlog_env, capsys):
    s = Store()
    s.upsert(parse_event({"id": "m1", "conversation": {"id": "D1", "name": "Quinn Li", "kind": "dm"},
                          "ts": "2026-10-20T03:00:00+00:00", "actor": {"id": "U1", "name": "Quinn Li"}, "text": "x"},
                         source="slack"))
    assert main(["person", "slack", "U1"]) == 0
    out = json.loads(capsys.readouterr().out)
    assert (out["name"], out["status"], out["accounts"][0]["actor_id"]) == ("Quinn Li", "confirmed", "U1")
    assert main(["person", "qq", "u_nobody"]) == 0
    assert json.loads(capsys.readouterr().out)["status"] == "unknown"


def test_status_runs(memlog_env, capsys):
    assert main(["status"]) == 0


def test_mcp_command_dispatches(memlog_env, monkeypatch):
    called = []
    from memlog import mcp_server
    monkeypatch.setattr(mcp_server, "run", lambda: called.append(True))
    assert main(["mcp"]) == 0
    assert called == [True]


def test_pause_and_resume_commands(memlog_env):
    from memlog import pause
    assert main(["pause", "15m"]) == 0 and pause.current()["until"]
    assert main(["pause", "forever"]) == 0 and pause.current()["until"] is None
    assert main(["resume"]) == 0 and pause.current() is None


def test_whitelist_command(memlog_env):
    from memlog import paths
    from memlog.store import Store
    from memlog.whitelist import Whitelist
    Whitelist(Store(), required={"qq"}).allowed("qq", {"id": "Infra Team", "name": "Infra Team", "kind": "group"})
    assert main(["whitelist", "qq", "Infra Team", "on"]) == 0
    assert json.loads(paths.allow_file("qq").read_text(encoding="utf-8")) == ["Infra Team"]
    assert main(["whitelist", "qq", "Infra Team", "off"]) == 0
    assert json.loads(paths.allow_file("qq").read_text(encoding="utf-8")) == []
    assert main(["whitelist", "qq", "没有这个群", "on"]) == 1


def test_whitelist_three_states_and_purge(memlog_env, capsys):
    from memlog import paths
    from memlog.whitelist import Whitelist

    s = Store()
    conv = {"id": "C1", "name": "general", "kind": "public"}
    Whitelist(s).allowed("slack", conv)
    s.upsert(parse_event({"id": "m1", "conversation": conv, "ts": "2026-10-22T00:00:00+00:00",
                          "actor": {"id": "u", "name": "x"}, "text": "hi"}, source="slack"))

    assert main(["whitelist", "slack", "C1", "related"]) == 0
    assert json.loads(paths.scope_file("slack").read_text(encoding="utf-8")) == {"C1": "related"}
    assert main(["whitelist", "slack", "C1", "all"]) == 0
    assert json.loads(paths.allow_file("slack").read_text(encoding="utf-8")) == ["C1"]
    assert main(["whitelist", "slack", "C1", "on"]) == 0               # 旧写法 = all
    assert json.loads(paths.scope_file("slack").read_text(encoding="utf-8")) == {"C1": "all"}

    assert main(["whitelist", "slack", "C1", "all", "--purge"]) == 1   # --purge 只在 off 时有效
    assert main(["whitelist", "slack", "C1", "off", "--purge"]) == 0
    assert "1 条历史" in capsys.readouterr().out
    assert s.db.execute("select count(*) from events where source='slack'").fetchone()[0] == 0
    assert main(["whitelist", "slack", "不存在", "off"]) == 1


def test_source_and_setting_commands(memlog_env):
    from memlog import settings
    assert main(["source", "slack", "off"]) == 0 and settings.source_enabled("slack") is False
    assert main(["source", "slack", "on"]) == 0 and settings.source_enabled("slack") is True
    assert main(["source", "no-such-source", "on"]) == 1
    assert main(["setting", "notifications", "off"]) == 0 and settings.load()["notifications"] is False
    assert main(["setting", "notifications", "maybe"]) == 1


def test_whitelist_default_command(memlog_env):
    from memlog import settings
    assert main(["whitelist-default", "claude-session", "on"]) == 0
    assert settings.load()["default_all_sources"] == ["claude-session"]
    assert main(["whitelist-default", "claude-session", "off"]) == 0
    assert settings.load()["default_all_sources"] == []
    assert main(["whitelist-default", "qqdb", "on", "--dm"]) == 0
    assert settings.load()["default_dm_sources"] == ["qqdb"]
    assert settings.load()["default_all_sources"] == []


def test_topic_command_prints_json(memlog_env, capsys):
    from memlog import paths
    paths.home().mkdir(parents=True, exist_ok=True)
    (paths.home() / "config.toml").write_text('[refs]\nprefixes = ["PRJ"]\n', encoding="utf-8")
    s = Store()
    s.upsert(parse_event({"id": "s1", "conversation": {"id": "C1", "name": "dev", "kind": "public"},
                          "ts": "2026-12-10T08:00:00+00:00", "actor": {"id": "U1", "name": "Quinn"},
                          "text": "PRJ-7 开始看", "thread_id": "t1"}, source="slack"))
    s.upsert(parse_event({"id": "s2", "conversation": {"id": "C1", "name": "dev", "kind": "public"},
                          "ts": "2026-12-10T08:01:00+00:00", "actor": {"id": "U2", "name": "Dana"},
                          "text": "收到", "thread_id": "t1"}, source="slack"))
    assert main(["topic", "PRJ-7", "--json"]) == 0
    out = json.loads(capsys.readouterr().out)
    assert [(e["id"], e["how"]) for e in out] == [("s1", "direct"), ("s2", "thread")]

