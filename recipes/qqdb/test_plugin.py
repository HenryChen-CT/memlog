import sys
import pytest

pytestmark = pytest.mark.skipif(sys.platform != "darwin", reason="macOS-only plugin")

import importlib.util
import sqlite3
import sys
from pathlib import Path

HERE = Path(__file__).parent
sys.path.insert(0, str(HERE))
import pb        # noqa: E402

spec = importlib.util.spec_from_file_location("qqdb_plugin", HERE / "plugin.py")
qp = importlib.util.module_from_spec(spec)
spec.loader.exec_module(qp)

ME = "u_me"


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


def _field(num: int, value) -> bytes:
    if isinstance(value, int):
        return _varint(num << 3) + _varint(value)
    return _varint(num << 3 | 2) + _varint(len(value)) + value


def unread_blob(latest=None, read=None, peer=b"x") -> bytes:
    inner = _field(40010, 2) + _field(40021, peer)
    if latest is not None:
        inner += _field(41002, latest)
    if read is not None:
        inner += _field(41032, read)
    return _field(48902, inner)


def make_db():
    conn = sqlite3.connect(":memory:")
    for t in ("group_msg_table", "c2c_msg_table"):
        conn.execute(f'create table {t}("40021" text, "40027" integer, "40003" integer, "40050" integer, "40020" text)')
    conn.execute('create table msg_unread_info_table("48901" text, "48902" blob)')
    return conn


def msg(conn, table, key, peer, seq, ts, sender="u_other"):
    conn.execute(f"insert into {table} values (?,?,?,?,?)", (key, peer, seq, ts, sender))


GROUP = {"id": "工作群", "name": "工作群", "kind": "group", "_key": "123456"}
DM = {"id": "kai", "name": "kai", "kind": "private", "_key": "u_kai"}


def test_mirror_skips_the_compare_when_the_main_file_is_unchanged(tmp_path, monkeypatch):
    """主库文件没动就不再逐块比较（1.7 GB），只换上新的 -wal；主库变了照常比。"""
    import db
    src = tmp_path / "nt_msg.db"
    src.write_bytes(b"H" * db.HEADER_SIZE + b"page-1" * 1000)
    wal = tmp_path / "nt_msg.db-wal"
    wal.write_bytes(b"wal-1")
    work = tmp_path / "work"
    clean, written, full = db.prepare_mirror(src, work)
    assert full and clean.read_bytes() == b"page-1" * 1000 and (work / "mirror.db-wal").read_bytes() == b"wal-1"

    compared = []
    real = db._sync_changed_chunks
    monkeypatch.setattr(db, "_sync_changed_chunks", lambda s, d: compared.append(1) or real(s, d))
    wal.write_bytes(b"wal-2 longer")
    clean.write_bytes(b"page-1" * 999 + b"merged")      # 镜像打开过：-wal 里的页已经合进去，和主库不一样了
    _, written, full = db.prepare_mirror(src, work)
    assert (written, full, compared) == (0, False, [])
    assert (work / "mirror.db-wal").read_bytes() == b"wal-2 longer"
    assert clean.read_bytes().endswith(b"merged")       # 没有被主库的旧内容盖回去

    import os
    src.write_bytes(b"H" * db.HEADER_SIZE + b"page-1" * 999 + b"page-2")     # QQ 自己 checkpoint 了
    os.utime(src, ns=(src.stat().st_atime_ns, src.stat().st_mtime_ns + 1_000_000_000))
    _, written, full = db.prepare_mirror(src, work)
    assert compared == [1] and not full and written > 0
    assert clean.read_bytes() == b"page-1" * 999 + b"page-2"

    _, written, full = db.prepare_mirror(src, work, force_rebuild=True)       # 读失败后的整份重建不受影响
    assert full


def test_unread_info_reads_latest_and_read_seq():
    assert pb.unread_info(unread_blob(latest=120, read=117)) == {"latest_seq": 120, "read_seq": 117}
    assert pb.unread_info(unread_blob(latest=120)) == {"latest_seq": 120}
    assert pb.unread_info(None) == {} and pb.unread_info(b"\xff\xff") == {}


