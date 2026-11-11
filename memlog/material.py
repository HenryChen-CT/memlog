"""把一段时间的事件整理成给大模型的素材：短编号、按会话分组、session 压缩、出处展开。"""
import json
import re
from dataclasses import dataclass, field
from datetime import datetime

from memlog.context import SOURCE_LABELS, local_time
from memlog.filters import session_project_excluded
from memlog.session_results import actions_text, turns

SCHEMA = """
create table if not exists digests(
  source text not null, id text not null, period_key text not null,
  primary key (source, id));
create index if not exists digests_period on digests(period_key);
"""
MAX_TEXT = 600            # 单条正文上限
TRIMMED_TEXT = 200        # 素材超长时每条截到这么长
SESSION_PROMPTS = 8       # 每个 session 最多列几条我的提问
SESSION_PROMPT_CHARS = 200
SESSION_RESULT_CHARS = 300
REF = re.compile(r"\[?\b([es]\d+)\b\]?")


def ensure_digests(db) -> None:
    db.executescript(SCHEMA)
    db.commit()


@dataclass
class Material:
    text: str = ""
    ids: dict = field(default_factory=dict)      # 短编号 → 事件行
    rows: list = field(default_factory=list)     # 本次消化的全部事件（含被压缩、被排除的 session）


def collect(db, floor: str, end: str, exclude=()) -> list[dict]:
    """floor ≤ ts < end 且还没被总结过的事件；exclude 里的来源只本地检索，不进云端总结。"""
    ensure_digests(db)
    skip = f" and e.source not in ({','.join('?' * len(exclude))})" if exclude else ""
    return [dict(r) for r in db.execute(
        f"""select e.* from events e
           where e.ts >= ? and e.ts < ?{skip}
             and not exists (select 1 from digests d where d.source=e.source and d.id=e.id)
           order by e.ts, e.rowid""", (floor, end, *exclude))]


def mark_digested(db, rows, period_key: str) -> None:
    ensure_digests(db)
    db.executemany("insert or ignore into digests values (?,?,?)",
                   [(r["source"], r["id"], period_key) for r in rows])
    db.commit()


def _extra(row) -> dict:
    try:
        return json.loads(row.get("extra") or "{}")
    except json.JSONDecodeError:
        return {}


def _when(ts: str, period_start: str) -> str:
    t = datetime.fromisoformat(ts).astimezone()
    if ts < period_start:
        return t.strftime("%m-%d %H:%M") + "（迟到）"
    return t.strftime("%H:%M")


def _actor(row, db=None) -> str:
    if row["is_me"]:
        return "我"
    name = row.get("actor_name") or "未知"
    if db is not None:                    # 对应到的人和显示名不同时标出来：Jira 的 Rowan Pak（= Rowan Park）、QQ 昵称
        from memlog.people import person_name
        keys = row.keys() if hasattr(row, "keys") else row
        real = person_name(db, row["person_id"]) if "person_id" in keys else None
        if real and "".join(real.split()).lower() != "".join(name.split()).lower():
            name = f"{name}（= {real}）"
    return f"{name}（机器人）" if _extra(row).get("is_bot") else name


def _order(row):
    return (_extra(row).get("order_key") or row["ts"], row["ts"])


def _flat(text: str) -> str:
    return " ".join((text or "").split())


