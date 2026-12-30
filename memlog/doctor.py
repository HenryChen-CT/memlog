"""``memlog doctor``：一次检查采集、检索、接线是否正常（借鉴 deja doctor）。

``memlog status`` 只列原始字段，看不出哪个源是真的坏了、hook / MCP 有没有接上、OCR 和钥匙串在不在。
这里每项给一个结论：✅ 正常 / ⚠️ 要留意 / ❌ 坏了，并说明怎么处理。只读，不改任何东西。
"""
import json
import os
import shutil
import subprocess
import sys
import time
from dataclasses import dataclass
from pathlib import Path

from memlog import adaptive, paths, pause, settings, wake
from memlog.health import _age, _parse_ts, _slept_since, active_error
from memlog.plugin import PARTIAL_ERROR_MSG, discover
from memlog.store import Store, open_readonly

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


def check_sources(store: Store, manifests=None, *, wake_state: dict | None = None,
                  now_ts: float | None = None, tz=None) -> list[Check]:
    manifests = manifests if manifests is not None else discover()
    rows = {r["plugin"]: dict(r) for r in store.health()}
    disabled = set(settings.load()["disabled_sources"])
    quiet_cfg = settings.quiet_hours()
    cur = time.time() if now_ts is None else now_ts
    ws = wake.load_state() if wake_state is None else wake_state
    sleeps = ws.get("sleeps") or []
    last_wake = ws.get("last_wake")
    woke_recently = (last_wake is not None and cur >= last_wake
                     and wake.awake_elapsed(last_wake, cur, sleeps) < wake.WAKE_GRACE)
    in_quiet = adaptive.is_quiet_hours(now_ts=cur, config=quiet_cfg, tz=tz)
    out = []
    for m in manifests:
        r = rows.get(m.name, {})
        if m.name in disabled:
            out.append(Check(OK, f"来源 {m.name}", "已停用"))
            continue
        last = r.get("last_heartbeat") if m.kind == "stream" else r.get("last_ok")
        wall_age = _age(last, now_ts=cur)
        awake_age = _age(last, now_ts=cur, sleeps=sleeps)
        slept_s = _slept_since(last, now_ts=cur, sleeps=sleeps)
        stale_after = adaptive.effective_stale_after(
            m, now_ts=cur, config=quiet_cfg, tz=tz, last_ok_ts=_parse_ts(last),
        )
        err = active_error(r)
        if awake_age > stale_after:
            if woke_recently and last is not None and (not err or err == PARTIAL_ERROR_MSG):
                out.append(Check(OK, f"来源 {m.name}",
                                 f"刚从休眠恢复，补采中（上次成功 {_minutes(wall_age)}，含休眠 {int(slept_s // 60)} 分钟）"))
            else:
                out.append(Check(FAIL, f"来源 {m.name}", f"最近成功 {_minutes(awake_age)}，超过 {stale_after // 60} 分钟"
                                 + (f"；错误：{err[:120]}" if err else "")))
        elif err == PARTIAL_ERROR_MSG and woke_recently:
            out.append(Check(OK, f"来源 {m.name}", f"分块补采中，已保存阶段进度（上次成功 {_minutes(wall_age)}）"))
        elif err:
            out.append(Check(WARN, f"来源 {m.name}", f"最近成功 {_minutes(wall_age)}，之后又出错：{err[:120]}"))
        elif wall_age > m.stale_after and slept_s > 0:
            out.append(Check(OK, f"来源 {m.name}",
                             f"最近成功 {_minutes(wall_age)}（含休眠 {int(slept_s // 60)} 分钟，清醒期 {int(awake_age // 60)} 分钟）"))
        elif in_quiet and awake_age > m.stale_after:
            out.append(Check(OK, f"来源 {m.name}",
                             f"休息时间降频中（最近成功 {_minutes(wall_age)}）"))
        else:
            out.append(Check(OK, f"来源 {m.name}", f"最近成功 {_minutes(wall_age)}"))
    return out


