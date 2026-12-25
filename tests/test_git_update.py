import shutil
import subprocess
import sys

import pytest

from memlog import git_update, tray, updater
from memlog.cli import main
from memlog.updater import UpdateError

pytestmark = pytest.mark.skipif(shutil.which("git") is None, reason="needs git")

PYPROJECT = '[project]\nname = "memlog"\ndependencies = ["numpy>=2"]\n'


def _git(cwd, *args):
    r = subprocess.run(["git", "-c", "user.name=t", "-c", "user.email=t@example.com", "-c", "commit.gpgsign=false", *args],
                       cwd=cwd, check=True, capture_output=True, text=True, encoding="utf-8")
    return r.stdout.strip()


def _commit(repo, message, **files):
    for name, text in files.items():
        (repo / name.replace("__", ".")).write_text(text, encoding="utf-8")
    _git(repo, "add", "-A")
    _git(repo, "commit", "-q", "-m", message)
    return _git(repo, "rev-parse", "HEAD")


class FakeCore:
    def __init__(self, pid=100, installed=True, fail_start=0, fail_stop=False, busy=False):
        self.pid, self.is_installed, self.fail_start = pid, installed, fail_start
        self.fail_stop, self.busy, self.calls = fail_stop, busy, []

    def running_pid(self):
        return self.pid

    def installed(self):
        return self.is_installed

    def wait_idle(self):
        if self.busy:
            raise UpdateError("active_poll_tasks", "后台正在执行采集任务")

    def stop(self, pid):
        self.calls.append("stop")
        if self.fail_stop:
            raise UpdateError("service_stop_timeout", "没有退出")

    def start(self, old_pid):
        self.calls.append("start")
        if self.fail_start:
            self.fail_start -= 1
            raise UpdateError("health_check_failed", "没有心跳")


@pytest.fixture
def repos(tmp_path, memlog_env, monkeypatch):
    """upstream 是「官方仓库」，local 是用户的检出。"""
    upstream, local = tmp_path / "upstream", tmp_path / "local"
    upstream.mkdir()
    _git(upstream, "init", "-q", "-b", "main")
    _commit(upstream, "first", VERSION="0.4.0\n", pyproject__toml=PYPROJECT)
    _git(tmp_path, "clone", "-q", str(upstream), str(local))
    monkeypatch.setattr(git_update, "_official_remote", lambda repo: "origin")
    monkeypatch.setattr(git_update, "_self_check", lambda repo: None)
    return upstream, local


def _head(repo):
    return _git(repo, "rev-parse", "HEAD")


def _codes(res):
    return [b["code"] for b in res["blocks"]]


@pytest.mark.parametrize("url,ok", [
    ("https://github.com/HenryChen-CT/memlog", True),
    ("https://github.com/HenryChen-CT/memlog.git", True),
    ("git@github.com:HenryChen-CT/memlog.git", True),
    ("https://github.com/someone/memlog.git", False),
    ("https://github.com.example.com/HenryChen-CT/memlog", False),
    ("https://example.com/github.com/HenryChen-CT/memlog", False),
    ("http://github.com/HenryChen-CT/memlog", False),
])
def test_only_official_remote_is_trusted(tmp_path, url, ok):
    _git(tmp_path, "init", "-q")
    _git(tmp_path, "remote", "add", "some-name", url)
    assert git_update._official_remote(tmp_path) == ("some-name" if ok else None)


def test_up_to_date_then_available(repos):
    upstream, local = repos
    assert git_update.check(local)["status"] == "up_to_date"
    new = _commit(upstream, "修复一个问题", VERSION="0.5.0\n")
    before = _head(local)
    res = git_update.check(local)
    assert res["status"] == "available" and res["update"]["commit"] == new
    assert res["latest_version"].startswith("0.5.0 (") and "修复一个问题" in res["update"]["release_notes"]
    assert _head(local) == before                                # 检查不改工作区


def test_apply_fast_forwards_and_restarts_core(repos):
    upstream, local = repos
    new = _commit(upstream, "second", VERSION="0.5.0\n")
    core = FakeCore()
    res = git_update.apply(local, core)
    assert res["status"] == "updated" and res["restart_needed"] is False
    assert _head(local) == new and core.calls == ["stop", "start"]


def test_apply_without_running_core_leaves_it_stopped(repos):
    upstream, local = repos
    new = _commit(upstream, "second", VERSION="0.5.0\n")
    core = FakeCore(pid=None)
    assert git_update.apply(local, core)["status"] == "updated"
    assert _head(local) == new and core.calls == []


def test_foreground_core_is_left_to_the_user(repos):
    upstream, local = repos
    _commit(upstream, "second", VERSION="0.5.0\n")
    core = FakeCore(installed=False)
    assert git_update.apply(local, core)["restart_needed"] is True
    assert core.calls == []


