"""``plugins/qqdb/get_key.py`` 的单元测试。

不碰真实 QQ / 钥匙串：网络、加密库、key 抓取都靠 monkeypatch；
lldb 模块里的二进制扫描用合成指令验证。
"""
import sys
import pytest

pytestmark = pytest.mark.skipif(sys.platform != "darwin", reason="macOS-only plugin")

import argparse
import importlib.util
import struct
import sys
import types
from pathlib import Path

HERE = Path(__file__).resolve().parent
sys.path.insert(0, str(HERE))

import get_key                  # noqa: E402
from capture import core        # noqa: E402


class FakeUI:
    def __init__(self) -> None:
        self.out: list[str] = []

    def say(self, msg: str = "") -> None:
        self.out.append(msg)

    def ask_yes_no(self, prompt: str, default: bool = True) -> bool:
        return default


def _load_extractor():
    sys.modules.setdefault("lldb", types.SimpleNamespace(LLDB_INVALID_ADDRESS=0xFFFFFFFFFFFFFFFF))
    path = HERE / "capture" / "extractor.py"
    spec = importlib.util.spec_from_file_location("qq_key_extractor_test", path)
    mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)
    return mod


def test_add_instruction_scanner():
    mod = _load_extractor()
    imm = 0x8AB
    add = struct.pack("<I", 0x91000000 | (imm << 10) | 0x1F)
    sub = struct.pack("<I", 0xD10003FF)           # sub sp, sp, #0，不是 add
    text = b"\x00" * 8 + add + b"\x00" * 4 + sub
    found = mod._list_adds(text)
    assert (8, imm) in found
    assert all(off != 20 for off, _ in found)


def test_qq_version_is_string():
    assert isinstance(get_key.qq_version(), str)


def test_preflight_shape():
    items = core.preflight()
    assert len(items) >= 4
    for item in items:
        assert isinstance(item, tuple) and len(item) == 3
        name, ok, detail = item
        assert isinstance(name, str) and isinstance(ok, bool) and isinstance(detail, str)


def test_check_without_key(monkeypatch):
    monkeypatch.setattr(core, "keychain_has_key", lambda: False)
    ui = FakeUI()
    assert get_key.check(ui, Path("/tmp/qq-account")) == 1
    assert any("get_key.py" in line for line in ui.out)


def test_check_with_working_key(monkeypatch):
    monkeypatch.setattr(core, "keychain_has_key", lambda: True)
    monkeypatch.setattr(get_key, "dependency_problem", lambda: None)
    monkeypatch.setattr(get_key.db, "key", lambda: "0123456789abcdef")
    monkeypatch.setattr(get_key, "verify", lambda account, key, ui: True)
    ui = FakeUI()
    assert get_key.check(ui, Path("/tmp/qq-account")) == 0
    assert any("key 可用" in line for line in ui.out)


def test_check_with_stale_key(monkeypatch):
    monkeypatch.setattr(core, "keychain_has_key", lambda: True)
    monkeypatch.setattr(get_key, "dependency_problem", lambda: None)
    monkeypatch.setattr(get_key.db, "key", lambda: "0123456789abcdef")
    monkeypatch.setattr(get_key, "verify", lambda account, key, ui: False)
    ui = FakeUI()
    assert get_key.check(ui, Path("/tmp/qq-account")) == 1
    assert any("解不开" in line for line in ui.out)


def test_confirm_accepts_yes_flag():
    assert get_key._confirm(FakeUI(), argparse.Namespace(yes=True)) is True
