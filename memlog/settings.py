"""菜单栏可改的设置：<memlog home>/settings.json，由 `memlog source` / `memlog setting` 写入。

和手写的 config.toml 分开：程序整份重写这个文件，不会弄丢用户在 config.toml 里的注释。
文件里只存改过的项；没改过的用默认值。核心进程每轮重新读，改完不用重启。
"""
import json
import re

from memlog import paths
from memlog.filters import SESSION_SOURCES
from memlog.fsutil import replace_file

# 只有 agent session 和 memlog 绑定：装上就采。其余来源（Slack、Jira、QQ…）都要用户自己打开，
# 不装、不开都不影响别的功能（2026-12-09 用户定）。见 adopt_sources。
BASE_SOURCES = SESSION_SOURCES

QUIET_DEFAULT_START = "22:00"
QUIET_DEFAULT_END = "08:00"
_HHMM_RE = re.compile(r"^([01]?\d|2[0-3]):([0-5]\d)$")

DEFAULTS = {
    "disabled_sources": ["jira"],   # 停用的数据源：不采集，对应的读取程序也卸载。还没跑过 adopt_sources 时的兜底值
    "notifications": True,       # 关掉后不弹系统通知，仍记进「最近提醒」
    "default_all_sources": [],   # 这些来源新发现的单元默认「全部」采集（如 agent session）；其余默认不采
    "default_dm_sources": [],    # 这些来源新发现的私聊默认「全部」采集（如 qqdb）；群仍按默认不采
    "mention_anywhere_sources": ["slack"],   # 这些来源里，没勾选的会话中 @我 的那一条也采（拉黑的除外），如 slack
    "quiet_hours_enabled": False,            # 本地时区休息时间：默认关闭，开启后降频不停止（建议 22:00–08:00）
    "quiet_hours_start": QUIET_DEFAULT_START,
    "quiet_hours_end": QUIET_DEFAULT_END,
}
BOOL_KEYS = {"notifications", "quiet_hours_enabled"}
TIME_KEYS = {"quiet_hours_start", "quiet_hours_end"}


def normalize_hhmm(value: str) -> str:
    """校验并规范化 24 小时制 HH:MM 时间字符串。"""
    if not isinstance(value, str):
        raise ValueError("时间格式应为 HH:MM（如 22:00）")
    m = _HHMM_RE.match(value.strip())
    if not m:
        raise ValueError(f"无效时间 {value!r}，应为 24 小时制 HH:MM（00:00–23:59）")
    return f"{int(m.group(1)):02d}:{int(m.group(2)):02d}"


def quiet_hours() -> dict:
    """读取已校验的休息时间配置；配置文件被手改损坏时安全回退默认值。"""
    loaded = load()
    enabled = bool(loaded.get("quiet_hours_enabled", False))
    try:
        start = normalize_hhmm(str(loaded.get("quiet_hours_start", QUIET_DEFAULT_START)))
    except ValueError:
        start = QUIET_DEFAULT_START
    try:
        end = normalize_hhmm(str(loaded.get("quiet_hours_end", QUIET_DEFAULT_END)))
    except ValueError:
        end = QUIET_DEFAULT_END
    return {"enabled": enabled, "start": start, "end": end}


def set_quiet_hours(enabled: bool | None = None, start: str | None = None,
                    end: str | None = None) -> dict:
    """原子更新休息时间配置，拒绝起止相同的空窗口。"""
    cur = quiet_hours()
    new_enabled = cur["enabled"] if enabled is None else bool(enabled)
    new_start = cur["start"] if start is None else normalize_hhmm(start)
    new_end = cur["end"] if end is None else normalize_hhmm(end)
    if new_start == new_end:
        raise ValueError("休息时间开始与结束不能相同")
    data = _raw()
    data["quiet_hours_enabled"] = new_enabled
    data["quiet_hours_start"] = new_start
    data["quiet_hours_end"] = new_end
    _write(data)
    return {"enabled": new_enabled, "start": new_start, "end": new_end}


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


def _write(data: dict) -> None:
    f = path()
    f.parent.mkdir(parents=True, exist_ok=True)
    tmp = f.with_suffix(".tmp")
    tmp.write_text(json.dumps(data, ensure_ascii=False, indent=2), encoding="utf-8")
    replace_file(tmp, f)


def source_enabled(name: str) -> bool:
    return name not in load()["disabled_sources"]


def set_source(name: str, enabled: bool) -> None:
    data = _raw()
    # 从生效的清单改起：文件里还没有这一项时，默认停用的来源不能因为动了别的来源就被打开
    disabled = [s for s in load()["disabled_sources"] if s != name]
    if not enabled:
        disabled.append(name)
    data["disabled_sources"] = sorted(disabled)
    _write(data)


def adopt_sources(names, worked=()) -> list[str]:
    """没见过的来源默认停用，用户打开才采；只有 BASE_SOURCES 装上就采（并且新发现的目录默认全部采集）。返回这次停用了哪些。

    names 是现有的全部插件，worked 是以前成功采到过的来源。settings.json 的 known_sources 记着处理过哪些，
    所以只在第一次运行、或者以后多出一个插件目录时动 disabled_sources 和 default_all_sources；用户之后开还是关，这里不再管。
    成功采到过的来源保持原样：从旧版本升级上来（还没有 known_sources）时，不替用户关掉正在用的来源。
    """
    data = _raw()
    seen = set(data.get("known_sources") or [])
    fresh = [n for n in names if n not in seen]
    if not fresh and "known_sources" in data:
        return []
    disabled = set(load()["disabled_sources"])
    keep = set(BASE_SOURCES) | set(worked)
    off = sorted(n for n in fresh if n not in keep and n not in disabled)
    data["disabled_sources"] = sorted(disabled | set(off))
    fresh_base = [n for n in fresh if n in BASE_SOURCES]
    if fresh_base:
        default_all_set = set(load()["default_all_sources"])
        data["default_all_sources"] = sorted(default_all_set | set(fresh_base))
    data["known_sources"] = sorted(seen | set(names))
    _write(data)
    return off


def adopt(store, manifests) -> list[str]:
    """adopt_sources 的入口：从健康表里找出成功过的来源。核心启动、doctor、memlog source 都先调它。"""
    worked = {r["plugin"] for r in store.health() if r["last_ok"] or r["last_heartbeat"]}
    return adopt_sources([m.name for m in manifests], worked)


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
    elif key in TIME_KEYS:
        value = normalize_hhmm(value)
        cur = quiet_hours()
        other = cur["end"] if key == "quiet_hours_start" else cur["start"]
        if value == other:
            raise ValueError("休息时间开始与结束不能相同")
    elif key == "quiet_hours":
        if not isinstance(value, str):
            raise ValueError("休息时间应为 HH:MM-HH:MM（如 22:00-08:00）")
        parts = [p.strip() for p in re.split(r"[-–—~]", value.strip(), maxsplit=1)]
        if len(parts) != 2 or not parts[0] or not parts[1]:
            raise ValueError("休息时间应为 HH:MM-HH:MM（如 22:00-08:00）")
        set_quiet_hours(start=parts[0], end=parts[1])
        return
    else:
        raise ValueError(f"不能在界面上设置 {key}")
    data = _raw()
    data[key] = value
    _write(data)
