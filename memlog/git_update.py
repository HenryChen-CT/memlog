"""Windows 源码安装的一键更新（托盘「检查更新」和 `memlog update` 共用）。

官方发行包的更新引擎（updater.py）依赖 launchd 和 Swift 组件，只支持 macOS；Windows 按文档用 git 源码安装，
这里把「git pull + 重启核心」做成可以检查、确认和自动退回的一步。

约束和 updater.py 一致，不提供强制覆盖：
- 只从官方仓库的 main 快进；有本地改动、本地提交或不在 main 分支时拦下并说明原因。
- 依赖声明变了就拦下，不动用户的 .venv。
- 等核心空闲、确认旧进程退出后才改文件；新核心没写出新心跳就退回旧提交并重新启动。
"""
from __future__ import annotations

import json
import os
import re
import subprocess
import sys
import time
from datetime import datetime, timezone
from pathlib import Path
from typing import Any

from memlog import paths, updater
from memlog.updater import EXPECTED_REPO, UpdateError

BRANCH = "main"
TASK_NAME = "memlog-core"
GIT_TIMEOUT = 30.0
FETCH_TIMEOUT = 120.0
IDLE_TIMEOUT = 90.0
STOP_TIMEOUT = 25.0
HEALTH_TIMEOUT = 60.0
HEARTBEAT_FRESH = 30.0
MAX_COMMITS = 10
_REMOTE_RE = re.compile(rf"^(https://([^/@]+@)?github\.com/|git@github\.com:|ssh://git@github\.com/)"
                        rf"{re.escape(EXPECTED_REPO)}(\.git)?/?$", re.IGNORECASE)


def applies(repo: Path | None = None) -> bool:
    """Windows 上的 git 检出目录走这里；macOS 和发行包安装仍走 updater。"""
    return sys.platform == "win32" and ((repo or paths.REPO) / ".git").exists()


def _no_window() -> dict:
    return {"creationflags": getattr(subprocess, "CREATE_NO_WINDOW", 0)}


def _git(repo: Path, *args: str, timeout: float = GIT_TIMEOUT) -> str:
    env = {**os.environ, "GIT_TERMINAL_PROMPT": "0", "GCM_INTERACTIVE": "never", "LC_ALL": "C"}
    try:
        r = subprocess.run(["git", *args], cwd=str(repo), env=env, stdin=subprocess.DEVNULL, capture_output=True,
                           text=True, encoding="utf-8", errors="replace", timeout=timeout, **_no_window())
    except FileNotFoundError as e:
        raise UpdateError("git_missing", "没找到 git，请先安装 Git for Windows。") from e
    except subprocess.TimeoutExpired as e:
        raise UpdateError("timeout", f"git {args[0]} 超过 {int(timeout)} 秒没有完成，请检查网络后重试。") from e
    if r.returncode != 0:
        raise UpdateError("git_failed", f"git {args[0]} 失败：{(r.stderr or r.stdout).strip()[:400]}")
    return r.stdout.strip()


def _official_remote(repo: Path) -> str | None:
    for name in _git(repo, "remote").splitlines():
        if _REMOTE_RE.match(_git(repo, "remote", "get-url", "--", name)):
            return name
    return None


def _label(repo: Path, rev: str) -> str:
    """「0.4.0 (0597af3)」：两次发版之间版本号不变，带上提交号才分得清。"""
    return f"{_git(repo, 'show', f'{rev}:VERSION').strip().lstrip('vV')} ({_git(repo, 'rev-parse', '--short', rev)})"


def _block(code: str, message: str, details: list[str] | None = None) -> dict[str, Any]:
    return updater.BlockReason(code, message, details or []).to_dict()


