"""统一保留期：manifest 里写了 retention_days 的来源，核心每天清理一次过期的原始事件；
同时每天清理一次 Slack 本地图片缓存（90 天 / 500MB 上限，只删本地图片文件，不删库里 OCR 文字）。

第一次清理前用 SQLite backup API 备份一次；每次清理追加一行到 logs/retention.log。
只删原始事件和派生数据（replies 等）。
"""
import importlib.util
import json
import sqlite3
from datetime import datetime, timedelta, timezone

from memlog import paths

STATE = "retention.json"
SLACK_IMAGE_RETENTION_DAYS = 90
SLACK_IMAGE_MAX_BYTES = 500 << 20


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


def _cleanup_slack_images(now: datetime) -> dict[str, int]:
    mod_path = paths.REPO / "plugins" / "slack" / "images.py"
    if not mod_path.is_file():
        mod_path = paths.REPO / "recipes" / "slack" / "images.py"
    if not mod_path.is_file():
        return {"deleted_files": 0, "freed_bytes": 0}
    spec = importlib.util.spec_from_file_location("_memlog_slack_images", mod_path)
    if spec is None or spec.loader is None:
        return {"deleted_files": 0, "freed_bytes": 0}
    mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)
    return mod.cleanup_images(
        paths.state_dir(),
        max_days=SLACK_IMAGE_RETENTION_DAYS,
        max_bytes=SLACK_IMAGE_MAX_BYTES,
        now=now.timestamp(),
    )


def apply_retention(store, manifests, now: datetime | None = None) -> dict[str, int]:
    """返回 {来源: 删除条数}；同一个本地日期只跑一次，没有要清理的来源时返回 {}。"""
    now = now or datetime.now(timezone.utc)
    targets = [m for m in manifests if m.retention_days]
    today = now.astimezone().strftime("%Y-%m-%d")
    f = _state_file()
    state = json.loads(f.read_text(encoding="utf-8")) if f.exists() else {}
    if state.get("last_day") == today:
        return {}
    slack_img_dir = paths.state_dir() / "slack" / "images"
    has_slack_images = slack_img_dir.is_dir()
    if not targets and not has_slack_images:
        return {}
    if targets and not state.get("backed_up"):
        state["backed_up"] = _backup(store)
    out: dict[str, int] = {}
    log = paths.log_dir() / "retention.log"
    log.parent.mkdir(parents=True, exist_ok=True)
    for m in targets:
        before = (now - timedelta(days=m.retention_days)).isoformat()
        n = store.purge_before(m.name, before)
        out[m.name] = n
        with log.open("a", encoding="utf-8") as fh:
            fh.write(json.dumps({"at": now.isoformat(), "source": m.name, "before": before, "deleted": n},
                                ensure_ascii=False) + "\n")
    if has_slack_images:
        img_res = _cleanup_slack_images(now)
        if img_res["deleted_files"] > 0:
            out["slack_images"] = img_res["deleted_files"]
            with log.open("a", encoding="utf-8") as fh:
                fh.write(json.dumps({
                    "at": now.isoformat(), "source": "slack_images",
                    "deleted": img_res["deleted_files"], "freed_bytes": img_res["freed_bytes"],
                }, ensure_ascii=False) + "\n")
    state["last_day"] = today
    f.parent.mkdir(parents=True, exist_ok=True)
    f.write_text(json.dumps(state, ensure_ascii=False), encoding="utf-8")
    return out
