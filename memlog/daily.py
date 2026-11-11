"""日报：概览和讨论交给大模型（基于当天的小时摘要），其余各节按规则生成（议题 1）。"""
import json
from datetime import datetime, timedelta, timezone

from memlog import paths, replies
from memlog.context import SOURCE_LABELS, local_time
from memlog.judgements import wrong_targets
from memlog.llm import complete_json
from memlog.material import IDENTITY_RULE, cite, ensure_digests, restore, senders, shorten
from memlog.session_results import actions_text, all_actions, conclusion
from memlog.summaries import save_summary
from memlog.vaultfile import write_managed

SYSTEM = """你在为用户（下文的「我」）写前一天的工作日报。输入是当天各小时的摘要，每条要点后面有 [r1] 这样的出处编号。

要求：
1. overview：3～5 句，说清当天最重要的几件事。
2. topics：按 ticket 或话题分组，每组写经过、结论、未决问题。同一个 ticket 的内容合到一组，title 以 ticket 号开头。
3. 每句话后面带上对应的出处编号（原样写 [r3] 这种形式）；不要编造输入里没有的内容。
4. """ + IDENTITY_RULE + """
5. 只输出一个 JSON 对象：{"overview": "...", "topics": [{"title": "...", "ticket": "PRJ-1 或 null", "body": "..."}]}"""


def day_bounds(day: str) -> tuple[str, str]:
    start = datetime.strptime(day, "%Y-%m-%d").astimezone()
    return (start.astimezone(timezone.utc).isoformat(),
            (start + timedelta(days=1)).astimezone(timezone.utc).isoformat())


def _flat(text: str, n: int) -> str:
    return " ".join((text or "").split())[:n]


def _coverage(db, start, end) -> str:
    rows = db.execute("select source, count(*) n from events where ts>=? and ts<? group by source "
                      "order by n desc", (start, end)).fetchall()
    parts = [f"{SOURCE_LABELS.get(r['source'], r['source'])} {r['n']} 条" for r in rows]
    return "> 覆盖：" + (" · ".join(parts) or "没有采集到内容") + "。机器生成，重要结论请点出处核对原文。"


def _who_reached_me(db, start, end) -> list[str]:
    groups: dict[str, list] = {}
    for r in replies.candidates(db, since=start):
        if r["ts"] < end:
            groups.setdefault(r["actor_name"] or "未知", []).append(r)
    return [f"- {name}（{len(items)} 次）：{cite(items[0])} {_flat(items[0]['text'], 80)}"
            for name, items in sorted(groups.items(), key=lambda kv: -len(kv[1]))]


def _waiting(db, end) -> list[str]:
    replies.refresh(db, end)        # 窗口从这一天往回算：补跑几天前的日报时不能按今天算（以前会漏）
    return [f"- {cite(r)} {_flat(r['text'], 100)}" for r in replies.pending(db, until=end)]


def _did(db, start, end) -> list[str]:
    lines = []
    sessions: dict[str, list] = {}
    for r in db.execute("select * from events where source='claude-session' and ts>=? and ts<? order by ts",
                        (start, end)):
        sessions.setdefault(r["conv_id"], []).append(r)
    for items in sessions.values():
        asks = "；".join(_flat(r["text"], 40) for r in items if r["is_me"])[:200]
        lines.append(f"- agent session：{items[0]['conv_name']}（{len(items)} 条，"
                     f"{local_time(items[0]['ts'])[6:]}～{local_time(items[-1]['ts'])[6:]}）：{asks}")
        done = actions_text(all_actions(items))          # 提交 / 推送 / 改动是「做完了」的证据
        if done:
            lines.append(f"  - 动作：{done[:300]}")
        final = conclusion(items)
        if final:
            lines.append(f"  - 最后结论：{_flat(final['text'], 160)}")
    for r in db.execute("select * from events where source='jira' and is_me=1 and ts>=? and ts<? order by ts",
                        (start, end)):
        lines.append(f"- Jira：{_flat(r['text'], 120)}")
    return lines


