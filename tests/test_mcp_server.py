import pytest

from memlog import mcp_server
from memlog.events import parse_event
from memlog.store import Store


def put(s, id, text, source="slack", ts="2026-10-19T09:00:00+00:00",
        conv="team-chat", thread=None, actor="Rowan Park"):
    data = {"id": id, "conversation": {"id": conv, "name": conv, "kind": "public"},
            "ts": ts, "actor": {"id": actor, "name": actor}, "text": text}
    if thread:
        data["thread_id"] = thread
    s.upsert(parse_event(data, source=source))


def test_search_tool_returns_text(memlog_env, monkeypatch):
    monkeypatch.setattr(mcp_server, "run_search",
                        lambda *a, **kw: {"text": "结果", "hits": [], "timings": {}, "notes": []})
    assert mcp_server.search_memory("扫描工具 权限") == "结果"


def test_get_day_groups_by_conversation(memlog_env):
    s = Store()
    put(s, "a", "换 CI 扫描工具", ts="2026-10-19T04:00:00+00:00")
    put(s, "b", "我没有权限", ts="2026-10-19T05:00:00+00:00", conv="backend")
    text = mcp_server.get_day("2026-10-19")
    assert "team-chat" in text and "backend" in text
    assert "换 CI 扫描工具" in text


def test_get_day_empty_conversation_points_to_similar_ones_that_day(memlog_env, monkeypatch):
    # 2026-12-08：/re 查 team-chat、kai 都说没有记录，kai 的消息在 Globex 的 chat
    from memlog import context
    monkeypatch.setattr(context, "home_workspace", lambda: "acme")
    s = Store()

    def slack(id, conv, ts, actor, team):
        s.upsert(parse_event({"id": id, "conversation": {"id": f"C-{conv}-{team}", "name": conv, "kind": "public"},
                              "ts": ts, "actor": {"id": actor, "name": actor}, "text": "消息",
                              "extra": {"team": team}}, source="slack"))

    slack("old", "team-chat", "2026-12-07T08:42:00+00:00", "Dana", "Acme")
    slack("k1", "chat", "2026-12-08T01:56:00+00:00", "kaixu", "Globex")
    slack("k2", "chat", "2026-12-08T02:07:00+00:00", "kaixu", "Globex")
    slack("dev", "chat-dev-assistant", "2026-12-08T02:00:00+00:00", "Luca", "Acme")
    slack("x", "backend", "2026-12-08T02:00:00+00:00", "Luca", "Acme")

    text = mcp_server.get_day("2026-12-08", conversation="team-chat")
    assert "「team-chat」（Slack）当天没有消息，最近一条在 12-07" in text
    assert "「chat」（Slack Globex 公开频道，2 条）" in text
    assert "chat-dev-assistant" in text and "backend" not in text
    assert text.index("「chat」") < text.index("chat-dev-assistant")   # 名字包含的排在词相近的前面

    text = mcp_server.get_day("2026-12-08", conversation="kai")
    assert "「chat」（Slack Globex 公开频道，2 条，有 kaixu 的发言）" in text
    assert "backend" not in text


def test_get_context_missing_session_returns_not_found(memlog_env):
    Store()
    assert "没有找到 session abc" in mcp_server.get_context("session:abc")


def test_get_context_includes_slack_image_paths(memlog_env, tmp_path):
    img = tmp_path / "F_CTX.png"
    img.write_bytes(b"x")
    s = Store()
    s.upsert(parse_event({
        "id": "C1:100.0",
        "conversation": {"id": "C1", "name": "team-chat", "kind": "public"},
        "ts": "2026-10-19T09:00:00+00:00",
        "actor": {"id": "U2", "name": "Kai"},
        "text": "截图\n[图片 OCR] 正常",
        "attachments": [{"type": "image", "file_id": "F_CTX", "local_path": str(img), "width": 800, "height": 600}],
    }, source="slack"))
    out = mcp_server.get_context("slack:C1:100.0")
    assert "[图片 OCR] 正常" in out
    assert f"〔原图 {img}〕" in out


def test_get_ticket_merges_jira_status_and_stored_timeline(memlog_env, monkeypatch):
    s = Store()
    put(s, "j1", "PRJ-1 状态：In QA → In UAT", source="jira", conv="PRJ-1", thread="PRJ-1")

    class FakeJira:
        def __init__(self, *a, **kw):
            pass

        def issue(self, key):
            return {"key": key, "title": "测试 ticket", "status": "In UAT",
                    "assignee": "Luca Hu", "description": "根因说明"}

    monkeypatch.setattr(mcp_server, "JiraClient", FakeJira)
    text = mcp_server.get_ticket("PRJ-1")
    assert "In UAT" in text and "根因说明" in text and "In QA → In UAT" in text


