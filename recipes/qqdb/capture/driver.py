#!/usr/bin/env python3
"""QQ NT 数据库 key 抓取驱动器（工具版，供 qqdb-toolkit 自动调用）。

流程：lldb 挂副本 QQ → 等 wrapper.node 加载 → 在 nt_sqlite3_key_v2 下断点 →
等用户在副本里扫码登录 → key 写入 600 文件 → 存钥匙串 → 退出副本 QQ。

不向 stdout / 日志打印 key 明文；失败时清理 lldb 与副本 QQ。
普通用户不需要直接运行这个文件（由 ``run.py`` / ``capture.py`` 调用）。
"""
from __future__ import annotations

import argparse
import os
import re
import shutil
import signal
import subprocess
import sys
import threading
import time
from pathlib import Path

HOME = Path.home()
CAP_DIR = HOME / "Library/Application Support/memlog/qq-keycapture"

LOGIN_TIMEOUT = 1800          # 等用户扫码登录的最长等待（秒）
KEYCHAIN_SERVICE = "memlog-qq-db-key"
KEYCHAIN_ACCOUNT = "qq"


class Driver:
    def __init__(self, args) -> None:
        self.app = Path(args.app)
        self.extractor = Path(args.extractor)
        self.keyfile = Path(args.keyfile)
        self.logfile = Path(args.log)
        self.cache = Path(args.cache)
        self.service = args.service
        self.account = args.account
        self.lines: list[str] = []
        self.proc: subprocess.Popen | None = None

    # ── 日志 ─────────────────────────────────────────────────────────────
    def log(self, msg: str) -> None:
        line = f"[{time.strftime('%H:%M:%S')}] {msg}"
        print(line, flush=True)
        try:
            self.logfile.parent.mkdir(parents=True, exist_ok=True)
            with open(self.logfile, "a", encoding="utf-8") as f:
                f.write(line + "\n")
        except OSError:
            pass

    # ── lldb 交互 ────────────────────────────────────────────────────────
    def send(self, cmd: str) -> None:
        self.log("lldb> " + cmd)
        try:
            assert self.proc is not None and self.proc.stdin is not None
            self.proc.stdin.write(cmd + "\n")
            self.proc.stdin.flush()
        except (BrokenPipeError, OSError):
            pass

    def reader(self) -> None:
        assert self.proc is not None and self.proc.stdout is not None
        for raw in iter(self.proc.stdout.readline, ""):
            line = raw.rstrip("\n")
            self.lines.append(line)
            self.log("lldb| " + line)

    def wait_marker(self, substr: str, timeout: float, start: int = 0) -> bool:
        deadline = time.time() + timeout
        while time.time() < deadline:
            if any(substr in ln for ln in self.lines[start:]):
                return True
            if self.proc is not None and self.proc.poll() is not None:
                return False
            time.sleep(0.2)
        return False

    def pgrep(self, pattern: str) -> int | None:
        r = subprocess.run(["pgrep", "-f", pattern], capture_output=True, text=True)
        pids = [int(x) for x in r.stdout.split()]
        return pids[0] if pids else None

    def cleanup(self) -> None:
        if self.proc is not None and self.proc.poll() is None:
            self.send("process detach")
            time.sleep(0.5)
            try:
                self.proc.terminate()
                self.proc.wait(timeout=5)
            except Exception:
                try:
                    self.proc.kill()
                except Exception:
                    pass
        subprocess.run(["pkill", "-9", "-f", str(self.app)], capture_output=True)

    def set_bp_retry(self) -> bool:
        """wrapper.node 已加载后设断点；lldb 模块列表可能滞后，重试。"""
        for attempt in range(1, 26):
            self.send("process interrupt")
            time.sleep(0.6)
            n0 = len(self.lines)
            self.send("qq-setbp")
            if self.wait_marker("断点已设置", 8, n0):
                self.log(f"断点已设置（第 {attempt} 次尝试）")
                return True
            if any("未找到 wrapper.node" in ln for ln in self.lines[n0:]):
                self.send("process continue")
                time.sleep(0.8)
                continue
            time.sleep(0.5)
        return False

    # ── 主流程 ───────────────────────────────────────────────────────────
    def run(self) -> int:
        self.log(f"== QQ key capture start (app={self.app}) ==")

        if not self.app.is_dir():
            self.log(f"FATAL: 副本不存在 {self.app}")
            return 2
        if not self.extractor.is_file():
            self.log(f"FATAL: extractor 不存在 {self.extractor}")
            return 2
        if shutil.which("lldb") is None:
            self.log("FATAL: 找不到 lldb（需要安装 Xcode Command Line Tools：xcode-select --install）")
            return 2
        if subprocess.run(["pgrep", "-x", "QQ"], capture_output=True).stdout.strip():
            self.log("FATAL: 仍有桌面 QQ 在运行，请先退出桌面 QQ")
            return 2
        if self.pgrep(str(self.app / "Contents/MacOS/QQ")):
            self.log("FATAL: 副本 QQ 已在运行，先退出它")
            return 2

        self.keyfile.unlink(missing_ok=True)
        env = dict(os.environ,
                   QQKEY_KEYFILE=str(self.keyfile),
                   QQKEY_CACHE=str(self.cache),
                   QQKEY_WRAPPER=str(self.app / "Contents/Resources/app/wrapper.node"))
        env.pop("QQKEY_VA_HEX", None)          # 不写死地址，按实际加载的 wrapper.node 计算

        self.proc = subprocess.Popen(
            ["lldb"], stdin=subprocess.PIPE, stdout=subprocess.PIPE,
            stderr=subprocess.STDOUT, text=True, bufsize=1, env=env,
        )
        threading.Thread(target=self.reader, daemon=True).start()

        time.sleep(2.0)
        # lldb 的路径带空格：用引号包住
        self.send(f'command script import "{self.extractor}"')
        if not self.wait_marker("QQKEY_READY", 120):
            self.log("FATAL: extractor 加载失败")
            return 2
        self.log("extractor 已加载")

        subprocess.run(["open", str(self.app)], capture_output=True)
        pid = None
        for _ in range(200):
            time.sleep(0.2)
            pid = self.pgrep(str(self.app / "Contents/MacOS/QQ"))
            if pid:
                break
        if not pid:
            self.log("FATAL: 没等到副本 QQ 进程启动")
            return 2
        self.log(f"副本 QQ pid={pid}")

        n0 = len(self.lines)
        self.send(f"process attach --pid {pid}")
        if not self.wait_marker("stopped", 60, n0):
            self.log("FATAL: attach 失败")
            return 2
        time.sleep(1.0)
        self.send("process continue")

        self.log("等待 wrapper.node 加载 ...")
        loaded = False
        deadline = time.time() + 240
        while time.time() < deadline:
            if self.proc.poll() is not None:
                self.log("FATAL: lldb 退出")
                return 2
            r = subprocess.run(["lsof", f"-p{pid}", "-n", "-w"], capture_output=True, text=True)
            if "wrapper.node" in r.stdout:
                loaded = True
                break
            time.sleep(0.4)
        if not loaded:
            self.log("FATAL: wrapper.node 240s 内未加载")
            return 3
        self.log("wrapper.node 已加载，开始下断点")
        time.sleep(0.5)

        if not self.set_bp_retry():
            self.log("FATAL: qq-setbp 失败（模块列表始终没有 wrapper.node）")
            return 4
        self.send("process continue")
        self.log("等待登录事件（请在 QQ 副本窗口扫码登录）")

        deadline = time.time() + LOGIN_TIMEOUT
        key = ""
        last_note = 0
        while time.time() < deadline:
            if self.keyfile.exists():
                time.sleep(0.5)
                key = self.keyfile.read_text(encoding="ascii", errors="replace").strip()
                if key:
                    break
            if self.proc.poll() is not None:
                self.log("FATAL: lldb 意外退出")
                return 5
            if self.pgrep(str(self.app / "Contents/MacOS/QQ")) is None:
                self.log("FATAL: 副本 QQ 已退出（登录窗口被关闭？）")
                return 5
            if time.time() - last_note > 20:
                self.log("... 仍在等待扫码登录")
                last_note = time.time()
            time.sleep(0.3)
        if not key:
            self.log(f"FAIL: {LOGIN_TIMEOUT}s 内未捕获 key")
            return 5
        if not re.fullmatch(r"[\x21-\x7e]{4,128}", key):
            self.log(f"FAIL: key 内容异常 len={len(key)}")
            return 5

        os.chmod(self.keyfile, 0o600)
        self.log(f"KEY_CAPTURED len={len(key)}")

        r = subprocess.run(
            ["security", "add-generic-password", "-U", "-s", self.service, "-a", self.account, "-w"],
            input=f"{key}\n{key}\n", capture_output=True, text=True,
        )
        if r.returncode != 0:
            self.log(f"KEYCHAIN_FAIL rc={r.returncode} {r.stderr.strip()[:200]}")
            return 6
        f = subprocess.run(["security", "find-generic-password", "-s", self.service,
                            "-a", self.account, "-w"], capture_output=True, text=True)
        if f.returncode != 0 or f.stdout.strip() != key:
            self.log(f"KEYCHAIN_VERIFY_FAIL rc={f.returncode}")
            return 6
        self.log(f"KEYCHAIN_OK service={self.service}")
        self.keyfile.unlink(missing_ok=True)
        self.log("key 文件已删除（只在钥匙串保留）")

        try:
            os.kill(pid, signal.SIGTERM)
            for _ in range(40):
                time.sleep(0.5)
                if not self.pgrep(str(self.app / "Contents/MacOS/QQ")):
                    break
        except ProcessLookupError:
            pass
        self.log("副本 QQ 已退出")
        self.log("CAPTURE_DONE")
        return 0


def main() -> int:
    ap = argparse.ArgumentParser(description="QQ 数据库 key 抓取驱动器")
    ap.add_argument("--app", default=str(CAP_DIR / "QQKeyCapture.app"))
    here = Path(__file__).resolve().parent
    ap.add_argument("--extractor", default=str(here / "extractor.py"))
    ap.add_argument("--keyfile", default=str(CAP_DIR / "qq_db_key.txt"))
    ap.add_argument("--log", default=str(CAP_DIR / "capture.log"))
    ap.add_argument("--cache", default=str(CAP_DIR / "va_cache.json"))
    ap.add_argument("--service", default=KEYCHAIN_SERVICE)
    ap.add_argument("--account", default=KEYCHAIN_ACCOUNT)
    args = ap.parse_args()

    d = Driver(args)
    rc = 1
    try:
        rc = d.run()
    except KeyboardInterrupt:
        rc = 130
    finally:
        d.cleanup()
    return rc


if __name__ == "__main__":
    sys.exit(main())
