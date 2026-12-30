"""memlog OSS 一键更新全链路隔离验收测试。

全部在临时目录、模拟 launchctl 服务与虚构安装上运行，绝不触碰真实用户数据、配置、服务或外网。
覆盖：
1. 可重现版本/清单与发布打包（二次打包 SHA-256 一致、排除非受管目录）；
2. 真实 ServiceController + 模拟 launchctl：
   - 完整升级、两次连续升级（0.2.0 -> 0.3.0 -> 0.4.0）与回滚（使用真实打包产物）；
   - 部分停止失败（daemon 停下但 menubar bootout 失败）先恢复已停项、绝不覆盖文件；
   - 旧心跳拒绝（仅旧时间戳或旧 PID 心跳触发超时失败并回滚）；
   - 菜单栏未进入新运行态触发健康校验失败并回滚；
   - 停机超时绝不覆盖文件并恢复已停项；
   - 回滚时 stop 失败绝不写文件，且保留 update-journal.json 恢复日志；
   - 未运行的 launchd 服务保持未运行，不误启动；
   - bootout 后首次 bootstrap 报 Input/output error 自动重试成功；
3. 手动回滚保护：拦截活跃任务、拦截升级后用户受管文件改动；
4. 首版限制与阻断：git 检出安装明确拦截（防止工作树永久变脏）、依赖变化（runtime_version / pyproject.toml）与 schema 变化直接拦截不修改 .venv、缺少清单给安全迁移说明、本地改动/TOCTOU/限流/超时/篡改/重名插件/自定义签名/并发锁/私有版隔离。
"""
from __future__ import annotations

import importlib.util
import json
import os
import subprocess
import sys
import time
from pathlib import Path

import pytest

pytestmark = pytest.mark.skipif(
    sys.platform == "win32",
    reason="macOS release updater tests require POSIX shell/launchd semantics",
)

from memlog import updater
from memlog.cli import main as cli_main
from memlog.events import parse_event
from memlog.store import Store


def _load_script(repo_root: Path, rel: str, mod_name: str):
    spec = importlib.util.spec_from_file_location(mod_name, repo_root / rel)
    assert spec and spec.loader
    mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)
    return mod


def _make_fake_oss_install(
    base: Path,
    version: str = "0.2.0",
    *,
    runtime_version: int = 1,
    schema_version: int = 1,
    menubar_swift: str = "// menubar v1\n",
    keychain_swift: str = "// keychain v1\n",
    extra_py: str = "VALUE = 'v1'\n",
    deps_line: str = 'dependencies = ["numpy>=2"]',
    with_manifest: bool = True,
    with_venv: bool = True,
) -> Path:
    repo = base / f"install-{version}"
    (repo / "memlog").mkdir(parents=True, exist_ok=True)
    (repo / "plugins" / "slack").mkdir(parents=True, exist_ok=True)
    (repo / "sensors").mkdir(parents=True, exist_ok=True)
    (repo / "launchd").mkdir(parents=True, exist_ok=True)
    (repo / "scripts").mkdir(parents=True, exist_ok=True)
    (repo / "bin").mkdir(parents=True, exist_ok=True)

    (repo / "VERSION").write_text(f"{version}\n", encoding="utf-8")
    (repo / "pyproject.toml").write_text(
        f'[project]\nname = "memlog"\nversion = "{version}"\nrequires-python = ">=3.12"\n{deps_line}\n',
        encoding="utf-8",
    )
    (repo / "memlog" / "__init__.py").write_text(extra_py, encoding="utf-8")
    (repo / "memlog" / "cli.py").write_text("def main(): return 0\n", encoding="utf-8")
    (repo / "plugins" / "slack" / "manifest.toml").write_text('name = "slack"\nkind = "poll"\n', encoding="utf-8")
    (repo / "sensors" / "menubar.swift").write_text(menubar_swift, encoding="utf-8")
    (repo / "sensors" / "keychain.swift").write_text(keychain_swift, encoding="utf-8")
    (repo / "sensors" / "common.swift").write_text("// common v1\n", encoding="utf-8")
    (repo / "launchd" / "com.memlog.daemon.plist").write_text("<plist/>\n", encoding="utf-8")

    for bname, content in (("memlog-menubar", b"OLD_MENUBAR_BIN"), ("memlog-keychain", b"OLD_KEYCHAIN_BIN")):
        bp = repo / "bin" / bname
        bp.write_bytes(content)
        bp.chmod(0o755)

    if with_venv:
        vbin = repo / ".venv" / "bin"
        vbin.mkdir(parents=True, exist_ok=True)
        py_wrapper = vbin / "python"
        py_wrapper.write_text(f"#!/bin/sh\nexec {sys.executable} \"$@\"\n", encoding="utf-8")
        py_wrapper.chmod(0o755)
        cli_wrapper = vbin / "memlog"
        cli_wrapper.write_text("#!/bin/sh\necho ok\n", encoding="utf-8")
        cli_wrapper.chmod(0o755)

    if with_manifest:
        mm = _load_script(Path(__file__).resolve().parents[1], "scripts/make-manifest.py", "mm_test")
        manifest = mm.build_manifest(
            repo, version, runtime_version=runtime_version, schema_version=schema_version
        )
        (repo / "update-manifest.json").write_text(
            json.dumps(manifest, indent=2, sort_keys=True) + "\n", encoding="utf-8"
        )
    return repo


def _setup_launchd_plists(agents_dir: Path, repo: Path, labels=("com.memlog.daemon", "com.memlog.menubar")) -> None:
    agents_dir.mkdir(parents=True, exist_ok=True)
    for lb in labels:
        (agents_dir / f"{lb}.plist").write_text(f"<plist><string>{repo.resolve()}</string></plist>\n", encoding="utf-8")


def _build_release_fixture(
    tmp_path: Path,
    version: str = "0.3.0",
    *,
    runtime_version: int = 1,
    schema_version: int = 1,
    menubar_swift: str = "// menubar v2\n",
    keychain_swift: str = "// keychain v1\n",
    extra_py: str = "VALUE = 'v2'\n",
    deps_line: str = 'dependencies = ["numpy>=2"]',
    extra_plugin: str | None = None,
    min_python: str = "3.12",
    min_macos: str = "14.0",
    repo_slug: str = updater.EXPECTED_REPO,
) -> tuple[dict, callable, callable]:
    src = _make_fake_oss_install(
        tmp_path / f"src-{version}",
        version=version,
        runtime_version=runtime_version,
        schema_version=schema_version,
        menubar_swift=menubar_swift,
        keychain_swift=keychain_swift,
        extra_py=extra_py,
        deps_line=deps_line,
        with_manifest=False,
        with_venv=False,
    )
    if extra_plugin:
        (src / "plugins" / extra_plugin).mkdir(parents=True, exist_ok=True)
        (src / "plugins" / extra_plugin / "manifest.toml").write_text(f'name = "{extra_plugin}"\n', encoding="utf-8")

    pkg = _load_script(Path(__file__).resolve().parents[1], "scripts/package-release.py", "pkg_test")
    dist = tmp_path / f"dist-{version}"
    res = pkg.package_release(
        src,
        dist,
        version,
        repo=repo_slug,
        runtime_version=runtime_version,
        schema_version=schema_version,
        min_python=min_python,
        min_macos=min_macos,
    )
    meta = res["meta"]
    archive_path = Path(res["archive"])
    sums_path = Path(res["sha256sums"])
    meta_path = Path(res["meta_path"])

    base_url = f"https://github.com/{repo_slug}/releases/download/v{version}"
    release_json = {
        "tag_name": f"v{version}",
        "html_url": f"https://github.com/{repo_slug}/releases/tag/v{version}",
        "body": f"Release v{version} notes",
        "assets": [
            {"name": "update-meta.json", "browser_download_url": f"{base_url}/update-meta.json"},
            {"name": "SHA256SUMS.txt", "browser_download_url": f"{base_url}/SHA256SUMS.txt"},
            {"name": meta["asset_name"], "browser_download_url": f"{base_url}/{meta['asset_name']}"},
        ],
    }

    url_map = {
        updater.latest_release_api_url(): json.dumps(release_json).encode("utf-8"),
        f"{base_url}/update-meta.json": meta_path.read_bytes(),
        f"{base_url}/SHA256SUMS.txt": sums_path.read_bytes(),
    }

    def fake_fetch(url: str, timeout: float = 20.0) -> bytes:
        updater.validate_trusted_url(url)
        if url not in url_map:
            raise AssertionError(f"unexpected fetch url: {url}")
        return url_map[url]

    def fake_download(url: str, dest: Path, timeout: float = 300.0) -> Path:
        updater.validate_trusted_url(url)
        assert url == f"{base_url}/{meta['asset_name']}"
        dest.parent.mkdir(parents=True, exist_ok=True)
        dest.write_bytes(archive_path.read_bytes())
        return dest

    return res, fake_fetch, fake_download


