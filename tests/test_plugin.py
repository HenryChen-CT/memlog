import os
from pathlib import Path

from memlog import paths
from memlog.plugin import load_manifest, run_poll
from memlog.store import Store
from memlog.whitelist import Whitelist

ECHO = Path(__file__).parent / "fixtures/plugins/echo"


def test_load_manifest_resolves_python():
    m = load_manifest(ECHO)
    assert m.name == "echo" and m.kind == "poll"
    assert "python" in m.command[0]


def test_run_poll_applies_whitelist_cursor_and_meta(memlog_env):
    s = Store()
    m = load_manifest(ECHO)
    w = Whitelist(s, required={"echo"})
    w.allowed("echo", {"id": "g1", "name": "工作群", "kind": "group"})
    s.set_conversation("echo", "g1", status="allowed")

    stats = run_poll(m, s, w)

    assert stats["stored"] == 1          # 只有白名单里的 g1 写盘
    assert stats["dropped"] == 1         # g2 在内存中丢弃
    assert stats["invalid"] == 2         # 缺字段的事件 + 非 JSON 行
    assert s.get("echo", "m0") is not None and s.get("echo", "m1") is None
    assert s.get_cursor("echo") == {"n": 2}
    assert paths.meta_file("echo", "projects").exists()
    assert s.health()[0]["last_ok"] is not None


def test_identity_message_stored_as_hash(memlog_env):
    from memlog.plugin import Handler
    s = Store()
    h = Handler(load_manifest(ECHO), s, Whitelist(s, required=set()))
    h.handle_line('{"type": "identity", "actor_id": "U1", "name": "Rowan Park", "email": "u@x.com"}')
    h.handle_line('{"type": "identity", "actor_id": "U2", "name": "No Mail"}')
    rows = s.db.execute("select source, actor_id, name from identities").fetchall()
    assert [tuple(r) for r in rows] == [("echo", "U1", "Rowan Park")]
    assert h.stats["invalid"] == 1


def test_disabled_manifest_is_not_discovered(tmp_path):
    d = tmp_path / "plugins" / "off"
    d.mkdir(parents=True)
    (d / "manifest.toml").write_text(
        'name = "off"\nkind = "poll"\ncommand = ["/bin/true"]\nenabled = false\n', encoding="utf-8")
    from memlog.plugin import discover
    assert discover(tmp_path / "plugins") == []
    assert load_manifest(d).enabled is False

# ── Task 3：单元 / 三档 / 「与我相关」──────────────────────────────────────

import json


def _event(conv, msg_id="m1", text="hello", actor=None, thread=None):
    ev = {"id": msg_id, "conversation": conv, "ts": "2026-10-22T00:00:00+00:00",
          "actor": actor or {"id": "u1", "name": "Alice"}, "text": text}
    if thread:
        ev["thread_id"] = thread
    return json.dumps({"type": "event", "event": ev})


def _conversation(conv):
    return json.dumps({"type": "conversation", "conversation": conv})


UNIT = {"id": "PRJ", "name": "PRJ", "kind": "project"}
TICKET_CONV = {"id": "PRJ-1", "name": "登录问题", "kind": "ticket", "unit": UNIT}


def test_event_uses_conversation_unit(memlog_env):
    from memlog.plugin import Handler
    s = Store()
    w = Whitelist(s)
    w.allowed_unit("echo", UNIT)
    s.set_conversation("echo", "PRJ", status="allowed", scope="all")
    h = Handler(load_manifest(ECHO), s, w)
    h.handle_line(_event(TICKET_CONV))
    assert h.stats["stored"] == 1
    assert s.get("echo", "m1")["unit_id"] == "PRJ"


def test_conversation_message_registers_unit(memlog_env):
    from memlog.plugin import Handler
    s = Store()
    h = Handler(load_manifest(ECHO), s, Whitelist(s))
    h.handle_line(_conversation({"id": "PRJ-1", "name": "登录问题", "kind": "ticket", "unit": UNIT}))
    assert [c["conv_id"] for c in s.conversations("echo")] == ["PRJ"]


def test_all_scope_stores_everything(memlog_env):
    from memlog.plugin import Handler
    s = Store()
    w = Whitelist(s)
    w.allowed("echo", {"id": "C1", "name": "general", "kind": "public"})
    s.set_conversation("echo", "C1", status="allowed", scope="all")
    h = Handler(load_manifest(ECHO), s, w)
    h.handle_line(_event({"id": "C1", "name": "general", "kind": "public"},
                         actor={"id": "u2", "name": "Noah"}, text="随便聊聊"))
    assert s.get("echo", "m1") is not None


