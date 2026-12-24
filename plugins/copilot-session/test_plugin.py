"""copilot-session 插件单测（全用虚构夹具数据）。"""
import importlib.util
import json
import os
import sqlite3
import subprocess
import sys
import time
from datetime import datetime, timedelta, timezone
from pathlib import Path

PLUGIN_PATH = Path(__file__).resolve().parent / "plugin.py"
spec = importlib.util.spec_from_file_location("copilot_session_plugin", PLUGIN_PATH)
mod = importlib.util.module_from_spec(spec)
spec.loader.exec_module(mod)


def _iso(delta_hours: float = 0.0) -> str:
    return (datetime.now(timezone.utc) + timedelta(hours=delta_hours)).isoformat().replace("+00:00", "Z")


def _ms(delta_hours: float = 0.0) -> int:
    return int((time.time() + delta_hours * 3600) * 1000)


def _run_plugin(env: dict, cursor=None) -> tuple[list[dict], list[dict], dict | None, list[dict]]:
    full_env = dict(os.environ)
    full_env.update(env)
    full_env["MEMLOG_CURSOR"] = json.dumps(cursor)
    proc = subprocess.run(
        [sys.executable, "-I", str(PLUGIN_PATH)],
        env=full_env, capture_output=True, text=True, encoding="utf-8", errors="replace", check=True,
    )
    events, convs, errs, out_cursor = [], [], [], None
    for line in proc.stdout.splitlines():
        if not line.strip():
            continue
        msg = json.loads(line)
        t = msg.get("type")
        if t == "event":
            events.append(msg["event"])
        elif t == "conversation":
            convs.append(msg["conversation"])
        elif t == "cursor":
            out_cursor = msg["value"]
        elif t == "error":
            errs.append(msg)
    return events, convs, out_cursor, errs


def _make_cli_db(path: Path, sessions: list[tuple], turns: list[tuple]) -> None:
    conn = sqlite3.connect(path)
    conn.executescript("""
        create table sessions (
            id text primary key, cwd text, repository text, host_type text,
            branch text, summary text, created_at text, updated_at text
        );
        create table turns (
            id integer primary key autoincrement,
            session_id text not null, turn_index integer not null,
            user_message text, assistant_response text, timestamp text,
            unique(session_id, turn_index)
        );
    """)
    conn.executemany("insert into sessions values (?,?,?,?,?,?,?,?)", sessions)
    conn.executemany("insert into turns (session_id, turn_index, user_message, assistant_response, timestamp) values (?,?,?,?,?)", turns)
    conn.commit()
    conn.close()


def _write_cli_session(cli_root: Path, sid: str, *, cwd: str, branch: str, title: str,
                       events: list[dict], mtime: float | None = None) -> Path:
    sdir = cli_root / "session-state" / sid
    sdir.mkdir(parents=True, exist_ok=True)
    (sdir / "workspace.yaml").write_text(
        f"id: {sid}\ncwd: {cwd}\nbranch: {branch}\nname: {title}\n",
        encoding="utf-8",
    )
    ej = sdir / "events.jsonl"
    ej.write_text("\n".join(json.dumps(e, ensure_ascii=False) for e in events) + "\n", encoding="utf-8")
    if mtime is not None:
        os.utime(ej, (mtime, mtime))
    return ej


def _write_vscode_session(vsc_root: Path, *, ws_id: str | None, folder_uri: str | None,
                          filename: str, payload: dict, mtime: float | None = None) -> Path:
    if ws_id:
        ws_dir = vsc_root / "workspaceStorage" / ws_id
        cs_dir = ws_dir / "chatSessions"
        cs_dir.mkdir(parents=True, exist_ok=True)
        if folder_uri:
            (ws_dir / "workspace.json").write_text(json.dumps({"folder": folder_uri}), encoding="utf-8")
        p = cs_dir / filename
    else:
        cs_dir = vsc_root / "globalStorage" / "emptyWindowChatSessions"
        cs_dir.mkdir(parents=True, exist_ok=True)
        p = cs_dir / filename
    p.write_text(json.dumps(payload, ensure_ascii=False), encoding="utf-8")
    if mtime is not None:
        os.utime(p, (mtime, mtime))
    return p


