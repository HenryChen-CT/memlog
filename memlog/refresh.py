"""「立刻采一轮」：MCP / 命令行请核心进程马上跑指定的 poll 插件，并等它跑完。

为什么不直接在 MCP 里跑插件（像 ``memlog once`` 那样）：另起进程可能和核心正在跑的同一个插件并发，
两边各写一次游标，会把游标写乱。所以只留一张「请求单」，由核心在自己的调度里执行：

- 请求方写 ``state/refresh/<插件>.request``，内容是请求号；
- 核心每秒 tick 时看到请求、且这个插件没在跑，就认领（删掉请求单、记下请求号）并立即开跑；
  正在跑的那一轮可能在请求之前就开始了，所以要等它结束再认领，保证请求之后至少有完整的一轮；
- 跑完写 ``<插件>.done``：请求号、结果（ok / failed / timeout …）、入库统计、结束时间；
- 请求方轮询 ``.done`` 里的请求号对上了就返回。

请求一直没被认领时，靠核心每秒写的 ``core.heartbeat``（时间 + 正在跑的插件）分清原因：
核心没在运行 / 卡住了，还是这个插件上一轮还没跑完、请求在排队。
"""
import json
import os
import signal
import time
import uuid

from memlog import paths
from memlog.adaptive import MAX_HINT_TARGETS, sanitize_reason

POLL_EVERY = 0.5
HEARTBEAT_STALE = 30   # 心跳超过这么多秒没更新，就当核心没在运行或卡住了


def _atomic_replace(tmp, path, retries: int = 5, delay: float = 0.02) -> None:
    """原子替换文件；Windows 下目标文件短时被其他进程占用时短暂重试。"""
    for attempt in range(retries):
        try:
            os.replace(tmp, path)
            return
        except PermissionError:
            if attempt + 1 >= retries:
                raise
            time.sleep(delay * (attempt + 1))


def _dir():
    d = paths.state_dir() / "refresh"
    d.mkdir(parents=True, exist_ok=True)
    return d


def _hints_dir():
    d = _dir() / "hints"
    d.mkdir(parents=True, exist_ok=True)
    return d


QUICK_PREFIX = "q-"       # 请求号带这个前缀 = 快速轮：只做未读需要的最小采集（插件看 MEMLOG_QUICK）


def is_quick(rid: str | None) -> bool:
    return bool(rid) and rid.startswith(QUICK_PREFIX)


def _request_path(name: str, quick: bool = False) -> "os.PathLike":
    return _dir() / f"{name}.{'quick.' if quick else ''}request"


def request(name: str, quick: bool = False) -> str:
    """投递「立刻采一轮」请求并返回请求号。

    full（非 quick）与 quick（``MEMLOG_QUICK=1``）分文件存放（``<name>.request`` /
    ``<name>.quick.request``），避免 ``menubar`` / ``get_unread`` 的快速轮覆盖正在排队的
    full 请求导致调用方干等超时；同时完全兼容外部直接写 ``<name>.request`` 的协议。
    """
    rid = (QUICK_PREFIX if quick else "") + uuid.uuid4().hex
    path = _request_path(name, quick=quick)
    tmp = path.with_suffix(".request.tmp")
    tmp.write_text(rid, encoding="utf-8")
    _atomic_replace(tmp, path)
    nudge()
    return rid


def hint(name: str, targets: list[str] | None = None, reason: str = "hint",
         clock=time.time) -> str:
    """投递一条变化提示（供后续 QQ 本地库监听 / Slack 轻探测 / 外部传感器调用）。

    只唤醒核心、不阻塞等待完成；写入 ``state/refresh/hints/<name>.<id>.hint.json``
    避免并发覆盖，并复用 ``nudge()`` (SIGUSR1) 立即叫醒核心。
    """
    hid = uuid.uuid4().hex
    clean_targets: list[str] = []
    seen: set[str] = set()
    for t in (targets or ()):
        if isinstance(t, str) and t.strip() and t.strip() not in seen:
            clean = t.strip()
            clean_targets.append(clean)
            seen.add(clean)
            if len(clean_targets) >= MAX_HINT_TARGETS:
                break
    payload = {
        "id": hid,
        "source": name,
        "ts": float(clock()),
        "targets": clean_targets,
        "reason": sanitize_reason(reason, default="hint"),
    }
    path = _hints_dir() / f"{name}.{hid}.hint.json"
    tmp = path.with_suffix(".hint.tmp")
    tmp.write_text(json.dumps(payload, ensure_ascii=False), encoding="utf-8")
    _atomic_replace(tmp, path)
    nudge()
    return hid


