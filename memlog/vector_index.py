"""向量检索用的内存映射索引。

为什么要有它：以前每次检索都从 embeddings 表把全部向量（约 8 万条 × 4KB）连同原文读出来，再在 Python 里
逐条点积，单次 1.5～1.9 秒，聊天层 0.8 秒超时，语义结果总是被丢掉。实测时间几乎全花在读 blob 上，点积本身
只要几十毫秒。

做法：
- 向量另存一份到 ``state/vectors/<model>.vec``（float32 连续存放），旁边 ``.ids`` 存每行的
  (变更序号, events.rowid)，``.json`` 记有效行数和水位。读取用 numpy memmap：多个 MCP 进程共用系统页缓存，
  不各自占一份内存。
- embeddings 表的插入 / 更新由触发器写进 ``embedding_log``（AUTOINCREMENT，序号单调、不复用）。
  刷新时只追加水位之后的变更；同一条消息多次写入时只认最后一行。
- 删除不用同步：检索时候选行号来自 events 表（带日期 / 来源 / 人的过滤），已删除的消息自然不在里面。
- 失效行（被覆盖的旧向量）超过三成就整份重建，重建后清掉已用过的日志。

这份文件只是缓存，坏了或删了会自动重建；embeddings 表才是事实来源。
"""
import json
import os
import re
import sqlite3
import sys
import uuid
from contextlib import contextmanager

try:
    import fcntl
except ImportError:
    fcntl = None

try:
    import msvcrt
except ImportError:
    msvcrt = None

import numpy as np

from memlog import paths
from memlog.fsutil import replace_file


@contextmanager
def _file_lock(lock_file):
    """跨平台排他文件锁：POSIX 用 fcntl.flock，Windows 用 msvcrt.locking。"""
    if fcntl is not None:
        fcntl.flock(lock_file, fcntl.LOCK_EX)
        try:
            yield
        finally:
            fcntl.flock(lock_file, fcntl.LOCK_UN)
    elif msvcrt is not None:
        lock_file.seek(0)
        msvcrt.locking(lock_file.fileno(), msvcrt.LK_LOCK, 1)
        try:
            yield
        finally:
            lock_file.seek(0)
            msvcrt.locking(lock_file.fileno(), msvcrt.LK_UNLCK, 1)
    else:
        yield

LOG_SCHEMA = """
create table if not exists embedding_log(
  seq integer primary key autoincrement,
  mrow integer not null);
create trigger if not exists embedding_log_ai after insert on embeddings begin
  insert into embedding_log(mrow) values (new.rowid);
end;
create trigger if not exists embedding_log_au after update of vector on embeddings begin
  insert into embedding_log(mrow) values (new.rowid);
end;
"""
REBUILD_GARBAGE_RATIO = 0.3
SUBSET_RATIO = 0.3          # 候选少于三成时只算候选行，否则整体点积再筛

_cache: dict = {}           # (目录, 模型) -> 已加载的索引（按 inode + 行数判断是否过期）


def _close_cached(key: tuple[str, str] | None = None) -> None:
    """释放并显式关闭缓存中的 np.memmap，避免 Windows 下截断或 os.replace 被占用。"""
    keys = [key] if key is not None else list(_cache.keys())
    for k in keys:
        entry = _cache.pop(k, None)
        if not entry:
            continue
        vecs = entry.get("vecs")
        mm = getattr(vecs, "_mmap", None)
        if mm is not None:
            try:
                mm.close()
            except (OSError, ValueError):
                pass
        entry.clear()


def ensure_log(db) -> None:
    db.executescript(LOG_SCHEMA)
    db.commit()


