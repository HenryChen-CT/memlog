import json
import re

from memlog import paths

KEY_RE = re.compile(r"\b([A-Z][A-Z0-9]{1,9})-(\d{1,7})\b")


def configured_prefixes() -> set[str]:
    """config.toml 的 [refs] prefixes：用户自己列的 ticket 前缀（如 ["PRJ", "OPS"]）。
    没接 Jira 插件时，hook 和「按 ticket 查」靠这个识别 ticket 号。"""
    import tomllib
    try:
        value = tomllib.loads((paths.home() / "config.toml").read_text(encoding="utf-8")).get("refs", {}).get("prefixes")
    except (OSError, ValueError):
        return set()
    return {str(p).upper() for p in value} if isinstance(value, list) else set()


def known_prefixes() -> set[str]:
    """能识别的 ticket 前缀：Jira 插件采回来的真实项目，加上 config.toml [refs] prefixes。"""
    prefixes = configured_prefixes()
    f = paths.meta_file("jira", "projects")
    if f.exists():
        try:
            prefixes |= set(json.loads(f.read_text(encoding="utf-8")))
        except (OSError, ValueError):
            pass
    return prefixes


def extract_refs(text: str, conv_name: str = "") -> list[str]:
    """只认 Jira 里真实存在的项目前缀；会话名（如分支名）不区分大小写。"""
    prefixes = known_prefixes()
    found = {f"{p}-{n}" for p, n in KEY_RE.findall(text) if p in prefixes}
    found |= {f"{p}-{n}" for p, n in KEY_RE.findall(conv_name.upper()) if p in prefixes}
    return sorted(found)
