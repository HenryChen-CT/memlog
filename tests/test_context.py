import json
import re

from memlog.context import citation, event_context, format_event
from memlog.events import parse_event
from memlog.store import Store


def put(s, id, text, conv="c1", ts="2026-10-19T09:00:00+00:00", thread=None, order=None,
        actor="Rowan Park", source="slack"):
    data = {"id": id, "conversation": {"id": conv, "name": conv, "kind": "public"},
            "ts": ts, "actor": {"id": actor, "name": actor}, "text": text}
    if thread:
        data["thread_id"] = thread
    if order:
        data["extra"] = {"order_key": order}
    s.upsert(parse_event(data, source=source))


def row(s, id, source="slack"):
    return dict(s.db.execute("select * from events where source=? and id=?", (source, id)).fetchone())


def test_thread_returns_every_message_in_order(memlog_env):
    s = Store()
    put(s, "m1", "第一条", thread="C1:1", ts="2026-10-19T09:01:00+00:00")
    put(s, "m2", "根因是 sibling 同步", thread="C1:1", ts="2026-10-19T09:02:00+00:00")
    put(s, "m3", "Seth 复现", thread="C1:1", ts="2026-10-19T09:03:00+00:00")
    put(s, "other", "另一个 thread", thread="C1:2", ts="2026-10-19T09:04:00+00:00")
    assert [r["id"] for r in event_context(s.db, row(s, "m2"))] == ["m1", "m2", "m3"]


def test_without_thread_takes_three_each_side_by_order_key(memlog_env):
    s = Store()
    for i in range(9):
        put(s, f"m{i}", f"消息 {i}", order=f"{i:010d}",
            ts=f"2026-10-19T09:{20 - i:02d}:00+00:00")   # ts 与顺序相反
    got = [r["id"] for r in event_context(s.db, row(s, "m4"))]
    # 计划原文用 7 条消息、断言 m1..m5，等于「前后各 2 条」，与 radius=3 和
    # 「前后各 3 条」的要求不符；这里用 9 条消息取 m4，m1..m7 正好各 3 条。
    assert got == ["m1", "m2", "m3", "m4", "m5", "m6", "m7"]


def test_citation_format_and_text(memlog_env):
    s = Store()
    put(s, "m1", "第一行\n第二行", actor="Seth Ortiz")
    line = format_event(row(s, "m1"))
    assert line.startswith("[Slack · c1 · Seth Ortiz · ")
    assert "第一行 第二行" in line
    assert re.search(r"\[\w+ · c1 · .+ · \d{2}-\d{2} \d{2}:\d{2}\]", citation(row(s, "m1")))


def test_citation_names_slack_workspace_other_than_home(memlog_env, monkeypatch):
    from memlog import context
    from memlog.context import source_phrase
    monkeypatch.setattr(context, "home_workspace", lambda: "acme")
    s = Store()
    for id, team in (("w", "Acme"), ("l", "Globex")):
        s.upsert(parse_event({"id": id, "conversation": {"id": f"C{id}", "name": "chat", "kind": "public"},
                              "ts": "2026-12-08T01:56:00+00:00", "actor": {"id": "k", "name": "kaixu"},
                              "text": "超时了", "extra": {"team": team}}, source="slack"))
    assert citation(row(s, "w")).startswith("[Slack · chat · kaixu · ")
    assert citation(row(s, "l")).startswith("[Slack Globex · chat · kaixu · ")
    assert source_phrase(row(s, "l")) == "Slack Globex #chat"
    monkeypatch.setattr(context, "home_workspace", lambda: None)   # 没配 workspace：不标
    assert citation(row(s, "l")).startswith("[Slack · chat · ")


def _put_image(s, id, atts, text="[图片]"):
    s.upsert(parse_event({"id": id, "conversation": {"id": "kai", "name": "kai", "kind": "dm"},
                          "ts": "2026-10-19T09:00:00+00:00", "actor": {"id": "k", "name": "kai"},
                          "text": text, "attachments": atts}, source="qqdb"))