def check_core() -> Check:
    if sys.platform != "darwin":
        from memlog import refresh
        state, age = refresh.core_state("__doctor__")
        if state == "down":
            hint = "memlog run 或 memlog install-service" if sys.platform == "win32" else "memlog run"
            msg = "没有运行（未见心跳）" if age is None else f"心跳过期（{int(age)} 秒前）"
            return Check(FAIL, "核心进程", f"{msg}；运行 {hint} 启动")
        paused = pause.current()
        return Check(WARN if paused else OK, "核心进程",
                     f"运行中（心跳 {int(age or 0)} 秒前）" + ("，但采集已暂停" if paused else ""))
    r = subprocess.run(["launchctl", "list", "com.memlog.daemon"], capture_output=True, text=True)
    if r.returncode != 0:
        return Check(FAIL, "核心进程", "没有运行；memlog install-launchd 安装，或 launchctl kickstart 拉起")
    pid = next((ln for ln in r.stdout.splitlines() if '"PID"' in ln), "")
    if not pid:
        return Check(FAIL, "核心进程", "已安装但没在运行：launchctl kickstart -k gui/$(id -u)/com.memlog.daemon")
    paused = pause.current()
    return Check(WARN if paused else OK, "核心进程", "运行中" + ("，但采集已暂停" if paused else ""))


def check_agents(statuses=None) -> list[Check]:
    """MCP 和 hook 有没有接进 agent（Claude Code / Cursor / Codex）。只报本机装了的；一个都没接算坏了。"""
    from memlog import wiring
    statuses = statuses if statuses is not None else [wiring.status(a) for a in wiring.AGENTS]
    found = [s for s in statuses if s.detected]
    out = []
    for s in found:
        parts = ["MCP 已注册" if s.mcp == "ok" else "MCP 登记的程序不在了" if s.mcp == "stale" else "MCP 没注册",
                 "hook 已接" if s.hooks == "ok" else "hook 只接了一半" if s.hooks == "partial" else "hook 没接"]
        good = s.mcp == "ok" and s.hooks == "ok" and not s.notes
        out.append(Check(OK if good else WARN, f"接入 {s.label}",
                         "，".join(parts) + ("" if s.mcp == "ok" and s.hooks == "ok" else "：运行 memlog install")
                         + "".join(f"；{n}" for n in s.notes)))
    if not any(s.mcp == "ok" for s in found):
        out.append(Check(FAIL, "MCP 注册", "没有任何 agent 注册了 memlog：运行 memlog install"
                         + ("" if found else "（没找到 Claude Code、Cursor 或 Codex 的配置目录）")))
    return out


