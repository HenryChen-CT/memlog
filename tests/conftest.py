import pytest


@pytest.fixture
def memlog_env(tmp_path, monkeypatch):
    home = tmp_path / "home"
    vault = tmp_path / "vault"
    monkeypatch.setenv("MEMLOG_HOME", str(home))
    monkeypatch.setenv("MEMLOG_VAULT", str(vault))
    return home, vault


@pytest.fixture(autouse=True)
def no_real_dock_badge(monkeypatch):
    """测试里不去读真实的 Dock 角标（结果随这台机器上 QQ 的状态变）。"""
    from memlog import badge
    monkeypatch.setattr(badge, "read_label", lambda bundle, run=None: None)


@pytest.fixture
def local_tz(monkeypatch):
    """把本地时区固定为 Asia/Shanghai，小时 / 日期划分的测试才稳定。"""
    import time
    if not hasattr(time, "tzset"):
        pytest.skip("time.tzset is POSIX-only")
    monkeypatch.setenv("TZ", "Asia/Shanghai")
    time.tzset()
    yield
    monkeypatch.undo()
    time.tzset()
