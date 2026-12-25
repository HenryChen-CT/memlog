"""Windows 托盘（`memlog tray`）：对应 macOS 的原生菜单栏。

左键打开控制台窗口，右键是状态和常用操作。只用标准库（ctypes 调 Win32），不加依赖。
托盘进程自己带着网页控制台的本地服务，不需要另外运行 `memlog ui`；采集仍由核心进程负责，退出托盘不影响采集。

这个文件在任何平台都能导入：和系统无关的部分（菜单内容、图标像素）可以直接测，Win32 调用都在 `_Tray` 里。
"""
from __future__ import annotations

import os
import struct
import subprocess
import sys
import threading
import time
from datetime import datetime
from pathlib import Path

from memlog import app_window, paths, pause, refresh, web_ui

try:
    from memlog import git_update, updater
except ImportError:                                  # 私有版不包含 OSS 一键更新模块
    git_update = updater = None  # type: ignore[assignment]

APP_NAME = "memlog"
RUN_KEY = r"Software\Microsoft\Windows\CurrentVersion\Run"
RUN_VALUE = "memlog-tray"
WINDOW_CLASS = "memlog-tray-window"
PANEL_SIZE = (560, 760)
PANEL_MARGIN = 12
POLL_MS = 10_000
ICON_SIZE = 32

COLORS = {
    "running": (0x1A, 0x9C, 0x5B),
    "syncing": (0x00, 0x66, 0xCC),
    "quiet": (0x6B, 0x6F, 0xB5),
    "paused": (0xD9, 0x82, 0x1B),
    "offline": (0x8A, 0x8A, 0x8F),
    "error": (0xD0, 0x3B, 0x3B),
}

# 菜单命令编号
(CMD_OPEN, CMD_REFRESH, CMD_PAUSE_15, CMD_PAUSE_60, CMD_PAUSE_FOREVER, CMD_RESUME, CMD_AUTOSTART, CMD_UPDATE,
 CMD_QUIT) = range(1, 10)
PAUSE_MINUTES = {CMD_PAUSE_15: 15, CMD_PAUSE_60: 60, CMD_PAUSE_FOREVER: None}


# ---- 和系统无关的部分 ----

def _local_hhmm(ts: str | None) -> str:
    dt = web_ui._parse_iso(ts)
    return dt.astimezone().strftime("%H:%M") if dt else "—"


def icon_state(status: dict, sources: list[dict]) -> str:
    """图标颜色：正常运行但有来源出错时标红，其余跟随核心状态。"""
    state = status.get("state") or "offline"
    if state in ("running", "quiet") and any(s["enabled"] and s["state"] == "error" for s in sources):
        return "error"
    return state if state in COLORS else "offline"


def status_text(status: dict) -> str:
    paused = status.get("paused")
    if paused:
        return f"已暂停，{_local_hhmm(paused['until'])} 恢复" if paused.get("until") else "已暂停，需手动恢复"
    return status.get("label") or "核心未运行"


def tooltip(status: dict, sources: list[dict]) -> str:
    lines = [f"{APP_NAME} · {status_text(status)}", f"今日 {sum(s['today'] for s in sources if s['enabled'])} 条"]
    failed = [s["label"] for s in sources if s["enabled"] and s["state"] == "error"]
    if failed:
        lines.append("出错：" + "、".join(failed))
    return "\n".join(lines)[:127]                    # szTip 上限 128 个字符，含结尾


def source_line(source: dict) -> str:
    if source["state"] == "error":
        return f"{source['label']}：出错"
    return f"{source['label']}：今日 {source['today']} 条，同步于 {_local_hhmm(source.get('last'))}"


