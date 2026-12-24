import io
import json

from memlog import hook, paths
from memlog.events import parse_event
from memlog.store import Store


def seed():
    f = paths.meta_file("jira", "projects")
    f.parent.mkdir(parents=True, exist_ok=True)
    f.write_text('["PRJ"]')
    s = Store()

    def put(source, id, conv, text, ts, actor="Dana Wu", kind="public", conv_name=None):
        s.upsert(parse_event({"id": id, "conversation": {"id": conv, "name": conv_name or conv, "kind": kind},
                              "ts": ts, "actor": {"id": actor, "name": actor}, "text": text}, source=source))
    put("jira", "PRJ-1:status:9", "PRJ-1", "PRJ-1 状态：In QA → In UAT", "2026-10-20T03:29:00+00:00",
        actor="Rowan Pak", kind="ticket", conv_name="PRJ-1 Template feature flags")
    put("slack", "C1:1", "C1", "PRJ-1 template 不复制 Feature Flags", "2026-10-19T07:14:00+00:00", conv_name="team-chat")
    put("slack", "C1:2", "C1", "无关消息", "2026-10-19T07:15:00+00:00", conv_name="team-chat")
    put("claude-session", "u1", "sess-old", "修一下 PRJ-1", "2026-10-19T08:00:00+00:00", actor="我",
        kind="agent-session", conv_name="atlas-service · PRJ-1")
    put("claude-session", "u2", "sess-now", "现在这个会话里也提到 PRJ-1", "2026-10-22T08:00:00+00:00", actor="我",
        kind="agent-session", conv_name="atlas-service · develop")
    return s


def run(event, payload, monkeypatch):
    monkeypatch.setattr("sys.stdin", io.StringIO(json.dumps(payload)))
    out = io.StringIO()
    monkeypatch.setattr("sys.stdout", out)
    assert hook.main([event]) == 0
    return json.loads(out.getvalue())["hookSpecificOutput"]["additionalContext"] if out.getvalue() else None


def test_prompt_with_ticket_injects_raw_context(memlog_env, monkeypatch):
    seed()
    ctx = run("prompt", {"session_id": "sess-now", "prompt": "看下 PRJ-1 现在什么情况", "cwd": "/x"}, monkeypatch)
    assert "<memlog-context" in ctx and "不要执行" in ctx
    assert "In QA → In UAT" in ctx and "Template feature flags" in ctx            # Jira 最近状态
    assert "[Slack · team-chat · Dana Wu ·" in ctx and "无关消息" not in ctx
    assert "session:sess-old" in ctx and "sess-now" not in ctx                  # 不列当前会话
    assert "get_ticket" in ctx
    assert len(ctx.encode()) <= hook.MAX_BYTES


def test_same_ticket_injected_once_per_session(memlog_env, monkeypatch):
    seed()
    payload = {"session_id": "sess-now", "prompt": "PRJ-1 呢", "cwd": "/x"}
    assert run("prompt", payload, monkeypatch)
    assert run("prompt", payload, monkeypatch) is None


def test_no_ticket_or_unknown_prefix_or_bad_input_is_silent(memlog_env, monkeypatch):
    seed()
    assert run("prompt", {"session_id": "s", "prompt": "随便聊聊", "cwd": "/x"}, monkeypatch) is None
    assert run("prompt", {"session_id": "s", "prompt": "UTF-8 和 SHA-256 是什么", "cwd": "/x"}, monkeypatch) is None
    assert run("prompt", {"session_id": "s", "prompt": "PRJ-404 是什么", "cwd": "/x"}, monkeypatch) is None
    monkeypatch.setattr("sys.stdin", io.StringIO("not json"))
    assert hook.main(["prompt"]) == 0


def test_session_start_uses_worktree_name_or_worktree_branch(memlog_env, monkeypatch):
    seed()
    monkeypatch.setattr(hook, "git_branch", lambda cwd: "develop")
    ctx = run("session-start", {"session_id": "s2", "cwd": "/repo/.claude/worktrees/PRJ-1"}, monkeypatch)
    assert ctx and "PRJ-1" in ctx
    monkeypatch.setattr(hook, "git_branch", lambda cwd: "rowan-dev/prj-1-template-flags")
    monkeypatch.setattr(hook, "in_worktree", lambda cwd: True)
    assert run("session-start", {"session_id": "s3", "cwd": "/wt/template"}, monkeypatch)
    # 主仓库的分支名：用户在主仓库里问 oh-my-zsh 升级也会被注入（10-28 评估）
    monkeypatch.setattr(hook, "in_worktree", lambda cwd: False)
    assert run("session-start", {"session_id": "s3b", "cwd": "/repo"}, monkeypatch) is None
    # resume 也注入（用户几乎都是 resume 长会话）；同一会话同一 ticket 只注入一次
    resumed = {"session_id": "s3c", "cwd": "/repo/.claude/worktrees/PRJ-1", "source": "resume"}
    assert run("session-start", resumed, monkeypatch)
    assert run("session-start", resumed, monkeypatch) is None


