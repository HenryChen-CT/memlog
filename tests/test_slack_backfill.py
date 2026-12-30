import importlib.util
import json
from datetime import datetime, timezone
from pathlib import Path

from memlog import paths
from memlog.events import parse_event
from memlog.slack_backfill import backfill_slack_images, format_report
from memlog.store import Store


def _load_slack_images():
    img_path = paths.REPO / "plugins" / "slack" / "images.py"
    if not img_path.is_file():
        img_path = paths.REPO / "recipes" / "slack" / "images.py"
    spec = importlib.util.spec_from_file_location("_test_slack_images", img_path)
    mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)
    return mod


class _FakeOcr:
    def ocr_bytes(self, data: bytes, max_chars: int = 500) -> str | None:
        return f"OCR:{data.decode()}"

    def close(self) -> None:
        pass


class _FakeSlack:
    def __init__(self, history=None, replies=None, blobs=None):
        self.history = history or {}
        self.replies = replies or {}
        self.blobs = blobs or {}
        self.api_calls = []

    def api(self, method, **params):
        self.api_calls.append((method, params))
        if method == "conversations.history":
            key = (params["channel"], params["oldest"])
            msg = self.history.get(key)
            return {"ok": True, "messages": [msg] if msg else []}
        if method == "conversations.replies":
            msgs = self.replies.get((params["channel"], params["ts"]), [])
            return {"ok": True, "messages": msgs}
        return {"ok": False}

    def download(self, url, *, max_bytes=15 << 20, timeout=15.0):
        return self.blobs[url], "image/png"


def test_backfill_slack_images_dry_run_and_execute(memlog_env):
    now = datetime(2026, 12, 20, 12, 0, tzinfo=timezone.utc)
    s = Store()
    # 白名单内会话 C1，非白名单会话 C_DENY
    s.touch_conversation("slack", {"id": "C1", "name": "team-chat", "kind": "public"}, "allowed")
    s.touch_conversation("slack", {"id": "C_DENY", "name": "noisy", "kind": "public"}, "pending")

    # 1. 白名单内最近 30 天顶层带图事件（候选）
    s.upsert(parse_event({
        "id": "C1:1797000001.000100",
        "conversation": {"id": "C1", "name": "team-chat", "kind": "public"},
        "ts": "2026-12-18T10:00:00+00:00",
        "actor": {"id": "U2", "name": "Kai"},
        "text": "请看报错\n[图片]",
        "extra": {"team": "Acme", "team_id": "T1"},
    }, source="slack"))

    # 2. 白名单内最近 30 天 thread 多图事件（候选）
    s.upsert(parse_event({
        "id": "C1:1797000002.000200",
        "conversation": {"id": "C1", "name": "team-chat", "kind": "public"},
        "ts": "2026-12-19T10:00:00+00:00",
        "thread_id": "C1:1797000000.000001",
        "actor": {"id": "U2", "name": "Kai"},
        "text": "[图片 ×2]",
        "extra": {"team": "Acme", "team_id": "T1"},
    }, source="slack"))

    # 3. 超过 30 天的旧事件（不应入选）
    s.upsert(parse_event({
        "id": "C1:1790000000.000001",
        "conversation": {"id": "C1", "name": "team-chat", "kind": "public"},
        "ts": "2026-10-01T10:00:00+00:00",
        "actor": {"id": "U2", "name": "Kai"},
        "text": "[图片]",
        "extra": {"team": "Acme", "team_id": "T1"},
    }, source="slack"))

    # 4. 非白名单会话的事件（不应入选）
    s.upsert(parse_event({
        "id": "C_DENY:1797000003.000300",
        "conversation": {"id": "C_DENY", "name": "noisy", "kind": "public"},
        "ts": "2026-12-19T11:00:00+00:00",
        "actor": {"id": "U2", "name": "Kai"},
        "text": "[图片]",
        "extra": {"team": "Acme", "team_id": "T1"},
    }, source="slack"))

    # dry-run：不调网络、不写库、统计准确
    dry = backfill_slack_images(days=30, dry_run=True, now=now, store=s)
    assert dry == {"dry_run": True, "days": 30, "conversations": 1, "events": 2, "estimated_images": 3}
    assert "1 个会话，2 条事件（估算 3 张图）" in format_report(dry)

    # 模拟真实补采
    fake_slack = _FakeSlack(
        history={
            ("C1", "1797000001.000100"): {
                "ts": "1797000001.000100",
                "files": [{
                    "id": "F_H1", "name": "a.png", "mimetype": "image/png",
                    "original_w": 800, "original_h": 600,
                    "url_private_download": "https://files.slack.com/a.png",
                }],
            }
        },
        replies={
            ("C1", "1797000000.000001"): [
                {"ts": "1797000000.000001", "text": "parent"},
                {
                    "ts": "1797000002.000200",
                    "files": [
                        {"id": "F_H2", "name": "b.png", "mimetype": "image/png",
                         "original_w": 800, "original_h": 600,
                         "url_private_download": "https://files.slack.com/b.png"},
                        {"id": "F_H3", "name": "c.png", "mimetype": "image/png",
                         "original_w": 800, "original_h": 600,
                         "url_private_download": "https://files.slack.com/c.png"},
                    ],
                },
            ]
        },
        blobs={
            "https://files.slack.com/a.png": b"alpha",
            "https://files.slack.com/b.png": b"beta",
            "https://files.slack.com/c.png": b"gamma",
        },
    )
    images_mod = _load_slack_images()
    proc = images_mod.SlackImageProcessor(paths.state_dir(), quick=False, ocr_client=_FakeOcr())
    spaces = [(fake_slack, {"team": "Acme", "team_id": "T1"}, {"C1": {"id": "C1"}})]

    res = backfill_slack_images(days=30, dry_run=False, now=now, store=s, spaces=spaces, image_processor=proc)
    assert res["updated"] == 2 and res["images_downloaded"] == 3 and res["images_ocr"] == 3

    ev1 = s.get("slack", "C1:1797000001.000100")
    assert ev1["text"] == "请看报错\n[图片 OCR] OCR:alpha"
    atts1 = json.loads(ev1["attachments"])
    assert len(atts1) == 1 and Path(atts1[0]["local_path"]).is_file()

    ev2 = s.get("slack", "C1:1797000002.000200")
    assert ev2["text"] == "[图片 OCR] OCR:beta\n[图片 OCR] OCR:gamma"
    assert len(json.loads(ev2["attachments"])) == 2

    # 幂等：再跑一次 dry-run 候选为 0
    dry2 = backfill_slack_images(days=30, dry_run=True, now=now, store=s)
    assert dry2["events"] == 0


