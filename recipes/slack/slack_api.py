"""Slack 认证：桌面端 d cookie → 各 workspace 的会话 token。cookie 只在内存中使用；
token 由 plugin.py 缓存到 state/slack/tokens.json（0600，见那里的说明）。"""
import hashlib
import http.client
import json
import os
import re
import sqlite3
import subprocess
import sys
from pathlib import Path
import time
import urllib.error
import urllib.parse
import urllib.request

def _default_slack_dir() -> str:
    if sys.platform == "win32":
        appdata = os.environ.get("APPDATA")
        if appdata:
            return os.path.join(appdata, "Slack")
        return os.path.join(os.path.expanduser("~"), "AppData", "Roaming", "Slack")
    return os.path.expanduser("~/Library/Application Support/Slack")


SLACK_DIR = _default_slack_dir()
REPO = os.environ.get("MEMLOG_REPO") or os.path.abspath(os.path.join(os.path.dirname(__file__), "..", ".."))
KEYCHAIN = os.path.join(REPO, "bin", "memlog-keychain")


def _slack_config() -> dict:
    try:
        from memlog import config
        return config.load().get("slack", {}) or {}
    except Exception:
        return {}


class AuthError(Exception):
    pass


# Windows 上从 Slack 桌面端自动读取 d cookie（Chromium 的 DPAPI + AES-256-GCM），见 win_cookie.py。
# Slack 正在运行时 Cookies 文件被独占锁、连只读都打不开；所以读到一次就用 DPAPI（当前用户）加密缓存到
# state/slack/cookie.bin，之后 Slack 开着也能用。缓存的安全级别和 Slack 自己的 Cookies 文件相同
# （都靠 DPAPI、只有当前用户能解），MEMLOG_STATE_DIR 没设（测试）时不缓存。
def _win_cookie_cache() -> str | None:
    state = os.environ.get("MEMLOG_STATE_DIR")
    return os.path.join(state, "slack", "cookie.bin") if state else None


def _win_read_cookie_cache(path, wc) -> str | None:
    if not path:
        return None
    try:
        blob = Path(path).read_bytes()
    except OSError:
        return None
    try:
        return wc.dpapi_unprotect(blob).decode("utf-8")
    except Exception:
        return None


def _win_write_cookie_cache(path, cookie: str, wc) -> None:
    if not path:
        return
    try:
        from memlog.fsutil import replace_file
        os.makedirs(os.path.dirname(path), exist_ok=True)
        tmp = path + ".tmp"
        Path(tmp).write_bytes(wc.dpapi_protect(cookie.encode("utf-8")))
        replace_file(tmp, path)
    except Exception:
        pass           # 缓存失败不影响本轮，下一轮还能再读


def _win_d_cookie() -> str:
    import importlib.util
    import sys as _sys                       # 模块级 sys 在测试里会被替换；这里要真的 sys
    wc = _sys.modules.get("win_cookie")
    if wc is None:                           # 和 slack_api 同目录，按文件路径加载，不依赖 sys.path
        path = os.path.join(os.path.dirname(os.path.abspath(__file__)), "win_cookie.py")
        spec = importlib.util.spec_from_file_location("win_cookie", path)
        wc = importlib.util.module_from_spec(spec)
        _sys.modules["win_cookie"] = wc
        spec.loader.exec_module(wc)

    cache = _win_cookie_cache()
    try:
        cookie = wc.read_cookie(Path(SLACK_DIR))
    except wc.CookieLocked:
        cached = _win_read_cookie_cache(cache, wc)
        if cached:
            return cached
        raise AuthError(
            "Slack 正在运行，登录 cookie 文件被独占锁，读不了；请退出 Slack 桌面端后再采一次"
            "（采到会本地缓存，之后可照常开着 Slack），或设置环境变量 MEMLOG_SLACK_COOKIE "
            "或在 config.toml 的 [slack] 下配置 cookie（以及 tokens / MEMLOG_SLACK_TOKENS）"
        )
    except wc.CookieMissing as e:
        cached = _win_read_cookie_cache(cache, wc)
        if cached:
            return cached
        raise AuthError(
            f"读不到 Slack 登录信息：{e}；请设置环境变量 MEMLOG_SLACK_COOKIE "
            "或在 config.toml 的 [slack] 下配置 cookie（以及 tokens / MEMLOG_SLACK_TOKENS）"
        )
    except wc.CookieError as e:
        raise AuthError(
            f"读取 Slack cookie 失败：{e}；请设置环境变量 MEMLOG_SLACK_COOKIE "
            "或在 config.toml 的 [slack] 下配置 cookie（以及 tokens / MEMLOG_SLACK_TOKENS）"
        )
    if cache:
        _win_write_cookie_cache(cache, cookie, wc)
    return cookie


