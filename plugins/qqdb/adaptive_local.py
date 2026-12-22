"""QQ 本地采集的轻量变化判断、去噪与延后 OCR 队列（不触碰真实库、密钥或系统权限）。

职责边界：
1. 轻量变化判断：仅通过 ``stat`` 对比 ``nt_msg.db`` / ``-wal`` 签名与白名单、以及待补写 OCR 图片
   是否已落盘来决定本轮能否直接空轮跳过（零解密、零镜像同步）。
2. WAL 抖动去噪：仅在 ``nt_msg.db`` / ``-wal`` 发生真实变化（过滤 ``-shm``、空抖动、以及短窗口内
   重复签名）且当前未暂停、未处于退避期时才产出局部刷新提示；不包含任何消息正文或会话隐私。
3. 延后 OCR 队列（``state/qqdb/pending_ocr.json``）：
   - 快速轮 / 局部轮先把文字与 ``[图片]`` 占位快速入库，并将含图片的消息元数据记入待补写队列；
   - 后续完整轮（或延后 OCR 补写阶段）对图片已落盘的条目重渲染并按同一事件 ``id`` 幂等回写，
     图片晚到时保留重试直到超时或达到上限；
   - 队列只存内部 ``conv_key``、``kind``、``msg_id``、``ts`` 与图片 ``md5``，不落明文正文。
"""
from __future__ import annotations

import hashlib
import json
import os
import time
from datetime import datetime, timezone
from pathlib import Path
from typing import Any


def conv_hash(conv_id: str) -> str:
    """将白名单会话名哈希为 16 位十六进制指纹，避免在队列/监听状态文件里落明文人名或群名。"""
    return hashlib.sha256(str(conv_id).encode("utf-8")).hexdigest()[:16]


def list_hash(values: list[str] | set[str] | tuple[str, ...]) -> str:
    joined = "\0".join(sorted({str(v) for v in values if isinstance(v, str)}))
    return hashlib.sha256(joined.encode("utf-8")).hexdigest()[:16]

PENDING_OCR_FILE = "pending_ocr.json"
WATCH_STATE_FILE = "watch_state.json"

PENDING_OCR_TTL = 7 * 86400        # 图片晚到最长追踪 7 天，超时由完整轮或放弃兜底
PENDING_OCR_MAX_ITEMS = 500        # 防止极端情况无限增长
PENDING_OCR_MAX_ATTEMPTS = 24      # 单条最多重试次数
PENDING_OCR_RETRY_BASE = 15.0      # 图片尚未落盘时的指数退避起点（秒）
PENDING_OCR_RETRY_MAX = 600.0      # 单条重试退避上限（秒）

DEFAULT_NOISE_COOLDOWN = 2.0       # 同源短窗内 WAL 抖动去噪最小间隔（秒）
DEFAULT_BACKOFF_BASE = 10.0        # 连续失败退避基数（秒）
DEFAULT_BACKOFF_MAX = 300.0        # 连续失败退避上限（秒）


def _atomic_write_json(path: Path, data: Any) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    tmp = path.with_suffix(path.suffix + ".tmp")
    tmp.write_text(json.dumps(data, ensure_ascii=False, separators=(",", ":")), encoding="utf-8")
    os.replace(tmp, path)


