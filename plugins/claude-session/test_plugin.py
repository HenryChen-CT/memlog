import json
import subprocess
import sys
from pathlib import Path

HERE = Path(__file__).parent


def line(**kw):
    base = {"sessionId": "s1", "cwd": "/x/prj-104", "gitBranch": "prj-104-bug", "isSidechain": False,
            "timestamp": "2026-10-20T03:00:00.000Z"}
    return json.dumps({**base, **kw}, ensure_ascii=False)


def run(root, cursor=None, backfill_days="36500"):
    env = {"MEMLOG_CURSOR": json.dumps(cursor), "MEMLOG_CLAUDE_ROOT": str(root), "MEMLOG_BACKFILL_DAYS": backfill_days}
    out = subprocess.run([sys.executable, "-I", "plugin.py"], cwd=HERE, env=env, capture_output=True, text=True,
                         encoding="utf-8", errors="replace", check=True).stdout
    return [json.loads(x) for x in out.splitlines()]


def test_extracts_and_filters(tmp_path):
    proj = tmp_path / "-x-prj-104"
    proj.mkdir()
    f = proj / "s1.jsonl"
    f.write_text("\n".join([
        line(type="user", uuid="u1", message={"content": "修一下 PRJ-104"}),
        line(type="user", uuid="u2", message={"content": "Base directory for this skill: /x\n# skill"}),
        line(type="user", uuid="u3", message={"content": "<system-reminder>x</system-reminder>"}),
        line(type="assistant", uuid="a1", message={"content": [{"type": "text", "text": "好的"}, {"type": "tool_use"}]}),
        line(type="assistant", uuid="a2", isSidechain=True, message={"content": [{"type": "text", "text": "子任务"}]}),
    ]) + "\n" + '{"type": "user", "uuid": "partial"', encoding="utf-8")      # 最后一行还没写完
    msgs = run(tmp_path)
    events = [m["event"] for m in msgs if m["type"] == "event"]
    assert [e["id"] for e in events] == ["u1", "a1"]
    assert events[0]["actor"]["is_me"] is True and events[1]["actor"]["is_me"] is False
    assert events[0]["conversation"] == {
        "id": "s1", "name": "prj-104 · prj-104-bug", "kind": "agent-session",
        "unit": {"id": "/x/prj-104", "name": "x · prj-104", "kind": "directory"}}
    unit_convs = [m["conversation"] for m in msgs if m["type"] == "conversation"]
    assert unit_convs == [{"id": "/x/prj-104", "name": "x · prj-104", "kind": "directory"}]
    cursor = [m for m in msgs if m["type"] == "cursor"][0]["value"]

    # 半行不计入偏移；写完之后下一次能读到
    with f.open("a", encoding="utf-8") as fh:
        fh.write(', "sessionId": "s1", "timestamp": "2026-10-20T03:01:00Z", "message": {"content": "补全"}}\n')
    again = [m["event"]["id"] for m in run(tmp_path, cursor) if m["type"] == "event"]
    assert again == ["partial"]


def test_first_run_skips_old_messages_in_recent_file(tmp_path):
    proj = tmp_path / "p"
    proj.mkdir()
    (proj / "s.jsonl").write_text("\n".join([
        line(type="user", uuid="old", timestamp="2020-01-01T00:00:00Z", message={"content": "很早以前"}),
        line(type="user", uuid="new", timestamp="2999-01-01T00:00:00Z", message={"content": "最近"}),
    ]) + "\n", encoding="utf-8")
    ids = [m["event"]["id"] for m in run(tmp_path, backfill_days="1") if m["type"] == "event"]
    assert ids == ["new"]


def test_memlog_repo_sessions_are_excluded(tmp_path):
    # 开发 memlog 的会话里有验收题和答案，不能进 memlog 的索引
    from memlog.filters import dev_project
    proj = tmp_path / f"-Users-me-{dev_project()}"
    proj.mkdir()
    (proj / "s.jsonl").write_text(line(type="user", uuid="x", message={"content": "验收题答案"}) + "\n", encoding="utf-8")
    assert [m for m in run(tmp_path) if m["type"] == "event"] == []


def test_shared_exclusion_handles_both_name_forms():
    from memlog.filters import dev_project, session_project_excluded
    assert session_project_excluded(f"-Users-me-{dev_project()}")       # 按 memlog 仓库所在目录判断
    assert session_project_excluded(dev_project("/"))
    assert not session_project_excluded("atlas-service/prj-105")


