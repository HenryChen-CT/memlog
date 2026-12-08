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
    if settings.explicit("llm_provider"):        # 界面选的模型来源；模型名跟着来源走，换来源时界面会清掉
        cfg["llm"]["provider"] = settings.explicit("llm_provider")
        cfg["llm"]["model"] = settings.explicit("llm_model") or None
    return cfg


KEYCHAIN_ACCOUNT = "memlog"
LLM_KEY_SERVICES = {"deepseek": "memlog-deepseek-key"}       # 来源 → 钥匙串里的 service 名


def llm_key(provider: str) -> str | None:
    """钥匙串里这个来源的 key；没有返回 None。"""
    service = LLM_KEY_SERVICES.get(provider)
    if not service:
        return None
    try:
        out = subprocess.run(["/usr/bin/security", "find-generic-password", "-s", service, "-a", KEYCHAIN_ACCOUNT,
                              "-w"], capture_output=True, text=True, timeout=10)
    except (OSError, subprocess.TimeoutExpired):
        return None
    return out.stdout.strip() or None if out.returncode == 0 else None


def set_llm_key(provider: str, key: str | None) -> None:
    """把 key 写进钥匙串（key 为空 = 删除）。命令从标准输入交给 security，不出现在进程参数里。"""
    service = LLM_KEY_SERVICES[provider]
    subprocess.run(["/usr/bin/security", "delete-generic-password", "-s", service, "-a", KEYCHAIN_ACCOUNT],
                   capture_output=True, text=True, timeout=10)
    if not key:
        return
    if any(c in key for c in "\"'\\\n\r ") or not key.isprintable():
        raise ValueError("key 里有空格、引号或换行，不像一个 API key")
    command = f'add-generic-password -s {service} -a {KEYCHAIN_ACCOUNT} -w "{key}"\n'
    out = subprocess.run(["/usr/bin/security", "-i"], input=command, capture_output=True, text=True, timeout=10)
    if out.returncode != 0 or llm_key(provider) != key:
        raise RuntimeError(f"写钥匙串失败：{(out.stderr or out.stdout).strip()[:200]}")


def deepseek_api_key(cfg: dict | None = None) -> str | None:
    """钥匙串 → DEEPSEEK_API_KEY → config.toml [deepseek] api_key（不建议写在文件里）。"""
    return llm_key("deepseek") or os.environ.get("DEEPSEEK_API_KEY") or (cfg or load()).get("deepseek", {}).get("api_key")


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
