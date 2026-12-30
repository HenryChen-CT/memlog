import argparse
import os
import subprocess
import sys
from datetime import datetime
from pathlib import Path

from memlog import paths
from memlog.store import Store, open_readonly

AGENTS_DIR = Path.home() / "Library/LaunchAgents"
PAUSE_MINUTES = {"15m": 15, "1h": 60, "forever": None}


def _plists(only=None):
    found = sorted((paths.REPO / "launchd").glob("*.plist"))
    return [p for p in found if not only or p.stem in only]


def install_launchd(only=None) -> None:
    if sys.platform != "darwin":
        print("install-launchd 仅支持 macOS；Windows 请用 memlog install-service 或直接运行 memlog run")
        return
    paths.ensure_dirs()
    sock = paths.state_dir() / "sock"
    sock.mkdir(exist_ok=True)
    sock.chmod(0o700)
    memlog_bin = Path(sys.executable).parent / "memlog"
    for tpl in _plists(only):
        content = (tpl.read_text(encoding="utf-8").replace("{memlog}", str(memlog_bin)).replace("{repo}", str(paths.REPO))
                   .replace("{state}", str(paths.state_dir())).replace("{logs}", str(paths.log_dir())))
        target = AGENTS_DIR / tpl.name
        subprocess.run(["launchctl", "bootout", f"gui/{os.getuid()}", str(target)], check=False, capture_output=True)
        target.write_text(content, encoding="utf-8")
        subprocess.run(["launchctl", "bootstrap", f"gui/{os.getuid()}", str(target)], check=False)
        print(f"installed {target}")


def uninstall_launchd() -> None:
    if sys.platform != "darwin":
        print("uninstall-launchd 仅支持 macOS；Windows 请用 memlog uninstall-service")
        return
    for tpl in _plists():
        target = AGENTS_DIR / tpl.name
        subprocess.run(["launchctl", "bootout", f"gui/{os.getuid()}", str(target)], check=False, capture_output=True)
        target.unlink(missing_ok=True)
        print(f"removed {target}")


SERVICE_TASK_NAME = "memlog-core"


def _schtasks(*args: str) -> tuple[bool, str]:
    r = subprocess.run(["schtasks", *args], check=False, capture_output=True)
    raw = (r.stdout or b"") + (r.stderr or b"")
    try:
        text = raw.decode("utf-8")
    except UnicodeDecodeError:
        text = raw.decode("mbcs" if os.name == "nt" else "latin-1", "replace")     # 按控制台代码页输出
    return r.returncode == 0, text.strip()


def _win_task_xml() -> str:
    """计划任务定义。

    用 XML 而不是 ``/SC ONLOGON``：后者是「任何用户登录时」，普通用户会被拒绝（Access is denied）；只在自己
    登录时触发就不需要管理员。默认设置还会在用电池时不启动、运行满 72 小时后结束任务，这里一并关掉。
    用 pythonw.exe 直接启动：不弹控制台窗口，也不经过 cmd，路径里的空格和中文不用再转义。
    """
    from xml.sax.saxutils import escape
    exe = Path(sys.executable)
    pythonw = exe.with_name("pythonw.exe")
    command = escape(str(pythonw if pythonw.exists() else exe))
    arguments = escape(subprocess.list2cmdline(
        ["-m", "memlog.cli", "run", "--log", str(paths.log_dir() / "core.log")]))
    domain, name = os.environ.get("USERDOMAIN"), os.environ.get("USERNAME") or ""
    user = escape(f"{domain}\\{name}" if domain else name)
    return f"""<?xml version="1.0" encoding="UTF-16"?>
<Task version="1.2" xmlns="http://schemas.microsoft.com/windows/2004/02/mit/task">
  <Triggers><LogonTrigger><Enabled>true</Enabled><UserId>{user}</UserId></LogonTrigger></Triggers>
  <Principals><Principal id="Author">
    <UserId>{user}</UserId><LogonType>InteractiveToken</LogonType><RunLevel>LeastPrivilege</RunLevel>
  </Principal></Principals>
  <Settings>
    <MultipleInstancesPolicy>IgnoreNew</MultipleInstancesPolicy>
    <DisallowStartIfOnBatteries>false</DisallowStartIfOnBatteries>
    <StopIfGoingOnBatteries>false</StopIfGoingOnBatteries>
    <ExecutionTimeLimit>PT0S</ExecutionTimeLimit>
    <RestartOnFailure><Interval>PT1M</Interval><Count>3</Count></RestartOnFailure>
  </Settings>
  <Actions Context="Author"><Exec>
    <Command>{command}</Command><Arguments>{arguments}</Arguments>
    <WorkingDirectory>{escape(str(paths.REPO))}</WorkingDirectory>
  </Exec></Actions>
</Task>
"""


