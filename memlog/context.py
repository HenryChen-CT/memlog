"""前后文与统一出处。"""
import functools
import json
import re
from datetime import datetime
from pathlib import Path

SOURCE_LABELS = {
    "slack": "Slack", "qq": "QQ", "qqdb": "QQ", "wechat": "微信",
    "claude-session": "session", "jira": "Jira", "murmur": "Murmur",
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


def _find_qq_image(att: dict, roots=QQ_ROOTS) -> Path | None:
    """QQ 原图在 ``nt_qq_*/nt_data/Pic/<年-月>/Ori/<md5>.<ext>``，没有原图退到缩略图。
    和 plugins/qqdb/ocr.find_image 同一套规则；表情（Emoji/、gif）不算。"""
    path = att.get("local_path")
    if path and "/Emoji/" not in path and Path(path).is_file():
        return Path(path)
    md5 = (att.get("md5") or "").lower()
    if not re.fullmatch(r"[0-9a-f]{32}", md5):
        return None
    for pattern in (f"*/Ori/{md5}.*", f"*/Thumb/{md5}_0.*", f"*/Thumb/{md5}_720.*"):
        for root in roots:
            for hit in sorted(root.glob(f"nt_qq_*/nt_data/Pic/{pattern}")):
                if hit.is_file():
                    return hit
    return None


def image_paths(row, roots=QQ_ROOTS) -> list[str]:
    """事件里图片附件在本机的原图路径（按顺序，找不到的跳过）。"""
    try:
        atts = json.loads(_get(row, "attachments") or "[]")
    except (TypeError, ValueError):
        return []
    out = []
    for att in atts:
        if not isinstance(att, dict) or att.get("type") != "image":
            continue
        if min(att.get("width") or MIN_SIDE, att.get("height") or MIN_SIDE) < MIN_SIDE:
            continue
        hit = _find_qq_image(att, roots)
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
    # agent session 的 thread_id 就是整个 session，按 thread 取会拿到几百条，所以只取前后几条
    if row.get("thread_id") and row["source"] != "claude-session":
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


def render_context(rows, max_line: int | None = None) -> str:
    """max_line：每行最多多少字（agent session 单条消息可能有几千字）。"""
    return "\n".join(format_event(r)[:max_line] if max_line else format_event(r) for r in rows)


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
    return f"{SOURCE_LABELS.get(source, source)}「{name}」"


def source_summary(rows) -> str:
    """按出现顺序合并计数：QQ 与 kai 的私聊（2 条）、Slack #team-chat（1 条）"""
    counts: dict[str, int] = {}
    for r in rows:
        p = source_phrase(r)
        counts[p] = counts.get(p, 0) + 1
    return "、".join(f"{p}（{n} 条）" for p, n in counts.items())
