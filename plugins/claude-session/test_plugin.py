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
                         check=True).stdout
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
    ]) + "\n" + '{"type": "user", "uuid": "partial"')      # 最后一行还没写完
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
    with f.open("a") as fh:
        fh.write(', "sessionId": "s1", "timestamp": "2026-10-20T03:01:00Z", "message": {"content": "补全"}}\n')
    again = [m["event"]["id"] for m in run(tmp_path, cursor) if m["type"] == "event"]
    assert again == ["partial"]


def test_first_run_skips_old_messages_in_recent_file(tmp_path):
    proj = tmp_path / "p"
    proj.mkdir()
    (proj / "s.jsonl").write_text("\n".join([
        line(type="user", uuid="old", timestamp="2020-01-01T00:00:00Z", message={"content": "很早以前"}),
        line(type="user", uuid="new", timestamp="2999-01-01T00:00:00Z", message={"content": "最近"}),
    ]) + "\n")
    ids = [m["event"]["id"] for m in run(tmp_path, backfill_days="1") if m["type"] == "event"]
    assert ids == ["new"]


def test_memlog_repo_sessions_are_excluded(tmp_path):
    # 开发 memlog 的会话里有验收题和答案，不能进 memlog 的索引
    from memlog.filters import dev_project
    proj = tmp_path / f"-Users-me-{dev_project()}"
    proj.mkdir()
    (proj / "s.jsonl").write_text(line(type="user", uuid="x", message={"content": "验收题答案"}) + "\n")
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
    ]) + "\n")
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
    ]) + "\n")
    msgs = run(tmp_path)
    events = {m["event"]["id"]: m["event"] for m in msgs if m["type"] == "event"}
    assert list(events) == ["u1", "a1"]
    assert events["a1"]["extra"]["actions"] == [
        {"kind": "edit", "target": "/x/A.java"},
        {"kind": "commit", "target": "PRJ-104: fix rounding in totals"},
        {"kind": "tool", "target": "mcp__jira__jira_post /rest/api/3/issue/PRJ-104/comment"}]
    cursor = [m for m in msgs if m["type"] == "cursor"][0]["value"]
    assert cursor["pending"][str(f)] == [{"kind": "command", "target": "git push origin prj-104"}]

    with f.open("a") as fh:                       # 还没挂出去的动作留到下一轮，挂到下一条回复上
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
