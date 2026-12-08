"""归类调度（议题 9）：每小时归类（hourly.py）、每天归档旧话题，以及用户修改的同步。在核心进程的独立线程里跑。

2026-11-02 起不再生成小时摘要、日报、ticket 页面和话题页面（用户不读，见 docs/decisions.md）；
游标里的 day 只用来每天归档一次旧话题。

游标 cursors['summarizer'] = {"floor": UTC 起点, "hour": 最后处理完的本地小时键, "day": 最后生成的日报日期}。
第一次运行从当前整点开始，不自动回填历史（回填用 memlog summarize --since）。
"""
import threading
from datetime import datetime, timedelta, timezone

from memlog import config, paths, settings
from memlog.hourly import summarize_hour
from memlog.llm import LLMAuthError, LLMError
from memlog.store import now as utc_now
from memlog.tickets import scan_corrections
from memlog.topic_pages import archive_stale, scan_topic_corrections
from memlog.vaultfile import scan_edits

FINISH_GRACE = timedelta(minutes=5)   # 小时结束 5 分钟后再总结，给迟一点入库的消息留时间
ALERT_AFTER = 3


class Summarizer:
    def __init__(self, store, llm, alert, cfg: dict | None = None, jira=None, llm_factory=None):
        self.store, self.llm, self.alert, self.jira = store, llm, alert, jira
        # 给了 llm_factory（核心进程）：每轮按当前配置选模型来源，界面上换来源 / 模型 / key 不用重启
        self.llm_factory = llm_factory
        self._llm_sig = None
        self._fixed_cfg = cfg                     # 传了 cfg（测试 / 回填命令）就固定用它；否则每轮重读
        self.cfg = (cfg or config.load())["summary"]
        self.failures = 0
        self.next_try = 0.0

    def _cursor(self, now: datetime) -> dict:
        cur = self.store.get_cursor("summarizer")
        if not cur:
            floor = now.astimezone().replace(minute=0, second=0, microsecond=0).astimezone(timezone.utc)
            cur = {"floor": floor.isoformat(), "hour": None, "day": None}
            self.store.set_cursor("summarizer", cur)
        return cur

    @staticmethod
    def _next_hour(cur: dict) -> datetime:
        if cur["hour"]:
            return datetime.strptime(cur["hour"], "%Y-%m-%dT%H").astimezone() + timedelta(hours=1)
        return datetime.fromisoformat(cur["floor"]).astimezone().replace(minute=0, second=0, microsecond=0)

    def tick(self, now: datetime | None = None) -> None:
        if not settings.load()["summary_enabled"]:   # 菜单栏关了自动总结：游标不动，打开后接着补
            return
        if self._fixed_cfg is None:                   # 菜单栏改了日报时间，不用重启
            self.cfg = config.load()["summary"]
        now = now or datetime.now(timezone.utc)
        if self.llm_factory is not None and not self._pick_llm():
            return
        if now.timestamp() < self.next_try:
            return
        self.sync_user_changes()
        cur = self._cursor(now)
        try:
            for _ in range(int(self.cfg["max_hours_per_tick"])):
                h = self._next_hour(cur)
                if h + timedelta(hours=1) + FINISH_GRACE > now:
                    break
                key = h.strftime("%Y-%m-%dT%H")
                summarize_hour(self.store, self.llm, key, floor=cur["floor"])
                cur["hour"] = key
                self.store.set_cursor("summarizer", cur)
            self._maybe_daily(cur, now)
        except LLMError as e:
            self.failures += 1
            # 认证失败（VPN 切换）不花 token，退避封顶 5 分钟；其他失败仍封顶 1 小时
            cap = 300 if isinstance(e, LLMAuthError) else 3600
            self.next_try = now.timestamp() + min(60 * 2 ** self.failures, cap)
            if isinstance(e, LLMAuthError):
                self._llm_sig = None              # key 可能换过：下一轮重新取
            self.store.health_update("summarizer", last_error=str(e)[:500], last_error_at=utc_now())
            if self.failures >= ALERT_AFTER:
                self.alert("summarizer:vertex", f"总结调用大模型连续失败 {self.failures} 次：{e}")
            return
        self.failures = 0
        self.store.health_update("summarizer", last_ok=utc_now())

    def _pick_llm(self) -> bool:
        """配置里的模型来源 / 模型变了（或上次没建成）就重建；换了之后不等退避，马上试。建不成返回 False。"""
        from memlog.llm import selection
        sig = selection()
        if sig == self._llm_sig and self.llm is not None:
            return True
        try:
            self.llm = self.llm_factory()
        except LLMError as e:
            self.llm = None
            self.store.health_update("summarizer", last_error=str(e)[:500], last_error_at=utc_now())
            return False
        if self._llm_sig is not None and sig != self._llm_sig:
            self.failures, self.next_try = 0, 0.0
        self._llm_sig = sig
        return True

    def _maybe_daily(self, cur: dict, now: datetime) -> None:
        local = now.astimezone()
        hh, mm = map(int, self.cfg["daily_at"].split(":"))
        if (local.hour, local.minute) < (hh, mm):
            return
        yesterday = (local - timedelta(days=1)).strftime("%Y-%m-%d")
        floor_day = datetime.fromisoformat(cur["floor"]).astimezone().strftime("%Y-%m-%d")
        # 从上次生成的下一天补到昨天（回填、睡眠 / 关机几天后都可能落后不止一天）
        day = floor_day
        if cur.get("day"):
            day = (datetime.strptime(cur["day"], "%Y-%m-%d") + timedelta(days=1)).strftime("%Y-%m-%d")
        while day <= yesterday:
            if not cur["hour"] or cur["hour"] < f"{day}T23":
                return                                # 这一天的小时归类还没补完
            archive_stale(self.store.db)
            cur["day"] = day
            self.store.set_cursor("summarizer", cur)
            day = (datetime.strptime(day, "%Y-%m-%d") + timedelta(days=1)).strftime("%Y-%m-%d")

    def sync_user_changes(self) -> None:
        """用户在 Obsidian 里的修改：改过的总结进检索、归属纠正。人员对应不再走日报勾选（改用 link_person）。"""
        db = self.store.db
        scan_edits(db)
        scan_corrections(db)
        scan_topic_corrections(db)

    def run(self, stopping: threading.Event, interval: float = 60.0) -> None:
        while not stopping.is_set():
            try:
                self.tick()
            except Exception as e:                    # 总结出错不能拖垮核心进程
                self.store.health_update("summarizer", last_error=repr(e)[:500], last_error_at=utc_now())
            stopping.wait(interval)
