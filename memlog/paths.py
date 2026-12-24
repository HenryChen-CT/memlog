import os
import sys
from pathlib import Path

REPO = Path(__file__).resolve().parent.parent


def _default_home() -> Path:
    if sys.platform == "win32":
        local = os.environ.get("LOCALAPPDATA")
        if local:
            return Path(local) / "memlog"
        return Path.home() / "AppData" / "Local" / "memlog"
    return Path.home() / "Library/Application Support/memlog"


def home() -> Path:
    return Path(os.environ.get("MEMLOG_HOME") or _default_home())


def vault() -> Path:
    return Path(os.environ.get("MEMLOG_VAULT") or Path.home() / "memlog-vault")


def db_path() -> Path:
    return home() / "memlog.db"


def state_dir() -> Path:
    return home() / "state"


def log_dir() -> Path:
    return home() / "logs"


def allow_file(source: str) -> Path:
    return state_dir() / "allow" / f"{source}.json"


def scope_file(source: str) -> Path:
    """下发给插件的范围：{unit_id: "all"|"related"}（只含放行的单元）。"""
    return state_dir() / "scope" / f"{source}.json"


def whitelist_state() -> Path:
    """给菜单栏读的白名单清单：{source: [{id, name, allowed, state, new, events}]}"""
    return state_dir() / "whitelist.json"


def meta_file(plugin: str, key: str) -> Path:
    return state_dir() / "meta" / plugin / f"{key}.json"


def vault_memlog_dir() -> Path:
    return vault() / "memlog"


def ensure_dirs() -> None:
    for d in (home(), state_dir(), log_dir(), state_dir() / "allow", state_dir() / "scope",
              state_dir() / "meta"):
        d.mkdir(parents=True, exist_ok=True)
