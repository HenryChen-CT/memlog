import io
import json
import sys

import pytest

from memlog import hook, wiring


def test_client_lifecycle(tmp_path):
    agent = "antigravity"
    kw = {"home": tmp_path, "env": {}}
    target = wiring.targets(**kw)[agent]
    target.home.mkdir(parents=True)
    target.mcp_file.write_text(
        '{"mcpServers":{"other":{"command":"keep"}},"theme":"dark"}'
    )
    target.hooks_file.write_text('{"lint":{"Stop":[]}}')
    assert wiring.detected(**kw) == [agent]
    wiring.install([agent], hooks=False, command=sys.executable, **kw)
    assert wiring.status(agent, **kw).hooks == "missing"
    wiring.install([agent], command=sys.executable, **kw)
    before = target.hooks_file.read_bytes()
    wiring.install([agent], command=sys.executable, **kw)
    assert before == target.hooks_file.read_bytes()
    status = wiring.status(agent, **kw)
    assert status.mcp == status.hooks == "ok"
    config = json.loads(before)
    assert "antigravity prompt" in config["memlog"]["PreInvocation"][0]["command"]
    assert "SessionStart" in config["memlog"]
    wiring.uninstall([agent], **kw)
    wiring.uninstall([agent], **kw)
    cfg = json.loads(target.mcp_file.read_text())
    assert cfg["mcpServers"] == {"other": {"command": "keep"}}
    assert cfg["theme"] == "dark"
    left = json.loads(target.hooks_file.read_text())
    assert left == {"lint": {"Stop": []}}


@pytest.mark.parametrize("event", ["session-start", "prompt"])
def test_hooks(event, monkeypatch, capsys):
    agent = "antigravity"

    def build(name, payload):
        assert name == event and hook.session_of(payload) == "demo"
        assert hook.cwd_of(payload) == "/sample"
        assert payload["prompt"] == "DEMO-17"
        return "history", ["DEMO-17"]

    monkeypatch.setattr(hook, "build", build)
    monkeypatch.setattr("memlog.usage.log", lambda *a, **kw: None)
    payload = {
        "conversationId": "demo",
        "workspacePaths": ["/sample"],
        "lastUserInput": "DEMO-17",
    }
    monkeypatch.setattr(sys, "stdin", io.StringIO(json.dumps(payload)))
    assert hook.main([agent, event]) == 0
    out = json.loads(capsys.readouterr().out)
    assert "history" in out["injectSteps"][0]["systemMessage"]["systemMessage"]


def test_detect_independently(tmp_path):
    gem = tmp_path / ".gemini"
    (gem / "antigravity-ide").mkdir(parents=True)
    assert wiring.detected({}, tmp_path) == ["antigravity"]


def test_two_sources_end_to_end(tmp_path, monkeypatch, memlog_env):
    from memlog import settings, search
    from memlog.plugin import discover, run_poll
    from memlog.store import Store
    from memlog.whitelist import Whitelist

    monkeypatch.setenv("HOME", str(tmp_path))
    monkeypatch.setenv("CODEX_HOME", str(tmp_path / ".codex"))
    monkeypatch.setenv("MEMLOG_OLLAMA_URL", "http://127.0.0.1:9")
    ts = "2026-05-01T01:02:03Z"
    marker = "fictitious-orchid"
    fixtures = {
        "codex-session": (
            ".codex/archived_sessions/rollout-demo.jsonl",
            [
                {
                    "timestamp": ts,
                    "type": "response_item",
                    "payload": {
                        "role": "user",
                        "type": "message",
                        "content": [{"type": "input_text", "text": marker}],
                    },
                }
            ],
        ),
        "antigravity-session": (
            ".gemini/antigravity-ide/brain/demo/.system_generated/logs/transcript.jsonl",
            [
                {
                    "created_at": ts,
                    "type": "USER_INPUT",
                    "step_index": 1,
                    "content": marker,
                }
            ],
        ),
    }
    manifests = {m.name: m for m in discover()}
    settings.adopt_sources(list(manifests))
    store = Store()
    wl = Whitelist(store)
    for name, (relative, rows) in fixtures.items():
        path = tmp_path / relative
        path.parent.mkdir(parents=True)
        path.write_text("".join(json.dumps(r) + "\n" for r in rows))
        assert not settings.source_enabled(name)
        settings.set_source(name, True)
        manifest = manifests[name]
        assert run_poll(manifest, store, wl)["stored"] == 0
        assert not store.get_cursor(name)
        wl.sync()
        wl.set(name, "history", "all")
        first = run_poll(manifest, store, wl)
        assert first["stored"] == 1 and first["invalid"] == 0
        cursor = store.get_cursor(name)
        assert cursor
        assert run_poll(manifest, store, wl)["stored"] == 0
        assert store.get_cursor(name) == cursor
    result = search.search_memory(store.db, marker, source="session")
    assert {hit["source"] for hit in result["hits"]} == set(fixtures)
    store.close_thread()
