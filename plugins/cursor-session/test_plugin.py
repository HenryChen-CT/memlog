"""cursor-session 插件单测（全用虚构数据，不依赖本机真实 Cursor 库）。"""
import json
import os
import sqlite3
import subprocess
import sys
from datetime import datetime, timedelta, timezone
from pathlib import Path

PLUGIN = Path(__file__).resolve().parent / "plugin.py"


def _make_state_db(path: Path, headers=(), composer_data=None, bubbles=None, with_headers_table=True):
    path.parent.mkdir(parents=True, exist_ok=True)
    conn = sqlite3.connect(path)
    conn.execute("CREATE TABLE cursorDiskKV (key TEXT UNIQUE ON CONFLICT REPLACE, value BLOB)")
    if with_headers_table:
        conn.execute(
            "CREATE TABLE composerHeaders ("
            "composerId TEXT PRIMARY KEY, workspaceId TEXT, createdAt INTEGER, lastUpdatedAt INTEGER, "
            "isArchived INTEGER, isSubagent INTEGER, recency INTEGER, checkpointAt INTEGER, "
            "subagentTypeName TEXT, value TEXT)"
        )
        for h in headers:
            conn.execute(
                "INSERT INTO composerHeaders VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?)",
                (
                    h["cid"],
                    h.get("ws_id", "ws-1"),
                    h.get("created_at"),
                    h.get("updated_at"),
                    h.get("archived", 0),
                    h.get("subagent", 0),
                    h.get("updated_at"),
                    h.get("checkpoint_at"),
                    "",
                    json.dumps({"name": h.get("name", ""), "unifiedMode": h.get("mode", "agent")}),
                ),
            )
    for cid, cd in (composer_data or {}).items():
        conn.execute(
            "INSERT INTO cursorDiskKV VALUES (?, ?)",
            (f"composerData:{cid}", json.dumps(cd, ensure_ascii=False)),
        )
    for (cid, bid), b in (bubbles or {}).items():
        conn.execute(
            "INSERT INTO cursorDiskKV VALUES (?, ?)",
            (f"bubbleId:{cid}:{bid}", json.dumps(b, ensure_ascii=False)),
        )
    conn.commit()
    conn.close()


def _run_plugin(db_path: Path, cursor=None, backfill_days="30", ws_dir: Path | None = None, extra_env=None):
    env = {
        **os.environ,
        "MEMLOG_CURSOR_DB": str(db_path),
        "MEMLOG_BACKFILL_DAYS": str(backfill_days),
    }
    if cursor is not None:
        env["MEMLOG_CURSOR"] = json.dumps(cursor)
    else:
        env.pop("MEMLOG_CURSOR", None)
    if ws_dir is not None:
        env["MEMLOG_CURSOR_WORKSPACE_DIR"] = str(ws_dir)
    if extra_env:
        env.update(extra_env)
    proc = subprocess.run(
        [sys.executable, "-I", str(PLUGIN)],
        capture_output=True,
        text=True,
        encoding="utf-8",
        errors="replace",
        env=env,
        check=True,
    )
    msgs = [json.loads(line) for line in proc.stdout.splitlines() if line.strip()]
    events = [m["event"] for m in msgs if m["type"] == "event"]
    convs = [m["conversation"] for m in msgs if m["type"] == "conversation"]
    errors = [m["message"] for m in msgs if m["type"] == "error"]
    cursors = [m["value"] for m in msgs if m["type"] == "cursor"]
    return events, convs, errors, (cursors[-1] if cursors else None)


def _ms(dt: datetime) -> int:
    return int(dt.timestamp() * 1000)


