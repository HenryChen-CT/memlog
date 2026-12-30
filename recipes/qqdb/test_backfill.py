import sys
import pytest

pytestmark = pytest.mark.skipif(sys.platform != "darwin", reason="macOS-only plugin")

import importlib.util
import sys
from pathlib import Path

HERE = Path(__file__).parent
sys.path.insert(0, str(HERE))
sys.path.insert(0, str(HERE.parents[1]))
import backfill   # noqa: E402


def test_parse_when_date_is_utc_midnight():
    assert backfill.parse_when("2026-09-01") == 1788220800


def test_parse_when_iso_with_offset():
    from datetime import datetime, timezone
    ts = backfill.parse_when("2026-09-01T08:00:00+08:00")
    assert ts == int(datetime(2026, 9, 1, 0, 0, tzinfo=timezone.utc).timestamp())


def test_initial_start_prefers_progress():
    assert backfill.initial_start(full=True, since_ts=0, progress={"ts": 100, "id": 7},
                                  store_last_ts=9, now=0) == (100, 7)


def test_initial_start_full_then_since_then_gap():
    kwargs = {"progress": None, "now": 1_000_000_000, "gap_days": 30}
    assert backfill.initial_start(full=True, since_ts=None, store_last_ts=5, **kwargs) == (0, 0)
    assert backfill.initial_start(full=False, since_ts=123, store_last_ts=5, **kwargs) == (123, 0)
    # 默认：补「库里已有最新消息」之后
    assert backfill.initial_start(full=False, since_ts=None, store_last_ts=500, **kwargs) == (501, 0)
    # 没有历史：回看 gap_days
    assert backfill.initial_start(full=False, since_ts=None, store_last_ts=None, **kwargs) == \
        (1_000_000_000 - 30 * 86400, 0)
