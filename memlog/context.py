"""前后文与统一出处。"""
import functools
import json
import os
import re
import tempfile
from datetime import datetime
from pathlib import Path

SOURCE_LABELS = {
    "slack": "Slack", "qq": "QQ", "qqdb": "QQ", "wechat": "微信",
    "codex-session": "Codex", "antigravity-session": "Antigravity",
    "claude-session": "session", "cursor-session": "Cursor", "copilot-session": "Copilot",
    "jira": "Jira", "murmur": "Murmur",
}


def local_time(ts: str) -> str:
    try:
        return datetime.fromisoformat(ts).astimezone().strftime("%m-%d %H:%M")
    except (TypeError, ValueError):
        return ts or ""


def _get(row, key, default=None):
    """sqlite3.Row 没有 .get；dict 和 Row 都能取值。"""
    try:
        return row[key]
    except (KeyError, IndexError):
        return default


@functools.cache
def home_workspace() -> str | None:
    """Slack 主 workspace：config.toml [slack] workspaces 的第一项（写名字）。它的会话不标 workspace。"""
    try:
        from memlog import config
        names = config.load().get("slack", {}).get("workspaces") or []
    except Exception:
        return None
    return str(names[0]).lower() if names else None


def label_for(source: str, team: str | None = None) -> str:
    """来源名：Slack / QQ / …；非主 workspace 的 Slack 写成「Slack Globex」。几个 workspace
    有名字相近的频道（Acme 的 team-chat、Globex 的 chat），不写明的话 agent 会按名字
    猜错地方（2026-12-08 /re kai 查不到）。"""
    label = SOURCE_LABELS.get(source, source)
    home = home_workspace()
    if source == "slack" and team and home and team.lower() != home:
        return f"{label} {team}"
    return label


def event_team(row) -> str | None:
    try:
        extra = json.loads(_get(row, "extra") or "{}")
    except (TypeError, ValueError):
        return None
    return extra.get("team") if isinstance(extra, dict) else None


def source_label(row) -> str:
    return label_for(row["source"], event_team(row) if row["source"] == "slack" else None)


def citation(row) -> str:
    return (f"[{source_label(row)} · {row['conv_name']} · "
            f"{_get(row, 'actor_name') or '未知'} · {local_time(row['ts'])}]")


QQ_ROOTS = (
    Path.home() / "Library/Containers/com.tencent.qq/Data/Library/Application Support/QQ",
    Path.home() / "Library/Application Support/QQ",
)
MIN_SIDE = 64                   # 太小的图是表情 / 头像，不给原图


# 按月份目录缓存扫描结果：(目录路径, Ori mtime_ns, Thumb mtime_ns) -> (ori_map, thumb0_map, thumb720_map)。
# 原来每张图都 glob 全部月份（91 个月、近 5 万文件），1000 条 QQ 事件里 40 张图就要扫 2～7 秒；
# 并发 4 个进程同时冷启动扫 ~/Library/Containers/com.tencent.qq 还会触发 macOS 系统层 5～6 秒阻塞。
# 落盘缓存（state/qq-pic-index.json）按各月份 Ori/Thumb mtime 增量刷新，历史月份不重扫，
# 且进程内缓存 _pic_dirs 和月目录列表，把每次调用对 QQ 容器目录的访问压到最低。
_MONTH_CACHE: dict[tuple[str, int, int], tuple[dict[str, str], dict[str, str], dict[str, str]]] = {}
_PIC_DIRS_CACHE: dict[tuple[str, ...], list[str]] = {}
_DISK_INDEX_VERSION = 1
_DISK_INDEX_MEM: dict[str, tuple[int, dict]] = {}  # cache_path -> (file_mtime_ns, data)


def _dir_mtime(path: str) -> int:
    try:
        return os.stat(path).st_mtime_ns
    except OSError:
        return -1


def _qq_index_path() -> Path | None:
    try:
        from memlog import paths
        return paths.state_dir() / "qq-pic-index.json"
    except Exception:
        return None


