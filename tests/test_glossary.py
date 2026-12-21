import json
from datetime import datetime, timezone

from memlog import cli, glossary
from memlog.events import parse_event
from memlog.store import Store


def _put(s, source, eid, text, actor="Alice Chen", conv="c1", extra=None):
    s.upsert(parse_event({
        "id": eid,
        "ts": datetime.now(timezone.utc).isoformat(),
        "conversation": {"id": conv, "name": "general", "kind": "channel"},
        "actor": {"id": f"u_{actor}", "name": actor, "is_me": False},
        "text": text,
        "extra": extra or {},
    }, source=source))


def test_glossary_extracts_terms_and_people_excludes_murmur_and_bots(memlog_env):
    s = Store()
    _put(s, "slack", "1", "Catalog sync to Gateway SLA pipeline ready for UAT", actor="Alice Chen")
    _put(s, "slack", "2", "SLA Catalog check passed in UAT with GraphQL quote API", actor="Quinn Lin")
    _put(s, "slack", "3", "GraphQL order-task-v2 webhook test", actor="Alert Bot", extra={"is_bot": True})
    # murmur 自身记录的错词不应污染术语表
    _put(s, "murmur", "m1", "BadTerm BadTerm MisheardWord MisheardWord", actor="Unknown")
    _put(s, "murmur", "m2", "BadTerm BadTerm", actor="Unknown")

    out = glossary.build(s.db, text="今天聊 GraphQL 接入和 SLA 开关", limit=50, people_limit=20)
    terms = set(out["terms"])
    people = set(out["people"])
    assert "Catalog" in terms
    assert "SLA" in terms
    assert "GraphQL" in terms
    assert "BadTerm" not in terms
    assert "MisheardWord" not in terms
    assert "Alice Chen" in people
    assert "Quinn Lin" in people
    assert "Alert Bot" not in people


def test_cli_glossary_json_output(memlog_env, tmp_path, capsys):
    s = Store()
    _put(s, "slack", "1", "Catalog SLA sync", actor="Rowan")
    _put(s, "slack", "2", "Catalog SLA check", actor="Rowan")
    s.close_thread()

    tf = tmp_path / "t.md"
    tf.write_text("讨论 Catalog 和 SLA", encoding="utf-8")
    rc = cli.main(["glossary", "--text-file", str(tf), "--limit", "20"])
    assert rc == 0
    data = json.loads(capsys.readouterr().out)
    assert "Catalog" in data["terms"]
    assert "SLA" in data["terms"]
    assert "Rowan" in data["people"]