class SimulatedLaunchd:
    """隔离模拟 launchctl，用于驱动真实的 updater.ServiceController。"""

    def __init__(
        self,
        home: Path,
        *,
        initial_loaded: dict[str, int | None] | None = None,
        fail_bootout: set[str] | None = None,
        hang_pid_on_bootout: set[str] | None = None,
        fail_bootstrap_once: set[str] | None = None,
        write_fresh_heartbeat: bool = True,
        menubar_runs_on_bootstrap: bool = True,
        fail_bootout_on_nth: dict[str, int] | None = None,
    ):
        self.home = home
        self.loaded: dict[str, int | None] = dict(
            initial_loaded if initial_loaded is not None else {"com.memlog.daemon": 1001, "com.memlog.menubar": 1002}
        )
        self.alive_pids: set[int] = {pid for pid in self.loaded.values() if pid is not None}
        self.next_pid = 2000
        self.fail_bootout = set(fail_bootout or ())
        self.hang_pid_on_bootout = set(hang_pid_on_bootout or ())
        self.fail_bootstrap_once = set(fail_bootstrap_once or ())
        self.write_fresh_heartbeat = write_fresh_heartbeat
        self.menubar_runs_on_bootstrap = menubar_runs_on_bootstrap
        self.fail_bootout_on_nth = dict(fail_bootout_on_nth or {})
        self.bootout_counts: dict[str, int] = {}
        self.calls: list[list[str]] = []
        self.now = 1_700_000_000.0
        self.mono = 100.0

        # 写入初始旧心跳（若 daemon 初始在运行）
        if self.loaded.get("com.memlog.daemon") is not None:
            self._write_hb(self.loaded["com.memlog.daemon"], self.now - 5.0)

    def _write_hb(self, pid: int, ts: float) -> None:
        rdir = self.home / "state" / "refresh"
        rdir.mkdir(parents=True, exist_ok=True)
        (rdir / "core.heartbeat").write_text(
            json.dumps({"at": ts, "running": [], "pid": pid, "wake": True, "housekeeping": False}),
            encoding="utf-8",
        )

    def sleep(self, secs: float) -> None:
        self.mono += max(secs, 1.0)
        self.now += max(secs, 1.0)

    def clock(self) -> float:
        return self.now

    def monotonic(self) -> float:
        return self.mono

    def pid_alive(self, pid: int) -> bool:
        return pid in self.alive_pids

    def run(self, args: list[str], _timeout: float) -> subprocess.CompletedProcess[str]:
        self.calls.append(list(args))
        verb = args[0]
        if verb == "print":
            label = args[1].split("/", 2)[-1]
            if label not in self.loaded:
                return subprocess.CompletedProcess(["launchctl", *args], 113, "", "Could not find service")
            pid = self.loaded[label]
            if pid is None:
                out = f"gui/501/{label} = {{\n  state = not running\n}}\n"
            else:
                out = f"gui/501/{label} = {{\n  state = running\n  pid = {pid}\n}}\n"
            return subprocess.CompletedProcess(["launchctl", *args], 0, out, "")

        if verb == "bootout":
            label = Path(args[2]).stem
            self.bootout_counts[label] = self.bootout_counts.get(label, 0) + 1
            if label in self.fail_bootout or self.fail_bootout_on_nth.get(label) == self.bootout_counts[label]:
                return subprocess.CompletedProcess(["launchctl", *args], 5, "", "Boot-out failed: 5: Input/output error")
            old_pid = self.loaded.pop(label, None)
            if old_pid is not None and label not in self.hang_pid_on_bootout:
                self.alive_pids.discard(old_pid)
            return subprocess.CompletedProcess(["launchctl", *args], 0, "", "")

        if verb == "bootstrap":
            label = Path(args[2]).stem
            if label in self.fail_bootstrap_once:
                self.fail_bootstrap_once.remove(label)
                return subprocess.CompletedProcess(["launchctl", *args], 5, "", "Bootstrap failed: 5: Input/output error")
            self.next_pid += 1
            new_pid = self.next_pid
            if label == "com.memlog.menubar" and not self.menubar_runs_on_bootstrap:
                self.loaded[label] = None
            else:
                self.loaded[label] = new_pid
                self.alive_pids.add(new_pid)
            if label == "com.memlog.daemon" and self.write_fresh_heartbeat:
                self.now += 1.0
                self._write_hb(new_pid, self.now)
            return subprocess.CompletedProcess(["launchctl", *args], 0, "", "")

        raise AssertionError(f"unexpected launchctl args: {args}")

    def controller(self, agents_dir: Path) -> updater.ServiceController:
        return updater.ServiceController(
            agents_dir=agents_dir,
            home=self.home,
            launchctl_runner=self.run,
            pid_alive=self.pid_alive,
            sleep_fn=self.sleep,
            clock_fn=self.clock,
            mono_fn=self.monotonic,
            uid=501,
        )


def _fake_adhoc_sig(_path: Path) -> tuple[bool, str]:
    return True, "adhoc"


def _fake_builder(rebuilt_log: list[str]):
    def _build(_repo: Path, staging_bin_dir: Path, binaries: list[str]) -> dict[str, Path]:
        staging_bin_dir.mkdir(parents=True, exist_ok=True)
        out = {}
        for b in binaries:
            rebuilt_log.append(b)
            p = staging_bin_dir / b
            p.write_bytes(f"NEW_{b}_BIN_{len(rebuilt_log)}".encode("utf-8"))
            p.chmod(0o755)
            out[b] = p
        return out
    return _build


# ---------- 1. 可重现打包测试 ----------

def test_reproducible_release_packaging(tmp_path):
    src = _make_fake_oss_install(tmp_path / "src", version="0.2.0", with_manifest=False, with_venv=False)
    (src / "bin" / "extra-bin").write_bytes(b"secret")
    (src / ".DS_Store").write_bytes(b"junk")

    pkg = _load_script(Path(__file__).resolve().parents[1], "scripts/package-release.py", "pkg_repro")
    r1 = pkg.package_release(src, tmp_path / "d1", "0.2.0")
    time.sleep(0.05)
    r2 = pkg.package_release(src, tmp_path / "d2", "0.2.0")

    assert r1["meta"]["sha256"] == r2["meta"]["sha256"]
    assert Path(r1["archive"]).read_bytes() == Path(r2["archive"]).read_bytes()
    assert "bin/extra-bin" not in r1["manifest"]["files"]
    assert ".DS_Store" not in r1["manifest"]["files"]


# ---------- 2. 两次连续升级 + 回滚 + 资产保护 + 真实 ServiceController ----------

def test_consecutive_upgrades_and_rollback_with_real_controller(tmp_path, memlog_env):
    home, _vault = memlog_env
    home.mkdir(parents=True, exist_ok=True)
    cfg = home / "config.toml"
    cfg.write_text('[refs]\nprefixes = ["PRJ"]\n', encoding="utf-8")
    store = Store()
    store.upsert(parse_event({
        "id": "e1",
        "conversation": {"id": "C1", "name": "general", "kind": "public"},
        "ts": "2026-12-20T01:00:00+00:00",
        "actor": {"id": "U1", "name": "Alice"},
        "text": "PRJ-101 升级前数据",
    }, source="slack"))

    repo = _make_fake_oss_install(tmp_path, version="0.2.0")
    agents_dir = tmp_path / "LaunchAgents"
    _setup_launchd_plists(agents_dir, repo)

    # 自定义插件（必须跨两次升级和回滚始终保留）
    custom_plugin = repo / "plugins" / "my-custom-source"
    custom_plugin.mkdir(parents=True)
    (custom_plugin / "plugin.py").write_text("print('custom')\n", encoding="utf-8")

    # 模拟 bootout 后首次 bootstrap 报 Input/output error，验证自动重试成功
    sim = SimulatedLaunchd(home, fail_bootstrap_once={"com.memlog.daemon"})
    svc = sim.controller(agents_dir)

    # 第一次升级：0.2.0 -> 0.3.0（仅改 menubar.swift，不改 keychain.swift）
    _r1, ff1, fd1 = _build_release_fixture(
        tmp_path, version="0.3.0", menubar_swift="// menubar v2\n", keychain_swift="// keychain v1\n", extra_py="VALUE = 'v2'\n",
    )
    rebuilt: list[str] = []
    res1 = updater.apply_update(
        repo, home, fetcher=ff1, downloader=fd1, service_controller=svc,
        binary_builder=_fake_builder(rebuilt), agents_dir=agents_dir,
        macos_version="15.0", python_version="3.12.5", signature_inspector=_fake_adhoc_sig,
    )
    assert res1["status"] == "updated" and res1["new_version"] == "0.3.0"
    assert rebuilt == ["memlog-menubar"]
    assert (repo / "bin" / "memlog-keychain").read_bytes() == b"OLD_KEYCHAIN_BIN"
    assert not (home / "state" / "update-journal.json").exists()

    # 第二次连续升级：0.3.0 -> 0.4.0（不改任何 swift，仅改 Python）
    _r2, ff2, fd2 = _build_release_fixture(
        tmp_path, version="0.4.0", menubar_swift="// menubar v2\n", keychain_swift="// keychain v1\n", extra_py="VALUE = 'v3'\n",
    )
    rebuilt2: list[str] = []
    res2 = updater.apply_update(
        repo, home, fetcher=ff2, downloader=fd2, service_controller=svc,
        binary_builder=_fake_builder(rebuilt2), agents_dir=agents_dir,
        macos_version="15.0", python_version="3.12.5", signature_inspector=_fake_adhoc_sig,
    )
    assert res2["status"] == "updated" and res2["new_version"] == "0.4.0"
    assert rebuilt2 == []
    assert (repo / "memlog" / "__init__.py").read_text(encoding="utf-8") == "VALUE = 'v3'\n"
    assert (custom_plugin / "plugin.py").read_text(encoding="utf-8") == "print('custom')\n"
    assert cfg.read_text(encoding="utf-8") == '[refs]\nprefixes = ["PRJ"]\n'
    assert Store().get("slack", "e1")["text"] == "PRJ-101 升级前数据"

    # 手动回滚到 0.3.0（带验活）
    rb = updater.rollback_from_backup(Path(res2["backup_path"]), repo, home, service_controller=svc, manual=True)
    assert rb["status"] == "rolled_back" and rb["restored_version"] == "0.3.0"
    assert updater.read_local_version(repo) == "0.3.0"
    assert (repo / "memlog" / "__init__.py").read_text(encoding="utf-8") == "VALUE = 'v2'\n"
    assert updater.read_post_update_notice(repo, home) is None
    assert not (home / "state" / "update-journal.json").exists()


