import sys
import pytest

pytestmark = pytest.mark.skipif(sys.platform != "darwin", reason="macOS-only plugin")

import importlib.util
import sys
from datetime import datetime, timezone
from pathlib import Path

HERE = Path(__file__).parent
sys.path.insert(0, str(HERE))
import pb        # noqa: E402
import render    # noqa: E402


# ── 构造 protobuf（只在测试里用；字段号与 pb.py 文档一致）──────────────────

def _varint(n: int) -> bytes:
    out = bytearray()
    while True:
        b = n & 0x7F
        n >>= 7
        if n:
            out.append(b | 0x80)
        else:
            out.append(b)
            return bytes(out)


def _tag(field: int, wire: int) -> bytes:
    return _varint(field << 3 | wire)


def _f_varint(field: int, value: int) -> bytes:
    return _tag(field, 0) + _varint(value)


def _f_bytes(field: int, value: bytes) -> bytes:
    return _tag(field, 2) + _varint(len(value)) + value


def content(**kw) -> bytes:
    out = b""
    if "ctype" in kw:
        out += _f_varint(45002, kw["ctype"])
    if "text" in kw:
        out += _f_bytes(45101, kw["text"].encode())
    if "filename" in kw:
        out += _f_bytes(45402, kw["filename"].encode())
    if "img_w" in kw:
        out += _f_varint(45411, kw["img_w"])
    if "img_h" in kw:
        out += _f_varint(45412, kw["img_h"])
    if "duration" in kw:
        out += _f_varint(45415, kw["duration"])
    if "filesize" in kw:
        out += _f_varint(45405, kw["filesize"])
    if "md5" in kw:
        out += _f_bytes(45406, bytes.fromhex(kw["md5"]))
    if "ext" in kw:
        out += _f_bytes(45419, kw["ext"].encode())
    if "local_path" in kw:
        out += _f_bytes(45812, kw["local_path"].encode())
    if "cdn_url" in kw:
        out += _f_bytes(45802, kw["cdn_url"].encode())
    if "cdn_path" in kw:
        out += _f_bytes(45504, kw["cdn_path"].encode())
    if kw.get("sticker"):
        out += _f_varint(45003, 1)              # pic_sub_type 非 0 = 表情
    if kw.get("sent_meta"):
        out += _f_bytes(45600, b"\n\x02\x08\x01")  # 自己发出的图片带的嵌套元数据
    for fb in kw.get("fallbacks", []):
        out += _f_bytes(45815, fb.encode())
    if "reply_id" in kw:
        out += _f_varint(47401, kw["reply_id"])
    if "reply_summary" in kw:
        out += _f_bytes(47413, kw["reply_summary"].encode())
    if "ark_json" in kw:
        out += _f_bytes(47901, kw["ark_json"].encode())
    if "forward_xml" in kw:
        out += _f_bytes(48602, kw["forward_xml"].encode())
    return out


def body(*contents: bytes) -> bytes:
    return b"".join(_f_bytes(40800, c) for c in contents)


# ── 40800 解析 ─────────────────────────────────────────────────────────────

def test_plain_text():
    assert pb.render_text(body(content(ctype=1, text="数据修好了"))) == "数据修好了"


def test_mixed_image_and_text():
    blob = body(content(ctype=1, text="看下这个"),
                content(ctype=2, img_w=640, img_h=480))
    assert pb.render_text(blob) == "看下这个\n[图片]"


def test_sticker_and_video():
    assert pb.render_text(body(content(ctype=5, sticker=True))) == "[表情]"
    assert pb.render_text(body(content(ctype=2, duration=12))) == "[视频]"
    assert pb.render_text(body(content(ctype=9))) == "[视频]"


def test_sent_screenshot_is_image_not_sticker():
    # 自己发的截图带 45600 嵌套元数据，以前被误判成 [表情]、附件也丢了 md5
    seg = content(ctype=2, img_w=1273, img_h=615, md5="b941ce2fd409a5efe24176d46fba905e", sent_meta=True)
    assert pb.render_text(body(seg)) == "[图片]"
    att = pb.attachments(body(seg))
    assert att[0]["type"] == "image" and att[0]["md5"] == "b941ce2fd409a5efe24176d46fba905e"
    # 自己发的表情：同样带 45600，但 pic_sub_type 非 0
    assert pb.render_text(body(content(ctype=2, img_w=48, img_h=48, sticker=True, sent_meta=True))) == "[表情]"


def test_text_fallback():
    blob = body(content(ctype=2, fallbacks=["[动画表情]"]))
    assert pb.render_text(blob) == "[动画表情]"


def test_system_placeholder_by_msg_type():
    assert pb.render_text(None, msg_type=17) == "[系统消息]"
    assert pb.render_text(None, msg_type=19) == "[通话]"
    assert pb.render_text(None, msg_type=2) == ""
    assert pb.render_text(b"", msg_type=2) == ""