def test_related_scope_filters_unrelated(memlog_env):
    from memlog.plugin import Handler
    s = Store()
    w = Whitelist(s)
    w.allowed("echo", {"id": "C1", "name": "general", "kind": "public"})
    s.set_conversation("echo", "C1", status="allowed", scope="related")
    conv = {"id": "C1", "name": "general", "kind": "public"}
    h = Handler(load_manifest(ECHO), s, w)
    h.handle_line(_event(conv, actor={"id": "u2", "name": "Noah"}, text="随便聊聊"))
    assert s.get("echo", "m1") is None
    assert h.stats["filtered"] == 1 and h.stats["stored"] == 0


def test_related_scope_keeps_thread_when_my_reply_comes_later(memlog_env):
    from memlog.plugin import Handler
    s = Store()
    w = Whitelist(s)
    conv = {"id": "C1", "name": "general", "kind": "public"}
    w.allowed("echo", conv)
    s.set_conversation("echo", "C1", status="allowed", scope="related")
    # 批内先出现别人的回复、后出现我的回复：预扫批内 thread 后，两条都该保留
    h = Handler(load_manifest(ECHO), s, w, batch_threads={"t1"})
    h.handle_line(_event(conv, msg_id="m-noah", text="回复", actor={"id": "u2", "name": "Noah"}, thread="t1"))
    h.handle_line(_event(conv, msg_id="m-me", text="我来了",
                         actor={"id": "me", "name": "Rowan", "is_me": True}, thread="t1"))
    assert s.get("echo", "m-noah") is not None
    assert s.get("echo", "m-me") is not None


def test_related_scope_keeps_dm(memlog_env):
    from memlog.plugin import Handler
    s = Store()
    w = Whitelist(s)
    conv = {"id": "D1", "name": "张三", "kind": "private"}
    w.allowed("echo", conv)
    s.set_conversation("echo", "D1", status="allowed", scope="related")
    h = Handler(load_manifest(ECHO), s, w)
    h.handle_line(_event(conv, text="在吗", actor={"id": "u2", "name": "张三"}))
    assert s.get("echo", "m1") is not None


def test_plugin_env_has_scope_file(memlog_env):
    from memlog.plugin import plugin_env
    env = plugin_env(load_manifest(ECHO), None)
    assert Path(env["MEMLOG_SCOPE_FILE"]).parts[-2:] == ("scope", "echo.json")
    assert Path(env["MEMLOG_ALLOW_FILE"]).parts[-2:] == ("allow", "echo.json")


# ── 断点续采：插件只做了一部分（退出码 75）──────────────────────────────────

def _inline_plugin(tmp_path, code, timeout=10):
    import sys
    from memlog.plugin import Manifest
    return Manifest(name="inline", kind="poll", command=[sys.executable, "-I", "-c", code],
                    dir=tmp_path, timeout=timeout)


def test_partial_exit_saves_cursor_and_reports_error(memlog_env, tmp_path):
    import os
    s = Store()
    m = _inline_plugin(tmp_path, 'import json,os,sys\n'
                                 'print(json.dumps({"type":"cursor","value":{"t":os.environ["MEMLOG_TIMEOUT"]}}))\n'
                                 'sys.exit(75)')
    stats = run_poll(m, s, Whitelist(s))
    assert stats["outcome"] == "partial"
    assert s.get_cursor("inline") == {"t": "10"}                 # 插件能拿到超时时间，游标照常保存
    row = s.health()[0]
    assert row["last_ok"] is None and "一部分" in row["last_error"]


def test_partial_exit_keeps_plugin_error_message(memlog_env, tmp_path):
    s = Store()
    m = _inline_plugin(tmp_path, 'import json,sys\n'
                                 'print(json.dumps({"type":"error","message":"网络不可用：DNS"}))\n'
                                 'print(json.dumps({"type":"cursor","value":{"n":1}}))\n'
                                 'sys.exit(75)')
    assert run_poll(m, s, Whitelist(s))["outcome"] == "partial"
    assert s.health()[0]["last_error"] == "网络不可用：DNS"
    assert s.get_cursor("inline") == {"n": 1}


