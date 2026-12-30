import importlib.util
import io
import json
import os
import sys
import time
import urllib.request
from pathlib import Path

import pytest

HERE = Path(__file__).parent
sys.path.insert(0, str(HERE))


def _load(name: str, filename: str):
    spec = importlib.util.spec_from_file_location(name, HERE / filename)
    mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)
    return mod


slack_images = _load("slack_images_mod", "images.py")
slack_plugin = _load("slack_plugin_for_images", "plugin.py")
slack_api = _load("slack_api_for_images", "slack_api.py")


class _FakeOcr:
    def __init__(self, mapping=None):
        self.mapping = mapping or {}
        self.calls = 0

    def ocr_bytes(self, data: bytes, max_chars: int = 500) -> str | None:
        self.calls += 1
        return self.mapping.get(data, data.decode("utf-8", "ignore"))

    def close(self) -> None:
        pass


class _FakeResp:
    def __init__(self, body: bytes, content_type: str = "image/png", content_length: int | None = None):
        self._buf = io.BytesIO(body)
        self.headers = {"Content-Type": content_type}
        if content_length is not None:
            self.headers["Content-Length"] = str(content_length)

    def read(self, n: int = -1) -> bytes:
        return self._buf.read(n)

    def __enter__(self):
        return self

    def __exit__(self, *_a):
        return False


def test_redirect_handler_strips_sensitive_headers_off_slack_domain():
    handler = slack_api._SlackRedirectHandler()
    req = urllib.request.Request(
        "https://files.slack.com/files-pri/T1-F1/shot.png",
        headers={"Authorization": "Bearer xoxc-fake", "Cookie": "d=fake-cookie", "User-Agent": "Mozilla/5.0"},
    )
    # 1. 重定向到另一个 *.slack.com 子域：保留敏感 header
    same = handler.redirect_request(req, None, 302, "Found", {}, "https://edge.slack.com/file.png")
    assert same.get_header("Authorization") == "Bearer xoxc-fake"
    assert same.get_header("Cookie") == "d=fake-cookie"

    # 2. 重定向到外部 CDN / S3 域名：必须剥离 Authorization 和 Cookie
    external = handler.redirect_request(
        req, None, 302, "Found", {}, "https://s3.amazonaws.com/bucket/shot.png?sig=abc"
    )
    assert external.get_header("Authorization") is None
    assert external.get_header("Cookie") is None
    assert external.get_header("User-agent") == "Mozilla/5.0"


def test_download_file_rejects_non_image_and_oversized():
    class _Opener:
        def __init__(self, resp):
            self.resp = resp
            self.last_req = None

        def open(self, req, timeout=15):
            self.last_req = req
            return self.resp

    # 非 image/* 响应（例如 302 登录页返回 200 text/html）必须拦截
    html_opener = _Opener(_FakeResp(b"<html>login</html>", content_type="text/html; charset=utf-8"))
    with pytest.raises(slack_api.DownloadError, match="content-type"):
        slack_api.download_file("https://files.slack.com/f1.png", "xoxc-1", "ck", _opener=html_opener)

    # 流式超限拦截
    big_opener = _Opener(_FakeResp(b"x" * 1024, content_type="image/png"))
    with pytest.raises(slack_api.DownloadError, match="exceeds limit"):
        slack_api.download_file("https://files.slack.com/f2.png", "xoxc-1", "ck", max_bytes=100, _opener=big_opener)

    # 正常 image/png 返回字节与 content-type
    ok_opener = _Opener(_FakeResp(b"PNGDATA", content_type="image/png"))
    data, ct = slack_api.download_file("https://files.slack.com/f3.png", "xoxc-1", "ck", _opener=ok_opener)
    assert data == b"PNGDATA" and ct == "image/png"
    assert ok_opener.last_req.get_header("Authorization") == "Bearer xoxc-1"


def test_file_id_cache_is_idempotent_and_quick_preserves_ocr(tmp_path):
    state = tmp_path / "state"
    ocr = _FakeOcr({b"img-bytes": "报错 500"})
    dl_calls = []

    def downloader(url, *, max_bytes, timeout):
        dl_calls.append(url)
        return b"img-bytes", "image/png"

    msg = {
        "ts": "1792462580.000100",
        "user": "U2",
        "text": "看截图",
        "files": [{
            "id": "F_SHOT_1",
            "name": "err.png",
            "mimetype": "image/png",
            "original_w": 800,
            "original_h": 600,
            "size": 1024,
            "url_private_download": "https://files.slack.com/files-pri/T1-F1/err.png",
        }],
    }
    conv = {"id": "C1", "name": "team-chat", "is_private": False}

    # 第 1 轮完整采集：下载 + OCR + 落盘
    proc1 = slack_images.SlackImageProcessor(state, quick=False, ocr_client=ocr)
    ev1 = slack_plugin.to_event(msg, conv, "U1", "Acme", lambda u: "Kai", {"all"},
                                image_processor=proc1, downloader=downloader)
    proc1.close()
    assert ev1["text"] == "看截图\n[图片 OCR] 报错 500"
    assert len(ev1["attachments"]) == 1
    saved_path = Path(ev1["attachments"][0]["local_path"])
    assert saved_path.is_file()
    assert len(dl_calls) == 1 and ocr.calls == 1

    # 第 2 轮重复拉到同一条消息：按 file_id 命中缓存，0 网络请求、0 重复 OCR
    proc2 = slack_images.SlackImageProcessor(state, quick=False, ocr_client=ocr)
    ev2 = slack_plugin.to_event(msg, conv, "U1", "Acme", lambda u: "Kai", {"all"},
                                image_processor=proc2, downloader=downloader)
    proc2.close()
    assert ev2["text"] == ev1["text"]
    assert ev2["attachments"][0]["local_path"] == str(saved_path)
    assert len(dl_calls) == 1 and ocr.calls == 1

    # quick 快速轮：只读本地缓存，不下载不 OCR，且完整带出已有 OCR（不覆盖回 [图片]）
    proc_q = slack_images.SlackImageProcessor(state, quick=True)
    ev_q = slack_plugin.to_event(msg, conv, "U1", "Acme", lambda u: "Kai", {"all"},
                                 image_processor=proc_q, downloader=None)
    proc_q.close()
    assert ev_q["text"] == "看截图\n[图片 OCR] 报错 500"
    assert ev_q["attachments"][0]["local_path"] == str(saved_path)

    # quick 快速轮遇到未缓存的新图：不下载，保留 [图片] 占位
    msg_new = {**msg, "files": [{**msg["files"][0], "id": "F_UNSEEN"}]}
    proc_q2 = slack_images.SlackImageProcessor(state, quick=True)
    ev_q2 = slack_plugin.to_event(msg_new, conv, "U1", "Acme", lambda u: "Kai", {"all"},
                                  image_processor=proc_q2, downloader=downloader)
    proc_q2.close()
    assert ev_q2["text"] == "看截图\n[图片]"
    assert "local_path" not in ev_q2["attachments"][0]
    assert len(dl_calls) == 1


