"""把问句切成检索关键词。"""
import re

# 问句里的虚词、疑问词，按长度从长到短匹配
STOPWORDS = sorted({
    "有没有", "是不是", "为什么", "怎么样", "有哪些", "什么", "哪个", "哪些", "怎么", "谁", "吗", "呢", "吧", "啊",
    "是", "的", "了", "在", "和", "与", "跟", "我们", "你们", "他们", "我", "你", "他", "她", "它",
    "打算", "用来", "用", "把", "被", "给", "对", "都", "还", "就", "要", "会", "能", "可以", "这个", "那个",
    "一下", "现在", "之前", "当时", "最后", "到", "从", "里", "上", "中", "干", "过", "说", "让", "做了", "做",
}, key=len, reverse=True)
TOKEN_RE = re.compile(r"[A-Za-z0-9][A-Za-z0-9_.:/-]*|[一-鿿]+")
STOP_RE = re.compile("|".join(map(re.escape, STOPWORDS)))


def terms(query: str) -> list[str]:
    out = []
    for tok in TOKEN_RE.findall(query):
        if re.match(r"[一-鿿]", tok):
            pieces = [p for p in STOP_RE.split(tok) if p]
        else:
            pieces = [tok]
        for p in pieces:
            if len(p) >= 2 and p not in out:
                out.append(p)
    return out


def split_terms(ts: list[str]) -> tuple[list[str], list[str]]:
    """≥3 个字符的走 FTS（trigram 下限），2 个字符的走逐条扫描。"""
    return [t for t in ts if len(t) >= 3], [t for t in ts if len(t) == 2]
