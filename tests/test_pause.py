from datetime import datetime, timedelta, timezone

from memlog import pause


def test_not_paused_by_default(memlog_env):
    assert pause.current() is None


def test_pause_for_duration_and_expiry(memlog_env):
    now = datetime(2026, 10, 21, 8, 0, tzinfo=timezone.utc)
    pause.start(minutes=15, now=now)
    p = pause.current(now=now + timedelta(minutes=10))
    assert p and p["until"].startswith("2026-10-21T08:15")
    assert pause.current(now=now + timedelta(minutes=16)) is None      # 到期自动失效，文件被清掉
    assert not pause.path().exists()


def test_pause_until_resumed(memlog_env):
    pause.start(minutes=None)
    assert pause.current(now=datetime(2030, 1, 1, tzinfo=timezone.utc))["until"] is None
    pause.resume()
    assert pause.current() is None


def test_corrupt_file_counts_as_not_paused(memlog_env):
    pause.path().parent.mkdir(parents=True, exist_ok=True)
    pause.path().write_text("{oops", encoding="utf-8")
    assert pause.current() is None