def install_service() -> int:
    if sys.platform == "darwin":
        install_launchd()
        return 0
    if sys.platform != "win32":
        print("install-service 目前仅支持 macOS / Windows；请直接运行 memlog run")
        return 0
    paths.ensure_dirs()
    xml_file = paths.state_dir() / "memlog-core.xml"
    xml_file.write_text(_win_task_xml(), encoding="utf-16")
    _schtasks("/End", "/TN", SERVICE_TASK_NAME)             # 重装：先停掉旧的，没装过时失败也没关系
    ok, detail = _schtasks("/Create", "/F", "/TN", SERVICE_TASK_NAME, "/XML", str(xml_file))
    xml_file.unlink(missing_ok=True)
    if not ok:
        print(f"注册计划任务 {SERVICE_TASK_NAME} 失败：{detail}")
        print("也可以直接在前台运行 `memlog run`")
        return 1
    print(f"installed Windows scheduled task {SERVICE_TASK_NAME}（登录时自动启动）")
    ok, detail = _schtasks("/Run", "/TN", SERVICE_TASK_NAME)
    if not ok:
        print(f"计划任务已注册，但没能立即启动：{detail}")
        return 1
    print(f"后台核心已启动，日志：{paths.log_dir() / 'core.log'}")
    return 0


def uninstall_service() -> int:
    if sys.platform == "darwin":
        uninstall_launchd()
        return 0
    if sys.platform != "win32":
        print("uninstall-service 目前仅支持 macOS / Windows")
        return 0
    if not _schtasks("/Query", "/TN", SERVICE_TASK_NAME)[0]:
        print(f"没有安装计划任务 {SERVICE_TASK_NAME}")
        return 0
    _schtasks("/End", "/TN", SERVICE_TASK_NAME)
    ok, detail = _schtasks("/Delete", "/F", "/TN", SERVICE_TASK_NAME)
    if not ok:
        print(f"移除计划任务 {SERVICE_TASK_NAME} 失败：{detail}")
        return 1
    print(f"removed Windows scheduled task {SERVICE_TASK_NAME}")
    return 0


def _log_to(path: str) -> None:
    """输出改写到日志文件：pythonw.exe 没有控制台，sys.stdout / stderr 是 None。"""
    Path(path).parent.mkdir(parents=True, exist_ok=True)
    sys.stdout = sys.stderr = open(path, "a", encoding="utf-8", errors="replace", buffering=1)