def _load_disk_index(path: Path | None) -> dict | None:
    if path is None:
        return None
    sp = str(path)
    mtime = _dir_mtime(sp)
    if mtime < 0:
        return None
    cached = _DISK_INDEX_MEM.get(sp)
    if cached is not None and cached[0] == mtime:
        return cached[1]
    try:
        data = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return None
    if not isinstance(data, dict) or data.get("v") != _DISK_INDEX_VERSION or not isinstance(data.get("months"), dict):
        return None
    _DISK_INDEX_MEM[sp] = (mtime, data)
    return data


def _save_disk_index(path: Path | None, data: dict) -> None:
    if path is None:
        return
    try:
        path.parent.mkdir(parents=True, exist_ok=True)
        raw = json.dumps(data, ensure_ascii=False, separators=(",", ":")).encode("utf-8")
        fd, tmp = tempfile.mkstemp(prefix=".qq-pic-index.", suffix=".tmp", dir=str(path.parent))
        try:
            os.write(fd, raw)
            os.close(fd)
            os.replace(tmp, path)
        except Exception:
            try:
                os.close(fd)
            except OSError:
                pass
            try:
                os.unlink(tmp)
            except OSError:
                pass
            raise
        mtime = _dir_mtime(str(path))
        if mtime >= 0:
            _DISK_INDEX_MEM[str(path)] = (mtime, data)
    except OSError:
        pass


def _hydrate_month(month_dir: str, entry: dict) -> tuple[dict[str, str], dict[str, str], dict[str, str]]:
    ori_dir = os.path.join(month_dir, "Ori")
    thumb_dir = os.path.join(month_dir, "Thumb")
    ori = {k: os.path.join(ori_dir, v) for k, v in (entry.get("o") or {}).items()}
    thumb0 = {k: os.path.join(thumb_dir, v) for k, v in (entry.get("t0") or {}).items()}
    thumb720 = {k: os.path.join(thumb_dir, v) for k, v in (entry.get("t720") or {}).items()}
    return ori, thumb0, thumb720


def _dehydrate_month(
    m_ori: int, m_thumb: int, maps: tuple[dict[str, str], dict[str, str], dict[str, str]]
) -> dict:
    ori, thumb0, thumb720 = maps
    return {
        "m": [m_ori, m_thumb],
        "o": {k: os.path.basename(v) for k, v in ori.items()},
        "t0": {k: os.path.basename(v) for k, v in thumb0.items()},
        "t720": {k: os.path.basename(v) for k, v in thumb720.items()},
    }


def _scan_pic_month(
    month_dir: str,
    disk_months: dict | None = None,
    dirty: list[bool] | None = None,
) -> tuple[dict[str, str], dict[str, str], dict[str, str]]:
    ori_dir = os.path.join(month_dir, "Ori")
    thumb_dir = os.path.join(month_dir, "Thumb")
    m_ori = _dir_mtime(ori_dir)
    m_thumb = _dir_mtime(thumb_dir)
    key = (month_dir, m_ori, m_thumb)
    cached = _MONTH_CACHE.get(key)
    if cached is not None:
        return cached
    if disk_months is not None:
        disk_entry = disk_months.get(month_dir)
        if isinstance(disk_entry, dict) and disk_entry.get("m") == [m_ori, m_thumb]:
            res = _hydrate_month(month_dir, disk_entry)
            _MONTH_CACHE[key] = res
            return res
    ori: dict[str, str] = {}
    thumb0: dict[str, str] = {}
    thumb720: dict[str, str] = {}
    if m_ori >= 0:
        try:
            for entry in sorted(os.scandir(ori_dir), key=lambda e: e.name):
                if not entry.is_file():
                    continue
                stem = entry.name.split(".", 1)[0].lower()
                if len(stem) == 32 and stem not in ori:
                    ori[stem] = entry.path
        except OSError:
            pass
    if m_thumb >= 0:
        try:
            for entry in sorted(os.scandir(thumb_dir), key=lambda e: e.name):
                if not entry.is_file():
                    continue
                low = entry.name.lower()
                if "_0." in low:
                    stem = low.split("_0.", 1)[0]
                    if len(stem) == 32 and stem not in thumb0:
                        thumb0[stem] = entry.path
                elif "_720." in low:
                    stem = low.split("_720.", 1)[0]
                    if len(stem) == 32 and stem not in thumb720:
                        thumb720[stem] = entry.path
        except OSError:
            pass
    res = (ori, thumb0, thumb720)
    _MONTH_CACHE[key] = res
    if disk_months is not None:
        disk_months[month_dir] = _dehydrate_month(m_ori, m_thumb, res)
        if dirty is not None:
            dirty[0] = True
    return res