def check(repo: Path | None = None) -> dict[str, Any]:
    """返回结构和 updater.check_for_updates 一致；会 fetch，但不改工作区。"""
    root = (repo or paths.REPO).resolve()
    current = updater.read_local_version(root)
    try:
        current = _label(root, "HEAD")
        remote = _official_remote(root)
        if remote is None:
            return {"status": "blocked", "current_version": current, "blocks": [_block(
                "untrusted_source", f"没有指向官方仓库 {EXPECTED_REPO} 的 git remote，不自动更新。")]}
        _git(root, "fetch", "--quiet", "--no-tags", remote, BRANCH, timeout=FETCH_TIMEOUT)
        target = _git(root, "rev-parse", "FETCH_HEAD")
        ahead, behind = map(int, _git(root, "rev-list", "--left-right", "--count", f"HEAD...{target}").split())
        if behind == 0:
            return {"status": "up_to_date", "current_version": current, "latest_version": current,
                    "message": f"已是最新版本（v{current}）。"}

        blocks = []
        branch = _git(root, "rev-parse", "--abbrev-ref", "HEAD")
        if branch != BRANCH:
            blocks.append(_block("not_on_main", f"当前在 {branch} 分支，一键更新只更新 {BRANCH}。"
                                                f"切回 {BRANCH}（git switch {BRANCH}）后再试。"))
        elif ahead:
            blocks.append(_block("local_commits", f"{BRANCH} 上有 {ahead} 个官方仓库没有的提交，不能直接快进，请手动合并。"))
        dirty = _git(root, "status", "--porcelain", "--untracked-files=no").splitlines()
        if dirty:
            blocks.append(_block("local_modifications", "有未提交的本地改动，为避免覆盖已停止更新。", dirty[:30]))
        old_deps, new_deps = (updater.dep_spec_from_text(_git(root, "show", f"{rev}:pyproject.toml"))
                              for rev in ("HEAD", target))
        if old_deps != new_deps:
            blocks.append(_block("dependencies_changed", "新版改了 Python 依赖，一键更新不改动 .venv。请关掉 agent 会话后手动运行："
                                                         "git pull，再运行 .venv\\Scripts\\python -m pip install -e ."))
        update = {
            "version": _label(root, target),
            "commit": target,
            "commit_count": behind,
            "release_notes": "\n".join(_git(root, "log", f"-{MAX_COMMITS}", "--no-merges", "--format=%s",
                                            f"HEAD..{target}").splitlines()),
            "release_notes_url": f"https://github.com/{EXPECTED_REPO}/compare/"
                                 f"{_git(root, 'rev-parse', 'HEAD')[:12]}...{target[:12]}",
        }
    except UpdateError as e:
        return {"status": "error", "code": e.code, "current_version": current, "message": e.message}
    return {"status": "blocked" if blocks else "available", "current_version": current,
            "latest_version": update["version"], "update": update, "blocks": blocks}


# ---- 核心进程 ----

def _heartbeat() -> dict:
    try:
        data = json.loads((paths.state_dir() / "refresh" / "core.heartbeat").read_text(encoding="utf-8"))
        return data if isinstance(data, dict) else {}
    except (OSError, ValueError):
        return {}


def _wait_exit(pid: int, timeout: float) -> bool:
    """等进程退出。不能用 os.kill(pid, 0)：Windows 上信号 0 是 CTRL_C_EVENT，会真的发出去。"""
    import ctypes
    from ctypes import wintypes
    k = ctypes.WinDLL("kernel32", use_last_error=True)
    k.OpenProcess.restype, k.OpenProcess.argtypes = wintypes.HANDLE, (wintypes.DWORD, wintypes.BOOL, wintypes.DWORD)
    k.WaitForSingleObject.argtypes = (wintypes.HANDLE, wintypes.DWORD)
    k.CloseHandle.argtypes = (wintypes.HANDLE,)
    handle = k.OpenProcess(0x00100000, False, pid)      # SYNCHRONIZE
    if not handle:
        return ctypes.get_last_error() == 87            # ERROR_INVALID_PARAMETER：没有这个进程
    try:
        return k.WaitForSingleObject(handle, int(timeout * 1000)) == 0
    finally:
        k.CloseHandle(handle)


