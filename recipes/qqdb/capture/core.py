"""抓 QQ 数据库 key 的编排：检查环境 → 准备 QQ 副本 → lldb 抓取 → 清理现场。

由 ``plugins/qqdb/get_key.py`` 调用（面向用户的那一层负责提示和校验）。
这一过程中不打印 key 明文，key 只写进 macOS 钥匙串。
"""
from __future__ import annotations

import shutil
import subprocess
import sys
import time
from pathlib import Path

HERE = Path(__file__).resolve().parent
CAP_DIR = Path.home() / "Library/Application Support/memlog/qq-keycapture"
COPY_APP = CAP_DIR / "QQKeyCapture.app"
QQ_APP = Path("/Applications/QQ.app")
LOG_FILE = CAP_DIR / "capture.log"
KEYCHAIN_SERVICE = "memlog-qq-db-key"
KEYCHAIN_ACCOUNT = "qq"

# 驱动输出里值得给用户看的关键行（完整输出在 capture.log）
SHOW_MARKERS = (
    "== QQ key", "extractor 已加载", "副本 QQ pid", "wrapper.node 已加载", "断点已设置",
    "等待登录", "仍在等待", "KEY_CAPTURED", "KEYCHAIN_OK", "KEYCHAIN_FAIL", "KEYCHAIN_VERIFY_FAIL",
    "CAPTURE_DONE", "FATAL", "FAIL", "副本 QQ 已退出", "key 文件已删除",
)


class Failure(RuntimeError):
    """可以直接展示给用户的错误。"""


def say(ui, msg: str = "") -> None:
    if ui is None:
        print(msg, flush=True)
    else:
        ui.say(msg)


def _run(cmd, **kw):
    return subprocess.run(cmd, capture_output=True, text=True, **kw)


def wait_until(fn, timeout: float, step: float = 0.5) -> bool:
    end = time.time() + timeout
    while time.time() < end:
        if fn():
            return True
        time.sleep(step)
    return False


def desktop_qq_running() -> bool:
    return bool(_run(["pgrep", "-x", "QQ"]).stdout.strip())


def copy_qq_pid() -> int | None:
    r = _run(["pgrep", "-f", f"{COPY_APP}/Contents/MacOS/QQ"])
    pids = [int(x) for x in r.stdout.split() if x.isdigit()]
    return pids[0] if pids else None


def keychain_has_key() -> bool:
    """只看钥匙串里有没有这条记录，不读取、不打印 key。"""
    r = _run(["security", "find-generic-password", "-s", KEYCHAIN_SERVICE, "-a", KEYCHAIN_ACCOUNT])
    return r.returncode == 0


# ── 环境检查 ───────────────────────────────────────────────────────────────

def preflight() -> list[tuple[str, bool, str]]:
    items = []
    items.append(("系统", sys.platform == "darwin", "macOS" if sys.platform == "darwin" else sys.platform))
    items.append(("桌面 QQ", QQ_APP.is_dir(), str(QQ_APP)))
    lldb = shutil.which("lldb")
    items.append(("lldb（Xcode 命令行工具）", lldb is not None,
                  lldb or "没装，终端运行 xcode-select --install 后再试"))
    items.append(("QQ 副本（抓 key 用）", COPY_APP.is_dir(),
                  str(COPY_APP) if COPY_APP.is_dir() else "首次抓 key 时自动创建"))
    items.append(("钥匙串 QQ key", keychain_has_key(),
                  "已有" if keychain_has_key() else "没有（首次运行会引导抓取）"))
    return items


# ── 退出桌面 QQ ────────────────────────────────────────────────────────────

def quit_desktop_qq(ui) -> None:
    if not desktop_qq_running():
        return
    if not ui.ask_yes_no("抓 key 需要先退出桌面 QQ。现在自动退出 QQ 吗？（成功后可以再打开）", True):
        raise Failure("请先手动退出桌面 QQ（Cmd+Q），再重新运行本脚本。")
    _run(["osascript", "-e", 'tell application "QQ" to quit'])
    if not wait_until(lambda: not desktop_qq_running(), 40):
        raise Failure("桌面 QQ 没有退出。请手动按 Cmd+Q，等图标消失后重试。")


# ── 准备副本 ───────────────────────────────────────────────────────────────