def test_tool_descriptions_tell_agent_how_to_use(memlog_env):
    assert "空格" in mcp_server.search_memory.__doc__
    assert "deja" not in mcp_server.search_memory.__doc__.lower()
    assert "deja" not in mcp_server.INSTRUCTIONS.lower()


def test_get_day_overview_then_paged_conversation(memlog_env):
    # M2 验收里消息多的日子被截断（第 5、9 题）：改成先概览、再按会话分页
    s = Store()
    for i in range(55):
        put(s, f"c{i}", f"atlas 消息 {i}", ts=f"2026-10-19T{1 + i // 60:02d}:{i % 60:02d}:00+00:00")
    put(s, "p1", "ops 消息", conv="team-ops", ts="2026-10-19T05:00:00+00:00")
    for i in range(30):
        put(s, f"s{i}", f"session 内容 {i}", source="claude-session", conv="sess-1",
            ts="2026-10-19T03:00:00+00:00")

    overview = mcp_server.get_day("2026-10-19")
    assert "team-chat（55 条" in overview and "team-ops（1 条" in overview
    assert "session 内容" not in overview and "search_memory" in overview and "deja" not in overview      # session 只给条数
    assert "atlas 消息 54" in overview                             # 每个会话给最近几条

    page1 = mcp_server.get_day("2026-10-19", conversation="team-chat")
    assert "atlas 消息 0" in page1 and "atlas 消息 39" in page1 and "atlas 消息 40" not in page1
    assert "page=2" in page1
    page2 = mcp_server.get_day("2026-10-19", conversation="team-chat", page=2)
    assert "atlas 消息 40" in page2 and "atlas 消息 54" in page2 and "page=3" not in page2


def test_get_ticket_puts_jira_history_first_and_folds_sessions(memlog_env, monkeypatch):
    # M2 验收第 8、13 题：session 消息把 8KB 占满，10-20 的状态变化和评论没能显示
    import json as _json
    from memlog import paths
    f = paths.meta_file("jira", "projects")
    f.parent.mkdir(parents=True, exist_ok=True)
    f.write_text(_json.dumps(["PRJ"]), encoding="utf-8")
    monkeypatch.setattr(mcp_server, "JiraClient", lambda **kw: type("J", (), {
        "issue": lambda self, key: {"status": "Done", "title": "Bug", "assignee": "Kai Li"}})())
    s = Store()
    for i in range(80):
        put(s, f"s{i}", "很长的 session 内容 " * 20, source="claude-session", conv="sess-prj-1",
            ts=f"2026-10-19T03:{i % 60:02d}:00+00:00")
    s.db.execute("update events set conv_name='prj-1-fix · PRJ-1' where conv_id='sess-prj-1'")
    s.db.commit()
    put(s, "j1", "PRJ-1 状态：In QA → In UAT", source="jira", conv="PRJ-1", ts="2026-10-20T03:29:00+00:00")
    put(s, "j2", "Verified", source="jira", conv="PRJ-1", ts="2026-10-20T02:15:00+00:00")
    put(s, "m1", "PRJ-1 发 UAT 吗", ts="2026-10-20T02:16:00+00:00", thread="C9:100")
    put(s, "m2", "UAT 发布好了", ts="2026-10-20T02:35:00+00:00", thread="C9:100")   # 同 thread，没提 ticket
    text = mcp_server.get_ticket("PRJ-1")
    assert "In QA → In UAT" in text and "Verified" in text
    assert text.index("Verified") < text.index("UAT 发布好了")          # Jira 历史在聊天之前
    assert "UAT 发布好了" in text                                          # thread 继承
    assert text.count("很长的 session 内容") < 30 and "80 条" in text     # session 折叠成一行（只带截短的结论）
    assert "session:sess-prj-1" in text


def test_get_context_renders_claude_session_from_memlog(memlog_env):
    s = Store()
    for i, text in enumerate(["生成测试文档", "merge 进 develop", "QA 实测通过，镜像 a1b2c3d", "PR #42"]):
        put(s, f"x{i}", text, source="claude-session", conv="sess-1", ts=f"2026-10-19T0{6 + i}:00:00+00:00")
    text = mcp_server.get_context("claude-session:x2")
    assert "镜像 a1b2c3d" in text and "merge 进 develop" in text and "deja" not in text