def test_failed_and_timeout_outcomes_do_not_save_cursor(memlog_env, tmp_path):
    s = Store()
    m = _inline_plugin(tmp_path, 'import json,sys\nprint(json.dumps({"type":"cursor","value":{"n":1}}))\nsys.exit(1)')
    assert run_poll(m, s, Whitelist(s))["outcome"] == "failed"
    assert s.get_cursor("inline") is None
    slow = _inline_plugin(tmp_path, 'import time\ntime.sleep(5)', timeout=1)
    assert run_poll(slow, s, Whitelist(s))["outcome"] == "timeout"


# ── 任何会话里 @我 都采（mention_anywhere_sources）──────────────────────────

def test_mention_in_unselected_conversation_is_stored_unless_denied(memlog_env):
    from memlog import settings
    from memlog.plugin import Handler
    s = Store()
    w = Whitelist(s)
    me = {"id": "U1", "name": "Rowan Park", "is_me": True}
    sel = {"id": "C-sel", "name": "team-chat", "kind": "public"}
    w.allowed("echo", sel)
    s.set_conversation("echo", "C-sel", status="allowed")
    h = Handler(load_manifest(ECHO), s, w)
    h.handle_line(_event(sel, msg_id="mine", text="我发的", actor=me))       # 让核心知道「我」叫 Rowan Park
    off = {"id": "C-off", "name": "random", "kind": "public"}
    bad = {"id": "C-bad", "name": "alerts-warn", "kind": "private"}
    w.allowed("echo", bad)
    w.set("echo", "C-bad", "deny")

    def feed(conv, msg_id, text):
        Handler(load_manifest(ECHO), s, w).handle_line(_event(conv, msg_id=msg_id, text=text))
        return s.get("echo", msg_id) is not None

    assert feed(off, "m-before", "@Rowan Park 看下") is False                 # 开关没开：照旧丢
    settings.set_mention_anywhere("echo", True)
    assert feed(off, "m-at", "@Rowan Park 看下") is True                      # 没勾选的会话里 @我：采
    assert feed(off, "m-plain", "跟我无关") is False                           # 同一会话别的消息：不采
    assert feed(bad, "m-denied", "@Rowan Park 告警") is False                 # 拉黑的：@我 也不采
    assert w.status("echo", "C-off") == "pending"                             # 不会因此自动勾选该会话


# ── 与我相关的消息带上下文（extra.context_of，2026-10-30）─────────────────────

def _ctx(conv, msg_id, anchor, text="上下文"):
    ev = json.loads(_event(conv, msg_id=msg_id, text=text, actor={"id": "u2", "name": "Noah"}))
    ev["event"]["extra"] = {"context_of": anchor}
    return json.dumps(ev)


def _ctx_setup():
    from memlog import settings
    from memlog.plugin import Handler
    s = Store()
    w = Whitelist(s)
    me = {"id": "U1", "name": "Rowan Park", "is_me": True}
    sel = {"id": "C-sel", "name": "team-chat", "kind": "public"}
    w.allowed("echo", sel)
    s.set_conversation("echo", "C-sel", status="allowed")
    Handler(load_manifest(ECHO), s, w).handle_line(_event(sel, msg_id="mine", text="我发的", actor=me))
    settings.set_mention_anywhere("echo", True)
    return s, w, Handler


def test_context_in_unselected_conversation_follows_verified_anchor(memlog_env):
    s, w, Handler = _ctx_setup()
    off = {"id": "C-off", "name": "app-support", "kind": "public"}
    h = Handler(load_manifest(ECHO), s, w)
    h.handle_line(_ctx(off, "c-before", "C-off:at"))                      # 上下文排在锚点前面：先挂起
    h.handle_line(_event(off, msg_id="C-off:at", text="@Rowan Park 帮忙看下"))
    h.handle_line(_ctx(off, "c-plain", "C-off:plain"))                    # 锚点没 @我：不要
    h.handle_line(_event(off, msg_id="C-off:plain", text="普通消息"))
    h.handle_line(_ctx(off, "c-ghost", "C-off:missing"))                  # 锚点不存在：不要
    h.handle_line(_ctx(off, "c-cross", "C-sel:mine"))                     # 锚点在别的会话：不要
    h.handle_line(_ctx(off, "c-noanchor", ""))
    h.finish()
    assert s.get("echo", "C-off:at") is not None
    assert s.get("echo", "c-before") is not None
    for msg_id in ("c-plain", "C-off:plain", "c-ghost", "c-cross", "c-noanchor"):
        assert s.get("echo", msg_id) is None, msg_id
    assert w.status("echo", "C-off") == "pending"                         # 不会因此自动勾选
    assert h.deferred == []


