import argparse
import os
import subprocess
import sys
from datetime import datetime, timezone
from pathlib import Path

from memlog import paths
from memlog.store import Store

AGENTS_DIR = Path.home() / "Library/LaunchAgents"
PAUSE_MINUTES = {"15m": 15, "1h": 60, "forever": None}


def _plists(only=None):
    found = sorted((paths.REPO / "launchd").glob("*.plist"))
    return [p for p in found if not only or p.stem in only]


def install_launchd(only=None) -> None:
    paths.ensure_dirs()
    sock = paths.state_dir() / "sock"
    sock.mkdir(exist_ok=True)
    sock.chmod(0o700)
    memlog_bin = Path(sys.executable).parent / "memlog"
    for tpl in _plists(only):
        content = (tpl.read_text().replace("{memlog}", str(memlog_bin)).replace("{repo}", str(paths.REPO))
                   .replace("{state}", str(paths.state_dir())).replace("{logs}", str(paths.log_dir())))
        target = AGENTS_DIR / tpl.name
        subprocess.run(["launchctl", "bootout", f"gui/{os.getuid()}", str(target)], check=False, capture_output=True)
        target.write_text(content)
        subprocess.run(["launchctl", "bootstrap", f"gui/{os.getuid()}", str(target)], check=False)
        print(f"installed {target}")


def uninstall_launchd() -> None:
    for tpl in _plists():
        target = AGENTS_DIR / tpl.name
        subprocess.run(["launchctl", "bootout", f"gui/{os.getuid()}", str(target)], check=False, capture_output=True)
        target.unlink(missing_ok=True)
        print(f"removed {target}")


def summarize(since: str | None) -> int:
    from memlog import config
    from memlog.llm import from_config
    from memlog.summarizer import Summarizer
    store = Store()
    if since:
        floor = datetime.strptime(since, "%Y-%m-%d").astimezone().astimezone(timezone.utc).isoformat()
        store.set_cursor("summarizer", {"floor": floor, "hour": None, "day": None})
    cfg = config.load()
    cfg["summary"]["max_hours_per_tick"] = 24 * 60          # 一次补完
    sm = Summarizer(store, from_config(cfg), alert=lambda key, message: print(message), cfg=cfg)
    sm.tick()
    print(store.get_cursor("summarizer"))
    return 0 if sm.failures == 0 else 1