def _read_json(path: Path, default: Any) -> Any:
    try:
        return json.loads(path.read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return default


# ── 1. 暂停检查与轻量签名 ──────────────────────────────────────────────────

def is_paused(state_dir: Path, now_ts: float | None = None) -> bool:
    """检查 ``state/pause.json`` 是否处于有效暂停期（只读，不删核心文件）。"""
    data = _read_json(state_dir / "pause.json", None)
    if not isinstance(data, dict):
        return False
    until = data.get("until")
    if not until:
        return True
    try:
        until_dt = datetime.fromisoformat(str(until))
        if until_dt.tzinfo is None:
            until_dt = until_dt.replace(tzinfo=timezone.utc)
        cur = datetime.fromtimestamp(time.time() if now_ts is None else now_ts, tz=timezone.utc)
        return until_dt > cur
    except (ValueError, TypeError):
        return False


def source_signature(account: Path) -> list[int]:
    """轻量变化签名：仅 ``stat`` ``nt_msg.db`` 与 ``nt_msg.db-wal``，忽略 ``-shm`` 等高频噪声文件。"""
    sig: list[int] = []
    for name in ("nt_msg.db", "nt_msg.db-wal"):
        try:
            st = (account / "nt_db" / name).stat()
            sig.extend((st.st_size, st.st_mtime_ns))
        except OSError:
            sig.extend((0, 0))
    return sig


def is_meaningful_path(path: Path | str) -> bool:
    """判断变化文件路径是否为有意义的 QQ 消息库信号（过滤 -shm、journal、临时文件等噪声）。"""
    name = Path(path).name
    return name in ("nt_msg.db", "nt_msg.db-wal")


# ── 2. 去噪 + 退避变化评估器 ──────────────────────────────────────────────

class ChangeFilter:
    """QQ 本地库变化的轻量去噪与退避状态（持久化在 ``state/qqdb/watch_state.json``）。

    过滤规则：
    - 暂停态（``state/pause.json``）直接抑制，不发提示也不推进基线外的错误计数；
    - 签名与上次相同（空变化 / ``-shm`` 抖动 / 重复 stat）直接抑制；
    - ``nt_msg.db`` 仅 mtime 抖动但大小与 wal 均未变化且距上次触发不足 ``noise_cooldown`` 秒时抑制；
    - 连续失败后按指数退避抑制高频重试，成功或完整轮恢复后清零。
    """

    def __init__(
        self,
        work: Path,
        *,
        noise_cooldown: float = DEFAULT_NOISE_COOLDOWN,
        backoff_base: float = DEFAULT_BACKOFF_BASE,
        backoff_max: float = DEFAULT_BACKOFF_MAX,
    ) -> None:
        self.path = work / WATCH_STATE_FILE
        self.noise_cooldown = max(0.0, float(noise_cooldown))
        self.backoff_base = max(1.0, float(backoff_base))
        self.backoff_max = max(self.backoff_base, float(backoff_max))

    def load(self) -> dict[str, Any]:
        raw = _read_json(self.path, {})
        return raw if isinstance(raw, dict) else {}

    def save(self, state: dict[str, Any]) -> None:
        _atomic_write_json(self.path, state)

    def backoff_until(self, state: dict[str, Any]) -> float:
        try:
            return float(state.get("backoff_until") or 0.0)
        except (TypeError, ValueError):
            return 0.0

    def record_failure(self, now_ts: float) -> float:
        state = self.load()
        failures = int(state.get("failures") or 0) + 1
        delay = min(self.backoff_base * (2 ** (failures - 1)), self.backoff_max)
        until = now_ts + delay
        state["failures"] = failures
        state["backoff_until"] = until
        self.save(state)
        return delay

    def record_success(self, sig: list[int], now_ts: float) -> None:
        state = self.load()
        state["last_sig"] = list(sig)
        state["last_emit_at"] = float(now_ts)
        state["failures"] = 0
        state["backoff_until"] = 0.0
        self.save(state)

    def evaluate(
        self,
        account: Path,
        state_dir: Path,
        *,
        now_ts: float | None = None,
        changed_paths: list[str] | None = None,
        cursor_sig: list[int] | None = None,
    ) -> tuple[bool, str, list[int]]:
        """评估当前是否值得发起一次局部刷新。

        返回 ``(should_trigger, reason, sig)``：
        - ``(True, "wal_change" | "db_change", sig)``：真实变化，允许触发；
        - ``(False, "paused" | "backoff" | "noise_path" | "unchanged" | "cooldown", sig)``：已抑制。
        """
        ts = time.time() if now_ts is None else float(now_ts)
        sig = source_signature(account)
        if is_paused(state_dir, now_ts=ts):
            return False, "paused", sig
        if changed_paths is not None and not any(is_meaningful_path(p) for p in changed_paths):
            return False, "noise_path", sig

        state = self.load()
        if ts < self.backoff_until(state):
            return False, "backoff", sig

        prev_sig = state.get("last_sig") or cursor_sig
        if prev_sig == sig:
            return False, "unchanged", sig

        # 主库与 wal 都不存在（如 QQ 尚未启动或目录暂不可见）
        if sig == [0, 0, 0, 0]:
            return False, "unchanged", sig

        last_emit = float(state.get("last_emit_at") or 0.0)
        wal_changed = prev_sig is None or prev_sig[2:4] != sig[2:4]
        db_size_changed = prev_sig is None or prev_sig[0] != sig[0]
        if not wal_changed and not db_size_changed and (ts - last_emit) < self.noise_cooldown:
            # 仅主库 mtime 轻触但大小与 WAL 均无变化（常见于 checkpoint/文件元数据抖动）
            return False, "cooldown", sig

        reason = "wal_change" if wal_changed else "db_change"
        state["last_sig"] = list(sig)
        state["last_emit_at"] = ts
        self.save(state)
        return True, reason, sig


# ── 3. 延后 OCR 幂等队列 ───────────────────────────────────────────────────

def _item_key(kind: str, msg_id: int | str) -> str:
    return f"{'g' if kind == 'group' else 'c'}-{msg_id}"


def _retry_delay(attempts: int) -> float:
    return min(PENDING_OCR_RETRY_BASE * (2 ** max(0, attempts - 1)), PENDING_OCR_RETRY_MAX)


class PendingOcrQueue:
    """持久化在 ``state/qqdb/pending_ocr.json`` 的待补写 OCR 队列（无明文正文）。

    每条记录结构：
    ``{id, conv_id, conv_key, kind, msg_id, ts, md5s, added_at, attempts, next_try_at}``
    """

    def __init__(self, work: Path) -> None:
        self.path = work / PENDING_OCR_FILE
        self.items: dict[str, dict[str, Any]] = {}
        self._dirty = False
        self._load()

    def _load(self) -> None:
        raw = _read_json(self.path, None)
        if not isinstance(raw, dict):
            return
        entries = raw.get("items")
        if not isinstance(entries, dict):
            return
        for k, v in entries.items():
            if isinstance(k, str) and isinstance(v, dict) and v.get("msg_id") is not None and v.get("conv_key"):
                self.items[k] = dict(v)

    def save(self) -> None:
        if not self._dirty:
            return
        if len(self.items) > PENDING_OCR_MAX_ITEMS:
            # 保留最新消息，淘汰最老记录
            ordered = sorted(self.items.items(), key=lambda kv: int(kv[1].get("ts") or 0))
            self.items = dict(ordered[-PENDING_OCR_MAX_ITEMS:])
        _atomic_write_json(self.path, {"version": 1, "items": self.items})
        self._dirty = False

    def _item_allowed(self, it: dict[str, Any], allowed: set[str], allowed_hashes: set[str]) -> bool:
        ch = it.get("conv_hash")
        if isinstance(ch, str) and ch:
            return ch in allowed_hashes
        # 兼容升级前的旧队列条目（只含明文 conv_id）
        legacy = str(it.get("conv_id") or "")
        return bool(legacy) and legacy in allowed

    def prune(self, now_ts: float, allowed: set[str] | None = None) -> int:
        """清理过期、超重试上限或已不在白名单内的待补写项（并把旧明文 conv_id 升级为哈希）。"""
        removed = 0
        allowed_hashes = {conv_hash(c) for c in allowed} if allowed is not None else None
        for k in list(self.items):
            it = self.items[k]
            added = float(it.get("added_at") or it.get("ts") or 0)
            attempts = int(it.get("attempts") or 0)
            expired = (now_ts - added) > PENDING_OCR_TTL
            exhausted = attempts >= PENDING_OCR_MAX_ATTEMPTS
            revoked = (allowed is not None and allowed_hashes is not None
                       and not self._item_allowed(it, allowed, allowed_hashes))
            if expired or exhausted or revoked:
                del self.items[k]
                removed += 1
            elif "conv_id" in it:
                # 就地剥离旧版本遗留的明文会话名
                if not it.get("conv_hash") and it.get("conv_id"):
                    it["conv_hash"] = conv_hash(str(it["conv_id"]))
                it.pop("conv_id", None)
                self._dirty = True
        if removed:
            self._dirty = True
        return removed

    def enqueue(
        self,
        *,
        conv_id: str,
        conv_key: str,
        kind: str,
        msg_id: int,
        ts: int,
        md5s: list[str],
        now_ts: float,
    ) -> bool:
        """幂等入队一条需要延后 OCR 的图片消息（仅持久化哈希指纹与内部 key，不落明文会话名/正文）。"""
        clean_md5s = sorted({m.lower() for m in md5s if isinstance(m, str) and len(m) == 32})
        ch = conv_hash(conv_id)
        key = _item_key(kind, msg_id)
        existing = self.items.get(key)
        if existing is not None:
            merged = sorted(set(existing.get("md5s") or ()) | set(clean_md5s))
            if merged != existing.get("md5s") or existing.get("conv_hash") != ch or "conv_id" in existing:
                existing["md5s"] = merged
                existing["conv_hash"] = ch
                existing.pop("conv_id", None)
                self._dirty = True
            return False
        self.items[key] = {
            "id": key,
            "conv_hash": ch,
            "conv_key": str(conv_key),
            "kind": kind,
            "msg_id": int(msg_id),
            "ts": int(ts),
            "md5s": clean_md5s,
            "added_at": float(now_ts),
            "attempts": 0,
            "next_try_at": 0.0,
        }
        self._dirty = True
        return True

    def mark_done(self, kind: str, msg_id: int) -> None:
        key = _item_key(kind, msg_id)
        if key in self.items:
            del self.items[key]
            self._dirty = True

    def mark_retry(self, kind: str, msg_id: int, now_ts: float) -> None:
        """图片仍未落盘或 OCR 临时失败：记录退避时间，避免每轮空转。"""
        key = _item_key(kind, msg_id)
        it = self.items.get(key)
        if it is None:
            return
        attempts = int(it.get("attempts") or 0) + 1
        if attempts >= PENDING_OCR_MAX_ATTEMPTS:
            del self.items[key]
        else:
            it["attempts"] = attempts
            it["next_try_at"] = float(now_ts) + _retry_delay(attempts)
        self._dirty = True

    def due_items(self, now_ts: float, allowed: set[str]) -> list[dict[str, Any]]:
        """返回当前已到重试时间且仍在白名单里的待补写条目。"""
        allowed_hashes = {conv_hash(c) for c in allowed}
        out = []
        for it in self.items.values():
            if not self._item_allowed(it, allowed, allowed_hashes):
                continue
            if float(it.get("next_try_at") or 0.0) <= now_ts:
                out.append(it)
        out.sort(key=lambda x: (int(x.get("ts") or 0), int(x.get("msg_id") or 0)))
        return out

    def has_ready_image(self, account: Path | None, now_ts: float, allowed: set[str], checker) -> bool:
        """轻量判断：源库没变时，是否有晚到图片已经落盘、需要启动本轮完整补写。"""
        for it in self.due_items(now_ts, allowed):
            md5s = it.get("md5s") or []
            if not md5s:
                return True
            if any(checker(account, m) for m in md5s):
                return True
        return False