FORWARD_XML = (
    "<?xml version='1.0' encoding='UTF-8' standalone=\"yes\"?> <msg serviceID=\"35\" templateID=\"1\" "
    "action=\"viewMultiMsg\" brief=\"[聊天记录]\" m_resid=\"abc\" tSum=\"2\" flag=\"3\"><item layout=\"1\"> "
    "<title color=\"#000000\" size=\"34\">Avery的聊天记录</title>"
    "<title color=\"#777777\" size=\"26\">Avery: WC create有个bug</title>"
    "<title color=\"#777777\" size=\"26\">Avery: [图片]</title> <hr></hr> "
    "<summary color=\"#808080\">查看2条转发消息</summary></item> <source name=\"Avery的聊天记录\"></source> </msg>"
)


def test_forwarded_chat_renders_card_preview():
    blob = body(content(ctype=16, forward_xml=FORWARD_XML))
    assert pb.render_text(blob, msg_type=8) == (
        "[聊天记录] Avery的聊天记录（2 条）\nAvery: WC create有个bug\nAvery: [图片]")


def test_forwarded_chat_renders_old_ark_card():
    import json
    ark = json.dumps({
        "app": "com.tencent.multimsg", "desc": "[聊天记录]",
        "extra": json.dumps({"filename": "x", "tsum": 6}) + "\n",
        "meta": {"detail": {"news": [{"text": "Avery: [图片]template 改了"}, {"text": "Avery: 没同步过去"}],
                            "source": "Avery和Blair的聊天记录", "summary": "查看6条转发消息"}},
    }, ensure_ascii=False)
    assert pb.render_text(body(content(ctype=10, ark_json=ark)), msg_type=11) == (
        "[聊天记录] Avery和Blair的聊天记录（6 条）\nAvery: [图片]template 改了\nAvery: 没同步过去")
    other = json.dumps({"app": "com.tencent.miniapp", "meta": {"detail": {"source": "x"}}})
    assert pb.render_text(body(content(ctype=10, ark_json=other)), msg_type=11) == "[聊天记录]"
    assert pb.render_text(body(content(ctype=10, ark_json="{bad")), msg_type=11) == "[聊天记录]"


def test_forwarded_chat_unreadable_card_falls_back_to_placeholder():
    assert pb.render_text(body(content(ctype=16, forward_xml="<msg")), msg_type=8) == "[聊天记录]"
    entity = '<!DOCTYPE m [<!ENTITY a "x">]><msg><title>&a;</title></msg>'
    assert pb.render_text(body(content(ctype=16, forward_xml=entity)), msg_type=8) == "[聊天记录]"
    assert pb.render_text(body(content(ctype=16, forward_xml="<msg></msg>")), msg_type=11) == "[聊天记录]"


def test_broken_blob_does_not_raise():
    assert pb.render_text(b"\xff\xff\xff", msg_type=2) == ""
    assert pb.segments(b"\x1a\x05short") == []


def test_reply_to():
    blob = body(content(ctype=1, text="收到", reply_id=123, reply_summary="原消息"))
    assert pb.reply_to(blob) == {"msg_id": 123, "summary": "原消息"}
    assert pb.reply_to(body(content(ctype=1, text="没有引用"))) is None


# ── 行 → 事件 ───────────────────────────────────────────────────────────────

CONV = {"id": "测试群", "name": "测试群", "kind": "group"}


def row(**kw):
    base = {"msg_id": 42, "ts": 1792634310, "sender_uid": "u_alice", "name_card": "爱丽丝",
            "name_remark": "Alice", "msg_type": 2, "subtype": 1,
            "blob": body(content(ctype=1, text="hello"))}
    base.update(kw)
    return base


def test_event_basic_mapping():
    ev = render.message_event(CONV, row(), my_uid="u_me", my_names={"Blair"})
    assert ev["id"] == "g-42"
    assert ev["conversation"] == CONV
    assert ev["ts"] == datetime.fromtimestamp(1792634310, tz=timezone.utc).isoformat()
    assert ev["actor"] == {"id": "u_alice", "name": "爱丽丝", "is_me": False}
    assert ev["text"] == "hello"
    assert ev["capture"] == "file" and ev["confidence"] == 1.0
    assert ev["extra"]["msg_id"] == 42


def test_event_is_me_uses_config_name():
    ev = render.message_event(CONV, row(sender_uid="u_me"), my_uid="u_me", my_names={"Blair", "Blair Ng"})
    assert ev["actor"]["is_me"] is True
    assert ev["actor"]["name"] == "Blair"      # 排序后取第一个，跨进程稳定