def test_full_and_incremental_idempotent_collection(tmp_path):
    now = datetime.now(timezone.utc)
    t1 = now - timedelta(minutes=10)
    t2 = now - timedelta(minutes=9)
    t3 = now - timedelta(minutes=8)
    t4 = now - timedelta(minutes=7)
    cid = "11111111-1111-1111-1111-111111111111"
    db = tmp_path / "globalStorage" / "state.vscdb"

    _make_state_db(
        db,
        headers=[{"cid": cid, "created_at": _ms(t1), "updated_at": _ms(t2), "checkpoint_at": _ms(t4),
                  "name": "Fix login timeout", "mode": "agent"}],
        composer_data={
            cid: {
                "composerId": cid,
                "name": "Fix login timeout",
                "workspaceIdentifier": {"id": "ws-1", "uri": {"fsPath": "/Users/x/code/atlas-service"}},
                "trackedGitRepos": [{"repoPath": "/Users/x/code/atlas-service",
                                     "branches": [{"branchName": "feature/PRJ-42", "lastInteractionAt": _ms(t4)}]}],
            }
        },
        bubbles={
            (cid, "b1"): {"type": 1, "createdAt": t1.isoformat(), "text": "查一下登录接口超时"},
            (cid, "b2/s:0"): {"type": 2, "createdAt": t2.isoformat(), "text": "",
                              "thinking": '{"text":"internal thought"}'},
            (cid, "b2/t:1"): {"type": 2, "createdAt": t3.isoformat(), "text": "",
                              "toolFormerData": {"name": "edit_file_v2",
                                                 "params": json.dumps({"relativeWorkspacePath": "src/auth.py"})}},
            (cid, "b2/t:2"): {"type": 2, "createdAt": (t3 + timedelta(seconds=1)).isoformat(), "text": "",
                              "toolFormerData": {"name": "run_terminal_command_v2",
                                                 "params": json.dumps({"command": 'git commit -m "fix auth timeout"'})}},
            (cid, "b2/s:1"): {"type": 2, "createdAt": t4.isoformat(), "text": "已修好超时配置并提交"},
        },
    )

    events, convs, errors, cur = _run_plugin(db)
    assert errors == []
    assert len(convs) == 1
    assert convs[0] == {"id": "/Users/x/code/atlas-service", "name": "code · atlas-service", "kind": "directory"}
    assert len(events) == 2
    u, a = events
    assert u["actor"] == {"id": "me", "name": "我", "is_me": True}
    assert u["text"] == "查一下登录接口超时"
    assert u["conversation"]["id"] == cid
    assert u["conversation"]["kind"] == "agent-session"
    assert u["conversation"]["name"] == "atlas-service · PRJ-42 · Fix login timeout"
    assert u["thread_id"] == cid
    assert u["extra"]["cwd"] == "/Users/x/code/atlas-service"
    assert u["extra"]["branch"] == "feature/PRJ-42"

    assert a["actor"] == {"id": "agent", "name": "agent", "is_me": False}
    assert a["text"] == "已修好超时配置并提交"
    assert a["extra"]["actions"] == [
        {"kind": "edit", "target": "src/auth.py"},
        {"kind": "commit", "target": "fix auth timeout"},
    ]

    # 第二次用游标跑：完全幂等，0 新增
    events2, convs2, errors2, cur2 = _run_plugin(db, cursor=cur)
    assert errors2 == []
    assert events2 == []
    assert convs2 == []
    assert cur2 == cur

    # 追加一条新消息并推进 checkpointAt（即使 lastUpdatedAt 不变也要采到）
    t5 = now - timedelta(minutes=1)
    conn = sqlite3.connect(db)
    conn.execute("UPDATE composerHeaders SET checkpointAt = ? WHERE composerId = ?", (_ms(t5), cid))
    conn.execute(
        "INSERT INTO cursorDiskKV VALUES (?, ?)",
        (f"bubbleId:{cid}:b3", json.dumps({"type": 1, "createdAt": t5.isoformat(), "text": "跑一下单测"})),
    )
    conn.commit()
    conn.close()

    events3, _, errors3, _ = _run_plugin(db, cursor=cur2)
    assert errors3 == []
    assert [e["text"] for e in events3] == ["跑一下单测"]


def test_subagent_and_system_injection_filtered_and_plan_mode_kept(tmp_path):
    now = datetime.now(timezone.utc)
    t1 = now - timedelta(minutes=5)
    t2 = now - timedelta(minutes=4)
    t3 = now - timedelta(minutes=3)
    main_cid = "22222222-2222-2222-2222-222222222222"
    sub_cid = "33333333-3333-3333-3333-333333333333"
    db = tmp_path / "globalStorage" / "state.vscdb"

    _make_state_db(
        db,
        headers=[
            {"cid": main_cid, "created_at": _ms(t1), "updated_at": _ms(t3), "checkpoint_at": _ms(t3),
             "name": "Plan refactor", "mode": "plan", "subagent": 0},
            {"cid": sub_cid, "created_at": _ms(t1), "updated_at": _ms(t3), "checkpoint_at": _ms(t3),
             "name": "Subagent task", "mode": "agent", "subagent": 1},
        ],
        composer_data={
            main_cid: {"composerId": main_cid, "workspaceIdentifier": {"uri": {"fsPath": "/Users/x/code/demo"}}},
            sub_cid: {"composerId": sub_cid, "workspaceIdentifier": {"uri": {"fsPath": "/Users/x/code/demo"}}},
        },
        bubbles={
            (main_cid, "u1"): {"type": 1, "createdAt": t1.isoformat(),
                               "text": "<timestamp>Fri, Dec 18, 2026</timestamp>\n<system_notification>Task finished</system_notification>"},
            (main_cid, "u2"): {"type": 1, "createdAt": t2.isoformat(),
                               "text": "<timestamp>Fri, Dec 18, 2026</timestamp>\n<user_query>\n先出个重构方案\n</user_query>"},
            (main_cid, "a1"): {"type": 2, "createdAt": t3.isoformat(), "text": "方案分三步"},
            (sub_cid, "su1"): {"type": 1, "createdAt": t1.isoformat(), "text": "子任务不应该被采集"},
        },
    )

    events, _, errors, _ = _run_plugin(db)
    assert errors == []
    assert [e["conversation"]["id"] for e in events] == [main_cid, main_cid]
    assert [e["text"] for e in events] == ["先出个重构方案", "方案分三步"]


