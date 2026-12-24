import json

from memlog.shared_history import collect


def test_increment(tmp_path, monkeypatch, capsys):
    monkeypatch.setenv("CODEX_HOME", str(tmp_path))
    d = tmp_path / "sessions"
    d.mkdir()
    f = d / "rollout-demo.jsonl"
    f.write_text(
        json.dumps(
            {
                "timestamp": "2026-01-01T00:00:00Z",
                "type": "response_item",
                "payload": {
                    "type": "message",
                    "role": "user",
                    "content": [{"type": "input_text", "text": "demo token=hidden"}],
                },
            }
        )
        + "\n"
    )
    collect("Codex")
    out = capsys.readouterr().out
    assert "REDACTED" in out and "hidden" not in out
    monkeypatch.setenv(
        "MEMLOG_CURSOR", json.dumps(json.loads(out.splitlines()[-1])["value"])
    )
    collect("Codex")
    assert '"event"' not in capsys.readouterr().out


def test_skip_non_chat():
    from memlog.shared_history import codex

    row = {
        "type": "response_item",
        "timestamp": "2026-01-01T00:00:00Z",
        "payload": {
            "role": "user",
            "type": "message",
            "content": [{"type": "input_text", "text": "<environment_context>hidden"}],
        },
    }
    assert not codex(row)[2]
    for role in ("system", "developer", "tool"):
        row["payload"]["role"] = role
        assert codex(row) is None
    row["payload"].update(role="assistant", phase="commentary")
    assert codex(row) is None