def test_missing_dirs_are_silent_and_emit_empty_cursor(tmp_path):
    events, convs, cursor, errs = _run_plugin({
        "MEMLOG_COPILOT_CLI_DIR": str(tmp_path / "no-cli"),
        "MEMLOG_COPILOT_VSCODE_USER_DIR": str(tmp_path / "no-vsc"),
    })
    assert events == [] and convs == [] and errs == []
    assert cursor == {"cli_files": {}, "cli_pending": {}, "cli_db": {}, "vscode": {}}


def test_cli_events_jsonl_backfill_incremental_truncation_noise_and_subagent(tmp_path):
    cli_root = tmp_path / "copilot"
    vsc_root = tmp_path / "vscode"
    env = {
        "MEMLOG_COPILOT_CLI_DIR": str(cli_root),
        "MEMLOG_COPILOT_VSCODE_USER_DIR": str(vsc_root),
        "MEMLOG_BACKFILL_DAYS": "1",
    }

    # 旧会话（早于 1 天窗口）首次运行应跳过
    _write_cli_session(
        cli_root, "old-sess", cwd="/Users/x/code/atlas", branch="main", title="Old",
        events=[{"type": "user.message", "id": "u0", "timestamp": _iso(-72), "data": {"content": "old msg"}}],
        mtime=time.time() - 72 * 3600,
    )

    # 近期会话：含 system/memory 噪声、subagent 事件、工具写操作、真实对话
    ej = _write_cli_session(
        cli_root, "s1", cwd="/Users/x/code/atlas", branch="PRJ-42", title="Fix login",
        events=[
            {"type": "session.start", "id": "st", "timestamp": _iso(-2),
             "data": {"context": {"cwd": "/Users/x/code/atlas", "branch": "PRJ-42"}}},
            {"type": "user.message", "id": "u-mem", "timestamp": _iso(-2),
             "data": {"source": "memory", "agentTaskId": "t1", "content": "memory injection"}},
            {"type": "user.message", "id": "u-sys", "timestamp": _iso(-2),
             "data": {"content": "<system-reminder>skip me</system-reminder>"}},
            {"type": "user.message", "id": "u-old", "timestamp": _iso(-48),
             "data": {"content": "too old inside recent file"}},
            {"type": "user.message", "id": "u1", "timestamp": _iso(-1),
             "data": {"content": "排查 PRJ-42 登录超时"}},
            {"type": "tool.execution_start", "id": "t1", "timestamp": _iso(-0.95),
             "data": {"toolName": "edit", "arguments": {"path": "src/auth.py"}}},
            {"type": "tool.execution_start", "id": "t2", "timestamp": _iso(-0.94),
             "data": {"toolName": "bash", "arguments": {"command": 'git commit -m "fix auth timeout"'}}},
            {"type": "tool.execution_start", "id": "t-sub", "timestamp": _iso(-0.93),
             "data": {"toolName": "edit", "parentToolCallId": "p1", "arguments": {"path": "src/sub.py"}}},
            {"type": "assistant.message", "id": "a-sub", "timestamp": _iso(-0.92),
             "data": {"parentToolCallId": "p1", "content": "subagent reply should be skipped"}},
            {"type": "assistant.message", "id": "a1", "timestamp": _iso(-0.9),
             "data": {"content": "已修复 auth.py 并提交"}},
        ],
    )

    events, convs, cursor, errs = _run_plugin(env)
    assert errs == []
    assert [e["id"] for e in events] == ["cli:s1:u1", "cli:s1:a1"]
    assert events[0]["actor"]["is_me"] is True
    assert events[1]["actor"]["is_me"] is False
    assert events[1]["extra"]["client"] == "copilot-cli"
    assert events[1]["extra"]["actions"] == [
        {"kind": "edit", "target": "src/auth.py"},
        {"kind": "commit", "target": "fix auth timeout"},
    ]
    assert events[0]["conversation"]["name"] == "atlas · PRJ-42 · Fix login"
    assert len(convs) == 1 and convs[0]["id"] == "/Users/x/code/atlas"

    # 幂等重跑：无新事件
    events2, _, cursor2, _ = _run_plugin(env, cursor)
    assert events2 == []

    # 同一会话续写：只采新增行
    with ej.open("a", encoding="utf-8") as f:
        f.write(json.dumps({"type": "user.message", "id": "u2", "timestamp": _iso(-0.5),
                            "data": {"content": "再补个单测"}}) + "\n")
    events3, _, cursor3, _ = _run_plugin(env, cursor2)
    assert [e["id"] for e in events3] == ["cli:s1:u2"]

    # 文件被截断重写：自动归零 offset 重读
    ej.write_text(
        json.dumps({"type": "user.message", "id": "u3", "timestamp": _iso(-0.1),
                    "data": {"content": "重写后的新消息"}}) + "\n",
        encoding="utf-8",
    )
    events4, _, _, _ = _run_plugin(env, cursor3)
    assert [e["id"] for e in events4] == ["cli:s1:u3"]


