"""用户对某条结果 / 总结的判断（借鉴 deja：结果上带用户后来的判断，agent 照着做）。

机器总结会写错（比如把做完的事写成待办），原文也会过时。用户说「这条错了」「这条有用」时，agent 调 MCP 的
mark_result 记下来；之后：
- 检索结果带上标记，标错的排到最后、标有用的排前面；
- get_context 打开它时先显示标记；
- 标错的小时摘要不再进日报素材，标错的消息不进主动注入。

target 用检索结果里的 id：summary:hour:2026-10-22T17 / qqdb:c-… / slack:… / claude-session:… / session:…
"""
from datetime import datetime, timezone

SCHEMA = """
create table if not exists judgements(
  target text primary key, verdict text not null, note text, updated_at text not null);
"""
VERDICTS = {"wrong": "有误", "useful": "有用"}


def ensure_judgements(db) -> None:
    db.executescript(SCHEMA)
    db.commit()


def mark(db, target: str, verdict: str, note: str | None = None) -> None:
    """verdict：wrong / useful；clear 表示撤销。"""
    ensure_judgements(db)
    if verdict == "clear":
        db.execute("delete from judgements where target = ?", (target,))
    elif verdict in VERDICTS:
        db.execute("insert into judgements values (?,?,?,?) on conflict(target) do update set "
                   "verdict=excluded.verdict, note=excluded.note, updated_at=excluded.updated_at",
                   (target, verdict, (note or "").strip() or None, datetime.now(timezone.utc).isoformat()))
    else:
        raise ValueError(f"verdict 只能是 wrong / useful / clear，收到 {verdict!r}")
    db.commit()


def _exists(db) -> bool:
    """读的时候不建表：hook 用只读连接打开库，建表会失败（2026-10-23 测试抓到）。"""
    return db.execute("select 1 from sqlite_master where name='judgements'").fetchone() is not None


def lookup(db, targets) -> dict[str, dict]:
    targets = [t for t in targets if t]
    if not targets or not _exists(db):
        return {}
    rows = db.execute(f"select * from judgements where target in ({','.join('?' * len(targets))})", targets)
    return {r["target"]: {"verdict": r["verdict"], "note": r["note"]} for r in rows}


def label(j: dict | None) -> str:
    if not j:
        return ""
    return f"〔用户标记{VERDICTS[j['verdict']]}{'：' + j['note'] if j.get('note') else ''}〕"


def wrong_targets(db, prefix: str) -> set[str]:
    if not _exists(db):
        return set()
    return {r[0] for r in db.execute("select target from judgements where verdict='wrong' and target like ?",
                                     (prefix + "%",))}