def test_context_needs_switch_and_respects_denied(memlog_env):
    from memlog import settings
    s, w, Handler = _ctx_setup()
    off = {"id": "C-off", "name": "app-support", "kind": "public"}
    bad = {"id": "C-bad", "name": "alerts-warn", "kind": "private"}
    w.allowed("echo", bad)
    w.set("echo", "C-bad", "deny")
    h = Handler(load_manifest(ECHO), s, w)
    h.handle_line(_event(off, msg_id="C-off:at", text="@Rowan Park 看下"))
    settings.set_mention_anywhere("echo", False)
    h.handle_line(_ctx(off, "c-off", "C-off:at"))                         # 开关关了：没勾选会话的上下文不要
    h.handle_line(_ctx(bad, "c-bad", "C-bad:x"))                          # 拉黑的：一律不要
    h.finish()
    assert s.get("echo", "c-off") is None and s.get("echo", "c-bad") is None
    assert h.stats["dropped"] == 2


def test_context_in_related_scope_keeps_thread_of_mention(memlog_env):
    """「与我相关」频道里有人 @我、我还没回：以前同 thread 的别人回复会被滤掉，带锚点后保留。"""
    s, w, Handler = _ctx_setup()
    rel = {"id": "C-rel", "name": "team-ops", "kind": "public"}
    w.allowed("echo", rel)
    s.set_conversation("echo", "C-rel", status="allowed", scope="related")
    h = Handler(load_manifest(ECHO), s, w)
    h.handle_line(_event(rel, msg_id="C-rel:at", text="@Rowan Park 这个怎么配", thread="t9"))
    h.handle_line(_ctx(rel, "c-reply", "C-rel:at"))
    h.handle_line(_event(rel, msg_id="unrelated", text="无关"))
    h.finish()
    assert s.get("echo", "c-reply") is not None
    assert s.get("echo", "unrelated") is None and h.stats["filtered"] == 1


def test_run_poll_logs_duration_even_on_timeout(memlog_env, tmp_path):
    """每轮在插件日志里留一行耗时；被超时杀掉的轮次插件自己写不了，由核心写。"""
    s = Store()
    slow = _inline_plugin(tmp_path, 'import time\ntime.sleep(5)', timeout=1)
    run_poll(slow, s, Whitelist(s))
    line = (paths.log_dir() / "inline.log").read_text(encoding="utf-8").splitlines()[-1]
    assert line.startswith("[core] ") and " inline timeout 用时 " in line


def test_urgent_poll_wraps_plugin_in_taskpolicy(memlog_env, tmp_path, monkeypatch):
    # 核心在 launchd 里受后台限速，插件继承后慢 5～8 倍；refresh_sources 那一轮要跳出来
    from memlog import plugin
    s = Store()
    m = _inline_plugin(tmp_path, 'import json\nprint(json.dumps({"type":"cursor","value":{"n":1}}))')
    seen = []
    real = plugin.subprocess.Popen
    monkeypatch.setattr(plugin.subprocess, "Popen", lambda cmd, **kw: seen.append(cmd) or real(cmd, **kw))
    run_poll(m, s, Whitelist(s))
    run_poll(m, s, Whitelist(s), urgent=True)
    assert seen[0] == m.command                                  # 定时采集：照旧
    if os.path.exists(plugin.TASKPOLICY):
        assert seen[1] == plugin.FOREGROUND + m.command
    assert s.get_cursor("inline") == {"n": 1}                    # 包一层照常跑完


def test_failed_exit_keeps_plugin_error_message_and_logs_it(memlog_env, tmp_path):
    # 2026-11-02：周末 Slack 失败 40 多次只剩「exit 1」，看不出是不是断网
    from memlog import paths
    s = Store()
    m = _inline_plugin(tmp_path, 'import json,sys\n'
                                 'print(json.dumps({"type":"error","message":"网络不可用：DNS"}))\n'
                                 'sys.exit(1)')
    assert run_poll(m, s, Whitelist(s))["outcome"] == "failed"
    assert s.health()[0]["last_error"] == "网络不可用：DNS（exit 1）"
    log = (paths.log_dir() / "inline.log").read_text(encoding="utf-8")
    assert "failed" in log and "原因：网络不可用：DNS" in log