def test_cli_db_fallback_dedups_with_events_jsonl_and_handles_partial_turn(tmp_path):
    cli_root = tmp_path / "copilot"
    vsc_root = tmp_path / "vscode"
    cli_root.mkdir()
    # s-both 同时在 events.jsonl 和 session-store.db：只从 events.jsonl 采，不重复
    _write_cli_session(
        cli_root, "s-both", cwd="/Users/x/code/demo", branch="main", title="Both",
        events=[{"type": "user.message", "id": "u1", "timestamp": _iso(-1), "data": {"content": "from jsonl"}}],
    )
    db_file = cli_root / "session-store.db"
    _make_cli_db(
        db_file,
        sessions=[
            ("s-both", "/Users/x/code/demo", "demo", "github", "main", "Both", _iso(-1), _iso(-1)),
            ("s-db-only", "/Users/x/code/demo", "demo", "github", "feat", "DB Only", _iso(-1), _iso(-0.8)),
        ],
        turns=[
            ("s-both", 0, "from db dup", "db reply", _iso(-1)),
            ("s-db-only", 0, "只问了一句", None, _iso(-0.8)),
        ],
    )
    env = {
        "MEMLOG_COPILOT_CLI_DIR": str(cli_root),
        "MEMLOG_COPILOT_VSCODE_USER_DIR": str(vsc_root),
    }

    events, _, cursor, errs = _run_plugin(env)
    assert errs == []
    assert [e["id"] for e in events] == ["cli:s-both:u1", "clidb:s-db-only:t0:u"]

    # 同一 turn 后续补齐 assistant_response：增量采到回复，不重复发 user_message
    conn = sqlite3.connect(db_file)
    conn.execute("update turns set assistant_response = ? where session_id = ? and turn_index = 0",
                 ("补齐的回答", "s-db-only"))
    conn.execute("update sessions set updated_at = ? where id = ?", (_iso(-0.5), "s-db-only"))
    conn.commit()
    conn.close()

    events2, _, cursor2, _ = _run_plugin(env, cursor)
    assert [e["id"] for e in events2] == ["clidb:s-db-only:t0:a"]
    assert events2[0]["text"] == "补齐的回答"

    # 再次运行幂等
    events3, _, _, _ = _run_plugin(env, cursor2)
    assert events3 == []


