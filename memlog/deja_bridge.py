"""常驻的 deja：核心进程持有一个 `deja mcp` 子进程，通过本机 socket 给 memlog 的 MCP 服务提供 session 搜索。

为什么：每次调用 deja 命令行都要重新加载并刷新索引，有活跃会话时单次 0.3～0.8 秒、首次 5 秒以上；
常驻的 `deja mcp` 首次之后每次 20～40 毫秒（2026-10-21 实测）。memlog 的 MCP 服务随每个 Claude Code
会话新起，自己持有 deja 每次都要冷启动，所以放在常驻的核心进程里。
"""
import json
import os
import socket
import subprocess
import threading

from memlog import paths
from memlog.fsutil import no_window

PROTOCOL = "2024-11-05"


def sock_path() -> str:
    return str(paths.state_dir() / "sock" / "deja.sock")


class DejaMCP:
    """`deja mcp` 的最小 JSON-RPC 客户端；子进程退出后下一次调用自动重启。"""

    def __init__(self, command: list[str], env: dict | None = None):
        self.command, self.env = command, env
        self.proc = None
        self.next_id = 0
        self.lock = threading.Lock()

    def _start(self) -> None:
        self.proc = subprocess.Popen(self.command, stdin=subprocess.PIPE, stdout=subprocess.PIPE,
                                     stderr=subprocess.DEVNULL, text=True, encoding="utf-8",
                                     errors="replace", bufsize=1, env=self.env, **no_window())
        self._rpc("initialize", {"protocolVersion": PROTOCOL, "capabilities": {},
                                 "clientInfo": {"name": "memlog", "version": "0"}})
        self.proc.stdin.write(json.dumps({"jsonrpc": "2.0", "method": "notifications/initialized"}) + "\n")
        self.proc.stdin.flush()

    def _rpc(self, method: str, params: dict) -> dict:
        self.next_id += 1
        rid = self.next_id
        self.proc.stdin.write(json.dumps({"jsonrpc": "2.0", "id": rid, "method": method, "params": params}) + "\n")
        self.proc.stdin.flush()
        while True:
            line = self.proc.stdout.readline()
            if not line:
                raise EOFError("deja mcp exited")
            msg = json.loads(line)
            if msg.get("id") == rid:
                return msg

    def recall(self, query: str, limit: int = 8) -> str:
        with self.lock:
            for attempt in (1, 2):
                try:
                    if self.proc is None or self.proc.poll() is not None:
                        self._start()
                    msg = self._rpc("tools/call", {"name": "recall", "arguments": {"query": query, "limit": limit}})
                    content = (msg.get("result") or {}).get("content") or []
                    return "\n".join(c.get("text", "") for c in content if isinstance(c, dict))
                except (OSError, EOFError, ValueError):
                    self.close()
                    if attempt == 2:
                        return ""
        return ""

    def close(self) -> None:
        if self.proc and self.proc.poll() is None:
            self.proc.terminate()
        self.proc = None


def serve(path: str, client: DejaMCP, stop: threading.Event) -> None:
    """一行请求 {"query", "limit"} → 一行响应 {"text"}，然后关闭连接。"""
    if not hasattr(socket, "AF_UNIX"):
        print("deja-bridge: 当前平台不支持 AF_UNIX；session 检索改走 deja 命令行", flush=True)
        return
    if os.path.exists(path):
        os.unlink(path)
    srv = socket.socket(socket.AF_UNIX, socket.SOCK_STREAM)
    try:
        srv.bind(path)
    except OSError as e:     # 数据目录路径太长（AF_UNIX 上限约 104 字节）等：不常驻，MCP 退回直接调 deja 命令行
        print(f"deja-bridge: 不常驻（{e}）；session 检索改走 deja 命令行，会慢一些", flush=True)
        srv.close()
        return
    try:
        os.chmod(path, 0o600)
    except OSError:
        pass
    srv.listen(4)
    srv.settimeout(0.5)
    while not stop.is_set():
        try:
            conn, _ = srv.accept()
        except socket.timeout:
            continue
        threading.Thread(target=_handle, args=(conn, client), daemon=True).start()
    srv.close()
    if os.path.exists(path):
        os.unlink(path)


def _handle(conn, client: DejaMCP) -> None:
    with conn:
        try:
            req = json.loads(conn.makefile("r", encoding="utf-8").readline())
            text = client.recall(str(req.get("query", "")), int(req.get("limit", 8)))
            conn.sendall((json.dumps({"text": text}, ensure_ascii=False) + "\n").encode())
        except (OSError, ValueError):
            pass


def query_bridge(query: str, limit: int = 8, timeout: float = 0.8) -> str | None:
    """向核心进程里的常驻 deja 请求搜索；核心进程没在跑或超时时返回 None。"""
    if not hasattr(socket, "AF_UNIX"):
        return None
    try:
        with socket.socket(socket.AF_UNIX, socket.SOCK_STREAM) as s:
            s.settimeout(timeout)
            s.connect(sock_path())
            s.sendall((json.dumps({"query": query, "limit": limit}, ensure_ascii=False) + "\n").encode())
            return json.loads(s.makefile("r", encoding="utf-8").readline()).get("text", "")
    except (OSError, ValueError) as e:
        if not isinstance(e, FileNotFoundError):            # 核心进程没在跑时不算异常
            from memlog.deja import _log
            _log(f"bridge {type(e).__name__} after {timeout}s: {query[:40]!r}")
        return None
