import threading
from datetime import datetime, timezone

from memlog import paths
from memlog.events import Event
from memlog.llm import FakeLLM, LLMError
from memlog.store import Store
from memlog.summarizer import Summarizer

import pytest


@pytest.fixture(autouse=True)
def _summary_on(memlog_env):
    # 开源版默认关掉云端归类；这里测的是打开后的行为
    from memlog import settings
    settings.set_value("summary_enabled", True)

HOUR = {"summary": "- hi [e1]", "segments": [], "replied": []}
CFG = {"summary": {"model": "x", "daily_at": "07:30", "max_hours_per_tick": 3}}


def ev(id, ts):
    return Event(id=id, source="slack", conversation={"id": "c", "name": "c", "kind": "private"}, ts=ts,
                 actor={"id": "x", "name": "x"}, text="hi")


def at(s):
    return datetime.fromisoformat(s)


def make(s, llm, alerts=None):
    return Summarizer(s, llm, alert=lambda k, m: (alerts if alerts is not None else []).append(k), cfg=CFG)


def test_first_run_starts_from_current_hour(memlog_env, local_tz):
    s = Store()
    make(s, FakeLLM([])).tick(now=at("2026-10-20T02:30:00+00:00"))
    assert s.get_cursor("summarizer")["floor"] == "2026-10-20T02:00:00+00:00"


def test_processes_finished_hours_only(memlog_env, local_tz):
    s = Store()
    s.set_cursor("summarizer", {"floor": "2026-10-20T00:00:00+00:00", "hour": None, "day": None})
    s.upsert(ev("a", "2026-10-20T00:10:00+00:00"))
    s.upsert(ev("b", "2026-10-20T01:10:00+00:00"))
    llm = FakeLLM([HOUR, HOUR])
    make(s, llm).tick(now=at("2026-10-20T02:06:00+00:00"))
    # 本地 10:06：08 点、09 点都结束超过 5 分钟了；10 点还没结束
    assert s.get_cursor("summarizer")["hour"] == "2026-10-20T09"
    assert len(llm.calls) == 2


def test_at_most_n_hours_per_tick(memlog_env, local_tz):
    s = Store()
    s.set_cursor("summarizer", {"floor": "2026-10-20T00:00:00+00:00", "hour": None, "day": None})
    make(s, FakeLLM([])).tick(now=at("2026-10-20T12:00:00+00:00"))
    assert s.get_cursor("summarizer")["hour"] == "2026-10-20T10"     # 08、09、10 三个小时


def test_daily_after_daily_at(memlog_env, local_tz):
    s = Store()
    s.set_cursor("summarizer", {"floor": "2026-10-19T00:00:00+00:00", "hour": "2026-10-20T23", "day": None})
    sm = make(s, FakeLLM([]))                         # 当天没有小时摘要，日报不调大模型
    sm.tick(now=at("2026-10-20T23:20:00+00:00"))      # 本地 07:20，还没到点
    assert s.get_cursor("summarizer")["day"] is None
    sm.tick(now=at("2026-10-20T23:40:00+00:00"))      # 本地 07:40
    assert s.get_cursor("summarizer")["day"] == "2026-10-20"
    assert not (paths.vault() / "Journal/2026-10-20.md").exists()   # 2026-11-02 起不再生成日报


def test_daily_waits_for_the_last_hour(memlog_env, local_tz):
    s = Store()
    s.set_cursor("summarizer", {"floor": "2026-10-19T00:00:00+00:00", "hour": "2026-10-20T20", "day": None})
    make(s, FakeLLM([])).tick(now=at("2026-10-20T23:40:00+00:00"))
    cur = s.get_cursor("summarizer")
    assert cur["hour"] == "2026-10-20T23" and cur["day"] == "2026-10-20"   # 同一轮先补小时再出日报


def test_day_before_floor_is_skipped(memlog_env, local_tz):
    s = Store()
    s.set_cursor("summarizer", {"floor": "2026-10-21T02:00:00+00:00", "hour": "2026-10-21T10", "day": None})
    make(s, FakeLLM([])).tick(now=at("2026-10-21T02:20:00+00:00"))          # 本地 10-21 10:20
    assert s.get_cursor("summarizer")["day"] is None                        # 起点是今天，昨天不出日报
    assert not (paths.vault() / "Journal/2026-10-20.md").exists()


