from memlog.shared_history import gravity


def test_visible():
    assert gravity(
        {
            "type": "USER_INPUT",
            "content": "<USER_REQUEST>demo</USER_REQUEST>context",
            "created_at": "t",
        }
    ) == ("t", "user", "demo")
    assert not gravity({"type": "PLANNER_RESPONSE", "tool_calls": []})
    assert not gravity({"type": "SYSTEM_MESSAGE", "content": "hidden"})


def test_split_line(tmp_path, monkeypatch, capsys):
    import json
    from memlog.shared_history import collect

    f = (
        tmp_path
        / ".gemini/antigravity-cli/brain/fixture/.system_generated/logs/transcript.jsonl"
    )
    f.parent.mkdir(parents=True)
    line = json.dumps(
        {
            "type": "PLANNER_RESPONSE",
            "step_index": 2,
            "created_at": "2026-01-01T00:00:00Z",
            "content": "orchid",
        }
    )
    f.write_text(line[:-1])
    collect("Antigravity", tmp_path)
    first = json.loads(capsys.readouterr().out)
    monkeypatch.setenv("MEMLOG_CURSOR", json.dumps(first["value"]))
    with f.open("a") as stream:
        stream.write("}\n")
    monkeypatch.setenv("MEMLOG_QUICK", "1")
    collect("Antigravity", tmp_path)
    assert json.loads(capsys.readouterr().out)["event"]["text"] == "orchid"