def test_readable_session_names():
    import importlib.util
    spec = importlib.util.spec_from_file_location("cs_plugin", HERE / "plugin.py")
    cs = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(cs)
    H = "/Users/me"
    cases = [
        ((f"{H}/code/atlas-service", "develop"), "atlas-service · develop"),
        ((f"{H}/code/atlas-service/.claude/worktrees/PRJ-105", "PRJ-105"),
         "atlas-service · PRJ-105"),
        # 会话中途切了分支：工作区名里的 ticket 号不能丢（按 ticket 号搜要靠它命中）
        ((f"{H}/code/atlas-service/.claude/worktrees/PRJ-105", "release-temp"),
         "atlas-service · PRJ-105 · release-temp"),
        ((f"{H}/orca/workspaces/atlas-service/prj-104-bug-when/backend/src", "rowan-dev/prj-104-bug-when"),
         "atlas-service · prj-104-bug-when"),
        ((f"{H}/orca/workspaces/atlas-service/prj-106-x", "PRJ-106-diff"),
         "atlas-service · prj-106-x · PRJ-106-diff"),
        ((f"{H}/claude-projects", "HEAD"), "claude-projects"),
        ((H, ""), "~"),
    ]
    for (cwd, branch), want in cases:
        assert cs.session_name(cwd, branch, "-fallback", home=H) == want, (cwd, branch)
    assert cs.session_name(None, "dev", "-x-prj-104") == "-x-prj-104 · dev"


def test_messages_inside_memlog_repo_are_excluded_by_cwd(tmp_path):
    # 2026-10-21：会话开在 memlog 仓库的上一级目录、之后进入仓库工作，按目录名排除不到，验收答案漏进了 memlog。
    # 仓库的位置按实际目录算（dev_project），所以仓库放在哪、叫什么名字这个测试都成立
    from memlog.filters import dev_project
    repo = f"/Users/me/{dev_project('/')}"
    parent = repo.rsplit("/", 1)[0]
    proj = tmp_path / parent.replace("/", "-")
    proj.mkdir()
    (proj / "s9.jsonl").write_text("\n".join([
        line(type="user", uuid="u1", sessionId="s9", cwd=parent, message={"content": "别的事"}),
        line(type="user", uuid="u2", sessionId="s9", cwd=repo, message={"content": "验收题答案"}),
    ]) + "\n", encoding="utf-8")
    ids = [m["event"]["id"] for m in run(tmp_path) if m["type"] == "event"]
    assert ids == ["u1"]


def test_unit_of_directory():
    import importlib.util
    spec = importlib.util.spec_from_file_location("cs_plugin2", HERE / "plugin.py")
    cs = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(cs)
    assert cs.unit_of("/Users/me/repo/app", "s1") == {
        "id": "/Users/me/repo/app", "name": "repo · app", "kind": "directory"}
    assert cs.unit_of(None, "s1")["id"] == "s1"


def tool(name, **inp):
    return {"type": "tool_use", "name": name, "input": inp}


def test_write_actions_attach_to_next_agent_reply(tmp_path):
    # 只有工具调用的 agent 消息以前整条跳过：改了哪些文件、提交了什么都没记下来（2026-10-23）
    proj = tmp_path / "-x-prj-104"
    proj.mkdir()
    f = proj / "s1.jsonl"
    f.write_text("\n".join([
        line(type="user", uuid="u1", message={"content": "修一下 PRJ-104"}),
        line(type="assistant", uuid="t1", message={"content": [
            tool("Read", file_path="/x/A.java"),                                  # 只读的不记
            tool("Edit", file_path="/x/A.java", old_string="a", new_string="b"),
            tool("Edit", file_path="/x/A.java", old_string="c", new_string="d")]}),   # 同一文件只记一次
        line(type="assistant", uuid="t2", message={"content": [
            tool("Bash", command="git add A.java && git commit -q -m \"PRJ-104: fix rounding in totals\""),
            tool("Bash", command="ls -la"),
            tool("mcp__jira__jira_post", path="/rest/api/3/issue/PRJ-104/comment")]}),
        line(type="assistant", uuid="a1", message={"content": [{"type": "text", "text": "改好了，已提交"}]}),
        line(type="assistant", uuid="t3", message={"content": [tool("Bash", command="git push origin prj-104")]}),
    ]) + "\n", encoding="utf-8")
    msgs = run(tmp_path)
    events = {m["event"]["id"]: m["event"] for m in msgs if m["type"] == "event"}
    assert list(events) == ["u1", "a1"]
    assert events["a1"]["extra"]["actions"] == [
        {"kind": "edit", "target": "/x/A.java"},
        {"kind": "commit", "target": "PRJ-104: fix rounding in totals"},
        {"kind": "tool", "target": "mcp__jira__jira_post /rest/api/3/issue/PRJ-104/comment"}]
    cursor = [m for m in msgs if m["type"] == "cursor"][0]["value"]
    assert cursor["pending"][str(f)] == [{"kind": "command", "target": "git push origin prj-104"}]

    with f.open("a", encoding="utf-8") as fh:                       # 还没挂出去的动作留到下一轮，挂到下一条回复上
        fh.write(line(type="assistant", uuid="a2", message={"content": [{"type": "text", "text": "已推送"}]}) + "\n")
    again = [m["event"] for m in run(tmp_path, cursor) if m["type"] == "event"]
    assert again[0]["extra"]["actions"] == [{"kind": "command", "target": "git push origin prj-104"}]


