"""菜单栏可改的设置：<memlog home>/settings.json，由 `memlog source` / `memlog setting` 写入。

和手写的 config.toml 分开：程序整份重写这个文件，不会弄丢用户在 config.toml 里的注释。
文件里只存改过的项；没改过的用默认值。核心进程每轮重新读，改完不用重启。
"""
import json
import re

from memlog import paths

DEFAULTS = {
    "disabled_sources": ["jira"],   # 停用的数据源：不采集，对应的读取程序也卸载。Jira 要先配凭据，默认停用
    "notifications": True,       # 关掉后不弹系统通知，仍记进「最近提醒」
    "summary_enabled": False,    # 默认关：打开后每小时把聊天原文发给大模型归类；关着不调大模型。打开后从原位置补
    "daily_at": "07:30",         # 每天几点生成前一天的日报（本地时间）
    "default_all_sources": [],   # 这些来源新发现的单元默认「全部」采集（如 agent session）；其余默认不采
    "default_dm_sources": [],    # 这些来源新发现的私聊默认「全部」采集（如 qqdb）；群仍按默认不采
    "mention_anywhere_sources": ["slack"],   # 这些来源里，没勾选的会话中 @我 的那一条也采（拉黑的除外），如 slack
}
DAILY_CHOICES = ("07:00", "07:30", "08:00", "09:00")   # 菜单栏给的几档；命令行可填任意 HH:MM
BOOL_KEYS = {"notifications", "summary_enabled"}
TIME_RE = re.compile(r"^([01]\d|2[0-3]):[0-5]\d$")


def path():
    return paths.home() / "settings.json"


def _raw() -> dict:
    try:
        data = json.loads(path().read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return {}
    return data if isinstance(data, dict) else {}


def load() -> dict:
    out = {k: (list(v) if isinstance(v, list) else v) for k, v in DEFAULTS.items()}
    out.update({k: v for k, v in _raw().items() if k in DEFAULTS})
    return out


def explicit(key: str):
    """用户在界面上改过的值；没改过返回 None（供 config.load 判断要不要覆盖 config.toml）。"""
    return _raw().get(key)


def _write(data: dict) -> None:
    f = path()
    f.parent.mkdir(parents=True, exist_ok=True)
    tmp = f.with_suffix(".tmp")
    tmp.write_text(json.dumps(data, ensure_ascii=False, indent=2), encoding="utf-8")
    tmp.replace(f)


def source_enabled(name: str) -> bool:
    return name not in load()["disabled_sources"]


def set_source(name: str, enabled: bool) -> None:
    data = _raw()
    disabled = [s for s in data.get("disabled_sources", []) if s != name]
    if not enabled:
        disabled.append(name)
    data["disabled_sources"] = sorted(disabled)
    _write(data)


def default_all(source: str) -> bool:
    return source in load()["default_all_sources"]


def set_default_all(source: str, enabled: bool) -> None:
    _set_source_list("default_all_sources", source, enabled)


def default_dm(source: str) -> bool:
    return source in load()["default_dm_sources"]


def set_default_dm(source: str, enabled: bool) -> None:
    _set_source_list("default_dm_sources", source, enabled)


def mention_anywhere(source: str) -> bool:
    return source in load()["mention_anywhere_sources"]


def set_mention_anywhere(source: str, enabled: bool) -> None:
    _set_source_list("mention_anywhere_sources", source, enabled)


def _set_source_list(key: str, source: str, enabled: bool) -> None:
    data = _raw()
    sources = [s for s in data.get(key, []) if s != source]
    if enabled:
        sources.append(source)
    data[key] = sorted(sources)
    _write(data)


def set_value(key: str, value) -> None:
    if key in BOOL_KEYS:
        if isinstance(value, str):
            if value not in ("on", "off", "true", "false"):
                raise ValueError(f"{key} 只能是 on / off")
            value = value in ("on", "true")
        value = bool(value)
    elif key == "daily_at":
        if not isinstance(value, str) or not TIME_RE.match(value):
            raise ValueError("daily_at 要写成 HH:MM，如 07:30")
    else:
        raise ValueError(f"不能在界面上设置 {key}")
    data = _raw()
    data[key] = value
    _write(data)