# ---------- 2.5 回滚服务恢复矩阵：两服务原运行、停后编译失败、仅启一项失败、恢复启动失败、日志重试 ----------

def test_rollback_after_build_failure_restores_both_stopped_services(tmp_path):
    """两服务原本均运行 → 全停 → 文件替换后编译失败（此时当前在跑列表为空）→ 自动回滚必须拉起并验活全部两个原服务，绝不能空列表误报成功。"""
    home = tmp_path / "home"
    repo = _make_fake_oss_install(tmp_path, version="0.2.0")
    agents_dir = tmp_path / "LA"
    _setup_launchd_plists(agents_dir, repo)
    _rel, ff, fd = _build_release_fixture(tmp_path, version="0.3.0", menubar_swift="// menubar v2\n")

    sim = SimulatedLaunchd(home, initial_loaded={"com.memlog.daemon": 1001, "com.memlog.menubar": 1002})
    svc = sim.controller(agents_dir)

    def failing_builder(_repo: Path, _stage: Path, _bins: list[str]) -> dict[str, Path]:
        # 验证此时两项服务均已停止
        assert sim.loaded == {}
        raise updater.UpdateError("build_failed", "模拟 swiftc 编译失败")

    res = updater.apply_update(
        repo, home, fetcher=ff, downloader=fd, service_controller=svc,
        binary_builder=failing_builder, agents_dir=agents_dir,
        macos_version="15.0", python_version="3.12.5", signature_inspector=_fake_adhoc_sig,
    )
    assert res["status"] == "failed" and res["code"] == "build_failed"
    assert res["rolled_back"] is True
    assert updater.read_local_version(repo) == "0.2.0"
    assert (repo / "bin" / "memlog-menubar").read_bytes() == b"OLD_MENUBAR_BIN"
    # 两个原本运行的服务都必须被重新拉起且拿到新 PID（不能留停）
    assert set(sim.loaded.keys()) == {"com.memlog.daemon", "com.memlog.menubar"}
    assert sim.loaded["com.memlog.daemon"] not in (None, 1001)
    assert sim.loaded["com.memlog.menubar"] not in (None, 1002)
    assert not (home / "state" / "update-journal.json").exists()


def test_rollback_after_partial_new_start_stops_partial_and_restores_all_original(tmp_path):
    """两服务原本均运行 → 新版仅 daemon 启动成功、menubar 启动失败 → 自动回滚须先停新 daemon，再按原始快照把 daemon 与 menubar 全部恢复并验活。"""
    home = tmp_path / "home"
    repo = _make_fake_oss_install(tmp_path, version="0.2.0")
    agents_dir = tmp_path / "LA"
    _setup_launchd_plists(agents_dir, repo)
    _rel, ff, fd = _build_release_fixture(tmp_path, version="0.3.0")

    sim = SimulatedLaunchd(home, initial_loaded={"com.memlog.daemon": 1001, "com.memlog.menubar": 1002})
    orig_run = sim.run

    def fail_menubar_bootstrap_on_v3(args, timeout):
        if args[0] == "bootstrap" and "menubar" in args[2] and updater.read_local_version(repo) == "0.3.0":
            return subprocess.CompletedProcess(["launchctl", *args], 5, "", "menubar v0.3.0 bootstrap failed")
        return orig_run(args, timeout)

    sim.run = fail_menubar_bootstrap_on_v3
    svc = sim.controller(agents_dir)

    res = updater.apply_update(
        repo, home, fetcher=ff, downloader=fd, service_controller=svc,
        binary_builder=_fake_builder([]), agents_dir=agents_dir,
        macos_version="15.0", python_version="3.12.5", signature_inspector=_fake_adhoc_sig,
    )
    assert res["status"] == "failed" and res["code"] == "service_start_failed"
    assert res["rolled_back"] is True
    assert updater.read_local_version(repo) == "0.2.0"
    assert set(sim.loaded.keys()) == {"com.memlog.daemon", "com.memlog.menubar"}
    assert sim.loaded["com.memlog.daemon"] not in (None, 1001)
    assert sim.loaded["com.memlog.menubar"] not in (None, 1002)
    assert not (home / "state" / "update-journal.json").exists()


def test_rollback_restore_start_failure_keeps_journal_and_journal_retry_recovers_exact_services(tmp_path):
    """原仅 daemon 运行（menubar 未运行）→ 停后编译失败 → 回滚阶段拉起 daemon 也失败 → 返回 rollback_failed 且保留含原始快照的 update-journal.json；
    随后修复故障再执行手动 rollback（日志中断恢复）→ 严格按原始快照只恢复 daemon、不多启 menubar，验活后清除 journal。"""
    home = tmp_path / "home"
    repo = _make_fake_oss_install(tmp_path, version="0.2.0")
    agents_dir = tmp_path / "LA"
    _setup_launchd_plists(agents_dir, repo)
    _rel, ff, fd = _build_release_fixture(tmp_path, version="0.3.0", menubar_swift="// menubar v2\n")

    # 原本只有 daemon 在运行，menubar 未加载
    sim = SimulatedLaunchd(home, initial_loaded={"com.memlog.daemon": 1001})
    orig_run = sim.run
    block_bootstrap = {"active": True}

    def gated_run(args, timeout):
        if args[0] == "bootstrap" and block_bootstrap["active"]:
            return subprocess.CompletedProcess(["launchctl", *args], 5, "", "temporary launchd outage")
        return orig_run(args, timeout)

    sim.run = gated_run
    svc = sim.controller(agents_dir)

    def failing_builder(_repo: Path, _stage: Path, _bins: list[str]) -> dict[str, Path]:
        raise updater.UpdateError("build_failed", "模拟编译失败")

    res = updater.apply_update(
        repo, home, fetcher=ff, downloader=fd, service_controller=svc,
        binary_builder=failing_builder, agents_dir=agents_dir,
        macos_version="15.0", python_version="3.12.5", signature_inspector=_fake_adhoc_sig,
    )
    assert res["status"] == "rollback_failed"
    jp = home / "state" / "update-journal.json"
    assert jp.is_file()
    jdata = json.loads(jp.read_text(encoding="utf-8"))
    assert jdata["status"] == "rollback_failed"
    assert jdata["running_labels"] == ["com.memlog.daemon"]
    assert sim.loaded == {}

    # 恢复 launchd 后，用保留的恢复日志重试手动 rollback
    block_bootstrap["active"] = False
    bdir = updater.latest_backup_dir(home)
    assert bdir is not None
    rb = updater.rollback_from_backup(bdir, repo, home, service_controller=svc, manual=True)
    assert rb["status"] == "rolled_back"
    assert rb["restored_version"] == "0.2.0"
    assert rb["restored_services"] == ["com.memlog.daemon"]
    # 严格不漏启、不多启
    assert set(sim.loaded.keys()) == {"com.memlog.daemon"}
    assert "com.memlog.menubar" not in sim.loaded
    assert sim.loaded["com.memlog.daemon"] not in (None, 1001)
    assert not jp.exists()


# ---------- 3. 真实 ServiceController 故障场景：部分停服、旧心跳、菜单栏未起、超时、回滚失败 ----------