def test_large_image_falls_back_to_thumb_and_skips_gif_and_tiny(tmp_path):
    state = tmp_path / "state"
    seen_urls = []

    def downloader(url, *, max_bytes, timeout):
        seen_urls.append(url)
        return b"thumb-ok", "image/jpeg"

    proc = slack_images.SlackImageProcessor(state, quick=False, ocr_client=_FakeOcr())
    # >10MB 降级 thumb_1024
    large = {
        "id": "F_BIG",
        "name": "photo.png",
        "mimetype": "image/png",
        "original_w": 4000,
        "original_h": 3000,
        "size": 12 << 20,
        "url_private_download": "https://files.slack.com/orig.png",
        "thumb_1024": "https://files.slack.com/thumb_1024.jpg",
    }
    att, ocr_text = proc.process_file(large, downloader=downloader, msg_ts="1792462580.0")
    assert seen_urls == ["https://files.slack.com/thumb_1024.jpg"]
    assert ocr_text == "thumb-ok" and Path(att["local_path"]).suffix == ".jpg"

    # gif 与 <64px 小图直接跳过，不触发下载
    gif = {"id": "F_GIF", "name": "dance.gif", "mimetype": "image/gif", "original_w": 200, "original_h": 200,
           "url_private": "https://files.slack.com/dance.gif"}
    tiny = {"id": "F_ICON", "name": "icon.png", "mimetype": "image/png", "original_w": 32, "original_h": 32,
            "url_private": "https://files.slack.com/icon.png"}
    att_g, txt_g = proc.process_file(gif, downloader=downloader)
    att_t, txt_t = proc.process_file(tiny, downloader=downloader)
    proc.close()
    assert "local_path" not in att_g and txt_g is None
    assert "local_path" not in att_t and txt_t is None
    assert len(seen_urls) == 1


def test_download_failure_retries_up_to_cap(tmp_path):
    state = tmp_path / "state"
    attempts = 0

    def broken_downloader(url, *, max_bytes, timeout):
        nonlocal attempts
        attempts += 1
        raise slack_api.DownloadError("503")

    f = {
        "id": "F_DEAD",
        "name": "dead.png",
        "mimetype": "image/png",
        "original_w": 500,
        "original_h": 400,
        "url_private": "https://files.slack.com/dead.png",
    }
    for _ in range(5):
        proc = slack_images.SlackImageProcessor(state, quick=False, ocr_client=_FakeOcr())
        att, text = proc.process_file(f, downloader=broken_downloader)
        proc.close()
        assert "local_path" not in att and text is None
    assert attempts == slack_images.MAX_FAILS


def test_cleanup_images_by_age_and_total_bytes(tmp_path):
    state = tmp_path / "state"
    root = slack_images.images_root(state)
    month = root / "2026-09"
    month.mkdir(parents=True)

    now = 1_800_000_000.0
    old_file = month / "F_OLD.png"
    mid_file = month / "F_MID.png"
    new_file = month / "F_NEW.png"
    old_file.write_bytes(b"a" * 100)
    mid_file.write_bytes(b"b" * 200)
    new_file.write_bytes(b"c" * 200)
    os.utime(old_file, (now - 100 * 86400, now - 100 * 86400))  # 100 天前（超 90 天）
    os.utime(mid_file, (now - 10 * 86400, now - 10 * 86400))    # 10 天前（将因容量超限被清）
    os.utime(new_file, (now - 1 * 86400, now - 1 * 86400))      # 1 天前（保留）

    slack_images.save_index(root, {
        "F_OLD": {"path": str(old_file), "ocr": "old", "status": "ok", "ts": now - 100 * 86400, "size": 100},
        "F_MID": {"path": str(mid_file), "ocr": "mid", "status": "ok", "ts": now - 10 * 86400, "size": 200},
        "F_NEW": {"path": str(new_file), "ocr": "new", "status": "ok", "ts": now - 1 * 86400, "size": 200},
    })

    res = slack_images.cleanup_images(state, max_days=90, max_bytes=250, now=now)
    assert res == {"deleted_files": 2, "freed_bytes": 300}
    assert not old_file.exists() and not mid_file.exists() and new_file.exists()
    idx = slack_images.load_index(root)
    assert list(idx.keys()) == ["F_NEW"]
