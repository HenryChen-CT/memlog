"""M1 抽查：当前窗口快照（标准） vs 数据库里该会话最近的事件。"""
import difflib
import importlib.util
import json
import socket
from datetime import datetime, timedelta, timezone

from memlog import paths
from memlog.store import Store


def compare(truth, stored):
    """truth / stored: [(发送人, 文字)]。按文字相似度为每条标准消息找最佳匹配。"""
    used, matched, missing, ratios, sender_ok = set(), 0, [], [], 0
    for who, text in truth:
        best, best_i = 0.0, None
        for i, (_, s) in enumerate(stored):
            if i in used:
                continue
            r = difflib.SequenceMatcher(None, text, s).ratio()
            if r > best:
                best, best_i = r, i
        if best_i is not None and best >= 0.6:
            used.add(best_i)
            matched += 1
            ratios.append(best)
            sender_ok += stored[best_i][0] == who
        else:
            missing.append((who, text))
    return {"total": len(truth), "captured": matched, "missing": missing, "sender_correct": sender_ok,
            "char_accuracy": sum(ratios) / len(ratios) if ratios else 0.0}


def latest_snapshot(source: str, kind: str, timeout=15) -> dict:
    """从传感器 socket 取一条最新快照；屏幕服务/传感器会在连上时补发最新一条。"""
    if not hasattr(socket, "AF_UNIX"):
        raise RuntimeError("sensor socket audit is not supported on this platform")
    s = socket.socket(socket.AF_UNIX, socket.SOCK_STREAM)
    s.settimeout(timeout)
    try:
        s.connect(str(paths.state_dir() / "sock" / f"{source}.sock"))
        for line in s.makefile("r", encoding="utf-8"):
            line = line.strip()
            if not line:
                continue
            msg = json.loads(line)
            if msg.get("type") == kind:
                return msg
    finally:
        s.close()
    raise RuntimeError("sensor closed before sending a snapshot")


def _load_parser(source: str):
    plugin_dir = paths.REPO / "plugins" / source
    spec = importlib.util.spec_from_file_location(f"{source}_parse", plugin_dir / "parse.py")
    mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)
    return mod


def _my_names() -> set:
    import tomllib
    f = paths.home() / "config.toml"
    try:
        return set(tomllib.loads(f.read_text(encoding="utf-8")).get("qq", {}).get("my_names", []))
    except (OSError, ValueError):
        return set()


def run_audit(source: str, minutes: int = 60) -> str:
    mod = _load_parser(source)
    now = datetime.now().astimezone()
    if source == "qq":
        conv, msgs = mod.parse_snapshot(latest_snapshot("qq", "snapshot"), _my_names(), now)
    else:
        conv, msgs = mod.parse_ocr(latest_snapshot("wechat", "ocr"), now)
    if not conv:
        return "当前窗口读不出会话名，无法抽查"

    since = (datetime.now(timezone.utc) - timedelta(minutes=minutes)).isoformat()
    rows = Store().db.execute(
        "select actor_name, text from events where source=? and conv_id=? and first_seen>=? order by ts, id",
        (source, conv["id"], since)).fetchall()
    r = compare([(m["actor"]["name"], m["text"]) for m in msgs], [(x[0], x[1]) for x in rows])
    lines = [f"# 抽查 {source} · {conv['name']} · {now:%Y-%m-%d %H:%M}", "",
             f"- 当前窗口消息 {r['total']} 条，已采到 {r['captured']} 条，发送人正确 {r['sender_correct']} 条",
             f"- 文字准确率 {r['char_accuracy']:.1%}", "", "## 漏采", ""]
    lines += [f"- {who}：{text}" for who, text in r["missing"]] or ["- 无"]
    out = paths.vault_memlog_dir() / "抽查" / f"{now:%Y-%m-%d-%H%M}-{source}.md"
    out.parent.mkdir(parents=True, exist_ok=True)
    out.write_text("\n".join(lines) + "\n", encoding="utf-8")
    return str(out)