def main(argv=None) -> int:
    for stream in (sys.stdin, sys.stdout, sys.stderr):
        if hasattr(stream, "reconfigure"):
            try:
                stream.reconfigure(encoding="utf-8", errors="replace")
            except (OSError, ValueError):
                pass
    p = argparse.ArgumentParser(prog="memlog")
    sub = p.add_subparsers(dest="cmd", required=True)
    run = sub.add_parser("run", help="启动核心进程（launchd / Windows 计划任务调用）")
    run.add_argument("--log", help="把输出追加到这个文件（Windows 计划任务用）")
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
    ci = sub.add_parser("clean-injected",
                        help="一次性清理 claude-session 旧记录里的注入文本（复用采集规则，真跑前自动备份）")
    ci.add_argument("--dry-run", action="store_true", help="只统计受影响条数，不写库也不备份")
    ci.add_argument("--json", action="store_true", help="以 JSON 输出统计结果")
    bsi = sub.add_parser("backfill-slack-images",
                         help="补采白名单内最近 N 天 Slack 历史图片（下载原图 + Vision OCR 并写回库）")
    bsi.add_argument("--days", type=int, default=30, help="往前补采多少天（默认 30）")
    bsi.add_argument("--dry-run", action="store_true", help="只查库统计待补采会话与事件数，不调网络不写库")
    bsi.add_argument("--json", action="store_true", help="以 JSON 输出统计结果")
    wl = sub.add_parser("whitelist", help="设置某个来源采集单元的白名单状态（off / all / related / deny）")
    wl.add_argument("source")
    wl.add_argument("conversation", help="采集单元 id（聊天源就是会话 id；Jira 是项目前缀）")
    wl.add_argument("state", choices=["off", "all", "related", "on", "deny"],
                    help="三档：off / all / related；on 是 all 的旧写法；deny 拉黑（@我 也不采）")
    wl.add_argument("--purge", action="store_true",
                    help="切到 off 时同时删除该单元已采历史（事件、向量和派生数据）")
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
    # 下面几个给别的程序用，只输出 JSON（memlog/feed.py）：别的程序不要直接读 memlog 的库和 state/ 下的文件
    pe = sub.add_parser("person", help="某来源的一个账号是谁：已确认的人和他的全部账号（JSON，给别的程序用）")
    pe.add_argument("source", nargs="?", help="slack / qq / qqdb / wechat / jira …")
    pe.add_argument("actor_id", nargs="?")
    pe.add_argument("--name", help="不知道账号时按名字找（名字或账号 id 完全相同才算）")
    rf = sub.add_parser("refs", help="从一段文字里认出 ticket 号，只认 Jira 里真有的项目（JSON，给别的程序用）")
    rf.add_argument("text", nargs="?", default="-", help="不给或写 - 就从标准输入读")
    rf.add_argument("--conversation", default="", help="会话名（分支名之类）也一起认")
    evs = sub.add_parser("events", help="按条件取消息（JSON，给别的程序用）")
    evs.add_argument("--source", required=True, help="来源，逗号分隔：qq,slack")
    evs.add_argument("--id", dest="event_id", help="精确取某一条消息（返回 0 或 1 条的数组）")
    evs.add_argument("--seen-after", help="入库时间晚于这个（读新消息用，补采的旧消息也取得到）")
    evs.add_argument("--updated-after", help="更新时间晚于这个（有效 ISO 时间；读新增及编辑 / 晚到 OCR 更新用，不能与 --newest-first 同用）")
    evs.add_argument("--updated-after-key", help="与 --updated-after 同用，格式 <source>:<id>，用于同时间戳跨页续读")
    evs.add_argument("--after", help="消息时间晚于这个")
    evs.add_argument("--before", help="消息时间早于这个")
    evs.add_argument("--conversation", help="会话 id 或名字")
    evs.add_argument("--dm", action="store_true", help="只要私聊")
    who = evs.add_mutually_exclusive_group()
    who.add_argument("--mine", action="store_true", help="只要我发的")
    who.add_argument("--theirs", action="store_true", help="只要别人发的")
    evs.add_argument("--limit", type=int, default=200)
    evs.add_argument("--newest-first", action="store_true")
    tp = sub.add_parser("topic", help="一张票的全部相关事件（JSON，给别的程序用）")
    tp.add_argument("key", help="票号，如 PRJ-19060")
    tp.add_argument("--json", action="store_true", help="输出 JSON")
    tp.add_argument("--after", help="只取消息时间晚于这个的事件（ISO）")
    tp.add_argument("--limit", type=int, default=500)
    tk = sub.add_parser("ticket", help="查一张或多张 Jira 票的当前字段（JSON，给别的程序用）")
    tk.add_argument("keys", nargs="+", help="一个或多个票号，如 PRJ-19060 PRJ-19073")
    tk.add_argument("--json", action="store_true", help="输出 JSON")
    pr = sub.add_parser("pr", help="按票号查 GitHub PR 的当前状态（只读，JSON，给别的程序用）")
    pr.add_argument("keys", nargs="+", help="一个或多个票号，如 PRJ-19076 PRJ-19077")
    pr.add_argument("--json", action="store_true", help="输出 JSON")
    pr.add_argument("--no-cache", action="store_true", help="跳过本地短时缓存，现查 GitHub")
    cv = sub.add_parser("conversations", help="有记录的会话和最近活动（JSON，给别的程序用）")
    cv.add_argument("--source", required=True)
    cv.add_argument("--dm", action="store_true", help="只要私聊")
    cv.add_argument("--days", type=int, default=30, help="recent 数最近多少天的条数")
    se = sub.add_parser("search", help="按关键词 + 语义检索，和 MCP 的 search_memory 同一套（JSON，给别的程序用）")
    se.add_argument("query", nargs="?", default="-", help="不给或写 - 就从标准输入读")
    se.add_argument("--since", help="ISO 时间或日期")
    se.add_argument("--until", help="ISO 时间或日期")
    se.add_argument("--source", help="只要这些来源，逗号分隔：claude-session / cursor-session / copilot-session / session / slack / qq …")
    se.add_argument("--exclude", default="", help="排除这些来源，逗号分隔")
    se.add_argument("--limit", type=int, default=20)
    rs = sub.add_parser("read-state", help="每个会话读到哪了 + Dock 角标给的下限（JSON，给别的程序用）")
    rs.add_argument("source", help="slack / qq")
    rq = sub.add_parser("refresh", help="请核心马上采一轮并等它跑完（JSON，给别的程序用）")
    rq.add_argument("source", help="slack / qq")
    rq.add_argument("--force", action="store_true", help="一分钟内查过也重查")
    gl = sub.add_parser("glossary", help="提取近期高频术语与常见人名（JSON，给 Murmur 等外部程序用）")
    gl.add_argument("--days", type=int, default=60, help="扫描最近多少天的历史（默认 60）")
    gl.add_argument("--limit", type=int, default=100, help="最多返回多少个术语（默认 100）")
    gl.add_argument("--people-limit", type=int, default=30, help="最多返回多少个人名（默认 30）")
    gl.add_argument("--text-file", help="可选：待整理文本路径，传 - 从标准输入读，用于补充同主题术语")
    us = sub.add_parser("usage", help="使用报告：MCP 调用次数、搜空比例、hook 注入")
    us.add_argument("--days", type=int, default=7)
    ev = sub.add_parser("eval-search", help="检索回归：冻结快照上重放真实查询，和基线比较（改检索前后跑）")
    ev.add_argument("action", choices=["freeze", "run"])
    ev.add_argument("--force", action="store_true", help="freeze：替换已有快照（旧基线随之作废）")
    ev.add_argument("--baseline", action="store_true", help="run：把这次结果存成新基线")
    so = sub.add_parser("source", help="启用 / 停用某个数据源（菜单栏调用）")
    so.add_argument("name")
    so.add_argument("state", choices=["on", "off"])
    st = sub.add_parser("setting", help="改设置：notifications / quiet_hours_enabled / quiet_hours_start / quiet_hours_end / quiet_hours")
    st.add_argument("key", choices=["notifications", "quiet_hours_enabled", "quiet_hours_start", "quiet_hours_end", "quiet_hours"])
    st.add_argument("value")
    pz = sub.add_parser("pause", help="暂停全部采集（15m / 1h / forever）")
    pz.add_argument("duration", choices=sorted(PAUSE_MINUTES))
    sub.add_parser("resume", help="恢复采集")
    au = sub.add_parser("audit", help="抽查：对照当前窗口检查 QQ / 微信采集结果（需要对应的插件）")
    au.add_argument("source", choices=["qq", "wechat"])
    au.add_argument("--minutes", type=int, default=60)
    from memlog import wiring
    wi = sub.add_parser("install", help="把 memlog 接进 agent：注册 MCP、加主动注入 hook（不给名字 = 本机装了的全部）")
    wi.add_argument("agents", nargs="*", choices=[[], *wiring.AGENTS], metavar="agent",
                    help=" / ".join(wiring.AGENTS))
    wi.add_argument("--no-hooks", action="store_true", help="只注册 MCP，不加 hook")
    wu = sub.add_parser("uninstall", help="把 memlog 从 agent 里撤掉（MCP 和 hook；不动后台任务和数据）")
    wu.add_argument("agents", nargs="*", choices=[[], *wiring.AGENTS], metavar="agent",
                    help=" / ".join(wiring.AGENTS))
    ui = sub.add_parser("ui", help="启动本地网页控制台（默认仅监听 127.0.0.1）")
    ui.add_argument("--port", type=int, default=18421, help="监听端口（被占用时自动顺延，默认 18421）")
    ui.add_argument("--no-open", action="store_true", help="启动时不自动打开浏览器")
    ui.add_argument("--window", action="store_true", help="用独立应用窗口打开（需要 Edge / Chrome 等，没有就用默认浏览器）")
    tr = sub.add_parser("tray", help="Windows 托盘：看状态、暂停、刷新、打开控制台（macOS 用原生菜单栏）")
    tr.add_argument("--open", action="store_true", help="启动后立即打开控制台窗口")
    tr.add_argument("--restart", action="store_true", help=argparse.SUPPRESS)      # 更新后由旧托盘启动，先等它退出
    trg = tr.add_mutually_exclusive_group()
    trg.add_argument("--install", action="store_true", help="登录时自动启动，并添加开始菜单快捷方式")
    trg.add_argument("--uninstall", action="store_true", help="取消自动启动、删除快捷方式并退出托盘")
    inst = sub.add_parser("install-launchd", help="安装并启动核心与传感器的 LaunchAgent")
    inst.add_argument("--only", nargs="+", help="只安装这些（如 com.memlog.daemon）")
    sub.add_parser("uninstall-launchd", help="停止并移除所有 LaunchAgent")
    sub.add_parser("install-service", help="安装并配置后台自启（macOS LaunchAgent / Windows 计划任务）")
    sub.add_parser("uninstall-service", help="移除后台自启服务")
    up = sub.add_parser("update", help="OSS 公开版一键更新（check / apply / rollback / notice）")
    up.add_argument("action", nargs="?", default="check", choices=["check", "apply", "rollback", "notice"])
    up.add_argument("--backup", help="rollback：指定备份目录路径（默认最近一份）")
    up.add_argument("--dismiss", action="store_true", help="notice：关闭已读的更新完成提示")
    up.add_argument("--pause-to-update", action="store_true", help="apply：遇到活跃采集时临时暂停新采集、等在途任务结束后更新并自动恢复")
    up.add_argument("--json", action="store_true", help="以 JSON 输出结构化结果")
    args = p.parse_args(argv)

    if args.cmd == "run":
        if args.log:
            _log_to(args.log)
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
        db = open_readonly()
        try:
            if args.json:
                import json
                print(json.dumps(as_data(db, refresh=not args.no_refresh), ensure_ascii=False))
            else:
                print(build(db, source=args.source, per_conv=args.per_conversation, refresh=not args.no_refresh))
        finally:
            db.close()
    elif args.cmd in ("person", "refs", "events", "topic", "ticket", "pr", "conversations", "search", "read-state", "refresh", "glossary"):
        import json
        from memlog import feed
        if args.cmd == "refs":
            from memlog.refs import extract_refs
            out = extract_refs(sys.stdin.read() if args.text == "-" else args.text, args.conversation)
            print(json.dumps(out, ensure_ascii=False))
            return 0
        if args.cmd == "pr":
            out = feed.prs(args.keys, no_cache=args.no_cache)
            print(json.dumps(out, ensure_ascii=False))
            return 0
        if args.cmd == "person" and not args.name and not (args.source and args.actor_id):
            print("用法：memlog person <来源> <账号 id>  或  memlog person --name <名字>", file=sys.stderr)
            return 2
        db = open_readonly()
        try:
            if args.cmd == "person":
                from memlog.people import lookup, lookup_name
                out = lookup_name(db, args.name) if args.name else lookup(db, args.source, args.actor_id)
            elif args.cmd == "events":
                try:
                    out = feed.events(db, args.source, seen_after=args.seen_after, updated_after=args.updated_after,
                                      updated_after_key=args.updated_after_key,
                                      after=args.after, before=args.before,
                                      conversation=args.conversation, dm=args.dm,
                                      mine=True if args.mine else False if args.theirs else None,
                                      limit=args.limit, newest_first=args.newest_first, event_id=args.event_id)
                except ValueError as e:
                    print(str(e), file=sys.stderr)
                    return 2
            elif args.cmd == "topic":
                out = feed.topic(db, args.key, after=args.after, limit=args.limit)
            elif args.cmd == "ticket":
                out = feed.tickets(db, args.keys)
            elif args.cmd == "conversations":
                out = feed.conversations(db, args.source, dm=args.dm, days=args.days)
            elif args.cmd == "search":
                out = feed.search(db, sys.stdin.read() if args.query == "-" else args.query, since=args.since,
                                  until=args.until, source=args.source, exclude=args.exclude, limit=args.limit)
            elif args.cmd == "read-state":
                out = feed.read_state(db, args.source)
            elif args.cmd == "glossary":
                from memlog import glossary
                text = None
                if args.text_file == "-":
                    text = sys.stdin.read()
                elif args.text_file:
                    text = Path(args.text_file).read_text(encoding="utf-8", errors="replace")
                out = glossary.build(db, text=text, days=args.days, limit=args.limit, people_limit=args.people_limit)
            else:
                out = feed.refresh(db, args.source, force=args.force)
        finally:
            db.close()
        print(json.dumps(out, ensure_ascii=False))
        if args.cmd == "refresh" and not out["ok"]:
            return 1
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
        from memlog.plugin import discover
        manifests = discover()
        settings.adopt(Store(), manifests)             # 先把其余没打开过的来源记成停用，再改这一个
        if args.name not in {m.name for m in manifests}:
            print(f"没有叫 {args.name} 的来源；现有：{'、'.join(m.name for m in manifests)}")
            return 1
        settings.set_source(args.name, args.state == "on")
        print(f"{args.name} 已{'启用' if args.state == 'on' else '停用'}（核心进程几秒内生效）")
    elif args.cmd == "setting":
        from memlog import settings
        try:
            settings.set_value(args.key, args.value)
        except ValueError as e:
            print(e)
            return 1
        print(f"{args.key} = {args.value}")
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
    elif args.cmd == "clean-injected":
        import json
        from memlog.clean_injected import clean_injected, format_report
        res = clean_injected(dry_run=args.dry_run)
        if args.json:
            print(json.dumps(res, ensure_ascii=False))
        else:
            print(format_report(res))
        return 0
    elif args.cmd == "backfill-slack-images":
        import json
        from memlog.slack_backfill import backfill_slack_images, format_report
        res = backfill_slack_images(days=args.days, dry_run=args.dry_run)
        if args.json:
            print(json.dumps(res, ensure_ascii=False))
        else:
            print(format_report(res))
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
            print(f"已停止采集并删除 {n} 条历史")
        else:
            print(f"已设置 {args.source}:{args.conversation} = {state}")
        return 0
    elif args.cmd == "audit":
        from memlog.audit import run_audit
        print(run_audit(args.source, args.minutes))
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
    elif args.cmd == "ui":
        from memlog.web_ui import serve
        return serve(port=args.port, open_browser=not args.no_open, window=args.window)
    elif args.cmd == "tray":
        from memlog import tray
        action = tray.install if args.install else tray.uninstall if args.uninstall else None
        return tray.unsupported() or (action() if action else tray.run(open_now=args.open, restart=args.restart))
    elif args.cmd == "install-launchd":
        install_launchd(args.only)
    elif args.cmd == "uninstall-launchd":
        uninstall_launchd()
    elif args.cmd == "install-service":
        return install_service()
    elif args.cmd == "uninstall-service":
        return uninstall_service()
    elif args.cmd == "update":
        from memlog.updater_cli import run_update_cli
        return run_update_cli(args)
    return 0


if __name__ == "__main__":
    sys.exit(main())
