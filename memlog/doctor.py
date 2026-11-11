"""``memlog doctor``：一次检查采集、检索、接线是否正常（借鉴 deja doctor）。

``memlog status`` 只列原始字段，看不出哪个源是真的坏了、hook / MCP 有没有接上、OCR 和钥匙串在不在。
这里每项给一个结论：✅ 正常 / ⚠️ 要留意 / ❌ 坏了，并说明怎么处理。只读，不改任何东西。
"""
import json
import shutil
import subprocess
from dataclasses import dataclass
from pathlib import Path

from memlog import paths, pause, settings
from memlog.health import _age, active_error
from memlog.plugin import discover
from memlog.store import Store

OK, WARN, FAIL = "ok", "warn", "fail"
ICONS = {OK: "✅", WARN: "⚠️ ", FAIL: "❌"}
REPO = Path(__file__).resolve().parents[1]


@dataclass
class Check:
    status: str
    name: str
    detail: str


def _minutes(age: float) -> str:
    return "从未成功" if age == float("inf") else f"{int(age // 60)} 分钟前"


def check_sources(store: Store, manifests=None) -> list[Check]:
    manifests = manifests if manifests is not None else discover()
    rows = {r["plugin"]: dict(r) for r in store.health()}
    disabled = set(settings.load()["disabled_sources"])
    out = []
    for m in manifests:
        r = rows.get(m.name, {})
        if m.name in disabled:
            out.append(Check(OK, f"来源 {m.name}", "已停用"))
            continue
        last = r.get("last_heartbeat") if m.kind == "stream" else r.get("last_ok")
        age = _age(last)
        err = active_error(r)
        if age > m.stale_after:
            out.append(Check(FAIL, f"来源 {m.name}", f"最近成功 {_minutes(age)}，超过 {m.stale_after // 60} 分钟"
                             + (f"；错误：{err[:120]}" if err else "")))
        elif err:
            out.append(Check(WARN, f"来源 {m.name}", f"最近成功 {_minutes(age)}，之后又出错：{err[:120]}"))
        else:
            out.append(Check(OK, f"来源 {m.name}", f"最近成功 {_minutes(age)}"))
    return out


def check_core() -> Check:
    r = subprocess.run(["launchctl", "list", "com.memlog.daemon"], capture_output=True, text=True)
    if r.returncode != 0:
        return Check(FAIL, "核心进程", "没有运行；memlog install-launchd 安装，或 launchctl kickstart 拉起")
    pid = next((ln for ln in r.stdout.splitlines() if '"PID"' in ln), "")
    if not pid:
        return Check(FAIL, "核心进程", "已安装但没在运行：launchctl kickstart -k gui/$(id -u)/com.memlog.daemon")
    paused = pause.current()
    return Check(WARN if paused else OK, "核心进程", "运行中" + ("，但采集已暂停" if paused else ""))


def check_hooks(settings_file: Path | None = None) -> Check:
    f = settings_file or Path.home() / ".claude/settings.json"
    try:
        text = f.read_text()
    except OSError:
        return Check(WARN, "主动注入 hook", f"读不到 {f}")
    missing = [k for k in ("memlog.hook session-start", "memlog.hook prompt") if k not in text]
    if missing:
        return Check(WARN, "主动注入 hook", f"~/.claude/settings.json 里缺：{'、'.join(missing)}")
    return Check(OK, "主动注入 hook", "SessionStart / UserPromptSubmit 已接")


def check_mcp(config_file: Path | None = None) -> Check:
    f = config_file or Path.home() / ".claude.json"
    try:
        data = json.loads(f.read_text())
    except (OSError, ValueError):
        return Check(WARN, "MCP 注册", f"读不到 {f}")
    found = "memlog" in (data.get("mcpServers") or {}) or any(
        "memlog" in (p.get("mcpServers") or {}) for p in (data.get("projects") or {}).values())
    return Check(OK, "MCP 注册", "Claude Code 已注册 memlog") if found else \
        Check(FAIL, "MCP 注册", "Claude Code 没注册 memlog：claude mcp add -s user memlog -- …/memlog mcp")


