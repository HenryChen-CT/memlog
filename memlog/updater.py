"""memlog OSS 公开版一键更新引擎（CLI 与菜单栏共用）。

设计约束：
- 首版仅支持可验证的官方发行包标准 OSS 安装（HenryChen-CT/memlog，不含 .git 源码检出）；私有版、源码开发仓与 git 检出目录一律拦截并说明原因。
- 不提供强制覆盖：缺少可信清单、来源未知、未识别本地改动、不兼容安装方式或运行环境、首版不可靠回滚的依赖/schema 变化，一律阻断并给出明确说明（旧安装提供安全迁移指引）。
- 严格保护用户资产：自定义插件（plugins/<custom>/）、MEMLOG_HOME（配置、数据库、state）、MEMLOG_VAULT、.venv 环境与可选依赖、自定义签名、Agent MCP/hook 接线一律不被静默覆盖。
- 服务控制可靠核实：通过 launchctl 记录实际运行状态并逐项停启；不忽略 bootout 返回值；无法确认全部目标服务停机绝不写文件；部分停止失败先恢复已停项；启服后核实新 PID、菜单栏运行态与新时间戳心跳（拒绝旧心跳）；仅在验活通过后写成功标记并清理恢复日志；失败自动回滚，手动回滚同样保护活跃任务与升级后用户改动。
"""
from __future__ import annotations

try:
    import fcntl
except ImportError:
    fcntl = None

try:
    import msvcrt
except ImportError:
    msvcrt = None
import hashlib
import json
import os
import platform
import re
import shutil
import sqlite3
import subprocess
import sys
import tarfile
import time
import tomllib
import urllib.error
import urllib.parse
import urllib.request
import uuid
from dataclasses import dataclass, field
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, Callable

from memlog import paths

EXPECTED_REPO = "HenryChen-CT/memlog"
MANIFEST_FORMAT_VERSION = 1
SUPPORTED_SCHEMA_VERSION = 1
TRUSTED_HOSTS = frozenset({
    "api.github.com",
    "github.com",
    "objects.githubusercontent.com",
    "release-assets.githubusercontent.com",
})

API_TIMEOUT = 20.0
DOWNLOAD_TIMEOUT = 300.0
DAEMON_STOP_TIMEOUT = 25.0
SWIFTC_TIMEOUT = 120.0
TOOL_TIMEOUT = 15.0
HEALTH_VERIFY_TIMEOUT = 15.0
BOOTSTRAP_RETRIES = 3
BOOTSTRAP_RETRY_DELAY = 0.5

IGNORED_DIRS = frozenset({
    ".git",
    ".venv",
    ".pytest_cache",
    ".mypy_cache",
    "__pycache__",
    "bin",
    "build",
    "dist",
    "memlog.egg-info",
})
IGNORED_FILES = frozenset({".DS_Store", "update-manifest.json"})
MANAGED_TOP_FILES = frozenset({
    "VERSION",
    "pyproject.toml",
    "README.md",
    "README.en.md",
    "AGENTS.md",
    "AGENT_INSTALL.md",
    "CHANGELOG.md",
    "CLAUDE.md",
    "LICENSE",
    ".gitignore",
})
MANAGED_TOP_DIRS = frozenset({
    "memlog",
    "plugins",
    "recipes",
    "sensors",
    "launchd",
    "scripts",
    "tests",
    "docs",
    ".github",
})
ACTIVE_TASK_BLOCK_CODES = frozenset({
    "pending_refresh_requests",
    "active_poll_tasks",
    "active_housekeeping",
})
PAUSE_WAIT_TIMEOUT = 30.0
TEMP_PAUSE_MINUTES = 15
# Swift 二进制名 → (传感源文件基名, 是否依赖 common.swift)
SWIFT_BINARIES: dict[str, tuple[str, bool]] = {
    "memlog-keychain": ("keychain", False),
    "memlog-menubar": ("menubar", True),
    "memlog-image-ocr": ("image_ocr", False),
}
MANAGED_LAUNCHD_LABELS = ("com.memlog.daemon", "com.memlog.menubar")
UPDATE_STAGES = (
    "checking",
    "downloading",
    "verifying",
    "backing_up",
    "installing",
    "restarting",
    "verifying_health",
)

# 私有仓标识：任意命中即判定为私有版，禁止任何检查或更新
PRIVATE_MARKERS = (
    "oss/export.py",
    "launchd/com.memlog.sensor.qq.plist",
    "launchd/com.memlog.sensor.screen.plist",
    "plugins/wechat/manifest.toml",
    "plugins/qq/manifest.toml",
)

_PID_RE = re.compile(r"\bpid\s*=\s*(\d+)")
_STATE_RE = re.compile(r"\bstate\s*=\s*([A-Za-z0-9_-]+)")


@dataclass(frozen=True, order=True)
class SemVer:
    major: int
    minor: int
    patch: int
    _pre_rank: int = field(repr=False)
    prerelease: str = ""

    @classmethod
    def parse(cls, raw: str) -> SemVer | None:
        s = (raw or "").strip()
        if not s:
            return None
        if s[0] in ("v", "V"):
            s = s[1:]
        parts = s.split("-", 1)
        nums = parts[0].split(".")
        if len(nums) not in (2, 3):
            return None
        try:
            maj = int(nums[0])
            mn = int(nums[1])
            pat = int(nums[2]) if len(nums) == 3 else 0
        except ValueError:
            return None
        if maj < 0 or mn < 0 or pat < 0:
            return None
        pre = parts[1] if len(parts) == 2 and parts[1] else ""
        return cls(maj, mn, pat, 0 if pre else 1, pre)

    def __str__(self) -> str:
        base = f"{self.major}.{self.minor}.{self.patch}"
        return f"{base}-{self.prerelease}" if self.prerelease else base


@dataclass
class BlockReason:
    code: str
    message: str
    details: list[str] = field(default_factory=list)
    migration_hint: str | None = None

    def to_dict(self) -> dict[str, Any]:
        d: dict[str, Any] = {"code": self.code, "message": self.message}
        if self.details:
            d["details"] = self.details
        if self.migration_hint:
            d["migration_hint"] = self.migration_hint
        return d


@dataclass
class UpdateMeta:
    version: str
    repo: str
    min_python: str
    min_macos: str
    runtime_version: int
    schema_version: int
    asset_name: str
    sha256: str
    download_url: str
    release_notes_url: str
    release_notes: str = ""
    format_version: int = MANIFEST_FORMAT_VERSION

    def to_dict(self) -> dict[str, Any]:
        return {
            "format_version": self.format_version,
            "repo": self.repo,
            "version": self.version,
            "min_python": self.min_python,
            "min_macos": self.min_macos,
            "runtime_version": self.runtime_version,
            "schema_version": self.schema_version,
            "asset_name": self.asset_name,
            "sha256": self.sha256,
            "download_url": self.download_url,
            "release_notes_url": self.release_notes_url,
            "release_notes": self.release_notes,
        }


@dataclass
class ServiceState:
    label: str
    loaded: bool
    running: bool
    pid: int | None = None


class UpdateError(Exception):
    def __init__(self, code: str, message: str, details: list[str] | None = None):
        super().__init__(message)
        self.code = code
        self.message = message
        self.details = details or []


# ---------- 基础工具 ----------

def file_sha256(path: Path) -> str:
    h = hashlib.sha256()
    with path.open("rb") as f:
        for chunk in iter(lambda: f.read(65536), b""):
            h.update(chunk)
    return h.hexdigest()


def is_private_repo(repo: Path | None = None) -> bool:
    root = (repo or paths.REPO).resolve()
    return any((root / rel).exists() for rel in PRIVATE_MARKERS)


def read_local_version(repo: Path | None = None) -> str:
    root = (repo or paths.REPO).resolve()
    manifest_path = root / "update-manifest.json"
    if manifest_path.is_file():
        try:
            data = json.loads(manifest_path.read_text(encoding="utf-8"))
            if isinstance(data, dict) and isinstance(data.get("version"), str) and data["version"].strip():
                return data["version"].strip().lstrip("vV")
        except (OSError, ValueError):
            pass
    vf = root / "VERSION"
    if vf.is_file():
        try:
            v = vf.read_text(encoding="utf-8").strip().lstrip("vV")
            if v:
                return v
        except OSError:
            pass
    return "0.1.0"


