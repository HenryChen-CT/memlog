import json
import sys
from datetime import datetime, timedelta, timezone
from pathlib import Path

import pytest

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


def test_agents_wiring_is_reported_per_agent(tmp_path):
    from memlog import wiring
    for d in (".claude", ".cursor"):
        (tmp_path / d).mkdir()

    def checks():
        return {c.name: c for c in doctor.check_agents([wiring.status(a, env={}, home=tmp_path) for a in wiring.AGENTS])}
    got = checks()
    assert set(got) == {"接入 Claude Code", "接入 Cursor", "MCP 注册"}         # 没装的 Codex 不报
    assert got["MCP 注册"].status == doctor.FAIL and "memlog install" in got["MCP 注册"].detail

    wiring.install(["cursor"], env={}, home=tmp_path, command="memlog", python="python")
    got = checks()
    assert "MCP 注册" not in got                                              # 有一个接上就不算坏
    assert got["接入 Cursor"].status == doctor.OK and "hook 已接" in got["接入 Cursor"].detail
    assert got["接入 Claude Code"].status == doctor.WARN and "memlog install" in got["接入 Claude Code"].detail

    settings = tmp_path / ".claude/settings.json"
    settings.write_text('{"hooks": {"SessionStart": [{"hooks": [{"command": "python -m memlog.hook session-start"}]}]}}', encoding="utf-8")
    assert "hook 只接了一半" in checks()["接入 Claude Code"].detail               # 缺 prompt

    assert [c.status for c in doctor.check_agents([])] == [doctor.FAIL]        # 一个 agent 都没装


def test_report_summarizes():
    text = doctor.report([doctor.Check(doctor.OK, "a", "x"), doctor.Check(doctor.FAIL, "b", "y"),
                          doctor.Check(doctor.WARN, "c", "z")])
    assert "❌ b：y" in text and "1 项坏了，1 项要留意" in text


def test_doctor_run_checks_succeeds_under_active_write_lock(memlog_env, monkeypatch):
    """并发 doctor 回归：后台持有 SQLite 写锁且存在 name=NULL 的 handle 时，doctor 仍只读成功不报 database is locked。"""
    import sqlite3
    from memlog import paths
    from memlog.events import parse_event

    s = Store()
    s.upsert(parse_event({
        "id": "e1",
        "conversation": {"id": "c1", "name": "team-demo", "kind": "public"},
        "ts": "2026-12-22T08:00:00+00:00",
        "actor": {"id": "u1", "name": "Avery Lin"},
        "text": "hello world",
    }, source="slack"))
    s.db.execute(
        "insert into handles(source, actor_id, person_id, status, reason, name, updated_at) "
        "values (?,?,?,?,?,?,?)",
        ("qqdb", "ghost_actor", None, "suggested", "demo", None, "2026-12-22T08:00:00+00:00"),
    )
    s.db.commit()
    s.close_thread()

    # 隔离本机环境检查（launchctl / keychain / ollama / agent config）
    monkeypatch.setattr(doctor, "check_core", lambda: doctor.Check(doctor.OK, "核心进程", "运行中"))
    monkeypatch.setattr(doctor, "check_agents", lambda: [])
    monkeypatch.setattr(doctor, "check_qq_tools", lambda **kw: [])
    monkeypatch.setattr(doctor, "check_slack_tools", lambda **kw: [])
    monkeypatch.setattr("memlog.vector.embed", lambda texts, timeout=3: [[1.0, 0.0]])

    holder = sqlite3.connect(paths.db_path(), timeout=1)
    try:
        holder.execute("begin immediate")
        holder.execute("update health set last_error=last_error")
        checks = doctor.run_checks()
        assert checks
        assert any(c.name == "向量补算" for c in checks)
        assert any(c.name == "人员对应" for c in checks)
    finally:
        holder.rollback()
        holder.close()