class VectorIndex:
    def __init__(self, db, model: str, directory=None):
        self.db, self.model = db, model
        self.dir = directory or (paths.state_dir() / "vectors")
        self.vec_path = self.dir / f"{model}.vec"
        self.ids_path = self.dir / f"{model}.ids"
        self.meta_path = self.dir / f"{model}.json"
        self.lock_path = self.dir / f"{model}.lock"

    def _use_files(self, meta: dict | None) -> None:
        """数据文件平时用固定名字；Windows 上重建时旧文件被别的进程映射着，会换成带后缀的新名字（记在 .json 的 gen）。"""
        gen = (meta or {}).get("gen")
        stem = f"{self.model}.{gen}" if gen else self.model
        self.vec_path, self.ids_path = self.dir / f"{stem}.vec", self.dir / f"{stem}.ids"

    def _drop_old_files(self) -> None:
        """清掉不再用的数据文件；还被别的进程映射着的删不掉，留给下次重建。"""
        for suffix in (".vec", ".ids"):
            for old in self.dir.glob(f"{self.model}*{suffix}"):
                gen = old.name[len(self.model):-len(suffix)]
                if old in (self.vec_path, self.ids_path) or (gen and not re.fullmatch(r"\.g[0-9a-f]{8}", gen)):
                    continue
                try:
                    old.unlink()
                except OSError:
                    pass

    # ---------- 写 ----------

    def _meta(self) -> dict | None:
        try:
            meta = json.loads(self.meta_path.read_text(encoding="utf-8"))
        except (OSError, ValueError):
            return None
        self._use_files(meta)
        rows = meta.get("count", 0)
        dim = meta.get("dim") or 0
        try:
            if rows and (self.vec_path.stat().st_size < rows * dim * 4
                         or self.ids_path.stat().st_size < rows * 16):
                return None             # 文件比记录短：上次写一半被打断，重建
        except OSError:
            return None
        return meta

    def _write_meta(self, meta: dict) -> None:
        tmp = self.meta_path.with_suffix(".json.tmp")
        tmp.write_text(json.dumps(meta), encoding="utf-8")
        replace_file(tmp, self.meta_path)

    def _select(self, after_seq: int | None):
        """读变更：after_seq=None 时读全部（重建），否则读水位之后的。返回 (新水位, [(seq, erow, blob)])。"""
        cur = self.db.cursor()
        own = not self.db.in_transaction
        if own:
            cur.execute("begin")        # 读事务：水位和数据来自同一个快照
        try:
            top = cur.execute("select coalesce(max(seq), 0) from embedding_log").fetchone()[0]
            if after_seq is None:
                rows = cur.execute(
                    """select m.rowid, e.rowid, m.vector from embeddings m
                       join events e on e.source=m.source and e.id=m.id
                       where m.model=? order by m.rowid""", (self.model,)).fetchall()
            else:
                rows = cur.execute(
                    """select l.seq, e.rowid, m.vector from embedding_log l
                       join embeddings m on m.rowid=l.mrow
                       join events e on e.source=m.source and e.id=m.id
                       where l.seq > ? and l.seq <= ? and m.model=? order by l.seq""",
                    (after_seq, top, self.model)).fetchall()
        finally:
            if own:
                cur.execute("commit")
        return top, rows

    @staticmethod
    def _pack(rows, dim):
        keep = [r for r in rows if len(r[2]) == dim * 4]
        ids = np.array([(r[0], r[1]) for r in keep], dtype=np.int64).reshape(-1, 2)
        return b"".join(r[2] for r in keep), ids.tobytes(), len(keep)

    def clear_cache(self) -> None:
        """关闭并释放当前索引在进程内缓存的 memmap。"""
        _close_cached((str(self.dir), self.model))

    def rebuild(self) -> None:
        top, rows = self._select(None)
        dim = len(rows[0][2]) // 4 if rows else 0
        vec, ids, n = self._pack(rows, dim) if rows else (b"", b"", 0)
        # Windows 下已打开的 memmap 会阻止 os.replace 覆盖目标文件：先释放并 close 本进程缓存
        _close_cached((str(self.dir), self.model))
        meta = {"model": self.model, "dim": dim, "count": n, "watermark": top}
        self._use_files(None)
        tmps = []
        for path, data in ((self.vec_path, vec), (self.ids_path, ids)):
            tmp = path.with_suffix(path.suffix + ".tmp")
            tmp.write_bytes(data)
            tmps.append(tmp)
        try:
            for tmp, path in zip(tmps, (self.vec_path, self.ids_path)):
                replace_file(tmp, path)
        except PermissionError:
            if sys.platform != "win32":
                raise
            # 别的进程（MCP 服务）映射着旧文件时一直替换不了，重试也没用：换个名字，读的一方按 .json 找新文件
            for tmp in tmps:
                tmp.unlink(missing_ok=True)
            meta["gen"] = f"g{uuid.uuid4().hex[:8]}"
            self._use_files(meta)
            for path, data in ((self.vec_path, vec), (self.ids_path, ids)):
                tmp = path.with_suffix(path.suffix + ".tmp")
                tmp.write_bytes(data)
                replace_file(tmp, path)
        self._write_meta(meta)
        if sys.platform == "win32":
            self._drop_old_files()
        # 只读连接或库正被写锁占用时跳过清理日志，留给下次可写连接顺手清
        if not self.db.execute("pragma query_only").fetchone()[0]:
            try:
                self.db.execute("delete from embedding_log where seq <= ?", (top,))
                self.db.commit()
            except sqlite3.OperationalError:
                pass

    def refresh(self) -> None:
        """把 embeddings 表的新变更追加进索引；没有索引或失效行太多时整份重建。"""
        self.dir.mkdir(parents=True, exist_ok=True)
        with open(self.lock_path, "a+b") as lock:
            if sys.platform == "win32":
                lock.seek(0, os.SEEK_END)
                if lock.tell() == 0:
                    lock.write(b"\x00")
                    lock.flush()
            with _file_lock(lock):
                meta = self._meta()
                if meta is None or meta.get("model") != self.model:
                    self.rebuild()
                    return
                top, rows = self._select(meta["watermark"])
                if not rows:
                    if top != meta["watermark"]:
                        self._write_meta({**meta, "watermark": top})
                    return
                dim = meta["dim"] or len(rows[0][2]) // 4
                if any(len(r[2]) != dim * 4 for r in rows):
                    self.rebuild()          # 换了维度（换模型）：整份重建
                    return
                vec, ids, n = self._pack(rows, dim)
                with open(self.vec_path, "r+b") as f:
                    f.seek(meta["count"] * dim * 4)
                    f.write(vec)
                    f.truncate()
                with open(self.ids_path, "r+b") as f:
                    f.seek(meta["count"] * 16)
                    f.write(ids)
                    f.truncate()
                self._write_meta({**meta, "dim": dim, "count": meta["count"] + n, "watermark": top})
                try:
                    loaded = self.load()
                except (OSError, ValueError):
                    self.rebuild()
                    return
                if loaded is None and (meta["count"] + n) > 0:
                    self.rebuild()
                    return
                need_rebuild = bool(
                    loaded and loaded["count"] and 1 - loaded["live"] / loaded["count"] > REBUILD_GARBAGE_RATIO
                )
                # Windows 下释放本作用域对 memmap 的引用，避免 rebuild() os.replace 报 PermissionError
                del loaded
                if need_rebuild:
                    self.rebuild()

    # ---------- 读 ----------

    def load(self) -> dict | None:
        meta = self._meta()
        if not meta or not meta["count"]:
            return None
        key = (str(self.dir), self.model)
        ino = self.vec_path.stat().st_ino
        hit = _cache.get(key)
        if hit and hit["ino"] == ino and hit["count"] == meta["count"]:
            return hit
        n, dim = meta["count"], meta["dim"]
        try:
            vecs = np.memmap(self.vec_path, dtype=np.float32, mode="r", shape=(n, dim))
            ids = np.fromfile(self.ids_path, dtype=np.int64, count=n * 2).reshape(n, 2)
        except (OSError, ValueError):
            # Windows 下空文件或损坏长度会让 np.memmap 抛 OSError(EINVAL)；交给上层重建
            _close_cached(key)
            return None
        erow = ids[:, 1]
        # 同一条消息写过多次时只认最后一行
        _, last_rev = np.unique(erow[::-1], return_index=True)
        live = np.zeros(n, dtype=bool)
        live[n - 1 - last_rev] = True
        loaded = {"ino": ino, "count": n, "dim": dim, "vecs": vecs, "erow": erow,
                  "live": int(live.sum()), "live_mask": live}
        _cache[key] = loaded
        return loaded

    def top(self, q: np.ndarray, candidates, limit: int, floor: float) -> list[tuple[int, float]]:
        """返回 [(events.rowid, 相似度)]，按相似度降序，只含 candidates 里的、且 ≥ floor 的。"""
        loaded = self.load()
        if loaded is None or q.shape[0] != loaded["dim"]:
            return []
        mask = loaded["live_mask"] & np.isin(loaded["erow"], np.asarray(candidates, dtype=np.int64))
        pos = np.flatnonzero(mask)
        if not pos.size:
            return []
        if pos.size < SUBSET_RATIO * loaded["count"]:
            scores = np.asarray(loaded["vecs"][pos] @ q)
        else:
            scores = np.asarray(loaded["vecs"] @ q)[pos]
        ok = scores >= floor
        pos, scores = pos[ok], scores[ok]
        if pos.size > limit:
            part = np.argpartition(-scores, limit)[:limit]
            pos, scores = pos[part], scores[part]
        order = np.argsort(-scores)
        return [(int(loaded["erow"][pos[i]]), float(scores[i])) for i in order]