def test_backfill_window_and_workspace_fallback_and_excluded_project(tmp_path):
    now = datetime.now(timezone.utc)
    old_t = now - timedelta(days=10)
    new_t = now - timedelta(hours=2)
    old_cid = "44444444-4444-4444-4444-444444444444"
    new_cid = "55555555-5555-5555-5555-555555555555"
    exc_cid = "66666666-6666-6666-6666-666666666666"
    ws_dir = tmp_path / "workspaceStorage"
    (ws_dir / "ws-fallback").mkdir(parents=True)
    (ws_dir / "ws-fallback" / "workspace.json").write_text(
        json.dumps({"folder": "file:///Users/x/code/fallback-app"}), encoding="utf-8"
    )
    db = tmp_path / "globalStorage" / "state.vscdb"
    _make_state_db(
        db,
        headers=[
            {"cid": old_cid, "ws_id": "ws-fallback", "created_at": _ms(old_t), "updated_at": _ms(old_t),
             "checkpoint_at": _ms(old_t), "name": "Old chat"},
            {"cid": new_cid, "ws_id": "ws-fallback", "created_at": _ms(new_t), "updated_at": _ms(new_t),
             "checkpoint_at": _ms(new_t), "name": "New chat"},
            {"cid": exc_cid, "ws_id": "ws-exc", "created_at": _ms(new_t), "updated_at": _ms(new_t),
             "checkpoint_at": _ms(new_t), "name": "Secret"},
        ],
        composer_data={
            exc_cid: {"composerId": exc_cid, "workspaceIdentifier": {"uri": {"fsPath": "/Users/x/code/secret-repo"}}},
        },
        bubbles={
            (old_cid, "o1"): {"type": 1, "createdAt": old_t.isoformat(), "text": "十天前的消息"},
            (new_cid, "n1"): {"type": 1, "createdAt": new_t.isoformat(), "text": "两小时前的消息"},
            (exc_cid, "e1"): {"type": 1, "createdAt": new_t.isoformat(), "text": "被排除项目的消息"},
        },
    )

    events, _, errors, cur = _run_plugin(
        db, backfill_days="1", ws_dir=ws_dir, extra_env={"MEMLOG_SESSION_EXCLUDE": "secret-repo"}
    )
    assert errors == []
    assert len(events) == 1
    assert events[0]["conversation"]["id"] == new_cid
    assert events[0]["extra"]["cwd"] == "/Users/x/code/fallback-app"
    assert old_cid in cur["sessions"]


def test_defensive_missing_db_and_broken_schema(tmp_path):
    # 1. 库不存在：静默返回空游标，不报错
    missing = tmp_path / "does-not-exist" / "state.vscdb"
    events, convs, errors, cur = _run_plugin(missing)
    assert events == [] and convs == [] and errors == []
    assert cur == {"sessions": {}}

    # 2. 缺 cursorDiskKV 表：输出 error 事件、进程正常退出 0（不崩 daemon）
    broken = tmp_path / "broken.vscdb"
    conn = sqlite3.connect(broken)
    conn.execute("CREATE TABLE something_else (k TEXT, v TEXT)")
    conn.commit()
    conn.close()
    events, _, errors, _ = _run_plugin(broken)
    assert events == []
    assert len(errors) == 1 and "cursorDiskKV" in errors[0]

    # 3. 缺少 composerHeaders 但存在 cursorDiskKV/composerData:*：降级读取成功
    now = datetime.now(timezone.utc)
    cid = "77777777-7777-7777-7777-777777777777"
    fallback_db = tmp_path / "fallback.vscdb"
    _make_state_db(
        fallback_db,
        with_headers_table=False,
        composer_data={
            cid: {
                "composerId": cid,
                "name": "No headers table",
                "createdAt": _ms(now),
                "lastUpdatedAt": _ms(now),
                "workspaceIdentifier": {"uri": {"fsPath": "/Users/x/code/app"}},
            }
        },
        bubbles={(cid, "b1"): {"type": 1, "createdAt": now.isoformat(), "text": "降级路径测试"}},
    )
    events, _, errors, _ = _run_plugin(fallback_db)
    assert errors == []
    assert [e["text"] for e in events] == ["降级路径测试"]
