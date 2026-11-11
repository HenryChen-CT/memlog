"""普通话题的页面（计划 Task 8）：当前结论 / 未决问题 / 按天时间线，写在 vault 的 topics/ 下。

ticket 话题仍由 tickets.py 写 tickets/<KEY>.md；这里只管小时摘要建的普通话题（id 以 t- 开头）。
- 纠正：页面上勾「不属于这个话题」→ topic_events 标成 rejected，之后的小时摘要提示词会带上这条纠正；
- 归档：30 天没有新归属的话题标成 archived，仍可 get_topic，不再出现在小时摘要的近期话题里。
"""
import re
from datetime import datetime, timedelta, timezone

from memlog import paths
from memlog.daily import day_bounds
from memlog.llm import complete_json
from memlog.material import IDENTITY_RULE, cite, restore, senders, shorten
from memlog.summaries import get_summary, save_summary
from memlog.topics import ensure_topics, get_topic_row, reject
from memlog.vaultfile import write_managed

SYSTEM = """你在维护一件事（话题）的进展页面。输入是话题标题、上一版的「当前结论」「未决问题」，以及今天新增的时间线（每条带 [r1] 这样的出处编号）。

要求：根据今天的新内容更新当前结论和未决问题；已经解决的未决问题移到结论里。每句话后面带上对应的出处编号（原样写 [r3] 这种形式），不要编造。
""" + IDENTITY_RULE + """
只输出一个 JSON 对象：{"conclusion": "Markdown", "open": "Markdown，没有就写「无」"}"""
CORRECTION_RE = re.compile(r"^- \[[xX]\] 不属于这个话题.*<!-- topic:(t-[0-9a-f]+):(\w[\w-]*):(.+) -->\s*$")
ARCHIVE_AFTER_DAYS = 30


def _flat(text: str, n: int = 200) -> str:
    return " ".join((text or "").split())[:n]


def _section(body: str, title: str) -> str:
    m = re.search(rf"^## {title}\n\n(.*?)(?=^## |\Z)", body or "", re.S | re.M)
    return m.group(1).strip() if m else ""


def slug(title: str, tid: str) -> str:
    clean = re.sub(r"[\\/:*?\"<>|#\n]+", " ", title).strip()[:40] or tid
    return f"{clean} ({tid})"


def topics_for_day(db, day: str) -> list[str]:
    ensure_topics(db)
    start, end = day_bounds(day)
    return [r[0] for r in db.execute(
        "select distinct x.topic_id from topic_events x join topics t on t.id=x.topic_id "
        "join events e on e.source=x.source and e.id=x.id "
        "where t.kind='topic' and x.status='ok' and e.ts>=? and e.ts<?", (start, end))]


def _timeline(db, tid: str, day: str) -> str:
    start, end = day_bounds(day)
    lines = []
    for r in db.execute("select e.*, x.how, x.reason from topic_events x join events e "
                        "on e.source=x.source and e.id=x.id where x.topic_id=? and x.status='ok' "
                        "and e.ts>=? and e.ts<? order by e.ts", (tid, start, end)):
        r = dict(r)
        if r["how"] == "inferred":
            lines.append(f"- [ ] 不属于这个话题 — {cite(r)} {_flat(r['text'])}"
                         f"（推断：{r['reason'] or '无理由'}）<!-- topic:{tid}:{r['source']}:{r['id']} -->")
        else:
            lines.append(f"- {cite(r)} {_flat(r['text'])}")
    return f"### {day}\n\n" + ("\n".join(lines) or "（无）")


def update_topic(store, llm, tid: str, day: str) -> str:
    db = store.db
    topic = get_topic_row(db, tid)
    old = get_summary(db, f"topic:{tid}")
    old_body = old["body"] if old else ""
    today = _timeline(db, tid, day)
    previous = (f"## 当前结论\n\n{_section(old_body, '当前结论') or '（无）'}\n\n"
                f"## 未决问题\n\n{_section(old_body, '未决问题') or '（无）'}")
    prompt, refs = shorten(f"话题：{topic['title']}\n\n上一版：\n{previous}\n\n今天（{day}）：\n{today}")
    data, _ = complete_json(llm, SYSTEM, prompt + senders(refs, db))
    conclusion = restore(str(data.get("conclusion") or ""), refs).strip() or "（无）"
    open_ = restore(str(data.get("open") or ""), refs).strip() or "无"
    head = f"# {topic['title']}"
    meta = (f"> 话题 {tid} · get_topic(\"{topic['title']}\") · 更新于 {datetime.now().strftime('%m-%d %H:%M')}"
            "（机器生成，结论请点出处核对原文）")
    timeline = old_body.split("## 时间线", 1)[1].strip() if "## 时间线" in old_body else ""
    if f"### {day}\n" not in timeline + "\n":       # 同一天重跑不重复加
        timeline = (timeline + "\n\n" + today).strip()
    content = (f"{head}\n\n{meta}\n\n## 当前结论\n\n{conclusion}\n\n## 未决问题\n\n{open_}\n\n"
               f"## 时间线\n\n{timeline}\n")
    start, end = day_bounds(day)
    save_summary(db, "topic", tid, topic["title"], content, period_start=start, period_end=end)
    append = f"{today}\n\n#### {day} 更新的结论\n\n{conclusion}\n\n#### 未决\n\n{open_}"
    return write_managed(paths.vault() / "topics" / f"{slug(topic['title'], tid)}.md", content,
                         kind="topic", key=tid, db=db, append=append)


def scan_topic_corrections(db) -> int:
    """话题页上勾了「不属于这个话题」的归属标成 rejected。"""
    n = 0
    folder = paths.vault() / "topics"
    for f in folder.glob("*.md") if folder.exists() else []:
        for line in f.read_text().splitlines():
            m = CORRECTION_RE.match(line.strip())
            if m:
                reject(db, m[1], m[2], m[3])
                n += 1
    return n


def archive_stale(db, now: datetime | None = None) -> int:
    ensure_topics(db)
    cutoff = ((now or datetime.now(timezone.utc)) - timedelta(days=ARCHIVE_AFTER_DAYS)).isoformat()
    n = db.execute("update topics set status='archived' where kind='topic' and status='active' "
                   "and coalesce(last_event_ts, updated_at) < ?", (cutoff,)).rowcount
    db.commit()
    return n