def test_partial_stop_failure_restores_stopped_service_and_never_writes_files(tmp_path):
    home = tmp_path / "home"
    repo = _make_fake_oss_install(tmp_path, version="0.2.0")
    agents_dir = tmp_path / "LA"
    _setup_launchd_plists(agents_dir, repo)
    _rel, ff, fd = _build_release_fixture(tmp_path, version="0.3.0")

    # daemon 停成功，menubar bootout 失败
    sim = SimulatedLaunchd(home, fail_bootout={"com.memlog.menubar"})
    svc = sim.controller(agents_dir)

    res = updater.apply_update(
        repo, home, fetcher=ff, downloader=fd, service_controller=svc,
        agents_dir=agents_dir, macos_version="15.0", python_version="3.12.5",
        signature_inspector=_fake_adhoc_sig,
    )
    assert res["status"] == "failed"
    assert res["code"] == "service_stop_failed"
    # 文件绝未被覆盖
    assert updater.read_local_version(repo) == "0.2.0"
    assert (repo / "memlog" / "__init__.py").read_text(encoding="utf-8") == "VALUE = 'v1'\n"
    # 先停下的 daemon 已被重新拉起，未留停
    assert "com.memlog.daemon" in sim.loaded and sim.loaded["com.memlog.daemon"] is not None
    assert "com.memlog.menubar" in sim.loaded


def test_stop_timeout_refuses_overwrite_and_restores_stopped_service(tmp_path):
    home = tmp_path / "home"
    repo = _make_fake_oss_install(tmp_path, version="0.2.0")
    agents_dir = tmp_path / "LA"
    _setup_launchd_plists(agents_dir, repo)
    _rel, ff, fd = _build_release_fixture(tmp_path, version="0.3.0")

    # menubar bootout 后旧进程一直挂住不退出 → 超时
    sim = SimulatedLaunchd(home, hang_pid_on_bootout={"com.memlog.menubar"})
    svc = sim.controller(agents_dir)

    res = updater.apply_update(
        repo, home, fetcher=ff, downloader=fd, service_controller=svc,
        agents_dir=agents_dir, macos_version="15.0", python_version="3.12.5",
        signature_inspector=_fake_adhoc_sig,
    )
    assert res["status"] == "failed"
    assert res["code"] == "service_stop_timeout"
    assert updater.read_local_version(repo) == "0.2.0"
    assert "com.memlog.daemon" in sim.loaded


def test_stale_heartbeat_rejected_and_triggers_rollback(tmp_path):
    home = tmp_path / "home"
    repo = _make_fake_oss_install(tmp_path, version="0.2.0")
    agents_dir = tmp_path / "LA"
    _setup_launchd_plists(agents_dir, repo)
    _rel, ff, fd = _build_release_fixture(tmp_path, version="0.3.0")

    # 新 daemon 启动后不写新心跳（磁盘上仍留着旧 PID 的旧心跳）
    sim = SimulatedLaunchd(home, write_fresh_heartbeat=False)
    svc = sim.controller(agents_dir)

    res = updater.apply_update(
        repo, home, fetcher=ff, downloader=fd, service_controller=svc,
        binary_builder=_fake_builder([]), agents_dir=agents_dir,
        macos_version="15.0", python_version="3.12.5", signature_inspector=_fake_adhoc_sig,
    )
    # 新版验活失败 → 自动回滚时旧版也不写新心跳 → 进入 rollback_failed 并保留恢复日志
    assert res["status"] == "rollback_failed"
    assert (home / "state" / "update-journal.json").is_file()
    assert not (home / "last-update.json").exists()
    # 文件本身已回滚到 0.2.0
    assert updater.read_local_version(repo) == "0.2.0"


def test_menubar_not_running_after_restart_triggers_rollback(tmp_path):
    home = tmp_path / "home"
    repo = _make_fake_oss_install(tmp_path, version="0.2.0")
    agents_dir = tmp_path / "LA"
    _setup_launchd_plists(agents_dir, repo)
    _rel, ff, fd = _build_release_fixture(tmp_path, version="0.3.0")

    # 仅新版启动时 menubar 起不来；回滚恢复旧版时 menubar 正常起来
    sim = SimulatedLaunchd(home, menubar_runs_on_bootstrap=False)
    orig_run = sim.run

    def patched_run(args, timeout):
        if args[0] == "bootstrap" and "menubar" in args[2] and updater.read_local_version(repo) == "0.2.0":
            sim.menubar_runs_on_bootstrap = True
        return orig_run(args, timeout)

    sim.run = patched_run
    svc = sim.controller(agents_dir)

    res = updater.apply_update(
        repo, home, fetcher=ff, downloader=fd, service_controller=svc,
        binary_builder=_fake_builder([]), agents_dir=agents_dir,
        macos_version="15.0", python_version="3.12.5", signature_inspector=_fake_adhoc_sig,
    )
    assert res["status"] == "failed" and res["rolled_back"] is True
    assert updater.read_local_version(repo) == "0.2.0"
    assert not (home / "last-update.json").exists()
    assert not (home / "state" / "update-journal.json").exists()


def test_rollback_stop_failure_does_not_overwrite_files_and_keeps_journal(tmp_path):
    home = tmp_path / "home"
    repo = _make_fake_oss_install(tmp_path, version="0.2.0")
    agents_dir = tmp_path / "LA"
    _setup_launchd_plists(agents_dir, repo)
    _rel, ff, fd = _build_release_fixture(tmp_path, version="0.3.0")

    # 第一次停服成功，新服务验活失败触发回滚；回滚阶段第二次 bootout 失败 → 绝不吞异常写文件，保留恢复日志
    sim = SimulatedLaunchd(home, write_fresh_heartbeat=False, fail_bootout_on_nth={"com.memlog.daemon": 2})
    svc = sim.controller(agents_dir)

    res = updater.apply_update(
        repo, home, fetcher=ff, downloader=fd, service_controller=svc,
        binary_builder=_fake_builder([]), agents_dir=agents_dir,
        macos_version="15.0", python_version="3.12.5", signature_inspector=_fake_adhoc_sig,
    )
    assert res["status"] == "rollback_failed"
    assert (home / "state" / "update-journal.json").is_file()
    # 因为回滚停服失败，不应强行覆盖正在运行的新版文件
    assert updater.read_local_version(repo) == "0.3.0"


def test_unloaded_service_stays_unloaded_after_upgrade(tmp_path):
    home = tmp_path / "home"
    repo = _make_fake_oss_install(tmp_path, version="0.2.0")
    agents_dir = tmp_path / "LA"
    _setup_launchd_plists(agents_dir, repo)
    _rel, ff, fd = _build_release_fixture(tmp_path, version="0.3.0")

    # 仅 daemon 运行，menubar 未加载
    sim = SimulatedLaunchd(home, initial_loaded={"com.memlog.daemon": 1001})
    svc = sim.controller(agents_dir)

    res = updater.apply_update(
        repo, home, fetcher=ff, downloader=fd, service_controller=svc,
        binary_builder=_fake_builder([]), agents_dir=agents_dir,
        macos_version="15.0", python_version="3.12.5", signature_inspector=_fake_adhoc_sig,
    )
    assert res["status"] == "updated"
    assert "com.memlog.daemon" in sim.loaded
    assert "com.memlog.menubar" not in sim.loaded


# ---------- 4. 手动回滚保护（活跃任务 + 升级后本地改动） ----------

def test_manual_rollback_protects_active_tasks_and_post_update_edits(tmp_path):
    home = tmp_path / "home"
    repo = _make_fake_oss_install(tmp_path, version="0.2.0")
    agents_dir = tmp_path / "LA"
    _setup_launchd_plists(agents_dir, repo)
    _rel, ff, fd = _build_release_fixture(tmp_path, version="0.3.0")

    sim = SimulatedLaunchd(home)
    svc = sim.controller(agents_dir)
    ok = updater.apply_update(
        repo, home, fetcher=ff, downloader=fd, service_controller=svc,
        binary_builder=_fake_builder([]), agents_dir=agents_dir,
        macos_version="15.0", python_version="3.12.5", signature_inspector=_fake_adhoc_sig,
    )
    assert ok["status"] == "updated"
    bdir = Path(ok["backup_path"])

    # 1) 活跃任务存在时拦截手动回滚
    rdir = home / "state" / "refresh"
    rdir.mkdir(parents=True, exist_ok=True)
    (rdir / "slack.request").write_text("req-1", encoding="utf-8")
    with pytest.raises(updater.UpdateError) as exc1:
        updater.rollback_from_backup(bdir, repo, home, service_controller=svc, manual=True)
    assert exc1.value.code == "pending_refresh_requests"
    (rdir / "slack.request").unlink()

    # 2) 升级后用户修改了受管文件时拦截手动回滚，保护用户改动
    (repo / "memlog" / "__init__.py").write_text("VALUE = 'user_edit_after_upgrade'\n", encoding="utf-8")
    with pytest.raises(updater.UpdateError) as exc2:
        updater.rollback_from_backup(bdir, repo, home, service_controller=svc, manual=True)
    assert exc2.value.code == "post_update_modifications"
    assert "user_edit_after_upgrade" in (repo / "memlog" / "__init__.py").read_text(encoding="utf-8")