def check_whitelist(manifests=None) -> list[Check]:
    manifests = manifests if manifests is not None else discover()
    try:
        state = json.loads(paths.whitelist_state().read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return [Check(WARN, "白名单", "白名单还没生成（后台进程启动后 1～2 分钟内生成 白名单.md 和 whitelist.json）")]
    disabled = set(settings.load()["disabled_sources"])
    out = []
    for m in manifests:
        if m.name in disabled or m.name not in state:
            continue
        units = [u for u in state[m.name] if u.get("state") != "deny"]
        picked = sum(1 for u in units if u.get("allowed"))
        new = sum(1 for u in units if u.get("new"))
        status = WARN if not picked else OK
        out.append(Check(status, f"白名单 {m.name}", f"已选 {picked} / 共 {len(units)}"
                         + (f"，{new} 个新发现待勾选" if new else "") + ("，一个都没选，不会采集" if not picked else "")))
    return out


def _bin_executable(path: Path) -> bool:
    return path.is_file() and bool(path.stat().st_mode & 0o111)


def _has_manual_slack_creds(env: dict[str, str] | None = None, cfg: dict | None = None) -> bool:
    env_map = os.environ if env is None else env
    if (env_map.get("MEMLOG_SLACK_COOKIE") or "").strip():
        return True
    if (env_map.get("MEMLOG_SLACK_TOKENS") or env_map.get("MEMLOG_SLACK_TOKEN") or "").strip():
        return True
    if cfg is None:
        try:
            from memlog import config
            cfg = config.load()
        except Exception:
            cfg = {}
    slack_cfg = (cfg or {}).get("slack") or {}
    if not isinstance(slack_cfg, dict):
        return False
    if str(slack_cfg.get("cookie") or "").strip():
        return True
    tokens = slack_cfg.get("tokens")
    if isinstance(tokens, list) and any(str(t).strip() for t in tokens):
        return True
    if isinstance(tokens, str) and tokens.strip():
        return True
    return False


def check_image_ocr(sources: list[str] | None = None) -> Check:
    ocr = REPO / "bin" / "memlog-image-ocr"
    if _bin_executable(ocr):
        return Check(OK, "图片文字识别", "bin/memlog-image-ocr 可用")
    labels = []
    for src in (sources or ["qq"]):
        if src in ("qq", "qqdb") and "QQ" not in labels:
            labels.append("QQ")
        elif src == "slack" and "Slack" not in labels:
            labels.append("Slack")
    who = " / ".join(labels) if labels else "QQ"
    return Check(WARN, "图片文字识别",
                 f"缺 bin/memlog-image-ocr，{who} 图片只记 [图片]：运行 zsh sensors/build.sh image_ocr")


def check_slack_tools(*, env: dict[str, str] | None = None, cfg: dict | None = None,
                      include_ocr: bool = True) -> list[Check]:
    kc = REPO / "bin" / "memlog-keychain"
    if _bin_executable(kc):
        out = [Check(OK, "Slack 钥匙串读取器", "bin/memlog-keychain 可用")]
    elif _has_manual_slack_creds(env=env, cfg=cfg):
        out = [Check(WARN, "Slack 钥匙串读取器",
                     "缺 bin/memlog-keychain（已配置手工 Slack 凭据，不影响当前采集；"
                     "如需自动读取桌面端登录态，运行 zsh sensors/build.sh keychain）")]
    else:
        out = [Check(FAIL, "Slack 钥匙串读取器",
                     "缺 bin/memlog-keychain 且未配置手工 Slack 凭据，无法自动读取桌面端 cookie："
                     "运行 zsh sensors/build.sh keychain")]
    if include_ocr:
        out.append(check_image_ocr(["slack"]))
    return out


def check_qq_tools(*, include_ocr: bool = True, ocr_sources: list[str] | None = None) -> list[Check]:
    out = [check_image_ocr(ocr_sources or ["qq"])] if include_ocr else []
    r = subprocess.run(["security", "find-generic-password", "-s", "memlog-qq-db-key", "-a", "qq"],
                       capture_output=True, text=True)     # 不带 -w，不会输出 key 本身
    out.append(Check(OK, "QQ 数据库 key", "钥匙串里有") if r.returncode == 0 else
               Check(FAIL, "QQ 数据库 key", "钥匙串里没有 memlog-qq-db-key，qqdb 读不了；取 key 的方法见 README「可选：QQ」"))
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


class _ReadOnlyStore:
    """只读视图：给 doctor.run_checks() 复用 check_sources / check_vectors / check_people，
    避免运行 doctor 时触发 Store() 建表、迁移、ensure_people UPDATE 或 pragma optimize 而等写锁。"""

    def __init__(self, db):
        self.db = db

    def health(self) -> list[dict]:
        return [dict(r) for r in self.db.execute("select * from health order by plugin")]


def run_checks() -> list[Check]:
    db = open_readonly()
    try:
        store = _ReadOnlyStore(db)
        manifests = discover()
        settings.adopt(store, manifests)       # 第一次运行时把没打开过的来源记成停用，下面才不会把它们报成「坏了」
        checks = [check_core()]
        checks += check_sources(store, manifests)
        checks += check_agents()
        checks += check_whitelist(manifests)
        if sys.platform == "darwin":
            enabled_names = {m.name for m in manifests if settings.source_enabled(m.name)}
            qq_on = bool(enabled_names & {"qq", "qqdb"})
            slack_on = "slack" in enabled_names
            if slack_on:
                checks += check_slack_tools(include_ocr=not qq_on)
            if qq_on:
                ocr_sources = ["qq", "slack"] if slack_on else ["qq"]
                checks += check_qq_tools(ocr_sources=ocr_sources)
        checks += check_vectors(store)
        checks.append(check_people(store))
        checks.append(check_disk())
        return checks
    finally:
        db.close()


def report(checks: list[Check]) -> str:
    lines = [f"{ICONS[c.status]} {c.name}：{c.detail}" for c in checks]
    bad = sum(c.status == FAIL for c in checks)
    warn = sum(c.status == WARN for c in checks)
    lines.append("")
    lines.append("全部正常" if not bad and not warn else f"{bad} 项坏了，{warn} 项要留意")
    return "\n".join(lines)
