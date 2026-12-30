import sys
import pytest

pytestmark = pytest.mark.skipif(sys.platform != "darwin", reason="macOS-only plugin")

import json
import sys
from pathlib import Path

HERE = Path(__file__).parent
sys.path.insert(0, str(HERE))
import ocr       # noqa: E402
import render    # noqa: E402
from test_render import CONV, body, content, row   # noqa: E402

MD5 = "53144f7508560042e8d5691155a86ffa"


# ── 正文替换 ────────────────────────────────────────────────────────────────

def test_image_placeholder_replaced_in_order():
    blob = body(content(ctype=1, text="看下这两个"),
                content(ctype=2, img_w=800, img_h=600, md5=MD5),
                content(ctype=2, img_w=800, img_h=600, md5="0" * 32))
    texts = {MD5: "Couldn't Open the Workbook", "0" * 32: None}
    ev = render.message_event(CONV, row(blob=blob), my_uid="u_me", my_names=set(),
                              ocr=lambda att: texts[att["md5"]])
    assert ev["text"] == "看下这两个\n[图片 OCR] Couldn't Open the Workbook\n[图片]"


def test_without_ocr_text_unchanged():
    blob = body(content(ctype=2, img_w=800, img_h=600, md5=MD5))
    assert render.message_event(CONV, row(blob=blob), my_uid="u_me", my_names=set())["text"] == "[图片]"


def test_more_placeholders_than_image_attachments():
    """占位比图片附件多（比如退化成 [图片] 的段没带尺寸）时，多出来的保持占位。"""
    out = render.with_image_text("[图片]\n[图片]", [{"type": "image", "md5": MD5}], lambda att: "abc")
    assert out == "[图片 OCR] abc\n[图片]"


# ── 清理 ───────────────────────────────────────────────────────────────────

def test_clean_lines_drops_noise_and_caps():
    assert ocr.clean_lines(["53", "3", "Join the pilot", "  Pilot   Dates ", "删除", "x"]) == \
        "Join the pilot / Pilot Dates / 删除"
    assert ocr.clean_lines(["a" * 50] * 20, max_chars=60).endswith("…")
    assert ocr.clean_lines(["1", "2"]) == ""


# ── 找图 ───────────────────────────────────────────────────────────────────

def test_find_image_prefers_original_then_thumb(tmp_path):
    pic = tmp_path / "nt_data" / "Pic" / "2026-10"
    (pic / "Thumb").mkdir(parents=True)
    (pic / "Thumb" / f"{MD5}_0.png").write_bytes(b"t")
    assert ocr.find_image(tmp_path, {"md5": MD5.upper()}).name == f"{MD5}_0.png"
    (pic / "Ori").mkdir()
    (pic / "Ori" / f"{MD5}.png").write_bytes(b"o")
    assert ocr.find_image(tmp_path, {"md5": MD5}).name == f"{MD5}.png"


def test_image_index_matches_find_image(tmp_path):
    # 一轮只扫一次目录（逐张 glob 冷缓存一张 5 秒）；优先级和逐张查一致：原图 > _0 > _720，早的月份优先
    other = "1" * 32
    for month, sub, name in (("2026-09", "Thumb", f"{MD5}_720.png"), ("2026-10", "Thumb", f"{MD5}_0.png"),
                             ("2026-10", "Thumb", f"{other}_720.jpg"), ("2026-10", "Thumb", f"{other}_0.jpg"),
                             ("2026-08", "Ori", f"{other}.jpg")):
        d = tmp_path / "nt_data" / "Pic" / month / sub
        d.mkdir(parents=True, exist_ok=True)
        (d / name).write_bytes(b"x")
    index = ocr.image_index(tmp_path)
    for md5 in (MD5, other, "2" * 32):
        assert ocr.find_image(tmp_path, {"md5": md5}, index) == ocr.find_image(tmp_path, {"md5": md5})
    assert index[MD5].name == f"{MD5}_0.png" and index[other].name == f"{other}.jpg"
    assert ocr.image_index(None) == {} and ocr.image_index(tmp_path / "nope") == {}


def test_find_image_rejects_bad_md5_and_emoji_path(tmp_path):
    assert ocr.find_image(tmp_path, {"md5": "../../etc"}) is None
    emoji = tmp_path / "nt_data" / "Emoji" / "x.png"
    emoji.parent.mkdir(parents=True)
    emoji.write_bytes(b"e")
    assert ocr.find_image(tmp_path, {"local_path": str(emoji)}) is None


# ── 识别进程 ────────────────────────────────────────────────────────────────

FAKE_HELPER = """#!{python}
import json, struct, sys
calls = 0
while True:
    head = sys.stdin.buffer.read(4)
    if len(head) < 4:
        break
    data = sys.stdin.buffer.read(struct.unpack(">I", head)[0])
    calls += 1
    if data == b"hang":
        import time; time.sleep(30)
    sys.stdout.write(json.dumps({{"lines": [data.decode(), "call" + str(calls)], "ms": 1}}) + "\\n")
    sys.stdout.flush()
"""


