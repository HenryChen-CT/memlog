from dataclasses import dataclass, field
from datetime import datetime

CAPTURES = {"api", "ax", "ocr", "asr", "file"}


class EventError(ValueError):
    pass


@dataclass
class Event:
    id: str
    source: str
    conversation: dict
    ts: str
    actor: dict
    text: str
    ts_end: str | None = None
    thread_id: str | None = None
    capture: str = "api"
    confidence: float = 1.0
    attachments: list = field(default_factory=list)
    extra: dict = field(default_factory=dict)


def _check_ts(value, name):
    try:
        dt = datetime.fromisoformat(value)
    except (TypeError, ValueError):
        raise EventError(f"{name} is not ISO-8601: {value!r}")
    if dt.tzinfo is None:
        raise EventError(f"{name} has no timezone: {value!r}")


def parse_event(d: dict, source: str) -> Event:
    if not isinstance(d.get("id"), str) or not d["id"]:
        raise EventError("missing id")
    conv = d.get("conversation") or {}
    if not all(isinstance(conv.get(k), str) and conv.get(k) for k in ("id", "name", "kind")):
        # 读不出会话名的一律丢弃（议题 7）
        raise EventError(f"conversation needs id/name/kind: {conv!r}")
    _check_ts(d.get("ts"), "ts")
    if d.get("ts_end") is not None:
        _check_ts(d["ts_end"], "ts_end")
    if not isinstance(d.get("text"), str):
        raise EventError("text must be a string")
    capture = d.get("capture", "api")
    if capture not in CAPTURES:
        raise EventError(f"unknown capture {capture!r}")
    try:
        confidence = float(d.get("confidence", 1.0))
    except (TypeError, ValueError):
        raise EventError("confidence must be a number")
    if not 0.0 <= confidence <= 1.0:
        raise EventError(f"confidence out of range: {confidence}")
    actor = d.get("actor") or {}
    return Event(
        id=d["id"], source=source, conversation=conv, ts=d["ts"], actor=actor, text=d["text"],
        ts_end=d.get("ts_end"), thread_id=d.get("thread_id"), capture=capture, confidence=confidence,
        attachments=list(d.get("attachments") or []), extra=dict(d.get("extra") or {}),
    )
