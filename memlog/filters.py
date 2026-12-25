"""原文层 / 向量层共用的过滤条件。"""
from datetime import datetime, timedelta, timezone

SESSION_SOURCES = ("claude-session", "cursor-session", "copilot-session")
EXCLUDED_SOURCES = SESSION_SOURCES       # 聊天层不混入 session；session 由单独的 session 层检索


def is_session_source(source: str | None) -> bool:
    return source in SESSION_SOURCES


def session_placeholders() -> str:
    return ",".join("?" for _ in SESSION_SOURCES)


def utc_bound(value: str | None, end: bool = False) -> str | None:
    """检索的 since / until → 库里的 UTC 格式。

    库里时间统一存 UTC（``+00:00``），过滤是字符串比较：直接拿北京时间或带 ``+08:00`` 的值去比，
    时间窗会错开 8 小时。不带时区的（含纯日期）按本机时区理解，和结果里显示的本地时间一致。
    end=True（until）且是纯日期时包含那一整天，和 get_messages 一致：since=until=同一天原来时间窗为 0，
    必定搜空（2026-10-28 两次）。解析不了的原样返回，保持旧行为。
    """
    if not value:
        return value
    text = value.strip()
    try:
        parsed = datetime.fromisoformat(text)
    except ValueError:
        return value
    if end and len(text) == 10:
        parsed += timedelta(days=1)
    return parsed.astimezone(timezone.utc).isoformat()


# 用户说的来源名 → 库里的来源：QQ 从读屏（qq）换成了本地库（qqdb），说 qq 时两个都查；
# session 涵盖全部 agent session 插件（Claude Code + Cursor + Copilot）
SOURCE_GROUPS = {"qq": ("qq", "qqdb"), "qqdb": ("qqdb", "qq"), "session": SESSION_SOURCES}


def event_where(since=None, until=None, source=None, person=None, alias="",
                convs=None, exclude=()) -> tuple[str, list]:
    """返回 SQL 的 where 片段和参数；调用方负责拼到自己的查询里。

    convs 是已经解析好的会话 [(source, conv_id), …]，只在这些会话里找（search_memory 的 conversation 参数）；
    exclude 是额外要排除的来源（search_memory 的 exclude_sources 参数）。"""
    p = f"{alias}." if alias else ""
    if source:                                   # 显式指定来源时不套默认排除（session 层要搜 agent session）
        if isinstance(source, (list, tuple)):
            group = tuple(source)
        else:
            group = SOURCE_GROUPS.get(source, (source,))
        if exclude:
            group = tuple(s for s in group if s not in exclude)
        if not group:
            where, args = ["0"], []
        else:
            where, args = [f"{p}source in ({','.join('?' * len(group))})"], list(group)
    else:
        skipped = [*EXCLUDED_SOURCES, *(s for s in exclude if s not in EXCLUDED_SOURCES)]
        where = [f"{p}source not in ({','.join('?' for _ in skipped)})"]
        args = skipped
    if convs is not None:                        # 空列表 = 没有对得上的会话，什么都不该命中
        pairs = " or ".join(f"({p}source = ? and {p}conv_id = ?)" for _ in convs) or "0"
        where.append(f"({pairs})")
        args += [v for pair in convs for v in (pair[0], pair[1])]
    if since:
        where.append(f"{p}ts >= ?")
        args.append(utc_bound(since))
    if until:
        where.append(f"{p}ts < ?")
        args.append(utc_bound(until, end=True))
    if person:
        # 名字 → 人（persons / handles，跨来源：Jira 的 Rowan Pak、Slack 的 Rowan Park、QQ 的昵称都是同一个人）；
        # 另外仍按显示名 / 账号 id 找：没确认的 QQ 昵称搜得到（但不会被并进别人名下），用过的旧群名片也搜得到
        from memlog.people import match_sql
        sub, sub_args = match_sql(person)
        where.append(f"({p}person_id in ({sub}) or {p}actor_name like ? or {p}actor_id = ?)")
        args += [*sub_args, f"%{person.strip()}%", person.strip()]
    return " and ".join(where), args

# 开发 memlog 本身的会话（含验收题与答案）不进 memlog，也不能经 deja 漏出来。
# Claude Code 目录名用连字符（-Users-me-src-memlog），deja 用斜杠（src/memlog），统一成「上级目录-仓库目录」比较。
def dev_project(sep: str = "-") -> str:
    from pathlib import Path
    repo = Path(__file__).resolve().parents[1]
    return f"{repo.parent.name}{sep}{repo.name}"


SESSION_EXCLUDED_PROJECTS = (dev_project(),)


def extra_excluded() -> list[str]:
    """用户自己要排除的项目（项目名的一部分就行）：config.toml 的 [session] exclude，加上环境变量
    MEMLOG_SESSION_EXCLUDE（逗号分隔）。写在配置文件里，后台进程和各 agent 起的 MCP 服务才都读得到。"""
    import os
    from memlog import config
    try:
        own = config.load().get("session", {}).get("exclude") or []
    except Exception:  # noqa: BLE001  配置文件写坏了不能让采集和检索跟着坏
        own = []
    env = [p for p in os.environ.get("MEMLOG_SESSION_EXCLUDE", "").split(",") if p]
    return [str(p) for p in (*own, *env) if p]


def session_project_excluded(project: str) -> bool:
    def flat(text: str) -> str:
        return text.replace("\\", "-").replace("/", "-")      # Windows 的工作目录用反斜杠

    name = flat(project or "")
    return any(flat(p) in name for p in (*SESSION_EXCLUDED_PROJECTS, *extra_excluded()))
