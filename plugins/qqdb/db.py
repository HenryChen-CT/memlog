"""nt_msg.db 只读访问：钥匙串取 key、剥离 1024 字节头、用 SQLCipher 打开。

隐私边界：登录用的副本只写进 memlog 私有目录，且**仍是密文**（只是去掉 NTQQ 的
1024 字节自定义头）；查询结果只在内存里过滤，明文不落盘。
"""
from __future__ import annotations

import json
import shutil
import subprocess
from pathlib import Path

HEADER_SIZE = 1024
CHUNK = 8 << 20

DATA_ROOTS = (
    Path.home() / "Library/Containers/com.tencent.qq/Data/Library/Application Support/QQ",
    Path.home() / "Library/Application Support/QQ",
)

REPO = Path(__file__).resolve().parents[2]


def account_dir() -> Path | None:
    """找到当前账号的 ``nt_qq_<hash>`` 目录（取 nt_msg.db 最近改动的那个）。"""
    best = None
    for root in DATA_ROOTS:
        if not root.is_dir():
            continue
        for d in root.glob("nt_qq_*"):
            db = d / "nt_db" / "nt_msg.db"
            if not db.is_file():
                continue
            mtime = db.stat().st_mtime
            if best is None or mtime > best[0]:
                best = (mtime, d)
    return best[1] if best else None


def key() -> str:
    """从钥匙串读 QQ 数据库 key（service=memlog-qq-db-key, account=qq）。"""
    helper = REPO / "bin" / "memlog-keychain"
    if helper.is_file():
        r = subprocess.run([str(helper), "memlog-qq-db-key"], capture_output=True, text=True)
        if r.returncode == 0 and r.stdout.strip():
            return r.stdout.strip()
    r = subprocess.run(["security", "find-generic-password", "-s", "memlog-qq-db-key",
                        "-a", "qq", "-w"], capture_output=True, text=True)
    if r.returncode != 0 or not r.stdout.strip():
        raise RuntimeError("钥匙串里取不到 QQ 数据库 key（service=memlog-qq-db-key / account=qq）。"
                           "运行 .venv/bin/python plugins/qqdb/get_key.py 获取（需要你本人操作）")
    return r.stdout.strip()


def open_encrypted(path: Path, db_key: str):
    import sqlcipher3.dbapi2 as _sc        # 可选依赖 .[sqlcipher]：只有真正打开加密库时才需要
    conn = _sc.connect(str(path), timeout=10, isolation_level=None)
    conn.execute("PRAGMA cipher_page_size = 4096;")      # 必须在 key 之前
    conn.execute(f"PRAGMA key = '{db_key}';")
    conn.execute("PRAGMA kdf_iter = 4000;")
    conn.execute("PRAGMA cipher_hmac_algorithm = HMAC_SHA512;")     # 7.0.2 实测值
    conn.execute("PRAGMA cipher_kdf_algorithm = PBKDF2_HMAC_SHA512;")
    conn.execute("SELECT count(*) FROM sqlite_master").fetchone()   # 触发解密校验
    return conn


def strip_copy(src: Path, dst: Path) -> None:
    with open(src, "rb") as f, open(dst, "wb") as out:
        f.seek(HEADER_SIZE)
        shutil.copyfileobj(f, out, CHUNK)


def prepare_mirror(db_path: Path, work: Path, *, force_rebuild: bool = False) -> tuple[Path, int, bool]:
    """维护一份剥头后的私有镜像，按块增量同步；返回镜像路径。

    为什么不是每次整份复制：QQ 运行期间 nt_msg.db 主文件几乎每十几秒就被 WAL
    checkpoint 一次，整份复制会让 15 分钟一轮变成每天上百 GB 的写入。这里改成
    常驻镜像 + 逐块比较，只写变化的块；-wal 很小，整份覆盖。
    """
    work.mkdir(parents=True, exist_ok=True)
    clean = work / "mirror.db"
    wal_dst = work / "mirror.db-wal"
    src_wal = db_path.with_name(db_path.name + "-wal")

    meta = _read_meta(work)
    st = db_path.stat()                    # 读之前取：读的过程中主库又变了，下一轮会看出来再比一遍
    main_sig = [st.st_size, st.st_mtime_ns]
    expected = st.st_size - HEADER_SIZE
    same_source = clean.is_file() and meta.get("src") == str(db_path)
    if not force_rebuild and same_source and meta.get("main") == main_sig:
        # 主库文件没动：QQ 只往 -wal 里写了新内容，下面换上新的 -wal 就是最新的，不用把 1.7 GB 再比一遍。
        # 镜像里可能已经合进了旧 -wal 的页（打开过的镜像关闭时会 checkpoint），新 -wal 是在同一份主库上
        # 接着写的，盖上去结果一样。主库只在 QQ 自己 checkpoint 时才变（2026-11-27 采样 5 分钟没变过一次）
        full, written = False, 0
    else:
        full = force_rebuild or not same_source or clean.stat().st_size != expected
        if full:
            strip_copy(db_path, clean)
            written = expected
        else:
            written = _sync_changed_chunks(db_path, clean)
    _write_meta(work, db_path, main_sig)

    if src_wal.is_file():
        shutil.copyfile(src_wal, wal_dst)
    else:
        wal_dst.unlink(missing_ok=True)
    (work / "mirror.db-shm").unlink(missing_ok=True)
    return clean, written, full


def _read_meta(work: Path) -> dict:
    try:
        return json.loads((work / "mirror.meta.json").read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return {}


def _write_meta(work: Path, db_path: Path, main_sig: list | None = None) -> None:
    (work / "mirror.meta.json").write_text(json.dumps({"src": str(db_path), "main": main_sig}), encoding="utf-8")


def invalidate_mirror(work: Path) -> None:
    """删掉镜像，下次强制整份重建（用于处理读失败 / 源库被重建）。"""
    for name in ("mirror.db", "mirror.db-wal", "mirror.db-shm", "mirror.meta.json"):
        (work / name).unlink(missing_ok=True)


CHUNK_COMPARE = 4 << 20        # 每次比较 4 MB
CHUNK_WRITE = 64 << 10         # 块内再按 64 KB 粒度写，减少写放大


def _sync_changed_chunks(src: Path, dst: Path) -> int:
    """把 src（带 1024 字节头）里变化的块写进 dst（剥头镜像）；返回写入字节数。"""
    written = 0
    with open(src, "rb") as s, open(dst, "r+b") as d:
        s.seek(HEADER_SIZE)
        offset = 0
        while True:
            new = s.read(CHUNK_COMPARE)
            if not new:
                break
            d.seek(offset)
            old = d.read(len(new))
            if old != new:
                for i in range(0, len(new), CHUNK_WRITE):
                    a = new[i:i + CHUNK_WRITE]
                    if a != old[i:i + CHUNK_WRITE]:
                        d.seek(offset + i)
                        d.write(a)
                        written += len(a)
            offset += len(new)
    return written


def strip_copy_small(src: Path, work: Path, name: str) -> Path | None:
    """小库（group_info / profile_info）同样剥头后打开；用完由调用方删除。"""
    if not src.is_file():
        return None
    dst = work / f"{name}.clean.db"
    strip_copy(src, dst)
    return dst


def query(conn, sql: str, params=()) -> list[tuple]:
    return conn.execute(sql, params).fetchall()


def dict_rows(conn, sql: str, params=()) -> list[dict]:
    cur = conn.execute(sql, params)
    cols = [c[0] for c in cur.description]
    return [dict(zip(cols, row)) for row in cur.fetchall()]