def _pic_dirs(roots) -> list[str]:
    key = tuple(str(r) for r in roots)
    cached = _PIC_DIRS_CACHE.get(key)
    if cached is not None:
        return cached
    dirs: list[str] = []
    for root in roots:
        try:
            entries = sorted(os.scandir(root), key=lambda e: e.name)
        except OSError:
            continue
        for entry in entries:
            if entry.name.startswith("nt_qq_") and entry.is_dir():
                pic = os.path.join(entry.path, "nt_data", "Pic")
                if os.path.isdir(pic):
                    dirs.append(pic)
    if dirs:
        _PIC_DIRS_CACHE[key] = dirs
    return dirs


def _event_months(ts: str | None) -> list[str]:
    """从事件时间推可能落盘的月份目录名（本地时区优先，跨月边界时补 UTC 月份）。"""
    if not ts:
        return []
    try:
        dt = datetime.fromisoformat(ts)
    except (TypeError, ValueError):
        return []
    out = [dt.astimezone().strftime("%Y-%m")]
    utc_m = dt.strftime("%Y-%m")
    if utc_m not in out:
        out.append(utc_m)
    return out


def _find_qq_image(att: dict, roots=QQ_ROOTS, ts: str | None = None) -> Path | None:
    """QQ 原图在 ``nt_qq_*/nt_data/Pic/<年-月>/Ori/<md5>.<ext>``，没有原图退到缩略图。
    和 plugins/qqdb/ocr.find_image 同一套规则；表情（Emoji/、gif）不算。"""
    path = att.get("local_path")
    if path and "/Emoji/" not in path and Path(path).is_file():
        return Path(path)
    md5 = (att.get("md5") or "").lower()
    if not re.fullmatch(r"[0-9a-f]{32}", md5):
        return None
    # 只对默认 QQ_ROOTS 使用共享落盘索引，测试传入自定义 roots 时不污染真实 state/
    use_disk = roots is QQ_ROOTS or tuple(str(r) for r in roots) == tuple(str(r) for r in QQ_ROOTS)
    disk_path = _qq_index_path() if use_disk else None
    disk_data = _load_disk_index(disk_path) if disk_path else None
    disk_months = disk_data["months"] if disk_data is not None else ({} if disk_path else None)
    dirty = [False]

    # 优先用落盘索引记住的 pic_dirs（只校验 isdir，不 scandir QQ 容器根目录），避免并发触发 macOS 容器检查
    pic_dirs = None
    if disk_data is not None:
        saved = disk_data.get("pic_dirs")
        if isinstance(saved, list) and saved:
            key = tuple(str(r) for r in roots)
            cached = _PIC_DIRS_CACHE.get(key)
            if cached is not None:
                pic_dirs = cached
            elif all(os.path.isdir(p) for p in saved):
                pic_dirs = list(saved)
                _PIC_DIRS_CACHE[key] = pic_dirs
    if pic_dirs is None:
        pic_dirs = _pic_dirs(roots)
        if disk_data is not None and pic_dirs != disk_data.get("pic_dirs"):
            dirty[0] = True
    if not pic_dirs:
        return None

    # 快路径：先查消息当月的 Ori，命中直接返回（不碰其他 90 个月）
    for month in _event_months(ts):
        for pic in pic_dirs:
            mdir = os.path.join(pic, month)
            if os.path.isdir(mdir):
                ori, _, _ = _scan_pic_month(mdir, disk_months=disk_months, dirty=dirty)
                if md5 in ori:
                    if dirty[0] and disk_path is not None and disk_data is not None:
                        _save_disk_index(disk_path, {"v": _DISK_INDEX_VERSION, "pic_dirs": pic_dirs, "months": disk_months})
                    return Path(ori[md5])
    # 兜底：按原优先级（全部月份的 Ori → Thumb _0 → Thumb _720）查找。
    # 有落盘索引时：历史月份只需两次 os.stat 校验 mtime，不再对 QQ 容器做全量 scandir。
    month_maps = []
    live_months: set[str] = set()
    for pic in pic_dirs:
        try:
            months = sorted(e.path for e in os.scandir(pic) if e.is_dir())
        except OSError:
            continue
        for mdir in months:
            live_months.add(mdir)
            month_maps.append(_scan_pic_month(mdir, disk_months=disk_months, dirty=dirty))
    if disk_path is not None and disk_months is not None:
        # 清理已删除的月份目录，并把完整索引落盘供后续/并发进程复用
        stale = [k for k in disk_months if k not in live_months]
        if stale:
            for k in stale:
                disk_months.pop(k, None)
            dirty[0] = True
        if dirty[0] or disk_data is None or disk_data.get("pic_dirs") != pic_dirs:
            _save_disk_index(disk_path, {"v": _DISK_INDEX_VERSION, "pic_dirs": pic_dirs, "months": disk_months})
    for idx in (0, 1, 2):
        for maps in month_maps:
            hit = maps[idx].get(md5)
            if hit:
                return Path(hit)
    return None