def test_session_overview_shows_results_and_actions(memlog_env):
    # 2026-10-23：概览只给开头结尾，日报只摘提问，把已经做完的事（gradle check 修好、PR 合并）当成「没看到结果」
    s = Store()

    def say(id, text, me, ts, actions=None):
        data = {"id": id, "conversation": {"id": "sess-9", "name": "app · PRJ-102", "kind": "agent-session"},
                "ts": ts, "actor": {"id": "me" if me else "agent", "name": "我" if me else "agent", "is_me": me},
                "text": text, "extra": {"actions": actions} if actions else {}}
        s.upsert(parse_event(data, source="claude-session"))
    say("p1", "查 develop 发布时的 gradlecheck 失败", True, "2026-10-22T08:20:00+00:00")
    say("r1", "看日志", False, "2026-10-22T08:21:00+00:00")
    say("r2", "是 SpotBugs 的 FII_COMBINE_FILTERS，已修复并合进 develop，gradle check 通过。", False,
        "2026-10-22T08:53:00+00:00",
        actions=[{"kind": "edit", "target": "/x/OrderValidator.java"},
                 {"kind": "commit", "target": "PRJ-102 merge adjacent filters"},
                 {"kind": "command", "target": "git push origin develop"}])
    overview = mcp_server.get_context("session:sess-9")
    assert "查 develop 发布时的 gradlecheck 失败" in overview and "已修复并合进 develop" in overview
    assert "OrderValidator.java" in overview and "PRJ-102 merge adjacent filters" in overview
    assert "git push origin develop" in overview and "最后的结论" in overview


def test_get_context_session_prefix_with_message_id_still_works(memlog_env):
    # M2 验收第 8 题：agent 把搜索结果里的消息 id 当成会话 id 传给 session:，结果「没有找到」
    s = Store()
    put(s, "be3e5809-msg", "merge 进 develop", source="claude-session", conv="sess-1")
    assert "merge 进 develop" in mcp_server.get_context("session:be3e5809-msg")


def test_get_context_accepts_qqdb_and_qq_prefixes(memlog_env):
    # 日报引用 qqdb:c-…，get_context 以前不认 qqdb 前缀，按整串查 id 查不到；qq: 是 QQ 的旧来源名，也要能找到
    s = Store()
    put(s, "c-1000000000000000001", "那个 project 的名字呢", source="qqdb", conv="kai", actor="kai")
    assert "那个 project 的名字呢" in mcp_server.get_context("qqdb:c-1000000000000000001")
    assert "那个 project 的名字呢" in mcp_server.get_context("qq:c-1000000000000000001")


def test_get_messages_reads_a_date_range_in_pages(memlog_env, monkeypatch):
    # 评价一个月的私聊时 get_day 只能一天一天、每页 40 条地翻，只好直接查 SQLite
    monkeypatch.setattr(mcp_server, "RANGE_PAGE_SIZE", 3)
    s = Store()
    for i in range(7):
        put(s, f"k{i}", f"kai 消息 {i}", source="qqdb", conv="kai", actor="kai",
            ts=f"2026-10-{10 + i:02d}T04:00:00+00:00")
    put(s, "other", "别的会话", source="qqdb", conv="seth", ts="2026-10-12T04:00:00+00:00")
    p1 = mcp_server.get_messages("kai", since="2026-10-11", until="2026-10-15")
    assert "共 5 条" in p1 and "kai 消息 1" in p1 and "kai 消息 3" in p1 and "kai 消息 4" not in p1
    assert "别的会话" not in p1 and "kai 消息 0" not in p1 and "page=2" in p1
    p2 = mcp_server.get_messages("kai", since="2026-10-11", until="2026-10-15", page=2)
    assert "kai 消息 4" in p2 and "kai 消息 5" in p2 and "kai 消息 6" not in p2   # until 含当天
    assert "没有找到会话" in mcp_server.get_messages("nobody", since="2026-10-01")