def test_read_positions_turns_read_seq_into_message_time():
    conn = make_db()
    for seq, ts in ((115, 1000), (116, 1010), (117, 1020), (118, 1030), (119, 1040)):
        msg(conn, "group_msg_table", "123456", 123456, seq, ts)
    msg(conn, "c2c_msg_table", "u_kai", 42, 7, 2000)
    msg(conn, "c2c_msg_table", "u_kai", 42, 8, 2010, sender=ME)
    conn.execute("insert into msg_unread_info_table values (?,?)", ("2_123456", unread_blob(119, 117)))
    conn.execute("insert into msg_unread_info_table values (?,?)", ("1_u_kai", unread_blob(8, 7)))
    read = qp.read_positions(conn, {"123456": GROUP, "u_kai": DM}, ME, since=0)
    assert read["工作群"] == {"last_read": qp.iso(1020), "has_unread": True, "mentions": 0}
    # 已读序号之后只有我自己发的那条：不算有未读
    assert read["kai"] == {"last_read": qp.iso(2000), "has_unread": False, "mentions": 0}
    assert qp.iso(1020) == "1970-01-01T00:17:00+00:00"


def test_read_positions_ignores_placeholder_rows_with_zero_time():
    # 同一个序号有两行，一行时间是 0：不能把已读位置算成 1970 年
    conn = make_db()
    msg(conn, "group_msg_table", "123456", 123456, 116, 1010)
    msg(conn, "group_msg_table", "123456", 123456, 117, 0)
    msg(conn, "group_msg_table", "123456", 123456, 117, 1020)
    msg(conn, "group_msg_table", "123456", 123456, 118, 1030)
    conn.execute("insert into msg_unread_info_table values (?,?)", ("2_123456", unread_blob(118, 117)))
    read = qp.read_positions(conn, {"123456": GROUP}, ME, since=0)
    assert read["工作群"] == {"last_read": qp.iso(1020), "has_unread": True, "mentions": 0}


def test_read_positions_skips_what_it_cannot_place():
    conn = make_db()
    msg(conn, "group_msg_table", "123456", 123456, 5, 1000)
    msg(conn, "c2c_msg_table", "u_kai", 42, 7, 2000)
    conn.execute("insert into msg_unread_info_table values (?,?)", ("2_123456", unread_blob(latest=5)))   # 没有已读序号
    other = {"id": "别的群", "name": "别的群", "kind": "group", "_key": "999"}                              # 未读表里没有
    quiet = {"id": "很久没说话", "name": "很久没说话", "kind": "private", "_key": "u_quiet"}                # 近期没有消息
    conn.execute("insert into msg_unread_info_table values (?,?)", ("1_u_quiet", unread_blob(3, 3)))
    assert qp.read_positions(conn, {"123456": GROUP, "999": other, "u_quiet": quiet}, ME, since=0) == {}


def test_read_positions_nothing_read_yet():
    conn = make_db()
    msg(conn, "group_msg_table", "123456", 123456, 5, 1000)
    conn.execute("insert into msg_unread_info_table values (?,?)", ("2_123456", unread_blob(5, 0)))
    read = qp.read_positions(conn, {"123456": GROUP}, ME, since=0)
    assert read["工作群"] == {"last_read": qp.iso(0), "has_unread": True, "mentions": 0}


def test_read_positions_marks_muted_groups():
    # 免打扰的群（消息设置 2 / 3 / 4）标上 muted：QQ 的角标不算它们，核心不列正文
    conn = make_db()
    msg(conn, "group_msg_table", "123456", 123456, 5, 1000)
    msg(conn, "c2c_msg_table", "u_kai", 42, 7, 2000)
    conn.execute("insert into msg_unread_info_table values (?,?)", ("2_123456", unread_blob(5, 5)))
    conn.execute("insert into msg_unread_info_table values (?,?)", ("1_u_kai", unread_blob(7, 7)))
    convs = {"123456": GROUP, "u_kai": DM}
    assert qp.read_positions(conn, convs, ME, since=0, masks={123456: 4})["工作群"]["muted"] is True
    read = qp.read_positions(conn, convs, ME, since=0, masks={123456: 1, 42: 4})
    assert "muted" not in read["工作群"] and "muted" not in read["kai"]