def build_menu(status: dict, sources: list[dict], autostart: bool, updating: bool = False) -> list:
    """菜单内容。每项是 None（分隔线）或 (命令编号, 文字, 是否勾选)；编号 0 = 只显示不能点；编号是列表 = 子菜单。"""
    menu: list = [(CMD_OPEN, "打开控制台", False), None, (0, status_text(status), False)]
    menu += [(0, source_line(s), False) for s in sources if s["enabled"]]
    menu += [None, (CMD_REFRESH, "立即刷新", False)]
    if status.get("paused"):
        menu.append((CMD_RESUME, "恢复采集", False))
    else:
        menu.append(([(CMD_PAUSE_15, "15 分钟", False), (CMD_PAUSE_60, "1 小时", False),
                      (CMD_PAUSE_FOREVER, "直到手动恢复", False)], "暂停采集", False))
    menu += [None]
    if git_update is not None or updater is not None:
        menu.append((0, "正在检查或安装更新…", False) if updating else (CMD_UPDATE, "检查更新…", False))
    menu += [(CMD_AUTOSTART, "登录时自动启动", autostart), (CMD_QUIT, "退出托盘（采集不受影响）", False)]
    return menu


def update_prompt(res: dict) -> tuple[str, bool]:
    """检查结果的弹窗文字，以及能不能更新。"""
    status = res.get("status")
    if status == "available":
        u = res["update"]
        lines = [f"当前：v{res['current_version']}", f"最新：v{u['version']}", ""]
        subjects = [s for s in u.get("release_notes", "").splitlines() if s.strip()]
        if subjects:
            lines += ["更新内容：", *(f"• {s[:80]}" for s in subjects[:8])]
            if u.get("commit_count", 0) > len(subjects[:8]):
                lines.append(f"（共 {u['commit_count']} 个提交）")
            lines.append("")
        return "\n".join([*lines, "更新时会短暂重启后台核心，失败会自动退回旧版。现在更新吗？"]), True
    if status == "blocked":
        reasons = [b["message"] for b in res.get("blocks") or []] or [res.get("message") or "未知原因"]
        head = f"有新版本 v{res['latest_version']}，但现在不能一键更新：" if res.get("latest_version") else "现在不能一键更新："
        return "\n\n".join([head, *reasons]), False
    return res.get("message") or "检查更新失败。", False


def update_result(res: dict) -> str:
    if res.get("status") == "updated":
        text = f"已更新到 v{res['new_version']}，托盘会自动重启。\n已经打开的 agent 会话要重开才能用上新版。"
        return text + ("\n\n核心是在前台运行的，请手动重启 memlog run。" if res.get("restart_needed") else "")
    if res.get("status") == "failed":
        return ("更新失败，已退回旧版：" if res.get("rolled_back") else "更新失败：") + str(res.get("message"))
    return update_prompt(res)[0]


def request_refresh(sources: list[dict]) -> list[str]:
    names = [s["name"] for s in sources if s["enabled"] and s["kind"] == "poll"]
    for name in names:
        refresh.request(name, quick=False)
    return names