def test_private_conversation_uses_peer_name():
    conv = {"id": "张三", "name": "张三", "kind": "private"}
    ev = render.message_event(conv, row(sender_uid="u_zhang", name_card=None, name_remark=None),
                              my_uid="u_me", my_names={"Blair"})
    assert ev["actor"]["name"] == "张三"
    assert ev["id"] == "c-42"


def test_group_name_fallbacks():
    ev = render.message_event(CONV, row(name_card="", name_remark=""),
                              my_uid="u_me", my_names={"Blair"})
    assert ev["actor"]["name"] == "u_alice"
    ev = render.message_event(CONV, row(name_card=None, name_remark="Alice"),
                              my_uid="u_me", my_names={"Blair"})
    assert ev["actor"]["name"] == "Alice"


def test_empty_message_skipped():
    assert render.message_event(CONV, row(blob=None, msg_type=2),
                                my_uid="u_me", my_names={"Blair"}) is None


def test_event_id_stable_and_distinct():
    a = render.message_event(CONV, row(), my_uid=None, my_names=set())
    b = render.message_event(CONV, row(), my_uid=None, my_names=set())
    c = render.message_event(CONV, row(msg_id=43), my_uid=None, my_names=set())
    assert a["id"] == b["id"] == "g-42"
    assert a["id"] != c["id"]


# ── 附件元数据（Task A）────────────────────────────────────────────────────

def test_image_attachment_metadata():
    md5 = "aabbccddeeff00112233445566778899"
    blob = body(content(ctype=2, img_w=640, img_h=480, filename="pic.jpg", filesize=123456,
                        md5=md5, local_path="/Users/x/Library/Containers/com.tencent.qq/Data/a.jpg",
                        cdn_url="https://cdn.example/a.jpg"))
    assert pb.render_text(blob) == "[图片]"
    assert pb.attachments(blob) == [{
        "type": "image", "filename": "pic.jpg", "width": 640, "height": 480,
        "filesize": 123456, "md5": md5,
        "local_path": "/Users/x/Library/Containers/com.tencent.qq/Data/a.jpg",
        "cdn_url": "https://cdn.example/a.jpg",
    }]


def test_file_attachment_metadata():
    blob = body(content(ctype=3, filename="report.pdf", filesize=999, ext="pdf",
                        md5="00112233445566778899aabbccddeeff", cdn_path="/cdn/x"))
    assert pb.render_text(blob) == "[文件] report.pdf"
    assert pb.attachments(blob) == [{
        "type": "file", "filename": "report.pdf", "filesize": 999, "ext": "pdf",
        "md5": "00112233445566778899aabbccddeeff", "cdn_path": "/cdn/x",
    }]


def test_video_and_sticker_attachment():
    video = body(content(ctype=9, filename="v.mp4", duration=12, filesize=1000, local_path="/tmp/v.mp4"))
    assert pb.attachments(video)[0]["type"] == "video"
    assert pb.attachments(video)[0]["duration"] == 12
    assert pb.attachments(body(content(ctype=5, sticker=True))) == [{"type": "sticker"}]


def test_text_has_no_attachments():
    assert pb.attachments(body(content(ctype=1, text="纯文本"))) == []
    assert pb.attachments(None) == []


def test_event_carries_attachments():
    blob = body(content(ctype=2, img_w=10, img_h=20, filename="a.png", filesize=5))
    ev = render.message_event(CONV, row(blob=blob), my_uid="u_me", my_names={"Blair"})
    assert ev["attachments"][0]["type"] == "image"
    assert ev["attachments"][0]["filename"] == "a.png"
    assert ev["text"] == "[图片]"


def test_attachments_are_metadata_only():
    """本地路径只作引用，不复制文件、不把文件内容写进事件。"""
    blob = body(content(ctype=2, img_w=1, img_h=1, local_path="/tmp/x.jpg"))
    item = pb.attachments(blob)[0]
    assert set(item) <= {"type", "filename", "width", "height", "filesize", "md5",
                         "local_path", "cdn_url", "duration", "ext", "cdn_path"}


def test_group_sender_prefers_friend_remark_over_group_card():
    # 2026-11-05：群名片每个群不同（Owen 在一个群叫「路人甲」），好友备注是我起的、各群一致
    ev = render.message_event(CONV, row(sender_uid="u_owen", name_card="路人甲", name_remark="owen_nick"),
                              my_uid="u_me", my_names={"Blair"}, remarks={"u_owen": "Owen"})
    assert ev["actor"]["name"] == "Owen" and ev["actor"]["id"] == "u_owen"
    ev = render.message_event(CONV, row(sender_uid="u_x", name_card="群名片", name_remark=None),
                              my_uid="u_me", my_names={"Blair"}, remarks={"u_owen": "Owen"})
    assert ev["actor"]["name"] == "群名片"