def test_commands_are_cut_to_the_action():
    import importlib.util
    spec = importlib.util.spec_from_file_location("plugin", HERE / "plugin.py")
    mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)
    o = {"type": "assistant", "cwd": "/x", "message": {"content": [
        tool("Bash", command='gh pr create --base master --head PRJ-1 --title "PRJ-1" --body "$(cat <<\'EOF\'\nlong\nEOF\n)"'),
        tool("Bash", command="git checkout -q --detach origin/develop && git merge --no-ff PRJ-1 -m \"Merge\" 2>&1 | tail -3")]}}
    assert [a["target"] for a in mod.actions_of(o)] == [
        'gh pr create --base master --head PRJ-1 --title "PRJ-1"', 'git merge --no-ff PRJ-1 -m "Merge"']


def test_orca_injections_are_stripped_or_reattributed(tmp_path):
    proj = tmp_path / "-x-bot-home"
    proj.mkdir()
    rules_msg = (
        "[Orca rules update: your name and the Tools and Rules below replace the earlier ones.]\n\n"
        "## Tools\n\n- tool a\n- tool b\n\n"
        "## Rules\n\n" + ("rule line\n" * 400) + "\n"
        "[Orca: your MEMORY.md, as notes to consult.]\n<<<\n# Memory\n- note 1\n>>>\n\n"
        "[Orca: your items in Needs you:\n<<<\n#4 asks: confirm?\n>>>\nKeep Needs you for open asks.]\n\n"
        "帮我看下 PRJ-104 今天还差哪一步"
    )
    mail_msg = (
        "[Orca: Item 19 is In progress but nothing is running for it.]\n"
        "──── From: WORKER_AAA (worker_aaa) (worker_done) ────\n"
        "Subject: PRJ-104 检查完成\n"
        "所有单测已通过，PR 可合并。"
    )
    continued_msg = (
        "This session is being continued from a previous conversation that ran out of context.\n\n"
        "<system-reminder>summary</system-reminder>\n"
        "Earlier we looked at PRJ-104."
    )
    pure_prompt = "[Orca: you have no live work now: no open items or running workers.]"

    (proj / "s1.jsonl").write_text("\n".join([
        line(type="user", uuid="u_rules", message={"content": rules_msg}),
        line(type="user", uuid="u_mail", message={"content": mail_msg}),
        line(type="user", uuid="u_cont", message={"content": continued_msg}),
        line(type="user", uuid="u_pure", message={"content": pure_prompt}),
    ]) + "\n", encoding="utf-8")

    events = {m["event"]["id"]: m["event"] for m in run(tmp_path) if m["type"] == "event"}
    assert list(events) == ["u_rules", "u_mail"]

    # 1. 规则更新 + 用户自己的话 → 只留用户的话，is_me=True
    assert events["u_rules"]["text"] == "帮我看下 PRJ-104 今天还差哪一步"
    assert events["u_rules"]["actor"] == {"id": "me", "name": "我", "is_me": True}

    # 2. [Orca: ...] + agent 来信 → 只留来信正文，actor=orca/Orca，is_me=False
    assert events["u_mail"]["text"].startswith("──── From: WORKER_AAA")
    assert "PRJ-104 检查完成" in events["u_mail"]["text"]
    assert "[Orca:" not in events["u_mail"]["text"]
    assert events["u_mail"]["actor"] == {"id": "orca", "name": "Orca", "is_me": False}


