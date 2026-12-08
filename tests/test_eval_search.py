from memlog import eval_search as ev


def test_collect_queries_dedupes_and_attaches_followup_clicks():
    rows = [
        {"tool": "search_memory", "arg": "扫描工具", "cwd": "a"},
        {"tool": "get_context", "arg": "slack:1", "cwd": "a"},
        {"tool": "get_context", "arg": "slack:9", "cwd": "b"},          # 别的会话点开的不算
        {"tool": "search_memory", "arg": "扫描工具", "cwd": "a"},           # 重复查询合并
        {"tool": "search_memory", "arg": "旧扫描", "options": {"since": "2026-10-20"}, "cwd": "a"},
        {"tool": "get_context", "arg": "qq:2", "cwd": "a"},
    ]
    qs = ev.collect_queries(rows)
    assert [(q["query"], q["options"], q["clicked"]) for q in qs] == [
        ("扫描工具", {}, ["slack:1"]),
        ("旧扫描", {"since": "2026-10-20"}, ["qq:2"]),
    ]


def test_qq_and_qqdb_ids_are_the_same_label():
    assert ev._rank(["slack:1", "qqdb:2"], "qq:2") == 2
    assert ev._rank(["slack:1"], "slack:2") is None


def result(top, match=None, sources=None, ms=100, empty=None, weak=None, notes=None):
    match = match or ["exact"] * len(top)
    return {"top": top, "match": match, "sources": sources or [t.split(":")[0] for t in top],
            "empty": not top if empty is None else empty,
            "weak": (bool(top) and "exact" not in match) if weak is None else weak,
            "notes": notes or [], "vector_ok": True, "ms": ms,
            "snips": {u: f"正文 {u}" for u in top}}


def test_gates():
    assert ev.check_gate({"query": "x", "expect": "weak"}, result(["slack:1"], ["partial"])) is None
    assert ev.check_gate({"query": "x", "expect": "weak"}, result(["slack:1"])) is not None
    assert ev.check_gate({"query": "x", "expect": "exact", "source": "claude-session"},
                         result(["slack:1", "claude-session:2"])) is None
    assert ev.check_gate({"query": "x", "expect": "exact", "source": "claude-session"},
                         result(["slack:1"])) is not None


def test_only_gate_rejects_other_sources_in_top5():
    gate = {"query": "x", "expect": "only", "source": "qqdb"}
    assert ev.check_gate(gate, result(["qqdb:1", "qqdb:2"])) is None
    why = ev.check_gate(gate, result(["qqdb:1", "claude-session:2"]))
    assert why and "claude-session" in why
    assert ev.check_gate(gate, result([])) is None            # 搜空不算混进别的来源


def test_compare_flags_label_that_drops_out_of_top5_and_lists_changes():
    q = {"query": "扫描工具", "options": {}, "labels": ["slack:1"]}
    k = ev._key(q)
    base = {k: result(["slack:1", "slack:2"])}
    cur = {k: result([f"slack:{i}" for i in range(2, 9)] + ["slack:1"])}
    report, ok = ev.compare([q], cur, base, [])
    assert not ok
    assert "掉到 8" in report
    assert "新进前 5" in report
    assert "正文 slack:3" in report          # 带正文摘要，人才判断得了好坏


def test_compare_absolute_gates_without_baseline():
    q = {"query": "扫描工具", "options": {}, "labels": []}
    report, ok = ev.compare([q], {ev._key(q): result(["slack:1"], ms=1500)}, None, [])
    assert not ok and "p95" in report
    report, ok = ev.compare([q], {ev._key(q): result(["slack:1"])}, None,
                            [{"query": "扫描工具", "expect": "weak"}])
    assert not ok and "负例" in report


def test_snip_is_one_readable_line():
    s = ev._snip({"source": "slack", "conv_name": "#team", "actor_name": "Seth", "ts": "2026-10-19T09:00:00+00:00",
                  "match": "exact", "text": "第一行\n" + "很长" * 50})
    assert "\n" not in s and s.startswith("slack · #team · Seth · 2026-10-19 · exact · 第一行") and s.endswith("…")
