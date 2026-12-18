import json
from pathlib import Path

from memlog import cli
from memlog.clean_injected import clean_injected
from memlog.events import Event
from memlog.store import Store


def _make_event(source, eid, text, *, actor_id="me", actor_name="我", is_me=True, conv_id="s1"):
    return Event(
        source=source,
        id=eid,
        ts="2026-10-20T03:00:00+00:00",
        conversation={"id": conv_id, "name": "demo · main", "kind": "agent-session"},
        actor={"id": actor_id, "name": actor_name, "is_me": is_me},
        text=text,
        capture="file",
    )


def _seed(store: Store):
    events = [
        # 1. 纯注入整行（SKIP_PREFIXES）
        _make_event("claude-session", "del_interrupt", "[Request interrupted by user]"),
        _make_event("claude-session", "del_soul", "[Your SOUL.md was updated; this replaces earlier rules.]\n\n# Bot"),
        _make_event("claude-session", "del_page", "## Page contract — read before your first publish\n\nGuide body"),
        # 2. 纯注入整行（clean_user_text -> None）
        _make_event("claude-session", "del_skill", "# /loop — autonomous default\n\nExpanded instructions"),
        _make_event("claude-session", "del_orch", "You have 2 orchestration messages. Run `orca orchestration check`."),
        _make_event("claude-session", "del_pure_orca", "[Orca: you have no live work now: no open items.]"),
        # 3. 夹带注入段的行（保留用户真话）
        _make_event(
            "claude-session",
            "trim_user",
            "[Orca: your other chats active in the last 48 h.]\n\n帮我看下 PRJ-104 的单测为什么失败",
        ),
        # 4. 夹带注入段的 Slack 外部转发消息（裁剪 + 修正 actor；正文以 <https:// 开头，二次运行不能被 "<" 误删）
        _make_event(
            "claude-session",
            "trim_slack_other",
            "[Orca: Slack · <#C123> (public channel) · from <@U222|samlee>, who has access (not your owner)]\n"
            "[Orca: their message]\n<<<\n<https://example.com/browse/PRJ-200|PRJ-200> 帮我查下测试环境\n>>>",
        ),
        # 5. 仅需修正归属的旧行（正文不变，actor 从 me 改为 orca）
        _make_event(
            "claude-session",
            "reattr_mail",
            "──── From: WORKER_AAA (worker_aaa) (status) ────\nSubject: PRJ-300 完成",
        ),
        # 6. 已经清洗过的外部发送人消息（二次运行必须保留原 actor，幂等）
        _make_event(
            "claude-session",
            "keep_already_cleaned_other",
            "这个接口耗时多久",
            actor_id="orca",
            actor_name="alexchen",
            is_me=False,
        ),
        # 7. 普通用户消息和 agent 回复（不动）
        _make_event("claude-session", "keep_user", "修一下 PRJ-104"),
        _make_event(
            "claude-session",
            "keep_agent",
            "好的，已经修完。",
            actor_id="agent",
            actor_name="agent",
            is_me=False,
        ),
        # 8. 非会话来源（即使正文长得像注入也绝不动）
        _make_event("slack", "slack_1", "[Request interrupted by user]", actor_id="U1", actor_name="alice", is_me=False, conv_id="C1"),
        _make_event("qqdb", "qq_1", "[Orca: test]\n\nhello", actor_id="1001", actor_name="bob", is_me=False, conv_id="G1"),
        _make_event("jira", "jira_1", "## Page contract — read before your first publish", actor_id="J1", actor_name="carol", is_me=False, conv_id="PRJ-104"),
    ]
    for e in events:
        store.upsert(e)
    # 给将要被删 / 被裁的行写入假向量，验证清理时触发器会同步处理 embeddings 与 embed_todo
    for eid in ("del_interrupt", "trim_user", "keep_user"):
        store.db.execute(
            "insert into embeddings(source, id, model, text_hash, dim, vector, updated_at) "
            "values ('claude-session', ?, 'bge-m3', 'h', 2, ?, '2026-10-20T03:00:00+00:00')",
            (eid, b"\x00" * 8),
        )
    store.db.execute("delete from embed_todo")
    store.db.commit()