# ---- 插件删除自己插入的事件（2026-11-03：Murmur 重新转写后，旧 id 的句子要能删掉） ----

def _delete(*ids, one=None):
    return json.dumps({"type": "delete", "id": one} if one else {"type": "delete", "ids": list(ids)})


def _allowed_handler(s, source_dir=ECHO):
    from memlog.plugin import Handler
    w = Whitelist(s)
    w.allowed_unit("echo", UNIT)
    s.set_conversation("echo", "PRJ", status="allowed", scope="all")
    return Handler(load_manifest(source_dir), s, w)


def test_a_plugin_can_delete_the_events_it_inserted(memlog_env):
    s = Store()
    h = _allowed_handler(s)
    h.handle_line(_event(TICKET_CONV, "m1", "第一条 deletable"))
    h.handle_line(_event(TICKET_CONV, "m2", "第二条"))
    h.handle_line(_delete(one="m1"))
    assert s.get("echo", "m1") is None and s.get("echo", "m2") is not None
    assert h.stats["deleted"] == 1
    h.handle_line(_delete("m2", "不存在的"))                    # 一次删多条；不存在的不算
    assert s.get("echo", "m2") is None and h.stats["deleted"] == 2


def test_a_plugin_cannot_delete_another_sources_events(memlog_env):
    from memlog.events import Event
    s = Store()
    s.upsert(Event(id="m1", source="slack", conversation={"id": "C1", "name": "x", "kind": "public"},
                   ts="2026-10-22T00:00:00+00:00", actor={"id": "u", "name": "u"}, text="别人的"))
    h = _allowed_handler(s)
    h.handle_line(_delete(one="m1"))
    assert s.get("slack", "m1") is not None and h.stats["deleted"] == 0


def test_deleting_also_removes_search_hits(memlog_env):
    from memlog.search import search_raw
    s = Store()
    h = _allowed_handler(s)
    h.handle_line(_event(TICKET_CONV, "m1", "独一无二的暗号蓝鲸出没"))
    assert search_raw(s.db, "蓝鲸") != []                      # 先确认搜得到，下面的「搜不到」才有意义
    h.handle_line(_delete(one="m1"))
    assert search_raw(s.db, "蓝鲸") == []


def test_malformed_delete_messages_are_counted_as_invalid(memlog_env):
    s = Store()
    h = _allowed_handler(s)
    for bad in ('{"type": "delete"}', '{"type": "delete", "id": ""}', '{"type": "delete", "ids": "m1"}',
                '{"type": "delete", "ids": [1, null]}'):
        h.handle_line(bad)
    assert h.stats["invalid"] == 4 and h.stats["deleted"] == 0


def test_deleting_works_even_when_the_unit_is_no_longer_allowed(memlog_env):
    # 取消勾选后，插件之前交过的记录该删还是能删（删自己的数据不涉及隐私边界）
    s = Store()
    h = _allowed_handler(s)
    h.handle_line(_event(TICKET_CONV, "m1", "x"))
    s.set_conversation("echo", "PRJ", status="denied")
    h.handle_line(_delete(one="m1"))
    assert s.get("echo", "m1") is None


def test_allowed_child_conversation_is_registered_without_becoming_a_whitelist_unit(memlog_env):
    from memlog.plugin import Handler
    s = Store()
    w = Whitelist(s)
    w.allowed_unit("echo", UNIT)
    s.set_conversation("echo", UNIT["id"], status="allowed", scope="all")
    h = Handler(load_manifest(ECHO), s, w)
    h.handle_line(_conversation(TICKET_CONV))
    rows = {r["conv_id"]: r for r in s.conversations("echo")}
    assert rows["PRJ-1"]["name"] == "登录问题" and rows["PRJ-1"]["listed"] == 0


def test_unallowed_child_conversation_is_not_registered(memlog_env):
    from memlog.plugin import Handler
    s = Store()
    h = Handler(load_manifest(ECHO), s, Whitelist(s))
    h.handle_line(_conversation(TICKET_CONV))
    assert [r["conv_id"] for r in s.conversations("echo")] == [UNIT["id"]]
