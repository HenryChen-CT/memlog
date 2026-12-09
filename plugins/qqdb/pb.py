"""最小 protobuf wire 解析，只读 NTQQ ``nt_msg.db`` 的 40800 消息体。

不依赖 ``protobuf`` 运行时：插件用 ``python3 -I`` 启动，少一个依赖少一份风险。

字段号来自 ``QQBackup/nt_msg_db_util`` 的 ``c2c_40800.proto``（本机 QQ 7.0.2 实测可解）：

- ``MsgBody.content`` = 40800，重复
- ``MsgContent``：``content_type`` 45002、``text`` 45101、
  ``filename`` 45402、``img_width`` 45411、``img_height`` 45412、
  ``duration`` 45415、``pic_sub_type`` 45003、``text_fallback`` 45815（重复）、
  ``reply_msg_id`` 47401、``reply_summary`` 47413、``ark_json`` 47901、``multi_forward_xml`` 48602

转发的聊天记录只带一张卡片：标题 + 条数 + 前几条预览（每条截断），全文要凭 resid 去服务器拉，
本地库里没有，所以只能渲染卡片。卡片有两种：新版 content_type 16 的 XML（48602），
老版 content_type 10 的 Ark JSON（47901，``app=com.tencent.multimsg``）。

图片是不是表情看 ``pic_sub_type``：普通图片是 0，表情 / 动画表情非 0（实测 1、2、13）。
proto 里叫 ``sticker`` 的 45600 不能用：它是嵌套的图片元数据，只在自己发出的消息上出现，
截图和表情都有，拿它判断会把自己发的所有截图记成 ``[表情]``。
"""

import json
from xml.etree import ElementTree

# MsgContent.content_type 的取值（来自 nt_msg_db_util 的模型说明）
CT_TEXT = 1
CT_IMAGE = 2
CT_STICKER = 5
CT_VIDEO = 9


def _varint(buf: bytes, i: int):
    value = shift = 0
    while True:
        if i >= len(buf):
            raise ValueError("truncated varint")
        b = buf[i]
        i += 1
        value |= (b & 0x7F) << shift
        if not b & 0x80:
            return value, i
        shift += 7
        if shift > 63:
            raise ValueError("varint too long")


def _fields(buf: bytes):
    """逐个产出 (field_number, wire_type, value)；遇到不完整的数据直接停止。"""
    i = 0
    n = len(buf)
    while i < n:
        try:
            tag, i = _varint(buf, i)
            num, wire = tag >> 3, tag & 7
            if wire == 0:
                value, i = _varint(buf, i)
            elif wire == 2:
                length, i = _varint(buf, i)
                if length < 0 or i + length > n:
                    return
                value, i = buf[i:i + length], i + length
            elif wire == 5:
                value, i = buf[i:i + 4], i + 4
            elif wire == 1:
                value, i = buf[i:i + 8], i + 8
            else:
                return      # 不认识的 wire type：放弃剩余部分，已解析的仍可用
        except ValueError:
            return          # 截断 / 损坏的 blob：只保留已解析部分
        yield num, wire, value


def _text(value) -> str | None:
    if not isinstance(value, (bytes, bytearray)):
        return None
    try:
        return value.decode("utf-8")
    except UnicodeDecodeError:
        return None