def _late(db, day: str, start: str) -> list[str]:
    """当天各小时消化的、但原始时间早于当天的消息（议题 8 迟到消息）。"""
    ensure_digests(db)
    rows = db.execute(
        "select e.source, e.conv_name, min(e.ts) first, count(*) n from digests g join events e "
        "on e.source=g.source and e.id=g.id where g.period_key like ? and e.ts < ? "
        "group by e.source, e.conv_name order by first", (f"{day}T%", start)).fetchall()
    return [f"- {r['n']} 条 {datetime.fromisoformat(r['first']).astimezone().strftime('%m-%d')} 的消息今天才采到"
            f"（{SOURCE_LABELS.get(r['source'], r['source'])}「{r['conv_name']}」）" for r in rows]


def build_day(store, llm, day: str) -> str:
    db = store.db
    start, end = day_bounds(day)
    wrong = wrong_targets(db, "summary:hour:")                 # 用户标错的小时摘要不进日报素材
    hours = [h for h in db.execute("select key, body from summaries where kind='hour' and key like ? order by key",
                                   (f"{day}T%",)).fetchall() if f"summary:hour:{h['key']}" not in wrong]
    if hours:
        material, refs = shorten("\n\n".join(f"## {h['key'][11:]}:00\n{h['body']}" for h in hours))
        data, _ = complete_json(llm, SYSTEM, f"日期：{day}\n\n{material}{senders(refs, db)}")
        overview = restore(str(data.get("overview") or ""), refs).strip()
        topics = [f"### {t.get('title') or t.get('ticket') or '其他'}\n\n{restore(str(t.get('body') or ''), refs).strip()}"
                  for t in data.get("topics") or []]
    else:
        overview, topics = "当天没有聊天记录。", []

    person_lines: list[str] = []      # 人员对应建议改到 get_todo / list_people（2026-11-05），日报不再列
    waiting = _waiting(db, end)
    sections = [f"# {day} 日报", "", _coverage(db, start, end), "",
                "## 概览", "", overview, "",
                "## 讨论", "", "\n\n".join(topics) or "（无）", "",
                "## 谁找过我", "", "\n".join(_who_reached_me(db, start, end)) or "（无）", "",
                "## 待我回复", "", "\n".join(waiting) or "（无）", "",
                "## 我做了什么", "", "\n".join(_did(db, start, end)) or "（无）", ""]
    late = _late(db, day, start)
    if late:
        sections += ["## 迟到的消息", "", "\n".join(late), ""]
    if person_lines:
        sections += ["## 人员对应待确认", "", "勾上表示确认是同一人；删掉这一行表示不是。", "",
                     "\n".join(person_lines), ""]
    content = "\n".join(sections)

    save_summary(db, "day", day, f"{day} 日报", content, period_start=start, period_end=end)
    append = f"## 更新 {datetime.now().strftime('%H:%M')}\n\n### 待我回复\n\n" + ("\n".join(waiting) or "（无）")
    if person_lines:
        append += "\n\n### 人员对应待确认\n\n" + "\n".join(person_lines)
    mode = write_managed(paths.vault() / "Journal" / f"{day}.md", content, kind="day", key=day, db=db,
                         append=append)
    _remember_listed(day, person_lines)
    return mode


def _listed_file():
    return paths.state_dir() / "people-listed.json"


def _remember_listed(day: str, lines: list[str]) -> None:
    f = _listed_file()
    data = json.loads(f.read_text()) if f.exists() else {}
    data[day] = sorted(line.rsplit("<!-- ", 1)[1].removesuffix(" -->") for line in lines)
    f.parent.mkdir(parents=True, exist_ok=True)
    f.write_text(json.dumps(data, ensure_ascii=False))


def listed_marks(days: list[str]) -> set[str]:
    """这些日报里写过的人员对应标记；用来判断「用户删掉了这一行」。"""
    f = _listed_file()
    data = json.loads(f.read_text()) if f.exists() else {}
    return {m for d in days for m in data.get(d, [])}