def test_vscode_chat_sessions_and_incremental_update_and_non_copilot_filter(tmp_path):
    cli_root = tmp_path / "copilot"
    vsc_root = tmp_path / "vscode"
    env = {
        "MEMLOG_COPILOT_CLI_DIR": str(cli_root),
        "MEMLOG_COPILOT_VSCODE_USER_DIR": str(vsc_root),
    }

    # 非 Copilot 扩展的 VS Code 聊天应被跳过
    _write_vscode_session(
        vsc_root, ws_id="ws1", folder_uri="file:///Users/x/code/web", filename="other.json",
        payload={
            "version": 3, "sessionId": "other-1", "responderUsername": "Other Assistant",
            "creationDate": _ms(-1), "lastMessageDate": _ms(-1),
            "requests": [{"requestId": "r1", "timestamp": _ms(-1),
                          "message": {"text": "hello"}, "response": [{"value": "hi"}]}],
        },
    )

    # 合法 Copilot Chat 会话（含 textEditGroup + run_in_terminal）
    p = _write_vscode_session(
        vsc_root, ws_id="ws1", folder_uri="file:///Users/x/code/web", filename="copilot-1.json",
        payload={
            "version": 3, "sessionId": "vsc-1", "responderUsername": "GitHub Copilot",
            "customTitle": "Auth refactor",
            "creationDate": _ms(-1), "lastMessageDate": _ms(-0.5),
            "requests": [{
                "requestId": "req-1",
                "timestamp": _ms(-0.5),
                "agent": {"id": "github.copilot.editsAgent", "extensionId": {"value": "GitHub.copilot-chat"}},
                "message": {"text": "帮我重构登录模块"},
                "response": [
                    {"value": "已完成重构，"},
                    {"kind": "textEditGroup", "uri": {"fsPath": "/Users/x/code/web/src/login.ts"}},
                    {"kind": "toolInvocationSerialized", "toolId": "run_in_terminal",
                     "toolSpecificData": {"commandLine": {"original": "git push origin feat-auth"}}},
                    {"value": "并推送分支。"},
                ],
                "result": {"timings": {"totalElapsed": 2500}},
            }],
        },
    )

    events, convs, cursor, errs = _run_plugin(env)
    assert errs == []
    assert [e["id"] for e in events] == ["vsc:vsc-1:req-1:u", "vsc:vsc-1:req-1:a"]
    assert events[0]["conversation"]["name"] == "web · Auth refactor"
    assert events[1]["text"] == "已完成重构，并推送分支。"
    assert events[1]["extra"]["actions"] == [
        {"kind": "edit", "target": "/Users/x/code/web/src/login.ts"},
        {"kind": "command", "target": "git push origin feat-auth"},
    ]
    assert events[1]["ts"] > events[0]["ts"]

    # 幂等重跑
    events2, _, cursor2, _ = _run_plugin(env, cursor)
    assert events2 == []

    # 续写新请求
    obj = json.loads(p.read_text(encoding="utf-8"))
    obj["requests"].append({
        "requestId": "req-2",
        "timestamp": _ms(-0.1),
        "message": {"text": "补充测试"},
        "response": [{"value": "已补充单测。"}],
    })
    p.write_text(json.dumps(obj, ensure_ascii=False), encoding="utf-8")
    events3, _, cursor3, _ = _run_plugin(env, cursor2)
    assert [e["id"] for e in events3] == ["vsc:vsc-1:req-2:u", "vsc:vsc-1:req-2:a"]

    # 同一 sessionId 同时存在于 emptyWindowChatSessions 时去重，不覆盖也不重复发
    _write_vscode_session(
        vsc_root, ws_id=None, folder_uri=None, filename="vsc-1.json",
        payload={
            "version": 3, "sessionId": "vsc-1", "responderUsername": "GitHub Copilot",
            "creationDate": _ms(-1), "lastMessageDate": _ms(-0.5),
            "requests": [{"requestId": "req-1", "timestamp": _ms(-0.5),
                          "message": {"text": "重复副本"}, "response": [{"value": "不应重复采集"}]}],
        },
    )
    events4, _, _, _ = _run_plugin(env, cursor3)
    assert events4 == []


def test_project_exclusion_and_corrupt_files_do_not_crash(tmp_path):
    cli_root = tmp_path / "copilot"
    vsc_root = tmp_path / "vscode"
    env = {
        "MEMLOG_COPILOT_CLI_DIR": str(cli_root),
        "MEMLOG_COPILOT_VSCODE_USER_DIR": str(vsc_root),
        "MEMLOG_SESSION_EXCLUDE": "secret-proj",
    }

    # 被排除的项目不采集
    _write_cli_session(
        cli_root, "excl-1", cwd="/Users/x/code/secret-proj", branch="main", title="Secret",
        events=[{"type": "user.message", "id": "u1", "timestamp": _iso(-0.5), "data": {"content": "should skip"}}],
    )
    # 损坏的 JSONL 行与损坏的 VS Code JSON + 损坏的 SQLite DB 不应导致崩溃
    bad_dir = cli_root / "session-state" / "bad-1"
    bad_dir.mkdir(parents=True)
    (bad_dir / "events.jsonl").write_text("{broken json\n", encoding="utf-8")
    (cli_root / "session-store.db").write_text("not a sqlite database", encoding="utf-8")
    bad_vsc = vsc_root / "globalStorage" / "emptyWindowChatSessions"
    bad_vsc.mkdir(parents=True)
    (bad_vsc / "corrupt.json").write_text("{invalid", encoding="utf-8")

    # 同一轮里正常 VS Code 会话仍应被采集
    _write_vscode_session(
        vsc_root, ws_id=None, folder_uri=None, filename="ok.json",
        payload={
            "version": 3, "sessionId": "ok-1", "responderUsername": "GitHub Copilot",
            "creationDate": _ms(-0.5), "lastMessageDate": _ms(-0.5),
            "requests": [{"requestId": "r1", "timestamp": _ms(-0.5),
                          "message": {"text": "正常消息"}, "response": [{"value": "正常回复"}]}],
        },
    )

    events, _, cursor, errs = _run_plugin(env)
    assert [e["id"] for e in events] == ["vsc:ok-1:r1:u", "vsc:ok-1:r1:a"]
    assert len(errs) == 1  # 仅记录损坏 DB 的 error，不拖垮其余采集且仍输出 cursor
    assert cursor is not None


