import json

from memlog.store import Store
from memlog.summaries import mark_summary_edited, save_summary, search_summaries


def test_save_and_search_long_and_short_terms(memlog_env):
    db = Store().db
    save_summary(db, "hour", "2026-10-19T09", "上午讨论",
                 "扫描工具 用来替换 旧扫描，检查代码安全漏洞", sources=["slack:C1:1"],
                 period_start="2026-10-19T09:00:00+00:00")
    save_summary(db, "day", "2026-10-19", "日报", "后端组有人没有权限", sources=[])
    hits = search_summaries(db, "安全漏洞")
    assert [h["id"] for h in hits] == ["hour:2026-10-19T09"]
    assert hits[0]["sources"] == ["slack:C1:1"]
    assert [h["id"] for h in search_summaries(db, "权限")] == ["day:2026-10-19"]


def test_edited_summary_is_appended_not_overwritten(memlog_env):
    db = Store().db
    save_summary(db, "ticket", "PRJ-1", "PRJ-1", "机器写的结论")
    assert mark_summary_edited(db, "ticket", "PRJ-1", body="用户改过的结论")
    save_summary(db, "ticket", "PRJ-1", "PRJ-1", "后来的新进展")
    row = db.execute("select body, edited from summaries where kind='ticket' and key='PRJ-1'").fetchone()
    assert "用户改过的结论" in row["body"] and "后来的新进展" in row["body"]
    assert row["edited"] == 1


def test_search_is_empty_on_empty_table(memlog_env):
    assert search_summaries(Store().db, "任何词") == []


def test_summary_vector_hits(memlog_env):
    import numpy as np
    from memlog.vector import maintain_summary_embeddings
    db = Store().db
    save_summary(db, "hour", "2026-10-19T09", "x", "检查代码安全漏洞")
    save_summary(db, "hour", "2026-10-19T10", "y", "午饭吃什么")
    vecs = {"检查代码安全漏洞": [1.0, 0.0], "午饭吃什么": [0.0, 1.0], "安全扫描工具": [0.9, 0.1]}

    def fake(texts, model=None):
        return [np.array(next(v for k, v in vecs.items() if k in t)) for t in texts]

    assert maintain_summary_embeddings(db, embed_fn=fake) == 2
    assert maintain_summary_embeddings(db, embed_fn=fake) == 0       # 增量：没变就不重算
    hits = search_summaries(db, "安全扫描工具", embed_fn=fake)
    assert [h["id"] for h in hits] == ["hour:2026-10-19T09"]


def test_summary_vectors_in_small_batches(memlog_env):
    # 32 条长总结一次请求超过 embed 的 5 秒超时，整批作废、每轮重来（10-28：228 条一条向量都没有）
    import numpy as np
    from memlog import vector
    db = Store().db
    for i in range(10):
        save_summary(db, "hour", f"2026-10-19T{i:02d}", "t", f"总结 {i}")
    sizes = []

    def fake(texts, model=None):
        sizes.append(len(texts))
        return [np.array([1.0, 0.0])] * len(texts)

    assert vector.maintain_summary_embeddings(db, embed_fn=fake) == 10
    assert max(sizes) <= vector.SUMMARY_BATCH
    calls = iter([0.0, 99.0])                                         # 第二批前预算已用完
    save_summary(db, "hour", "2026-10-19T00", "t", "改过")
    save_summary(db, "hour", "2026-10-19T01", "t", "改过")
    vector.SUMMARY_BATCH, old = 1, vector.SUMMARY_BATCH
    try:
        assert vector.maintain_summary_embeddings(db, embed_fn=fake, deadline=1.0,
                                                  clock=lambda: next(calls)) == 1
    finally:
        vector.SUMMARY_BATCH = old


def test_summary_search_without_ollama_still_works(memlog_env):
    db = Store().db
    save_summary(db, "hour", "2026-10-19T09", "x", "检查代码安全漏洞")
    hits = search_summaries(db, "安全漏洞", embed_fn=lambda texts, model=None: [])
    assert [h["id"] for h in hits] == ["hour:2026-10-19T09"]


def test_summary_time_bounds_with_offset_compared_in_utc(memlog_env):
    db = Store().db
    save_summary(db, "hour", "2026-10-22T08", "下午", "kai 转来 Seth 的聊天记录", sources=[],
                 period_start="2026-10-22T08:00:00+00:00", period_end="2026-10-22T09:00:00+00:00")
    found = lambda **kw: [h["id"] for h in search_summaries(db, "聊天记录", **kw)]
    assert found(since="2026-10-22T16:00:00+08:00", until="2026-10-22T17:30:00+08:00") == ["hour:2026-10-22T08"]
    assert found(since="2026-10-22T17:00:00+08:00") == []