def _resign(app: Path) -> None:
    ent = HERE / "ent.plist"
    if not ent.is_file():
        raise Failure(f"缺少重签文件 {ent}（仓库文件不完整）")
    r = _run(["codesign", "--force", "--deep", "--sign", "-", str(app)])
    if r.returncode != 0:
        raise Failure(f"重签 QQ 副本失败：{r.stderr.strip()[:300]}")
    r = _run(["codesign", "--force", "--sign", "-", "--entitlements", str(ent),
              str(app / "Contents/MacOS/QQ")])
    if r.returncode != 0:
        raise Failure(f"重签 QQ 主程序失败：{r.stderr.strip()[:300]}")


def build_copy(ui, refresh: bool = False) -> Path:
    """QQ 副本：第一次从 /Applications 克隆 + ad-hoc 重签；之后直接复用。"""
    if refresh:
        shutil.rmtree(COPY_APP, ignore_errors=True)
    if COPY_APP.is_dir():
        return COPY_APP
    if not QQ_APP.is_dir():
        raise Failure("找不到 /Applications/QQ.app，请先在 App Store / 官网装好桌面 QQ。")
    say(ui, "第一次运行：正在准备 QQ 副本（只做一次；原版 QQ 不会被改动）…")
    CAP_DIR.mkdir(parents=True, exist_ok=True)
    r = _run(["cp", "-Rc", str(QQ_APP), str(COPY_APP)])
    if r.returncode != 0:                      # 老文件系统不支持 clone 时退回 ditto
        shutil.rmtree(COPY_APP, ignore_errors=True)
        r = _run(["ditto", str(QQ_APP), str(COPY_APP)])
        if r.returncode != 0:
            raise Failure(f"复制 QQ 失败：{r.stderr.strip()[:300]}")
    _resign(COPY_APP)
    return COPY_APP


# ── 容器软链接 ─────────────────────────────────────────────────────────────

def ensure_symlink(account: Path) -> tuple[Path, bool]:
    """副本 QQ 是非沙盒的，读 ``~/Library/Application Support/QQ``；把真实账号目录软链进去。"""
    root = Path.home() / "Library/Application Support/QQ"
    root.mkdir(parents=True, exist_ok=True)
    link = root / account.name
    if link.is_symlink():
        if link.resolve() == account.resolve():
            return link, False
        link.unlink()
    elif link.exists():
        raise Failure(f"{link} 已存在且不是软链接。请先退出副本 QQ，把这个目录改名或删掉后重试。")
    link.symlink_to(account, target_is_directory=True)
    return link, True


# ── 抓取 ───────────────────────────────────────────────────────────────────

def run_driver(ui, app: Path) -> int:
    cmd = [sys.executable, str(HERE / "driver.py"),
           "--app", str(app),
           "--extractor", str(HERE / "extractor.py"),
           "--keyfile", str(CAP_DIR / "qq_db_key.txt"),
           "--log", str(LOG_FILE),
           "--cache", str(CAP_DIR / "va_cache.json")]
    p = subprocess.Popen(cmd, stdout=subprocess.PIPE, stderr=subprocess.STDOUT,
                         text=True, bufsize=1)
    assert p.stdout is not None
    for line in p.stdout:
        line = line.rstrip()
        if any(m in line for m in SHOW_MARKERS):
            say(ui, "  " + line)
    return p.wait()


def capture(ui, account: Path) -> None:
    """完整抓取流程；成功后 key 在钥匙串里（不会打印明文）。"""
    if shutil.which("lldb") is None:
        raise Failure("缺 lldb。请打开「终端」运行：xcode-select --install\n装好后重新运行本脚本。")
    quit_desktop_qq(ui)
    if copy_qq_pid():
        _run(["pkill", "-9", "-f", str(COPY_APP)])
    app = build_copy(ui)
    link, created = ensure_symlink(account)
    say(ui, "")
    say(ui, "接下来会打开一个「QQ 副本」窗口：")
    say(ui, "  1. 在副本里点登录，用手机扫码（和平时登录一样）；")
    say(ui, "  2. 登录成功后 key 会自动抓取，副本窗口会自己关闭；")
    say(ui, "  3. 期间不要关闭副本窗口，也不要退出终端。")
    say(ui, f"详细日志：{LOG_FILE}")
    say(ui, "")
    try:
        rc = run_driver(ui, app)
    finally:
        if created:
            try:
                link.unlink()
            except OSError:
                pass
    if rc != 0:
        raise Failure(f"抓取没有完成（错误码 {rc}）。常见原因：没有扫码登录 / 关闭了副本窗口 / "
                      f"QQ 版本更新导致定位失败。\n详细日志：{LOG_FILE}\n可以重新运行本脚本再试一次。")
    say(ui, "key 已抓到，并保存进 macOS 钥匙串（不会显示明文）。")
