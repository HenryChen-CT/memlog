"""客户端在 Dock 图标上的未读角标，用来修正从本地库算出来的未读。

QQ 的本地库只记「在这台电脑上读到哪」。手机上读过之后，电脑 QQ 的界面和角标都会跟着清掉，但这个状态只在
它的内存里，不写库（2026-11-27 实测：手机读了 Test automation，过了十几分钟、打开主窗口之后，库里的已读序号
都没动，会话列表上却没有未读数字）。角标是唯一不用开窗口、不用权限就能读到的客户端状态
（``lsappinfo info -only StatusLabel``，约 20 毫秒）。

规则：角标为空 = 客户端认为开着提醒的会话都读完了，记下这个时刻（clear_at），之前的消息都算已读。
角标只是总数，有数字时分不出是哪个会话；免打扰的会话不进角标，这条规则管不到它们。

保险：还没见过角标出现过数字之前不采信「空」——用户可能在 QQ 里关了角标，那样它永远是空的。
"""
import json
import re
import subprocess
from datetime import datetime, timezone

from memlog import paths
from memlog.fsutil import replace_file

BUNDLES = {"qqdb": "com.tencent.qq"}       # 来源 → 应用
LSAPPINFO = "/usr/bin/lsappinfo"
_LABEL = re.compile(r'"label"="([^"]*)"')


def read_label(bundle: str, run=subprocess.run) -> str | None:
    """角标上的字；没有角标是 ""；应用没在运行或读不到是 None。"""
    try:
        out = run([LSAPPINFO, "info", "-only", "StatusLabel", "-app", bundle],
                  capture_output=True, text=True, timeout=5)
    except (OSError, subprocess.TimeoutExpired):
        return None
    return parse_label(out.stdout)


def parse_label(stdout: str | None) -> str | None:
    """``"StatusLabel"={ "label"="3" }`` → "3"；应用没在运行时输出是空的 → None。"""
    m = _LABEL.search(stdout or "")
    return m.group(1) if m else None


def _file(source: str):
    return paths.meta_file(source, "badge")


def load(source: str) -> dict | None:
    try:
        data = json.loads(_file(source).read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return None
    return data if isinstance(data, dict) else None


def sample(source: str, now: datetime | None = None, read=None) -> dict | None:
    """读一次角标并记下来。返回 {label, at, clear_at, seen_number}；这个来源没有对应的应用返回 None。"""
    bundle = BUNDLES.get(source)
    if not bundle:
        return None
    now = (now or datetime.now(timezone.utc)).isoformat()
    old = load(source) or {}
    label = (read or read_label)(bundle)
    state = {"label": label, "at": now, "clear_at": old.get("clear_at"),
             "seen_number": bool(old.get("seen_number"))}
    if label == "":
        state["clear_at"] = now
    elif label:
        state["seen_number"] = True
    f = _file(source)
    f.parent.mkdir(parents=True, exist_ok=True)
    tmp = f.with_suffix(".tmp")
    tmp.write_text(json.dumps(state, ensure_ascii=False), encoding="utf-8")
    replace_file(tmp, f)
    return state


def sample_all() -> None:
    """整理周期每分钟调一次：采样越密，「刚在手机上读完」被看到得越早，也越早见到角标出现数字。"""
    for source in BUNDLES:
        sample(source)


def read_floor(state: dict | None) -> str | None:
    """这个时刻之前的消息客户端都认为读过了；角标信息不可信（没见过数字）或没有时返回 None。"""
    if not state or not state.get("seen_number"):
        return None
    return state.get("clear_at") or None
