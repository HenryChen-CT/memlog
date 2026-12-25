"""把本地控制台开成独立的应用窗口（没有地址栏和标签页）。

借用本机已有的 Chromium 系浏览器的 `--app` 模式，不引入 GUI 依赖；一个都没有时退回默认浏览器。
用单独的浏览器配置目录：窗口大小和位置才会生效，也不碰用户自己的浏览器登录态和扩展。
"""
from __future__ import annotations

import os
import shutil
import subprocess
import sys
import webbrowser
from pathlib import Path

from memlog import paths

DEFAULT_SIZE = (980, 760)

_WIN_BROWSERS = (
    r"Microsoft\Edge\Application\msedge.exe",
    r"Google\Chrome\Application\chrome.exe",
    r"BraveSoftware\Brave-Browser\Application\brave.exe",
    r"Chromium\Application\chrome.exe",
)
_MAC_BROWSERS = ("Google Chrome", "Microsoft Edge", "Brave Browser", "Chromium")
_LINUX_BROWSERS = ("google-chrome", "google-chrome-stable", "microsoft-edge", "microsoft-edge-stable",
                   "brave-browser", "chromium", "chromium-browser")


def find_browser() -> str | None:
    """支持 `--app` 的浏览器路径。`MEMLOG_BROWSER` 可以指定一个。"""
    custom = os.environ.get("MEMLOG_BROWSER")
    if custom:
        return custom if Path(custom).is_file() else shutil.which(custom)
    if sys.platform == "win32":
        roots = [os.environ.get(k) for k in ("ProgramFiles", "ProgramFiles(x86)", "LOCALAPPDATA")]
        candidates = [Path(root) / rel for rel in _WIN_BROWSERS for root in roots if root]
    elif sys.platform == "darwin":
        candidates = [root / f"{name}.app/Contents/MacOS/{name}" for name in _MAC_BROWSERS
                      for root in (Path("/Applications"), Path.home() / "Applications")]
    else:
        return next((found for name in _LINUX_BROWSERS if (found := shutil.which(name))), None)
    return next((str(c) for c in candidates if c.is_file()), None)


def window_command(browser: str, url: str, size: tuple[int, int] = DEFAULT_SIZE,
                   position: tuple[int, int] | None = None) -> list[str]:
    cmd = [
        browser, f"--app={url}", f"--user-data-dir={paths.state_dir() / 'app-window'}",
        f"--window-size={size[0]},{size[1]}",
        "--no-first-run", "--no-default-browser-check", "--disable-sync", "--disable-extensions",
        "--disable-background-mode",                # 关掉窗口后不留后台进程
        "--disk-cache-size=1048576",                # 页面不缓存，别白占磁盘
    ]
    if position is not None:
        cmd.append(f"--window-position={position[0]},{position[1]}")
    return cmd


def open_window(url: str, size: tuple[int, int] = DEFAULT_SIZE,
                position: tuple[int, int] | None = None) -> subprocess.Popen | None:
    """打开应用窗口并返回浏览器进程；没有可用浏览器或启动失败时用默认浏览器打开，返回 None。"""
    browser = find_browser()
    if browser:
        try:
            return subprocess.Popen(window_command(browser, url, size, position), stdin=subprocess.DEVNULL,
                                    stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
        except OSError:
            pass
    webbrowser.open(url)
    return None
