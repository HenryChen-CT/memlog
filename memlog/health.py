import json
import time
from datetime import datetime, timezone

from memlog import paths, settings
from memlog.notify import notify as system_notify
from memlog.plugin import Manifest
from memlog.store import Store

ALERT_COOLDOWN = 3600
ALERT_LOG_SIZE = 50
CRASH_WINDOW, CRASH_LIMIT = 600, 5


def _age(ts: str | None) -> float:
    if not ts:
        return float("inf")
    return (datetime.now(timezone.utc) - datetime.fromisoformat(ts)).total_seconds()


def active_error(r: dict) -> str | None:
    """还没恢复的错误：错误发生在最近一次成功之后才算。成功之后旧错误不再显示（status 一直挂着
    「timeout after 900s」其实早就好了，2026-10-23）。"""
    err, err_at, ok = r.get("last_error"), r.get("last_error_at"), r.get("last_ok")
    if not err:
        return None
    if ok and err_at and err_at <= ok:         # 不知道错误什么时候发生的，宁可照常显示
        return None
    return err


class Health:
    def __init__(self, store: Store, manifests: list[Manifest], notify=system_notify):
        self.store, self.manifests, self._notify = store, {m.name: m for m in manifests}, notify
        self.last_sent: dict[str, float] = {}

    def alert(self, key: str, message: str) -> None:
        if time.time() - self.last_sent.get(key, 0) < ALERT_COOLDOWN:
            return
        self.last_sent[key] = time.time()
        if settings.load()["notifications"]:       # 菜单栏关掉通知后只记录，不弹
            self._notify("memlog", message)
        self._log_alert(key, message)

    def _log_alert(self, key: str, message: str) -> None:
        """菜单栏「最近提醒」读这个文件；系统通知点掉之后还能回看。只保留最近 ALERT_LOG_SIZE 条。"""
        f = paths.state_dir() / "alerts.jsonl"
        f.parent.mkdir(parents=True, exist_ok=True)
        lines = f.read_text(encoding="utf-8").splitlines() if f.exists() else []
        lines.append(json.dumps({"ts": datetime.now(timezone.utc).isoformat(), "key": key, "message": message},
                                ensure_ascii=False))
        f.write_text("\n".join(lines[-ALERT_LOG_SIZE:]) + "\n", encoding="utf-8")

    def evaluate(self, paused: bool = False, woke_recently: bool = False) -> None:
        """woke_recently：刚睡醒（memlog/wake.py）。睡着时各源本来就采不了，醒来后给一段时间追上，
        这段时间不报「没有成功」；崩溃提醒照报。"""
        if paused:                                # 暂停期间各源本来就不采集，不报「停了」
            return
        rows = {r["plugin"]: r for r in self.store.health()}
        disabled = set(settings.load()["disabled_sources"])
        for name, m in self.manifests.items():
            if name in disabled:                  # 用户在菜单栏停用的源，不报「停了」
                continue
            r = rows.get(name, {})
            age = _age(r.get("last_heartbeat") if m.kind == "stream" else r.get("last_ok"))
            if age > m.stale_after and not woke_recently:
                minutes = "从未成功" if age == float("inf") else f"已 {int(age // 60)} 分钟没有成功"
                detail = f"（最近错误：{active_error(r)}）" if active_error(r) else ""
                self.alert(f"{name}:stale", f"{name} 采集{minutes}{detail}")
            restarts = [t for t in json.loads(r.get("restarts") or "[]") if time.time() - t < CRASH_WINDOW]
            if len(restarts) >= CRASH_LIMIT:
                self.alert(f"{name}:crash", f"{name} 插件 10 分钟内崩溃了 {len(restarts)} 次")

    def write_status_json(self, paused: dict | None) -> None:
        """菜单栏程序读的状态文件（每次整理周期写一次）。"""
        today = datetime.now(timezone.utc).replace(hour=0, minute=0, second=0, microsecond=0).isoformat()
        rows = {r["plugin"]: r for r in self.store.health()}
        disabled = set(settings.load()["disabled_sources"])
        sources = []
        for name, m in self.manifests.items():
            r = rows.get(name, {})
            last = r.get("last_heartbeat") if m.kind == "stream" else r.get("last_ok")
            enabled = name not in disabled
            sources.append({"name": name, "ok": not enabled or _age(last) <= m.stale_after, "last": last,
                            "today": self.store.count_since(name, today), "error": active_error(r),
                            "enabled": enabled})
        from memlog.people import pending_count
        data = {"updated": datetime.now(timezone.utc).isoformat(), "paused": paused, "sources": sources,
                "pending_people": pending_count(self.store.db)}       # 菜单栏显示「N 个账号待确认是谁」
        f = paths.state_dir() / "status.json"
        f.parent.mkdir(parents=True, exist_ok=True)
        tmp = f.with_suffix(".tmp")
        tmp.write_text(json.dumps(data, ensure_ascii=False), encoding="utf-8")
        tmp.replace(f)

    def write_status_page(self) -> None:
        today = datetime.now(timezone.utc).replace(hour=0, minute=0, second=0, microsecond=0).isoformat()
        rows = {r["plugin"]: r for r in self.store.health()}
        lines = ["# memlog 状态", "", f"更新于 {datetime.now().strftime('%Y-%m-%d %H:%M')}", "",
                 "| 源 | 最近成功 / 心跳 | 最近事件 | 今日新增 | 最近错误 |", "|---|---|---|---|---|"]
        disabled = set(settings.load()["disabled_sources"])
        for name, m in self.manifests.items():
            r = rows.get(name, {})
            ok = r.get("last_heartbeat") if m.kind == "stream" else r.get("last_ok")
            label = f"{name}（已停用）" if name in disabled else name
            lines.append(f"| {label} | {_fmt(ok)} | {_fmt(r.get('last_event'))} | "
                         f"{self.store.count_since(name, today)} | {(active_error(r) or '')[:60]} |")
        f = paths.vault_memlog_dir() / "状态.md"
        f.parent.mkdir(parents=True, exist_ok=True)
        f.write_text("\n".join(lines) + "\n")


def _fmt(ts):
    if not ts:
        return "—"
    return datetime.fromisoformat(ts).astimezone().strftime("%m-%d %H:%M")
