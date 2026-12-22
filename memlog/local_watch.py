"""Supervisor 托管的轻量本地文件变化提示探针（仅基于白名单与声明式 manifest 规则，零第三方代码导入）。

设计原则：
- 不启动新独立后台服务，直接在核心进程 ``Supervisor.tick()`` 内按低成本间隔（默认每 2s）
  对显式声明的少量文件路径做 ``os.stat()``；绝不轮询全目录，也绝不按每次写入直接拉起插件进程。
- 不从第三方插件导入任何代码：插件只在 ``manifest.toml`` 的 ``[adaptive.watch]`` 声明
  ``cursor_root``（游标里的根目录字段，如 ``"account"``）和 ``files``（相对路径列表，如
  ``["nt_db/nt_msg.db", "nt_db/nt_msg.db-wal"]``），以及可选 ``require_allow = true``。
- 严格遵守边界：
  - 首次未建基线（无游标或游标缺根目录）：不发提示，等待首轮完整轮建立基线；
  - 暂停 / 来源停用 / 休眠离线：不探测、不发提示，避免误触发与空转；
  - ``require_allow = true`` 且 ``allow/<source>.json`` 为空或不存在：直接跳过，零开销；
  - 权限不可用（``PermissionError`` / ``EACCES`` / ``EPERM``）：进入指数退避（不打爆日志/CPU），恢复后自动清零；
  - 去噪与防抖：忽略未声明的文件（如 ``-shm``），同签名不重复发，仅 ``mtime`` 轻触但大小与 WAL 均未变时短窗冷却抑制；
  - 仅产出脱敏元数据提示（``reason="local_change"`` / ``"local_wal_change"``），不含路径、会话名或正文；
  - 实际局部轮执行仍走 ``HintCoordinator`` 的防抖合并、冷却、小时预算、熔断与完整轮兜底。
"""
from __future__ import annotations

import json
import os
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any

from memlog import paths

DEFAULT_WATCH_POLL_INTERVAL = 2.0
DEFAULT_WATCH_NOISE_COOLDOWN = 2.0
WATCH_ERROR_BACKOFF_BASE = 15.0
WATCH_ERROR_BACKOFF_MAX = 300.0
MAX_WATCH_FILES = 8


@dataclass(frozen=True)
class LocalWatchSpec:
    cursor_root: str
    files: tuple[str, ...]
    poll_interval: float = DEFAULT_WATCH_POLL_INTERVAL
    noise_cooldown: float = DEFAULT_WATCH_NOISE_COOLDOWN
    require_allow: bool = True


def _is_safe_relpath(rel: str) -> bool:
    if not isinstance(rel, str) or not rel.strip():
        return False
    p = Path(rel)
    if p.is_absolute() or ".." in p.parts:
        return False
    return True


def watch_spec_for(m) -> LocalWatchSpec | None:
    """从 manifest.adaptive['watch'] 解析声明式本地监听配置；不合法或未声明返回 None。"""
    raw_adaptive = getattr(m, "adaptive", None)
    if not isinstance(raw_adaptive, dict):
        return None
    raw = raw_adaptive.get("watch")
    if not isinstance(raw, dict):
        return None
    cursor_root = raw.get("cursor_root")
    raw_files = raw.get("files")
    if not isinstance(cursor_root, str) or not cursor_root.strip():
        return None
    if not isinstance(raw_files, list):
        return None
    files = tuple(str(f).strip() for f in raw_files if _is_safe_relpath(f))[:MAX_WATCH_FILES]
    if not files:
        return None
    try:
        poll_iv = max(0.5, min(60.0, float(raw.get("poll_interval", DEFAULT_WATCH_POLL_INTERVAL))))
    except (TypeError, ValueError):
        poll_iv = DEFAULT_WATCH_POLL_INTERVAL
    try:
        noise_cd = max(0.0, min(60.0, float(raw.get("noise_cooldown", DEFAULT_WATCH_NOISE_COOLDOWN))))
    except (TypeError, ValueError):
        noise_cd = DEFAULT_WATCH_NOISE_COOLDOWN
    require_allow = bool(raw.get("require_allow", True))
    return LocalWatchSpec(
        cursor_root=cursor_root.strip(),
        files=files,
        poll_interval=poll_iv,
        noise_cooldown=noise_cd,
        require_allow=require_allow,
    )


def _has_allowed_units(source: str) -> bool:
    """只读检查 allow/<source>.json 是否至少包含一个放行单元（不读正文/不解密）。"""
    try:
        data = json.loads(paths.allow_file(source).read_text(encoding="utf-8"))
        return isinstance(data, list) and any(isinstance(x, str) and x.strip() for x in data)
    except (OSError, ValueError):
        return False


def _stat_signature(root: Path, files: tuple[str, ...]) -> tuple[list[int] | None, str | None]:
    """对声明的少量文件做 os.stat；返回 (signature, error_kind)。

    error_kind 为 ``"permission"``（权限不可用）或 ``"os_error"`` 或 ``None``。
    文件不存在（FileNotFoundError）按 (0, 0) 计，不视为权限错误（例如 -wal 在 checkpoint 后暂时消失）。
    """
    sig: list[int] = []
    any_exists = False
    for rel in files:
        target = root / rel
        try:
            st = os.stat(target)
            sig.extend((st.st_size, st.st_mtime_ns))
            any_exists = True
        except FileNotFoundError:
            sig.extend((0, 0))
        except PermissionError:
            return None, "permission"
        except OSError:
            return None, "os_error"
    if not any_exists:
        return [0] * (2 * len(files)), None
    return sig, None