def load_local_manifest(repo: Path) -> dict[str, Any] | None:
    p = repo / "update-manifest.json"
    if not p.is_file():
        return None
    try:
        data = json.loads(p.read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return None
    if not isinstance(data, dict):
        return None
    if data.get("format_version") != MANIFEST_FORMAT_VERSION:
        return None
    if not isinstance(data.get("files"), dict) or not isinstance(data.get("version"), str):
        return None
    return data


def _extract_dep_spec(pyproject_path: Path) -> dict[str, Any]:
    """提取 pyproject.toml 中的运行环境与依赖声明（忽略 version 等元信息变化）。"""
    if not pyproject_path.is_file():
        return {}
    try:
        return dep_spec_from_text(pyproject_path.read_text(encoding="utf-8"))
    except OSError:
        return {"_raw_error": True}


def dep_spec_from_text(text: str) -> dict[str, Any]:
    try:
        data = tomllib.loads(text)
    except tomllib.TOMLDecodeError:
        return {"_raw_error": True}
    proj = data.get("project") or {}
    return {
        "requires-python": proj.get("requires-python"),
        "dependencies": sorted(proj.get("dependencies") or []),
        "optional-dependencies": {
            k: sorted(v or [])
            for k, v in sorted((proj.get("optional-dependencies") or {}).items())
        },
        "scripts": dict(sorted((proj.get("scripts") or {}).items())),
    }


def validate_trusted_url(url: str) -> None:
    parsed = urllib.parse.urlparse(url)
    if parsed.scheme != "https":
        raise UpdateError("untrusted_source", f"拒绝非 HTTPS 更新地址：{url}")
    host = (parsed.hostname or "").lower()
    if host not in TRUSTED_HOSTS:
        raise UpdateError("untrusted_source", f"拒绝未知来源域名（{host}），仅信任官方 GitHub Releases。")


def latest_release_api_url(repo_slug: str = EXPECTED_REPO) -> str:
    override = os.environ.get("MEMLOG_UPDATE_API_URL", "").strip()
    if override:
        validate_trusted_url(override)
        return override
    return f"https://api.github.com/repos/{repo_slug}/releases/latest"


def parse_sha256sums(text: str, asset_name: str) -> str | None:
    for raw in text.splitlines():
        line = raw.strip()
        if not line:
            continue
        parts = line.split(None, 1)
        if len(parts) != 2:
            continue
        digest, fname = parts[0].lower(), parts[1].strip().lstrip("*")
        if fname == asset_name or Path(fname).name == asset_name:
            return digest
    return None


def _http_error_message(status: int, *, is_download: bool, releases_url: str) -> str:
    if status in (403, 429):
        return (
            f"触发 GitHub 访问限流（HTTP {status}），请稍后重试，"
            f"或前往 {releases_url} 手动查看与下载。"
        )
    return f"{'下载安装包' if is_download else '检查更新'}失败（HTTP {status}）。"


def default_fetch_bytes(url: str, timeout: float = API_TIMEOUT) -> bytes:
    validate_trusted_url(url)
    req = urllib.request.Request(url, headers={"User-Agent": "memlog-oss-updater"})
    parsed = urllib.parse.urlparse(url)
    if (parsed.hostname or "").lower() == "api.github.com":
        req.add_header("Accept", "application/vnd.github+json")
    releases_url = f"https://github.com/{EXPECTED_REPO}/releases"
    try:
        with urllib.request.urlopen(req, timeout=timeout) as resp:
            status = getattr(resp, "status", 200) or 200
            if not (200 <= status < 300):
                raise UpdateError("http_error", _http_error_message(status, is_download=False, releases_url=releases_url))
            return resp.read()
    except urllib.error.HTTPError as e:
        code = "rate_limited" if e.code in (403, 429) else "http_error"
        raise UpdateError(code, _http_error_message(e.code, is_download=False, releases_url=releases_url)) from e
    except TimeoutError as e:
        raise UpdateError("timeout", f"请求超时（超过 {int(timeout)} 秒），请检查网络后重试。") from e
    except urllib.error.URLError as e:
        if isinstance(e.reason, TimeoutError):
            raise UpdateError("timeout", f"请求超时（超过 {int(timeout)} 秒），请检查网络后重试。") from e
        raise UpdateError("network_error", f"无法连接更新服务：{e.reason}") from e


def default_download_file(url: str, dest: Path, timeout: float = DOWNLOAD_TIMEOUT) -> Path:
    validate_trusted_url(url)
    req = urllib.request.Request(url, headers={"User-Agent": "memlog-oss-updater"})
    releases_url = f"https://github.com/{EXPECTED_REPO}/releases"
    try:
        with urllib.request.urlopen(req, timeout=timeout) as resp:
            status = getattr(resp, "status", 200) or 200
            if not (200 <= status < 300):
                raise UpdateError("http_error", _http_error_message(status, is_download=True, releases_url=releases_url))
            dest.parent.mkdir(parents=True, exist_ok=True)
            with dest.open("wb") as out:
                while True:
                    chunk = resp.read(65536)
                    if not chunk:
                        break
                    out.write(chunk)
        return dest
    except urllib.error.HTTPError as e:
        code = "rate_limited" if e.code in (403, 429) else "http_error"
        raise UpdateError(code, _http_error_message(e.code, is_download=True, releases_url=releases_url)) from e
    except TimeoutError as e:
        raise UpdateError("timeout", f"下载安装包超时（超过 {int(timeout)} 秒），已取消更新。") from e
    except urllib.error.URLError as e:
        if isinstance(e.reason, TimeoutError):
            raise UpdateError("timeout", f"下载安装包超时（超过 {int(timeout)} 秒），已取消更新。") from e
        raise UpdateError("network_error", f"下载安装包失败：{e.reason}") from e


# ---------- 互斥锁 ----------

def _try_flock_nb(fd: int) -> bool:
    """尝试对文件描述符加非阻塞排他锁；已锁返回 False。"""
    if fcntl is not None:
        try:
            fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
            return True
        except BlockingIOError:
            return False
    if msvcrt is not None:
        try:
            os.lseek(fd, 0, os.SEEK_SET)
            msvcrt.locking(fd, msvcrt.LK_NBLCK, 1)
            return True
        except OSError:
            return False
    return True


def _unlock_fd(fd: int) -> None:
    if fcntl is not None:
        fcntl.flock(fd, fcntl.LOCK_UN)
    elif msvcrt is not None:
        os.lseek(fd, 0, os.SEEK_SET)
        msvcrt.locking(fd, msvcrt.LK_UNLCK, 1)


class UpdateLock:
    """跨进程非阻塞文件锁（<MEMLOG_HOME>/state/update.lock），防止 CLI 与菜单栏并发更新。"""

    def __init__(self, home: Path | None = None):
        self.path = (home or paths.home()) / "state" / "update.lock"
        self._fd: int | None = None

    def acquire(self) -> None:
        self.path.parent.mkdir(parents=True, exist_ok=True)
        fd = os.open(str(self.path), os.O_CREAT | os.O_RDWR, 0o600)
        if not _try_flock_nb(fd):
            os.close(fd)
            holder = ""
            try:
                holder = self.path.read_text(encoding="utf-8").strip()
            except OSError:
                pass
            raise UpdateError("update_in_progress", f"已有另一项 memlog 更新/回滚任务正在执行（{holder or 'lock held'}），请等待完成。")
        os.ftruncate(fd, 0)
        payload = json.dumps({"pid": os.getpid(), "started_at": datetime.now(timezone.utc).isoformat()})
        os.write(fd, payload.encode("utf-8"))
        os.fsync(fd)
        self._fd = fd

    def release(self) -> None:
        if self._fd is not None:
            try:
                _unlock_fd(self._fd)
            finally:
                os.close(self._fd)
                self._fd = None

    def __enter__(self) -> UpdateLock:
        self.acquire()
        return self

    def __exit__(self, *exc) -> None:
        self.release()


# ---------- 兼容性、本地改动、活跃任务、签名与运行方式检查 ----------

def current_macos_version() -> str:
    ver = platform.mac_ver()[0]
    if ver:
        return ver
    try:
        out = subprocess.run(["sw_vers", "-productVersion"], capture_output=True, text=True, timeout=TOOL_TIMEOUT)
        if out.returncode == 0 and out.stdout.strip():
            return out.stdout.strip()
    except OSError:
        pass
    return "0.0.0"


def current_python_version(repo: Path) -> str:
    venv_py = repo / ".venv" / "bin" / "python"
    if venv_py.is_file() and os.access(venv_py, os.X_OK):
        try:
            r = subprocess.run(
                [str(venv_py), "-I", "-c", "import sys; print(f'{sys.version_info.major}.{sys.version_info.minor}.{sys.version_info.micro}')"],
                capture_output=True, text=True, timeout=TOOL_TIMEOUT,
            )
            if r.returncode == 0 and r.stdout.strip():
                return r.stdout.strip()
        except (OSError, subprocess.SubprocessError):
            pass
    v = sys.version_info
    return f"{v.major}.{v.minor}.{v.micro}"


def is_dir_writable(path: Path) -> bool:
    if not path.is_dir():
        return False
    probe = path / f".memlog-update-probe-{uuid.uuid4().hex}"
    try:
        probe.write_bytes(b"")
        probe.unlink(missing_ok=True)
        return True
    except OSError:
        return False


def _is_official_managed_path(rel: Path, builtin_plugins: set[str]) -> bool:
    parts = rel.parts
    if not parts:
        return False
    if any(p in IGNORED_DIRS or p.startswith(".memlog-update") for p in parts):
        return False
    if parts[-1] in IGNORED_FILES or parts[-1].endswith(".pyc"):
        return False
    if len(parts) == 1:
        return parts[0] in MANAGED_TOP_FILES
    if parts[0] == "plugins":
        return len(parts) >= 2 and parts[1] in builtin_plugins
    return parts[0] in MANAGED_TOP_DIRS


def _manifest_dir_names(manifest: dict[str, Any], top_dir: str) -> set[str]:
    names: set[str] = set()
    for rel in (manifest.get("files") or {}):
        parts = Path(rel).parts
        if len(parts) >= 2 and parts[0] == top_dir:
            names.add(parts[1])
    return names


def migrated_recipe_plugins(old_manifest: dict[str, Any], new_manifest: dict[str, Any]) -> set[str]:
    """返回从旧清单 plugins/<name>/ 迁出到新清单 recipes/<name>/ 的官方插件名集合。"""
    old_plugins = _manifest_dir_names(old_manifest, "plugins") | set(old_manifest.get("builtin_plugins") or [])
    new_plugins = _manifest_dir_names(new_manifest, "plugins") | set(new_manifest.get("builtin_plugins") or [])
    new_recipes = _manifest_dir_names(new_manifest, "recipes")
    return (old_plugins - new_plugins) & new_recipes


def _is_source_enabled(home: Path, name: str) -> bool:
    """判断来源在 <home>/settings.json 中是否处于启用状态（缺文件时沿用 settings.DEFAULTS）。"""
    default_disabled = {"jira"}
    sf = home / "settings.json"
    if sf.is_file():
        try:
            data = json.loads(sf.read_text(encoding="utf-8"))
            if isinstance(data, dict) and isinstance(data.get("disabled_sources"), list):
                return name not in set(data["disabled_sources"])
        except (OSError, ValueError):
            pass
    return name not in default_disabled


def _is_plugin_diff_only(diffs: list[str]) -> bool:
    """判断所有本地受管文件差异是否全部落在 plugins/<name>/... 下（可能是待迁出到 recipes/ 的插件微调）。"""
    if not diffs:
        return False
    for d in diffs:
        if "：" not in d:
            return False
        rel = d.split("：", 1)[1].strip()
        parts = Path(rel).parts
        if len(parts) < 2 or parts[0] != "plugins":
            return False
    return True


def is_only_active_task_blocked(blocks: list[BlockReason] | list[dict[str, Any]]) -> bool:
    """仅因活跃采集/整理/待认领刷新被拦，且不存在任何其他硬拦截。"""
    if not blocks:
        return False
    codes = {
        b.code if isinstance(b, BlockReason) else str(b.get("code") or "")
        for b in blocks
    }
    return bool(codes) and codes.issubset(ACTIVE_TASK_BLOCK_CODES)


def _pause_file(home: Path) -> Path:
    return home / "state" / "pause.json"


def _is_updater_pause(home: Path) -> bool:
    """当前是否存在由更新器创建的未过期临时暂停（含上次崩溃遗留）。"""
    p = _pause_file(home)
    if not p.is_file():
        return False
    try:
        data = json.loads(p.read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return False
    if not isinstance(data, dict) or data.get("by") != "updater":
        return False
    until = data.get("until")
    if until:
        try:
            if datetime.fromisoformat(str(until)) <= datetime.now(timezone.utc):
                p.unlink(missing_ok=True)
                return False
        except ValueError:
            pass
    return True


def _is_collection_paused(home: Path) -> bool:
    p = _pause_file(home)
    if not p.is_file():
        return False
    try:
        data = json.loads(p.read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return False
    if not isinstance(data, dict):
        return False
    until = data.get("until")
    if until:
        try:
            if datetime.fromisoformat(str(until)) <= datetime.now(timezone.utc):
                p.unlink(missing_ok=True)
                return False
        except ValueError:
            pass
    return True


def _start_updater_pause(home: Path, minutes: int = TEMP_PAUSE_MINUTES) -> None:
    from datetime import timedelta
    now = datetime.now(timezone.utc)
    payload = {
        "since": now.isoformat(),
        "until": (now + timedelta(minutes=minutes)).isoformat(),
        "by": "updater",
    }
    _atomic_write_json(_pause_file(home), payload)


def _resume_updater_pause(home: Path) -> bool:
    """仅解除由更新器创建的临时暂停（不碰用户手动设置的暂停）。"""
    p = _pause_file(home)
    if not p.is_file():
        return False
    try:
        data = json.loads(p.read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return False
    if isinstance(data, dict) and data.get("by") == "updater":
        p.unlink(missing_ok=True)
        return True
    return False


def diff_managed_files(
    repo: Path,
    manifest: dict[str, Any],
    *,
    ignore_plugins: set[str] | None = None,
) -> list[str]:
    """比对磁盘上受管目录与 update-manifest.json，返回所有改动/缺失/新增受管文件说明。
    ignore_plugins：即将迁出到 recipes/ 的官方插件名集合，其本地改动不阻塞升级。"""
    ignored = set(ignore_plugins or ())
    expected: dict[str, str] = manifest.get("files") or {}
    builtin_plugins = set(manifest.get("builtin_plugins") or [])
    if not builtin_plugins:
        for rel in expected:
            parts = Path(rel).parts
            if len(parts) >= 2 and parts[0] == "plugins":
                builtin_plugins.add(parts[1])

    def _is_ignored_plugin_rel(rel_str: str) -> bool:
        if not ignored:
            return False
        parts = Path(rel_str).parts
        return len(parts) >= 2 and parts[0] == "plugins" and parts[1] in ignored

    actual: dict[str, str] = {}
    root = repo.resolve()
    for path in sorted(root.rglob("*")):
        rel = path.relative_to(root)
        if not _is_official_managed_path(rel, builtin_plugins):
            continue
        rel_str = rel.as_posix()
        if _is_ignored_plugin_rel(rel_str):
            continue
        if path.is_symlink():
            actual[rel_str] = "<symlink>"
        elif path.is_file():
            actual[rel_str] = file_sha256(path)

    diffs: list[str] = []
    for key in sorted(set(expected) | set(actual)):
        if _is_ignored_plugin_rel(key):
            continue
        exp = expected.get(key)
        act = actual.get(key)
        if exp is None:
            diffs.append(f"新增受管文件：{key}")
        elif act is None:
            diffs.append(f"缺少受管文件：{key}")
        elif exp.lower() != act.lower():
            diffs.append(f"已修改：{key}")
    return diffs


def list_custom_plugins(repo: Path, builtin_plugins: set[str]) -> list[str]:
    pdir = repo / "plugins"
    if not pdir.is_dir():
        return []
    custom = []
    for child in sorted(pdir.iterdir()):
        if child.is_dir() and child.name not in IGNORED_DIRS and child.name not in builtin_plugins:
            custom.append(child.name)
    return custom


def inspect_git_worktree(repo: Path) -> list[BlockReason]:
    """首版一键更新仅支持官方 Release 压缩包安装；git 检出目录直接拦截，防止替换文件导致工作树永久变脏。"""
    if (repo / ".git").exists():
        return [BlockReason(
            "git_checkout_unsupported",
            "检测到当前目录为 git 仓库检出（含 .git）。首版一键更新仅支持官方 Release 发行包安装，以避免替换受管文件导致 git 工作树永久变脏。",
            migration_hint=(
                "git 源码安装请直接使用 `git pull` 更新；若需使用一键更新，请下载官方 GitHub Releases 的 "
                "memlog-<version>.tar.gz 解压到独立目录并按 AGENT_INSTALL.md 重新执行 install-launchd 与 install"
                "（原数据在 MEMLOG_HOME 与 MEMLOG_VAULT 中自动保留）。"
            ),
        )]
    return []


def inspect_binary_signature(binary: Path) -> tuple[bool, str]:
    """返回 (is_ad_hoc, detail)。detail 包含 Authority/TeamIdentifier 摘要。"""
    if not binary.is_file():
        return True, "missing"
    try:
        r = subprocess.run(
            ["/usr/bin/codesign", "-dv", "--verbose=2", str(binary)],
            capture_output=True, text=True, timeout=TOOL_TIMEOUT,
        )
    except (OSError, subprocess.SubprocessError) as e:
        return False, f"无法检查签名：{e}"
    if r.returncode != 0:
        return False, "签名无效或未签名"
    lines = r.stderr.splitlines()
    is_adhoc = any(ln.strip() == "Signature=adhoc" for ln in lines)
    authority = next((ln.strip() for ln in lines if ln.startswith("Authority=")), None)
    team = next((ln.strip() for ln in lines if ln.startswith("TeamIdentifier=") and "not set" not in ln), None)
    if is_adhoc and not authority and not team:
        return True, "adhoc"
    detail = ", ".join(x for x in (authority, team) if x)
    return False, detail or "custom-signature"


def check_launchd_compatibility(repo: Path, agents_dir: Path | None = None) -> list[BlockReason]:
    """若 LaunchAgent 已安装但指向其他仓库路径，拦截更新以保护多工作区/自定义部署。"""
    agents_dir = agents_dir or (Path.home() / "Library/LaunchAgents")
    blocks: list[BlockReason] = []
    repo_str = str(repo.resolve())
    for label in MANAGED_LAUNCHD_LABELS:
        plist = agents_dir / f"{label}.plist"
        if not plist.is_file():
            continue
        try:
            text = plist.read_text(encoding="utf-8", errors="replace")
        except OSError:
            continue
        if repo_str not in text:
            blocks.append(BlockReason(
                "launchd_path_mismatch",
                f"{plist.name} 当前指向的不是本安装目录（{repo_str}），已拦截更新以避免破坏现有服务。",
            ))
    return blocks


def check_active_tasks(home: Path | None = None, *, heartbeat_stale: float = 30.0) -> list[BlockReason]:
    """检查是否有活跃采集轮次、整理任务（housekeeping）或待认领 refresh 请求。"""
    h = home or paths.home()
    rdir = h / "state" / "refresh"
    blocks: list[BlockReason] = []
    if not rdir.is_dir():
        return blocks

    pending = sorted(p.name for p in rdir.glob("*.request") if p.is_file())
    if pending:
        blocks.append(BlockReason(
            "pending_refresh_requests",
            "存在尚未完成的立即采集请求，请等待采集结束后再继续。",
            details=pending,
        ))

    hb_path = rdir / "core.heartbeat"
    if hb_path.is_file():
        try:
            hb = json.loads(hb_path.read_text(encoding="utf-8"))
            age = time.time() - float(hb.get("at", 0))
            if age <= heartbeat_stale:
                running = hb.get("running") or []
                if running:
                    blocks.append(BlockReason(
                        "active_poll_tasks",
                        f"后台正在执行采集任务（{', '.join(running)}），请稍后再继续。",
                        details=list(running),
                    ))
                if hb.get("housekeeping"):
                    blocks.append(BlockReason(
                        "active_housekeeping",
                        "后台正在执行整理/向量索引任务（housekeeping），请等待几秒完成后再继续。",
                    ))
        except (OSError, ValueError, TypeError):
            pass
    return blocks


def _legacy_migration_hint() -> str:
    return (
        "当前目录缺少可信版本清单 update-manifest.json（旧版安装或手工检出）。"
        "安全迁移步骤：1) 备份你的本地改动与自定义插件（plugins/<custom>/）；"
        "2) 从官方 GitHub Releases 下载最新 memlog-<version>.tar.gz 解压到独立目录并按 AGENT_INSTALL.md 重新执行安装（原数据在 MEMLOG_HOME 与 MEMLOG_VAULT 中自动保留）；"
        "3) 确认 memlog doctor 通过后，后续版本即可使用一键更新。"
    )


def run_preflight(
    repo: Path | None = None,
    home: Path | None = None,
    *,
    target_meta: UpdateMeta | None = None,
    new_manifest: dict[str, Any] | None = None,
    ignore_plugins: set[str] | None = None,
    agents_dir: Path | None = None,
    macos_version: str | None = None,
    python_version: str | None = None,
    signature_inspector: Callable[[Path], tuple[bool, str]] = inspect_binary_signature,
) -> list[BlockReason]:
    """完整只读预检。返回空列表表示允许更新；非空则必须阻断（不提供强制覆盖）。"""
    root = (repo or paths.REPO).resolve()
    h = (home or paths.home()).resolve()
    blocks: list[BlockReason] = []

    if is_private_repo(root):
        blocks.append(BlockReason(
            "private_repo",
            "当前为私有版/源码开发仓库，不启用 OSS 一键更新。",
        ))
        return blocks

    if sys.platform != "darwin":
        blocks.append(BlockReason(
            "unsupported_platform",
            f"OSS 一键更新目前仅支持 macOS 官方发行包安装（当前系统：{sys.platform}），请按发布说明手动更新。",
        ))
        return blocks

    if not is_dir_writable(root):
        blocks.append(BlockReason(
            "directory_not_writable",
            f"安装目录不可写（{root}），无法原地更新。",
        ))

    venv_py = root / ".venv" / "bin" / "python"
    venv_cli = root / ".venv" / "bin" / "memlog"
    if not (venv_py.is_file() and venv_cli.is_file()):
        blocks.append(BlockReason(
            "incompatible_install_mode",
            f"未检测到标准 .venv 安装（缺少 {root}/.venv/bin/python 或 memlog），暂不支持一键更新。",
        ))

    blocks.extend(inspect_git_worktree(root))

    local_manifest = load_local_manifest(root)
    if local_manifest is None:
        blocks.append(BlockReason(
            "missing_manifest",
            "缺少可信版本清单 update-manifest.json（旧版安装或未知版本），默认保护不自动覆盖。",
            migration_hint=_legacy_migration_hint(),
        ))
    else:
        if local_manifest.get("repo") != EXPECTED_REPO:
            blocks.append(BlockReason(
                "untrusted_local_manifest",
                f"本地清单来源为 {local_manifest.get('repo')!r}，与官方公开版 {EXPECTED_REPO} 不符，已拦截更新。",
            ))
        if SemVer.parse(str(local_manifest.get("version", ""))) is None:
            blocks.append(BlockReason(
                "unknown_local_version",
                f"本地版本号无法识别（{local_manifest.get('version')!r}），已拦截更新。",
            ))
        eff_ignore = set(ignore_plugins or ())
        if new_manifest is not None:
            eff_ignore |= migrated_recipe_plugins(local_manifest, new_manifest)
        diffs = diff_managed_files(root, local_manifest, ignore_plugins=eff_ignore)
        if diffs:
            blocks.append(BlockReason(
                "local_modifications",
                "检测到受管文件存在本地定制或未识别改动，为保护你的改动已拦截一键更新（不提供强制覆盖）。",
                details=diffs[:30],
            ))

    blocks.extend(check_launchd_compatibility(root, agents_dir=agents_dir))
    blocks.extend(check_active_tasks(h))

    if target_meta is not None:
        if target_meta.repo != EXPECTED_REPO:
            blocks.append(BlockReason(
                "untrusted_release_repo",
                f"远端发布元数据仓库为 {target_meta.repo!r}，非官方 {EXPECTED_REPO}。",
            ))
        if target_meta.format_version != MANIFEST_FORMAT_VERSION:
            blocks.append(BlockReason(
                "unsupported_format",
                f"新版更新清单格式（v{target_meta.format_version}）超出当前更新器支持范围，请手动升级。",
            ))
        cur_os = SemVer.parse(macos_version or current_macos_version())
        req_os = SemVer.parse(target_meta.min_macos)
        if cur_os and req_os and cur_os < req_os:
            blocks.append(BlockReason(
                "unsupported_macos",
                f"新版要求 macOS {target_meta.min_macos}+，当前为 macOS {cur_os}。",
            ))
        cur_py = SemVer.parse(python_version or current_python_version(root))
        req_py = SemVer.parse(target_meta.min_python)
        if cur_py and req_py and cur_py < req_py:
            blocks.append(BlockReason(
                "unsupported_python",
                f"新版要求 Python {target_meta.min_python}+，当前 .venv 为 Python {cur_py}。",
            ))

        # 首版不可靠回滚的依赖/运行环境或数据库 schema 变化直接预检拦截，不原地修改用户 .venv 或数据库结构
        local_rt = int((local_manifest or {}).get("runtime_version", 1))
        if target_meta.runtime_version != local_rt:
            blocks.append(BlockReason(
                "incompatible_runtime_upgrade",
                f"新版运行环境/依赖代际发生变化（runtime v{local_rt} → v{target_meta.runtime_version}），首版一键更新不原地修改用户 .venv，请按发布说明手动升级。",
            ))

        local_schema = int((local_manifest or {}).get("schema_version", 1))
        if target_meta.schema_version != local_schema or target_meta.schema_version > SUPPORTED_SCHEMA_VERSION:
            blocks.append(BlockReason(
                "incompatible_schema",
                f"新版数据库结构代际发生变化（schema v{local_schema} → v{target_meta.schema_version}），需要手动迁移，暂不支持一键自动升级。",
            ))

    expected_identity = os.environ.get("MEMLOG_SIGN_IDENTITY", "memlog-dev")
    for bin_name in SWIFT_BINARIES:
        bpath = root / "bin" / bin_name
        if bpath.is_file():
            is_adhoc, detail = signature_inspector(bpath)
            if not is_adhoc and expected_identity not in detail:
                blocks.append(BlockReason(
                    "custom_signature",
                    f"检测到 bin/{bin_name} 使用了非默认签名（{detail}），自动重编可能破坏钥匙串/系统授权，已拦截更新。",
                ))

    return blocks


# ---------- 检查更新 ----------

def check_for_updates(
    repo: Path | None = None,
    home: Path | None = None,
    *,
    fetcher: Callable[[str, float], bytes] = default_fetch_bytes,
    agents_dir: Path | None = None,
    macos_version: str | None = None,
    python_version: str | None = None,
    signature_inspector: Callable[[Path], tuple[bool, str]] = inspect_binary_signature,
) -> dict[str, Any]:
    """检查官方 GitHub Releases 最新版本，同时返回本地预检结果。"""
    root = (repo or paths.REPO).resolve()
    h = (home or paths.home()).resolve()

    if is_private_repo(root):
        return {
            "status": "disabled_private",
            "current_version": read_local_version(root),
            "message": "当前为私有版仓库，不提供 OSS 更新检查。",
            "blocks": [],
        }

    current_version = read_local_version(root)
    local_ver = SemVer.parse(current_version)
    if local_ver is None:
        return {
            "status": "blocked",
            "current_version": current_version,
            "blocks": [BlockReason("unknown_local_version", f"本地版本号无法解析：{current_version}").to_dict()],
        }

    api_url = latest_release_api_url(EXPECTED_REPO)
    try:
        raw = fetcher(api_url, API_TIMEOUT)
        release = json.loads(raw.decode("utf-8"))
    except UpdateError as e:
        return {
            "status": "error",
            "code": e.code,
            "current_version": current_version,
            "message": e.message,
        }
    except (ValueError, UnicodeDecodeError) as e:
        return {
            "status": "error",
            "code": "invalid_release_response",
            "current_version": current_version,
            "message": f"无法解析 GitHub Release 响应：{e}",
        }

    tag = str(release.get("tag_name") or "").strip()
    remote_ver = SemVer.parse(tag)
    if remote_ver is None:
        return {
            "status": "error",
            "code": "invalid_remote_version",
            "current_version": current_version,
            "message": f"远端 Release 版本号无效：{tag!r}",
        }

    if remote_ver <= local_ver:
        return {
            "status": "up_to_date",
            "current_version": str(local_ver),
            "latest_version": str(remote_ver),
            "message": f"已是最新版本（v{local_ver}）。",
        }

    assets = release.get("assets") or []
    asset_map = {a.get("name"): a.get("browser_download_url") for a in assets if isinstance(a, dict) and a.get("name") and a.get("browser_download_url")}

    meta_url = asset_map.get("update-meta.json")
    if not meta_url:
        return {
            "status": "error",
            "code": "missing_release_meta",
            "current_version": str(local_ver),
            "message": f"远端 Release {tag} 缺少 update-meta.json，无法安全校验。",
        }

    try:
        meta_raw = json.loads(fetcher(meta_url, API_TIMEOUT).decode("utf-8"))
        asset_name = str(meta_raw["asset_name"])
        download_url = asset_map.get(asset_name)
        if not download_url:
            raise UpdateError("missing_asset", f"Release 缺少安装包资产：{asset_name}")
        validate_trusted_url(download_url)

        expected_sha = str(meta_raw["sha256"]).lower().strip()
        if len(expected_sha) != 64:
            raise UpdateError("invalid_meta", "update-meta.json 中的 sha256 格式无效。")

        sums_url = asset_map.get("SHA256SUMS.txt")
        if sums_url:
            sums_text = fetcher(sums_url, API_TIMEOUT).decode("utf-8", "replace")
            sums_sha = parse_sha256sums(sums_text, asset_name)
            if sums_sha != expected_sha:
                raise UpdateError("checksum_mismatch", "SHA256SUMS.txt 与 update-meta.json 的校验值不一致，已拒绝更新。")

        meta = UpdateMeta(
            version=str(meta_raw["version"]).lstrip("vV"),
            repo=str(meta_raw.get("repo") or ""),
            min_python=str(meta_raw.get("min_python") or "3.12"),
            min_macos=str(meta_raw.get("min_macos") or "14.0"),
            runtime_version=int(meta_raw.get("runtime_version", 1)),
            schema_version=int(meta_raw.get("schema_version", 1)),
            asset_name=asset_name,
            sha256=expected_sha,
            download_url=download_url,
            release_notes_url=str(meta_raw.get("release_notes_url") or release.get("html_url") or f"https://github.com/{EXPECTED_REPO}/releases"),
            release_notes=str(release.get("body") or "").strip(),
            format_version=int(meta_raw.get("format_version", MANIFEST_FORMAT_VERSION)),
        )
    except UpdateError as e:
        return {"status": "error", "code": e.code, "current_version": str(local_ver), "message": e.message}
    except (KeyError, ValueError, TypeError) as e:
        return {"status": "error", "code": "invalid_meta", "current_version": str(local_ver), "message": f"update-meta.json 字段无效：{e}"}

    if SemVer.parse(meta.version) != remote_ver:
        return {
            "status": "error",
            "code": "version_mismatch",
            "current_version": str(local_ver),
            "message": f"Release tag（{remote_ver}）与 update-meta.json 版本（{meta.version}）不一致。",
        }

    blocks = run_preflight(
        root,
        h,
        target_meta=meta,
        agents_dir=agents_dir,
        macos_version=macos_version,
        python_version=python_version,
        signature_inspector=signature_inspector,
    )
    if blocks:
        return {
            "status": "blocked",
            "current_version": str(local_ver),
            "latest_version": meta.version,
            "update": meta.to_dict(),
            "blocks": [b.to_dict() for b in blocks],
        }

    return {
        "status": "available",
        "current_version": str(local_ver),
        "latest_version": meta.version,
        "update": meta.to_dict(),
        "blocks": [],
    }


# ---------- 可靠的 launchd 服务控制与健康验证 ----------

def _default_launchctl_runner(args: list[str], timeout: float) -> subprocess.CompletedProcess[str]:
    return subprocess.run(
        ["launchctl", *args],
        check=False, capture_output=True, text=True, timeout=timeout,
    )


def _default_pid_alive(pid: int) -> bool:
    try:
        os.kill(pid, 0)
        return True
    except ProcessLookupError:
        return False
    except PermissionError:
        return True


def _parse_launchctl_print(label: str, stdout: str) -> ServiceState:
    pid_m = _PID_RE.search(stdout)
    pid = int(pid_m.group(1)) if pid_m else None
    state_m = _STATE_RE.search(stdout)
    state_val = (state_m.group(1) if state_m else "").lower()
    running = pid is not None or state_val == "running"
    return ServiceState(label=label, loaded=True, running=running, pid=pid)


class ServiceController:
    """通过 launchctl 可靠记录运行状态、停启服务并核实新 PID 与新心跳。"""

    def __init__(
        self,
        agents_dir: Path | None = None,
        home: Path | None = None,
        *,
        launchctl_runner: Callable[[list[str], float], subprocess.CompletedProcess[str]] = _default_launchctl_runner,
        pid_alive: Callable[[int], bool] = _default_pid_alive,
        sleep_fn: Callable[[float], None] = time.sleep,
        clock_fn: Callable[[], float] = time.time,
        mono_fn: Callable[[], float] = time.monotonic,
        uid: int | None = None,
    ):
        self.agents_dir = agents_dir or (Path.home() / "Library/LaunchAgents")
        self.home = home or paths.home()
        self._launchctl = launchctl_runner
        self._pid_alive = pid_alive
        self._sleep = sleep_fn
        self._clock = clock_fn
        self._mono = mono_fn
        self._uid = (os.getuid() if hasattr(os, "getuid") else 0) if uid is None else uid

    def _domain(self) -> str:
        return f"gui/{self._uid}"

    def installed_labels(self) -> list[str]:
        return [
            label for label in MANAGED_LAUNCHD_LABELS
            if (self.agents_dir / f"{label}.plist").is_file()
        ]

    def query_service(self, label: str) -> ServiceState:
        try:
            r = self._launchctl(["print", f"{self._domain()}/{label}"], TOOL_TIMEOUT)
        except subprocess.TimeoutExpired as e:
            raise UpdateError("service_query_timeout", f"查询服务 {label} 状态超时。") from e
        if r.returncode != 0:
            return ServiceState(label=label, loaded=False, running=False, pid=None)
        return _parse_launchctl_print(label, r.stdout or "")

    def snapshot_states(self, labels: list[str]) -> dict[str, ServiceState]:
        return {label: self.query_service(label) for label in labels}

    def stop(
        self,
        labels: list[str],
        *,
        timeout: float = DAEMON_STOP_TIMEOUT,
        stopped_out: list[str] | None = None,
        prior_states: dict[str, ServiceState] | None = None,
    ) -> dict[str, ServiceState]:
        """逐个停止已加载的目标服务并核实完全退出；每停好一个立即记入 stopped_out。
        无法确认停机时抛 UpdateError，外层据此恢复 stopped_out 中已停下的服务。"""
        states = dict(prior_states) if prior_states is not None else self.snapshot_states(labels)
        for label in labels:
            st = states.get(label) or self.query_service(label)
            states[label] = st
            if not st.loaded:
                # 本来就未加载，不计入需恢复的 stopped_out
                continue

            plist = self.agents_dir / f"{label}.plist"
            try:
                r = self._launchctl(["bootout", self._domain(), str(plist)], TOOL_TIMEOUT)
            except subprocess.TimeoutExpired as e:
                raise UpdateError("service_stop_timeout", f"停止 {label} 时 launchctl bootout 超时。") from e

            if r.returncode != 0:
                # 仅当复查确认该服务已经卸载且旧 PID 不再存活时，才视为已停；否则报错
                after = self.query_service(label)
                if after.loaded or (st.pid is not None and self._pid_alive(st.pid)):
                    detail = (r.stderr or r.stdout or f"exit {r.returncode}").strip()
                    raise UpdateError("service_stop_failed", f"停止 {label} 失败（bootout 返回 {r.returncode}：{detail}），未修改任何文件。")

            # 等待 launchd 卸载完成且旧进程彻底退出
            deadline = self._mono() + timeout
            while True:
                cur = self.query_service(label)
                pid_still_alive = st.pid is not None and self._pid_alive(st.pid)
                if not cur.loaded and not pid_still_alive:
                    break
                if self._mono() >= deadline:
                    raise UpdateError(
                        "service_stop_timeout",
                        f"等待 {label}（PID {st.pid or 'unknown'}）完全退出超时（{int(timeout)}s），拒绝覆盖文件。",
                    )
                self._sleep(0.2)

            if stopped_out is not None and label not in stopped_out:
                stopped_out.append(label)
        return states

    def start(self, labels: list[str]) -> dict[str, ServiceState]:
        """启动指定服务（对 bootout 后短时 Input/output error 做有限次重试）并核实已加载。"""
        started: dict[str, ServiceState] = {}
        for label in labels:
            plist = self.agents_dir / f"{label}.plist"
            if not plist.is_file():
                raise UpdateError("service_start_failed", f"找不到服务配置：{plist}")

            last_err = ""
            for attempt in range(BOOTSTRAP_RETRIES):
                try:
                    r = self._launchctl(["bootstrap", self._domain(), str(plist)], TOOL_TIMEOUT)
                except subprocess.TimeoutExpired as e:
                    raise UpdateError("service_start_timeout", f"启动 {label} 超时。") from e
                if r.returncode == 0:
                    last_err = ""
                    break
                last_err = (r.stderr or r.stdout or f"exit {r.returncode}").strip()
                # macOS bootout 后立即 bootstrap 偶发 Input/output error，短暂等待后重试
                if attempt + 1 < BOOTSTRAP_RETRIES:
                    self._sleep(BOOTSTRAP_RETRY_DELAY)
            if last_err:
                raise UpdateError("service_start_failed", f"启动 {label} 失败：{last_err}")

            st = self.query_service(label)
            if not st.loaded:
                raise UpdateError("service_start_failed", f"启动 {label} 后 launchctl 未报告该服务已加载。")
            started[label] = st
        return started

    def verify_health(
        self,
        repo: Path,
        expected_version: str,
        labels: list[str],
        *,
        started_at: float | None = None,
        previous_states: dict[str, ServiceState] | None = None,
        timeout: float = HEALTH_VERIFY_TIMEOUT,
    ) -> None:
        venv_py = repo / ".venv" / "bin" / "python"
        r = subprocess.run(
            [str(venv_py), "-I", "-c", "import memlog, memlog.cli; print('ok')"],
            cwd=str(repo), capture_output=True, text=True, timeout=TOOL_TIMEOUT,
        )
        if r.returncode != 0 or "ok" not in r.stdout:
            raise UpdateError("health_check_failed", f"新版 Python 模块自检失败：{r.stderr.strip()}")
        if read_local_version(repo) != expected_version:
            raise UpdateError("health_check_failed", f"版本核对失败：期望 {expected_version}，实际 {read_local_version(repo)}")

        min_ts = started_at if started_at is not None else self._clock()
        prev = previous_states or {}

        # 核实菜单栏服务实际运行
        if "com.memlog.menubar" in labels:
            deadline = self._mono() + timeout
            old_mb_pid = prev.get("com.memlog.menubar").pid if prev.get("com.memlog.menubar") else None
            while True:
                mb_st = self.query_service("com.memlog.menubar")
                if mb_st.loaded and mb_st.running and mb_st.pid is not None and (old_mb_pid is None or mb_st.pid != old_mb_pid):
                    break
                if self._mono() >= deadline:
                    raise UpdateError("health_check_failed", "菜单栏服务 com.memlog.menubar 未在超时内进入新运行态。")
                self._sleep(0.2)

        # 核实核心进程已以新 PID 运行且写出严格晚于启动时刻、PID 匹配的新心跳（拒绝旧心跳）
        if "com.memlog.daemon" in labels:
            hb_path = self.home / "state" / "refresh" / "core.heartbeat"
            old_daemon_pid = prev.get("com.memlog.daemon").pid if prev.get("com.memlog.daemon") else None
            deadline = self._mono() + timeout
            while True:
                d_st = self.query_service("com.memlog.daemon")
                daemon_ready = (
                    d_st.loaded
                    and d_st.running
                    and d_st.pid is not None
                    and (old_daemon_pid is None or d_st.pid != old_daemon_pid)
                )
                if daemon_ready and hb_path.is_file():
                    try:
                        hb = json.loads(hb_path.read_text(encoding="utf-8"))
                        hb_at = float(hb.get("at", 0))
                        hb_pid = int(hb.get("pid", -1))
                        if hb_at >= min_ts and hb_pid == d_st.pid:
                            return
                    except (OSError, ValueError, TypeError):
                        pass
                if self._mono() >= deadline:
                    raise UpdateError(
                        "health_check_failed",
                        f"新核心进程 com.memlog.daemon 在 {int(timeout)} 秒内未产生匹配新 PID 的健康心跳（已拒绝旧心跳）。",
                    )
                self._sleep(0.2)


# ---------- 解压、校验、备份、替换与回滚 ----------

def _safe_extract_tarball(archive: Path, unpack_dir: Path, expected_version: str, expected_repo: str = EXPECTED_REPO) -> tuple[Path, dict[str, Any]]:
    unpack_dir.mkdir(parents=True, exist_ok=True)
    unpack_resolved = unpack_dir.resolve()
    top_dirs: set[str] = set()

    with tarfile.open(archive, "r:gz") as tf:
        for member in tf.getmembers():
            if member.issym() or member.islnk() or member.isdev():
                raise UpdateError("unsafe_archive", f"安装包包含不允许的符号链接或设备文件：{member.name}")
            mpath = Path(member.name)
            if mpath.is_absolute() or ".." in mpath.parts:
                raise UpdateError("unsafe_archive", f"安装包包含非法路径：{member.name}")
            target = (unpack_dir / mpath).resolve()
            try:
                target.relative_to(unpack_resolved)
            except ValueError as e:
                raise UpdateError("unsafe_archive", f"安装包路径越界：{member.name}") from e
            if mpath.parts:
                top_dirs.add(mpath.parts[0])
            if member.isdir():
                target.mkdir(parents=True, exist_ok=True)
            elif member.isfile():
                target.parent.mkdir(parents=True, exist_ok=True)
                src = tf.extractfile(member)
                if src is None:
                    raise UpdateError("unsafe_archive", f"无法读取压缩包条目：{member.name}")
                with target.open("wb") as dst:
                    shutil.copyfileobj(src, dst)
                os.chmod(target, 0o755 if (member.mode & 0o111) else 0o644)

    if len(top_dirs) != 1:
        raise UpdateError("invalid_archive", f"安装包顶层目录结构异常：{sorted(top_dirs)}")
    extracted_root = unpack_dir / next(iter(top_dirs))
    manifest = load_local_manifest(extracted_root)
    if manifest is None:
        raise UpdateError("invalid_archive", "安装包缺少合法的 update-manifest.json。")
    if manifest.get("repo") != expected_repo:
        raise UpdateError("untrusted_archive", f"安装包清单仓库（{manifest.get('repo')}）非官方 {expected_repo}。")
    if manifest.get("version") != expected_version:
        raise UpdateError("version_mismatch", f"安装包清单版本（{manifest.get('version')}）与期望（{expected_version}）不符。")

    diffs = diff_managed_files(extracted_root, manifest)
    if diffs:
        raise UpdateError("corrupted_archive", "安装包内部文件与 update-manifest.json 校验不一致。", diffs[:20])
    return extracted_root, manifest


def _unique_backup_dir(home: Path, old_version: str) -> Path:
    backups_root = home / "backups"
    backups_root.mkdir(parents=True, exist_ok=True)
    ts = datetime.now().strftime("%Y%m%d-%H%M%S")
    safe_ver = old_version.replace("/", "-")
    base = backups_root / f"memlog-{safe_ver}-{ts}"
    if not base.exists():
        return base
    n = 1
    while True:
        cand = backups_root / f"memlog-{safe_ver}-{ts}-{os.getpid()}-{n}"
        if not cand.exists():
            return cand
        n += 1


def _backup_sqlite(db_path: Path, dst_path: Path) -> bool:
    if not db_path.is_file():
        return False
    dst_path.parent.mkdir(parents=True, exist_ok=True)
    src = sqlite3.connect(f"file:{db_path}?mode=ro", uri=True, timeout=10)
    dst = sqlite3.connect(str(dst_path))
    try:
        src.backup(dst)
    finally:
        dst.close()
        src.close()
    return True


def _create_backup(
    repo: Path,
    home: Path,
    old_manifest: dict[str, Any],
    target_version: str,
    bins_to_rebuild: list[str],
) -> Path:
    old_ver = str(old_manifest["version"])
    bdir = _unique_backup_dir(home, old_ver)
    files_root = bdir / "files"
    files_root.mkdir(parents=True, exist_ok=True)

    shutil.copy2(repo / "update-manifest.json", bdir / "update-manifest.json")

    for rel in sorted(old_manifest.get("files") or {}):
        src = repo / rel
        if src.is_file():
            dst = files_root / rel
            dst.parent.mkdir(parents=True, exist_ok=True)
            shutil.copy2(src, dst)

    backed_bins: list[str] = []
    for bname in bins_to_rebuild:
        bsrc = repo / "bin" / bname
        if bsrc.is_file():
            bdst = bdir / "bin" / bname
            bdst.parent.mkdir(parents=True, exist_ok=True)
            shutil.copy2(bsrc, bdst)
            backed_bins.append(bname)

    db_backed = _backup_sqlite(home / "memlog.db", bdir / "db" / "memlog.db")

    meta = {
        "previous_version": old_ver,
        "target_version": target_version,
        "repo": str(repo.resolve()),
        "created_at": datetime.now(timezone.utc).isoformat(),
        "backed_binaries": backed_bins,
        "db_backed": db_backed,
    }
    (bdir / "backup-meta.json").write_text(json.dumps(meta, indent=2, ensure_ascii=False) + "\n", encoding="utf-8")
    return bdir


def _changed_swift_binaries(repo: Path, old_manifest: dict[str, Any], new_manifest: dict[str, Any]) -> list[str]:
    """仅返回磁盘上已存在且对应 .swift 源码哈希发生变化的二进制名（未改 keychain.swift 则不碰 memlog-keychain）。"""
    old_files = old_manifest.get("files") or {}
    new_files = new_manifest.get("files") or {}
    common_changed = old_files.get("sensors/common.swift") != new_files.get("sensors/common.swift")
    to_rebuild: list[str] = []
    for bname, (src_base, uses_common) in SWIFT_BINARIES.items():
        if not (repo / "bin" / bname).is_file():
            continue
        src_rel = f"sensors/{src_base}.swift"
        if old_files.get(src_rel) != new_files.get(src_rel) or (uses_common and common_changed):
            to_rebuild.append(bname)
    return to_rebuild


def _default_build_binaries(repo: Path, staging_bin_dir: Path, binaries: list[str]) -> dict[str, Path]:
    """在同卷临时目录里调用 swiftc + codesign 编译目标二进制，返回 {bin_name: staged_path}。"""
    if not binaries:
        return {}
    staging_bin_dir.mkdir(parents=True, exist_ok=True)
    identity = os.environ.get("MEMLOG_SIGN_IDENTITY", "memlog-dev")
    check = subprocess.run(["security", "find-identity", "-v", "-p", "codesigning"], capture_output=True, text=True, timeout=TOOL_TIMEOUT)
    if f'"{identity}"' not in check.stdout:
        identity = "-"

    built: dict[str, Path] = {}
    for bname in binaries:
        src_base, uses_common = SWIFT_BINARIES[bname]
        src_file = repo / "sensors" / f"{src_base}.swift"
        work = staging_bin_dir / f"work-{bname}"
        work.mkdir(parents=True, exist_ok=True)
        main_swift = work / "main.swift"
        shutil.copy2(src_file, main_swift)
        files = [str(repo / "sensors" / "common.swift"), str(main_swift)] if uses_common and (repo / "sensors" / "common.swift").is_file() else [str(main_swift)]
        out_bin = staging_bin_dir / bname
        r = subprocess.run(["swiftc", "-O", *files, "-o", str(out_bin)], capture_output=True, text=True, timeout=SWIFTC_TIMEOUT)
        if r.returncode != 0:
            raise UpdateError("build_failed", f"编译 {bname} 失败：{r.stderr.strip() or r.stdout.strip()}")
        s = subprocess.run(
            ["/usr/bin/codesign", "--force", "--sign", identity, "--identifier", f"com.memlog.{bname}", str(out_bin)],
            capture_output=True, text=True, timeout=TOOL_TIMEOUT,
        )
        if s.returncode != 0:
            raise UpdateError("codesign_failed", f"签名 {bname} 失败：{s.stderr.strip() or s.stdout.strip()}")
        built[bname] = out_bin
    return built


def _atomic_write_json(path: Path, data: dict[str, Any]) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    tmp = path.with_name(f".{path.name}.tmp-{os.getpid()}-{uuid.uuid4().hex[:8]}")
    tmp.write_text(json.dumps(data, indent=2, ensure_ascii=False) + "\n", encoding="utf-8")
    os.replace(tmp, path)


def update_state_path(home: Path | None = None) -> Path:
    return (home or paths.home()).resolve() / "state" / "update-state.json"


def _write_update_state(
    home: Path,
    *,
    run_id: str,
    status: str,
    stage: str | None = None,
    stage_label: str | None = None,
    completed_stages: list[str] | None = None,
    current_version: str | None = None,
    target_version: str | None = None,
    previous_version: str | None = None,
    new_version: str | None = None,
    code: str | None = None,
    message: str | None = None,
    blocks: list[dict[str, Any]] | None = None,
    rolled_back: bool | None = None,
    backup_path: str | None = None,
    rebuilt_binaries: list[str] | None = None,
    preserved_plugins: list[str] | None = None,
    started_at: str | None = None,
    pid: int | None = None,
) -> dict[str, Any]:
    now_iso = datetime.now(timezone.utc).isoformat()
    payload: dict[str, Any] = {
        "run_id": run_id,
        "status": status,
        "pid": os.getpid() if pid is None else pid,
        "started_at": started_at or now_iso,
        "updated_at": now_iso,
    }
    if status != "running":
        payload["finished_at"] = now_iso
    if stage is not None:
        payload["stage"] = stage
    if stage_label is not None:
        payload["stage_label"] = stage_label
    if completed_stages is not None:
        payload["completed_stages"] = list(completed_stages)
    if current_version:
        payload["current_version"] = current_version
    if target_version:
        payload["target_version"] = target_version
    if previous_version:
        payload["previous_version"] = previous_version
    if new_version:
        payload["new_version"] = new_version
    if code:
        payload["code"] = code
    if message:
        payload["message"] = message
    if blocks:
        payload["blocks"] = blocks
    if rolled_back is not None:
        payload["rolled_back"] = rolled_back
    if backup_path:
        payload["backup_path"] = backup_path
    if rebuilt_binaries is not None:
        payload["rebuilt_binaries"] = list(rebuilt_binaries)
    if preserved_plugins:
        payload["preserved_plugins"] = list(preserved_plugins)
    _atomic_write_json(update_state_path(home), payload)
    return payload


def read_update_state(
    repo: Path | None = None,
    home: Path | None = None,
    *,
    pid_alive: Callable[[int], bool] = _default_pid_alive,
) -> dict[str, Any] | None:
    """读取跨进程更新状态（进行中阶段或终态结果）。

    - 若状态为 running 且更新进程已退出（且无活跃锁），转为 failed（code=process_exited），防止 UI 永久卡在更新中。
    - 若状态为 updated 但 new_version 与当前实际运行版本不一致（如已被外部回滚），清理过期成功状态防旧通知冒充成功。
    """
    root = (repo or paths.REPO).resolve()
    h = (home or paths.home()).resolve()
    spath = update_state_path(h)
    if not spath.is_file():
        return None
    try:
        data = json.loads(spath.read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return None
    if not isinstance(data, dict) or not isinstance(data.get("status"), str):
        return None

    status = data["status"]
    if status == "updated":
        cur = read_local_version(root)
        new_ver = str(data.get("new_version") or "")
        if not new_ver or (SemVer.parse(new_ver) != SemVer.parse(cur) and new_ver != cur):
            spath.unlink(missing_ok=True)
            return None
        return data

    if status == "running":
        pid = data.get("pid")
        alive = isinstance(pid, int) and pid > 0 and pid_alive(pid)
        if not alive:
            # 进程已不在：复查是否仍持有锁（避免极短竞态）
            lock_held = False
            lock_path = h / "state" / "update.lock"
            if lock_path.is_file():
                try:
                    fd = os.open(str(lock_path), os.O_RDWR)
                    try:
                        if _try_flock_nb(fd):
                            _unlock_fd(fd)
                        else:
                            lock_held = True
                    finally:
                        os.close(fd)
                except OSError:
                    pass
            if not lock_held:
                _resume_updater_pause(h)
                stage_label = str(data.get("stage_label") or data.get("stage") or "更新")
                journal = _read_journal(h)
                hint = ""
                if journal and journal.get("backup_path"):
                    hint = f"可运行 `.venv/bin/memlog update rollback --backup {journal['backup_path']}` 恢复。"
                data = dict(data)
                data["status"] = "failed"
                data["code"] = "process_exited"
                data["message"] = f"更新进程在「{stage_label}」阶段意外退出，请检查状态后重试。{hint}".strip()
                data["finished_at"] = datetime.now(timezone.utc).isoformat()
                data["updated_at"] = data["finished_at"]
                try:
                    _atomic_write_json(spath, data)
                except OSError:
                    pass
        return data

    return data


def dismiss_update_state(home: Path | None = None) -> None:
    """用户手动关闭更新结果通知：清理 last-update.json，并在非 running 态时清理 update-state.json。"""
    h = (home or paths.home()).resolve()
    (h / "last-update.json").unlink(missing_ok=True)
    spath = update_state_path(h)
    if spath.is_file():
        try:
            data = json.loads(spath.read_text(encoding="utf-8"))
            if isinstance(data, dict) and data.get("status") == "running":
                pid = data.get("pid")
                if isinstance(pid, int) and pid > 0 and _default_pid_alive(pid):
                    return
        except (OSError, ValueError):
            pass
        spath.unlink(missing_ok=True)


def _swap_managed_files(
    repo: Path,
    extracted_root: Path,
    old_manifest: dict[str, Any],
    new_manifest: dict[str, Any],
    staging_dir: Path,
    *,
    home: Path | None = None,
) -> list[str]:
    """在同卷内将新受管文件逐个原子替换进 repo，并移除仅属于旧清单的废弃受管文件。

    若某旧官方插件 plugins/<name>/ 在新清单中迁出为 recipes/<name>/，且本机目录存在并处于启用状态，
    跳过删除该目录，将其平滑保留为普通用户插件，返回保留的插件名列表。"""
    old_files = set(old_manifest.get("files") or {})
    new_files = set(new_manifest.get("files") or {})
    h = (home or paths.home()).resolve()

    migrated = migrated_recipe_plugins(old_manifest, new_manifest)
    preserved_plugins = sorted(
        pname for pname in migrated
        if (repo / "plugins" / pname).is_dir() and _is_source_enabled(h, pname)
    )
    preserved_set = set(preserved_plugins)

    swap_root = staging_dir / "swap"
    for rel in sorted(new_files):
        src = extracted_root / rel
        tmp_dst = swap_root / rel
        tmp_dst.parent.mkdir(parents=True, exist_ok=True)
        shutil.copy2(src, tmp_dst)
        final_dst = repo / rel
        final_dst.parent.mkdir(parents=True, exist_ok=True)
        os.replace(tmp_dst, final_dst)

    for rel in sorted(old_files - new_files):
        parts = Path(rel).parts
        if len(parts) >= 2 and parts[0] == "plugins" and parts[1] in preserved_set:
            continue
        obsolete = repo / rel
        if obsolete.is_file() or obsolete.is_symlink():
            obsolete.unlink(missing_ok=True)
        parent = obsolete.parent
        while parent != repo and parent.is_dir():
            try:
                parent.rmdir()
            except OSError:
                break
            parent = parent.parent

    new_m_tmp = staging_dir / "new-update-manifest.json"
    shutil.copy2(extracted_root / "update-manifest.json", new_m_tmp)
    os.replace(new_m_tmp, repo / "update-manifest.json")
    return preserved_plugins


def _read_journal(home: Path) -> dict[str, Any] | None:
    jp = home / "state" / "update-journal.json"
    if not jp.is_file():
        return None
    try:
        data = json.loads(jp.read_text(encoding="utf-8"))
        return data if isinstance(data, dict) else None
    except (OSError, ValueError):
        return None


def _restart_best_effort(svc: ServiceController, labels: list[str]) -> list[str]:
    """尝试拉起已停止的服务，返回恢复失败的列表（空表示全部拉起）。"""
    failed: list[str] = []
    for label in labels:
        try:
            svc.start([label])
        except Exception as e:
            failed.append(f"{label}: {e}")
    return failed


def _serialize_states(states: dict[str, ServiceState]) -> dict[str, dict[str, Any]]:
    return {
        lb: {"loaded": st.loaded, "running": st.running, "pid": st.pid}
        for lb, st in states.items()
    }


def _deserialize_states(raw: Any) -> dict[str, ServiceState]:
    if not isinstance(raw, dict):
        return {}
    out: dict[str, ServiceState] = {}
    for lb, val in raw.items():
        if isinstance(lb, str) and isinstance(val, dict):
            pid = val.get("pid")
            out[lb] = ServiceState(
                label=lb,
                loaded=bool(val.get("loaded", False)),
                running=bool(val.get("running", False)),
                pid=int(pid) if isinstance(pid, int) else None,
            )
    return out


def rollback_from_backup(
    backup_dir: Path,
    repo: Path | None = None,
    home: Path | None = None,
    *,
    service_controller: ServiceController | None = None,
    restart_services: bool = True,
    manual: bool = True,
    restore_labels: list[str] | None = None,
    previous_states: dict[str, ServiceState] | None = None,
) -> dict[str, Any]:
    """从备份目录可靠恢复旧版受管文件、二进制、manifest 并重启验活。

    - 严格分离「当前正在运行需要先停掉的服务（current_running）」与「升级前原本在运行、回滚后必须恢复并验活的服务（labels_to_restore）」：
      1) 自动回滚（manual=False）：由 apply_update 显式传入升级前的 restore_labels 与 previous_states；
         即使旧服务早已全部停掉（如编译失败）或新版仅部分启动，仍先停掉当前仍在运行的新服务，再按 restore_labels 全部拉起并验活。
      2) 中断日志恢复（manual=True 且存在与当前备份对应的未完成 update-journal.json）：
         按 journal 记录的原始 running_labels 与 prior_states 恢复并验活，不漏启、不多启；若重试失败继续保留原始快照。
      3) 普通手动回滚（manual=True 且无中断日志）：
         按回滚开始前当前实际运行的服务快照停服、恢复并验活，同时检查活跃任务与升级后用户的受管文件改动。
    - 绝不吞 stop 异常：无法确认当前在跑的服务已停机绝不写文件；部分停服失败会立即尝试拉起本次已停项并抛错。
    - 仅在恢复、重启且新版本与所有应恢复服务的健康验证通过后，才清除 update-journal.json。
    """
    bdir = backup_dir.resolve()
    if not (bdir / "update-manifest.json").is_file() or not (bdir / "files").is_dir():
        raise UpdateError("invalid_backup", f"备份目录不完整：{bdir}")

    meta_path = bdir / "backup-meta.json"
    meta = json.loads(meta_path.read_text(encoding="utf-8")) if meta_path.is_file() else {}
    root = (repo or Path(meta.get("repo") or paths.REPO)).resolve()
    h = (home or paths.home()).resolve()
    svc = service_controller or ServiceController(home=h)

    if is_private_repo(root):
        raise UpdateError("private_repo", "当前为私有版仓库，禁止执行 OSS 回滚。")

    old_manifest = json.loads((bdir / "update-manifest.json").read_text(encoding="utf-8"))
    old_version = str(old_manifest.get("version") or "")
    cur_manifest = load_local_manifest(root)
    journal = _read_journal(h)
    journal_matches_backup = bool(
        journal
        and journal.get("status") in ("in_progress", "rollback_failed", "service_restore_failed")
        and journal.get("backup_path")
        and Path(str(journal.get("backup_path"))).resolve() == bdir
    )

    if manual:
        active_blocks = check_active_tasks(h)
        if active_blocks:
            raise UpdateError(active_blocks[0].code, active_blocks[0].message, active_blocks[0].details)
        if not journal_matches_backup:
            if cur_manifest is None:
                raise UpdateError("missing_manifest", "当前目录缺少 update-manifest.json，无法确认升级后是否有本地改动，已拦截手动回滚。")
            diffs = diff_managed_files(root, cur_manifest)
            if diffs:
                raise UpdateError(
                    "post_update_modifications",
                    "检测到升级后受管文件存在本地改动，为保护你的改动已拦截手动回滚。",
                    diffs[:30],
                )

    # 1) 决定「回滚后应恢复并验活的服务列表」与「用于核对新 PID 的基线快照」
    labels_to_restore: list[str] = []
    verify_baseline_states: dict[str, ServiceState] = {}
    if restore_labels is not None:
        # 自动回滚显式传入升级前原始快照
        labels_to_restore = list(restore_labels)
        verify_baseline_states = dict(previous_states or {})
    elif journal_matches_backup and journal is not None:
        # 日志中断恢复：从 journal 恢复可信的原始运行清单与原始快照
        raw_labels = journal.get("running_labels")
        if not isinstance(raw_labels, list):
            raise UpdateError("invalid_journal", "恢复日志缺少原始 running_labels，无法安全确认应恢复的服务。")
        labels_to_restore = [str(lb) for lb in raw_labels]
        verify_baseline_states = _deserialize_states(journal.get("prior_states"))

    # 2) 扫描当前实际在跑的服务并可靠停机（与 labels_to_restore 分离）
    installed = svc.installed_labels() if restart_services else []
    current_states = svc.snapshot_states(installed) if installed else {}
    current_running = [lb for lb in installed if current_states[lb].loaded]

    if restore_labels is None and not journal_matches_backup:
        # 非中断的普通手动回滚：以当前实际加载的服务作为恢复与验活目标
        labels_to_restore = list(current_running)
        verify_baseline_states = dict(current_states)
    else:
        # 若当前仍有新版部分拉起的进程，合并其 PID 到验活基线（确保回滚拉起后 PID 与之前任何旧/新 PID 都不同）
        for lb, cur_st in current_states.items():
            if cur_st.pid is not None:
                verify_baseline_states[lb] = cur_st

    stopped_now: list[str] = []
    if current_running:
        try:
            svc.stop(current_running, timeout=DAEMON_STOP_TIMEOUT, stopped_out=stopped_now, prior_states=current_states)
        except Exception:
            if stopped_now:
                _restart_best_effort(svc, stopped_now)
            raise

    # 停服后再次核对无活跃任务
    if manual:
        post_stop_blocks = check_active_tasks(h)
        if post_stop_blocks:
            if stopped_now:
                _restart_best_effort(svc, stopped_now)
            raise UpdateError(post_stop_blocks[0].code, post_stop_blocks[0].message, post_stop_blocks[0].details)

    # 移除新版本新增但旧版本没有的受管文件
    cur_files = set((cur_manifest or {}).get("files") or {})
    old_files = set(old_manifest.get("files") or {})
    for rel in sorted(cur_files - old_files):
        p = root / rel
        if p.is_file() or p.is_symlink():
            p.unlink(missing_ok=True)

    # 恢复旧受管文件与备份的二进制（同卷暂存再 os.replace）
    stage = root / f".memlog-update-rollback-{uuid.uuid4().hex[:8]}"
    stage.mkdir(parents=True, exist_ok=True)
    try:
        for rel in sorted(old_files):
            src = bdir / "files" / rel
            if src.is_file():
                tmp = stage / rel
                tmp.parent.mkdir(parents=True, exist_ok=True)
                shutil.copy2(src, tmp)
                dst = root / rel
                dst.parent.mkdir(parents=True, exist_ok=True)
                os.replace(tmp, dst)

        bin_backup = bdir / "bin"
        if bin_backup.is_dir():
            (root / "bin").mkdir(parents=True, exist_ok=True)
            for bfile in sorted(bin_backup.iterdir()):
                if bfile.is_file():
                    tmp = stage / "bin" / bfile.name
                    tmp.parent.mkdir(parents=True, exist_ok=True)
                    shutil.copy2(bfile, tmp)
                    os.replace(tmp, root / "bin" / bfile.name)

        tmp_m = stage / "update-manifest.json"
        shutil.copy2(bdir / "update-manifest.json", tmp_m)
        os.replace(tmp_m, root / "update-manifest.json")
    finally:
        shutil.rmtree(stage, ignore_errors=True)

    # 回滚后清除上次成功标记；手动回滚成功后同时清理终态更新结果，避免旧失败/成功提示残留
    (h / "last-update.json").unlink(missing_ok=True)
    if manual:
        (h / "state" / "update-state.json").unlink(missing_ok=True)

    # 3) 按原始应恢复清单全部拉起并逐项验活；只有全部验活通过才删除 update-journal.json
    if restart_services and labels_to_restore:
        restart_ts = svc._clock()
        svc.start(labels_to_restore)
        svc.verify_health(
            root,
            old_version,
            labels_to_restore,
            started_at=restart_ts,
            previous_states=verify_baseline_states,
            timeout=HEALTH_VERIFY_TIMEOUT,
        )
    else:
        svc.verify_health(root, old_version, [], timeout=HEALTH_VERIFY_TIMEOUT)

    (h / "state" / "update-journal.json").unlink(missing_ok=True)

    return {
        "status": "rolled_back",
        "restored_version": old_version,
        "restored_services": list(labels_to_restore),
        "backup_path": str(bdir),
    }


def apply_update(
    repo: Path | None = None,
    home: Path | None = None,
    *,
    fetcher: Callable[[str, float], bytes] = default_fetch_bytes,
    downloader: Callable[[str, Path, float], Path] = default_download_file,
    service_controller: ServiceController | None = None,
    binary_builder: Callable[[Path, Path, list[str]], dict[str, Path]] = _default_build_binaries,
    agents_dir: Path | None = None,
    macos_version: str | None = None,
    python_version: str | None = None,
    signature_inspector: Callable[[Path], tuple[bool, str]] = inspect_binary_signature,
    before_swap_hook: Callable[[], None] | None = None,
    after_swap_hook: Callable[[], None] | None = None,
    pause_to_update: bool = False,
    pause_wait_timeout: float = PAUSE_WAIT_TIMEOUT,
    sleep_fn: Callable[[float], None] = time.sleep,
    mono_fn: Callable[[], float] = time.monotonic,
) -> dict[str, Any]:
    """执行完整的一键更新：加锁 → 检查与预检 → 同卷下载校验解压 → 依赖/重名复核 → TOCTOU 二次复检 → 备份 → 记录运行态并逐项停服 → 替换/重编 → 启服验活 → 写成功标记与清理恢复日志（失败自动回滚）。"""
    root = (repo or paths.REPO).resolve()
    h = (home or paths.home()).resolve()
    svc = service_controller or ServiceController(agents_dir=agents_dir, home=h)

    if is_private_repo(root):
        return {
            "status": "disabled_private",
            "message": "当前为私有版仓库，禁止执行 OSS 一键更新。",
        }

    try:
        lock = UpdateLock(h)
        lock.acquire()
    except UpdateError as e:
        return {"status": "blocked", "code": e.code, "message": e.message}

    run_id = uuid.uuid4().hex[:12]
    started_iso = datetime.now(timezone.utc).isoformat()
    initial_version = read_local_version(root)
    completed_stages: list[str] = []
    current_stage = "checking"
    current_stage_label = "正在检查版本与预检…"
    target_version_seen: str | None = None

    def mark_stage(stage: str, label: str, *, target_ver: str | None = None) -> None:
        nonlocal current_stage, current_stage_label, target_version_seen
        if current_stage and current_stage != stage and current_stage not in completed_stages:
            completed_stages.append(current_stage)
        current_stage = stage
        current_stage_label = label
        if target_ver:
            target_version_seen = target_ver
        _write_update_state(
            h,
            run_id=run_id,
            status="running",
            stage=current_stage,
            stage_label=current_stage_label,
            completed_stages=completed_stages,
            current_version=initial_version,
            target_version=target_version_seen,
            started_at=started_iso,
        )

    def write_terminal(
        status: str,
        *,
        code: str | None = None,
        message: str | None = None,
        blocks: list[dict[str, Any]] | None = None,
        rolled_back: bool | None = None,
        backup_path_val: str | None = None,
        previous_version: str | None = None,
        new_version: str | None = None,
        rebuilt_binaries: list[str] | None = None,
        preserved_plugins: list[str] | None = None,
    ) -> None:
        _write_update_state(
            h,
            run_id=run_id,
            status=status,
            stage=current_stage,
            stage_label=current_stage_label,
            completed_stages=completed_stages,
            current_version=initial_version,
            target_version=target_version_seen,
            previous_version=previous_version,
            new_version=new_version,
            code=code,
            message=message,
            blocks=blocks,
            rolled_back=rolled_back,
            backup_path=backup_path_val,
            rebuilt_binaries=rebuilt_binaries,
            preserved_plugins=preserved_plugins,
            started_at=started_iso,
        )

    staging_dir: Path | None = None
    backup_dir: Path | None = None
    swapped = False
    stopped_labels: list[str] = []
    prior_states: dict[str, ServiceState] = {}
    paused_by_updater = False
    preserved_plugins: list[str] = []

    def _pause_and_wait_active_tasks(target_ver: str | None = None) -> None:
        nonlocal paused_by_updater
        if not paused_by_updater:
            if _is_updater_pause(h):
                # 接管上次更新器意外中断遗留的临时暂停，刷新过期时间并在本次退出时负责恢复
                _start_updater_pause(h)
                paused_by_updater = True
            elif not _is_collection_paused(h):
                _start_updater_pause(h)
                paused_by_updater = True
        mark_stage("checking", "已临时暂停新采集，等待在途采集任务结束…", target_ver=target_ver)
        deadline = mono_fn() + pause_wait_timeout
        while True:
            active_now = check_active_tasks(h)
            if not active_now:
                return
            if mono_fn() >= deadline:
                raise UpdateError(
                    "pause_wait_timeout",
                    f"已等待 {int(pause_wait_timeout)} 秒，后台采集任务仍未结束，已自动恢复采集并取消本次更新。",
                    [b.message for b in active_now],
                )
            sleep_fn(0.25)

    try:
        # 开始新一次更新前先写 checking 阶段，并清除旧的成功通知（防旧通知冒充本次成功）
        (h / "last-update.json").unlink(missing_ok=True)
        mark_stage("checking", "正在检查版本与预检…")

        check = check_for_updates(
            root,
            h,
            fetcher=fetcher,
            agents_dir=agents_dir,
            macos_version=macos_version,
            python_version=python_version,
            signature_inspector=signature_inspector,
        )
        # 若 check 被拦但原因仅包含活跃任务或仅 plugins/<name>/ 本地微调（可能是即将迁出到 recipes/ 的插件），
        # 允许继续下载并解压新版清单做精确复检；非上述情形立刻拦截，绝不放宽硬安全边界。
        deferred_plugin_check = False
        if check["status"] == "blocked" and check.get("update"):
            blk_list = check.get("blocks") or []
            blk_codes = {str(b.get("code") or "") for b in blk_list}
            only_active = is_only_active_task_blocked(blk_list)
            only_plugin_mod = (
                blk_codes == {"local_modifications"}
                and _is_plugin_diff_only(list(blk_list[0].get("details") or []))
            )
            active_and_plugin_mod = (
                pause_to_update
                and blk_codes.issubset(ACTIVE_TASK_BLOCK_CODES | {"local_modifications"})
                and "local_modifications" in blk_codes
                and all(
                    _is_plugin_diff_only(list(b.get("details") or []))
                    for b in blk_list if b.get("code") == "local_modifications"
                )
            )
            if pause_to_update and (only_active or active_and_plugin_mod):
                _pause_and_wait_active_tasks(target_ver=str(check.get("latest_version") or ""))
                if active_and_plugin_mod:
                    deferred_plugin_check = True
                else:
                    # 重新预检：确认没有其他硬拦截
                    check = check_for_updates(
                        root,
                        h,
                        fetcher=fetcher,
                        agents_dir=agents_dir,
                        macos_version=macos_version,
                        python_version=python_version,
                        signature_inspector=signature_inspector,
                    )
            elif only_plugin_mod:
                deferred_plugin_check = True

        if check["status"] != "available" and not deferred_plugin_check:
            if check.get("latest_version"):
                target_version_seen = str(check["latest_version"])
            if check["status"] == "up_to_date":
                completed_stages.append("checking")
                write_terminal("up_to_date", message=check.get("message") or f"已是最新版本（v{initial_version}）。")
            elif check["status"] == "blocked":
                write_terminal(
                    "blocked",
                    code=check.get("code"),
                    message=check.get("message") or "更新已被安全预检拦截。",
                    blocks=check.get("blocks"),
                )
            else:
                write_terminal(
                    "failed",
                    code=check.get("code") or "check_failed",
                    message=check.get("message") or "检查更新失败。",
                )
            return check

        meta_d = check["update"]
        meta = UpdateMeta(**meta_d)
        old_manifest = load_local_manifest(root)
        assert old_manifest is not None
        old_version = str(old_manifest["version"])
        target_version_seen = meta.version

        staging_dir = root / f".memlog-update-{uuid.uuid4().hex[:10]}"
        staging_dir.mkdir(parents=True, exist_ok=True)

        mark_stage("downloading", f"正在下载 v{meta.version} 安装包…", target_ver=meta.version)
        archive_path = staging_dir / meta.asset_name
        downloader(meta.download_url, archive_path, DOWNLOAD_TIMEOUT)

        mark_stage("verifying", f"正在校验 v{meta.version} 安装包并复检环境…", target_ver=meta.version)
        actual_sha = file_sha256(archive_path)
        if actual_sha.lower() != meta.sha256.lower():
            raise UpdateError("checksum_mismatch", "下载的安装包 SHA-256 校验失败，已取消更新。")

        extracted_root, new_manifest = _safe_extract_tarball(
            archive_path, staging_dir / "unpacked", meta.version, EXPECTED_REPO
        )
        migrated_plugins = migrated_recipe_plugins(old_manifest, new_manifest)

        # 首版不可靠回滚的依赖/运行环境或 schema 变化一律拦截，不原地修改用户 .venv
        if int(new_manifest.get("runtime_version", 1)) != int(old_manifest.get("runtime_version", 1)):
            blocks = [BlockReason(
                "incompatible_runtime_upgrade",
                "新版 runtime_version 发生变化，首版一键更新不原地修改用户 .venv，请手动升级。",
            ).to_dict()]
            write_terminal("blocked", code="incompatible_runtime_upgrade", message=blocks[0]["message"], blocks=blocks)
            return {
                "status": "blocked",
                "current_version": old_version,
                "latest_version": meta.version,
                "blocks": blocks,
            }
        if int(new_manifest.get("schema_version", 1)) != int(old_manifest.get("schema_version", 1)):
            blocks = [BlockReason(
                "incompatible_schema",
                "新版 schema_version 发生变化，需要手动迁移，已拦截一键更新。",
            ).to_dict()]
            write_terminal("blocked", code="incompatible_schema", message=blocks[0]["message"], blocks=blocks)
            return {
                "status": "blocked",
                "current_version": old_version,
                "latest_version": meta.version,
                "blocks": blocks,
            }
        if _extract_dep_spec(root / "pyproject.toml") != _extract_dep_spec(extracted_root / "pyproject.toml"):
            blocks = [BlockReason(
                "dependencies_changed",
                "新版 pyproject.toml 变更了 Python 依赖或运行环境声明，首版一键更新不原地执行 pip 修改用户 .venv，请手动升级。",
            ).to_dict()]
            write_terminal("blocked", code="dependencies_changed", message=blocks[0]["message"], blocks=blocks)
            return {
                "status": "blocked",
                "current_version": old_version,
                "latest_version": meta.version,
                "blocks": blocks,
            }

        # 检查用户自定义插件是否与新版官方插件重名
        old_builtin = set(old_manifest.get("builtin_plugins") or [])
        new_builtin = set(new_manifest.get("builtin_plugins") or [])
        custom_plugins = list_custom_plugins(root, old_builtin)
        collisions = sorted(set(custom_plugins) & new_builtin)
        if collisions:
            blocks = [BlockReason(
                "custom_plugin_collision",
                f"新版官方插件与你的自定义插件重名（{', '.join(collisions)}），为防止覆盖已拦截更新。",
                details=collisions,
            ).to_dict()]
            write_terminal("blocked", code="custom_plugin_collision", message=blocks[0]["message"], blocks=blocks)
            return {
                "status": "blocked",
                "current_version": old_version,
                "latest_version": meta.version,
                "blocks": blocks,
            }

        if before_swap_hook is not None:
            before_swap_hook()

        # TOCTOU 二次复检：下载校验期间若出现本地改动或新活跃任务，立即中止并清理 staging
        live_blocks = run_preflight(
            root,
            h,
            target_meta=meta,
            new_manifest=new_manifest,
            ignore_plugins=migrated_plugins,
            agents_dir=agents_dir,
            macos_version=macos_version,
            python_version=python_version,
            signature_inspector=signature_inspector,
        )
        if live_blocks and pause_to_update and is_only_active_task_blocked(live_blocks):
            _pause_and_wait_active_tasks(target_ver=meta.version)
            live_blocks = run_preflight(
                root,
                h,
                target_meta=meta,
                new_manifest=new_manifest,
                ignore_plugins=migrated_plugins,
                agents_dir=agents_dir,
                macos_version=macos_version,
                python_version=python_version,
                signature_inspector=signature_inspector,
            )
        if live_blocks:
            blocks = [b.to_dict() for b in live_blocks]
            write_terminal("blocked", code=blocks[0]["code"], message=blocks[0]["message"], blocks=blocks)
            return {
                "status": "blocked",
                "current_version": old_version,
                "latest_version": meta.version,
                "blocks": blocks,
            }

        mark_stage("backing_up", f"正在备份当前版本 v{old_version} 与数据库…", target_ver=meta.version)
        bins_to_rebuild = _changed_swift_binaries(root, old_manifest, new_manifest)
        backup_dir = _create_backup(root, h, old_manifest, meta.version, bins_to_rebuild)

        # 记录实际运行状态并写入恢复日志（保留至新版本验活成功或回滚验活成功）
        installed_labels = svc.installed_labels()
        prior_states = svc.snapshot_states(installed_labels) if installed_labels else {}
        running_labels = [lb for lb in installed_labels if prior_states[lb].loaded]

        _atomic_write_json(h / "state" / "update-journal.json", {
            "status": "in_progress",
            "previous_version": old_version,
            "target_version": meta.version,
            "backup_path": str(backup_dir),
            "running_labels": running_labels,
            "prior_states": _serialize_states(prior_states),
            "started_at": datetime.now(timezone.utc).isoformat(),
        })

        mark_stage("installing", f"正在停止旧服务并安装 v{meta.version}…", target_ver=meta.version)
        # 逐项停止已运行的服务，每停好一项立即记入 stopped_labels；无法确认停机绝不写文件
        if running_labels:
            svc.stop(
                running_labels,
                timeout=DAEMON_STOP_TIMEOUT,
                stopped_out=stopped_labels,
                prior_states=prior_states,
            )

        # 停服后再次核对无活跃任务/请求残留
        post_stop_blocks = check_active_tasks(h)
        if post_stop_blocks:
            raise UpdateError("active_task_after_stop", post_stop_blocks[0].message, post_stop_blocks[0].details)

        # 同卷原子替换受管文件（平滑保留迁出到 recipes/ 的已启用插件）
        swapped = True
        preserved_plugins = _swap_managed_files(root, extracted_root, old_manifest, new_manifest, staging_dir, home=h)

        # 仅按需在同卷暂存目录编译、签名并原子替换发生变化的 Swift 二进制
        if bins_to_rebuild:
            built = binary_builder(root, staging_dir / "bins", bins_to_rebuild)
            (root / "bin").mkdir(parents=True, exist_ok=True)
            for bname, staged_bin in built.items():
                os.replace(staged_bin, root / "bin" / bname)

        if after_swap_hook is not None:
            after_swap_hook()

        mark_stage("restarting", f"正在启动 v{meta.version} 后台服务与菜单栏…", target_ver=meta.version)
        # 启动之前实际运行的服务，并核实新 PID、菜单栏运行态与新心跳
        start_ts = svc._clock()
        if stopped_labels:
            svc.start(stopped_labels)

        mark_stage("verifying_health", f"正在验证 v{meta.version} 启动与健康心跳…", target_ver=meta.version)
        svc.verify_health(
            root,
            meta.version,
            stopped_labels,
            started_at=start_ts,
            previous_states=prior_states,
            timeout=HEALTH_VERIFY_TIMEOUT,
        )

        # 全部验收通过后才写成功标记、终态状态并删除恢复日志
        if current_stage not in completed_stages:
            completed_stages.append(current_stage)
        # 若本次更新由更新器临时暂停了采集，先恢复采集再写终态，保证核心恢复正常采集
        if paused_by_updater:
            _resume_updater_pause(h)
            paused_by_updater = False
        notice = {
            "previous_version": old_version,
            "new_version": meta.version,
            "backup_path": str(backup_dir),
            "rebuilt_binaries": bins_to_rebuild,
            "preserved_plugins": preserved_plugins,
            "updated_at": datetime.now(timezone.utc).isoformat(),
            "run_id": run_id,
        }
        _atomic_write_json(h / "last-update.json", notice)
        success_msg = f"已成功从 v{old_version} 更新至 v{meta.version}。"
        if preserved_plugins:
            success_msg += f" 已平滑保留已启用插件：{', '.join(preserved_plugins)}。"
        write_terminal(
            "updated",
            message=success_msg,
            backup_path_val=str(backup_dir),
            previous_version=old_version,
            new_version=meta.version,
            rebuilt_binaries=bins_to_rebuild,
            preserved_plugins=preserved_plugins,
        )
        (h / "state" / "update-journal.json").unlink(missing_ok=True)

        return {
            "status": "updated",
            **notice,
        }

    except Exception as e:
        err_msg = e.message if isinstance(e, UpdateError) else str(e)
        err_code = e.code if isinstance(e, UpdateError) else "update_failed"
        rollback_info: dict[str, Any] | None = None

        if swapped and backup_dir is not None:
            try:
                rollback_info = rollback_from_backup(
                    backup_dir,
                    root,
                    h,
                    service_controller=svc,
                    restart_services=bool(stopped_labels),
                    manual=False,
                    restore_labels=list(stopped_labels),
                    previous_states=prior_states,
                )
            except Exception as re_err:
                # 回滚失败：必须保留原始 running_labels / prior_states 与备份目录，供后续 rollback 重试可靠恢复
                _atomic_write_json(h / "state" / "update-journal.json", {
                    "status": "rollback_failed",
                    "error": err_msg,
                    "rollback_error": str(re_err),
                    "backup_path": str(backup_dir),
                    "running_labels": list(stopped_labels),
                    "prior_states": _serialize_states(prior_states),
                    "updated_at": datetime.now(timezone.utc).isoformat(),
                })
                rb_fail_msg = f"更新失败（{err_msg}），且自动回滚失败（{re_err}），恢复日志与备份已保留在 {backup_dir}。"
                write_terminal(
                    "rollback_failed",
                    code=err_code,
                    message=rb_fail_msg,
                    rolled_back=False,
                    backup_path_val=str(backup_dir),
                    previous_version=initial_version,
                )
                return {
                    "status": "rollback_failed",
                    "code": err_code,
                    "message": rb_fail_msg,
                    "backup_path": str(backup_dir),
                }
        elif stopped_labels:
            # 文件尚未覆盖，但已有部分服务被停止 → 先恢复已停项；若恢复失败则保留恢复日志
            restart_errs = _restart_best_effort(svc, stopped_labels)
            if restart_errs:
                _atomic_write_json(h / "state" / "update-journal.json", {
                    "status": "service_restore_failed",
                    "error": err_msg,
                    "restore_errors": restart_errs,
                    "backup_path": str(backup_dir) if backup_dir else None,
                    "running_labels": list(stopped_labels),
                    "prior_states": _serialize_states(prior_states),
                    "updated_at": datetime.now(timezone.utc).isoformat(),
                })
            else:
                (h / "state" / "update-journal.json").unlink(missing_ok=True)
        else:
            # 未停服且未写文件，清理临时 journal
            (h / "state" / "update-journal.json").unlink(missing_ok=True)

        write_terminal(
            "failed",
            code=err_code,
            message=err_msg,
            rolled_back=rollback_info is not None,
            backup_path_val=str(backup_dir) if backup_dir else None,
            previous_version=initial_version,
        )
        return {
            "status": "failed",
            "code": err_code,
            "message": err_msg,
            "rolled_back": rollback_info is not None,
            "backup_path": str(backup_dir) if backup_dir else None,
        }
    finally:
        if paused_by_updater:
            _resume_updater_pause(h)
        if staging_dir is not None:
            shutil.rmtree(staging_dir, ignore_errors=True)
        lock.release()


def latest_backup_dir(home: Path | None = None) -> Path | None:
    h = (home or paths.home()).resolve()
    journal = _read_journal(h)
    if journal:
        bp = Path(journal.get("backup_path") or "")
        if bp.is_dir():
            return bp
    broot = h / "backups"
    if not broot.is_dir():
        return None
    cands = sorted((p for p in broot.iterdir() if p.is_dir() and (p / "update-manifest.json").is_file()), reverse=True)
    return cands[0] if cands else None


def read_post_update_notice(repo: Path | None = None, home: Path | None = None) -> dict[str, Any] | None:
    """读取上次更新成功标记；仅当 new_version 与当前实际运行版本一致时返回，否则清理过期标记防回滚误报。"""
    root = (repo or paths.REPO).resolve()
    h = (home or paths.home()).resolve()
    notice_path = h / "last-update.json"
    if not notice_path.is_file():
        return None
    try:
        data = json.loads(notice_path.read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return None
    cur = read_local_version(root)
    new_ver = str(data.get("new_version") or "")
    if SemVer.parse(new_ver) == SemVer.parse(cur) or new_ver == cur:
        return data
    notice_path.unlink(missing_ok=True)
    return None
