"""统一保留期：manifest 里写了 retention_days 的来源，核心每天清理一次过期的原始事件。

第一次清理前用 SQLite backup API 备份一次；每次清理追加一行到 logs/retention.log。
只删原始事件和派生索引（digests / replies / topic_events …），不删总结。
"""
import json
import sqlite3
from datetime import datetime, timedelta, timezone

from memlog import paths

STATE = "retention.json"


def _state_file():
    return paths.state_dir() / STATE


def _backup(store) -> str:
    dest = paths.state_dir() / f"backup-{datetime.now().strftime('%Y%m%d-%H%M%S')}-before-retention.db"
    src, dst = sqlite3.connect(store.path), sqlite3.connect(dest)
    try:
        with dst:
            src.backup(dst)
    finally:
        src.close()
        dst.close()
    return dest.name


def apply_retention(store, manifests, now: datetime | None = None) -> dict[str, int]:
    """返回 {来源: 删除条数}；同一个本地日期只跑一次，没有要清理的来源时返回 {}。"""
    now = now or datetime.now(timezone.utc)
    targets = [m for m in manifests if m.retention_days]
    today = now.astimezone().strftime("%Y-%m-%d")
    f = _state_file()
    state = json.loads(f.read_text()) if f.exists() else {}
    if not targets or state.get("last_day") == today:
        return {}
    if not state.get("backed_up"):
        state["backed_up"] = _backup(store)
    out = {}
    log = paths.log_dir() / "retention.log"
    log.parent.mkdir(parents=True, exist_ok=True)
    for m in targets:
        before = (now - timedelta(days=m.retention_days)).isoformat()
        n = store.purge_before(m.name, before)
        out[m.name] = n
        with log.open("a") as fh:
            fh.write(json.dumps({"at": now.isoformat(), "source": m.name, "before": before, "deleted": n},
                                ensure_ascii=False) + "\n")
    state["last_day"] = today
    f.parent.mkdir(parents=True, exist_ok=True)
    f.write_text(json.dumps(state, ensure_ascii=False))
    return out