def test_vscode_same_length_rewrite_user_edit_and_legacy_seen_compat(tmp_path):
    """回归：同长度改写回复、编辑用户消息均以原 ID 重新发出；兼容旧版 int 长度 seen 不重复发出。"""
    cli_root = tmp_path / "copilot"
    vsc_root = tmp_path / "vscode"
    env = {
        "MEMLOG_COPILOT_CLI_DIR": str(cli_root),
        "MEMLOG_COPILOT_VSCODE_USER_DIR": str(vsc_root),
    }

    p = _write_vscode_session(
        vsc_root, ws_id="ws1", folder_uri="file:///Users/x/code/app", filename="s-fp.json",
        payload={
            "version": 3, "sessionId": "s-fp", "responderUsername": "GitHub Copilot",
            "creationDate": _ms(-1), "lastMessageDate": _ms(-0.5),
            "requests": [{
                "requestId": "req-1", "timestamp": _ms(-0.5),
                "message": {"text": "检查 alpha 服务"},
                "response": [{"value": "方案 AAAA 已完成"}],
            }],
        },
    )

    events1, _, cursor1, _ = _run_plugin(env)
    assert [e["id"] for e in events1] == ["vsc:s-fp:req-1:u", "vsc:s-fp:req-1:a"]

    # 1) 同长度改写回复（len("方案 AAAA 已完成") == len("方案 BBBB 已完成")）且编辑用户消息
    obj = json.loads(p.read_text(encoding="utf-8"))
    obj["requests"][0]["message"]["text"] = "检查 beta! 服务"
    obj["requests"][0]["response"] = [{"value": "方案 BBBB 已完成"}]
    p.write_text(json.dumps(obj, ensure_ascii=False), encoding="utf-8")
    os.utime(p, (time.time() + 2, time.time() + 2))

    events2, _, cursor2, _ = _run_plugin(env, cursor1)
    assert [e["id"] for e in events2] == ["vsc:s-fp:req-1:u", "vsc:s-fp:req-1:a"]
    assert events2[0]["text"] == "检查 beta! 服务"
    assert events2[1]["text"] == "方案 BBBB 已完成"

    # 2) 兼容旧版 seen（int 回复长度）：未改内容时不重复发，并无缝升级为指纹
    legacy_cursor = {
        "cli_files": {}, "cli_pending": {}, "cli_db": {},
        "vscode": {
            str(p): {
                "mtime": 1.0, "size": 1, "sid": "s-fp",
                "seen": {"req-1": len("方案 BBBB 已完成")},
            }
        },
    }
    events3, _, cursor3, _ = _run_plugin(env, legacy_cursor)
    assert events3 == []
    upgraded_seen = cursor3["vscode"][str(p)]["seen"]["req-1"]
    assert isinstance(upgraded_seen, list) and len(upgraded_seen) == 2

    # 升级后再做同长度改写，能捕获
    obj["requests"][0]["response"] = [{"value": "方案 CCCC 已完成"}]
    p.write_text(json.dumps(obj, ensure_ascii=False), encoding="utf-8")
    os.utime(p, (time.time() + 4, time.time() + 4))
    events4, _, _, _ = _run_plugin(env, cursor3)
    assert [e["id"] for e in events4] == ["vsc:s-fp:req-1:a"]
    assert events4[0]["text"] == "方案 CCCC 已完成"


