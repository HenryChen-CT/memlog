import pytest

from memlog.events import EventError, parse_event

GOOD = {
    "id": "C1:1.0",
    "conversation": {"id": "C1", "name": "team-chat", "kind": "public"},
    "ts": "2026-10-20T03:30:50+00:00",
    "actor": {"id": "U1", "name": "Dana Wu", "is_me": False},
    "text": "hello",
}


def test_parse_fills_defaults_and_forces_source():
    e = parse_event({**GOOD, "source": "spoofed"}, source="slack")
    assert e.source == "slack"
    assert e.capture == "api" and e.confidence == 1.0
    assert e.attachments == [] and e.thread_id is None


@pytest.mark.parametrize("patch", [
    {"id": ""},
    {"ts": "2026-10-20T03:30:50"},          # 没有时区
    {"conversation": {"id": "C1", "name": "", "kind": "public"}},  # 会话名为空
    {"capture": "telepathy"},
    {"confidence": 1.5},
    {"text": None},
])
def test_rejects_bad_events(patch):
    with pytest.raises(EventError):
        parse_event({**GOOD, **patch}, source="slack")