def test_failures_back_off_and_alert(memlog_env, local_tz):
    s = Store()
    s.set_cursor("summarizer", {"floor": "2026-10-20T00:00:00+00:00", "hour": None, "day": None})
    s.upsert(ev("a", "2026-10-20T00:10:00+00:00"))
    alerts = []
    sm = make(s, FakeLLM([LLMError("down")] * 6), alerts)
    t = at("2026-10-20T03:00:00+00:00")
    for _ in range(3):
        sm.tick(now=t)
        assert sm.next_try > t.timestamp()
        t = datetime.fromtimestamp(sm.next_try, timezone.utc)
    assert sm.failures == 3 and alerts == ["summarizer:vertex"]
    assert s.get_cursor("summarizer")["hour"] is None             # 第一个小时（本地 08 点）就失败，游标不动
    assert any(r["plugin"] == "summarizer" and r["last_error"] for r in s.health())


def test_run_survives_unexpected_errors(memlog_env, local_tz):
    s = Store()
    sm = make(s, FakeLLM([]))
    stop = threading.Event()
    calls = []

    def boom(now=None):
        calls.append(1)
        stop.set()
        raise RuntimeError("bug")

    sm.tick = boom
    sm.run(stop, interval=0.01)
    assert calls and any(r["plugin"] == "summarizer" for r in s.health())


def test_missed_days_are_all_generated(memlog_env, local_tz):
    s = Store()
    s.set_cursor("summarizer", {"floor": "2026-10-18T16:00:00+00:00", "hour": "2026-10-21T10", "day": None})
    make(s, FakeLLM([])).tick(now=at("2026-10-21T02:20:00+00:00"))          # 本地 10-21 10:20
    assert s.get_cursor("summarizer")["day"] == "2026-10-20"
    assert not list((paths.vault() / "Journal").glob("2026-10-*.md"))         # 不再生成日报


def test_summary_switch_off_skips_and_resumes(memlog_env, local_tz):
    from memlog import settings
    s = Store()
    s.set_cursor("summarizer", {"floor": "2026-10-20T00:00:00+00:00", "hour": None, "day": None})
    settings.set_value("summary_enabled", False)
    make(s, FakeLLM([])).tick(now=at("2026-10-20T12:00:00+00:00"))
    assert s.get_cursor("summarizer")["hour"] is None             # 关掉时不总结、不调大模型
    settings.set_value("summary_enabled", True)
    make(s, FakeLLM([])).tick(now=at("2026-10-20T12:00:00+00:00"))
    assert s.get_cursor("summarizer")["hour"] is not None         # 打开后从原位置接着补


def test_daily_time_from_ui_applies_without_restart(memlog_env, local_tz):
    from memlog import settings
    s = Store()
    s.set_cursor("summarizer", {"floor": "2026-10-19T00:00:00+00:00", "hour": "2026-10-20T23", "day": None})
    sm = Summarizer(s, FakeLLM([]), alert=lambda *a: None)       # 不传 cfg：每轮读配置
    settings.set_value("daily_at", "08:00")
    sm.tick(now=at("2026-10-20T23:40:00+00:00"))                  # 本地 07:40，还没到 08:00
    assert s.get_cursor("summarizer")["day"] is None
    settings.set_value("daily_at", "07:30")
    sm.tick(now=at("2026-10-20T23:41:00+00:00"))
    assert s.get_cursor("summarizer")["day"] == "2026-10-20"


def test_model_source_from_ui_applies_without_restart(memlog_env, local_tz):
    # 核心里的归类线程：每轮按当前配置选模型来源；没配好不退出，换了来源不等退避马上用新的
    from memlog import settings
    from memlog.llm import LLMAuthError, LLMError
    s = Store()
    s.set_cursor("summarizer", {"floor": "2026-10-19T00:00:00+00:00", "hour": "2026-10-20T23", "day": None})
    built = []

    def factory():
        provider = settings.load()["llm_provider"]
        built.append(provider)
        if provider == "deepseek":
            raise LLMAuthError("没有 DeepSeek key")
        return FakeLLM([])

    settings.set_value("llm_provider", "deepseek")
    sm = Summarizer(s, None, alert=lambda *a: None, llm_factory=factory)
    sm.tick(now=at("2026-10-21T01:00:00+00:00"))
    assert sm.llm is None and "DeepSeek key" in next(r for r in s.health() if r["plugin"] == "summarizer")["last_error"]
    sm.failures, sm.next_try = 5, 10**12                          # 之前一直失败、退避到很久以后
    settings.set_value("llm_provider", "copilot")
    sm.tick(now=at("2026-10-21T01:01:00+00:00"))
    assert built == ["deepseek", "copilot"] and sm.llm is not None
    sm.tick(now=at("2026-10-21T01:02:00+00:00"))
    assert built == ["deepseek", "copilot"]                       # 配置没变：不重建
