import re

# (类型, 正则)。正则里若有名为 keep 的分组，替换时保留它（比如 `token=` 前缀）
RULES = [
    ("pem", re.compile(r"-----BEGIN [A-Z ]*PRIVATE KEY-----.*?-----END [A-Z ]*PRIVATE KEY-----", re.S)),
    ("jwt", re.compile(r"\beyJ[A-Za-z0-9_-]{8,}\.[A-Za-z0-9_-]{8,}\.[A-Za-z0-9_-]{8,}")),
    ("aws", re.compile(r"\bAKIA[0-9A-Z]{16}\b")),
    ("github", re.compile(r"\bgh[pousr]_[A-Za-z0-9]{30,}")),
    ("slack", re.compile(r"\bxox[abposcd]-[A-Za-z0-9-]{6,}")),
    ("openai", re.compile(r"\bsk-[A-Za-z0-9_-]{20,}")),
    ("npm", re.compile(r"\bnpm_[A-Za-z0-9]{30,}")),
    ("google", re.compile(r"\bAIza[0-9A-Za-z_-]{30,}")),
    ("url-cred", re.compile(r"(?P<keep>://)[^/\s:@]+:[^/\s@]+(?=@)")),
    ("bearer", re.compile(r"(?i)(?P<keep>\bbearer\s+)[A-Za-z0-9._~+/=-]{12,}")),
    ("assign", re.compile(r"(?i)(?P<keep>\b(?:api[_-]?key|token|secret|password|passwd)\s*[=:]\s*)[^\s,;]{8,}")),
]


def redact(text: str) -> str:
    for kind, pattern in RULES:
        if "keep" in pattern.groupindex:
            text = pattern.sub(lambda m, k=kind: m.group("keep") + f"[redacted:{k}]", text)
        else:
            text = pattern.sub(f"[redacted:{kind}]", text)
    return text
