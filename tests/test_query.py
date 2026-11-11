from memlog.query import terms


def test_question_words_are_removed():
    assert terms("后端组里谁没有权限") == ["后端组", "没有权限"]
    assert terms("扫描工具 是干什么用的") == ["扫描工具"]


def test_keeps_ascii_tokens_and_ticket_keys():
    assert terms("PRJ-105 在 QA 实测时跑的是哪个镜像") == ["PRJ-105", "QA", "实测时跑", "镜像"]


def test_split_by_fts_capability():
    from memlog.query import split_terms
    long_, short = split_terms(["后端组", "权限", "QA", "PRJ-105"])
    assert long_ == ["后端组", "PRJ-105"] and short == ["权限", "QA"]


def test_dedupes_and_drops_single_chars():
    assert terms("权限 权限 的") == ["权限"]
