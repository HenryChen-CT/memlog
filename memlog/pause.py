"""暂停标记：state/pause.json。菜单栏程序或 `memlog pause` 写入，核心进程执行。"""
import json
from datetime import datetime, timedelta, timezone

from memlog import paths
from memlog.fsutil import replace_file


def path():
    return paths.state_dir() / "pause.json"


def start(minutes: int | None, now: datetime | None = None) -> dict:
    now = now or datetime.now(timezone.utc)
    data = {"since": now.isoformat(), "until": (now + timedelta(minutes=minutes)).isoformat() if minutes else None}
    path().parent.mkdir(parents=True, exist_ok=True)
    tmp = path().with_suffix(".tmp")
    tmp.write_text(json.dumps(data), encoding="utf-8")
    replace_file(tmp, path())
    return data


def resume() -> None:
    path().unlink(missing_ok=True)


def current(now: datetime | None = None) -> dict | None:
    """正在暂停则返回 {"since", "until"}；没有暂停、文件损坏或已到期返回 None（到期时顺手删掉文件）。"""
    try:
        data = json.loads(path().read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return None
    until = data.get("until")
    if until and datetime.fromisoformat(until) <= (now or datetime.now(timezone.utc)):
        resume()
        return None
    return data