def test_backfill_does_not_cross_workspace_on_unmatched_team_and_closes_store_on_error(memlog_env, monkeypatch):
    import pytest
    from memlog import slack_backfill

    now = datetime(2026, 12, 20, 12, 0, tzinfo=timezone.utc)
    s = Store()
    s.touch_conversation("slack", {"id": "C_OTHER", "name": "other-ws", "kind": "public"}, "allowed")
    s.upsert(parse_event({
        "id": "C_OTHER:1797000010.000100",
        "conversation": {"id": "C_OTHER", "name": "other-ws", "kind": "public"},
        "ts": "2026-12-19T10:00:00+00:00",
        "actor": {"id": "U2", "name": "Kai"},
        "text": "[图片]",
        "extra": {"team": "BetaCorp", "team_id": "T_BETA"},
    }, source="slack"))

    wrong_slack = _FakeSlack()
    spaces = [(wrong_slack, {"team": "Acme", "team_id": "T_ACME"}, {"C1": {"id": "C1"}})]
    images_mod = _load_slack_images()
    proc = images_mod.SlackImageProcessor(paths.state_dir(), quick=False, ocr_client=_FakeOcr())

    res = backfill_slack_images(days=30, dry_run=False, now=now, store=s, spaces=spaces, image_processor=proc)
    assert res["skipped"] == 1 and res["updated"] == 0
    assert wrong_slack.api_calls == []

    # _build_spaces 抛错时自建 Store 连接应被关闭
    closed = []
    orig_close = Store.close_thread

    def spy_close(self):
        closed.append(True)
        return orig_close(self)

    monkeypatch.setattr(Store, "close_thread", spy_close)
    monkeypatch.setattr(slack_backfill, "_build_spaces", lambda _mod: (_ for _ in ()).throw(RuntimeError("boom")))
    with pytest.raises(RuntimeError, match="boom"):
        backfill_slack_images(days=30, dry_run=False, now=now)
    assert closed == [True]

