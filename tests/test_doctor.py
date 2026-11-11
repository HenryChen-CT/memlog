import json
from datetime import datetime, timedelta, timezone
from pathlib import Path

from memlog import doctor
from memlog.health import active_error
from memlog.plugin import Manifest
from memlog.store import Store


def ago(minutes):
    return (datetime.now(timezone.utc) - timedelta(minutes=minutes)).isoformat()


def test_active_error_ignores_errors_before_last_success():
    assert active_error({"last_error": "timeout", "last_error_at": ago(30), "last_ok": ago(5)}) is None
    assert active_error({"last_error": "timeout", "last_error_at": ago(5), "last_ok": ago(30)}) == "timeout"
    assert active_error({"last_error": "exit 1", "last_ok": None}) == "exit 1"


def test_sources_fresh_stale_and_recovered(memlog_env):
    from memlog import settings
    settings.set_source("jira", True)       # 开源版默认停用 Jira
    s = Store()
    s.health_update("slack", last_ok=ago(3), last_error="timeout after 900s", last_error_at=ago(60))
    s.health_update("jira", last_ok=ago(200), last_error="exit 1", last_error_at=ago(100))
    s.health_update("qqdb", last_ok=ago(3), last_error="I/O", last_error_at=ago(1))
    ms = [Manifest(name=n, kind="poll", command=["true"], dir=Path("."), stale_after=1800)
          for n in ("slack", "jira", "qqdb", "never")]
    got = {c.name: c for c in doctor.check_sources(s, ms)}
    assert got["来源 slack"].status == doctor.OK and "timeout" not in got["来源 slack"].detail   # 已恢复不报
    assert got["来源 jira"].status == doctor.FAIL and "exit 1" in got["来源 jira"].detail
    assert got["来源 qqdb"].status == doctor.WARN
    assert got["来源 never"].status == doctor.FAIL and "从未成功" in got["来源 never"].detail


def test_hooks_and_mcp_registration(tmp_path):
    settings = tmp_path / "settings.json"
    settings.write_text('{"hooks": {"SessionStart": [{"command": "python -m memlog.hook session-start"}]}}')
    assert doctor.check_hooks(settings).status == doctor.WARN          # 缺 prompt
    claude = tmp_path / ".claude.json"
    claude.write_text(json.dumps({"projects": {"/x": {"mcpServers": {"memlog": {}}}}}))
    assert doctor.check_mcp(claude).status == doctor.OK
    claude.write_text(json.dumps({"mcpServers": {}}))
    assert doctor.check_mcp(claude).status == doctor.FAIL


def test_report_summarizes():
    text = doctor.report([doctor.Check(doctor.OK, "a", "x"), doctor.Check(doctor.FAIL, "b", "y"),
                          doctor.Check(doctor.WARN, "c", "z")])
    assert "❌ b：y" in text and "1 项坏了，1 项要留意" in text
