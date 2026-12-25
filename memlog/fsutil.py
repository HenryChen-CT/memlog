"""跨平台文件 / 进程小工具：把 Windows 和 POSIX 的差异收在一处，POSIX 上都是原样直通。

- Windows 上目标文件正被别的进程（MCP 服务、网页控制台、杀毒软件）打开时，os.replace / unlink 会抛
  PermissionError，通常几十毫秒后就好，所以短暂重试。POSIX 上 PermissionError 是真的没权限，不重试。
- Windows 默认不支持超过 260 个字符的路径（要改注册表才行）：能列出文件名，但 stat / open 报「找不到路径」。
  加 ``\\\\?\\`` 前缀可以绕过。Claude Code 用整个工作目录当目录名，很容易超长。
"""
import os
import re
import subprocess
import sys
import time

_DRIVE_RE = re.compile(r"^[A-Za-z]:[\\/]")
LONG_PREFIX = "\\\\?\\"


def _retry(fn, retries: int, delay: float) -> None:
    for attempt in range(retries):
        try:
            fn()
            return
        except PermissionError:
            if sys.platform != "win32" or attempt + 1 >= retries:
                raise
            time.sleep(delay * (attempt + 1))


def replace_file(tmp, path, retries: int = 8, delay: float = 0.02) -> None:
    """原子替换文件；Windows 下目标文件短时被占用时重试（最多约半秒）。"""
    _retry(lambda: os.replace(tmp, path), retries, delay)


def unlink_file(path, retries: int = 5, delay: float = 0.02) -> None:
    """删除文件；Windows 下短时被占用时重试。文件不存在照常抛 FileNotFoundError。"""
    _retry(lambda: os.unlink(path), retries, delay)


def long_path(path) -> str:
    """能打开超长路径的写法：Windows 盘符路径加 ``\\\\?\\`` 前缀；其他情况原样返回。"""
    text = os.fspath(path)
    if sys.platform != "win32" or not _DRIVE_RE.match(text):
        return text
    return LONG_PREFIX + os.path.normpath(text)


def normalize_cwd(path: str) -> str:
    """统一 Windows 工作目录的写法（``c:/work/demo``、``c:\\work\\demo`` → ``C:\\work\\demo``）。

    Cursor / VS Code 记的是小写盘符，有的还用正斜杠；不统一的话同一个目录会变成几个采集单元。
    只看字符串形式，不是盘符路径的（macOS / Linux）原样返回。
    """
    if not path or not _DRIVE_RE.match(path):
        return path
    text = path[0].upper() + path[1:].replace("/", "\\")
    return text if len(text) <= 3 else text.rstrip("\\")


def no_window() -> dict:
    """给 subprocess 的参数：后台核心没有控制台，不加这个的话每轮采集都会弹一个黑窗口。"""
    if sys.platform != "win32":
        return {}
    return {"creationflags": getattr(subprocess, "CREATE_NO_WINDOW", 0)}