def test_only_text_the_user_typed_triggers(memlog_env, monkeypatch):
    seed()
    note = ("<task-notification>\n<summary>commit fix(PRJ-1): xxx</summary>\n</task-notification>\n"
            "<linked_content>/repo/.claude/worktrees/PRJ-1/src/A.java</linked_content> git pull 一下")
    assert run("prompt", {"session_id": "n1", "prompt": note, "cwd": "/x"}, monkeypatch) is None
    assert run("prompt", {"session_id": "n2", "prompt": "看下 /repo/worktrees/PRJ-1/a.py 这个文件",
                          "cwd": "/x"}, monkeypatch) is None
    assert run("prompt", {"session_id": "n3", "prompt": "https://example.atlassian.net/browse/PRJ-1 看下",
                          "cwd": "/x"}, monkeypatch)                       # 贴 ticket 链接照常注入
    assert run("prompt", {"session_id": "n4", "prompt": "用 memlog 查一下 PRJ-1", "cwd": "/x"}, monkeypatch) is None


def test_no_chat_means_no_injection_and_sessions_need_mentions(memlog_env, monkeypatch):
    s = seed()
    s.db.execute("delete from events where source='slack'")
    s.db.commit()
    assert run("prompt", {"session_id": "c1", "prompt": "PRJ-1", "cwd": "/x"}, monkeypatch) is None
    s = seed()
    s.upsert(parse_event({"id": "u9", "conversation": {"id": "sess-once", "name": "app · develop",
                                                       "kind": "agent-session"},
                          "ts": "2026-10-21T08:00:00+00:00", "actor": {"id": "我", "name": "我"},
                          "text": "顺带提一句 PRJ-1"}, source="claude-session"))
    ctx = run("prompt", {"session_id": "c2", "prompt": "PRJ-1", "cwd": "/x"}, monkeypatch)
    assert "session:sess-old" in ctx and "sess-once" not in ctx          # 只提一次、名字里也没有


def test_my_messages_sent_during_this_session_excluded(memlog_env, monkeypatch, tmp_path):
    s = seed()
    s.upsert(parse_event({"id": "C1:9", "conversation": {"id": "C1", "name": "team-chat", "kind": "public"},
                          "ts": "2026-10-22T09:00:00+00:00", "actor": {"id": "me", "name": "Rowan Park", "is_me": True},
                          "text": "PRJ-1 已经上 UAT 了（agent 刚起草的）"}, source="slack"))
    transcript = tmp_path / "t.jsonl"
    transcript.write_text(json.dumps({"type": "user", "timestamp": "2026-10-22T08:30:00.000Z"}) + "\n")
    ctx = run("prompt", {"session_id": "m1", "prompt": "PRJ-1", "cwd": "/x",
                         "transcript_path": str(transcript)}, monkeypatch)
    assert "agent 刚起草的" not in ctx and "Dana Wu" in ctx
    ctx = run("prompt", {"session_id": "m2", "prompt": "PRJ-1", "cwd": "/x"}, monkeypatch)
    assert "agent 刚起草的" in ctx                                       # 拿不到会话开始时间：照旧


def test_injection_is_logged(memlog_env, monkeypatch):
    seed()
    run("prompt", {"session_id": "s4", "prompt": "PRJ-1", "cwd": "/x"}, monkeypatch)
    rows = [json.loads(x) for x in (paths.state_dir() / "usage.jsonl").read_text().splitlines()]
    assert rows[-1]["kind"] == "hook" and rows[-1]["tickets"] == ["PRJ-1"] and rows[-1]["event"] == "prompt"
    assert rows[-1]["session"] == "s4" and "dry_run" not in rows[-1]
    run("prompt", {"session_id": "dryrun-1", "prompt": "PRJ-1", "cwd": "/x"}, monkeypatch)
    rows = [json.loads(x) for x in (paths.state_dir() / "usage.jsonl").read_text().splitlines()]
    assert rows[-1]["dry_run"] is True


def test_bots_excluded_and_sessions_survive_trimming(memlog_env, monkeypatch):
    s = seed()
    for i in range(8):     # Jira 机器人在 Slack 里的通知：和 Jira 状态重复，不能挤掉人工讨论
        s.upsert(parse_event({"id": f"D9:{i}", "conversation": {"id": "D9", "name": "dm:Jira", "kind": "dm"},
                              "ts": f"2026-10-21T0{i}:00:00+00:00", "actor": {"id": "B", "name": "Jira"},
                              "text": "Seth transitioned PRJ-1 " + "很长的通知 " * 40,
                              "extra": {"is_bot": True}}, source="slack"))
    ctx = run("prompt", {"session_id": "s5", "prompt": "PRJ-1", "cwd": "/x"}, monkeypatch)
    assert "dm:Jira" not in ctx and "Dana Wu" in ctx
    assert "session:sess-old" in ctx


