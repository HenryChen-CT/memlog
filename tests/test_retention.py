import json
from datetime import datetime, timezone

from memlog import paths
from memlog.events import parse_event
from memlog.plugin import Manifest
from memlog.retention import apply_retention
from memlog.store import Store


def m(name, days):
    return Manifest(name=name, kind="poll", command=["x"], dir=paths.REPO, retention_days=days)


def put(s, source, id, ts):
    s.upsert(parse_event({"id": id, "conversation": {"id": "c", "name": "c", "kind": "ticket"}, "ts": ts,
                          "actor": {"id": "a", "name": "a"}, "text": "x"}, source=source))


def test_applies_once_a_day_with_first_backup(memlog_env):
    s = Store()
    put(s, "jira", "old", "2026-09-01T00:00:00+00:00")
    put(s, "jira", "new", "2026-10-20T00:00:00+00:00")
    put(s, "slack", "old", "2026-09-01T00:00:00+00:00")
    now = datetime(2026, 10, 22, 2, 0, tzinfo=timezone.utc)
    out = apply_retention(s, [m("jira", 30), m("slack", None)], now=now)
    assert out == {"jira": 1}
    assert s.get("jira", "old") is None and s.get("slack", "old")
    assert list(paths.state_dir().glob("backup-*-before-retention.db"))
    assert apply_retention(s, [m("jira", 30)], now=now) == {}            # 同一天不再跑
    put(s, "jira", "old2", "2026-09-10T00:00:00+00:00")
    later = datetime(2026, 10, 23, 2, 0, tzinfo=timezone.utc)
    assert apply_retention(s, [m("jira", 30)], now=later) == {"jira": 1}
    assert len(list(paths.state_dir().glob("backup-*-before-retention.db"))) == 1   # 只在第一次备份
    log = (paths.log_dir() / "retention.log").read_text(encoding="utf-8").strip().splitlines()
    assert len(log) == 2 and json.loads(log[-1])["deleted"] == 1


def test_manifest_reads_retention_days(tmp_path):
    from memlog.plugin import load_manifest
    (tmp_path / "manifest.toml").write_text('name = "j"\nkind = "poll"\ncommand = ["x"]\nretention_days = 30\n', encoding="utf-8")
    assert load_manifest(tmp_path).retention_days == 30


def test_retention_cleans_expired_slack_images(memlog_env):
    import os
    s = Store()
    img_dir = paths.state_dir() / "slack" / "images" / "2026-06"
    img_dir.mkdir(parents=True)
    old_img = img_dir / "F_OLD.png"
    fresh_img = img_dir / "F_NEW.png"
    old_img.write_bytes(b"old")
    fresh_img.write_bytes(b"new")
    now = datetime(2026, 10, 22, 2, 0, tzinfo=timezone.utc)
    old_ts = now.timestamp() - 95 * 86400
    new_ts = now.timestamp() - 5 * 86400
    os.utime(old_img, (old_ts, old_ts))
    os.utime(fresh_img, (new_ts, new_ts))

    out = apply_retention(s, [m("slack", None)], now=now)
    assert out == {"slack_images": 1}
    assert not old_img.exists() and fresh_img.exists()