def segments(blob: bytes | None) -> list[dict]:
    """把 40800 解析成段列表；结构不认识时返回空列表。"""
    if not blob:
        return []
    out = []
    for num, wire, value in _fields(blob):
        if num != 40800 or wire != 2:
            continue
        seg = {"content_type": None, "text": None, "filename": None,
               "img_width": 0, "img_height": 0, "duration": 0,
               "sticker": False, "fallbacks": [], "reply_msg_id": None,
               "reply_summary": None, "forward_xml": None, "ark_json": None,
               # 附件元数据（不复制文件，只记引用）
               "filesize": 0, "md5": "", "file_ext": None, "cdn_path": None,
               "cdn_url": None, "cdn_urls": [], "local_path": None, "filepath": None}
        for n2, w2, v2 in _fields(value):
            if n2 == 45002 and w2 == 0:
                seg["content_type"] = v2
            elif n2 == 45003 and w2 == 0:
                seg["sticker"] = v2 != 0
            elif n2 == 45101 and w2 == 2:
                seg["text"] = _text(v2) or ""
            elif n2 == 45402 and w2 == 2:
                seg["filename"] = _text(v2) or ""
            elif n2 == 45403 and w2 == 2:
                seg["filepath"] = _text(v2)
            elif n2 == 45405 and w2 == 0:
                seg["filesize"] = v2
            elif n2 == 45406 and w2 == 2:
                seg["md5"] = v2.hex() if v2 else ""
            elif n2 == 45411 and w2 == 0:
                seg["img_width"] = v2
            elif n2 == 45412 and w2 == 0:
                seg["img_height"] = v2
            elif n2 == 45415 and w2 == 0:
                seg["duration"] = v2
            elif n2 == 45419 and w2 == 2:
                seg["file_ext"] = _text(v2)
            elif n2 == 45504 and w2 == 2:
                seg["cdn_path"] = _text(v2)
            elif n2 == 45802 and w2 == 2:
                u = _text(v2)
                if u:
                    seg["cdn_urls"].append(u)
            elif n2 == 45803 and w2 == 2:
                u = _text(v2)
                if u:
                    seg["cdn_urls"].append(u)
            elif n2 == 45804 and w2 == 2:
                u = _text(v2)
                if u:
                    seg["cdn_urls"].append(u)
            elif n2 == 45812 and w2 == 2:
                seg["local_path"] = _text(v2)
            elif n2 == 45815 and w2 == 2:
                t = _text(v2)
                if t:
                    seg["fallbacks"].append(t)
            elif n2 == 47401 and w2 == 0:
                seg["reply_msg_id"] = v2
            elif n2 == 47413 and w2 == 2:
                seg["reply_summary"] = _text(v2)
            elif n2 == 47901 and w2 == 2:
                seg["ark_json"] = _text(v2)
            elif n2 == 48602 and w2 == 2:
                seg["forward_xml"] = _text(v2)
        seg["cdn_url"] = seg["cdn_urls"][0] if seg["cdn_urls"] else None
        out.append(seg)
    return out


def _forward_card(title: str, total, previews: list[str]) -> str:
    """转发卡片 → 「[聊天记录] 标题（n 条）」+ 预览行。"""
    head = f"[聊天记录] {title}"
    if str(total or "").isdigit():
        head += f"（{total} 条）"
    return "\n".join([head, *previews])


def _forward_xml_text(xml: str | None) -> str | None:
    """新版 XML 卡片：第一个 title 是标题，其余是预览；解析不了返回 None，交给占位兜底。"""
    if not xml or "<!DOCTYPE" in xml or "<!ENTITY" in xml:    # 外来数据：不让实体展开
        return None
    try:
        root = ElementTree.fromstring(xml)
    except ElementTree.ParseError:
        return None
    titles = [t for t in ((e.text or "").strip() for e in root.iter("title")) if t]
    if not titles:
        return None
    return _forward_card(titles[0], root.get("tSum"), titles[1:])


def _forward_ark_text(ark: str | None) -> str | None:
    """老版 Ark JSON 卡片：只认 com.tencent.multimsg，别的 Ark（小程序 / 分享）不当转发记录。"""
    try:
        card = json.loads(ark or "")
        if card.get("app") != "com.tencent.multimsg":
            return None
        detail = card["meta"]["detail"]
        title = (detail.get("source") or "").strip()
        previews = [n["text"].strip() for n in detail.get("news") or [] if (n.get("text") or "").strip()]
        try:
            total = json.loads(card.get("extra") or "{}").get("tsum")
        except ValueError:
            total = None
    except (ValueError, KeyError, TypeError, AttributeError):
        return None
    if not title:
        return None
    return _forward_card(title, total, previews)


def _segment_text(seg: dict) -> str | None:
    if seg["text"]:
        return seg["text"]
    forwarded = _forward_xml_text(seg["forward_xml"]) or _forward_ark_text(seg["ark_json"])
    if forwarded:
        return forwarded
    if seg["sticker"] or seg["content_type"] == CT_STICKER:
        return "[表情]"
    if seg["content_type"] == CT_IMAGE and seg["img_width"] > 0:
        return "[图片]"
    if seg["content_type"] == CT_VIDEO or (seg["content_type"] == CT_IMAGE and seg["duration"] > 0):
        return "[视频]"
    for t in seg["fallbacks"]:      # 图片 / 贴图带的降级文本（如「[动画表情]」）优先于通用占位
        if t:
            return t
    if seg["filename"]:
        return f"[文件] {seg['filename']}"
    if seg["content_type"] == CT_IMAGE:
        return "[图片]"
    return None


