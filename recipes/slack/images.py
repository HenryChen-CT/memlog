"""Slack 图片本地落盘、OCR 识别与容量清理。

- 落盘路径：``state/slack/images/<YYYY-MM>/<file_id>.<ext>``；
  轻量索引：``state/slack/images/index.json``（原子写，记录 ``file_id -> {path, ocr, status, fails, ts, size}``）。
- 幂等：按 ``file_id`` 命中本地已有缓存且文件仍在磁盘上时，0 网络请求、0 重复 OCR。
- ``quick`` 快速轮只读本地缓存，不发起网络下载和 OCR，同时带出已有缓存的 OCR 文本和原图路径，
  避免快速轮把完整轮已存好的 ``[图片 OCR]`` 覆盖回 ``[图片]``。
- 过滤与降级：跳过 ``image/gif`` 和宽高 ``< 64px`` 的小图；原图 ``> 10MB`` 自动降级 ``thumb_1024`` / ``thumb_960``；
  单图硬上限 ``15MB``、下载超时 ``15s``、OCR 超时 ``20s``；单轮最多处理 ``30`` 张新图；单图失败最多重试 ``3`` 次。
"""
from __future__ import annotations

import json
import os
import re
import sys
import tempfile
import time
from datetime import datetime, timezone
from pathlib import Path

_REPO = os.environ.get("MEMLOG_REPO") or str(Path(__file__).resolve().parents[2])
if _REPO not in sys.path:
    sys.path.insert(0, _REPO)

from memlog.fsutil import replace_file  # noqa: E402
from memlog.ocr import (  # noqa: E402
    MAX_CHARS,
    MIN_SIDE,
    PER_IMAGE_TIMEOUT,
    VisionOcrClient,
)

ORIGINAL_SOFT_LIMIT = 10 << 20         # 原图 > 10MB 时改下缩略图
DOWNLOAD_HARD_LIMIT = 15 << 20         # 单图流式读取硬上限 15MB
DOWNLOAD_TIMEOUT = 15.0                # 单图下载超时
MAX_NEW_PER_RUN = 30                   # 单轮最多新下载 + OCR 张数
MAX_FAILS = 3                          # 单图连续失败上限，避免死图每轮反复拉
DEFAULT_RETENTION_DAYS = 90
DEFAULT_MAX_BYTES = 500 << 20          # 500MB

SAFE_ID_RE = re.compile(r"[^A-Za-z0-9._-]+")
MIME_EXT = {
    "image/png": ".png",
    "image/jpeg": ".jpg",
    "image/jpg": ".jpg",
    "image/webp": ".webp",
    "image/bmp": ".bmp",
    "image/tiff": ".tiff",
    "image/heic": ".heic",
    "image/heif": ".heif",
}


def images_root(state_dir: Path | str | None = None) -> Path:
    if state_dir is not None:
        base = Path(state_dir)
    elif os.environ.get("MEMLOG_STATE_DIR"):
        base = Path(os.environ["MEMLOG_STATE_DIR"])
    else:
        from memlog import paths
        base = paths.state_dir()
    return base / "slack" / "images"


def _index_path(root: Path) -> Path:
    return root / "index.json"


