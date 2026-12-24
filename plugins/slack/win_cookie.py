"""Windows 上自动读取 Slack 桌面端的登录 cookie（macOS 走 Keychain，见 slack_api.d_cookie）。

Slack 是 Electron（Chromium），cookie 和 Chrome 一样存在 ``%APPDATA%\\Slack\\Network\\Cookies``（SQLite），
``d`` cookie 的值用 AES-256-GCM 加密；主密钥在 ``%APPDATA%\\Slack\\Local State`` 的
``os_crypt.encrypted_key`` 里，去掉 ``DPAPI`` 前缀后由 Windows DPAPI（当前用户）保护。整个过程不需要用户
输入密码，也不联网。

只用 Windows 自带的 crypt32（DPAPI）和 bcrypt（CNG，AES-GCM），不引入第三方加密库。

Slack 正在运行时会独占锁住 Cookies 文件，连只读都打不开：这时抛 ``CookieLocked``，由上层回退到
DPAPI 加密的本地缓存或提示用户。
"""
from __future__ import annotations

import base64
import ctypes
import json
import sqlite3
import sys
import urllib.parse
from ctypes import wintypes
from pathlib import Path

KEY_PREFIX = b"DPAPI"
NONCE_LEN = 12
TAG_LEN = 16
HOST_HASH_VERSION = 24     # Cookies 库从这个版本起，明文前面多了 sha256(host_key)，和 macOS 一样要去掉
HOST_HASH_LEN = 32


class CookieError(Exception):
    pass


class CookieMissing(CookieError):
    """没装 Slack 桌面端、没登录，或文件 / 字段缺失。"""


class CookieLocked(CookieError):
    """Slack 正在运行，Cookies 文件被独占锁，暂时读不了。"""


# ---------- 纯逻辑（任何平台都能测，注入解密函数即可） ----------

def strip_key_prefix(encrypted_key_b64: str) -> bytes:
    """Local State 里的 os_crypt.encrypted_key（base64）→ 去掉 DPAPI 前缀的待解密密钥。"""
    blob = base64.b64decode(encrypted_key_b64)
    if blob[:5] != KEY_PREFIX:
        raise CookieError("Local State 的 encrypted_key 不是 DPAPI 格式")
    return blob[5:]


def decode_cookie(encrypted: bytes, key: bytes, version: int, aesgcm_decrypt, dpapi_decrypt) -> str:
    """一条 cookie 的 encrypted_value → 明文。``aesgcm_decrypt(key, nonce, ct_with_tag)`` 与
    ``dpapi_decrypt(blob)`` 由调用方注入，方便在非 Windows 上用虚构数据测试。"""
    scheme = encrypted[:3]
    if scheme == b"v20":          # 应用绑定加密：密钥不是 Local State 里的这一把，解不开
        raise CookieError("这个版本的 Slack 用了应用绑定加密（v20），不支持自动读取，请手工配置 cookie 和 tokens")
    if scheme == b"v10":
        nonce = encrypted[3:3 + NONCE_LEN]
        plain = aesgcm_decrypt(key, nonce, encrypted[3 + NONCE_LEN:])
    else:
        plain = dpapi_decrypt(encrypted)      # 很老的 Slack：整段就是 DPAPI
    if version >= HOST_HASH_VERSION:
        plain = plain[HOST_HASH_LEN:]
    try:
        return urllib.parse.unquote(plain.decode("utf-8"))      # 发请求时会再编码，这里必须先还原
    except UnicodeDecodeError as e:
        raise CookieError("解密出来的 cookie 不是文本，Slack 的存储格式可能变了") from e


# ---------- Windows 原生加密 ----------

def dpapi_unprotect(blob: bytes) -> bytes:
    class DATA_BLOB(ctypes.Structure):
        _fields_ = [("cbData", wintypes.DWORD), ("pbData", ctypes.POINTER(ctypes.c_char))]

    src = DATA_BLOB(len(blob), ctypes.cast(ctypes.create_string_buffer(blob, len(blob)),
                                           ctypes.POINTER(ctypes.c_char)))
    out = DATA_BLOB()
    if not ctypes.windll.crypt32.CryptUnprotectData(ctypes.byref(src), None, None, None, None, 0,
                                                    ctypes.byref(out)):
        raise CookieError(f"DPAPI 解密失败：{ctypes.WinError()}")
    try:
        return ctypes.string_at(out.pbData, out.cbData)
    finally:
        ctypes.windll.kernel32.LocalFree(out.pbData)


def dpapi_protect(blob: bytes) -> bytes:
    """DPAPI 加密（当前用户）。用于把读到的 cookie 缓存到本地，Slack 之后锁文件时仍可用。"""
    class DATA_BLOB(ctypes.Structure):
        _fields_ = [("cbData", wintypes.DWORD), ("pbData", ctypes.POINTER(ctypes.c_char))]

    src = DATA_BLOB(len(blob), ctypes.cast(ctypes.create_string_buffer(blob, len(blob)),
                                           ctypes.POINTER(ctypes.c_char)))
    out = DATA_BLOB()
    if not ctypes.windll.crypt32.CryptProtectData(ctypes.byref(src), None, None, None, None, 0,
                                                  ctypes.byref(out)):
        raise CookieError(f"DPAPI 加密失败：{ctypes.WinError()}")
    try:
        return ctypes.string_at(out.pbData, out.cbData)
    finally:
        ctypes.windll.kernel32.LocalFree(out.pbData)