class CoreTask:
    """计划任务里的核心进程。"""

    def _schtasks(self, *args: str) -> bool:
        try:
            return subprocess.run(["schtasks", *args, "/TN", TASK_NAME], check=False, capture_output=True, timeout=30,
                                  **_no_window()).returncode == 0
        except (OSError, subprocess.TimeoutExpired):
            return False

    def running_pid(self) -> int | None:
        hb = _heartbeat()
        try:
            fresh = time.time() - float(hb.get("at", 0)) <= HEARTBEAT_FRESH
            return int(hb["pid"]) if fresh and hb.get("pid") else None
        except (TypeError, ValueError):
            return None

    def installed(self) -> bool:
        return self._schtasks("/Query")

    def wait_idle(self, timeout: float = IDLE_TIMEOUT) -> None:
        deadline = time.monotonic() + timeout
        while blocks := updater.check_active_tasks():
            if time.monotonic() >= deadline:
                raise UpdateError(blocks[0].code, blocks[0].message, blocks[0].details)
            time.sleep(1)

    def stop(self, pid: int) -> None:
        self._schtasks("/End")
        if not _wait_exit(pid, STOP_TIMEOUT):
            raise UpdateError("service_stop_timeout", f"核心进程（PID {pid}）没有退出，未修改任何文件。")

    def start(self, old_pid: int) -> None:
        """启动并等到新进程写出新心跳。"""
        started = time.time()
        if not self._schtasks("/Run"):
            raise UpdateError("service_start_failed", f"计划任务 {TASK_NAME} 启动失败。")
        deadline = time.monotonic() + HEALTH_TIMEOUT
        while time.monotonic() < deadline:
            hb = _heartbeat()
            if hb.get("pid") not in (None, old_pid) and float(hb.get("at") or 0) >= started:
                return
            time.sleep(0.5)
        raise UpdateError("health_check_failed", f"新核心在 {int(HEALTH_TIMEOUT)} 秒内没有写出心跳。")


def _self_check(repo: Path) -> None:
    r = subprocess.run([sys.executable, "-c", "import memlog.cli, memlog.supervisor, memlog.mcp_server"], cwd=str(repo),
                       capture_output=True, text=True, encoding="utf-8", errors="replace", timeout=60, **_no_window())
    if r.returncode != 0:
        raise UpdateError("health_check_failed", f"新版模块加载失败：{r.stderr.strip()[-400:]}")


def apply(repo: Path | None = None, core: CoreTask | None = None) -> dict[str, Any]:
    root = (repo or paths.REPO).resolve()
    core = core or CoreTask()
    try:
        with updater.UpdateLock():
            return _apply_locked(root, core)
    except UpdateError as e:
        return {"status": "blocked", "code": e.code, "message": e.message}


def _apply_locked(root: Path, core: CoreTask) -> dict[str, Any]:
    res = check(root)
    if res["status"] != "available":
        return res
    old, target = _git(root, "rev-parse", "HEAD"), res["update"]["commit"]
    pid = core.running_pid()
    managed = pid is not None and core.installed()
    if pid is not None:
        core.wait_idle()
    backup = paths.home() / "backups" / "before-git-update.db"      # 只留最近一份
    updater._backup_sqlite(paths.db_path(), backup)

    stopped = swapped = False
    try:
        if managed:
            stopped = True                                          # /End 之后等超时也要重新拉起
            core.stop(pid)
        _git(root, "merge", "--ff-only", "--quiet", target)
        swapped = True
        _self_check(root)
        if managed:
            core.start(pid)
    except (UpdateError, OSError, subprocess.SubprocessError) as e:
        message, rolled_back = getattr(e, "message", str(e)), False
        try:
            if swapped:
                _git(root, "reset", "--keep", old)
                rolled_back = True
            if stopped:
                core.start(pid)
        except UpdateError as again:
            message += f"；恢复时又出错：{again.message}可以运行 memlog install-service 重新启动核心。"
        return {"status": "failed", "code": getattr(e, "code", "update_failed"), "message": message,
                "rolled_back": rolled_back}
    return {
        "status": "updated",
        "previous_version": res["current_version"],
        "new_version": res["latest_version"],
        "previous_commit": old,
        "backup_path": str(backup),
        "restart_needed": pid is not None and not managed,          # 前台运行的核心要用户自己重启
        "updated_at": datetime.now(timezone.utc).isoformat(),
    }
