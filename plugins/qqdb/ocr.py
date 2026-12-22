"""聊天图片的文字识别：按 md5 找到 QQ 本地缓存的图片，交给 bin/memlog-image-ocr（Apple Vision）。

- 本机识别，不调 LLM、不联网；识别结果只进事件正文，不另存缓存文件。
- 一次运行只起一个识别进程（模型只加载一次），同一 md5 在本进程里只识别一次。
- 识别器不存在、超时或出错时整体关闭，事件照常输出 ``[图片]`` 占位，不影响采集。
"""
from __future__ import annotations

import os
import re
import sys
import time
from pathlib import Path

_REPO = os.environ.get("MEMLOG_REPO") or str(Path(__file__).resolve().parents[2])
if _REPO not in sys.path:
    sys.path.insert(0, _REPO)

from memlog.ocr import (  # noqa: E402
    CJK,
    MAX_BYTES,
    MAX_CHARS,
    MIN_SIDE,
    PER_IMAGE_TIMEOUT,
    VisionOcrClient,
    clean_lines,
)

HELPER = Path(_REPO) / "bin" / "memlog-image-ocr"


def image_index(account: Path | None) -> dict[str, Path]:
    """md5 → 图片路径，一次扫完所有月份目录。逐张 glob 要把 89 个月份目录（约 4.7 万个文件）各扫一遍，
    目录缓存冷的时候一张 5 秒，一轮 30 多条消息要 25 秒以上（2026-10-28 实测）。原图优先，其次 _0、_720 缩略图。"""
    index: dict[str, Path] = {}
    if account is None:
        return index
    pic = account / "nt_data" / "Pic"
    try:
        months = sorted(e.path for e in os.scandir(pic) if e.is_dir())
    except OSError:
        return index
    for rank, (sub, suffix) in enumerate((("Ori", ""), ("Thumb", "_0"), ("Thumb", "_720"))):
        for month in months:
            try:
                entries = list(os.scandir(os.path.join(month, sub)))
            except OSError:
                continue
            for e in sorted(entries, key=lambda e: e.name):
                stem, _, _ext = e.name.partition(".")
                if suffix:
                    if not stem.endswith(suffix):
                        continue
                    stem = stem[:-len(suffix)]
                stem = stem.lower()
                if len(stem) == 32 and stem not in index and e.is_file():
                    index[stem] = Path(e.path)
    return index


def find_image(account: Path | None, att: dict, index: dict[str, Path] | None = None) -> Path | None:
    """QQ 把图片缓存在 ``nt_data/Pic/<年-月>/Ori/<md5>.<ext>``，缩略图在 ``Thumb/<md5>_0|_720.<ext>``。
    事件里的 local_path 只有少数图片有，所以按 md5 找；表情目录（Emoji/）不算。"""
    path = att.get("local_path")
    if path and Path(path).is_file() and "/Emoji/" not in path:
        return Path(path)
    md5 = (att.get("md5") or "").lower()
    if account is None or not re.fullmatch(r"[0-9a-f]{32}", md5):
        return None
    if index is not None and md5 in index:
        return index[md5]
    pic = account / "nt_data" / "Pic"
    # 有索引却没找到：可能是索引建好之后才下载的图（新消息的图 QQ 稍后才落盘），只补查最近两个月
    months = sorted(p.name for p in pic.iterdir() if p.is_dir())[-2:] if index is not None and pic.is_dir() else ["*"]
    for pattern in ("Ori/{}.*", "Thumb/{}_0.*", "Thumb/{}_720.*"):
        for month in months:
            for hit in sorted(pic.glob(f"{month}/" + pattern.format(md5))):
                if hit.is_file():
                    if index is not None:
                        index[md5] = hit
                    return hit
    return None


def has_image_on_disk(account: Path | None, md5: str, local_path: str | None = None) -> bool:
    """轻量检查图片缓存是否已落盘：只看 local_path 或最近两个月目录，不扫全量月份索引。"""
    if local_path and "/Emoji/" not in local_path and Path(local_path).is_file():
        return True
    md5 = (md5 or "").lower()
    if account is None or not re.fullmatch(r"[0-9a-f]{32}", md5):
        return False
    pic = account / "nt_data" / "Pic"
    if not pic.is_dir():
        return False
    try:
        months = sorted(e.name for e in os.scandir(pic) if e.is_dir())[-2:]
    except OSError:
        return False
    for pattern in ("Ori/{}.*", "Thumb/{}_0.*", "Thumb/{}_720.*"):
        for month in months:
            for hit in pic.glob(f"{month}/" + pattern.format(md5)):
                if hit.is_file():
                    return True
    return False


class ImageOcr:
    """``ocr(att)`` → 图片里的文字（已清理），识别不了返回 None。"""

    def __init__(self, account: Path | None, helper: Path | None = None, timeout: float = PER_IMAGE_TIMEOUT):
        resolved_helper = HELPER if helper is None else helper
        self.account, self.helper, self.timeout = account, resolved_helper, timeout
        self._client = VisionOcrClient(helper=resolved_helper, timeout=timeout, log_prefix="qqdb")
        self.cache: dict[str, str | None] = {}
        self.outcomes: dict[str, str] = {}   # key -> "ocr" | "empty" | "missing" | "skipped" | "failed"
        self.stats = {"ocr": 0, "missing": 0, "skipped": 0, "failed": 0}
        self._index: dict[str, Path] | None = None
        self.seconds = {"index": 0.0, "find": 0.0, "ocr": 0.0}     # 各步用时，写进 qqdb.log

    @property
    def proc(self):
        return self._client.proc

    @property
    def disabled(self) -> bool:
        return self._client.disabled

    @disabled.setter
    def disabled(self, value: bool) -> None:
        self._client.disabled = bool(value)

    def __call__(self, att: dict) -> str | None:
        key = att.get("md5") or att.get("local_path") or ""
        if key and key in self.cache:
            return self.cache[key]
        text, status = self._recognize(att)
        if key:
            self.cache[key] = text
            self.outcomes[key] = status
        return text

    def _recognize(self, att: dict) -> tuple[str | None, str]:
        if self.disabled:
            return None, "failed"
        if min(att.get("width") or MIN_SIDE, att.get("height") or MIN_SIDE) < MIN_SIDE:
            self.stats["skipped"] += 1
            return None, "skipped"
        t = time.monotonic()
        if self._index is None:
            self._index = image_index(self.account)
            self.seconds["index"] += time.monotonic() - t
            t = time.monotonic()
        path = find_image(self.account, att, self._index)
        self.seconds["find"] += time.monotonic() - t
        if path is None:
            self.stats["missing"] += 1
            return None, "missing"
        if path.suffix.lower() == ".gif":          # 动图基本是表情
            self.stats["skipped"] += 1
            return None, "skipped"
        try:
            data = path.read_bytes()
        except OSError:
            self.stats["missing"] += 1
            return None, "missing"
        if len(data) > MAX_BYTES:
            self.stats["skipped"] += 1
            return None, "skipped"
        t = time.monotonic()
        result = self._ask(data)
        self.seconds["ocr"] += time.monotonic() - t
        if result is None or "lines" not in result:
            self.stats["failed"] += 1
            return None, "failed"
        self.stats["ocr"] += 1
        cleaned = clean_lines(result["lines"]) or None
        return cleaned, ("ocr" if cleaned else "empty")

    def _ask(self, data: bytes) -> dict | None:
        return self._client.recognize_bytes(data)

    def close(self) -> None:
        self._client.close()