def d_cookie() -> str:
    env_cookie = os.environ.get("MEMLOG_SLACK_COOKIE", "").strip()
    if env_cookie:
        return env_cookie
    cfg_cookie = str(_slack_config().get("cookie") or "").strip()
    if cfg_cookie:
        return cfg_cookie
    if sys.platform == "win32":
        return _win_d_cookie()
    if sys.platform != "darwin":
        raise AuthError(
            "当前平台不支持自动读取 Slack cookie；请设置环境变量 MEMLOG_SLACK_COOKIE "
            "或在 config.toml 的 [slack] 下配置 cookie（以及 tokens / MEMLOG_SLACK_TOKENS）"
        )
    try:
        pw = subprocess.run([KEYCHAIN, "Slack Safe Storage"], capture_output=True, text=True, check=True).stdout.strip()
    except (subprocess.CalledProcessError, FileNotFoundError) as e:
        raise AuthError(f"keychain: {getattr(e, 'stderr', '') or e}".strip())
    key = hashlib.pbkdf2_hmac("sha1", pw.encode(), b"saltysalt", 1003, 16)
    uri = "file:" + urllib.parse.quote(os.path.join(SLACK_DIR, "Cookies")) + "?immutable=1"
    con = sqlite3.connect(uri, uri=True)
    row = con.execute("select encrypted_value from cookies where name='d' and host_key='.slack.com'").fetchone()
    if not row:
        raise AuthError("no d cookie (signed out of Slack desktop?)")
    version = int(con.execute("select value from meta where key='version'").fetchone()[0])
    enc = row[0]
    if enc[:3] != b"v10":
        raise AuthError("unexpected cookie encryption scheme")
    plain = subprocess.run(["openssl", "enc", "-d", "-aes-128-cbc", "-K", key.hex(), "-iv", "20" * 16],
                           input=enc[3:], capture_output=True, check=True).stdout
    if version >= 24:   # Chromium 在明文前加了 sha256(host_key)
        plain = plain[32:]
    return urllib.parse.unquote(plain.decode())


class RateLimited(Exception):
    """同一个请求连续被限流，重试次数用完。"""


RATE_LIMIT_RETRIES = 5
DEFAULT_RETRY_AFTER = 20      # 没给 Retry-After 时等多久
TRUNCATED_RETRIES = 2         # 响应传到一半断开（IncompleteRead）时重试几次
TRUNCATED_WAIT = 2
MAX_RETRY_AFTER = 120


def retry_after(headers) -> int:
    try:
        value = int((headers or {}).get("Retry-After") or DEFAULT_RETRY_AFTER)
    except (TypeError, ValueError):
        value = DEFAULT_RETRY_AFTER
    return max(1, min(value, MAX_RETRY_AFTER))