def test_vscode_old_session_resumed_does_not_leak_pre_cutoff_messages(tmp_path):
    """回归：首次 mtime < cutoff 跳过的旧会话后续追加新消息时，窗口外的旧消息不得越界发出。"""
    cli_root = tmp_path / "copilot"
    vsc_root = tmp_path / "vscode"
    env = {
        "MEMLOG_COPILOT_CLI_DIR": str(cli_root),
        "MEMLOG_COPILOT_VSCODE_USER_DIR": str(vsc_root),
        "MEMLOG_BACKFILL_DAYS": "1",
    }

    p = _write_vscode_session(
        vsc_root, ws_id="ws-old", folder_uri="file:///Users/x/code/app", filename="old-s.json",
        payload={
            "version": 3, "sessionId": "old-s", "responderUsername": "GitHub Copilot",
            "creationDate": _ms(-72), "lastMessageDate": _ms(-72),
            "requests": [
                {"requestId": "old-1", "timestamp": _ms(-72),
                 "message": {"text": "三天前的提问"}, "response": [{"value": "三天前的回答"}]},
            ],
        },
        mtime=time.time() - 72 * 3600,
    )

    events1, _, cursor1, _ = _run_plugin(env)
    assert events1 == []
    assert cursor1["vscode"][str(p)]["min_ts"] is not None

    # 旧会话新增一条当前窗口内的请求
    obj = json.loads(p.read_text(encoding="utf-8"))
    obj["lastMessageDate"] = _ms(-0.1)
    obj["requests"].append({
        "requestId": "new-1", "timestamp": _ms(-0.1),
        "message": {"text": "今天继续追问"}, "response": [{"value": "今天的新回复"}],
    })
    p.write_text(json.dumps(obj, ensure_ascii=False), encoding="utf-8")

    events2, _, cursor2, _ = _run_plugin(env, cursor1)
    assert [e["id"] for e in events2] == ["vsc:old-s:new-1:u", "vsc:old-s:new-1:a"]

    # 后续编辑早于 min_ts 的旧请求，也不得越界发出
    obj["requests"][0]["message"]["text"] = "三天前的提问（已编辑）"
    obj["requests"][0]["response"] = [{"value": "三天前的回答（已改写）"}]
    p.write_text(json.dumps(obj, ensure_ascii=False), encoding="utf-8")
    os.utime(p, (time.time() + 2, time.time() + 2))
    events3, _, cursor3, _ = _run_plugin(env, cursor2)
    assert events3 == []

    # 再跑一轮幂等
    events4, _, _, _ = _run_plugin(env, cursor3)
    assert events4 == []


def test_vscode_mixed_extension_requests_and_excluded_empty_window_copy(tmp_path):
    """回归：1) 混合会话中明确来自其他扩展的请求不被采入；2) 被排除项目的 emptyWindow 副本（即使文件名不同）不能绕开排除。"""
    cli_root = tmp_path / "copilot"
    vsc_root = tmp_path / "vscode"
    env = {
        "MEMLOG_COPILOT_CLI_DIR": str(cli_root),
        "MEMLOG_COPILOT_VSCODE_USER_DIR": str(vsc_root),
        "MEMLOG_SESSION_EXCLUDE": "private-repo",
    }

    # 1) 混合会话：responderUsername=GitHub Copilot，但其中一条 request 的 agent 明确属于第三方扩展
    _write_vscode_session(
        vsc_root, ws_id="ws-mix", folder_uri="file:///Users/x/code/app", filename="mix.json",
        payload={
            "version": 3, "sessionId": "mix-1", "responderUsername": "GitHub Copilot",
            "creationDate": _ms(-1), "lastMessageDate": _ms(-0.2),
            "requests": [
                {
                    "requestId": "r-cop", "timestamp": _ms(-0.5),
                    "agent": {"id": "github.copilot.editsAgent", "extensionId": {"value": "GitHub.copilot-chat"}},
                    "message": {"text": "Copilot 请求"}, "response": [{"value": "Copilot 回复"}],
                },
                {
                    "requestId": "r-other", "timestamp": _ms(-0.4),
                    "agent": {"id": "acme.otherAgent", "extensionId": {"value": "acme.other-chat"}},
                    "message": {"text": "第三方扩展请求"}, "response": [{"value": "第三方扩展回复"}],
                },
                {
                    "requestId": "r-no-agent", "timestamp": _ms(-0.3),
                    "message": {"text": "无 agent 字段的 Copilot 请求"}, "response": [{"value": "默认回复"}],
                },
            ],
        },
    )

    # 2) 被排除项目下的会话文件名为 custom-name.json，而 emptyWindow 下有同 sessionId 的副本
    _write_vscode_session(
        vsc_root, ws_id="ws-excl", folder_uri="file:///Users/x/code/private-repo", filename="custom-name.json",
        payload={
            "version": 3, "sessionId": "excl-real-sid", "responderUsername": "GitHub Copilot",
            "creationDate": _ms(-0.5), "lastMessageDate": _ms(-0.5),
            "requests": [{"requestId": "rx", "timestamp": _ms(-0.5),
                          "message": {"text": "机密内容"}, "response": [{"value": "机密回复"}]}],
        },
    )
    _write_vscode_session(
        vsc_root, ws_id=None, folder_uri=None, filename="empty-copy.json",
        payload={
            "version": 3, "sessionId": "excl-real-sid", "responderUsername": "GitHub Copilot",
            "creationDate": _ms(-0.5), "lastMessageDate": _ms(-0.5),
            "requests": [{"requestId": "rx", "timestamp": _ms(-0.5),
                          "message": {"text": "空窗口副本机密内容"}, "response": [{"value": "不应采入"}]}],
        },
    )

    events1, _, cursor1, _ = _run_plugin(env)
    assert [e["id"] for e in events1] == [
        "vsc:mix-1:r-cop:u", "vsc:mix-1:r-cop:a",
        "vsc:mix-1:r-no-agent:u", "vsc:mix-1:r-no-agent:a",
    ]
    # 第二轮重跑，emptyWindow 副本仍被拦截
    events2, _, _, _ = _run_plugin(env, cursor1)
    assert events2 == []


