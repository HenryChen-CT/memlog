"""
qq_key_extractor.py — lldb 自动化模块，一键提取 QQ NT 数据库密钥（工具版）

由 ``capture_driver.py`` 自动加载，不需要手工敲 lldb 命令。原理：

1. QQ 登录时调用 ``nt_sqlite3_key_v2(db, key, len)``；断点命中后读 x2/x3 寄存器
   拿到的就是 16 字节数据库 key；
2. 函数在 ``wrapper.node`` 里没有导出符号，靠它自己的诊断字符串反推函数地址：

   - ``nt_sqlite3_key_v2: db=`` / ``nt_sqlite3_key_v2: no key`` 两条字符串的地址
     会先加载到寄存器，再被 ``add`` 到同一函数的栈帧里；
   - 按 12 位立即数过滤 ``add`` 指令，配对距离小于 4 KB 的那两条就在函数开头附近；
   - 从附近往回找 ``sub sp, sp, #imm`` 就是函数入口（和 find_key_func.py 同一套逻辑）。

3. 热更新后 QQ 实际加载的是数据目录 ``versions/<版本>/`` 下的 wrapper.node，各版本地址
   不同；这里按**实际加载的模块路径**计算，不写死地址。
4. 分析结果按 (路径, 大小, mtime) 缓存在 ``QQKEY_CACHE`` 指向的 JSON 里，重试不用再扫 61 MB
   的 __text。

兼容性：Xcode 自带 lldb 的 Python 是 3.9，所以文件开头保留 ``from __future__ import
annotations``。
"""

from __future__ import annotations

import json
import lldb
import os
import re
import struct

_va_cache = {}          # wrapper.node 路径 → (VA, 错误)
WRAPPER_HINT = os.environ.get("QQKEY_WRAPPER", "").strip()   # 可选：预分析的副本路径

# login.db 的固定 key，所有账号、所有设备都相同，不是聊天记录的 key。
# QQ 启动时（登录前）打开 login.db 也会经过 nt_sqlite3_key_v2，命中时跳过。
LOGIN_DB_KEY = "BD156D6710D54D8782F4"


# ── 二进制分析 ─────────────────────────────────────────────────────────────────

_ADD_RE = re.compile(rb"[\x00-\xff][\x00-\xff][\x00-\x3f]\x91")   # movz w?, #0x91 → add x?, x?, #imm12


def _list_adds(text: bytes):
    """返回 __text 里所有 ``add x?, x?, #imm12`` 的 (偏移, imm12)。

    逐 4 字节用 Python 循环扫 61 MB 要几十秒；先正则找「疑似 add x?, ?, #0x91 之外的
    add 指令」，再按位过滤，实测 5 秒左右。
    """
    out = []
    for m in _ADD_RE.finditer(text):
        i = m.start()
        imm = (struct.unpack_from("<I", text, i)[0] >> 10) & 0xFFF
        out.append((i, imm))
    return out


