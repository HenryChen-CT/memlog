"""使用记录：MCP 工具每次调用、hook 每次注入各记一行到 state/usage.jsonl。

M4 试用要看「agent 调用次数、搜不到结果的比例」，没有记录就没法复盘（2026-10-22 发现 MCP 从没记过）。
记录失败不能影响工具本身，所以这里吞掉所有异常。
"""
import contextvars
import functools
import json
import os
import time
from collections import Counter, defaultdict
from datetime import datetime, timedelta, timezone

from memlog import paths

EMPTY_MARKERS = ("没有找到", "没有记录", "没有会话")


def _file():
    return paths.state_dir() / "usage.jsonl"


def log(kind: str, **fields) -> None:
    try:
        f = _file()
        f.parent.mkdir(parents=True, exist_ok=True)
        row = {"ts": datetime.now(timezone.utc).isoformat(timespec="seconds"), "kind": kind, **fields}
        with f.open("a", encoding="utf-8") as fh:
            fh.write(json.dumps(row, ensure_ascii=False) + "\n")
    except Exception:  # noqa: BLE001  记录失败不影响调用
        pass


def is_empty(text: str) -> bool:
    # 语义检索没用上（没装 Ollama、超时）时搜空的说法不一样：「部分检索未完成，已完成的检索没有命中」
    return ("没有找到相关记录" in text or "已完成的检索没有命中" in text
            or text.lstrip().startswith(EMPTY_MARKERS))


_detail: contextvars.ContextVar = contextvars.ContextVar("usage_detail", default=None)


def note(**fields) -> None:
    """工具在调用过程中补充细节（各层耗时、哪层超时……），和这次调用记在同一行的 detail 里。
    只记总耗时的话，复盘「为什么慢」要拿查询重跑才能定位（2026-10-28）。"""
    detail = _detail.get()
    if detail is not None:
        detail.update(fields)


def logged(tool: str):
    """包在 MCP 工具外面：记录第一个参数、返回大小、是否搜空、耗时、调用方所在目录。"""
    def deco(fn):
        @functools.wraps(fn)
        def wrapper(*args, **kwargs):
            start = time.perf_counter()
            token = _detail.set({})
            try:
                text = fn(*args, **kwargs)
                detail = _detail.get()
            finally:
                _detail.reset(token)
            arg = args[0] if args else next(iter(kwargs.values()), None)
            extra = {k: v for k, v in kwargs.items() if v is not None and k not in ("query", "id", "key", "date")}
            log("mcp", tool=tool, arg=arg, **({"options": extra} if extra else {}),
                empty=is_empty(text or ""), bytes=len((text or "").encode()),
                ms=round((time.perf_counter() - start) * 1000), cwd=os.path.basename(os.getcwd()),
                **({"detail": detail} if detail else {}))
            return text
        return wrapper
    return deco


def _rows(days: int) -> list[dict]:
    try:
        lines = _file().read_text(encoding="utf-8").splitlines()
    except OSError:
        return []
    since = (datetime.now(timezone.utc) - timedelta(days=days)).isoformat()
    out = []
    for line in lines:
        try:
            r = json.loads(line)
        except ValueError:
            continue
        if r.get("ts", "") >= since:
            out.append(r)
    return out


def report(days: int = 7) -> str:
    rows = _rows(days)
    calls = [r for r in rows if r.get("kind") == "mcp"]
    hooks = [r for r in rows if r.get("kind") == "hook" and not r.get("dry_run")]   # 手工试跑不算
    lines = [f"# memlog 使用报告（最近 {days} 天）", ""]
    if not calls and not hooks:
        return "\n".join(lines + ["没有记录。"])
    by_tool = defaultdict(list)
    for r in calls:
        by_tool[r.get("tool")].append(r)
    lines.append(f"MCP 调用 {len(calls)} 次，来自 {len({r.get('cwd') for r in calls})} 个项目目录")
    for tool, rs in sorted(by_tool.items(), key=lambda kv: -len(kv[1])):
        empty = sum(1 for r in rs if r.get("empty"))
        ms = sorted(r.get("ms", 0) for r in rs)
        lines.append(f"- {tool}：{len(rs)} 次，搜空 {empty}（{empty * 100 // len(rs)}%），"
                     f"耗时中位数 {ms[len(ms) // 2]} ms")
    per_day = Counter(datetime.fromisoformat(r["ts"]).astimezone().strftime("%m-%d") for r in calls)
    if per_day:
        lines.append("- 每天：" + "、".join(f"{d} {n}" for d, n in sorted(per_day.items())))
    lines += _detail_lines(calls)
    empties = [str(r.get("arg")) for r in calls if r.get("empty")][-10:]
    if empties:
        lines += ["", "搜空的查询（最近 10 条，可能是漏采或检索问题）："] + [f"- {q}" for q in empties]
    lines += ["", f"hook 注入 {len(hooks)} 次"]
    tickets = Counter(t for r in hooks for t in r.get("tickets", []))
    if tickets:
        lines.append("- 注入最多的 ticket：" + "、".join(f"{t}（{n}）" for t, n in tickets.most_common(10)))
    return "\n".join(lines)


def _median(values):
    values = sorted(v for v in values if v is not None)
    return values[len(values) // 2] if values else None


def _detail_lines(calls: list[dict]) -> list[str]:
    """detail 里记的细节（2026-10-28 起才有）：检索各层耗时 / 超时 / 查询向量，刷新各来源用时。"""
    out = []
    searches = [r["detail"] for r in calls if r.get("tool") == "search_memory" and r.get("detail")]
    if searches:
        layers = defaultdict(list)
        timeouts = Counter()
        for d in searches:
            for name, ms in (d.get("layers") or {}).items():
                layers[name].append(ms)
            for note in d.get("notes") or []:
                if note.endswith("超时"):
                    timeouts[note.removesuffix("层超时").strip()] += 1
        parts = [f"{name} {round(_median(v))} ms" + (f"（超时 {timeouts[name]}）" if timeouts[name] else "")
                 for name, v in sorted(layers.items())]
        vectors = [d.get("vector") or {} for d in searches]
        failed = sum(1 for v in vectors if v and not v.get("ok"))
        vec_ms = _median([v.get("ms") for v in vectors if v])
        render = _median([d.get("render_ms") for d in searches])
        out += ["", f"search_memory 细节（{len(searches)} 次有记录）：",
                "- 各层耗时中位数：" + "、".join(parts),
                f"- 查询向量：失败 {failed} 次" + (f"，耗时中位数 {vec_ms} ms" if vec_ms is not None else ""),
                f"- 拼结果文本（读前后文）中位数 {render} ms"]
    refreshes = [r["detail"].get("seconds") or {} for r in calls
                 if r.get("tool") == "refresh_sources" and r.get("detail")]
    if refreshes:
        per = defaultdict(list)
        for d in refreshes:
            for name, sec in d.items():
                per[name].append(sec)
        out += ["", "refresh_sources 各来源用时中位数：" + "、".join(
            f"{n} {_median(v)} 秒（{len(v)} 次）" for n, v in sorted(per.items()))]
    return out

