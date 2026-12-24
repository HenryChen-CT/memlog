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


def _months_sorted(pic: Path) -> list[str]:
    try:
        return sorted(e.name for e in os.scandir(pic) if e.is_dir())
    except OSError:
        return []


def _scan_month_into(pic: Path, month: str, index: dict[str, Path]) -> None:
    """扫描单个月份目录并合并进 index。优先级：原图 > _0 > _720；同优先级不覆盖已有项。"""
    month_dir = pic / month
    for sub, suffix in (("Ori", ""), ("Thumb", "_0"), ("Thumb", "_720")):
        try:
            entries = list(os.scandir(month_dir / sub))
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


def _merge_months(pic: Path, months: list[str], index: dict[str, Path]) -> None:
    """按「原图 > _0 > _720，同优先级早月优先」合并一组月份目录。"""
    for sub, suffix in (("Ori", ""), ("Thumb", "_0"), ("Thumb", "_720")):
        for month in months:
            try:
                entries = list(os.scandir(pic / month / sub))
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


def _recent_months(pic: Path, count: int = 2) -> list[str]:
    months = _months_sorted(pic)
    return months[-count:] if count > 0 else []


def image_index(account: Path | None, months: list[str] | None = None) -> dict[str, Path]:
    """md5 → 图片路径。传 ``months`` 时只扫指定月份目录；不传时扫全部月份。
    原图优先，其次 _0、_720 缩略图；同优先级早的月份优先（与 find_image 一致）。"""
    index: dict[str, Path] = {}
    if account is None:
        return index
    pic = account / "nt_data" / "Pic"
    if months is None:
        target = _months_sorted(pic)
    else:
        seen: set[str] = set()
        target = []
        for m in months:
            if m and m not in seen and (pic / m).is_dir():
                seen.add(m)
                target.append(m)
        target.sort()
    _merge_months(pic, target, index)
    return index


def _prefer_path(existing: Path | None, candidate: Path) -> Path:
    """按原图 > _0 > _720 的优先级在两个候选路径里选更优者。"""
    if existing is None:
        return candidate

    def rank(p: Path) -> int:
        parent = p.parent.name
        if parent == "Ori":
            return 0
        stem = p.name.partition(".")[0]
        if stem.endswith("_0"):
            return 1
        return 2

    return candidate if rank(candidate) < rank(existing) else existing


def find_image(account: Path | None, att: dict, index: dict[str, Path] | None = None) -> Path | None:
    """QQ 把图片缓存在 ``nt_data/Pic/<年-月>/Ori/<md5>.<ext>``，缩略图在 ``Thumb/<md5>_0|_720.<ext>``。
    事件里的 local_path 只有少数图片有，所以按 md5 找；表情目录（Emoji/）不算。"""
    path = att.get("local_path")
    if path and Path(path).is_file() and "Emoji" not in Path(path).parts:
        return Path(path)
    md5 = (att.get("md5") or "").lower()
    if account is None or not re.fullmatch(r"[0-9a-f]{32}", md5):
        return None
    if index is not None and md5 in index:
        return index[md5]
    pic = account / "nt_data" / "Pic"
    # 有索引却没找到：可能是索引建好之后才下载的图（新消息的图 QQ 稍后才落盘），只补查最近两个月
    months = _recent_months(pic, 2) if index is not None and pic.is_dir() else ["*"]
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
    if local_path and "Emoji" not in Path(local_path).parts and Path(local_path).is_file():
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
    """``ocr(att)`` → 图片里的文字（已清理），识别不了返回 None。

    查图策略（避免每轮全量扫描 90+ 历史月份目录，冷缓存可达 300s+）：
    1. 若附件带 ``local_path`` 且文件存在，直接命中（不建索引）；
    2. 优先只扫最近 2 个月目录建轻索引（以及按需补扫消息时间戳对应月份）；
    3. 若在最近月份没找到，才懒加载扫一次剩余历史月份兜底（每轮最多一次），不漏旧图片。
    """

    def __init__(self, account: Path | None, helper: Path | None = None, timeout: float = PER_IMAGE_TIMEOUT):
        resolved_helper = HELPER if helper is None else helper
        self.account, self.helper, self.timeout = account, resolved_helper, timeout
        self._client = VisionOcrClient(helper=resolved_helper, timeout=timeout, log_prefix="qqdb")
        self.cache: dict[str, str | None] = {}
        self.outcomes: dict[str, str] = {}   # key -> "ocr" | "empty" | "missing" | "skipped" | "failed"
        self.stats = {"ocr": 0, "missing": 0, "skipped": 0, "failed": 0}
        self._index: dict[str, Path] | None = None
        self._indexed_months: set[str] = set()
        self._full_scanned: bool = False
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

    def _ensure_recent_index(self) -> None:
        if self._index is not None:
            return
        t = time.monotonic()
        index: dict[str, Path] = {}
        if self.account is not None:
            pic = self.account / "nt_data" / "Pic"
            recent = _recent_months(pic, 2)
            if recent:
                index = image_index(self.account, months=recent)
                self._indexed_months.update(recent)
        self._index = index
        self.seconds["index"] += time.monotonic() - t

    def _ensure_full_index(self) -> None:
        if self._full_scanned:
            return
        self._full_scanned = True
        if self.account is None:
            return
        t = time.monotonic()
        pic = self.account / "nt_data" / "Pic"
        remaining = [m for m in _months_sorted(pic) if m not in self._indexed_months]
        if remaining:
            older_index = image_index(self.account, months=remaining)
            assert self._index is not None
            for md5, path in older_index.items():
                self._index[md5] = _prefer_path(self._index.get(md5), path)
            self._indexed_months.update(remaining)
        self.seconds["index"] += time.monotonic() - t

    def _resolve_path(self, att: dict) -> Path | None:
        local = att.get("local_path")
        if local and "Emoji" not in Path(local).parts and Path(local).is_file():
            return Path(local)
        md5 = (att.get("md5") or "").lower()
        if self.account is None or not re.fullmatch(r"[0-9a-f]{32}", md5):
            return None
        self._ensure_recent_index()
        assert self._index is not None
        t = time.monotonic()
        path = find_image(self.account, att, self._index)
        self.seconds["find"] += time.monotonic() - t
        if path is not None:
            return path
        if not self._full_scanned:
            self._ensure_full_index()
            t = time.monotonic()
            path = self._index.get(md5)
            self.seconds["find"] += time.monotonic() - t
        return path

    def _recognize(self, att: dict) -> tuple[str | None, str]:
        if self.disabled:
            return None, "failed"
        if min(att.get("width") or MIN_SIDE, att.get("height") or MIN_SIDE) < MIN_SIDE:
            self.stats["skipped"] += 1
            return None, "skipped"
        path = self._resolve_path(att)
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