def test_large_cursor_spills_to_state_file_keeping_env_small(tmp_path):
    """回归：大量历史会话/请求时游标自动溢写到 MEMLOG_STATE_DIR 状态文件，MEMLOG_CURSOR 环境变量保持轻量。"""
    cli_root = tmp_path / "copilot"
    vsc_root = tmp_path / "vscode"
    state_dir = tmp_path / "state"
    env = {
        "MEMLOG_COPILOT_CLI_DIR": str(cli_root),
        "MEMLOG_COPILOT_VSCODE_USER_DIR": str(vsc_root),
        "MEMLOG_STATE_DIR": str(state_dir),
    }

    # 构造足够多的请求，使内联 JSON 超过 MAX_INLINE_CURSOR_BYTES (16KB)
    reqs = [
        {
            "requestId": f"req-{i:04d}-" + "x" * 24,
            "timestamp": _ms(-0.5),
            "message": {"text": f"问题 {i}"},
            "response": [{"value": f"回答 {i}"}],
        }
        for i in range(260)
    ]
    p = _write_vscode_session(
        vsc_root, ws_id="ws-big", folder_uri="file:///Users/x/code/big", filename="big.json",
        payload={
            "version": 3, "sessionId": "big-1", "responderUsername": "GitHub Copilot",
            "creationDate": _ms(-1), "lastMessageDate": _ms(-0.5),
            "requests": reqs,
        },
    )

    events1, _, cursor1, errs = _run_plugin(env)
    assert errs == []
    assert len(events1) == 520
    # 游标已溢写，环境变量载荷极小（< 512 字节）
    assert "state_file" in cursor1
    assert len(json.dumps(cursor1)) < 512
    sf1 = Path(cursor1["state_file"])
    assert sf1.is_file()
    sf1_before = sf1.read_bytes()

    # 追加新消息并执行第二轮，但不提交 cursor2（模拟核心落库/确认失败）
    obj = json.loads(p.read_text(encoding="utf-8"))
    obj["requests"].append({
        "requestId": "req-extra-1",
        "timestamp": _ms(-0.1),
        "message": {"text": "新增未确认问题"},
        "response": [{"value": "新增未确认回答"}],
    })
    p.write_text(json.dumps(obj, ensure_ascii=False), encoding="utf-8")
    os.utime(p, (time.time() + 2, time.time() + 2))

    events2, _, cursor2, errs2 = _run_plugin(env, cursor1)
    assert errs2 == []
    assert [e["id"] for e in events2] == ["vsc:big-1:req-extra-1:u", "vsc:big-1:req-extra-1:a"]
    assert cursor2["state_file"] != cursor1["state_file"]
    # 原已确认指针所指的状态文件未被覆盖
    assert sf1.is_file() and sf1.read_bytes() == sf1_before

    # 核心未提交 cursor2，仍用原指针 cursor1 重放：新增事件必须完整重发，不丢事件
    events_replay, _, cursor_replay, errs_replay = _run_plugin(env, cursor1)
    assert errs_replay == []
    assert [e["id"] for e in events_replay] == ["vsc:big-1:req-extra-1:u", "vsc:big-1:req-extra-1:a"]

    # 提交新指针 cursor_replay 后重跑幂等
    events_after, _, cursor_after, errs_after = _run_plugin(env, cursor_replay)
    assert errs_after == [] and events_after == []
    assert "state_file" in cursor_after and len(json.dumps(cursor_after)) < 512

    # 连续多轮写入不同状态，验证状态文件数受 MAX_STATE_FILES 限制且不无限增长
    cur = cursor_after
    for k in range(6):
        obj["requests"].append({
            "requestId": f"req-prune-{k}",
            "timestamp": _ms(-0.05),
            "message": {"text": f"清理测试 {k}"},
            "response": [{"value": f"清理回复 {k}"}],
        })
        p.write_text(json.dumps(obj, ensure_ascii=False), encoding="utf-8")
        os.utime(p, (time.time() + 4 + k, time.time() + 4 + k))
        _, _, cur, _ = _run_plugin(env, cur)
    state_files = list(state_dir.glob("copilot-session-state-*.json"))
    assert len(state_files) <= mod.MAX_STATE_FILES
    assert Path(cur["state_file"]).is_file()


