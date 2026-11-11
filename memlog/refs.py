import json
import re

from memlog import paths

KEY_RE = re.compile(r"\b([A-Z][A-Z0-9]{1,9})-(\d{1,7})\b")


def known_prefixes() -> set[str]:
    f = paths.meta_file("jira", "projects")
    if not f.exists():
        return set()
    return set(json.loads(f.read_text()))


def extract_refs(text: str, conv_name: str = "") -> list[str]:
    """只认 Jira 里真实存在的项目前缀；会话名（如分支名）不区分大小写。"""
    prefixes = known_prefixes()
    found = {f"{p}-{n}" for p, n in KEY_RE.findall(text) if p in prefixes}
    found |= {f"{p}-{n}" for p, n in KEY_RE.findall(conv_name.upper()) if p in prefixes}
    return sorted(found)
