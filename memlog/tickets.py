"""ticket 页面：Jira 状态 → 当前结论 / 未决 → 按天时间线；推断的归属可在页面上纠正（议题 3、8）。"""
import json
import re
from datetime import datetime

from memlog import paths
from memlog.daily import day_bounds
from memlog.hourly import ensure_attributions
from memlog.llm import complete_json
from memlog.material import IDENTITY_RULE, cite, restore, senders, shorten
from memlog.summaries import get_summary, save_summary
from memlog.vaultfile import write_managed

SYSTEM = """你在维护一个 ticket 的进展页面。输入是上一版的「当前结论」「未决问题」，以及今天新增的时间线（每条带 [r1] 这样的出处编号）。

要求：根据今天的新内容更新当前结论和未决问题；已经解决的未决问题移到结论里。每句话后面带上对应的出处编号（原样写 [r3] 这种形式），不要编造。
""" + IDENTITY_RULE + """
只输出一个 JSON 对象：{"conclusion": "Markdown", "open": "Markdown，没有就写「无」"}"""
CORRECTION_RE = re.compile(r"^- \[[xX]\] 不属于这个 ticket.*<!-- attr:(\w+):(.+):([A-Z][A-Z0-9]*-\d+) -->\s*$")


def _flat(text: str, n: int = 200) -> str:
    return " ".join((text or "").split())[:n]


def _direct_rows(db, key, start, end) -> list[dict]:
    """直接提到的，加上同 thread 的（议题 3 thread 继承）。"""
    rows = [dict(r) for r in db.execute(
        "select * from events where ts>=? and ts<? and source != 'jira' and (refs like ? or conv_id=?) "
        "order by ts", (start, end, f'%"{key}"%', key))]
    threads = {(r["source"], r["thread_id"]) for r in rows if r["thread_id"] and r["source"] != "claude-session"}
    seen = {(r["source"], r["id"]) for r in rows}
    for source, tid in threads:
        for r in db.execute("select * from events where source=? and thread_id=? and ts>=? and ts<?",
                            (source, tid, start, end)):
            if (r["source"], r["id"]) not in seen:
                rows.append(dict(r))
                seen.add((r["source"], r["id"]))
    return sorted(rows, key=lambda r: r["ts"])


def _inferred_rows(db, key, day) -> list[dict]:
    ensure_attributions(db)
    return [dict(r) for r in db.execute(
        "select e.*, a.reason as attr_reason from attributions a join events e on e.source=a.source "
        "and e.id=a.id where a.ticket=? and a.status='inferred' and a.period_key like ? order by e.ts",
        (key, f"{day}T%"))]


def tickets_for_day(db, day: str) -> list[str]:
    start, end = day_bounds(day)
    keys = set()
    for (refs,) in db.execute("select refs from events where ts>=? and ts<? and refs != '[]'", (start, end)):
        keys |= set(json.loads(refs))
    ensure_attributions(db)
    keys |= {r[0] for r in db.execute("select distinct ticket from attributions where status='inferred' "
                                      "and period_key like ?", (f"{day}T%",))}
    return sorted(keys)


def _timeline(db, key, day) -> str:
    start, end = day_bounds(day)
    lines, sessions = [], {}
    for r in _direct_rows(db, key, start, end):
        if r["source"] == "claude-session":
            sessions.setdefault(r["conv_id"], []).append(r)
        else:
            lines.append(f"- {cite(r)} {_flat(r['text'])}")
    for r in _inferred_rows(db, key, day):
        lines.append(f"- [ ] 不属于这个 ticket — {cite(r)} {_flat(r['text'])}"
                     f"（推断：{r['attr_reason'] or '无理由'}）<!-- attr:{r['source']}:{r['id']}:{key} -->")
    for items in sessions.values():
        lines.append(f"- agent session：{items[0]['conv_name']}（{len(items)} 条）")
    for r in db.execute("select * from events where source='jira' and conv_id=? and ts>=? and ts<? order by ts",
                        (key, start, end)):
        lines.append(f"- {cite(dict(r))} {_flat(r['text'])}")
    return f"### {day}\n\n" + ("\n".join(lines) or "（无）")


def _section(body: str, title: str) -> str:
    m = re.search(rf"^## {title}\n\n(.*?)(?=^## |\Z)", body or "", re.S | re.M)
    return m.group(1).strip() if m else ""


def _jira():
    from memlog.jira_client import JiraClient
    return JiraClient(timeout=5.0)


def update_ticket(store, llm, key: str, day: str, jira=None) -> str:
    db = store.db
    old = get_summary(db, f"ticket:{key}")
    old_body = old["body"] if old else ""
    today = _timeline(db, key, day)
    previous = (f"## 当前结论\n\n{_section(old_body, '当前结论') or '（无）'}\n\n"
                f"## 未决问题\n\n{_section(old_body, '未决问题') or '（无）'}")
    prompt, refs = shorten(f"ticket：{key}\n\n上一版：\n{previous}\n\n今天（{day}）：\n{today}")
    data, _ = complete_json(llm, SYSTEM, prompt + senders(refs, db))
    conclusion = restore(str(data.get("conclusion") or ""), refs).strip() or "（无）"
    open_ = restore(str(data.get("open") or ""), refs).strip() or "无"

    try:
        issue = (jira or _jira()).issue(key)
        head = f"# {key} {issue.get('title') or ''}".rstrip()
        meta = f"> Jira：{issue.get('status') or '?'}"
        if issue.get("assignee"):
            meta += f" · assignee {issue['assignee']}"
    except Exception as e:                           # 网络问题不影响其余内容
        head, meta = f"# {key}", f"> Jira 查询失败（{type(e).__name__}）"
    meta += f" · 更新于 {datetime.now().strftime('%m-%d %H:%M')}（机器生成，结论请点出处核对原文）"

    timeline = old_body.split("## 时间线", 1)[1].strip() if "## 时间线" in old_body else ""
    if f"### {day}\n" not in timeline + "\n":       # 同一天重跑不重复加
        timeline = (timeline + "\n\n" + today).strip()
    content = (f"{head}\n\n{meta}\n\n## 当前结论\n\n{conclusion}\n\n## 未决问题\n\n{open_}\n\n"
               f"## 时间线\n\n{timeline}\n")
    start, end = day_bounds(day)
    save_summary(db, "ticket", key, head.removeprefix("# "), content, period_start=start, period_end=end)
    append = f"{today}\n\n#### {day} 更新的结论\n\n{conclusion}\n\n#### 未决\n\n{open_}"
    return write_managed(paths.vault() / "tickets" / f"{key}.md", content, kind="ticket", key=key, db=db,
                         append=append)


def scan_corrections(db) -> int:
    """ticket 页面上勾了「不属于这个 ticket」的推断归属，标成 rejected（之后的小时摘要会带上纠正）。"""
    ensure_attributions(db)
    n = 0
    folder = paths.vault() / "tickets"
    for f in folder.glob("*.md") if folder.exists() else []:
        for line in f.read_text().splitlines():
            m = CORRECTION_RE.match(line.strip())
            if m:
                n += db.execute("update attributions set status='rejected' where source=? and id=? "
                                "and ticket=? and status='inferred'", (m[1], m[2], m[3])).rowcount
    db.commit()
    return n