@pytest.mark.skipif(sys.platform == "win32", reason="macOS-only POSIX executable bit check")
def test_check_slack_tools_missing_and_present(tmp_path, monkeypatch):
    monkeypatch.setattr(doctor, "REPO", tmp_path)
    (tmp_path / "bin").mkdir()

    # 1) 缺 bin/memlog-keychain 且无手工凭据 -> FAIL 并给出精确编译命令；缺 OCR -> WARN + build.sh image_ocr
    got = {c.name: c for c in doctor.check_slack_tools(env={}, cfg={})}
    assert got["Slack 钥匙串读取器"].status == doctor.FAIL
    assert "zsh sensors/build.sh keychain" in got["Slack 钥匙串读取器"].detail
    assert got["图片文字识别"].status == doctor.WARN
    assert "zsh sensors/build.sh image_ocr" in got["图片文字识别"].detail

    # 2) 有手工环境变量凭据或 config.toml [slack] 凭据时，缺 memlog-keychain 降级为 WARN
    got_env = {c.name: c for c in doctor.check_slack_tools(env={"MEMLOG_SLACK_COOKIE": "xoxd-demo"}, cfg={})}
    assert got_env["Slack 钥匙串读取器"].status == doctor.WARN
    assert "zsh sensors/build.sh keychain" in got_env["Slack 钥匙串读取器"].detail

    got_tok = {c.name: c for c in doctor.check_slack_tools(env={"MEMLOG_SLACK_TOKENS": "xoxc-demo"}, cfg={})}
    assert got_tok["Slack 钥匙串读取器"].status == doctor.WARN

    got_cfg = {c.name: c for c in doctor.check_slack_tools(env={}, cfg={"slack": {"cookie": "xoxd-cfg"}})}
    assert got_cfg["Slack 钥匙串读取器"].status == doctor.WARN

    got_cfg_tok = {c.name: c for c in doctor.check_slack_tools(env={}, cfg={"slack": {"tokens": ["xoxc-cfg"]}})}
    assert got_cfg_tok["Slack 钥匙串读取器"].status == doctor.WARN

    # 3) 存在但不可执行仍视为缺失
    kc = tmp_path / "bin" / "memlog-keychain"
    kc.write_bytes(b"#!/bin/sh\n")
    kc.chmod(0o644)
    got_nonexec = {c.name: c for c in doctor.check_slack_tools(env={}, cfg={})}
    assert got_nonexec["Slack 钥匙串读取器"].status == doctor.FAIL

    # 4) 两个二进制都存在且可执行 -> OK
    kc.chmod(0o755)
    ocr = tmp_path / "bin" / "memlog-image-ocr"
    ocr.write_bytes(b"#!/bin/sh\n")
    ocr.chmod(0o755)
    got_ok = {c.name: c for c in doctor.check_slack_tools(env={}, cfg={})}
    assert got_ok["Slack 钥匙串读取器"].status == doctor.OK
    assert got_ok["图片文字识别"].status == doctor.OK


@pytest.mark.skipif(sys.platform == "win32", reason="macOS-only POSIX executable bit check")
def test_check_qq_tools_ocr_missing_and_present(tmp_path, monkeypatch):
    import subprocess as _sp
    monkeypatch.setattr(doctor, "REPO", tmp_path)
    (tmp_path / "bin").mkdir()
    monkeypatch.setattr(doctor.subprocess, "run", lambda *a, **kw: _sp.CompletedProcess(a[0], 0, stdout="", stderr=""))

    got_missing = {c.name: c for c in doctor.check_qq_tools()}
    assert got_missing["图片文字识别"].status == doctor.WARN
    assert "zsh sensors/build.sh image_ocr" in got_missing["图片文字识别"].detail
    assert got_missing["QQ 数据库 key"].status == doctor.OK

    ocr = tmp_path / "bin" / "memlog-image-ocr"
    ocr.write_bytes(b"#!/bin/sh\n")
    ocr.chmod(0o755)
    got_present = {c.name: c for c in doctor.check_qq_tools()}
    assert got_present["图片文字识别"].status == doctor.OK


