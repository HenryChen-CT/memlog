"""总结模型对比（议题 6）：同一天每个小时各模型跑一遍，并排写进报告；只读，不写库。

费用不在这里估算（价格会变），以 GCP 账单为准；报告只给 token 用量。
"""
from datetime import datetime, timedelta

from memlog import paths
from memlog.hourly import SYSTEM, hour_bounds
from memlog.llm import LLMError, complete_json
from memlog.material import expand, render


def _rows(db, start, end):
    return [dict(r) for r in db.execute("select * from events where ts>=? and ts<? order by ts, rowid",
                                        (start, end))]


def compare_day(store, llms: dict, day: str):
    lines = [f"# 模型对比 {day}", "",
             "逐小时并排，请对照原文判断：①QQ / 微信消息归属到哪个 ticket 是否正确 ②摘要有没有漏、有没有编。", ""]
    usage = {name: [0, 0] for name in llms}
    base = datetime.strptime(day, "%Y-%m-%d").astimezone()
    for h in range(24):
        key = (base + timedelta(hours=h)).strftime("%Y-%m-%dT%H")
        start, end = hour_bounds(key)
        rows = _rows(store.db, start, end)
        if not rows:
            continue
        material = render(rows, period_start=start)
        lines += [f"## {key[11:]}:00（{len(rows)} 条）", ""]
        for name, llm in llms.items():
            lines.append(f"### {name}")
            try:
                data, reply = complete_json(llm, SYSTEM, material.text)
            except LLMError as e:
                lines += [f"失败：{e}", ""]
                continue
            usage[name][0] += reply.input_tokens
            usage[name][1] += reply.output_tokens
            lines += [expand(str(data.get("summary") or ""), material.ids), "", "归属推断："]
            segs = [s for s in data.get("segments") or [] if s.get("ticket")]
            for seg in segs:
                refs = expand(" ".join(f"[{i}]" for i in seg.get("ids") or []), material.ids)
                lines.append(f"- {seg['ticket']}：{refs}（{seg.get('reason') or '无理由'}）")
            if not segs:
                lines.append("- （无）")
            lines.append("")
    lines += ["## 用量", "", "| 模型 | 输入 token | 输出 token |", "|---|---|---|"]
    lines += [f"| {name} | {i} | {o} |" for name, (i, o) in usage.items()]
    f = paths.vault_memlog_dir() / "评测" / f"模型对比-{day}.md"
    f.parent.mkdir(parents=True, exist_ok=True)
    f.write_text("\n".join(lines) + "\n")
    return f