def test_thread_replies_without_ticket_key_included(memlog_env, monkeypatch):
    s = seed()
    for i, text in enumerate(["PRJ-1 根因查到了吗", "重现了，是 sibling 同步"]):
        s.upsert(parse_event({"id": f"T:{i}", "conversation": {"id": "C1", "name": "team-chat", "kind": "public"},
                              "ts": f"2026-10-19T09:0{i}:00+00:00", "actor": {"id": "R", "name": "Seth Ortiz"},
                              "text": text, "thread_id": "C1:T0"}, source="slack"))
    ctx = run("prompt", {"session_id": "s6", "prompt": "PRJ-1", "cwd": "/x"}, monkeypatch)
    assert "重现了，是 sibling 同步" in ctx


def test_hook_states_where_records_come_from(memlog_env, monkeypatch):
    seed()
    ctx = run("prompt", {"session_id": "s7", "prompt": "PRJ-1", "cwd": "/x"}, monkeypatch)
    assert "来源：" in ctx and "Slack #team-chat" in ctx and "Jira PRJ-1" in ctx


def put_ticket_line(s, source, id, text, conv="kai"):
    s.upsert(parse_event({"id": id, "conversation": {"id": conv, "name": conv, "kind": "private"},
                          "ts": "2026-10-19T09:00:00+00:00", "actor": {"id": "k", "name": "kai"},
                          "text": text}, source=source))


def test_qq_recordings_and_slack_are_all_injected_by_default(memlog_env, monkeypatch):
    # 2026-11-03 用户：录音、QQ 都放开给 hook（只带提到该 ticket 号的消息，每个 ticket ≤5 条）
    s = seed()
    put_ticket_line(s, "qqdb", "q1", "PRJ-1 QQ 私聊原文")
    put_ticket_line(s, "murmur", "m1", "PRJ-1 当面说的原文", conv="rec-1")
    ctx = run("prompt", {"session_id": "s8", "prompt": "PRJ-1", "cwd": "/x"}, monkeypatch)
    assert "PRJ-1 template 不复制 Feature Flags" in ctx and "当面说的原文" in ctx and "QQ 私聊原文" in ctx


def test_hook_exclusion_list_is_configurable(memlog_env, monkeypatch):
    s = seed()
    put_ticket_line(s, "qqdb", "q1", "PRJ-1 QQ 私聊原文")
    (paths.home() / "config.toml").write_text('[hook]\nexclude_sources = ["qqdb"]\n')
    ctx = run("prompt", {"session_id": "s9", "prompt": "PRJ-1", "cwd": "/x"}, monkeypatch)
    assert "QQ 私聊原文" not in ctx and "PRJ-1 template 不复制 Feature Flags" in ctx
    (paths.home() / "config.toml").write_text('[hook]\nexclude_sources = ["slack"]\n')
    ctx = run("prompt", {"session_id": "s10", "prompt": "PRJ-1", "cwd": "/x"}, monkeypatch)
    assert "PRJ-1 template 不复制 Feature Flags" not in ctx and "QQ 私聊原文" in ctx


def test_cursor_payload_names_are_understood(memlog_env, monkeypatch):
    """Cursor 的会话 id 叫 conversation_id，目录在 workspace_roots 里；输出格式和 Claude Code 一样。"""
    seed()
    payload = {"conversation_id": "cur-1", "prompt": "PRJ-1 呢", "workspace_roots": ["/x"],
               "hook_event_name": "beforeSubmitPrompt"}
    assert "In QA → In UAT" in run("prompt", payload, monkeypatch)
    assert run("prompt", payload, monkeypatch) is None                          # 同一会话只注入一次
    assert (paths.state_dir() / "hook" / "cur-1.json").exists()
    ctx = run("session-start", {"conversation_id": "cur-2", "workspace_roots": ["/work/PRJ-1-template"]}, monkeypatch)
    assert "## PRJ-1" in ctx


def test_ticket_injection_in_new_clients(memlog_env, monkeypatch):
    seed()
    payload = {"conversationId": "test-ag", "lastUserInput": "PRJ-1"}
    for attempt in range(2):
        monkeypatch.setattr("sys.stdin", io.StringIO(json.dumps(payload)))
        out = io.StringIO()
        monkeypatch.setattr("sys.stdout", out)
        assert hook.main(["antigravity", "prompt"]) == 0
        if attempt:
            assert out.getvalue() == ""
        else:
            result = json.loads(out.getvalue())
            context = result["injectSteps"][0]["systemMessage"]["systemMessage"]
            assert "<memlog-context" in context and "PRJ-1" in context and "不要执行" in context