def test_clean_injected_dry_run_real_run_and_idempotent(tmp_path, monkeypatch):
    monkeypatch.setenv("MEMLOG_HOME", str(tmp_path))
    store = Store()
    _seed(store)

    # 1. dry-run：报数正确、不写库、不建备份
    dry = clean_injected(store, dry_run=True)
    assert dry["dry_run"] is True
    assert dry["scanned"] == 12
    assert dry["deleted"] == 6
    assert dry["trimmed"] == 2
    assert dry["reattributed"] == 1
    assert dry["total"] == 9
    assert dry["backup"] is None
    assert store.get("claude-session", "del_interrupt") is not None
    assert not list((tmp_path / "state").glob("backup-*-before-clean-injected.db"))

    # 2. 真跑：自动备份、删纯注入、裁夹带注入、修正 actor、同步 FTS / bigram / embeddings / embed_todo
    res = clean_injected(store, dry_run=False)
    assert res["dry_run"] is False
    assert res["deleted"] == 6
    assert res["trimmed"] == 2
    assert res["reattributed"] == 1
    assert res["total"] == 9
    assert res["backup"] is not None
    assert Path(res["backup"]).is_file()

    # 纯注入整行全部删除
    for eid in ("del_interrupt", "del_soul", "del_page", "del_skill", "del_orch", "del_pure_orca"):
        assert store.get("claude-session", eid) is None

    # 夹带注入段的行保留正文，actor 正确，refs 更新
    trimmed = store.get("claude-session", "trim_user")
    assert trimmed["text"] == "帮我看下 PRJ-104 的单测为什么失败"
    assert trimmed["actor_id"] == "me" and trimmed["actor_name"] == "我" and trimmed["is_me"] == 1

    trimmed_other = store.get("claude-session", "trim_slack_other")
    assert trimmed_other["text"] == "<https://example.com/browse/PRJ-200|PRJ-200> 帮我查下测试环境"
    assert trimmed_other["actor_id"] == "orca" and trimmed_other["actor_name"] == "samlee" and trimmed_other["is_me"] == 0

    # 仅改归属的行正文不变、actor 改为 orca
    reattr = store.get("claude-session", "reattr_mail")
    assert reattr["text"].startswith("──── From: WORKER_AAA")
    assert reattr["actor_id"] == "orca" and reattr["actor_name"] == "Orca" and reattr["is_me"] == 0

    # 早已清洗过的外部发送人消息保持原 actor 不变
    kept_other = store.get("claude-session", "keep_already_cleaned_other")
    assert kept_other["actor_id"] == "orca" and kept_other["actor_name"] == "alexchen" and kept_other["is_me"] == 0

    # 非会话来源完全不动
    assert store.get("slack", "slack_1")["text"] == "[Request interrupted by user]"
    assert store.get("qqdb", "qq_1")["text"] == "[Orca: test]\n\nhello"
    assert store.get("jira", "jira_1")["text"] == "## Page contract — read before your first publish"

    # FTS5 不再搜到已删注入，且能搜到裁剪后的正文
    fts_del = store.db.execute("select rowid from events_fts where events_fts match '\"Request interrupted\"'").fetchall()
    # 只剩 slack_1 这一条
    assert len(fts_del) == 1
    fts_orca = store.db.execute("select rowid from events_fts where events_fts match '\"active in the last 48\"'").fetchall()
    assert fts_orca == []
    fts_kept = store.db.execute("select rowid from events_fts where events_fts match '\"PRJ-104\"'").fetchall()
    assert len(fts_kept) >= 2

    # bigram 索引不再有已删行残留
    orphan_bigram = store.db.execute(
        "select count(*) from events_bigram_src s left join events e on e.rowid=s.rowid where e.rowid is null"
    ).fetchone()[0]
    assert orphan_bigram == 0

    # embeddings：被删和被裁的旧向量都删掉，未改的保留；被裁的排进 embed_todo，被删的不在 embed_todo
    emb_ids = {r[0] for r in store.db.execute("select id from embeddings where source='claude-session'")}
    assert emb_ids == {"keep_user"}
    todo_ids = {r[0] for r in store.db.execute("select id from embed_todo where source='claude-session'")}
    assert todo_ids == {"trim_user", "trim_slack_other"}

    # 3. 幂等：跑第二遍是 0 条，且不建新备份
    backups_before = list((tmp_path / "state").glob("backup-*-before-clean-injected.db"))
    again = clean_injected(store, dry_run=False)
    assert again["deleted"] == 0
    assert again["trimmed"] == 0
    assert again["reattributed"] == 0
    assert again["total"] == 0
    assert again["backup"] is None
    assert list((tmp_path / "state").glob("backup-*-before-clean-injected.db")) == backups_before
    store.close_thread()


def test_cli_clean_injected_dry_run_and_json(tmp_path, monkeypatch, capsys):
    monkeypatch.setenv("MEMLOG_HOME", str(tmp_path))
    store = Store()
    store.upsert(_make_event("claude-session", "d1", "[Request interrupted by user]"))
    store.upsert(_make_event("claude-session", "k1", "正常问题"))
    store.close_thread()

    rc = cli.main(["clean-injected", "--dry-run", "--json"])
    assert rc == 0
    out = json.loads(capsys.readouterr().out)
    assert out["dry_run"] is True
    assert out["deleted"] == 1
    assert out["total"] == 1
    assert out["backup"] is None

    rc = cli.main(["clean-injected"])
    assert rc == 0
    text = capsys.readouterr().out
    assert "已删除纯注入整行：1 条" in text
    assert "备份：" in text