def drain_hints(name: str) -> list[dict]:
    """核心调用：原子认领并删除某个来源当前积压的全部变化提示文件。"""
    d = _dir() / "hints"
    if not d.is_dir():
        return []
    out: list[dict] = []
    prefix = f"{name}."
    for entry in sorted(d.iterdir()):
        fname = entry.name
        if not (fname.startswith(prefix) and fname.endswith(".hint.json")):
            continue
        try:
            raw = entry.read_text(encoding="utf-8")
            entry.unlink()
        except FileNotFoundError:
            continue
        except OSError:
            continue
        try:
            data = json.loads(raw)
        except ValueError:
            continue
        if isinstance(data, dict):
            out.append(data)
    return out


def pending_hints(name: str) -> int:
    d = _dir() / "hints"
    if not d.is_dir():
        return 0
    prefix = f"{name}."
    return sum(1 for entry in d.iterdir() if entry.name.startswith(prefix) and entry.name.endswith(".hint.json"))


NUDGE_FRESH = 5        # 心跳在这么多秒之内才发信号：进程号被别的进程重用时，SIGUSR1 会把那个进程结束掉


def nudge(clock=time.time, kill=os.kill) -> bool:
    """叫醒核心马上看请求单，不用等它下一秒的 tick（平均省半秒）。核心在心跳里写了 wake（它装了
    SIGUSR1 的处理函数）而且心跳是刚写的，才发信号。Windows 无 SIGUSR1，直接返回 False 走心跳轮询。"""
    sig = getattr(signal, "SIGUSR1", None)
    if sig is None:
        return False
    try:
        hb = json.loads((_dir() / "core.heartbeat").read_text(encoding="utf-8"))
        if not hb.get("wake") or clock() - hb.get("at", 0) > NUDGE_FRESH:
            return False
        kill(int(hb["pid"]), sig)
        return True
    except (OSError, ValueError, KeyError, TypeError):
        return False


def claim(name: str) -> str | None:
    """核心调用：有请求就认领并返回请求号。full 优先于 quick，避免快速轮饿死正在排队的完整轮。"""
    for quick in (False, True):
        path = _request_path(name, quick=quick)
        try:
            rid = path.read_text(encoding="utf-8").strip()
            path.unlink()
        except FileNotFoundError:
            continue
        if rid:
            return rid
    return None


def pending(name: str) -> bool:
    return _request_path(name, quick=False).exists() or _request_path(name, quick=True).exists()


def beat(running: list[str], clock=time.time, wake: bool = False, housekeeping: bool = False) -> None:
    """核心每次 tick 调用：记下自己还活着、哪些 poll 插件正在跑。wake：核心能被 SIGUSR1 叫醒（见 nudge）。"""
    path = _dir() / "core.heartbeat"
    tmp = path.with_suffix(".heartbeat.tmp")
    tmp.write_text(json.dumps({"at": clock(), "running": sorted(running), "pid": os.getpid(),
                               "wake": wake, "housekeeping": bool(housekeeping)}),
                   encoding="utf-8")
    _atomic_replace(tmp, path)


def core_state(name: str, clock=time.time) -> tuple[str, float | None]:
    """请求没被认领时判断原因。返回 (状态, 心跳距今秒数)：
    down = 没有心跳或心跳过期（核心没在运行 / 卡住了）；busy = 这个插件上一轮还在跑；idle = 核心在线但还没认领。"""
    try:
        hb = json.loads((_dir() / "core.heartbeat").read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return "down", None
    age = max(0.0, clock() - hb.get("at", 0))
    if age > HEARTBEAT_STALE:
        return "down", age
    return ("busy" if name in hb.get("running", []) else "idle"), age


def finish(name: str, rid: str, result: dict) -> None:
    path = _dir() / f"{name}.done"
    tmp = path.with_suffix(".done.tmp")
    tmp.write_text(json.dumps({"request": rid, "finished_at": time.time(), **result}, ensure_ascii=False),
                   encoding="utf-8")
    _atomic_replace(tmp, path)


def wait(rids: dict[str, str], timeout: float, clock=time.monotonic, sleep=time.sleep,
         every: float = POLL_EVERY) -> dict[str, dict | None]:
    """等每个插件的请求跑完。返回 {插件: done 内容}；超时还没跑完的是 None。"""
    deadline = clock() + timeout
    out: dict[str, dict | None] = {name: None for name in rids}
    while True:
        for name, rid in rids.items():
            if out[name] is None:
                try:
                    done = json.loads((_dir() / f"{name}.done").read_text(encoding="utf-8"))
                except (OSError, ValueError):
                    continue
                if done.get("request") == rid:
                    out[name] = done
        if all(v is not None for v in out.values()) or clock() >= deadline:
            return out
        sleep(every)