def image_paths(row, roots=QQ_ROOTS) -> list[str]:
    """事件里图片附件在本机的原图路径（按顺序，找不到的跳过）。

    优先直接用附件里记录的、且磁盘上存在的 ``local_path``（Slack 与部分 QQ 事件）；
    仅在缺 ``local_path`` 且有 32 位 ``md5`` 时才退回 QQ 本地目录扫描。
    """
    try:
        atts = json.loads(_get(row, "attachments") or "[]")
    except (TypeError, ValueError):
        return []
    out = []
    ts = _get(row, "ts")
    for att in atts:
        if not isinstance(att, dict) or att.get("type") != "image":
            continue
        if min(att.get("width") or MIN_SIDE, att.get("height") or MIN_SIDE) < MIN_SIDE:
            continue
        local = att.get("local_path")
        if local and "/Emoji/" not in local and Path(local).is_file():
            hit = Path(local)
        elif att.get("md5"):
            hit = _find_qq_image(att, roots, ts=ts)
        else:
            hit = None
        if hit and hit.suffix.lower() != ".gif":
            out.append(str(hit))
    return out


QUOTE_MAX = 60


def reply_summary(row) -> str | None:
    """QQ 的引用回复：被引用那条的摘要（extra.reply.summary）。不带上的话，「了解」这类短回复紧跟在
    自己的长消息后面，模型会当成对方的回答（2026-11-04 秘书草稿把 Rowan 引用 Dana 的「了解」写成她回的）。"""
    try:
        extra = json.loads(_get(row, "extra") or "{}")
    except (TypeError, ValueError):
        return None
    reply = extra.get("reply") if isinstance(extra, dict) else None
    summary = " ".join(str((reply or {}).get("summary") or "").split())
    if not summary:
        return None
    return summary if len(summary) <= QUOTE_MAX else summary[:QUOTE_MAX] + "…"


def format_event(row, images: bool = False) -> str:
    """``images=True`` 时在末尾附上图片原图路径（〔原图 …〕），供读原文的工具打开看图。"""
    text = " ".join((_get(row, "text") or "").split()) or "（空）"
    quote = reply_summary(row)
    if quote:
        text = f"〔引用：{quote}〕{text}"
    if images:
        text += "".join(f" 〔原图 {p}〕" for p in image_paths(row))
    return f"{citation(row)} {text}"


