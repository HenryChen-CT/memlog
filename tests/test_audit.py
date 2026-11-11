from memlog.audit import compare


def test_compare_reports_missing_and_text_accuracy():
    truth = [("张三", "数据改好了告诉我一下"), ("李四", "周末回去"), ("我", "好的")]
    stored = [("张三", "数据改好了告诉我一下"), ("李四", "周未回去")]
    r = compare(truth, stored)
    assert r["captured"] == 2 and r["total"] == 3
    assert r["missing"] == [("我", "好的")]
    assert 0.7 < r["char_accuracy"] < 1.0
    assert r["sender_correct"] == 2
