from datetime import datetime, timedelta, timezone

from memlog import paths
from memlog.health import Health
from memlog.plugin import Manifest
from memlog.store import Store


def ago(minutes):
    return (datetime.now(timezone.utc) - timedelta(minutes=minutes)).isoformat()


def test_stale_poll_plugin_alerts_once_per_hour(memlog_env):
    sent = []
    s = Store()
    m = Manifest(name="slack", kind="poll", command=[], dir=paths.REPO, stale_after=1800)
    s.health_update("slack", last_ok=ago(45), last_error="auth.test failed: invalid_auth")
    h = Health(s, [m], notify=lambda title, msg: sent.append(msg))
    h.evaluate()
    h.evaluate()
    assert len(sent) == 1 and "slack" in sent[0] and "invalid_auth" in sent[0]


def test_stream_plugin_uses_heartbeat(memlog_env):
    sent = []
    s = Store()
    m = Manifest(name="qq", kind="stream", command=[], dir=paths.REPO, stale_after=120)
    s.health_update("qq", last_heartbeat=ago(1))
    Health(s, [m], notify=lambda t, msg: sent.append(msg)).evaluate()
    assert sent == []


def test_status_page_written(memlog_env):
    s = Store()
    m = Manifest(name="qq", kind="stream", command=[], dir=paths.REPO)
    s.health_update("qq", last_heartbeat=ago(1))
    Health(s, [m], notify=lambda *a: None).write_status_page()
    page = (paths.vault_memlog_dir() / "状态.md").read_text(encoding="utf-8")
    assert "| qq |" in page


def test_status_page_is_only_rewritten_when_the_table_changes(memlog_env):
    import os
    s = Store()
    m = Manifest(name="qq", kind="stream", command=[], dir=paths.REPO)
    s.health_update("qq", last_heartbeat=ago(1))
    h = Health(s, [m], notify=lambda *a: None)
    h.write_status_page({"qq": 3})
    f = paths.vault_memlog_dir() / "状态.md"
    assert "| 3 |" in f.read_text(encoding="utf-8")
    os.utime(f, (1, 1))
    h.write_status_page({"qq": 3})
    assert f.stat().st_mtime == 1                    # 内容没变：不写
    h.write_status_page({"qq": 4})
    assert f.stat().st_mtime > 1 and "| 4 |" in f.read_text(encoding="utf-8")


def test_no_stale_alerts_while_paused(memlog_env):
    sent = []
    s = Store()
    m = Manifest(name="slack", kind="poll", command=[], dir=paths.REPO, stale_after=60)
    s.health_update("slack", last_ok=ago(45))
    Health(s, [m], notify=lambda t, msg: sent.append(msg)).evaluate(paused=True)
    assert sent == []


def test_status_json_and_alert_log(memlog_env):
    import json
    from memlog import pause
    s = Store()
    m = Manifest(name="slack", kind="poll", command=[], dir=paths.REPO, stale_after=1800)
    s.health_update("slack", last_ok=ago(45), last_error="网络不可用")
    h = Health(s, [m], notify=lambda *a: None)
    for i in range(60):
        h.last_sent.clear()
        h.alert(f"k{i}", f"提醒 {i}")
    pause.start(minutes=15)
    h.write_status_json(paused=pause.current())
    st = json.loads((paths.state_dir() / "status.json").read_text(encoding="utf-8"))
    assert st["paused"]["until"] and st["sources"][0]["name"] == "slack"
    assert st["sources"][0]["ok"] is False and st["sources"][0]["error"] == "网络不可用"
    lines = (paths.state_dir() / "alerts.jsonl").read_text(encoding="utf-8").splitlines()
    assert len(lines) == 50 and json.loads(lines[-1])["message"] == "提醒 59"


def test_disabled_source_no_alert_and_marked_in_status(memlog_env):
    import json
    from memlog import settings
    sent = []
    s = Store()
    m = Manifest(name="wechat", kind="stream", command=[], dir=paths.REPO, stale_after=60)
    s.health_update("wechat", last_heartbeat=ago(45))
    settings.set_source("wechat", False)
    h = Health(s, [m], notify=lambda t, msg: sent.append(msg))
    h.evaluate()
    h.write_status_json(None)
    h.write_status_page()
    assert sent == []
    src = json.loads((paths.state_dir() / "status.json").read_text(encoding="utf-8"))["sources"][0]
    assert src["enabled"] is False and src["ok"] is True          # 停用的源不算异常，图标不变红
    assert "已停用" in (paths.vault_memlog_dir() / "状态.md").read_text(encoding="utf-8")


def test_notifications_off_still_logs_alert(memlog_env):
    from memlog import settings
    sent = []
    settings.set_value("notifications", False)
    h = Health(Store(), [], notify=lambda t, msg: sent.append(msg))
    h.alert("k", "提醒")
    assert sent == []
    assert "提醒" in (paths.state_dir() / "alerts.jsonl").read_text(encoding="utf-8")


def test_no_stale_alerts_right_after_waking(memlog_env):
    # 合盖期间 DarkWake 每 15 分钟一次，醒来就报「已 1251 分钟没有成功」是误报（2026-11-02）
    sent = []
    s = Store()
    m = Manifest(name="slack", kind="poll", command=[], dir=paths.REPO, stale_after=60)
    s.health_update("slack", last_ok=ago(45))
    h = Health(s, [m], notify=lambda t, msg: sent.append(msg))
    h.evaluate(woke_recently=True)
    assert sent == []
    h.evaluate()                                  # 宽限期过了还没追上，照常报
    assert len(sent) == 1