def test_format_event_appends_original_image_paths(memlog_env, tmp_path):
    from memlog import context
    pic = tmp_path / "QQ" / "nt_qq_abc" / "nt_data" / "Pic" / "2026-10"
    (pic / "Ori").mkdir(parents=True)
    (pic / "Thumb").mkdir()
    md5_ori, md5_thumb = "a" * 32, "b" * 32
    (pic / "Ori" / f"{md5_ori}.png").write_bytes(b"x")
    (pic / "Thumb" / f"{md5_thumb}_0.jpg").write_bytes(b"x")
    direct = tmp_path / "direct.png"
    direct.write_bytes(b"x")
    s = Store()
    _put_image(s, "c-1", [
        {"type": "image", "md5": md5_ori, "width": 600, "height": 400},
        {"type": "image", "md5": md5_thumb, "width": 600, "height": 400},
        {"type": "image", "local_path": str(direct), "width": 600, "height": 400},
        {"type": "image", "md5": "c" * 32, "width": 600, "height": 400},      # 本机没有
        {"type": "image", "md5": md5_ori, "width": 40, "height": 40},         # 表情大小
        {"type": "file", "local_path": str(direct)},
    ], text="[图片 OCR] 红框里 [图片] [图片] [图片] [图片]")
    r = row(s, "c-1", source="qqdb")
    roots = (tmp_path / "QQ",)
    assert context.image_paths(r, roots=roots) == [
        str(pic / "Ori" / f"{md5_ori}.png"), str(pic / "Thumb" / f"{md5_thumb}_0.jpg"), str(direct)]
    assert "〔原图" not in format_event(r)                    # 默认不带，检索结果不变长

    # 跨月图片（消息在 2026-10，图片落在 2026-09）和新增文件（mtime 变化）都能找到
    old_pic = tmp_path / "QQ" / "nt_qq_abc" / "nt_data" / "Pic" / "2026-09" / "Ori"
    old_pic.mkdir(parents=True)
    md5_old = "d" * 32
    (old_pic / f"{md5_old}.jpg").write_bytes(b"x")
    _put_image(s, "c-cross", [{"type": "image", "md5": md5_old, "width": 600, "height": 400}])
    assert context.image_paths(row(s, "c-cross", source="qqdb"), roots=roots) == [str(old_pic / f"{md5_old}.jpg")]


def test_qq_image_disk_index_reused_across_cold_processes(memlog_env, tmp_path, monkeypatch):
    """跨进程共享落盘索引：历史月份 mtime 不变时不重扫，新增图片导致 mtime 变化时增量刷新。"""
    import os
    from memlog import context, paths

    qq_root = tmp_path / "QQ"
    m_old = qq_root / "nt_qq_abc" / "nt_data" / "Pic" / "2026-09"
    m_cur = qq_root / "nt_qq_abc" / "nt_data" / "Pic" / "2026-10"
    (m_old / "Ori").mkdir(parents=True)
    (m_cur / "Ori").mkdir(parents=True)
    (m_cur / "Thumb").mkdir(parents=True)
    md5_old = "1" * 32
    md5_thumb = "2" * 32
    md5_new = "3" * 32
    (m_old / "Ori" / f"{md5_old}.png").write_bytes(b"x")
    (m_cur / "Thumb" / f"{md5_thumb}_0.jpg").write_bytes(b"x")

    monkeypatch.setattr(context, "QQ_ROOTS", (qq_root,))
    context._MONTH_CACHE.clear()
    context._PIC_DIRS_CACHE.clear()
    context._DISK_INDEX_MEM.clear()

    s = Store()
    _put_image(s, "d-1", [{"type": "image", "md5": md5_thumb, "width": 600, "height": 400}])
    assert context.image_paths(row(s, "d-1", source="qqdb"), roots=context.QQ_ROOTS) == [
        str(m_cur / "Thumb" / f"{md5_thumb}_0.jpg")
    ]
    index_file = paths.state_dir() / "qq-pic-index.json"
    assert index_file.is_file()

    # 模拟新进程冷启动（清空内存缓存），且监控 scandir：不再扫 QQ 根目录和各月份 Ori/Thumb
    context._MONTH_CACHE.clear()
    context._PIC_DIRS_CACHE.clear()
    context._DISK_INDEX_MEM.clear()
    scanned = []
    real_scandir = os.scandir

    def spy_scandir(p):
        scanned.append(str(p))
        return real_scandir(p)

    monkeypatch.setattr(os, "scandir", spy_scandir)
    _put_image(s, "d-2", [{"type": "image", "md5": md5_old, "width": 600, "height": 400}])
    assert context.image_paths(row(s, "d-2", source="qqdb"), roots=context.QQ_ROOTS) == [
        str(m_old / "Ori" / f"{md5_old}.png")
    ]
    assert str(qq_root) not in scanned
    assert str(m_old / "Ori") not in scanned
    assert str(m_cur / "Thumb") not in scanned

    # 当月新增文件并推进目录 mtime（防文件系统时间粒度相同）→ 增量刷新能找到新图
    new_file = m_cur / "Ori" / f"{md5_new}.png"
    new_file.write_bytes(b"y")
    st = os.stat(m_cur / "Ori")
    os.utime(m_cur / "Ori", ns=(st.st_atime_ns, st.st_mtime_ns + 1_000_000_000))
    context._MONTH_CACHE.clear()
    context._DISK_INDEX_MEM.clear()
    _put_image(s, "d-3", [{"type": "image", "md5": md5_new, "width": 600, "height": 400}])
    assert context.image_paths(row(s, "d-3", source="qqdb"), roots=context.QQ_ROOTS) == [str(new_file)]


