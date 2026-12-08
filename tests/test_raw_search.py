from memlog.events import parse_event
from memlog.raw_search import search_raw
from memlog.store import Store


def put(s, id, text, source="slack", actor="Rowan Park", ts="2026-10-19T09:00:00+00:00", conv="team-backend"):
    s.upsert(parse_event({"id": id, "conversation": {"id": conv, "name": conv, "kind": "public"}, "ts": ts,
                          "actor": {"id": actor, "name": actor}, "text": text}, source=source))


def test_more_matched_terms_rank_first(memlog_env):
    s = Store()
    put(s, "a", "发现我 trivy 没有权限，大家也检查看看有没有权限")
    put(s, "b", "换掉 lintx，用来检查代码风格的")
    put(s, "c", "今天天气不错")
    hits = search_raw(s.db, "trivy 权限")
    assert [h["id"] for h in hits][:1] == ["a"]
    assert "c" not in [h["id"] for h in hits]


def test_two_char_term_found_by_scan(memlog_env):
    s = Store()
    put(s, "a", "我没有权限")
    assert [h["id"] for h in search_raw(s.db, "权限")] == ["a"]


def test_filters_and_session_excluded(memlog_env):
    s = Store()
    put(s, "a", "镜像 a1b2c3d 实测通过", source="claude-session")
    put(s, "b", "镜像已发布", actor="Kai Xu", ts="2026-10-20T02:00:00+00:00")
    put(s, "c", "镜像回滚", actor="Seth Ortiz", ts="2026-10-18T02:00:00+00:00")
    ids = lambda **kw: [h["id"] for h in search_raw(s.db, "镜像", **kw)]
    assert "a" not in ids()                                     # session 交给 deja
    assert ids(since="2026-10-19T00:00:00+00:00") == ["b"]
    assert ids(person="Seth") == ["c"]
    assert ids(source="qq") == []


def test_time_bounds_with_offset_or_local_are_compared_in_utc(memlog_env):
    # 库里存 UTC，过滤是字符串比较：北京 16:58 = UTC 08:58，带 +08:00 或不带时区都要按真实时刻比
    from datetime import datetime, timezone
    s = Store()
    put(s, "a", "转发聊天记录", ts="2026-10-22T08:58:42+00:00")
    ids = lambda **kw: [h["id"] for h in search_raw(s.db, "聊天记录", **kw)]
    assert ids(since="2026-10-22T16:00:00+08:00", until="2026-10-22T17:30:00+08:00") == ["a"]
    assert ids(since="2026-10-22T17:00:00+08:00") == []
    local = datetime(2026, 10, 22, 8, 58, 42, tzinfo=timezone.utc).astimezone().replace(tzinfo=None)
    assert ids(since=(local.replace(second=0)).isoformat(), until=local.replace(second=59).isoformat()) == ["a"]
    assert ids(since="not-a-time") == []        # 解析不了原样比较，和以前一样


def test_until_as_plain_date_includes_that_whole_day(memlog_env):
    # 10-28 两次搜空：since=until=同一天（纯日期），until 原来按当天 0 点算，时间窗为 0
    from datetime import datetime
    s = Store()
    noon = datetime(2026, 10, 22, 12, 0).astimezone()          # 本地时间当天中午
    put(s, "a", "镜像发布", ts=noon.astimezone().isoformat())
    ids = lambda **kw: [h["id"] for h in search_raw(s.db, "镜像", **kw)]
    assert ids(since="2026-10-22", until="2026-10-22") == ["a"]
    assert ids(until="2026-10-21") == []
    assert ids(until="2026-10-22T11:00:00") == []               # 带时刻的 until 仍按那一刻


def test_common_term_cap_applies_after_filters(memlog_env, monkeypatch):
    # 常见词在全库超过上限时，近期符合过滤条件的原文不能被截掉（2026-11-04：先截 500 条再过滤，
    # 「Acme Portal audit」slack 10-20 起 45 条全部丢失）
    from memlog import raw_search
    monkeypatch.setattr(raw_search, "PER_TERM_LIMIT", 5)
    s = Store()
    for i in range(20):                                          # 老消息：只含常见词
        put(s, f"old{i}", f"acme portal 旧讨论 {i}", ts=f"2026-09-{i + 1:02d}T02:00:00+00:00")
    put(s, "new", "acme portal audit 报告", ts="2026-10-25T02:00:00+00:00")
    hits = search_raw(s.db, "acme portal audit", since="2026-10-20")
    assert [h["id"] for h in hits] == ["new"] and hits[0]["all_terms"]


def test_rows_with_all_long_terms_survive_the_per_term_cap(memlog_env, monkeypatch):
    # 长文 bm25 低：单个词按 bm25 截断时会被截掉；同时含全部长词的要直接取出来
    from memlog import raw_search
    monkeypatch.setattr(raw_search, "PER_TERM_LIMIT", 3)
    s = Store()
    for i in range(6):
        put(s, f"b{i}", f"alias {i}")
        put(s, f"y{i}", f"aka {i}")
    put(s, "long", "alias aka " + "很长的分析 " * 300)
    hits = search_raw(s.db, "alias aka")
    assert hits[0]["id"] == "long" and hits[0]["all_terms"]