# 没有可读段时按表里的 msg_type 给个占位，至少让时间线不断
TYPE_PLACEHOLDERS = {3: "[文件]", 8: "[聊天记录]", 11: "[聊天记录]", 17: "[系统消息]", 19: "[通话]"}


def render_text(blob: bytes | None, msg_type: int | None = None) -> str:
    """40800 → 一条消息的文本；图文混排按段拼接。"""
    parts = []
    for seg in segments(blob):
        t = _segment_text(seg)
        if t:
            parts.append(t)
    if parts:
        return "\n".join(parts)
    return TYPE_PLACEHOLDERS.get(msg_type or 0, "")


def reply_to(blob: bytes | None) -> dict | None:
    """引用回复：返回 {"msg_id": ..., "summary": ...}，没有就返回 None。"""
    for seg in segments(blob):
        if seg["reply_msg_id"] is not None:
            return {"msg_id": seg["reply_msg_id"], "summary": seg["reply_summary"]}
    return None


# 附件类型：只记元数据 + QQ 本地缓存路径（引用，不复制文件、不落明文）
def _attachment(seg: dict) -> dict | None:
    ctype = seg["content_type"]
    if seg["sticker"] or ctype == CT_STICKER:
        return {"type": "sticker"}
    if ctype == CT_IMAGE and seg["img_width"] > 0:
        return _clean({
            "type": "image", "filename": seg["filename"] or None,
            "width": seg["img_width"] or None, "height": seg["img_height"] or None,
            "filesize": seg["filesize"] or None, "md5": seg["md5"] or None,
            "local_path": seg["local_path"], "cdn_url": seg["cdn_url"],
        })
    if ctype == CT_VIDEO or (ctype == CT_IMAGE and seg["duration"] > 0):
        return _clean({
            "type": "video", "filename": seg["filename"] or None,
            "duration": seg["duration"] or None, "filesize": seg["filesize"] or None,
            "md5": seg["md5"] or None, "local_path": seg["local_path"],
            "cdn_url": seg["cdn_url"],
        })
    if seg["filename"]:
        return _clean({
            "type": "file", "filename": seg["filename"], "filesize": seg["filesize"] or None,
            "ext": seg["file_ext"], "md5": seg["md5"] or None,
            "cdn_path": seg["cdn_path"] or None,
        })
    return None


def _clean(d: dict) -> dict:
    return {k: v for k, v in d.items() if v not in (None, "", 0, False)}


def attachments(blob: bytes | None, limit: int = 10) -> list[dict]:
    """40800 → 附件元数据列表（图片/视频/文件/表情），最多 limit 条。"""
    out = []
    for seg in segments(blob):
        item = _attachment(seg)
        if item:
            out.append(item)
        if len(out) >= limit:
            break
    return out


def unread_info(blob: bytes | None) -> dict:
    """``msg_unread_info_table`` 的 48902 → ``{"latest_seq": 41002, "read_seq": 41032}``，没有的字段不给。

    字段含义是从本机数据推断的（QQ 7.0.2，2026-11-27），没有公开说明：近 30 天有消息的 34 个会话里，
    41002 在 27 个里等于消息表该会话最大的 40003（消息序号），其余 7 个群落后于消息表；41032 从不大于 41002，
    27 个会话两者相等，7 个群 41032 更小，这 7 个群 41032 之后的消息要么全是别人发的、要么只有一条我自己发的。
    没有和 QQ 界面上的未读数核对过。"""
    out = {}
    for num, wire, value in _fields(blob or b""):
        if num != 48902 or wire != 2:
            continue
        for n2, w2, v2 in _fields(value):
            if w2 != 0:
                continue
            if n2 == 41002:
                out["latest_seq"] = v2
            elif n2 == 41032:
                out["read_seq"] = v2
    return out
