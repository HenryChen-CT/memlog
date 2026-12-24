"""memlog 配置：<memlog home>/config.toml。"""
import tomllib

from memlog import paths

DEFAULTS = {
    "hook": {
        # 主动注入（hook）不带这些来源的原文。2026-11-03 用户定：录音、QQ 都放开，名单默认为空
        "exclude_sources": [],
    },
    "github": {
        "account": "",
        "repos": [],
        "cache_ttl": 120,
        "timeout": 15,
    },
}


def load() -> dict:
    f = paths.home() / "config.toml"
    # utf-8-sig：Windows 记事本和 PowerShell 5.1 存的 UTF-8 可能带 BOM，tomllib 不认
    raw = tomllib.loads(f.read_text(encoding="utf-8-sig")) if f.exists() else {}
    cfg = {k: dict(v) for k, v in DEFAULTS.items()}
    for k, v in raw.items():
        if isinstance(v, dict):
            cfg.setdefault(k, {}).update(v)
        else:
            cfg[k] = v
    return cfg