@dataclass
class _SourceWatchState:
    last_check_at: float = 0.0
    last_root: str = ""
    last_sig: list[int] | None = None
    last_emit_at: float = 0.0
    error_count: int = 0
    backoff_until: float = 0.0
    last_error: str | None = None


class LocalWatchManager:
    """Supervisor 内嵌的轻量本地变化探测管理器（无后台线程、无独立服务）。"""

    def __init__(self, store) -> None:
        self.store = store
        self._states: dict[str, _SourceWatchState] = {}

    def reset(self, source: str) -> None:
        self._states.pop(source, None)

    def sync_baseline(self, source: str, cursor: Any, now_t: float) -> None:
        """完整轮或局部轮完成后同步基线签名，避免刚跑完就重复发提示。"""
        st = self._states.get(source)
        if st is None or not isinstance(cursor, dict):
            return
        sig = cursor.get("sig")
        if isinstance(sig, list) and all(isinstance(x, int) for x in sig):
            st.last_sig = list(sig)
            st.last_emit_at = now_t
            st.error_count = 0
            st.backoff_until = 0.0
            st.last_error = None

    def state_for(self, source: str) -> _SourceWatchState | None:
        return self._states.get(source)

    def poll(self, m, now_t: float, *, quiet_active: bool = False) -> tuple[dict | None, str]:
        """在 Supervisor.tick() 内按需检查单个 poll 插件的声明式本地文件变化。

        返回 ``(hint_payload_or_none, status)``：
        - ``(hint, "changed")``：检测到真实变化，产出脱敏提示交给 ``HintCoordinator``；
        - ``(None, reason)``：``no_spec`` / ``interval`` / ``backoff`` / ``no_cursor`` /
          ``no_allow`` / ``permission_denied`` / ``os_error`` / ``baseline`` /
          ``unchanged`` / ``cooldown`` / ``missing``。
        """
        spec = watch_spec_for(m)
        if spec is None:
            return None, "no_spec"

        st = self._states.setdefault(m.name, _SourceWatchState())
        if now_t < st.backoff_until:
            return None, "backoff"

        eff_poll = spec.poll_interval * (3.0 if quiet_active else 1.0)
        if st.last_check_at > 0.0 and (now_t - st.last_check_at) < eff_poll:
            return None, "interval"
        st.last_check_at = now_t

        cursor = self.store.get_cursor(m.name)
        if not isinstance(cursor, dict):
            return None, "no_cursor"
        raw_root = cursor.get(spec.cursor_root)
        if not isinstance(raw_root, str) or not raw_root.strip():
            return None, "no_cursor"

        if spec.require_allow and not _has_allowed_units(m.name):
            return None, "no_allow"

        root = Path(raw_root)
        sig, err = _stat_signature(root, spec.files)
        if err is not None:
            st.error_count += 1
            delay = min(WATCH_ERROR_BACKOFF_BASE * (2 ** (st.error_count - 1)), WATCH_ERROR_BACKOFF_MAX)
            st.backoff_until = now_t + delay
            st.last_error = err
            return None, "permission_denied" if err == "permission" else "os_error"

        st.error_count = 0
        st.backoff_until = 0.0
        st.last_error = None

        assert sig is not None
        if all(v == 0 for v in sig):
            return None, "missing"

        # 首次或重启后：若游标里已有同长度 sig，直接用它做基线（重启期间的变化可被立即发现）；
        # 否则仅记录当前签名作为基线，不凭空触发首次误报。
        if st.last_sig is None or st.last_root != raw_root:
            st.last_root = raw_root
            cursor_sig = cursor.get("sig")
            if (isinstance(cursor_sig, list) and len(cursor_sig) == len(sig)
                    and all(isinstance(x, int) for x in cursor_sig)):
                st.last_sig = list(cursor_sig)
                if st.last_sig == sig:
                    return None, "baseline"
            else:
                st.last_sig = list(sig)
                return None, "baseline"

        prev_sig = st.last_sig
        if prev_sig == sig:
            return None, "unchanged"

        # 区分主库 mtime 轻触抖动 vs 大小变化 / WAL 变化
        # 假设 files[0] 为主库、后续为辅助文件（如 -wal）
        aux_changed = len(sig) > 2 and prev_sig[2:] != sig[2:]
        main_size_changed = prev_sig[0] != sig[0]
        if not aux_changed and not main_size_changed and (now_t - st.last_emit_at) < spec.noise_cooldown:
            return None, "cooldown"

        st.last_sig = list(sig)
        st.last_emit_at = now_t
        reason = "local_wal_change" if aux_changed else "local_db_change"
        return {
            "source": m.name,
            "ts": float(now_t),
            "targets": [],
            "reason": reason,
        }, "changed"