def test_vscode_jsonl_change_log_is_replayed(tmp_path):
    """新版 VS Code 把会话存成增量日志（.jsonl）：首行是初始状态，之后每行一个改动。"""
    vsc_root = tmp_path / "vscode"
    env = {"MEMLOG_COPILOT_CLI_DIR": str(tmp_path / "no-cli"), "MEMLOG_COPILOT_VSCODE_USER_DIR": str(vsc_root),
           "MEMLOG_BACKFILL_DAYS": "1"}

    def request(rid, text, response):
        return {"requestId": rid, "timestamp": _ms(-1), "message": {"text": text}, "response": response}

    old = {"sessionId": "s-log", "responderUsername": "GitHub Copilot", "requests": [request("r0", "旧文件里的提问", [])]}
    _write_vscode_session(vsc_root, ws_id="ws1", folder_uri="file:///c%3A/work/demo-app", filename="s-log.json", payload=old)
    log = vsc_root / "workspaceStorage" / "ws1" / "chatSessions" / "s-log.jsonl"
    lines = [
        {"kind": 0, "v": {"sessionId": "s-log", "responderUsername": "", "requests": []}},
        {"kind": 1, "k": ["responderUsername"], "v": "GitHub Copilot"},
        {"kind": 2, "k": ["requests"], "v": [request("r1", "虚构提问一", [])]},
        {"kind": 2, "k": ["requests", 0, "response"], "v": [{"value": "草稿"}]},
        {"kind": 2, "k": ["requests", 0, "response"], "i": 0, "v": [{"value": "虚构回答一"}]},
        {"kind": 1, "k": ["no", "such", "path"], "v": 1},
        {"kind": 3, "k": ["pendingRequests"]},
    ]
    text = "\n".join(json.dumps(x, ensure_ascii=False) for x in lines) + "\n"
    log.write_text(text + '{"kind": 2, "k": ["requ', encoding="utf-8")          # 最后一行正写到一半
    events, convs, cursor, errs = _run_plugin(env)
    assert errs == [] and [e["text"] for e in events] == ["虚构提问一", "虚构回答一"]    # 有 .jsonl 时不再读旧的 .json
    assert convs[0]["id"] == "C:\\work\\demo-app"          # 盘符大小写、斜杠统一

    more = {"kind": 2, "k": ["requests"], "v": [request("r2", "虚构提问二", [{"value": "虚构回答二"}])]}
    log.write_text(text + json.dumps(more, ensure_ascii=False) + "\n", encoding="utf-8")
    events, _, _, _ = _run_plugin(env, cursor)
    assert [e["text"] for e in events] == ["虚构提问二", "虚构回答二"]