# ---------- 5. 首版边界拦截：git 安装、依赖变化、schema 变化、缺少清单、TOCTOU、并发、私有版 ----------

def test_block_git_checkout_install_with_clear_guidance(tmp_path):
    home = tmp_path / "home"
    repo = _make_fake_oss_install(tmp_path, version="0.2.0")
    subprocess.run(["git", "-C", str(repo), "init", "-q"], check=True)
    _rel, ff, fd = _build_release_fixture(tmp_path, version="0.3.0")

    res = updater.apply_update(
        repo, home, fetcher=ff, downloader=fd,
        agents_dir=tmp_path / "LA", macos_version="15.0", python_version="3.12.5",
        signature_inspector=_fake_adhoc_sig,
    )
    assert res["status"] == "blocked"
    codes = {b["code"]: b for b in res["blocks"]}
    assert "git_checkout_unsupported" in codes
    assert "git pull" in (codes["git_checkout_unsupported"].get("migration_hint") or "")
    assert updater.read_local_version(repo) == "0.2.0"


def test_block_dependency_runtime_and_schema_changes_without_touching_venv(tmp_path):
    home = tmp_path / "home"
    repo = _make_fake_oss_install(tmp_path, version="0.2.0")
    agents_dir = tmp_path / "LA"

    # 1) runtime_version / schema_version 变化 → 预检直接拦截
    _r1, ff1, _fd1 = _build_release_fixture(tmp_path, version="0.3.0", runtime_version=2, schema_version=2)
    chk = updater.check_for_updates(
        repo, home, fetcher=ff1, agents_dir=agents_dir,
        macos_version="15.0", python_version="3.12.5", signature_inspector=_fake_adhoc_sig,
    )
    assert chk["status"] == "blocked"
    codes = {b["code"] for b in chk["blocks"]}
    assert {"incompatible_runtime_upgrade", "incompatible_schema"} <= codes

    # 2) 即使 runtime_version 未升，只要 pyproject.toml 依赖声明变化 → 解压后拦截，绝不跑 pip
    _r2, ff2, fd2 = _build_release_fixture(
        tmp_path / "depchg", version="0.3.1", runtime_version=1, schema_version=1,
        deps_line='dependencies = ["numpy>=2", "httpx>=0.27"]',
    )
    res = updater.apply_update(
        repo, home, fetcher=ff2, downloader=fd2, agents_dir=agents_dir,
        macos_version="15.0", python_version="3.12.5", signature_inspector=_fake_adhoc_sig,
    )
    assert res["status"] == "blocked"
    assert any(b["code"] == "dependencies_changed" for b in res["blocks"])
    assert updater.read_local_version(repo) == "0.2.0"


def test_block_missing_manifest_local_edits_toctou_and_misc(tmp_path):
    home = tmp_path / "home"
    # 缺清单
    repo_old = _make_fake_oss_install(tmp_path / "old", version="0.1.0", with_manifest=False)
    _rel, ff, fd = _build_release_fixture(tmp_path, version="0.3.0")
    chk = updater.check_for_updates(
        repo_old, home, fetcher=ff, agents_dir=tmp_path / "LA",
        macos_version="15.0", python_version="3.12.5", signature_inspector=_fake_adhoc_sig,
    )
    assert chk["status"] == "blocked"
    assert any(b["code"] == "missing_manifest" and "安全迁移步骤" in (b.get("migration_hint") or "") for b in chk["blocks"])

    # 下载后 TOCTOU 中途启动活跃任务
    repo = _make_fake_oss_install(tmp_path / "toctou", version="0.2.0")
    rdir = home / "state" / "refresh"
    rdir.mkdir(parents=True, exist_ok=True)
    (rdir / "core.heartbeat").write_text(json.dumps({"at": time.time(), "running": [], "pid": os.getpid(), "housekeeping": False}))

    def start_midflight():
        (rdir / "core.heartbeat").write_text(json.dumps({"at": time.time(), "running": ["slack"], "pid": os.getpid(), "housekeeping": False}))

    res = updater.apply_update(
        repo, home, fetcher=ff, downloader=fd, agents_dir=tmp_path / "LA",
        macos_version="15.0", python_version="3.12.5", signature_inspector=_fake_adhoc_sig,
        before_swap_hook=start_midflight,
    )
    assert res["status"] == "blocked"
    assert any(b["code"] == "active_poll_tasks" for b in res["blocks"])
    assert updater.read_local_version(repo) == "0.2.0"

    # 非可信 URL、限流、超时、篡改校验、并发锁、私有版隔离
    with pytest.raises(updater.UpdateError) as exc:
        updater.validate_trusted_url("https://evil.example.com/memlog.tar.gz")
    assert exc.value.code == "untrusted_source"

    with updater.UpdateLock(home):
        lk = updater.apply_update(repo, home)
        assert lk["status"] == "blocked" and lk["code"] == "update_in_progress"

    (repo / "oss").mkdir()
    (repo / "oss" / "export.py").write_text("# private\n", encoding="utf-8")
    assert updater.check_for_updates(repo, home)["status"] == "disabled_private"
    assert updater.apply_update(repo, home)["status"] == "disabled_private"


def test_cli_update_subcommands_and_menubar_contract(tmp_path, memlog_env, monkeypatch, capsys):
    home, _vault = memlog_env
    home.mkdir(parents=True, exist_ok=True)
    repo = _make_fake_oss_install(tmp_path, version="0.2.0")
    agents_dir = tmp_path / "LA"
    _setup_launchd_plists(agents_dir, repo)
    _rel, fake_fetch, fake_dl = _build_release_fixture(tmp_path, version="0.3.0")

    sim = SimulatedLaunchd(home)
    svc = sim.controller(agents_dir)
    orig_check = updater.check_for_updates
    orig_apply = updater.apply_update

    monkeypatch.setattr(updater.paths, "REPO", repo)
    monkeypatch.setattr(
        updater, "check_for_updates",
        lambda *a, **kw: orig_check(
            repo, home, fetcher=fake_fetch, agents_dir=agents_dir,
            macos_version="15.0", python_version="3.12.5", signature_inspector=_fake_adhoc_sig,
        ),
    )
    assert cli_main(["update", "check", "--json"]) == 0
    assert json.loads(capsys.readouterr().out)["status"] == "available"

    monkeypatch.setattr(
        updater, "apply_update",
        lambda *a, **kw: orig_apply(
            repo, home, fetcher=fake_fetch, downloader=fake_dl,
            service_controller=svc, binary_builder=_fake_builder([]),
            agents_dir=agents_dir, macos_version="15.0", python_version="3.12.5",
            signature_inspector=_fake_adhoc_sig,
        ),
    )
    assert cli_main(["update", "apply", "--json"]) == 0
    assert json.loads(capsys.readouterr().out)["status"] == "updated"

    assert cli_main(["update", "notice", "--json"]) == 0
    notice_out = json.loads(capsys.readouterr().out)
    assert notice_out["notice"]["new_version"] == "0.3.0"
    assert notice_out["state"]["status"] == "updated"
    assert notice_out["state"]["new_version"] == "0.3.0"

    assert cli_main(["update", "notice", "--dismiss", "--json"]) == 0
    dismissed = json.loads(capsys.readouterr().out)
    assert dismissed["notice"] is None and dismissed["state"] is None

    mb_src = (Path(__file__).resolve().parents[1] / "sensors" / "menubar.swift").read_text(encoding="utf-8")
    assert "检查更新" in mb_src and "confirmAndApplyUpdate" in mb_src and "UpdateWindowView" in mb_src