def test_format_event_images_flag(memlog_env, tmp_path):
    img = tmp_path / "shot.png"
    img.write_bytes(b"x")
    s = Store()
    _put_image(s, "c-2", [{"type": "image", "local_path": str(img), "width": 600, "height": 400}])
    _put_image(s, "c-3", [])
    assert format_event(row(s, "c-2", source="qqdb"), images=True).endswith(f"[图片] 〔原图 {img}〕")
    assert format_event(row(s, "c-3", source="qqdb"), images=True).endswith("[图片]")


def test_slack_image_paths_and_render_context_images_flag(memlog_env, tmp_path):
    from memlog.context import image_paths, render_context
    img = tmp_path / "F_SLK_1.png"
    img.write_bytes(b"png")
    s = Store()
    s.upsert(parse_event({
        "id": "C1:1.0",
        "conversation": {"id": "C1", "name": "team-chat", "kind": "public"},
        "ts": "2026-10-19T09:00:00+00:00",
        "actor": {"id": "U2", "name": "Kai"},
        "text": "看下\n[图片 OCR] 部署成功",
        "attachments": [{"type": "image", "file_id": "F_SLK_1", "local_path": str(img), "width": 800, "height": 600}],
    }, source="slack"))
    r = row(s, "C1:1.0", source="slack")
    assert image_paths(r) == [str(img)]
    assert "〔原图" not in render_context([r])
    assert f"〔原图 {img}〕" in render_context([r], images=True)

def test_window_ties_on_order_key_and_edges(memlog_env):
    # 只查前后几条（不再整段读出）：同一 order_key / ts 按 rowid 排，会话两端不越界
    s = Store()
    for i in range(6):
        put(s, f"m{i}", f"消息 {i}", ts="2026-10-19T09:00:00+00:00")
    assert [r["id"] for r in event_context(s.db, row(s, "m0"))] == ["m0", "m1", "m2", "m3"]
    assert [r["id"] for r in event_context(s.db, row(s, "m5"), radius=1)] == ["m4", "m5"]
    plan = " ".join(r[3] for r in s.db.execute(
        "explain query plan select * from events where source='slack' and conv_id='c1' "
        "and (coalesce(nullif(json_extract(extra, '$.order_key'), ''), ts), ts, rowid) < ('a', 'a', 1)"))
    assert "events_conv_order" in plan


def test_recordings_have_their_own_label():
    # 会话名默认就叫「录音 · 11-02 13:49」，来源标签再叫「录音」会读成「录音 · 录音 · …」
    from memlog.context import SOURCE_LABELS
    assert SOURCE_LABELS["murmur"] == "Murmur"


def test_format_event_shows_what_a_qq_reply_quotes():
    # 11-04：Rowan 引用 Dana「这个不用处理」回了「了解」，不带引用时秘书草稿写成「她回了解」
    from memlog.context import format_event
    row = {"source": "qqdb", "conv_name": "Dana", "conv_kind": "private", "actor_name": "Rowan",
           "ts": "2026-11-04T08:35:12+00:00", "text": "了解", "id": "c-1",
           "extra": json.dumps({"reply": {"msg_id": 9, "summary": "这个不用处理 [图片]"}}, ensure_ascii=False)}
    assert format_event(row).endswith("〔引用：这个不用处理 [图片]〕了解")
    assert format_event({**row, "extra": "{}"}).endswith("] 了解")
    long = json.dumps({"reply": {"summary": "x" * 100}})
    assert "〔引用：" + "x" * 60 + "…〕" in format_event({**row, "extra": long})