def call(method: str, token: str, cookie: str, _urlopen=None, _sleep=time.sleep, **params) -> dict:
    """调一次 Slack Web API。被限流时按 Retry-After 等待后重试：Slack 限流通常回 HTTP 429，
    urlopen 会把它当异常抛出（原来只认正文里的 ratelimited，429 被当成断网、整轮作废）。
    响应传到一半断开（IncompleteRead，10-29～10-30 有 7 轮因此整轮崩溃）：等一下重试，还不行就按断网抛
    ConnectionError，由插件报一条错误、不推进游标。"""
    urlopen = _urlopen or urllib.request.urlopen
    truncated = 0
    for _ in range(RATE_LIMIT_RETRIES + 1):
        req = urllib.request.Request(
            f"https://slack.com/api/{method}",
            data=urllib.parse.urlencode({"token": token, **params}).encode(),
            headers={"Cookie": f"d={urllib.parse.quote(cookie)}"})
        try:
            with urlopen(req, timeout=30) as resp:
                r = json.load(resp)
        except http.client.IncompleteRead as e:
            truncated += 1
            if truncated > TRUNCATED_RETRIES:
                raise ConnectionError(f"{method} 响应连续 {truncated} 次传到一半断开") from e
            print(f"[slack] {method} 响应传到一半断开，{TRUNCATED_WAIT}s 后重试", file=sys.stderr, flush=True)
            _sleep(TRUNCATED_WAIT)
            continue
        except urllib.error.HTTPError as e:
            if e.code != 429:
                raise
            wait = retry_after(e.headers)
        else:
            if r.get("error") != "ratelimited":
                return r
            wait = DEFAULT_RETRY_AFTER
        print(f"[slack] 限流 {method}，等 {wait}s", file=sys.stderr, flush=True)
        _sleep(wait)
    raise RateLimited(f"{method} 连续 {RATE_LIMIT_RETRIES + 1} 次被限流")


def is_slack_host(host: str | None) -> bool:
    """只允许 slack.com 及其子域接收 Authorization / Cookie。"""
    h = (host or "").strip().lower().rstrip(".")
    return h == "slack.com" or h.endswith(".slack.com")


class _SlackRedirectHandler(urllib.request.HTTPRedirectHandler):
    """重定向到非 *.slack.com 域名（如 S3 / CDN 预签名 URL）时剥离 Authorization 与 Cookie。"""

    def redirect_request(self, req, fp, code, msg, headers, newurl):
        new_req = super().redirect_request(req, fp, code, msg, headers, newurl)
        if new_req is None:
            return None
        target_host = urllib.parse.urlparse(new_req.full_url).hostname
        if not is_slack_host(target_host):
            for key in ("Authorization", "Cookie"):
                new_req.headers.pop(key, None)
                new_req.unredirected_hdrs.pop(key, None)
        return new_req


class DownloadError(Exception):
    """下载 Slack 附件图片失败（非图片、超限、HTTP 错误等）。"""


DEFAULT_DOWNLOAD_MAX_BYTES = 15 << 20
DEFAULT_DOWNLOAD_TIMEOUT = 15.0
_DOWNLOAD_CHUNK = 64 * 1024


def download_file(url: str, token: str, cookie: str, *, max_bytes: int = DEFAULT_DOWNLOAD_MAX_BYTES,
                  timeout: float = DEFAULT_DOWNLOAD_TIMEOUT, _opener=None) -> tuple[bytes, str]:
    """安全下载 Slack 私有图片文件，返回 ``(bytes, content_type)``。

    - 仅向 ``slack.com`` / ``*.slack.com`` 发送 ``Authorization: Bearer`` 与 ``Cookie: d=...``；
      发生跨域名重定向（如 S3 / CDN）时自动剥离敏感 header。
    - 强制校验最终响应 ``Content-Type`` 以 ``image/`` 开头（拦截 302 登录页返回的 ``200 text/html``）。
    - 流式读取并严格限制最大字节数，防止超大文件撑爆内存或磁盘。
    """
    if not url or not url.startswith(("https://", "http://")):
        raise DownloadError("invalid url")
    headers = {"User-Agent": "Mozilla/5.0"}
    if is_slack_host(urllib.parse.urlparse(url).hostname):
        headers["Authorization"] = f"Bearer {token}"
        headers["Cookie"] = f"d={urllib.parse.quote(cookie)}"
    req = urllib.request.Request(url, headers=headers)
    opener = _opener or urllib.request.build_opener(_SlackRedirectHandler())
    with opener.open(req, timeout=timeout) as resp:
        raw_ct = (resp.headers.get("Content-Type") or "").split(";", 1)[0].strip().lower()
        if not raw_ct.startswith("image/"):
            raise DownloadError(f"unexpected content-type: {raw_ct or 'missing'}")
        cl = resp.headers.get("Content-Length")
        if cl:
            try:
                if int(cl) > max_bytes:
                    raise DownloadError(f"content-length {cl} exceeds limit {max_bytes}")
            except ValueError:
                pass
        buf = bytearray()
        while True:
            chunk = resp.read(_DOWNLOAD_CHUNK)
            if not chunk:
                break
            if len(buf) + len(chunk) > max_bytes:
                raise DownloadError(f"response exceeds limit {max_bytes}")
            buf.extend(chunk)
    if not buf:
        raise DownloadError("empty image body")
    return bytes(buf), raw_ct


