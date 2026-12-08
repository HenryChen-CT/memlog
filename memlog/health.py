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
PENDING_EVERY = 600        # 待确认账号数多久重算一次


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
        self._pending: tuple[float, int] = (0.0, 0)      # (算的时间, 待确认账号数)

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

    def today_counts(self) -> dict[str, int]:
        """各来源今天新增的条数。状态页和状态文件都要用，整理周期里只数一遍。"""
        today = datetime.now(timezone.utc).replace(hour=0, minute=0, second=0, microsecond=0).isoformat()
        return {name: self.store.count_since(name, today) for name in self.manifests}

    def write_status_json(self, paused: dict | None, counts: dict[str, int] | None = None) -> None:
        """菜单栏程序读的状态文件（每次整理周期写一次）。"""
        counts = self.today_counts() if counts is None else counts
        rows = {r["plugin"]: r for r in self.store.health()}
        disabled = set(settings.load()["disabled_sources"])
        sources = []
        for name, m in self.manifests.items():
            r = rows.get(name, {})
            last = r.get("last_heartbeat") if m.kind == "stream" else r.get("last_ok")
            enabled = name not in disabled
            sources.append({"name": name, "ok": not enabled or _age(last) <= m.stale_after, "last": last,
                            "today": counts.get(name, 0), "error": active_error(r),
                            "enabled": enabled})
        data = {"updated": datetime.now(timezone.utc).isoformat(), "paused": paused, "sources": sources,
                "pending_people": self.pending_people(),              # 菜单栏显示「N 个账号待确认是谁」
                "llm": self.llm_status(rows.get("summarizer", {}))}
        f = paths.state_dir() / "status.json"
        f.parent.mkdir(parents=True, exist_ok=True)
        tmp = f.with_suffix(".tmp")
        tmp.write_text(json.dumps(data, ensure_ascii=False), encoding="utf-8")
        tmp.replace(f)

    def pending_people(self) -> int:
        """待确认的账号数。要把 QQ 的事件过一遍（库的大半），而建议一小时才更新一次：十分钟算一次就够，
        不用每分钟都算。"""
        from memlog import people
        at, n = self._pending
        if time.time() - at >= PENDING_EVERY:
            n = people.pending_count(self.store.db)
            self._pending = (time.time(), n)
        return n

    def llm_status(self, row: dict) -> dict:
        """归类用的模型来源和归类线程的状态，给界面的「设置」页显示。"""
        from memlog.llm import selection
        try:
            provider, model = selection()
        except Exception:
            provider, model = "", ""
        cur = self.store.get_cursor("summarizer") or {}
        behind = None
        if cur.get("hour"):
            try:
                done = datetime.strptime(cur["hour"], "%Y-%m-%dT%H").astimezone()
                behind = max(0, int((datetime.now().astimezone() - done).total_seconds() // 3600) - 1)
            except ValueError:
                pass
        # key 有没有不在这里查（要起一个 security 进程，后台优先级下每分钟一次太贵）：界面打开设置页时自己查
        return {"provider": provider, "model": model,
                "enabled": bool(settings.load()["summary_enabled"]), "last_ok": row.get("last_ok"),
                "error": active_error(row), "hour": cur.get("hour"), "behind_hours": behind}

    def write_status_page(self, counts: dict[str, int] | None = None) -> None:
        """Obsidian 里的状态页。表格内容没变就不写：原来每分钟重写一次（只有「更新于」那行在变），
        Obsidian 跟着每分钟重新读一遍这个文件。"""
        counts = self.today_counts() if counts is None else counts
        rows = {r["plugin"]: r for r in self.store.health()}
        head = ["# memlog 状态", "", f"更新于 {datetime.now().strftime('%Y-%m-%d %H:%M')}", ""]
        lines = ["| 源 | 最近成功 / 心跳 | 最近事件 | 今日新增 | 最近错误 |", "|---|---|---|---|---|"]
        disabled = set(settings.load()["disabled_sources"])
        for name, m in self.manifests.items():
            r = rows.get(name, {})
            ok = r.get("last_heartbeat") if m.kind == "stream" else r.get("last_ok")
            label = f"{name}（已停用）" if name in disabled else name
            lines.append(f"| {label} | {_fmt(ok)} | {_fmt(r.get('last_event'))} | "
                         f"{counts.get(name, 0)} | {(active_error(r) or '')[:60]} |")
        f = paths.vault_memlog_dir() / "状态.md"
        f.parent.mkdir(parents=True, exist_ok=True)
        table = "\n".join(lines) + "\n"
        try:
            if f.read_text().endswith("\n\n" + table):
                return
        except OSError:
            pass
        f.write_text("\n".join(head + lines) + "\n")


def _fmt(ts):
    if not ts:
        return "—"
    return datetime.fromisoformat(ts).astimezone().strftime("%m-%d %H:%M")