def render(rows: list[dict], period_start: str, max_chars: int = 60000, db=None) -> Material:
    """db：传了才显示 QQ / 微信昵称确认过的真名。"""
    m = Material(rows=list(rows))
    chats, sessions = {}, {}
    for r in rows:
        if r["source"] == "claude-session":
            if not session_project_excluded(_extra(r).get("cwd") or r["conv_name"]):
                sessions.setdefault(r["conv_id"], []).append(r)
        else:
            chats.setdefault((r["source"], r["conv_id"]), []).append(r)

    # 每项是 (固定部分, 可截断的正文, 后缀)；标题行正文为空
    parts: list[tuple[str, str, str]] = []
    threads: dict[str, str] = {}
    for (source, _cid), items in chats.items():
        items.sort(key=_order)
        parts.append((f"\n## {SOURCE_LABELS.get(source, source)} · {items[0]['conv_name']}", "", ""))
        for r in items:
            sid = f"e{len(m.ids) + 1}"
            m.ids[sid] = r
            suffix = ""
            if r.get("thread_id"):
                tid = threads.setdefault(f"{source}:{r['thread_id']}", f"t{len(threads) + 1}")
                suffix = f"  {{thread {tid}}}"
            parts.append((f"{sid} {_when(r['ts'], period_start)} {_actor(r, db)}：", _flat(r["text"])[:MAX_TEXT], suffix))
    if sessions:
        parts.append(("\n## agent session（我做的事）", "", ""))
        for k, items in enumerate(sessions.values(), 1):
            sid = f"s{k}"
            m.ids[sid] = items[0]
            parts.append((f"{sid} {items[0]['conv_name']}（{len(items)} 条）", "", ""))
            # 每条提问带上结果：agent 在下一次提问前的最后一条回复 + 改过的文件 / 提交（不然只能写出「我让它做了什么」）
            for t in [t for t in turns(sorted(items, key=_order)) if t["prompt"]][:SESSION_PROMPTS]:
                parts.append(("  - 我：" + _flat(t["prompt"]["text"])[:SESSION_PROMPT_CHARS], "", ""))
                if t["result"]:
                    parts.append(("    → 结果：", _flat(t["result"]["text"])[:SESSION_RESULT_CHARS], ""))
                if t["actions"]:
                    parts.append(("    → 动作：" + actions_text(t["actions"])[:SESSION_RESULT_CHARS], "", ""))

    def assemble(limit: int | None) -> str:
        return "\n".join(head + (body[:limit] if limit else body) + tail for head, body, tail in parts).strip()

    m.text = assemble(None)
    if len(m.text) > max_chars:
        m.text = assemble(TRIMMED_TEXT)
    return m


def cite(row) -> str:
    return (f"〔{SOURCE_LABELS.get(row['source'], row['source'])} · {row['conv_name']} · "
            f"{row.get('actor_name') or '未知'} · {local_time(row['ts'])} · id={row['source']}:{row['id']}〕")


def expand(text: str, ids: dict) -> str:
    """把模型输出里的 e12 / [e12] / s3 换成出处；不认识的编号原样保留。"""
    return REF.sub(lambda mt: cite(ids[mt.group(1)]) if mt.group(1) in ids else mt.group(0), text or "")


CITATION = re.compile(r"〔[^〔〕]*· id=[^〔〕]+〕")
SHORT_REF = re.compile(r"\[?\b(r\d+)\b\]?")


def shorten(text: str) -> tuple[str, dict]:
    """把已展开的长出处换成 [r1]、[r2]…，交给大模型时省输入、也省它复述出处的输出（日报、ticket 页面用）。"""
    refs: dict[str, str] = {}
    back: dict[str, str] = {}

    def sub(m):
        c = m.group(0)
        if c not in back:
            back[c] = f"r{len(back) + 1}"
            refs[back[c]] = c
        return f"[{back[c]}]"

    return CITATION.sub(sub, text or ""), refs


def restore(text: str, refs: dict) -> str:
    return SHORT_REF.sub(lambda m: refs[m.group(1)] if m.group(1) in refs else m.group(0), text or "")


CITATION_ID = re.compile(r"· id=([a-z-]+):([^〔〕]+)〕$")
IDENTITY_RULE = ("人名照抄输入里的写法。「我」只指「出处的发送人」里标成「我」的人；"
                 "不认识的昵称不要猜是谁，更不能改写成「我」，转述时也不要把别人原话里的「我」「你们」带过来。")


def senders(refs: dict, db) -> str:
    """shorten 把出处换成 [r1] 时，出处里的发送人也一起没了，下游大模型只能猜「谁做的」，
    曾把群里一个陌生 QQ 昵称写成「我」。这里补一张编号 → 发送人的对照表，「我」以库里的 is_me 为准。"""
    lines = []
    for ref, c in refs.items():
        m = CITATION_ID.search(c)
        row = db.execute("select * from events where source=? and id=?", m.groups()).fetchone() if m else None
        if row is not None:
            lines.append(f"- {ref}：{_actor(dict(row), db)}")
    return "\n\n## 出处的发送人（「我」以这里为准）\n" + "\n".join(lines) if lines else ""
