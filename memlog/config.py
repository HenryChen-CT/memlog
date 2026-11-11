"""memlog 配置：<memlog home>/config.toml，加上 Claude Code 的 API key / Vertex 设置。"""
import json
import os
import subprocess
import tomllib
from pathlib import Path

from memlog import paths

DEFAULTS = {
    "llm": {
        "provider": "claude-code",      # claude-code = 经 claude -p 走 API usage；anthropic = 直调 API（有的 key 只放行 Haiku）；vertex
    },
    "summary": {
        "model": "claude-opus-5-5",     # 议题 6：先默认 Opus，M3 Task 6 对比后再定
        "daily_at": "07:30",            # 本地时间；8:30 前生成前一天的日报
        "max_hours_per_tick": 3,        # 每轮最多总结几个小时，回填时不至于长时间占住线程
        "local_only_sources": ["qq", "qqdb", "murmur"],   # 只本地检索：不进小时摘要 / 日报（2026-10-30 用户定）
    },
    "hook": {
        # 主动注入（hook）不带这些来源的原文。和上面的小时摘要名单分开。2026-11-03 用户定：录音、QQ 都放开，名单默认为空
        "exclude_sources": [],
    },
}


def load() -> dict:
    f = paths.home() / "config.toml"
    raw = tomllib.loads(f.read_text()) if f.exists() else {}
    cfg = {k: dict(v) for k, v in DEFAULTS.items()}
    for k, v in raw.items():
        if isinstance(v, dict):
            cfg.setdefault(k, {}).update(v)
        else:
            cfg[k] = v
    from memlog import settings                  # 菜单栏改过的设置优先于 config.toml
    if settings.explicit("daily_at"):
        cfg["summary"]["daily_at"] = settings.explicit("daily_at")
    return cfg


def claude_code_env() -> dict:
    """launchd 起的核心进程没有 Claude Code 的环境变量，直接读它的 settings.json。"""
    try:
        return json.loads((Path.home() / ".claude/settings.json").read_text()).get("env", {})
    except (OSError, json.JSONDecodeError):
        return {}


def vertex_settings(cfg: dict | None = None) -> dict:
    own = (cfg or load()).get("vertex", {})
    env = claude_code_env()

    def pick(key, env_key, default=None):
        return own.get(key) or os.environ.get(env_key) or env.get(env_key) or default

    return {"project": pick("project", "ANTHROPIC_VERTEX_PROJECT_ID"),
            "region": pick("region", "CLOUD_ML_REGION", "global"),
            "credentials": pick("credentials", "GOOGLE_APPLICATION_CREDENTIALS")}


def anthropic_api_key(cfg: dict | None = None) -> str | None:
    """config.toml [anthropic] api_key → ANTHROPIC_API_KEY → Claude Code 登录 API usage 时存进钥匙串的 key。
    读钥匙串而不是抄一份：重新登录换了 key 也能跟上。"""
    own = (cfg or load()).get("anthropic", {})
    key = own.get("api_key") or os.environ.get("ANTHROPIC_API_KEY") or claude_code_env().get("ANTHROPIC_API_KEY")
    if key:
        return key
    try:
        out = subprocess.run(["/usr/bin/security", "find-generic-password", "-s", "Claude Code", "-w"],
                             capture_output=True, text=True, timeout=10)
    except (OSError, subprocess.TimeoutExpired):
        return None
    key = out.stdout.strip()
    return key if out.returncode == 0 and key.startswith("sk-ant-") else None