def load_index(root: Path) -> dict[str, dict]:
    p = _index_path(root)
    try:
        data = json.loads(p.read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return {}
    return data if isinstance(data, dict) else {}


def save_index(root: Path, index: dict[str, dict]) -> None:
    root.mkdir(parents=True, exist_ok=True)
    p = _index_path(root)
    raw = json.dumps(index, ensure_ascii=False, separators=(",", ":")).encode("utf-8")
    fd, tmp = tempfile.mkstemp(prefix=".index.", suffix=".tmp", dir=str(root))
    try:
        os.write(fd, raw)
        os.close(fd)
        replace_file(tmp, p)
    except Exception:
        try:
            os.close(fd)
        except OSError:
            pass
        try:
            os.unlink(tmp)
        except OSError:
            pass
        raise


def is_image_file(f: dict) -> bool:
    if not isinstance(f, dict) or f.get("mode") == "tombstone":
        return False
    return str(f.get("mimetype") or "").lower().startswith("image/")


def _is_skipped_image(f: dict) -> bool:
    mime = str(f.get("mimetype") or "").lower()
    name = str(f.get("name") or "").lower()
    if mime == "image/gif" or name.endswith(".gif"):
        return True
    w = f.get("original_w") or f.get("width")
    h = f.get("original_h") or f.get("height")
    try:
        w_int = int(w) if w else MIN_SIDE
        h_int = int(h) if h else MIN_SIDE
    except (TypeError, ValueError):
        w_int = h_int = MIN_SIDE
    return min(w_int, h_int) < MIN_SIDE


def pick_download_url(f: dict, soft_limit: int = ORIGINAL_SOFT_LIMIT) -> str | None:
    """选择要下载的 URL：默认原图；若原图大小超过 soft_limit 则降级为 thumb_1024 / thumb_960。"""
    try:
        size = int(f.get("size") or 0)
    except (TypeError, ValueError):
        size = 0
    orig = f.get("url_private_download") or f.get("url_private")
    thumbs = [f.get(k) for k in ("thumb_1024", "thumb_960", "thumb_720") if f.get(k)]
    if size > soft_limit and thumbs:
        return thumbs[0]
    return orig or (thumbs[0] if thumbs else None)


def _ext_for(content_type: str, filename: str | None) -> str:
    ext = MIME_EXT.get((content_type or "").lower())
    if ext:
        return ext
    if filename:
        suf = Path(filename).suffix.lower()
        if suf in (".png", ".jpg", ".jpeg", ".webp", ".bmp", ".tiff", ".heic", ".heif"):
            return ".jpg" if suf == ".jpeg" else suf
    return ".png"


def _month_for(ts: float | str | None) -> str:
    try:
        if isinstance(ts, str):
            try:
                t = float(ts)
            except ValueError:
                t = datetime.fromisoformat(ts).timestamp()
        elif isinstance(ts, (int, float)):
            t = float(ts)
        else:
            t = time.time()
        return datetime.fromtimestamp(t, tz=timezone.utc).astimezone().strftime("%Y-%m")
    except (ValueError, OSError, OverflowError):
        return datetime.now(timezone.utc).astimezone().strftime("%Y-%m")


def _safe_file_id(file_id: str) -> str:
    cleaned = SAFE_ID_RE.sub("_", str(file_id or "").strip())
    return cleaned[:128] or "unknown"


def _write_atomic(dest: Path, data: bytes) -> None:
    dest.parent.mkdir(parents=True, exist_ok=True)
    fd, tmp = tempfile.mkstemp(prefix=".img.", suffix=".tmp", dir=str(dest.parent))
    try:
        os.write(fd, data)
        os.close(fd)
        replace_file(tmp, dest)
    except Exception:
        try:
            os.close(fd)
        except OSError:
            pass
        try:
            os.unlink(tmp)
        except OSError:
            pass
        raise


def _base_attachment(f: dict, local_path: str | None = None, size: int | None = None) -> dict:
    att: dict = {"type": "image"}
    if f.get("id"):
        att["file_id"] = str(f["id"])
    name = f.get("name") or f.get("title")
    if name:
        att["filename"] = str(name)
    if f.get("mimetype"):
        att["mimetype"] = str(f["mimetype"])
    w = f.get("original_w") or f.get("width")
    h = f.get("original_h") or f.get("height")
    if w:
        att["width"] = int(w)
    if h:
        att["height"] = int(h)
    fsize = size if size is not None else f.get("size")
    if fsize:
        att["filesize"] = int(fsize)
    if local_path:
        att["local_path"] = local_path
    return att


class SlackImageProcessor:
    """单轮采集 / 回填共用的 Slack 图片处理器（按 file_id 去重、落盘、OCR）。"""

    def __init__(self, state_dir: Path | str | None = None, *, quick: bool = False,
                 max_new: int = MAX_NEW_PER_RUN, deadline: float | None = None,
                 ocr_client: VisionOcrClient | None = None,
                 helper: Path | None = None, ocr_timeout: float = PER_IMAGE_TIMEOUT,
                 download_timeout: float = DOWNLOAD_TIMEOUT,
                 soft_limit: int = ORIGINAL_SOFT_LIMIT, hard_limit: int = DOWNLOAD_HARD_LIMIT,
                 clock=time.monotonic):
        self.root = images_root(state_dir)
        self.quick = quick
        self.max_new = max_new
        self.deadline = deadline
        self.download_timeout = download_timeout
        self.soft_limit = soft_limit
        self.hard_limit = hard_limit
        self.clock = clock
        self._ocr = ocr_client if ocr_client is not None else (
            None if quick else VisionOcrClient(helper=helper, timeout=ocr_timeout, log_prefix="slack")
        )
        self._owns_ocr = ocr_client is None
        self.index: dict[str, dict] = load_index(self.root)
        self._dirty = False
        self.new_processed = 0
        self.stats = {"hit": 0, "downloaded": 0, "ocr": 0, "skipped": 0, "failed": 0, "budget": 0}

    def process_file(self, f: dict, *, downloader=None, msg_ts=None) -> tuple[dict, str | None]:
        """处理单个 Slack image file 对象，返回 ``(attachment_dict, ocr_text_or_None)``。"""
        fid = str(f.get("id") or "").strip()
        if _is_skipped_image(f):
            self.stats["skipped"] += 1
            return _base_attachment(f), None

        # 1. 命中本地缓存：0 网络请求、0 重复 OCR
        entry = self.index.get(fid) if fid else None
        if isinstance(entry, dict) and entry.get("status") == "ok":
            cached_path = entry.get("path")
            if cached_path and Path(cached_path).is_file():
                self.stats["hit"] += 1
                return _base_attachment(f, local_path=cached_path, size=entry.get("size")), entry.get("ocr") or None

        # 2. quick 快速轮只读缓存，不下载不 OCR
        if self.quick or downloader is None or not fid:
            return _base_attachment(f), None

        # 3. 超过失败重试上限：不再反复下载
        fails = int(entry.get("fails") or 0) if isinstance(entry, dict) else 0
        if fails >= MAX_FAILS:
            self.stats["skipped"] += 1
            return _base_attachment(f), None

        # 4. 本轮预算或超时余量检查
        if self.new_processed >= self.max_new or (self.deadline is not None and self.clock() >= self.deadline):
            self.stats["budget"] += 1
            return _base_attachment(f), None

        url = pick_download_url(f, soft_limit=self.soft_limit)
        if not url:
            self.stats["skipped"] += 1
            return _base_attachment(f), None

        self.new_processed += 1
        try:
            data, content_type = downloader(url, max_bytes=self.hard_limit, timeout=self.download_timeout)
        except Exception as e:
            self.stats["failed"] += 1
            self.index[fid] = {
                "path": None,
                "ocr": None,
                "status": "failed",
                "fails": fails + 1,
                "ts": time.time(),
                "size": 0,
                "error": f"{type(e).__name__}: {e}"[:200],
            }
            self._dirty = True
            return _base_attachment(f), None

        if content_type == "image/gif":
            self.stats["skipped"] += 1
            return _base_attachment(f), None

        ext = _ext_for(content_type, f.get("name"))
        dest = self.root / _month_for(msg_ts or f.get("timestamp")) / f"{_safe_file_id(fid)}{ext}"
        try:
            _write_atomic(dest, data)
        except OSError as e:
            self.stats["failed"] += 1
            print(f"[slack] 图片写盘失败 {fid}: {e}", file=sys.stderr, flush=True)
            return _base_attachment(f), None

        self.stats["downloaded"] += 1
        ocr_text = self._ocr.ocr_bytes(data, max_chars=MAX_CHARS) if self._ocr is not None else None
        if ocr_text:
            self.stats["ocr"] += 1

        self.index[fid] = {
            "path": str(dest),
            "ocr": ocr_text,
            "status": "ok",
            "fails": 0,
            "ts": time.time(),
            "size": len(data),
        }
        self._dirty = True
        return _base_attachment(f, local_path=str(dest), size=len(data)), ocr_text

    def process_message(self, m: dict, *, downloader=None) -> tuple[list[dict], list[str]]:
        """处理一条消息的所有 files，返回 ``(image_attachments, file_marks_list)``。

        - 每张图片生成独立一项 mark（``[图片 OCR] ...`` 或 ``[图片]``），不再合并 ``[图片 ×N]``，
          确保与 ``attachments`` 和 ``〔原图 路径〕`` 一一对应。
        - 非图片文件保持 ``[文件 名字]``。
        """
        files = [f for f in m.get("files") or [] if isinstance(f, dict) and f.get("mode") != "tombstone"]
        attachments: list[dict] = []
        marks: list[str] = []
        for f in files:
            if is_image_file(f):
                att, ocr_text = self.process_file(f, downloader=downloader, msg_ts=m.get("ts"))
                attachments.append(att)
                marks.append(f"[图片 OCR] {ocr_text}" if ocr_text else "[图片]")
            else:
                marks.append(f"[文件 {f.get('name') or f.get('title') or '?'}]")
        return attachments, marks

    def save(self) -> None:
        if self._dirty:
            save_index(self.root, self.index)
            self._dirty = False

    def close(self) -> None:
        try:
            self.save()
        finally:
            if self._owns_ocr and self._ocr is not None:
                self._ocr.close()


def cleanup_images(state_dir: Path | str | None = None, *, max_days: int = DEFAULT_RETENTION_DAYS,
                   max_bytes: int = DEFAULT_MAX_BYTES, now: float | None = None) -> dict[str, int]:
    """清理超期（> max_days）或超容量（> max_bytes，按最旧优先）的 Slack 本地图片文件，并同步更新 index.json。

    只删本地图片文件，不修改数据库里已存的 ``[图片 OCR]`` 正文。
    """
    root = images_root(state_dir)
    if not root.is_dir():
        return {"deleted_files": 0, "freed_bytes": 0}
    now_ts = time.time() if now is None else float(now)
    cutoff = now_ts - max_days * 86400 if max_days and max_days > 0 else None

    files: list[tuple[float, int, Path]] = []
    for p in root.rglob("*"):
        if not p.is_file() or p.name == "index.json" or p.name.startswith("."):
            continue
        try:
            st = p.stat()
        except OSError:
            continue
        files.append((st.st_mtime, st.st_size, p))

    # 按最旧优先排序
    files.sort(key=lambda item: (item[0], str(item[2])))

    deleted_paths: set[str] = set()
    deleted_files = 0
    freed_bytes = 0
    kept: list[tuple[float, int, Path]] = []

    # 1. 先按保留天数删超期文件
    for mtime, size, p in files:
        if cutoff is not None and mtime < cutoff:
            try:
                p.unlink()
                deleted_paths.add(str(p))
                deleted_files += 1
                freed_bytes += size
            except OSError:
                kept.append((mtime, size, p))
        else:
            kept.append((mtime, size, p))

    # 2. 再按总容量上限删最旧文件
    total_bytes = sum(size for _, size, _ in kept)
    if max_bytes is not None and max_bytes >= 0 and total_bytes > max_bytes:
        for mtime, size, p in kept:
            if total_bytes <= max_bytes:
                break
            try:
                p.unlink()
                deleted_paths.add(str(p))
                deleted_files += 1
                freed_bytes += size
                total_bytes -= size
            except OSError:
                continue

    # 清理空月份目录
    for d in sorted((p for p in root.iterdir() if p.is_dir()), reverse=True):
        try:
            if not any(d.iterdir()):
                d.rmdir()
        except OSError:
            pass

    # 同步 index.json（移除已删除文件的索引条目；保留失败/已删除记录的清理）
    index = load_index(root)
    if index:
        changed = False
        for fid in list(index.keys()):
            entry = index[fid]
            if not isinstance(entry, dict):
                del index[fid]
                changed = True
                continue
            epath = entry.get("path")
            if epath and (epath in deleted_paths or not Path(epath).is_file()):
                del index[fid]
                changed = True
            elif not epath and cutoff is not None and float(entry.get("ts") or 0) < cutoff:
                del index[fid]
                changed = True
        if changed:
            save_index(root, index)

    return {"deleted_files": deleted_files, "freed_bytes": freed_bytes}


def safe_unlink_slack_images(paths_to_remove: list[str], state_dir: Path | str | None = None) -> int:
    """安全删除位于 ``state/slack/images/`` 内的图片文件，绝不碰目录外文件（如 QQ 原图）。"""
    root = images_root(state_dir).resolve()
    removed_resolved: set[str] = set()
    removed_count = 0
    for raw in paths_to_remove:
        if not raw or not isinstance(raw, str):
            continue
        try:
            target = Path(raw).resolve()
            target.relative_to(root)
        except (OSError, ValueError):
            continue
        if target.name == "index.json":
            continue
        try:
            if target.is_file():
                target.unlink()
                removed_resolved.add(str(target))
                removed_count += 1
        except OSError:
            continue
    if removed_resolved and _index_path(root).is_file():
        index = load_index(root)
        changed = False
        for fid in list(index.keys()):
            entry = index[fid]
            epath = entry.get("path") if isinstance(entry, dict) else None
            if not epath:
                continue
            try:
                resolved = str(Path(epath).resolve())
            except OSError:
                resolved = epath
            if resolved in removed_resolved:
                del index[fid]
                changed = True
        if changed:
            save_index(root, index)
    return removed_count