def test_failed_start_rolls_back_and_starts_old_version(repos):
    upstream, local = repos
    old = _head(local)
    _commit(upstream, "broken", VERSION="0.5.0\n")
    core = FakeCore(fail_start=1)
    res = git_update.apply(local, core)
    assert res["status"] == "failed" and res["rolled_back"] is True
    assert _head(local) == old and (local / "VERSION").read_text(encoding="utf-8").strip() == "0.4.0"
    assert core.calls == ["stop", "start", "start"]


def test_core_that_will_not_stop_changes_nothing(repos):
    upstream, local = repos
    old = _head(local)
    _commit(upstream, "second", VERSION="0.5.0\n")
    core = FakeCore(fail_stop=True)
    res = git_update.apply(local, core)
    assert res["status"] == "failed" and res["rolled_back"] is False
    assert _head(local) == old and core.calls == ["stop", "start"]


def test_busy_core_blocks_before_anything_is_touched(repos):
    upstream, local = repos
    old = _head(local)
    _commit(upstream, "second", VERSION="0.5.0\n")
    core = FakeCore(busy=True)
    res = git_update.apply(local, core)
    assert res["status"] == "blocked" and res["code"] == "active_poll_tasks"
    assert _head(local) == old and core.calls == []


def test_blocks_local_edits_other_branch_and_local_commits(repos):
    upstream, local = repos
    _commit(upstream, "second", VERSION="0.5.0\n")
    (local / "VERSION").write_text("mine\n", encoding="utf-8")
    assert _codes(git_update.check(local)) == ["local_modifications"]
    core = FakeCore()
    assert git_update.apply(local, core)["status"] == "blocked"
    assert (local / "VERSION").read_text(encoding="utf-8") == "mine\n" and core.calls == []
    _git(local, "checkout", "-q", "--", "VERSION")
    _git(local, "switch", "-q", "-c", "feature")
    assert _codes(git_update.check(local)) == ["not_on_main"]
    _git(local, "switch", "-q", "main")
    _commit(local, "my commit", notes__txt="x")
    assert _codes(git_update.check(local)) == ["local_commits"]


def test_untracked_files_do_not_block(repos):
    upstream, local = repos
    _commit(upstream, "second", VERSION="0.5.0\n")
    (local / "my-notes.txt").write_text("x", encoding="utf-8")
    assert git_update.apply(local, FakeCore())["status"] == "updated"
    assert (local / "my-notes.txt").exists()


def test_blocks_dependency_change(repos):
    upstream, local = repos
    _commit(upstream, "deps", pyproject__toml=PYPROJECT.replace("numpy>=2", "numpy>=3"))
    assert _codes(git_update.check(local)) == ["dependencies_changed"]


def test_unknown_remote_and_network_errors_are_reported(repos, monkeypatch):
    upstream, local = repos
    shutil.move(str(upstream), str(upstream) + "-gone")
    res = git_update.check(local)
    assert res["status"] == "error" and res["code"] == "git_failed"
    monkeypatch.setattr(git_update, "_official_remote", lambda repo: None)
    assert _codes(git_update.check(local)) == ["untrusted_source"]


def test_cli_routes_git_installs(monkeypatch, capsys):
    monkeypatch.setattr(git_update, "applies", lambda: True)
    monkeypatch.setattr(git_update, "check", lambda: {"status": "up_to_date", "message": "from git"})
    monkeypatch.setattr(updater, "check_for_updates", lambda: pytest.fail("不该走发行包更新"))
    assert main(["update", "check"]) == 0
    assert "from git" in capsys.readouterr().out


@pytest.mark.skipif(sys.platform != "win32", reason="Win32 API")
def test_wait_exit():
    p = subprocess.Popen([sys.executable, "-c", "import time; time.sleep(30)"])
    try:
        assert git_update._wait_exit(p.pid, 0.2) is False
        assert p.poll() is None                                  # 检查本身不能把进程弄死
    finally:
        p.kill()
    assert git_update._wait_exit(p.pid, 5) is True


# ---- 托盘弹窗 ----

def test_tray_prompt_texts(repos):
    upstream, local = repos
    _commit(upstream, "新功能", VERSION="0.5.0\n")
    text, can_update = tray.update_prompt(git_update.check(local))
    assert can_update and "新功能" in text and "0.5.0" in text
    _git(local, "switch", "-q", "-c", "feature")
    text, can_update = tray.update_prompt(git_update.check(local))
    assert not can_update and "feature" in text
    assert tray.update_prompt({"status": "error", "message": "断网"}) == ("断网", False)
    assert "已退回旧版" in tray.update_result({"status": "failed", "rolled_back": True, "message": "x"})


def test_tray_menu_hides_update_button_while_updating():
    ids = [item[0] for item in tray.build_menu({"label": "运行中"}, [], False) if item]
    assert tray.CMD_UPDATE in ids
    ids = [item[0] for item in tray.build_menu({"label": "运行中"}, [], False, updating=True) if item]
    assert tray.CMD_UPDATE not in ids