def main(argv=None) -> int:
    p = argparse.ArgumentParser(prog="memlog")
    sub = p.add_subparsers(dest="cmd", required=True)
    sub.add_parser("run", help="启动核心进程（launchd 调用）")
    once = sub.add_parser("once", help="立即运行一次某个 poll 插件")
    once.add_argument("plugin")
    sub.add_parser("status", help="查看各源健康状态")
    sub.add_parser("doctor", help="一次检查采集、检索、hook / MCP 接线是否正常")
    sub.add_parser("mcp", help="以 stdio 运行 MCP 服务（agent 调用）")
    f = sub.add_parser("forget", help="彻底删除某个源 / 会话 / 时间段的数据")
    f.add_argument("--source", required=True)
    f.add_argument("--conversation")
    f.add_argument("--before", help="ISO 时间，删除此前的数据")
    f.add_argument("--dry-run", action="store_true")
    sub.add_parser("whitelist-sync", help="立即同步白名单文件（<vault>/memlog/白名单.md）")
    sub.add_parser("whitelist-migrate",
                   help="统一白名单迁移：把 Slack / Jira / agent session 已有单元迁移为已勾选（先自动备份）")
    wl = sub.add_parser("whitelist", help="勾选 / 取消某个 QQ、微信会话（菜单栏调用）")
    wl.add_argument("source")
    wl.add_argument("conversation", help="采集单元 id（聊天源就是会话 id；Jira 是项目前缀）")
    wl.add_argument("state", choices=["off", "all", "related", "on", "deny"],
                    help="三档：off / all / related；on 是 all 的旧写法；deny 拉黑（@我 也不采）")
    wl.add_argument("--purge", action="store_true",
                    help="切到 off 时同时删除该单元已采历史（事件/向量/digest；总结里仍可能提到）")
    wd = sub.add_parser("whitelist-default", help="某个来源新发现的单元默认全部采集（菜单栏调用）")
    wd.add_argument("source")
    wd.add_argument("state", choices=["on", "off"])
    wd.add_argument("--apply-existing", action="store_true", help="同时把现有「不采」的单元改为全部")
    wd.add_argument("--dm", action="store_true", help="只对私聊生效（新发现的私聊默认全部采集，群不受影响）")
    wm = sub.add_parser("whitelist-mentions", help="没勾选的会话里 @我 的消息也采（拉黑的除外）")
    wm.add_argument("source")
    wm.add_argument("state", choices=["on", "off"])
    ur = sub.add_parser("unread", help="我还没读的消息（按客户端记的已读位置；和 MCP 的 get_unread 一样）")
    ur.add_argument("--source", help="只看某个来源：slack / qq")
    ur.add_argument("--per-conversation", type=int, default=10, help="每个会话最多列最近几条")
    ur.add_argument("--no-refresh", action="store_true", help="不现查，直接用上一次采到的状态")
    ur.add_argument("--json", action="store_true", help="输出 JSON（菜单栏面板用；每个会话最多 3 条）")
    us = sub.add_parser("usage", help="使用报告：MCP 调用次数、搜空比例、hook 注入")
    us.add_argument("--days", type=int, default=7)
    ev = sub.add_parser("eval-search", help="检索回归：冻结快照上重放真实查询，和基线比较（改检索前后跑）")
    ev.add_argument("action", choices=["freeze", "run"])
    ev.add_argument("--force", action="store_true", help="freeze：替换已有快照（旧基线随之作废）")
    ev.add_argument("--baseline", action="store_true", help="run：把这次结果存成新基线")
    so = sub.add_parser("source", help="启用 / 停用某个数据源（菜单栏调用）")
    so.add_argument("name")
    so.add_argument("state", choices=["on", "off"])
    st = sub.add_parser("setting", help="改菜单栏设置：notifications / summary on|off，daily_at HH:MM，"
                                        "llm_provider copilot|deepseek|claude-code|anthropic|vertex，llm_model 模型名（default = 该来源默认）")
    st.add_argument("key", choices=["notifications", "summary", "daily_at", "llm_provider", "llm_model"])
    st.add_argument("value")
    lk = sub.add_parser("llm-key", help="把模型来源的 API key 存进钥匙串（从标准输入读，不回显、不进配置文件）")
    lk.add_argument("provider", choices=["deepseek"])
    lk.add_argument("--clear", action="store_true", help="删掉钥匙串里的 key")
    lk.add_argument("--check", action="store_true", help="只看有没有（退出码 0 = 有）")
    sub.add_parser("llm-test", help="用当前的模型来源发一句话试试，报告用时（界面的「测试连接」）")
    pz = sub.add_parser("pause", help="暂停全部采集（15m / 1h / forever）")
    pz.add_argument("duration", choices=sorted(PAUSE_MINUTES))
    sub.add_parser("resume", help="恢复采集")
    au = sub.add_parser("audit", help="抽查：对照当前窗口检查 QQ / 微信采集结果（需要对应的插件）")
    au.add_argument("source", choices=["qq", "wechat"])
    au.add_argument("--minutes", type=int, default=60)
    cm = sub.add_parser("compare-models", help="同一天的数据对比几个归类模型，报告写进 vault")
    cm.add_argument("--date", required=True, help="本地日期 YYYY-MM-DD")
    cm.add_argument("--models", nargs="+", default=["claude-opus-5-5", "claude-sonnet-5-5"])
    sm = sub.add_parser("summarize", help="立即补跑每小时的归类（--since 把起点提前，用于回填）")
    sm.add_argument("--since", help="本地日期 YYYY-MM-DD；从这一天 0 点重新开始总结")
    from memlog import wiring
    wi = sub.add_parser("install", help="把 memlog 接进 agent：注册 MCP、加主动注入 hook（不给名字 = 本机装了的全部）")
    wi.add_argument("agents", nargs="*", choices=[[], *wiring.AGENTS], metavar="agent",
                    help=" / ".join(wiring.AGENTS))
    wi.add_argument("--no-hooks", action="store_true", help="只注册 MCP，不加 hook")
    wu = sub.add_parser("uninstall", help="把 memlog 从 agent 里撤掉（MCP 和 hook；不动后台任务和数据）")
    wu.add_argument("agents", nargs="*", choices=[[], *wiring.AGENTS], metavar="agent",
                    help=" / ".join(wiring.AGENTS))
    inst = sub.add_parser("install-launchd", help="安装并启动核心与传感器的 LaunchAgent")
    inst.add_argument("--only", nargs="+", help="只安装这些（如 com.memlog.daemon）")
    sub.add_parser("uninstall-launchd", help="停止并移除所有 LaunchAgent")
    args = p.parse_args(argv)

    if args.cmd == "run":
        from memlog.supervisor import Supervisor
        Supervisor().run()
    elif args.cmd == "once":
        from memlog.plugin import run_poll
        from memlog.supervisor import Supervisor
        sup = Supervisor()
        m = next((m for m in sup.manifests if m.name == args.plugin and m.kind == "poll"), None)
        if m is None:
            print(f"no poll plugin named {args.plugin!r}")
            return 1
        print(run_poll(m, sup.store, sup.whitelist, sup.health.alert))
    elif args.cmd == "doctor":
        from memlog.doctor import FAIL, report, run_checks
        checks = run_checks()
        print(report(checks))
        return 1 if any(c.status == FAIL for c in checks) else 0
    elif args.cmd == "status":
        from memlog.health import active_error
        for r in Store().health():
            r = dict(r)
            err = active_error(r) or (f"（已恢复）{r['last_error']}" if r.get("last_error") else None)
            print(f"{r['plugin']:16s} ok={r['last_ok']} hb={r['last_heartbeat']} event={r['last_event']} "
                  f"error={err}")
    elif args.cmd == "mcp":
        from memlog.mcp_server import run
        run()
    elif args.cmd == "forget":
        n = Store().forget(args.source, args.conversation, args.before, dry_run=args.dry_run)
        print(f"{'将删除' if args.dry_run else '已删除'} {n} 条")
    elif args.cmd == "whitelist-default":
        from memlog.whitelist import Whitelist
        n = Whitelist(Store()).set_default(args.source, args.state == "on", apply_existing=args.apply_existing,
                                           dm=args.dm)
        unit = "私聊" if args.dm else "单元"
        print(f"{args.source} 新发现的{unit}默认{'全部采集' if args.state == 'on' else '不采'}"
              + (f"；现有 {n} 个不采的{unit}已改为全部" if n else ""))
    elif args.cmd == "whitelist-mentions":
        from memlog import settings
        settings.set_mention_anywhere(args.source, args.state == "on")
        print(f"{args.source} 没勾选的会话里 @我 的消息：{'也采（拉黑的除外）' if args.state == 'on' else '不采'}")
    elif args.cmd == "unread":
        from memlog.unread import as_data, build
        if args.json:
            import json
            print(json.dumps(as_data(Store().db, refresh=not args.no_refresh), ensure_ascii=False))
        else:
            print(build(Store().db, source=args.source, per_conv=args.per_conversation, refresh=not args.no_refresh))
    elif args.cmd == "usage":
        from memlog.usage import report
        print(report(args.days))
    elif args.cmd == "eval-search":
        from memlog import eval_search
        if args.action == "freeze":
            print(eval_search.freeze(force=args.force))
        else:
            report, ok = eval_search.run(save_baseline=args.baseline)
            print(report)
            return 0 if ok else 1
    elif args.cmd == "source":
        from memlog import settings
        settings.set_source(args.name, args.state == "on")
        print(f"{args.name} 已{'启用' if args.state == 'on' else '停用'}（核心进程几秒内生效）")
    elif args.cmd == "setting":
        from memlog import settings
        key = "summary_enabled" if args.key == "summary" else args.key
        try:
            settings.set_value(key, args.value)
        except ValueError as e:
            print(e)
            return 1
        print(f"{args.key} = {args.value}")
    elif args.cmd == "llm-key":
        from memlog import config
        if args.check:
            have = bool(config.llm_key(args.provider))
            print(f"{args.provider} key：{'已保存' if have else '没有'}")
            return 0 if have else 1
        key = None if args.clear else sys.stdin.readline().strip()
        if not args.clear and not key:
            print("没有读到 key（从标准输入读一行）")
            return 1
        try:
            config.set_llm_key(args.provider, key)
        except (ValueError, RuntimeError) as e:
            print(e)
            return 1
        print(f"{args.provider} key 已{'删除' if args.clear else '保存到钥匙串'}")
    elif args.cmd == "llm-test":
        import time
        from memlog.llm import LLMError, from_config, selection
        provider, model = selection()
        started = time.monotonic()
        try:
            reply = from_config().complete("你在做连接测试。", "只回答两个字：正常", max_tokens=64)
        except LLMError as e:
            print(f"失败 · {provider} · {model} · {e}")
            return 1
        print(f"正常 · {provider} · {reply.model or model} · {time.monotonic() - started:.1f} 秒 · "
              f"回复：{' '.join(reply.text.split())[:40]}")
    elif args.cmd == "pause":
        from memlog import pause
        p = pause.start(PAUSE_MINUTES[args.duration])
        until = datetime.fromisoformat(p["until"]).astimezone().strftime("%H:%M") if p["until"] else "手动恢复"
        print(f"已暂停全部采集，直到 {until}")
    elif args.cmd == "resume":
        from memlog import pause
        pause.resume()
        print("已恢复采集")
    elif args.cmd == "whitelist-sync":
        from memlog.supervisor import Supervisor
        Supervisor().whitelist.sync()
    elif args.cmd == "whitelist-migrate":
        from memlog.migrate_whitelist import run as migrate_whitelist
        summary, backup = migrate_whitelist()
        print(f"备份：{backup}")
        for source, n in summary.items():
            print(f"{source:16s} 放行单元 {n}")
        total = sum(summary.values())
        print(f"合计放行 {total} 个单元")
        return 0
    elif args.cmd == "whitelist":
        from memlog.plugin import discover
        from memlog.whitelist import Whitelist
        # 目标来源即使当前没有启用的插件（例如 QQ 群的 AX 插件已停、改走 qqdb），勾选也要能写 allow 文件
        required = {m.name for m in discover() if m.whitelist == "required"} | {args.source}
        state = "all" if args.state == "on" else args.state
        if args.purge and state not in ("off", "deny"):
            print("--purge 只在切到 off / deny 时有效")
            return 1
        store = Store()
        try:
            Whitelist(store, required).set(args.source, args.conversation, state)
        except KeyError:
            print(f"没有这个会话：{args.source}:{args.conversation}")
            return 1
        except ValueError as e:
            print(str(e))
            return 1
        if args.purge:
            n = store.purge_unit(args.source, args.conversation)
            print(f"已停止采集并删除 {n} 条历史（总结里仍可能提到这些内容）")
        else:
            print(f"已设置 {args.source}:{args.conversation} = {state}")
        return 0
    elif args.cmd == "audit":
        from memlog.audit import run_audit
        print(run_audit(args.source, args.minutes))
    elif args.cmd == "compare-models":
        from memlog.compare import compare_day
        from memlog.llm import from_config
        print(compare_day(Store(), {m: from_config(model=m) for m in args.models}, args.date))
    elif args.cmd == "summarize":
        return summarize(args.since)
    elif args.cmd in ("install", "uninstall"):
        if not (args.agents or wiring.detected()):
            print("本机没找到 Claude Code、Cursor 或 Codex 的配置目录；装好其中一个再运行，"
                  f"或者指定名字：memlog {args.cmd} {' | '.join(wiring.AGENTS)}")
            return 1
        lines = (wiring.install(args.agents, hooks=not args.no_hooks) if args.cmd == "install"
                 else wiring.uninstall(args.agents))
        print("\n".join(lines))
        if args.cmd == "install":
            print("已经开着的 agent 会话要重开（或重连 MCP）才能用上。")
        return 1 if any(line.startswith("❌") for line in lines) else 0
    elif args.cmd == "install-launchd":
        install_launchd(args.only)
    elif args.cmd == "uninstall-launchd":
        uninstall_launchd()
    return 0


if __name__ == "__main__":
    sys.exit(main())
