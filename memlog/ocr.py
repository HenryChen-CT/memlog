"""本机图片文字识别（Apple Vision）公共客户端，供 qqdb / slack 插件共用。

- 通过 ``bin/memlog-image-ocr``（``sensors/image_ocr.swift``）做本机识别，不调 LLM、不联网。
- 一次运行只起一个长驻子进程（模型只加载一次）；stdin 传 4 字节大端长度 + 图片字节，stdout 回一行 JSON。
- 识别器不存在、超时或出错时自动熔断关闭，不影响采集主流程。
"""
from __future__ import annotations

import json
import os
import re
import select
import struct
import subprocess
import sys
from pathlib import Path

PER_IMAGE_TIMEOUT = 20.0
MAX_BYTES = 30 << 20            # 更大的图多半是照片 / 长图，不识别
MIN_SIDE = 64                   # 太小的图是表情 / 头像，没有可读文字
MAX_CHARS = 500                 # 截图会识别出大量工具栏文字，每张图只留这么多
CJK = re.compile(r"[\u4e00-\u9fff]")


def default_helper() -> Path:
    repo = os.environ.get("MEMLOG_REPO")
    base = Path(repo) if repo else Path(__file__).resolve().parent.parent
    return base / "bin" / "memlog-image-ocr"


def clean_lines(lines: list[str], max_chars: int = MAX_CHARS) -> str:
    """去掉识别噪声（页码、角标、单个符号），合成一行，截到 max_chars。"""
    kept = []
    for line in lines:
        line = " ".join(str(line).split())
        if len(line) >= 3 or len(CJK.findall(line)) >= 2:
            kept.append(line)
    text = " / ".join(kept)
    return text if len(text) <= max_chars else text[:max_chars] + "…"


class VisionOcrClient:
    """长驻 ``bin/memlog-image-ocr`` 子进程封装。"""

    def __init__(self, helper: Path | None = None, timeout: float = PER_IMAGE_TIMEOUT,
                 log_prefix: str = "ocr"):
        self.helper = Path(helper) if helper is not None else default_helper()
        self.timeout = float(timeout)
        self.log_prefix = log_prefix
        self.proc: subprocess.Popen | None = None
        self.disabled = sys.platform != "darwin" or not self.helper.is_file()

    def recognize_bytes(self, data: bytes) -> dict | None:
        """发送图片字节给识别进程，返回原始 JSON dict；出错或超时返回 None 并熔断关闭。"""
        if self.disabled:
            return None
        try:
            if self.proc is None:
                self.proc = subprocess.Popen(
                    [str(self.helper)],
                    stdin=subprocess.PIPE,
                    stdout=subprocess.PIPE,
                    stderr=subprocess.DEVNULL,
                )
            assert self.proc.stdin is not None and self.proc.stdout is not None
            self.proc.stdin.write(struct.pack(">I", len(data)) + data)
            self.proc.stdin.flush()
            ready, _, _ = select.select([self.proc.stdout], [], [], self.timeout)
            if not ready:
                raise TimeoutError(f"超过 {self.timeout}s")
            line = self.proc.stdout.readline()
            if not line:
                raise RuntimeError("识别进程退出")
            return json.loads(line)
        except Exception as e:
            print(f"[{self.log_prefix}] 图片识别关闭：{type(e).__name__} {e}", file=sys.stderr, flush=True)
            self.disabled = True
            self.close()
            return None

    def ocr_bytes(self, data: bytes, max_chars: int = MAX_CHARS) -> str | None:
        """识别图片字节并返回清理后的单行文本；无可读文字或失败返回 None。"""
        result = self.recognize_bytes(data)
        if not isinstance(result, dict) or "lines" not in result:
            return None
        return clean_lines(result["lines"], max_chars=max_chars) or None

    def close(self) -> None:
        if self.proc is None:
            return
        try:
            if self.proc.stdin is not None:
                self.proc.stdin.close()
            self.proc.wait(timeout=5)
        except Exception:
            self.proc.kill()
        self.proc = None

    def __enter__(self) -> "VisionOcrClient":
        return self

    def __exit__(self, *_exc) -> None:
        self.close()