def _order(alias="", desc=False) -> str:
    """QQ / 微信按 extra.order_key；没有顺序键的源按 ts。"""
    p = f"{alias}." if alias else ""
    d = " desc" if desc else ""
    return (f"coalesce(nullif(json_extract({p}extra, '$.order_key'), ''), {p}ts){d}, "
            f"{p}ts{d}, {p}rowid{d}")


def event_context(db, row, radius: int = 3) -> list[dict]:
    row = dict(row)
    from memlog.filters import SESSION_SOURCES
    # agent session 的 thread_id 就是整个 session，按 thread 取会拿到几百条，所以只取前后几条
    if row.get("thread_id") and row["source"] not in SESSION_SOURCES:
        rows = db.execute(
            f"select * from events where source=? and thread_id=? order by {_order()}",
            (row["source"], row["thread_id"])).fetchall()
        rows = [dict(r) for r in rows]
        return rows or [row]

    # 只取前后几条：整个会话读出来再切片，kai 私聊 8 万多条时每次 0.4 秒，一次检索要渲染好几条
    key = _order()
    base = "select * from events where source=? and conv_id=?"
    conv = (row["source"], row["conv_id"])
    anchor = db.execute(f"select {key} from events where source=? and conv_id=? and id=?",
                        (*conv, row["id"])).fetchone()
    target = db.execute(f"{base} and id=?", (*conv, row["id"])).fetchone()
    if anchor is None or target is None:
        return [row]
    before = db.execute(f"{base} and ({key}) < (?, ?, ?) order by {_order(desc=True)} limit ?",
                        (*conv, *anchor, radius)).fetchall()
    after = db.execute(f"{base} and ({key}) > (?, ?, ?) order by {key} limit ?",
                       (*conv, *anchor, radius)).fetchall()
    return [dict(r) for r in reversed(before)] + [dict(target)] + [dict(r) for r in after]


def render_context(rows, max_line: int | None = None, images: bool = False) -> str:
    """max_line：每行最多多少字（agent session 单条消息可能有几千字）。images=True 时附带〔原图 路径〕。"""
    return "\n".join(
        format_event(r, images=images)[:max_line] if max_line else format_event(r, images=images)
        for r in rows
    )


# 「这条结论来自哪里」的自然语言说法：回答时要能说出「QQ 与 kai 的私聊」「Slack #team-chat」，
# 出处标签 [QQ · kai · kai · 时间] 看不出是私聊还是群（2026-10-22 用户要求）
APP_NAMES = {"qq": "QQ", "qqdb": "QQ", "wechat": "微信"}


def source_phrase(row) -> str:
    source = _get(row, "source") or ""
    kind = _get(row, "conv_kind") or ""
    name = _get(row, "conv_name") or ""
    if source == "slack":
        app = source_label(row)
        if kind == "dm":
            return f"{app} 与 {name.removeprefix('dm:')} 的私聊"
        if kind == "group-dm":
            return f"{app} 多人私聊「{name}」"
        return f"{app} #{name}"
    if source in APP_NAMES:
        app = APP_NAMES[source]
        if kind == "private":
            return f"{app}与{name}的私聊" if app == "微信" else f"{app} 与 {name} 的私聊"
        return f"{app}群「{name}」" if app == "微信" else f"{app} 群「{name}」"
    if source == "jira":
        return f"Jira {_get(row, 'conv_id') or name.split(' ')[0]}"
    if source == "claude-session":
        return f"agent session「{name}」"
    if source == "cursor-session":
        return f"Cursor session「{name}」"
    if source == "copilot-session":
        return f"Copilot session「{name}」"
    return f"{SOURCE_LABELS.get(source, source)}「{name}」"


def source_summary(rows) -> str:
    """按出现顺序合并计数：QQ 与 kai 的私聊（2 条）、Slack #team-chat（1 条）"""
    counts: dict[str, int] = {}
    for r in rows:
        p = source_phrase(r)
        counts[p] = counts.get(p, 0) + 1
    return "、".join(f"{p}（{n} 条）" for p, n in counts.items())