def page_token(base_url: str, cookie: str) -> str | None:
    req = urllib.request.Request(base_url.rstrip("/") + "/ssb/redirect",
                                 headers={"Cookie": f"d={urllib.parse.quote(cookie)}", "User-Agent": "Mozilla/5.0"})
    try:
        with urllib.request.urlopen(req, timeout=30) as resp:
            try:
                body = resp.read()
            except http.client.IncompleteRead as e:
                # Slack 有时把这页传到一半就断开；token 在已读到的部分里就够用，找不到再算失败
                body = e.partial
            html = body.decode("utf-8", "replace")
    except urllib.error.HTTPError:
        return None
    m = re.search(r'"api_token":"(xoxc-[^"]+)"', html)
    return m.group(1) if m else None


class NoWorkspace(Exception):
    """登录正常，但没有 workspace 符合 [slack] workspaces 配置。"""


def _domain(url: str | None) -> str:
    return urllib.parse.urlparse(url or "").netloc.split(".")[0]


def wanted(only, *keys) -> bool:
    """only 为空表示全部要；否则 workspace 的名字 / team id / 域名有一个匹配就要（不分大小写）。"""
    return not only or any(k and k.lower() in only for k in keys)


def workspace_tokens(cookie: str, only=None) -> list[str]:
    """每个 workspace 一个 token；企业版展开成下属 workspace（企业级 token 不能列会话）。
    `only`：只要这些 workspace（名字 / team id / 域名，小写集合）；不在里面的连 token 都不取。
    优先读取环境变量 MEMLOG_SLACK_TOKENS / MEMLOG_SLACK_TOKEN 或 config.toml 的 [slack] tokens。"""
    env_tokens = os.environ.get("MEMLOG_SLACK_TOKENS") or os.environ.get("MEMLOG_SLACK_TOKEN") or ""
    if env_tokens.strip():
        return [t.strip() for t in env_tokens.split(",") if t.strip()]
    cfg_tokens = _slack_config().get("tokens")
    if isinstance(cfg_tokens, list) and cfg_tokens:
        cleaned = [str(t).strip() for t in cfg_tokens if str(t).strip()]
        if cleaned:
            return cleaned
    only = {x.lower() for x in only} if only else None
    with open(os.path.join(SLACK_DIR, "storage", "root-state.json"), encoding="utf-8") as f:
        state = json.load(f)
    tokens, logged_in = [], False
    for ws in (state.get("workspaces") or {}).values():
        token = page_token(ws.get("url") or f"https://{ws['domain']}.slack.com/", cookie)
        if not token:
            continue
        auth = call("auth.test", token, cookie)
        if not auth.get("ok"):
            continue
        logged_in = True
        if not auth.get("is_enterprise_install"):
            if wanted(only, auth.get("team"), auth.get("team_id"), _domain(auth.get("url"))):
                tokens.append(token)
            continue
        teams = call("users.info", token, cookie, user=auth["user_id"])["user"]["enterprise_user"]["teams"]
        for tid in teams:
            team = call("team.info", token, cookie, team=tid)["team"]
            if not wanted(only, team.get("name"), tid, team.get("domain")):
                continue
            ws_token = page_token(f"https://{team['domain']}.slack.com/", cookie)
            if ws_token:
                tokens.append(ws_token)
    if not tokens:
        if logged_in and only:
            raise NoWorkspace(f"没有 workspace 符合配置 {sorted(only)}")
        raise AuthError("no usable workspace token")
    return tokens