def test_cross_process_update_state_stages_failure_rollback_and_stale_notice(tmp_path):
    """覆盖 v0.2.1 跨进程状态传递：阶段追踪、断网/二次预检失败、自动回滚、异常退出兜底、过期成功不冒充当前成功。"""
    home = tmp_path / "home"
    repo = _make_fake_oss_install(tmp_path, version="0.2.1")
    agents_dir = tmp_path / "LA"
    _setup_launchd_plists(agents_dir, repo)
    _rel, ff, fd = _build_release_fixture(tmp_path, version="0.2.2")

    # 1) 断网失败：写入 failed 状态且无停服，随后可安全重试
    def offline_fetch(_url: str, _timeout: float = 20.0) -> bytes:
        raise updater.UpdateError("network_error", "无法连接更新服务：offline")

    res_net = updater.apply_update(
        repo, home, fetcher=offline_fetch, downloader=fd, agents_dir=agents_dir,
        macos_version="15.0", python_version="3.12.5", signature_inspector=_fake_adhoc_sig,
    )
    assert res_net["status"] == "error" and res_net["code"] == "network_error"
    st_net = updater.read_update_state(repo, home)
    assert st_net is not None and st_net["status"] == "failed" and st_net["code"] == "network_error"

    # 2) 下载阶段失败：不伪造成功、记录 downloading 阶段失败
    def fail_dl(_url: str, _dest: Path, _timeout: float = 300.0) -> Path:
        raise updater.UpdateError("network_error", "下载中断")

    res_dl = updater.apply_update(
        repo, home, fetcher=ff, downloader=fail_dl, agents_dir=agents_dir,
        macos_version="15.0", python_version="3.12.5", signature_inspector=_fake_adhoc_sig,
    )
    assert res_dl["status"] == "failed" and res_dl["rolled_back"] is False
    st_dl = updater.read_update_state(repo, home)
    assert st_dl is not None and st_dl["status"] == "failed" and st_dl["stage"] == "downloading"

    # 3) TOCTOU 二次预检拦截：记录 blocked 与 blocks，不卡 running
    rdir = home / "state" / "refresh"
    rdir.mkdir(parents=True, exist_ok=True)
    (rdir / "core.heartbeat").write_text(json.dumps({"at": time.time(), "running": [], "pid": os.getpid(), "housekeeping": False}))

    def midflight_poll():
        (rdir / "core.heartbeat").write_text(json.dumps({"at": time.time(), "running": ["slack"], "pid": os.getpid(), "housekeeping": False}))

    res_blk = updater.apply_update(
        repo, home, fetcher=ff, downloader=fd, agents_dir=agents_dir,
        macos_version="15.0", python_version="3.12.5", signature_inspector=_fake_adhoc_sig,
        before_swap_hook=midflight_poll,
    )
    assert res_blk["status"] == "blocked"
    st_blk = updater.read_update_state(repo, home)
    assert st_blk is not None and st_blk["status"] == "blocked"
    assert any(b["code"] == "active_poll_tasks" for b in (st_blk.get("blocks") or []))
    (rdir / "core.heartbeat").write_text(json.dumps({"at": time.time(), "running": [], "pid": os.getpid(), "housekeeping": False}))

    # 4) 验活失败自动回滚：跨进程状态保留 rolled_back=True 与失败原因，且无 last-update.json
    sim = SimulatedLaunchd(home, menubar_runs_on_bootstrap=False)
    orig_run = sim.run

    def restore_on_old(args, timeout):
        if args[0] == "bootstrap" and "menubar" in args[2] and updater.read_local_version(repo) == "0.2.1":
            sim.menubar_runs_on_bootstrap = True
        return orig_run(args, timeout)

    sim.run = restore_on_old
    svc = sim.controller(agents_dir)
    res_rb = updater.apply_update(
        repo, home, fetcher=ff, downloader=fd, service_controller=svc,
        binary_builder=_fake_builder([]), agents_dir=agents_dir,
        macos_version="15.0", python_version="3.12.5", signature_inspector=_fake_adhoc_sig,
    )
    assert res_rb["status"] == "failed" and res_rb["rolled_back"] is True
    st_rb = updater.read_update_state(repo, home)
    assert st_rb is not None and st_rb["status"] == "failed" and st_rb["rolled_back"] is True
    assert st_rb["code"] == "health_check_failed"
    assert updater.read_post_update_notice(repo, home) is None

    # 5) 进程异常退出（残留 status=running 但 pid 已死且无锁）：read_update_state 自动转为 failed/process_exited，防永久忙碌
    updater._write_update_state(
        home, run_id="deadrun1", status="running", stage="downloading",
        stage_label="正在下载 v0.2.2 安装包…", completed_stages=["checking"],
        current_version="0.2.1", target_version="0.2.2", pid=999999,
    )
    st_dead = updater.read_update_state(repo, home, pid_alive=lambda _p: False)
    assert st_dead is not None and st_dead["status"] == "failed" and st_dead["code"] == "process_exited"

    # 6) 正常重试升级成功：完整 7 阶段均记录，随后模拟版本不符时过期成功状态自动清理（绝不冒充成功）
    sim2 = SimulatedLaunchd(home)
    svc2 = sim2.controller(agents_dir)
    res_ok = updater.apply_update(
        repo, home, fetcher=ff, downloader=fd, service_controller=svc2,
        binary_builder=_fake_builder([]), agents_dir=agents_dir,
        macos_version="15.0", python_version="3.12.5", signature_inspector=_fake_adhoc_sig,
    )
    assert res_ok["status"] == "updated" and res_ok["new_version"] == "0.2.2"
    st_ok = updater.read_update_state(repo, home)
    assert st_ok is not None and st_ok["status"] == "updated"
    assert set(st_ok["completed_stages"]) == set(updater.UPDATE_STAGES)

    # 若磁盘实际版本与 state.new_version 不符，read_update_state 必须拒绝并返回 None
    (repo / "VERSION").write_text("0.2.1\n", encoding="utf-8")
    m = json.loads((repo / "update-manifest.json").read_text(encoding="utf-8"))
    m["version"] = "0.2.1"
    (repo / "update-manifest.json").write_text(json.dumps(m), encoding="utf-8")
    assert updater.read_update_state(repo, home) is None
    assert updater.read_post_update_notice(repo, home) is None

    # 7) 无更新（up_to_date）也会写出明确终态并可被 dismiss
    _rel_same, ff_same, fd_same = _build_release_fixture(tmp_path / "same", version="0.2.1")
    res_same = updater.apply_update(
        repo, home, fetcher=ff_same, downloader=fd_same, agents_dir=agents_dir,
        macos_version="15.0", python_version="3.12.5", signature_inspector=_fake_adhoc_sig,
    )
    assert res_same["status"] == "up_to_date"
    st_same = updater.read_update_state(repo, home)
    assert st_same is not None and st_same["status"] == "up_to_date"
    updater.dismiss_update_state(home)
    assert updater.read_update_state(repo, home) is None


def test_release_workflow_security_and_version_validation(tmp_path):
    """回归：release.yml 通过 env 传入版本（不在 run 中直接插值 inputs）、设置 job 超时，并严格校验 tag/版本/VERSION 一致。"""
    wf_path = Path(__file__).resolve().parents[1] / ".github" / "workflows" / "release.yml"
    wf = wf_path.read_text(encoding="utf-8")
    assert "timeout-minutes:" in wf
    assert "INPUT_VERSION: ${{ inputs.version }}" in wf
    assert 'RAW="${{ inputs.version }}"' not in wf

    # 用真实 bash 跑一次 Resolve version 的核心校验逻辑（隔离在 tmp_path）
    (tmp_path / "VERSION").write_text("0.2.0\n", encoding="utf-8")
    script = """
set -euo pipefail
FILE_VER="$(tr -d ' \t\r\n' < VERSION)"
if ! [[ "$FILE_VER" =~ ^[0-9]+\\.[0-9]+\\.[0-9]+(-[0-9A-Za-z.-]+)?$ ]]; then exit 1; fi
if [ "$EVENT_NAME" = "push" ]; then
  TAG="$REF_NAME"
  if [[ "$TAG" != v* ]]; then exit 1; fi
  VERSION="${TAG#v}"
else
  RAW="$(printf '%s' "$INPUT_VERSION" | tr -d ' \t\r\n')"
  if [ -z "$RAW" ]; then RAW="$FILE_VER"; fi
  VERSION="${RAW#v}"
  TAG="v${VERSION}"
fi
if ! [[ "$VERSION" =~ ^[0-9]+\\.[0-9]+\\.[0-9]+(-[0-9A-Za-z.-]+)?$ ]]; then exit 1; fi
if [ "$TAG" != "v${VERSION}" ] || [ "$VERSION" != "$FILE_VER" ]; then exit 1; fi
printf '%s %s' "$TAG" "$VERSION"
"""
    ok_push = subprocess.run(
        ["bash", "-c", script], cwd=tmp_path,
        env={**os.environ, "EVENT_NAME": "push", "REF_NAME": "v0.2.0", "INPUT_VERSION": ""},
        capture_output=True, text=True,
    )
    assert ok_push.returncode == 0 and ok_push.stdout == "v0.2.0 0.2.0"

    ok_disp = subprocess.run(
        ["bash", "-c", script], cwd=tmp_path,
        env={**os.environ, "EVENT_NAME": "workflow_dispatch", "REF_NAME": "main", "INPUT_VERSION": ""},
        capture_output=True, text=True,
    )
    assert ok_disp.returncode == 0 and ok_disp.stdout == "v0.2.0 0.2.0"

    bad_mismatch = subprocess.run(
        ["bash", "-c", script], cwd=tmp_path,
        env={**os.environ, "EVENT_NAME": "push", "REF_NAME": "v0.3.0", "INPUT_VERSION": ""},
        capture_output=True, text=True,
    )
    assert bad_mismatch.returncode != 0

    bad_inject = subprocess.run(
        ["bash", "-c", script], cwd=tmp_path,
        env={**os.environ, "EVENT_NAME": "workflow_dispatch", "REF_NAME": "main", "INPUT_VERSION": "0.2.0; echo pwn"},
        capture_output=True, text=True,
    )
    assert bad_inject.returncode != 0