def check_whitelist(manifests=None) -> list[Check]:
    manifests = manifests if manifests is not None else discover()
    try:
        state = json.loads(paths.whitelist_state().read_text())
    except (OSError, ValueError):
        return [Check(WARN, "白名单", "还没有 whitelist.json（核心第一次整理后生成）")]
    disabled = set(settings.load()["disabled_sources"])
    out = []
    for m in manifests:
        if m.name in disabled or m.name not in state:
            continue
        units = state[m.name]
        picked = sum(1 for u in units if u.get("allowed"))
        new = sum(1 for u in units if u.get("new"))
        status = WARN if not picked else OK
        out.append(Check(status, f"白名单 {m.name}", f"已选 {picked} / 共 {len(units)}"
                         + (f"，{new} 个新发现待勾选" if new else "") + ("，一个都没选，不会采集" if not picked else "")))
    return out


def check_qq_tools() -> list[Check]:
    ocr = REPO / "bin" / "memlog-image-ocr"
    out = [Check(OK, "图片文字识别", "bin/memlog-image-ocr 可用") if ocr.is_file() and ocr.stat().st_mode & 0o111
           else Check(WARN, "图片文字识别", "缺 bin/memlog-image-ocr，QQ 图片只记 [图片]：sensors/build.sh image_ocr")]
    r = subprocess.run(["security", "find-generic-password", "-s", "memlog-qq-db-key", "-a", "qq"],
                       capture_output=True, text=True)     # 不带 -w，不会输出 key 本身
    out.append(Check(OK, "QQ 数据库 key", "钥匙串里有") if r.returncode == 0 else
               Check(FAIL, "QQ 数据库 key", "钥匙串里没有 memlog-qq-db-key，qqdb 读不了；见 qq-keycapture/CAPTURE-NOTES.md"))
    return out


def check_vectors(store: Store, embed_fn=None) -> list[Check]:
    from memlog.vector import DEFAULT_MODEL, embed
    out = []
    vectors = (embed_fn or embed)(["ping"], timeout=3)
    out.append(Check(OK, "向量模型（Ollama）", f"{DEFAULT_MODEL} 可用") if vectors else
               Check(WARN, "向量模型（Ollama）", f"连不上 Ollama 或没有 {DEFAULT_MODEL}，检索只剩关键词"))
    pending = store.db.execute(
        "select count(*) from events e left join embeddings m on m.source=e.source and m.id=e.id and m.model=? "
        "where m.id is null", (DEFAULT_MODEL,)).fetchone()[0]
    if pending > 2000:
        out.append(Check(WARN, "向量补算", f"{pending} 条消息还没有向量（每分钟补一批）"))
    else:
        out.append(Check(OK, "向量补算", f"待补 {pending} 条"))
    return out


def check_people(store: Store) -> Check:
    from memlog.people import pending_count
    n = pending_count(store.db)
    if n:
        return Check(WARN, "人员对应", f"{n} 个账号待确认是谁（问 agent「list_people」逐个确认）")
    return Check(OK, "人员对应", "没有待确认的建议")


def check_disk(path: Path | None = None) -> Check:
    usage = shutil.disk_usage(path or paths.home())
    free_gb, pct = usage.free / 2**30, usage.used / usage.total * 100
    status = FAIL if free_gb < 5 else WARN if pct > 90 else OK
    return Check(status, "磁盘", f"已用 {pct:.0f}%，剩 {free_gb:.0f}G")


def run_checks() -> list[Check]:
    store = Store()
    manifests = discover()
    checks = [check_core()]
    checks += check_sources(store, manifests)
    checks += [check_hooks(), check_mcp()]
    checks += check_whitelist(manifests)
    if any((REPO / "plugins" / n).is_dir() for n in ("qq", "qqdb")):   # 没接 QQ 插件就不查
        checks += check_qq_tools()
    checks += check_vectors(store)
    checks.append(check_people(store))
    checks.append(check_disk())
    return checks


def report(checks: list[Check]) -> str:
    lines = [f"{ICONS[c.status]} {c.name}：{c.detail}" for c in checks]
    bad = sum(c.status == FAIL for c in checks)
    warn = sum(c.status == WARN for c in checks)
    lines.append("")
    lines.append("全部正常" if not bad and not warn else f"{bad} 项坏了，{warn} 项要留意")
    return "\n".join(lines)