def _find_func_va(path: str) -> tuple[int | None, str | None]:
    with open(path, "rb") as f:
        data = f.read()

    # 安装目录的是 fat binary（x86_64 + arm64），热更新目录的是单架构 arm64 Mach-O
    if struct.unpack(">I", data[:4])[0] == 0xCAFEBABE:
        narch = struct.unpack(">I", data[4:8])[0]
        arm64_off = None
        for i in range(narch):
            base = 8 + i * 20
            cputype = struct.unpack(">i", data[base:base + 4])[0]
            offset = struct.unpack(">I", data[base + 8:base + 12])[0]
            if cputype == 0x0100000C:
                arm64_off = offset
                break
        if arm64_off is None:
            return None, "no arm64 slice"
    elif struct.unpack("<II", data[:8]) == (0xFEEDFACF, 0x0100000C):
        arm64_off = 0
    else:
        return None, "not an arm64 Mach-O"

    sl = data[arm64_off:]
    ncmds = struct.unpack("<I", sl[16:20])[0]
    off = 32
    text_vmaddr = text_fileoff = text_size = 0

    for _ in range(ncmds):
        cmd, csz = struct.unpack("<II", sl[off:off + 8])
        if cmd == 0x19:                     # LC_SEGMENT_64
            nsects = struct.unpack("<I", sl[off + 64:off + 68])[0]
            s = off + 72
            for _ in range(nsects):
                sname = sl[s:s + 16].rstrip(b"\x00").decode("ascii", errors="replace")
                sgname = sl[s + 16:s + 32].rstrip(b"\x00").decode("ascii", errors="replace")
                saddr, ssz = struct.unpack("<QQ", sl[s + 32:s + 48])
                sfoff = struct.unpack("<I", sl[s + 48:s + 52])[0]
                if sname == "__text" and sgname == "__TEXT":
                    text_vmaddr, text_fileoff, text_size = saddr, sfoff, ssz
                s += 80
        off += csz

    text = sl[text_fileoff:text_fileoff + text_size]

    # 只在 arm64 slice 里找，x86_64 slice 里也有同样的字符串
    n1 = b"nt_sqlite3_key_v2: db="
    n2 = b"nt_sqlite3_key_v2: no key"
    i1 = data.find(n1, arm64_off)
    i2 = data.find(n2, arm64_off)
    if i1 < 0 or i2 < 0:
        return None, "diagnostic strings not found — incompatible wrapper.node?"

    va1 = i1 - arm64_off
    va2 = i2 - arm64_off
    adds = _list_adds(text)
    hits1 = [i for i, imm in adds if imm == (va1 & 0xFFF)]
    hits2 = [i for i, imm in adds if imm == (va2 & 0xFFF)]

    for h1 in hits1:
        for h2 in hits2:
            if abs(h1 - h2) < 4096:
                start = min(h1, h2)
                for back in range(0, min(start, 2048), 4):
                    pos = start - back
                    if (struct.unpack_from("<I", text, pos)[0] & 0xFF8003FF) == 0xD10003FF:
                        return text_vmaddr + pos, None

    return None, "function entry not found"


def _cache_path() -> str:
    return os.environ.get("QQKEY_CACHE", "").strip()


def _load_disk_cache() -> dict:
    p = _cache_path()
    if not p:
        return {}
    try:
        with open(p, encoding="utf-8") as f:
            data = json.load(f)
        return data if isinstance(data, dict) else {}
    except (OSError, ValueError):
        return {}


def _save_disk_cache(cache: dict) -> None:
    p = _cache_path()
    if not p:
        return
    try:
        tmp = p + ".tmp"
        with open(tmp, "w", encoding="utf-8") as f:
            json.dump(cache, f)
        os.replace(tmp, p)
    except OSError:
        pass


def _va_for(path: str) -> tuple[int | None, str | None]:
    """按 (路径, 大小, mtime) 缓存分析结果；同一个 wrapper.node 只分析一次。"""
    if path in _va_cache:
        return _va_cache[path]
    try:
        st = os.stat(path)
        sig = [st.st_size, st.st_mtime_ns]
    except OSError as e:
        return None, str(e)

    disk = _load_disk_cache()
    saved = disk.get(path)
    if isinstance(saved, dict) and saved.get("sig") == sig:
        va = saved.get("va")
        err = saved.get("err")
        _va_cache[path] = (va, err)
        return _va_cache[path]

    print("[qq-key] 首次分析 %s（约 5 秒，之后会缓存）..." % path, flush=True)
    va, err = _find_func_va(path)
    _va_cache[path] = (va, err)
    disk[path] = {"sig": sig, "va": va, "err": err}
    _save_disk_cache(disk)
    return va, err


# ── lldb 断点回调 ──────────────────────────────────────────────────────────────