def icon_bits(rgb: tuple[int, int, int], size: int = ICON_SIZE) -> bytes:
    """画图标：圆角方块加三条「记录行」。返回 CreateIconFromResourceEx 要的 DIB（32 位 BGRA，自下而上，带掩码）。"""
    radius, samples = size * 0.24, 4
    bars = [(0.28, 0.72, 0.27, 0.36), (0.28, 0.72, 0.455, 0.545), (0.28, 0.56, 0.64, 0.73)]

    def inside(x: float, y: float) -> bool:
        dx = max(radius - x, x - (size - radius), 0.0)
        dy = max(radius - y, y - (size - radius), 0.0)
        return dx * dx + dy * dy <= radius * radius

    rows = []
    for py in range(size):
        row = bytearray()
        for px in range(size):
            cover = white = 0
            for i in range(samples * samples):       # 超采样抗锯齿
                x = px + (i % samples + 0.5) / samples
                y = py + (i // samples + 0.5) / samples
                if inside(x, y):
                    cover += 1
                    white += any(x0 <= x / size <= x1 and y0 <= y / size <= y1 for x0, x1, y0, y1 in bars)
            mix = white / cover if cover else 0.0
            r, g, b = (round(c + (255 - c) * mix) for c in rgb)
            row += bytes((b, g, r, round(255 * cover / (samples * samples))))
        rows.append(bytes(row))
    header = struct.pack("<IiiHHIIiiII", 40, size, size * 2, 1, 32, 0, 0, 0, 0, 0, 0)
    mask = bytes(((size + 31) // 32) * 4 * size)
    return header + b"".join(reversed(rows)) + mask


def panel_position(work_area: tuple[int, int, int, int], scale: float,
                   size: tuple[int, int] = PANEL_SIZE) -> tuple[tuple[int, int], tuple[int, int]]:
    """窗口贴着工作区右下角（托盘旁边）。work_area 是物理像素，浏览器参数要逻辑像素；屏幕放不下就缩小。"""
    left, top, right, bottom = (round(v / scale) for v in work_area)
    width = min(size[0], right - left - 2 * PANEL_MARGIN)
    height = min(size[1], bottom - top - 2 * PANEL_MARGIN)
    return (width, height), (right - width - PANEL_MARGIN, bottom - height - PANEL_MARGIN)


# ---- 登录自启与开始菜单 ----

def launch_command(open_now: bool = False) -> list[str]:
    """用 pythonw.exe 启动，不弹控制台窗口。"""
    exe = Path(sys.executable)
    pythonw = exe.with_name("pythonw.exe")
    return [str(pythonw if pythonw.exists() else exe), "-m", "memlog.cli", "tray", *(["--open"] if open_now else [])]


def autostart_enabled() -> bool:
    import winreg
    try:
        with winreg.OpenKey(winreg.HKEY_CURRENT_USER, RUN_KEY) as key:
            return bool(winreg.QueryValueEx(key, RUN_VALUE)[0])
    except OSError:
        return False


def set_autostart(enabled: bool) -> None:
    """写当前用户的 Run 键，不需要管理员。"""
    import winreg
    with winreg.CreateKey(winreg.HKEY_CURRENT_USER, RUN_KEY) as key:
        if enabled:
            winreg.SetValueEx(key, RUN_VALUE, 0, winreg.REG_SZ, subprocess.list2cmdline(launch_command()))
            return
        try:
            winreg.DeleteValue(key, RUN_VALUE)
        except FileNotFoundError:
            pass


def shortcut_path() -> Path:
    return Path(os.environ["APPDATA"]) / "Microsoft/Windows/Start Menu/Programs/memlog.lnk"


def create_shortcut() -> bool:
    """在开始菜单放一个快捷方式，退出托盘后还能找回来。路径走环境变量传，中文和引号都不用转义。"""
    exe, *args = launch_command(open_now=True)
    script = ("$s=(New-Object -ComObject WScript.Shell).CreateShortcut($env:ML_LNK);"
              "$s.TargetPath=$env:ML_EXE;$s.Arguments=$env:ML_ARGS;$s.WorkingDirectory=$env:ML_DIR;$s.Save()")
    env = {**os.environ, "ML_LNK": str(shortcut_path()), "ML_EXE": exe,
           "ML_ARGS": subprocess.list2cmdline(args), "ML_DIR": str(paths.REPO)}
    try:
        r = subprocess.run(["powershell", "-NoProfile", "-NonInteractive", "-Command", script], env=env,
                           check=False, capture_output=True, timeout=30,
                           creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0))
    except (OSError, subprocess.TimeoutExpired):
        return False
    return r.returncode == 0 and shortcut_path().exists()


def install() -> int:
    set_autostart(True)
    print("已设置登录时自动启动托盘")
    if create_shortcut():
        print(f"已添加开始菜单快捷方式：{shortcut_path()}")
    else:
        print("没能添加开始菜单快捷方式，可以用 `memlog tray` 启动")
    subprocess.Popen(launch_command(), cwd=str(paths.REPO), stdin=subprocess.DEVNULL, stdout=subprocess.DEVNULL,
                     stderr=subprocess.DEVNULL)
    print("托盘已启动；没看到图标时点任务栏右侧的 ^ 展开")
    return 0


def uninstall() -> int:
    set_autostart(False)
    shortcut_path().unlink(missing_ok=True)
    stopped = _Win32().signal_existing(quit_=True)
    print("已移除托盘的自动启动和快捷方式" + ("，并退出托盘" if stopped else ""))
    return 0


# ---- Win32 ----

WM_DESTROY, WM_CLOSE, WM_NULL, WM_TIMER = 0x0002, 0x0010, 0x0000, 0x0113
WM_LBUTTONUP, WM_RBUTTONUP, WM_CONTEXTMENU = 0x0202, 0x0205, 0x007B
WM_TRAY = 0x8000 + 1                                 # 图标上的鼠标事件
WM_OPEN = 0x8000 + 2                                 # 第二个实例请已有实例打开窗口
NIM_ADD, NIM_MODIFY, NIM_DELETE = 0, 1, 2
NIF_MESSAGE, NIF_ICON, NIF_TIP = 1, 2, 4
MF_GRAYED, MF_CHECKED, MF_POPUP, MF_SEPARATOR = 0x1, 0x8, 0x10, 0x800
TPM_RIGHTBUTTON, TPM_NONOTIFY, TPM_RETURNCMD = 0x2, 0x80, 0x100
ERROR_ALREADY_EXISTS = 183


class _Win32:
    """用到的 Win32 函数和结构。参数类型都写明：64 位下句柄默认按 int 传会被截断。"""

    def __init__(self):
        import ctypes
        from ctypes import wintypes as w
        self.ctypes, self.w = ctypes, w
        self.user32 = u = ctypes.WinDLL("user32", use_last_error=True)
        self.shell32 = s = ctypes.WinDLL("shell32", use_last_error=True)
        self.kernel32 = k = ctypes.WinDLL("kernel32", use_last_error=True)
        lresult, uintp = ctypes.c_ssize_t, ctypes.c_size_t
        self.WNDPROC = ctypes.WINFUNCTYPE(lresult, w.HWND, w.UINT, w.WPARAM, w.LPARAM)
        self.ENUMPROC = ctypes.WINFUNCTYPE(w.BOOL, w.HWND, w.LPARAM)

        class WNDCLASS(ctypes.Structure):
            _fields_ = [("style", w.UINT), ("lpfnWndProc", self.WNDPROC), ("cbClsExtra", ctypes.c_int),
                        ("cbWndExtra", ctypes.c_int), ("hInstance", w.HINSTANCE), ("hIcon", w.HICON),
                        ("hCursor", w.HANDLE), ("hbrBackground", w.HBRUSH), ("lpszMenuName", w.LPCWSTR),
                        ("lpszClassName", w.LPCWSTR)]

        class NOTIFYICONDATA(ctypes.Structure):
            _fields_ = [("cbSize", w.DWORD), ("hWnd", w.HWND), ("uID", w.UINT), ("uFlags", w.UINT),
                        ("uCallbackMessage", w.UINT), ("hIcon", w.HICON), ("szTip", w.WCHAR * 128),
                        ("dwState", w.DWORD), ("dwStateMask", w.DWORD), ("szInfo", w.WCHAR * 256),
                        ("uVersion", w.UINT), ("szInfoTitle", w.WCHAR * 64), ("dwInfoFlags", w.DWORD),
                        ("guidItem", ctypes.c_byte * 16), ("hBalloonIcon", w.HICON)]

        self.WNDCLASS, self.NOTIFYICONDATA = WNDCLASS, NOTIFYICONDATA

        def sig(fn, res, *args):
            fn.restype, fn.argtypes = res, args

        sig(u.DefWindowProcW, lresult, w.HWND, w.UINT, w.WPARAM, w.LPARAM)
        sig(u.RegisterClassW, w.ATOM, ctypes.POINTER(WNDCLASS))
        sig(u.CreateWindowExW, w.HWND, w.DWORD, w.LPCWSTR, w.LPCWSTR, w.DWORD, ctypes.c_int, ctypes.c_int,
            ctypes.c_int, ctypes.c_int, w.HWND, w.HMENU, w.HINSTANCE, w.LPVOID)
        sig(u.DestroyWindow, w.BOOL, w.HWND)
        sig(u.FindWindowW, w.HWND, w.LPCWSTR, w.LPCWSTR)
        sig(u.PostMessageW, w.BOOL, w.HWND, w.UINT, w.WPARAM, w.LPARAM)
        sig(u.PostQuitMessage, None, ctypes.c_int)
        sig(u.GetMessageW, ctypes.c_int, ctypes.POINTER(w.MSG), w.HWND, w.UINT, w.UINT)
        sig(u.TranslateMessage, w.BOOL, ctypes.POINTER(w.MSG))
        sig(u.DispatchMessageW, lresult, ctypes.POINTER(w.MSG))
        sig(u.RegisterWindowMessageW, w.UINT, w.LPCWSTR)
        sig(u.SetTimer, uintp, w.HWND, uintp, w.UINT, w.LPVOID)
        sig(u.CreatePopupMenu, w.HMENU)
        sig(u.AppendMenuW, w.BOOL, w.HMENU, w.UINT, uintp, w.LPCWSTR)
        sig(u.TrackPopupMenu, ctypes.c_int, w.HMENU, w.UINT, ctypes.c_int, ctypes.c_int, ctypes.c_int, w.HWND,
            w.LPVOID)
        sig(u.DestroyMenu, w.BOOL, w.HMENU)
        sig(u.GetCursorPos, w.BOOL, ctypes.POINTER(w.POINT))
        sig(u.SetForegroundWindow, w.BOOL, w.HWND)
        sig(u.ShowWindow, w.BOOL, w.HWND, ctypes.c_int)
        sig(u.IsIconic, w.BOOL, w.HWND)
        sig(u.IsWindowVisible, w.BOOL, w.HWND)
        sig(u.EnumWindows, w.BOOL, self.ENUMPROC, w.LPARAM)
        sig(u.GetWindowThreadProcessId, w.DWORD, w.HWND, ctypes.POINTER(w.DWORD))
        sig(u.GetWindowTextLengthW, ctypes.c_int, w.HWND)
        sig(u.CreateIconFromResourceEx, w.HICON, ctypes.c_char_p, w.DWORD, w.BOOL, w.DWORD, ctypes.c_int,
            ctypes.c_int, w.UINT)
        sig(u.DestroyIcon, w.BOOL, w.HICON)
        sig(u.SystemParametersInfoW, w.BOOL, w.UINT, w.UINT, w.LPVOID, w.UINT)
        sig(s.Shell_NotifyIconW, w.BOOL, w.DWORD, ctypes.POINTER(NOTIFYICONDATA))
        sig(k.CreateMutexW, w.HANDLE, w.LPVOID, w.BOOL, w.LPCWSTR)
        sig(k.GetModuleHandleW, w.HMODULE, w.LPCWSTR)
        sig(k.CloseHandle, w.BOOL, w.HANDLE)
        sig(u.MessageBoxW, ctypes.c_int, w.HWND, w.LPCWSTR, w.LPCWSTR, w.UINT)

    def acquire_single_instance(self, wait: float = 0.0) -> bool:
        """本次登录只留一个托盘；句柄留到进程结束。wait：更新后重启时，等旧托盘退出的秒数。"""
        deadline = time.monotonic() + wait
        while True:
            handle = self.kernel32.CreateMutexW(None, False, "Local\\memlog-tray")
            if self.ctypes.get_last_error() != ERROR_ALREADY_EXISTS:
                self._mutex = handle
                return True
            self.kernel32.CloseHandle(handle)
            if time.monotonic() >= deadline:
                return False
            time.sleep(0.2)

    def message(self, text: str, ask: bool = False, warn: bool = False) -> bool:
        """弹窗。ask 时显示「是 / 否」，返回是否点了「是」。"""
        # MB_SETFOREGROUND + MB_SYSTEMMODAL：后台线程弹的窗只加 MB_TOPMOST 实测不会置顶，会被别的窗口盖住
        flags = 0x00010000 | 0x00001000 | (0x24 if ask else 0x30 if warn else 0x40)
        return self.user32.MessageBoxW(None, text, "memlog 更新", flags) == 6           # IDYES

    def signal_existing(self, quit_: bool = False) -> bool:
        hwnd = self.user32.FindWindowW(WINDOW_CLASS, None)
        self.user32.AllowSetForegroundWindow(self.w.DWORD(-1))   # 把前台权限让给已有实例，窗口才能到最前
        return bool(hwnd) and bool(self.user32.PostMessageW(hwnd, WM_CLOSE if quit_ else WM_OPEN, 0, 0))

    def work_area(self) -> tuple[tuple[int, int, int, int], float]:
        rect = self.w.RECT()
        self.user32.SystemParametersInfoW(0x0030, 0, self.ctypes.byref(rect), 0)     # SPI_GETWORKAREA
        try:
            scale = self.user32.GetDpiForSystem() / 96
        except AttributeError:                       # Windows 10 1607 之前没有
            scale = 1.0
        return (rect.left, rect.top, rect.right, rect.bottom), scale

    def windows_of(self, pids: set[int]) -> list[int]:
        """这些进程的可见顶层窗口。"""
        found: list[int] = []

        def visit(hwnd, _):
            pid = self.w.DWORD()
            self.user32.GetWindowThreadProcessId(hwnd, self.ctypes.byref(pid))
            if pid.value in pids and self.user32.IsWindowVisible(hwnd) and self.user32.GetWindowTextLengthW(hwnd):
                found.append(hwnd)
            return True

        self.user32.EnumWindows(self.ENUMPROC(visit), 0)
        return found


class _Tray:
    def __init__(self, win: _Win32, url: str):
        self.win, self.url = win, url
        self.browsers: list[subprocess.Popen] = []
        self.icons: dict[str, int] = {}
        self.added = False
        self.updating = False
        self.hwnd = None
        self._proc = win.WNDPROC(self._on_message)   # 必须留引用，否则回调会被回收
        self.taskbar_created = win.user32.RegisterWindowMessageW("TaskbarCreated")

    def run(self, open_now: bool = False) -> None:
        u, w = self.win.user32, self.win.w
        cls = self.win.WNDCLASS()
        cls.lpfnWndProc, cls.lpszClassName = self._proc, WINDOW_CLASS
        cls.hInstance = self.win.kernel32.GetModuleHandleW(None)
        if not u.RegisterClassW(self.win.ctypes.byref(cls)):
            raise self.win.ctypes.WinError(self.win.ctypes.get_last_error())
        # 普通隐藏窗口，不用 message-only：后者收不到 Explorer 重启后的 TaskbarCreated 广播
        self.hwnd = u.CreateWindowExW(0, WINDOW_CLASS, APP_NAME, 0, 0, 0, 0, 0, None, None, cls.hInstance, None)
        if not self.hwnd:
            raise self.win.ctypes.WinError(self.win.ctypes.get_last_error())
        self.update_icon()
        u.SetTimer(self.hwnd, 1, POLL_MS, None)
        if open_now:
            self.open_panel()
        msg = w.MSG()
        while u.GetMessageW(self.win.ctypes.byref(msg), None, 0, 0) > 0:
            u.TranslateMessage(self.win.ctypes.byref(msg))
            u.DispatchMessageW(self.win.ctypes.byref(msg))

    def _on_message(self, hwnd, msg, wparam, lparam):
        try:
            if msg == WM_TRAY:
                if lparam == WM_LBUTTONUP:
                    self.open_panel()
                elif lparam in (WM_RBUTTONUP, WM_CONTEXTMENU):
                    self.show_menu()
                return 0
            if msg == WM_OPEN:
                self.open_panel()
                return 0
            if msg == WM_TIMER:
                self.update_icon()
                return 0
            if msg == self.taskbar_created:          # Explorer 重启后图标会丢，重新加
                self.added = False
                self.update_icon()
                return 0
            if msg == WM_DESTROY:
                self.close()
                self.win.user32.PostQuitMessage(0)
                return 0
        except Exception as e:                       # 一次读状态失败不该让托盘消失
            print(f"[tray] {type(e).__name__}: {e}", flush=True)
            return 0
        return self.win.user32.DefWindowProcW(hwnd, msg, wparam, lparam)

    def _icon(self, state: str) -> int:
        if state not in self.icons:
            bits = icon_bits(COLORS[state])
            self.icons[state] = self.win.user32.CreateIconFromResourceEx(
                bits, len(bits), True, 0x00030000, ICON_SIZE, ICON_SIZE, 0)
        return self.icons[state]

    def _notify_data(self):
        data = self.win.NOTIFYICONDATA()
        data.cbSize = self.win.ctypes.sizeof(data)
        data.hWnd, data.uID = self.hwnd, 1
        return data

    def update_icon(self) -> None:
        status, sources = web_ui.build_status_payload(), web_ui.build_sources_payload()
        data = self._notify_data()
        data.uFlags, data.uCallbackMessage = NIF_MESSAGE | NIF_ICON | NIF_TIP, WM_TRAY
        data.hIcon, data.szTip = self._icon(icon_state(status, sources)), tooltip(status, sources)
        ref = self.win.ctypes.byref(data)
        # 登录时任务栏可能还没就绪，加不上就等下一次定时器再试
        self.added = bool(self.win.shell32.Shell_NotifyIconW(NIM_MODIFY if self.added else NIM_ADD, ref))

    def show_menu(self) -> None:
        u = self.win.user32
        sources = web_ui.build_sources_payload()
        menu = self._make_menu(build_menu(web_ui.build_status_payload(), sources, autostart_enabled(),
                                          self.updating))
        point = self.win.w.POINT()
        u.GetCursorPos(self.win.ctypes.byref(point))
        u.SetForegroundWindow(self.hwnd)             # 不设的话点别处菜单不会收起
        cmd = u.TrackPopupMenu(menu, TPM_RIGHTBUTTON | TPM_NONOTIFY | TPM_RETURNCMD, point.x, point.y, 0,
                               self.hwnd, None)
        u.PostMessageW(self.hwnd, WM_NULL, 0, 0)
        u.DestroyMenu(menu)                          # 子菜单一起释放
        if cmd:
            self.handle(cmd, sources)

    def _make_menu(self, items: list) -> int:
        u = self.win.user32
        menu = u.CreatePopupMenu()
        for item in items:
            if item is None:
                u.AppendMenuW(menu, MF_SEPARATOR, 0, None)
                continue
            cmd, text, checked = item
            text = text.replace("&", "&&")
            if isinstance(cmd, list):
                u.AppendMenuW(menu, MF_POPUP, self._make_menu(cmd), text)
            else:
                u.AppendMenuW(menu, (MF_CHECKED if checked else 0) | (0 if cmd else MF_GRAYED), cmd, text)
        return menu

    def handle(self, cmd: int, sources: list[dict]) -> None:
        if cmd == CMD_OPEN:
            self.open_panel()
        elif cmd == CMD_REFRESH:
            request_refresh(sources)
        elif cmd in PAUSE_MINUTES:
            pause.start(PAUSE_MINUTES[cmd])
        elif cmd == CMD_RESUME:
            pause.resume()
        elif cmd == CMD_AUTOSTART:
            set_autostart(not autostart_enabled())
        elif cmd == CMD_UPDATE:
            if not self.updating:
                self.updating = True
                threading.Thread(target=self._update, daemon=True).start()      # 联网和重启核心要一会儿，别卡住菜单
        elif cmd == CMD_QUIT:
            self.win.user32.DestroyWindow(self.hwnd)
            return
        self.update_icon()

    def _update(self) -> None:
        """检查 → 用户确认 → 更新 → 换成新版托盘。"""
        if git_update is None and updater is None:
            self.win.message("当前版本不支持一键更新，请手动拉取更新。", warn=False)
            self.updating = False
            return
        try:
            by_git = git_update is not None and git_update.applies()
            res = git_update.check() if by_git else updater.check_for_updates()
            text, can_update = update_prompt(res)
            if not can_update or not by_git:
                self.win.message(text, warn=res.get("status") != "up_to_date")
                return
            if not self.win.message(text, ask=True):
                return
            res = git_update.apply()
            done = res.get("status") == "updated"
            self.win.message(update_result(res), warn=not done)
            if done:
                subprocess.Popen([*launch_command(), "--restart"], cwd=str(paths.REPO), stdin=subprocess.DEVNULL,
                                 stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
                self.win.user32.PostMessageW(self.hwnd, WM_CLOSE, 0, 0)
        except Exception as e:
            print(f"[tray] update {type(e).__name__}: {e}", flush=True)
            self.win.message(f"更新时出错：{e}", warn=True)
        finally:
            self.updating = False

    def open_panel(self) -> None:
        """已经开着就提到最前面，否则在托盘旁边开一个。"""
        u = self.win.user32
        self.browsers = [p for p in self.browsers if p.poll() is None]
        opened = self.win.windows_of({p.pid for p in self.browsers})
        if opened:
            if u.IsIconic(opened[0]):
                u.ShowWindow(opened[0], 9)           # SW_RESTORE
            u.SetForegroundWindow(opened[0])
            return
        size, position = panel_position(*self.win.work_area())
        proc = app_window.open_window(self.url, size, position)
        if proc is not None:
            self.browsers.append(proc)

    def close(self) -> None:
        """退出时撤掉图标，并关掉控制台窗口：本地服务也要停了，留着只会报连接失败。"""
        self.win.shell32.Shell_NotifyIconW(NIM_DELETE, self.win.ctypes.byref(self._notify_data()))
        for hwnd in self.win.windows_of({p.pid for p in self.browsers if p.poll() is None}):
            self.win.user32.PostMessageW(hwnd, WM_CLOSE, 0, 0)
        for icon in self.icons.values():
            self.win.user32.DestroyIcon(icon)


def unsupported() -> int:
    """不是 Windows 时说明该用什么，返回非 0。"""
    if sys.platform == "darwin":
        print("macOS 请用原生菜单栏：memlog install-launchd；也可以用 memlog ui --window 打开独立窗口")
        return 1
    if sys.platform != "win32":
        print("memlog tray 目前仅支持 Windows；可以用 memlog ui --window 打开独立窗口")
        return 1
    return 0


def run(open_now: bool = False, restart: bool = False) -> int:
    if sys.stdout is None:                           # pythonw.exe 没有控制台，输出改写到日志
        paths.ensure_dirs()
        sys.stdout = sys.stderr = open(paths.log_dir() / "tray.log", "a", encoding="utf-8", errors="replace",
                                       buffering=1)
    win = _Win32()
    if not win.acquire_single_instance(wait=20.0 if restart else 0.0):
        win.signal_existing()
        print("托盘已经在运行，已请它打开控制台")
        return 0
    try:
        win.user32.SetProcessDpiAwarenessContext(win.ctypes.c_void_p(-4))    # 高分屏下菜单不发虚
    except AttributeError:
        pass
    server = web_ui.create_server()
    threading.Thread(target=server.serve_forever, kwargs={"poll_interval": 0.25}, daemon=True).start()
    host, port = server.server_address[:2]
    print(f"[tray] {datetime.now().astimezone().isoformat(timespec='seconds')} http://{host}:{port}", flush=True)
    try:
        _Tray(win, f"http://{host}:{port}").run(open_now=open_now)
    finally:
        server.shutdown()
        server.server_close()
    return 0