def test_get_messages_finds_private_chats_by_person_name(memlog_env):
    # agent 传「Kai Xu」：Slack 私聊叫 dm:Kai Xu，QQ 私聊叫 kai（10-27 实测搜空）
    from memlog import people
    s = Store()
    def dm(id, text, source, conv_id, name, kind):
        s.touch_conversation(source, {"id": conv_id, "name": name, "kind": kind}, "allow")
        s.upsert(parse_event({"id": id, "conversation": {"id": conv_id, "name": name, "kind": kind},
                              "ts": "2026-10-20T04:00:00+00:00", "actor": {"id": "k", "name": "k"},
                              "text": text}, source=source))
    dm("s1", "slack 私聊", "slack", "D1", "dm:Kai Xu", "dm")
    s.touch_conversation("qqdb", {"id": "kai", "name": "kai", "kind": "private"}, "allow")
    s.upsert(parse_event({"id": "q1", "conversation": {"id": "kai", "name": "kai", "kind": "private"},
                          "ts": "2026-10-20T04:00:00+00:00", "actor": {"id": "u_kai", "name": "kai"},
                          "text": "qq 私聊"}, source="qqdb"))
    out = mcp_server.get_messages("Kai Xu", since="2026-10-19")
    assert "slack 私聊" in out and "qq 私聊" not in out
    assert "待确认的人员对应" in out and "「kai」" in out       # 未确认：不合并，但要提醒
    people.link(s.db, "qqdb", "u_kai", "Kai Xu")
    out = mcp_server.get_messages("kai xu", since="2026-10-19")
    assert "slack 私聊" in out and "qq 私聊" in out and "待确认" not in out
    miss = mcp_server.get_messages("ai", since="2026-10-19")
    assert "没有找到会话" in miss and "「kai」（QQ，1 条）" in miss
    # 只差大小写、只有一个会话对得上：直接读（11-03 agent 写成 atlas<>data）
    dm("g1", "群里的消息", "qqdb", "G1", "Atlas<>data", "group")
    assert "群里的消息" in mcp_server.get_messages("atlas<>DATA", since="2026-10-19")


def test_refresh_sources_reports_per_source(memlog_env, monkeypatch):
    from pathlib import Path
    from memlog import refresh
    from memlog.plugin import Manifest
    polls = [Manifest(name=n, kind="poll", command=["true"], dir=Path(".")) for n in ("qqdb", "slack")]
    monkeypatch.setattr("memlog.plugin.discover", lambda: polls)
    monkeypatch.setattr(refresh, "wait", lambda rids, timeout: {
        "qqdb": {"request": rids.get("qqdb"), "outcome": "ok", "stored": 2},
        "slack": {"request": rids.get("slack"), "outcome": "timeout"}})
    text = mcp_server.refresh_sources("qq")                       # qq → qqdb
    assert "qqdb：新增 / 更新 2 条" in text and "slack" not in text
    text = mcp_server.refresh_sources()
    assert "qqdb" in text and "slack：失败（timeout）" in text
    assert "没有可以立即采集的来源" in mcp_server.refresh_sources("wechat")


def test_refresh_sources_explains_unclaimed_request(memlog_env, monkeypatch):
    # 请求没被认领：按核心心跳区分没在运行 / 卡住 / 上一轮还在跑
    from pathlib import Path
    from memlog import refresh
    from memlog.plugin import Manifest
    monkeypatch.setattr("memlog.plugin.discover",
                        lambda: [Manifest(name="qqdb", kind="poll", command=["true"], dir=Path("."))])
    monkeypatch.setattr(refresh, "wait", lambda rids, timeout: {"qqdb": None})
    assert "核心没在运行（没有心跳）" in mcp_server.refresh_sources("qq")
    refresh.beat(["qqdb"])
    assert "上一轮还在跑，请求在排队" in mcp_server.refresh_sources("qq")
    refresh.beat([])
    assert "核心在线" in mcp_server.refresh_sources("qq")
    refresh.beat([], clock=lambda: 0.0)
    assert "核心卡住了" in mcp_server.refresh_sources("qq")


@pytest.mark.parametrize("ref", ["slack:C1:100.0", "qqdb:c-100", "qq:c-100", "wechat:abc", "murmur:rec-1:5",
                                 "c-1000000000000000001", "1700000000.000100", "no-such-id"])
def test_get_context_missing_chat_id_returns_not_found(memlog_env, ref):
    Store()
    text = mcp_server.get_context(ref)
    assert "没有找到" in text and "get_messages" in text


@pytest.mark.parametrize("ref", ["be3e5809-1111-2222-3333-444455556666", "be3e5809", "ses_abc123def456",
                                 "rollout-2026-10-01T10-00-00-be3e5809", "claude-session:x-missing",
                                 "session:abc"])
def test_get_context_missing_session_id_returns_not_found(memlog_env, ref):
    Store()
    text = mcp_server.get_context(ref)
    assert "没有找到" in text


def test_store_is_created_once_across_threads(memlog_env, monkeypatch):
    import threading
    import time
    built = []

    def slow_store():
        time.sleep(0.05)
        built.append(1)
        return object()

    monkeypatch.setattr(mcp_server, "Store", slow_store)
    got = []
    threads = [threading.Thread(target=lambda: got.append(mcp_server._store())) for _ in range(5)]
    for t in threads:
        t.start()
    for t in threads:
        t.join()
    assert len(built) == 1 and len({id(x) for x in got}) == 1


def test_warm_up_closes_its_thread_connection(memlog_env):
    import threading
    s = mcp_server._store()
    before = len(s._conns)
    t = threading.Thread(target=mcp_server._warm_up)
    t.start()
    t.join()
    assert len(s._conns) == before