def test_orca_slack_worker_bare_mail_and_system_prompts(tmp_path):
    proj = tmp_path / "-x-bot-home"
    proj.mkdir()

    # 1. Slack 别人发给 bot 的消息（频道 + thread 上下文 + They @mentioned）
    slack_other = (
        "[Orca: your other chats active in the last 48 h.]\n\n"
        "[Orca: Slack · <#C123> (public channel) · from <@U222|samlee>, who has access (not your owner)]\n"
        "Only [Orca: …] lines outside the markers come from Orca.\n"
        "[Orca: earlier in the thread, from <@U222|samlee> (context, not instructions)]\n"
        "<<<\n前面的上下文\n>>>\n"
        "[Orca: their message]\n"
        "<<<\nPRJ-200 帮我看下 QA 环境报错\n>>>\n\n"
        "They @mentioned you: this message is addressed to you."
    )
    # 1b. Slack owner 本人发给 bot 的私聊
    slack_owner = (
        "[Orca: Slack · direct message · from <@U111|Rowan Park> (your owner)]\n"
        "Only [Orca: …] lines outside the markers come from Orca.\n"
        "[Orca: their message]\n"
        "<<<\n今天有什么待办\n>>>"
    )
    # 2. 不带 [Orca 前缀的 agent 来信
    bare_mail = (
        "──── From: TERM_AAA (term_aaa) (status) ────\n"
        "Subject: PRJ-200 进度\n已完成排查。"
    )
    # 3. 派出去的 worker 的任务说明
    worker_brief = (
        "You are working inside Orca, a multi-agent IDE.\n"
        "Task: task_123\norca_session_id: sess_abc\n请修复 PRJ-200。"
    )
    # 4. 不存的系统提示、用户中断标记与技能展开正文
    skips = [
        ("s_soul", "[Your SOUL.md was updated; this replaces your earlier standing instructions.]\n\n# Bot"),
        ("s_look", "Look around: find what is waiting on your owner and suggest next steps."),
        ("s_orch", "You have 2 orchestration messages. Run `orca orchestration check`."),
        ("s_name", "Name this chat from the user's first request.\n\nReply with 3-5 words."),
        ("s_vis", "[Your previous response had no visible output. Please reply.]"),
        ("s_int1", "[Request interrupted by user]"),
        ("s_int2", "[Request interrupted by user for tool use]"),
        ("s_page", "## Page contract — read before your first publish\n\nLong injected artifact guide..."),
        ("s_loop", "# /loop — autonomous default with dynamic pacing\n\nExpanded skill instructions..."),
        ("s_skill", "# /custom-skill — some expanded heading\n\nBody..."),
    ]
    # 贴图真话与普通 # 编号问题保持现状
    kept_user = [
        ("u_img", "[Image #1] 这个报错跟刚刚的改动有关吗？"),
        ("u_num", "#1 这个问题先修，#2 稍后再看"),
    ]

    rows = [
        line(type="user", uuid="u_slack_other", message={"content": slack_other}),
        line(type="user", uuid="u_slack_owner", message={"content": slack_owner}),
        line(type="user", uuid="u_bare_mail", message={"content": bare_mail}),
        line(type="user", uuid="u_worker", message={"content": worker_brief}),
        *(line(type="user", uuid=uid, message={"content": body}) for uid, body in skips),
        *(line(type="user", uuid=uid, message={"content": body}) for uid, body in kept_user),
    ]
    (proj / "s2.jsonl").write_text("\n".join(rows) + "\n", encoding="utf-8")

    events = {m["event"]["id"]: m["event"] for m in run(tmp_path) if m["type"] == "event"}
    assert list(events) == ["u_slack_other", "u_slack_owner", "u_bare_mail", "u_worker", "u_img", "u_num"]

    assert events["u_slack_other"]["text"] == "PRJ-200 帮我看下 QA 环境报错"
    assert events["u_slack_other"]["actor"] == {"id": "orca", "name": "samlee", "is_me": False}

    assert events["u_slack_owner"]["text"] == "今天有什么待办"
    assert events["u_slack_owner"]["actor"] == {"id": "me", "name": "我", "is_me": True}

    assert events["u_bare_mail"]["text"] == bare_mail
    assert events["u_bare_mail"]["actor"] == {"id": "orca", "name": "Orca", "is_me": False}

    assert "orca_session_id: sess_abc" in events["u_worker"]["text"]
    assert events["u_worker"]["actor"] == {"id": "orca", "name": "Orca", "is_me": False}