class _AuthInfo(ctypes.Structure):
    _fields_ = [
        ("cbSize", wintypes.ULONG), ("dwInfoVersion", wintypes.ULONG),
        ("pbNonce", ctypes.POINTER(ctypes.c_char)), ("cbNonce", wintypes.ULONG),
        ("pbAuthData", ctypes.POINTER(ctypes.c_char)), ("cbAuthData", wintypes.ULONG),
        ("pbTag", ctypes.POINTER(ctypes.c_char)), ("cbTag", wintypes.ULONG),
        ("pbMacContext", ctypes.POINTER(ctypes.c_char)), ("cbMacContext", wintypes.ULONG),
        ("cbAAD", wintypes.ULONG), ("cbData", ctypes.c_ulonglong), ("dwFlags", wintypes.ULONG),
    ]


def _buf(data: bytes):
    return ctypes.cast(ctypes.create_string_buffer(data, len(data)), ctypes.POINTER(ctypes.c_char))


def aesgcm_decrypt(key: bytes, nonce: bytes, ct_with_tag: bytes) -> bytes:
    """AES-256-GCM 解密（Windows CNG）。tag 是密文最后 16 字节（Chromium 的格式）。"""
    if len(ct_with_tag) < TAG_LEN:
        raise CookieError("密文太短")
    bcrypt = ctypes.windll.bcrypt
    ct, tag = ct_with_tag[:-TAG_LEN], ct_with_tag[-TAG_LEN:]
    h_alg = ctypes.c_void_p()
    if bcrypt.BCryptOpenAlgorithmProvider(ctypes.byref(h_alg),
                                          ctypes.create_unicode_buffer("AES"), None, 0):
        raise CookieError("BCryptOpenAlgorithmProvider 失败")
    h_key = ctypes.c_void_p()
    try:
        mode = ctypes.create_unicode_buffer("ChainingModeGCM")
        if bcrypt.BCryptSetProperty(h_alg, ctypes.create_unicode_buffer("ChainingMode"),
                                    ctypes.cast(mode, ctypes.POINTER(ctypes.c_char)),
                                    len(mode) * ctypes.sizeof(ctypes.c_wchar), 0):
            raise CookieError("设置 GCM 模式失败")
        key_buf = ctypes.create_string_buffer(key, len(key))
        if bcrypt.BCryptGenerateSymmetricKey(h_alg, ctypes.byref(h_key), None, 0,
                                             ctypes.cast(key_buf, ctypes.POINTER(ctypes.c_char)),
                                             len(key), 0):
            raise CookieError("导入密钥失败")
        info = _AuthInfo()
        info.cbSize = ctypes.sizeof(_AuthInfo)
        info.dwInfoVersion = 1
        info.pbNonce, info.cbNonce = _buf(nonce), len(nonce)
        info.pbTag, info.cbTag = _buf(tag), len(tag)
        out = ctypes.create_string_buffer(len(ct))
        done = wintypes.ULONG(0)
        status = bcrypt.BCryptDecrypt(h_key, _buf(ct), len(ct), ctypes.byref(info),
                                      None, 0, ctypes.cast(out, ctypes.POINTER(ctypes.c_char)),
                                      len(ct), ctypes.byref(done), 0)
        if status:
            raise CookieError(f"GCM 解密失败（认证不通过或密钥不对），status=0x{status & 0xffffffff:08x}")
        return out.raw[:done.value]
    finally:
        if h_key:
            bcrypt.BCryptDestroyKey(h_key)
        bcrypt.BCryptCloseAlgorithmProvider(h_alg, 0)


# ---------- 读文件 ----------

def master_key(slack_dir: Path) -> bytes:
    local_state = Path(slack_dir) / "Local State"
    try:
        data = json.loads(local_state.read_text(encoding="utf-8"))
    except FileNotFoundError as e:
        raise CookieMissing("没找到 Slack 的 Local State（Slack 桌面端装过并登录过吗？）") from e
    except (OSError, ValueError) as e:
        raise CookieError(f"读 Local State 失败：{e}") from e
    enc_key = (data.get("os_crypt") or {}).get("encrypted_key")
    if not enc_key:
        raise CookieMissing("Local State 里没有 os_crypt.encrypted_key")
    return dpapi_unprotect(strip_key_prefix(enc_key))


def cookies_db(slack_dir: Path) -> Path:
    return Path(slack_dir) / "Network" / "Cookies"


def read_cookie(slack_dir: Path) -> str:
    """自动读 + 解密 Slack 的 ``d`` cookie。Slack 运行时文件被锁 → CookieLocked。"""
    if sys.platform != "win32":
        raise CookieError("win_cookie 仅用于 Windows")
    db = cookies_db(slack_dir)
    if not db.is_file():
        raise CookieMissing(f"没找到 Slack 的 Cookies（{db}）")
    uri = "file:" + urllib.parse.quote(str(db)) + "?mode=ro&immutable=1"
    try:
        con = sqlite3.connect(uri, uri=True, timeout=1)
    except sqlite3.OperationalError as e:
        raise CookieLocked(f"Slack 正在运行，Cookies 文件被锁：{e}") from e
    try:
        row = con.execute(
            "select encrypted_value from cookies where name='d' and host_key='.slack.com'").fetchone()
        version = int((con.execute("select value from meta where key='version'").fetchone() or [0])[0])
    except sqlite3.OperationalError as e:
        raise CookieLocked(f"Cookies 文件读不了（多半被 Slack 锁住）：{e}") from e
    finally:
        con.close()
    if not row or not row[0]:
        raise CookieMissing("Cookies 里没有 .slack.com 的 d cookie（Slack 没登录？）")
    return decode_cookie(bytes(row[0]), master_key(slack_dir), version, aesgcm_decrypt, dpapi_unprotect)