def _key_callback(frame, bp_loc, extra_args, internal_dict):
    """断点命中：读 x2/x3，把 key 写进私有文件（不打印明文），然后让 QQ 继续。"""
    process = frame.GetThread().GetProcess()

    x2 = frame.FindRegister("x2")
    x3 = frame.FindRegister("x3")
    if not x2.IsValid() or not x3.IsValid():
        print("[qq-key] ERROR: cannot read x2/x3 registers", flush=True)
        return False

    ptr = x2.GetValueAsUnsigned()
    length = x3.GetValueAsUnsigned()

    err = lldb.SBError()
    raw = process.ReadMemory(ptr, length, err)
    if not err.Success():
        print("[qq-key] ERROR reading memory: %s" % err, flush=True)
        return False

    try:
        key = raw.decode("ascii")
    except Exception:
        key = raw.hex()

    if key == LOGIN_DB_KEY:
        print("[qq-key] 命中 login.db 固定 key，跳过，继续等待...", flush=True)
        return False

    path = os.environ.get("QQKEY_KEYFILE", "/tmp/qq_key_result.txt")
    fd = os.open(path, os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o600)
    with os.fdopen(fd, "w") as f:
        f.write(key)
    os.chmod(path, 0o600)
    print("[qq-key] KEY_CAPTURED len=%d file=%s" % (length, path), flush=True)
    return False


# ── qq-setbp 命令 ──────────────────────────────────────────────────────────────

def set_breakpoint(debugger, command, result, internal_dict):
    """qq-setbp：在当前已加载的 wrapper.node 上自动计算断点地址并设置。"""
    target = debugger.GetSelectedTarget()
    for i in range(target.GetNumModules()):
        mod = target.GetModuleAtIndex(i)
        if mod.GetFileSpec().GetFilename() != "wrapper.node":
            continue

        load_addr = mod.GetObjectFileHeaderAddress().GetLoadAddress(target)
        if load_addr == lldb.LLDB_INVALID_ADDRESS:
            continue

        path = mod.GetFileSpec().fullpath
        va, err = _va_for(path)
        if va is None:
            result.SetError(f"[qq-key] 未能在 {path} 中定位函数: {err}")
            return

        bp_addr = load_addr + va
        print(f"[qq-key] wrapper.node 路径     : {path}")
        print(f"[qq-key] nt_sqlite3_key_v2 VA  : 0x{va:x}")
        print(f"[qq-key] wrapper.node 加载地址 : 0x{load_addr:x}")
        print(f"[qq-key] nt_sqlite3_key_v2     : 0x{bp_addr:x}")

        bp = target.BreakpointCreateByAddress(bp_addr)
        if not bp.IsValid():
            result.SetError(f"[qq-key] 创建断点失败（地址 0x{bp_addr:x}）")
            return

        bp.SetScriptCallbackFunction("qq_key_extractor._key_callback")
        print(f"[qq-key] 断点已设置 (id={bp.GetID()})")
        print("[qq-key] 输入 c 继续，然后在 QQ 点击登录，密钥将自动打印")
        return

    result.SetError(
        "[qq-key] 未找到 wrapper.node 模块 — QQ 是否已加载？\n"
        "         请先 'process continue'，等登录界面出现后 Ctrl-C，再执行 qq-setbp"
    )


# ── 模块入口 ───────────────────────────────────────────────────────────────────

def __lldb_init_module(debugger, internal_dict):
    print("[qq-key] 加载提取模块 ...", flush=True)

    if WRAPPER_HINT and os.path.exists(WRAPPER_HINT):
        va, err = _va_for(WRAPPER_HINT)
        if va is None:
            print(f"[qq-key] 预分析 {WRAPPER_HINT} 失败：{err}（qq-setbp 时会按实际模块重试）")
        else:
            print(f"[qq-key] 预分析完成：nt_sqlite3_key_v2 VA 0x{va:x}（实际以加载的模块为准）")

    debugger.HandleCommand("command script add -f qq_key_extractor.set_breakpoint qq-setbp")
    print("[qq-key] QQKEY_READY", flush=True)
