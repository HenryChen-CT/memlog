"""把一个 nt_msg.db 行映射成 memlog 事件（纯函数，方便单测）。"""
from datetime import datetime, timezone

import pb


def event_id(kind: str, msg_id: int) -> str:
    """表内稳定 id：群 g- / 私聊 c-。同一逻辑消息每次运行都得到同一个 id。"""
    return f"{'g' if kind == 'group' else 'c'}-{msg_id}"


IMAGE = "[图片]"


def with_image_text(text: str, attached: list[dict], ocr) -> str:
    """按顺序把 ``[图片]`` 占位换成 ``[图片 OCR] 识别出的文字``；识别不出的保留占位。"""
    images = [a for a in attached if a.get("type") == "image"]
    pieces = text.split(IMAGE)
    out = [pieces[0]]
    for i, rest in enumerate(pieces[1:]):
        found = ocr(images[i]) if i < len(images) else None
        out.append(f"[图片 OCR] {found}" if found else IMAGE)
        out.append(rest)
    return "".join(out)


def message_event(conv: dict, row: dict, *, my_uid: str | None, my_names: set[str], ocr=None,
                  remarks: dict[str, str] | None = None) -> dict | None:
    """返回事件 dict；没有可读内容（系统消息等）返回 None。

    ``row`` 字段：msg_id、ts（unix 秒）、sender_uid、name_card、name_remark、msg_type、subtype、blob。
    ``ocr``：可选，``ocr(图片附件) -> 文字 | None``，用来把图片里的文字写进正文。
    ``remarks``：uid → 我给好友设的备注（profile_info 的 20009）。
    """
    text = pb.render_text(row.get("blob"), row.get("msg_type"))
    if not text:
        return None

    sender_uid = row.get("sender_uid") or ""
    is_me = bool(my_uid) and sender_uid == my_uid
    if is_me:
        name = sorted(my_names)[0] if my_names else "我"
    elif conv["kind"] == "group":
        # 好友备注 > 群名片 > 消息里带的名字 > uid（2026-11-05 用户定）：群名片每个群不一样，
        # 同一个人会在不同群里叫不同名字（Owen 在一个群里叫「路人甲」）；备注是我起的，各群一致
        name = (remarks or {}).get(sender_uid) or row.get("name_card") or row.get("name_remark") or sender_uid
    else:
        name = conv["name"]

    extra = {"msg_id": row["msg_id"], "msg_type": row.get("msg_type"), "db": conv["kind"]}
    if row.get("subtype") is not None:
        extra["subtype"] = row["subtype"]
    reply = pb.reply_to(row.get("blob"))
    if reply:
        extra["reply"] = reply
    # 附件只记元数据 + QQ 本地缓存路径（引用，不复制文件、不落明文；议题 7）
    attached = pb.attachments(row.get("blob"))
    if ocr is not None and IMAGE in text:
        text = with_image_text(text, attached, ocr)

    return {
        "id": event_id(conv["kind"], row["msg_id"]),
        "conversation": conv,
        "ts": datetime.fromtimestamp(int(row["ts"]), tz=timezone.utc).isoformat(),
        "actor": {"id": sender_uid, "name": name, "is_me": is_me},
        "text": text,
        "attachments": attached,
        "capture": "file",
        "confidence": 1.0,
        "extra": extra,
    }