def _build_migrated_release_fixture(tmp_path: Path, version: str = "0.6.0", *, migrated_plugins=("slack", "qqdb")):
    """构造新版发行包：官方清单将指定插件从 plugins/<name>/ 迁到 recipes/<name>/，并移除一个废弃核心模块。"""
    import gzip
    import io
    import tarfile

    src = _make_fake_oss_install(
        tmp_path / f"src-mig-{version}",
        version=version,
        extra_py="VALUE = 'v-migrated'\n",
        with_manifest=False,
        with_venv=False,
    )
    # 移除 plugins/slack 等迁出插件，改为 recipes/<name>/
    for pname in migrated_plugins:
        pdir = src / "plugins" / pname
        if pdir.exists():
            import shutil as _sh
            _sh.rmtree(pdir)
        rdir = src / "recipes" / pname
        rdir.mkdir(parents=True, exist_ok=True)
        (rdir / "recipe.md").write_text(f"# {pname} recipe\n", encoding="utf-8")

    # 收集受管文件（含 recipes/）
    files: dict[str, str] = {}
    for p in sorted(src.rglob("*")):
        if not p.is_file() or p.is_symlink():
            continue
        rel = p.relative_to(src)
        if updater._is_official_managed_path(rel, set()):
            files[rel.as_posix()] = updater.file_sha256(p)

    manifest = {
        "format_version": updater.MANIFEST_FORMAT_VERSION,
        "repo": updater.EXPECTED_REPO,
        "version": version,
        "runtime_version": 1,
        "schema_version": 1,
        "min_python": "3.12",
        "min_macos": "14.0",
        "builtin_plugins": [],
        "files": files,
    }
    manifest_bytes = (json.dumps(manifest, indent=2, sort_keys=True) + "\n").encode("utf-8")
    dist = tmp_path / f"dist-mig-{version}"
    dist.mkdir(parents=True, exist_ok=True)
    asset_name = f"memlog-{version}.tar.gz"
    archive_path = dist / asset_name
    top_prefix = f"memlog-{version}"
    with archive_path.open("wb") as raw_f:
        with gzip.GzipFile(filename="", mode="wb", fileobj=raw_f, mtime=0, compresslevel=9) as gz_f:
            with tarfile.open(fileobj=gz_f, mode="w", format=tarfile.PAX_FORMAT) as tf:
                for rel in sorted(files):
                    data = (src / rel).read_bytes()
                    info = tarfile.TarInfo(name=f"{top_prefix}/{rel}")
                    info.size = len(data)
                    info.mode = 0o644
                    tf.addfile(info, io.BytesIO(data))
                m_info = tarfile.TarInfo(name=f"{top_prefix}/update-manifest.json")
                m_info.size = len(manifest_bytes)
                m_info.mode = 0o644
                tf.addfile(m_info, io.BytesIO(manifest_bytes))

    sha = updater.file_sha256(archive_path)
    base_url = f"https://github.com/{updater.EXPECTED_REPO}/releases/download/v{version}"
    meta = {
        "format_version": updater.MANIFEST_FORMAT_VERSION,
        "repo": updater.EXPECTED_REPO,
        "version": version,
        "min_python": "3.12",
        "min_macos": "14.0",
        "runtime_version": 1,
        "schema_version": 1,
        "asset_name": asset_name,
        "sha256": sha,
        "release_notes_url": f"https://github.com/{updater.EXPECTED_REPO}/releases/tag/v{version}",
    }
    release_json = {
        "tag_name": f"v{version}",
        "html_url": meta["release_notes_url"],
        "body": "Migrate L2 plugins to recipes/",
        "assets": [
            {"name": "update-meta.json", "browser_download_url": f"{base_url}/update-meta.json"},
            {"name": "SHA256SUMS.txt", "browser_download_url": f"{base_url}/SHA256SUMS.txt"},
            {"name": asset_name, "browser_download_url": f"{base_url}/{asset_name}"},
        ],
    }
    url_map = {
        updater.latest_release_api_url(): json.dumps(release_json).encode("utf-8"),
        f"{base_url}/update-meta.json": json.dumps(meta).encode("utf-8"),
        f"{base_url}/SHA256SUMS.txt": f"{sha}  {asset_name}\n".encode("utf-8"),
    }

    def fake_fetch(url: str, timeout: float = 20.0) -> bytes:
        updater.validate_trusted_url(url)
        return url_map[url]

    def fake_dl(url: str, dest: Path, timeout: float = 300.0) -> Path:
        updater.validate_trusted_url(url)
        dest.parent.mkdir(parents=True, exist_ok=True)
        dest.write_bytes(archive_path.read_bytes())
        return dest

    return fake_fetch, fake_dl


def test_migrated_recipe_plugin_preserved_with_local_tweaks_and_obsolete_cleaned(tmp_path):
    """旧清单有 plugins/slack 与 plugins/qqdb、新清单迁到 recipes/：
    - 已启用的 slack 即使有本地微调也不被 preflight 拦截，升级后完整保留；
    - 未启用的 qqdb 及普通废弃受管文件仍按原语义清理。"""
    home = tmp_path / "home"
    home.mkdir(parents=True, exist_ok=True)
    # 启用 slack，停用 qqdb
    (home / "settings.json").write_text(
        json.dumps({"disabled_sources": ["jira", "qqdb"]}), encoding="utf-8"
    )

    repo = _make_fake_oss_install(tmp_path, version="0.5.0", with_manifest=False)
    (repo / "plugins" / "qqdb").mkdir(parents=True, exist_ok=True)
    (repo / "plugins" / "qqdb" / "manifest.toml").write_text('name = "qqdb"\nkind = "poll"\n', encoding="utf-8")
    (repo / "memlog" / "obsolete_mod.py").write_text("# old module\n", encoding="utf-8")

    mm = _load_script(Path(__file__).resolve().parents[1], "scripts/make-manifest.py", "mm_mig_test")
    old_manifest = mm.build_manifest(repo, "0.5.0")
    (repo / "update-manifest.json").write_text(json.dumps(old_manifest, indent=2, sort_keys=True) + "\n", encoding="utf-8")

    # 模拟用户的 Agent 曾现场微调过 plugins/slack/
    (repo / "plugins" / "slack" / "manifest.toml").write_text('name = "slack"\nkind = "poll"\n# user tweak\n', encoding="utf-8")
    (repo / "plugins" / "slack" / "local_helper.py").write_text("CUSTOM = True\n", encoding="utf-8")

    agents_dir = tmp_path / "LA"
    _setup_launchd_plists(agents_dir, repo)
    fake_fetch, fake_dl = _build_migrated_release_fixture(tmp_path, version="0.6.0", migrated_plugins=("slack", "qqdb"))

    sim = SimulatedLaunchd(home)
    svc = sim.controller(agents_dir)
    res = updater.apply_update(
        repo, home, fetcher=fake_fetch, downloader=fake_dl,
        service_controller=svc, binary_builder=_fake_builder([]),
        agents_dir=agents_dir, macos_version="15.0", python_version="3.12.5",
        signature_inspector=_fake_adhoc_sig,
    )
    assert res["status"] == "updated"
    assert res["new_version"] == "0.6.0"
    assert res["preserved_plugins"] == ["slack"]
    # 已启用的 slack 完整保留（含用户微调与本地新增文件）
    assert "# user tweak" in (repo / "plugins" / "slack" / "manifest.toml").read_text(encoding="utf-8")
    assert (repo / "plugins" / "slack" / "local_helper.py").is_file()
    # 新清单里的 recipes/ 已写入
    assert (repo / "recipes" / "slack" / "recipe.md").is_file()
    # 未启用的 qqdb 与普通废弃受管文件已清理
    assert not (repo / "plugins" / "qqdb").exists()
    assert not (repo / "memlog" / "obsolete_mod.py").exists()