def _setup(tmp_path, images: dict[str, bytes]):
    helper = tmp_path / "helper"
    helper.write_text(FAKE_HELPER.format(python=sys.executable), encoding="utf-8")
    helper.chmod(0o755)
    ori = tmp_path / "acct" / "nt_data" / "Pic" / "2026-10" / "Ori"
    ori.mkdir(parents=True)
    for md5, data in images.items():
        (ori / f"{md5}.png").write_bytes(data)
    return helper, tmp_path / "acct"


def test_image_ocr_runs_helper_once_per_md5(tmp_path):
    helper, account = _setup(tmp_path, {MD5: b"hello world"})
    reader = ocr.ImageOcr(account, helper=helper)
    att = {"type": "image", "md5": MD5, "width": 800, "height": 600}
    try:
        assert reader(att) == "hello world / call1"
        assert reader(dict(att)) == "hello world / call1"       # 同一 md5 不再识别
    finally:
        reader.close()
    assert reader.stats["ocr"] == 1


def test_image_ocr_skips_small_missing_and_gif(tmp_path):
    helper, account = _setup(tmp_path, {})
    reader = ocr.ImageOcr(account, helper=helper)
    assert reader({"md5": "1" * 32, "width": 30, "height": 30}) is None
    assert reader({"md5": "2" * 32, "width": 800, "height": 600}) is None
    gif = account / "nt_data" / "Pic" / "2026-10" / "Ori" / ("3" * 32 + ".gif")
    gif.write_bytes(b"GIF")
    assert reader({"md5": "3" * 32, "width": 800, "height": 600}) is None
    assert reader.stats == {"ocr": 0, "missing": 1, "skipped": 2, "failed": 0}
    assert reader.proc is None                                # 没有图要识别就不起进程


def test_image_ocr_disables_itself_on_timeout(tmp_path):
    helper, account = _setup(tmp_path, {MD5: b"hang", "4" * 32: b"later"})
    reader = ocr.ImageOcr(account, helper=helper, timeout=0.5)
    assert reader({"md5": MD5, "width": 800, "height": 600}) is None
    assert reader.disabled and reader.proc is None
    assert reader({"md5": "4" * 32, "width": 800, "height": 600}) is None


def test_missing_helper_means_no_ocr(tmp_path):
    reader = ocr.ImageOcr(tmp_path, helper=tmp_path / "nope")
    assert reader({"md5": MD5, "width": 800, "height": 600}) is None
    assert json.dumps(reader.stats)


def test_image_ocr_scans_recent_months_first_and_falls_back_once(tmp_path, monkeypatch):
    helper = tmp_path / "helper"
    helper.write_text(FAKE_HELPER.format(python=sys.executable), encoding="utf-8")
    helper.chmod(0o755)
    account = tmp_path / "acct"
    pic = account / "nt_data" / "Pic"
    recent_md5 = "a" * 32
    old_md5 = "b" * 32
    missing_md5 = "c" * 32
    for month, fname in (("2024-01", f"{old_md5}.png"), ("2025-06", "d" * 32 + ".png"),
                         ("2026-11", "e" * 32 + ".png"), ("2026-12", f"{recent_md5}.png")):
        d = pic / month / "Ori"
        d.mkdir(parents=True)
        (d / fname).write_bytes(b"img-" + month.encode())

    scanned_months: list[list[str] | None] = []
    real_image_index = ocr.image_index

    def spy_image_index(acct, months=None):
        scanned_months.append(list(months) if months is not None else None)
        return real_image_index(acct, months=months)

    monkeypatch.setattr(ocr, "image_index", spy_image_index)
    reader = ocr.ImageOcr(account, helper=helper)
    try:
        # 命中最近 2 个月：绝不扫描更早历史月份目录
        assert reader({"md5": recent_md5, "width": 800, "height": 600}) == "img-2026-12 / call1"
        assert scanned_months == [["2026-11", "2026-12"]]
        # 旧月份图片：兜底扫描剩余历史月份一次即可命中
        assert reader({"md5": old_md5, "width": 800, "height": 600}) == "img-2024-01 / call2"
        assert scanned_months == [["2026-11", "2026-12"], ["2024-01", "2025-06"]]
        # 缺失图片：不再重复全量扫描历史月份
        assert reader({"md5": missing_md5, "width": 800, "height": 600}) is None
        assert len(scanned_months) == 2
    finally:
        reader.close()


def test_image_ocr_uses_local_path_without_building_index(tmp_path, monkeypatch):
    helper = tmp_path / "helper"
    helper.write_text(FAKE_HELPER.format(python=sys.executable), encoding="utf-8")
    helper.chmod(0o755)
    img = tmp_path / "direct.png"
    img.write_bytes(b"direct-hit")
    called = []
    monkeypatch.setattr(ocr, "image_index", lambda *a, **k: called.append((a, k)) or {})
    reader = ocr.ImageOcr(tmp_path / "acct", helper=helper)
    try:
        assert reader({"md5": MD5, "local_path": str(img), "width": 800, "height": 600}) == "direct-hit / call1"
        assert called == []
    finally:
        reader.close()