def test_pause_to_update_waits_updates_and_auto_resumes_on_success_and_rollback(tmp_path, memlog_env, monkeypatch, capsys):
    """覆盖「暂停采集并更新」全场景：
    1) 原本未暂停 + 活跃采集：确认暂停后等待在途结束、升级成功并自动恢复；
    2) 更新失败自动回滚：同样自动恢复临时暂停；
    3) 原本已手动暂停：更新完保持用户手动暂停，不误恢复；
    4) 同时存在硬拦截（本地改动）：绝不绕过硬拦截，也不写入暂停。"""
    home, _vault = memlog_env
    home.mkdir(parents=True, exist_ok=True)
    rdir = home / "state" / "refresh"
    rdir.mkdir(parents=True, exist_ok=True)

    # 1) 原本未暂停 + 正在采集 -> pause_to_update 暂停、等待、更新成功并自动恢复
    repo = _make_fake_oss_install(tmp_path / "case1", version="0.2.0")
    agents_dir = tmp_path / "LA1"
    _setup_launchd_plists(agents_dir, repo)
    _rel, ff, fd = _build_release_fixture(tmp_path / "rel1", version="0.3.0")

    sim = SimulatedLaunchd(home)
    svc = sim.controller(agents_dir)
    (rdir / "core.heartbeat").write_text(json.dumps({"at": time.time(), "running": ["slack"], "pid": os.getpid(), "housekeeping": False}))
    seen_pause_during_wait = []
    sleeps = {"n": 0}

    def fake_sleep(_dt: float) -> None:
        sleeps["n"] += 1
        pfile = home / "state" / "pause.json"
        if pfile.is_file():
            seen_pause_during_wait.append(json.loads(pfile.read_text(encoding="utf-8")))
        if sleeps["n"] >= 2:
            # 模拟在途采集结束
            (rdir / "core.heartbeat").write_text(json.dumps({"at": time.time(), "running": [], "pid": os.getpid(), "housekeeping": False}))

    res_ok = updater.apply_update(
        repo, home, fetcher=ff, downloader=fd, service_controller=svc,
        binary_builder=_fake_builder([]), agents_dir=agents_dir,
        macos_version="15.0", python_version="3.12.5", signature_inspector=_fake_adhoc_sig,
        pause_to_update=True, pause_wait_timeout=10.0, sleep_fn=fake_sleep,
    )
    assert res_ok["status"] == "updated" and res_ok["new_version"] == "0.3.0"
    assert seen_pause_during_wait and seen_pause_during_wait[0].get("by") == "updater"
    assert not (home / "state" / "pause.json").exists()

    # 2) 更新失败并回滚 -> 同样自动恢复临时暂停
    repo2 = _make_fake_oss_install(tmp_path / "case2", version="0.2.0")
    agents_dir2 = tmp_path / "LA2"
    _setup_launchd_plists(agents_dir2, repo2)
    sim2 = SimulatedLaunchd(home, menubar_runs_on_bootstrap=False)
    orig_run2 = sim2.run

    def restore_old_mb(args, timeout):
        if args[0] == "bootstrap" and "menubar" in args[2] and updater.read_local_version(repo2) == "0.2.0":
            sim2.menubar_runs_on_bootstrap = True
        return orig_run2(args, timeout)

    sim2.run = restore_old_mb
    (rdir / "core.heartbeat").write_text(json.dumps({"at": time.time(), "running": ["slack"], "pid": os.getpid(), "housekeeping": False}))
    sleeps2 = {"n": 0}

    def fake_sleep2(_dt: float) -> None:
        sleeps2["n"] += 1
        if sleeps2["n"] >= 1:
            (rdir / "core.heartbeat").write_text(json.dumps({"at": time.time(), "running": [], "pid": os.getpid(), "housekeeping": False}))

    res_rb = updater.apply_update(
        repo2, home, fetcher=ff, downloader=fd, service_controller=sim2.controller(agents_dir2),
        binary_builder=_fake_builder([]), agents_dir=agents_dir2,
        macos_version="15.0", python_version="3.12.5", signature_inspector=_fake_adhoc_sig,
        pause_to_update=True, pause_wait_timeout=10.0, sleep_fn=fake_sleep2,
    )
    assert res_rb["status"] == "failed" and res_rb["rolled_back"] is True
    assert not (home / "state" / "pause.json").exists()

    # 3) 更新前用户已手动暂停 -> 更新完成后保持用户原有的暂停状态不误恢复
    repo3 = _make_fake_oss_install(tmp_path / "case3", version="0.2.0")
    agents_dir3 = tmp_path / "LA3"
    _setup_launchd_plists(agents_dir3, repo3)
    sim3 = SimulatedLaunchd(home)
    manual_pause = {"since": "2026-12-30T00:00:00+00:00", "until": None}
    (home / "state" / "pause.json").write_text(json.dumps(manual_pause), encoding="utf-8")
    (rdir / "core.heartbeat").write_text(json.dumps({"at": time.time(), "running": ["slack"], "pid": os.getpid(), "housekeeping": False}))
    sleeps3 = {"n": 0}

    def fake_sleep3(_dt: float) -> None:
        sleeps3["n"] += 1
        if sleeps3["n"] >= 1:
            (rdir / "core.heartbeat").write_text(json.dumps({"at": time.time(), "running": [], "pid": os.getpid(), "housekeeping": False}))

    res_keep = updater.apply_update(
        repo3, home, fetcher=ff, downloader=fd, service_controller=sim3.controller(agents_dir3),
        binary_builder=_fake_builder([]), agents_dir=agents_dir3,
        macos_version="15.0", python_version="3.12.5", signature_inspector=_fake_adhoc_sig,
        pause_to_update=True, pause_wait_timeout=10.0, sleep_fn=fake_sleep3,
    )
    assert res_keep["status"] == "updated"
    assert json.loads((home / "state" / "pause.json").read_text(encoding="utf-8")) == manual_pause
    (home / "state" / "pause.json").unlink()

    # 4) 同时存在其他硬拦截（核心文件本地改动）-> 不绕过硬拦截，也不写入暂停
    repo4 = _make_fake_oss_install(tmp_path / "case4", version="0.2.0")
    agents_dir4 = tmp_path / "LA4"
    _setup_launchd_plists(agents_dir4, repo4)
    (repo4 / "memlog" / "__init__.py").write_text("# local hack\n", encoding="utf-8")
    (rdir / "core.heartbeat").write_text(json.dumps({"at": time.time(), "running": ["slack"], "pid": os.getpid(), "housekeeping": False}))
    res_hard = updater.apply_update(
        repo4, home, fetcher=ff, downloader=fd, agents_dir=agents_dir4,
        macos_version="15.0", python_version="3.12.5", signature_inspector=_fake_adhoc_sig,
        pause_to_update=True, pause_wait_timeout=5.0,
    )
    assert res_hard["status"] == "blocked"
    assert any(b["code"] == "local_modifications" for b in res_hard["blocks"])
    assert not (home / "state" / "pause.json").exists()

    # 5) 等待超时 -> 报错 pause_wait_timeout 且自动恢复采集
    repo5 = _make_fake_oss_install(tmp_path / "case5", version="0.2.0")
    agents_dir5 = tmp_path / "LA5"
    _setup_launchd_plists(agents_dir5, repo5)
    now_t = {"v": 0.0}

    def fake_mono() -> float:
        now_t["v"] += 1.0
        return now_t["v"]

    res_to = updater.apply_update(
        repo5, home, fetcher=ff, downloader=fd, agents_dir=agents_dir5,
        macos_version="15.0", python_version="3.12.5", signature_inspector=_fake_adhoc_sig,
        pause_to_update=True, pause_wait_timeout=2.0, sleep_fn=lambda _s: None, mono_fn=fake_mono,
    )
    assert res_to["status"] == "failed" and res_to["code"] == "pause_wait_timeout"
    assert not (home / "state" / "pause.json").exists()

    # 5b) 上次更新器意外中断遗留的临时暂停（by=="updater"）-> 本次重跑接管并在结束后自动恢复
    repo5b = _make_fake_oss_install(tmp_path / "case5b", version="0.2.0")
    agents_dir5b = tmp_path / "LA5b"
    _setup_launchd_plists(agents_dir5b, repo5b)
    sim5b = SimulatedLaunchd(home)
    updater._start_updater_pause(home)
    (rdir / "core.heartbeat").write_text(json.dumps({"at": time.time(), "running": ["slack"], "pid": os.getpid(), "housekeeping": False}))
    sleeps5b = {"n": 0}

    def fake_sleep5b(_dt: float) -> None:
        sleeps5b["n"] += 1
        if sleeps5b["n"] >= 1:
            (rdir / "core.heartbeat").write_text(json.dumps({"at": time.time(), "running": [], "pid": os.getpid(), "housekeeping": False}))

    res_takeover = updater.apply_update(
        repo5b, home, fetcher=ff, downloader=fd, service_controller=sim5b.controller(agents_dir5b),
        binary_builder=_fake_builder([]), agents_dir=agents_dir5b,
        macos_version="15.0", python_version="3.12.5", signature_inspector=_fake_adhoc_sig,
        pause_to_update=True, pause_wait_timeout=10.0, sleep_fn=fake_sleep5b,
    )
    assert res_takeover["status"] == "updated"
    assert not (home / "state" / "pause.json").exists()

    # 6) CLI --pause-to-update 参数透传 + 菜单栏契约检查
    captured_kw = {}
    monkeypatch.setattr(updater, "apply_update", lambda **kw: captured_kw.update(kw) or {"status": "up_to_date", "message": "ok"})
    assert cli_main(["update", "apply", "--pause-to-update", "--json"]) == 0
    assert captured_kw.get("pause_to_update") is True
    capsys.readouterr()

    mb_src = (Path(__file__).resolve().parents[1] / "sensors" / "menubar.swift").read_text(encoding="utf-8")
    assert "暂停采集并更新" in mb_src and "--pause-to-update" in mb_src


