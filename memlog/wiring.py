"""把 memlog 接进 agent：注册 MCP 服务、加主动注入 hook（``memlog install`` / ``uninstall``，``doctor`` 也读这里）。

原来这两步写在安装文档里，由 agent 照着手改配置文件：三种 agent 就是三套手改步骤，文档没法测试，
哪家的配置格式一变就悄悄失效（2026-12-08 用户定：照 deja 的做法，接线写进程序）。

支持 Claude Code、Cursor、Codex、Antigravity。各家的配置位置和格式：

| agent | MCP | hook |
|---|---|---|
| Claude Code | ``~/.claude.json`` 的 ``mcpServers`` | ``~/.claude/settings.json`` 的 ``hooks`` |
| Cursor | ``~/.cursor/mcp.json`` 的 ``mcpServers`` | ``~/.cursor/hooks.json``（条目是平的 ``{"command": …}``） |
| Codex | ``~/.codex/config.toml`` 的 ``[mcp_servers.memlog]`` | ``~/.codex/hooks.json``（格式同 Claude Code） |
| Antigravity | ~/.gemini/config/mcp_config.json | ~/.gemini/config/hooks.json 的 memlog 分组 |

- 配置目录跟各家自己的环境变量走：``CLAUDE_CONFIG_DIR``、``CURSOR_CONFIG_DIR``、``CODEX_HOME``。
- 原三家 hook 的输入输出都兼容 Claude Code 的格式，所以 hook 命令是同一条。Cursor 还会读
  ``~/.claude/settings.json`` 里的 hook，按命令字符串完全相同去重，所以两边写的命令必须一字不差。
- Codex 按「事件:第几组:第几个」记 hook 的信任状态，没确认过的 hook 不运行。所以新条目只追加在末尾
  （不挪动别人的位置），装完要用户在 Codex 里确认一次。
- 只动自己的条目：install 第一次改一个已有的文件之前备份一份（``<文件名>.memlog-bak``），写临时文件再替换；
  读不懂的文件不改，报出来。重复运行结果不变。
"""
import json
import os
import shlex
import shutil
import sys
import tomllib
from dataclasses import dataclass, field
from pathlib import Path

NAME = "memlog"
HOOK_MARK = "memlog.hook"
HOOK_TIMEOUT = 5
# (事件在 Claude Code / Codex 里的名字, 在 Cursor 里的名字, memlog.hook 的子命令)
HOOK_EVENTS = (("SessionStart", "sessionStart", "session-start"),
               ("UserPromptSubmit", "beforeSubmitPrompt", "prompt"))
AGENTS = ("claude-code", "cursor", "codex", "antigravity")
LABELS = {"claude-code": "Claude Code", "cursor": "Cursor", "codex": "Codex",
          "antigravity": "Antigravity"}


class WiringError(Exception):
    pass


@dataclass
class Target:
    agent: str
    home: Path          # 判断「装没装这个 agent」看这个目录在不在
    mcp_file: Path
    hooks_file: Path


@dataclass
class Status:
    agent: str
    detected: bool
    mcp: str = "missing"            # ok / missing / disabled / stale（登记的程序已经不在了）
    hooks: str = "missing"          # ok / partial / missing
    notes: list[str] = field(default_factory=list)

    @property
    def label(self) -> str:
        return LABELS[self.agent]


def targets(env=None, home: Path | None = None) -> dict[str, Target]:
    env = os.environ if env is None else env
    home = home or Path.home()
    claude_dir = env.get("CLAUDE_CONFIG_DIR")
    claude = Path(claude_dir) if claude_dir else home / ".claude"
    cursor = Path(env.get("CURSOR_CONFIG_DIR") or home / ".cursor")
    gemini = home / ".gemini"
    agy = gemini / "config"
    codex = Path(env.get("CODEX_HOME") or home / ".codex")
    return {
        # 没设 CLAUDE_CONFIG_DIR 时 .claude.json 在家目录下，不在 ~/.claude 里
        "claude-code": Target("claude-code", claude, (claude if claude_dir else home) / ".claude.json",
                              claude / "settings.json"),
        "cursor": Target("cursor", cursor, cursor / "mcp.json", cursor / "hooks.json"),
        "antigravity": Target("antigravity", agy, agy / "mcp_config.json", agy / "hooks.json"),
        "codex": Target("codex", codex, codex / "config.toml", codex / "hooks.json"),
    }


def memlog_bin() -> str:
    return str(Path(sys.executable).parent / "memlog")


def hook_command(sub: str, python: str | None = None) -> str:
    return f"{shlex.quote(python or sys.executable)} -I -m {HOOK_MARK} {sub}"


# ---------- 读写文件 ----------

def _read_json(path: Path) -> dict:
    try:
        text = path.read_text(encoding="utf-8")
    except FileNotFoundError:
        return {}
    except OSError as e:
        raise WiringError(f"读不了 {path}：{e}") from e
    if not text.strip():
        return {}
    try:
        data = json.loads(text)
    except ValueError as e:
        raise WiringError(f"{path} 不是合法的 JSON（{e}），没有改动；修好后重新运行") from e
    if not isinstance(data, dict):
        raise WiringError(f"{path} 的最外层不是对象，没有改动")
    return data


def _write(path: Path, text: str, backup: bool = True) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    if backup and path.exists():
        backup = path.with_name(path.name + ".memlog-bak")
        if not backup.exists():
            shutil.copy2(path, backup)
    tmp = path.with_name(f"{path.name}.memlog-tmp{os.getpid()}")
    tmp.write_text(text, encoding="utf-8")
    if path.exists():
        shutil.copymode(path, tmp)          # 有的配置文件是 0600
    os.replace(tmp, path)


def _write_json(path: Path, data: dict, backup: bool = True) -> None:
    _write(path, json.dumps(data, ensure_ascii=False, indent=2) + "\n", backup)


def _dict(parent: dict, key: str, path: Path) -> dict:
    value = parent.setdefault(key, {})
    if not isinstance(value, dict):
        raise WiringError(f"{path} 里的 {key} 不是对象，没有改动")
    return value


# ---------- MCP ----------

def _json_mcp_entry(agent: str, command: str) -> dict:
    entry = {"command": command, "args": ["mcp"]}
    return {"type": "stdio", **entry, "env": {}} if agent == "claude-code" else entry


def _json_mcp_get(t: Target) -> dict | None:
    data = _read_json(t.mcp_file)
    servers = data.get("mcpServers")
    entry = servers.get(NAME) if isinstance(servers, dict) else None
    if entry is None and t.agent == "claude-code":      # 也可能只注册在某个项目下
        for project in (data.get("projects") or {}).values():
            entry = (project.get("mcpServers") or {}).get(NAME) if isinstance(project, dict) else None
            if entry is not None:
                break
    return entry if isinstance(entry, dict) else None


def _json_mcp_install(t: Target, command: str) -> str | None:
    data = _read_json(t.mcp_file)
    servers = _dict(data, "mcpServers", t.mcp_file)
    old = servers.get(NAME)
    if isinstance(old, dict) and old.get("command") == command and old.get("args") == ["mcp"]:
        return None
    servers[NAME] = {**(old if isinstance(old, dict) else {}), **_json_mcp_entry(t.agent, command)}
    _write_json(t.mcp_file, data)
    return f"{'更新' if old else '注册'} MCP：{t.mcp_file}"


def _json_mcp_uninstall(t: Target) -> str | None:
    data = _read_json(t.mcp_file)
    servers = data.get("mcpServers")
    if not isinstance(servers, dict) or NAME not in servers:
        return None
    del servers[NAME]
    _write_json(t.mcp_file, data, backup=False)       # 撤掉自己的条目不用再备份
    return f"移除 MCP：{t.mcp_file}"


TOML_HEADER = f"[mcp_servers.{NAME}]"


def _read_text(path: Path) -> str:
    try:
        return path.read_text(encoding="utf-8")
    except FileNotFoundError:
        return ""
    except OSError as e:
        raise WiringError(f"读不了 {path}：{e}") from e


def _toml_load(text: str, path: Path) -> dict:
    try:
        return tomllib.loads(text)
    except tomllib.TOMLDecodeError as e:
        raise WiringError(f"{path} 不是合法的 TOML（{e}），没有改动") from e


def _toml_without(text: str) -> str:
    """去掉 [mcp_servers.memlog] 和它的子表（[mcp_servers.memlog.xxx]）。表到下一个表头为止。"""
    out, skipping = [], False
    for line in text.splitlines(keepends=True):
        s = line.strip()
        if s.startswith("["):
            skipping = s == TOML_HEADER or s.startswith(TOML_HEADER[:-1] + ".")
        if not skipping:
            out.append(line)
    return "".join(out)


def _toml_mcp_get(t: Target) -> dict | None:
    entry = (_toml_load(_read_text(t.mcp_file), t.mcp_file).get("mcp_servers") or {}).get(NAME)
    return entry if isinstance(entry, dict) else None


def _toml_mcp_install(t: Target, command: str) -> str | None:
    text = _read_text(t.mcp_file)
    old = (_toml_load(text, t.mcp_file).get("mcp_servers") or {}).get(NAME)
    if isinstance(old, dict) and old.get("command") == command and old.get("args") == ["mcp"]:
        return None
    if old is not None:
        # 已有条目：只换 command / args 两行，用户加在这张表里的其他设置（超时、工具审批）不动
        lines, inside, done = [], False, False
        for line in text.splitlines(keepends=True):
            s = line.strip()
            if s.startswith("["):
                inside = s == TOML_HEADER
                lines.append(line)
                if inside and not done:
                    lines.append(f"command = {json.dumps(command)}\nargs = [\"mcp\"]\n")
                    done = True
                continue
            if inside and s.split("=")[0].strip() in ("command", "args"):
                continue
            lines.append(line)
        new = "".join(lines)
    else:
        sep = "" if not text or text.endswith("\n\n") else "\n" if text.endswith("\n") else "\n\n"
        new = f"{text}{sep}{TOML_HEADER}\ncommand = {json.dumps(command)}\nargs = [\"mcp\"]\n"
    got = (_toml_load(new, t.mcp_file).get("mcp_servers") or {}).get(NAME) or {}    # 改完解析不了就不写
    if got.get("command") != command:
        raise WiringError(f"没能把 memlog 写进 {t.mcp_file}（mcp_servers 的写法不是分表），请手工加 {TOML_HEADER}")
    _write(t.mcp_file, new)
    return f"{'更新' if old else '注册'} MCP：{t.mcp_file}"


def _toml_mcp_uninstall(t: Target) -> str | None:
    text = _read_text(t.mcp_file)
    if NAME not in (_toml_load(text, t.mcp_file).get("mcp_servers") or {}):
        return None
    new = _toml_without(text)
    _toml_load(new, t.mcp_file)
    _write(t.mcp_file, new, backup=False)
    return f"移除 MCP：{t.mcp_file}"


# ---------- hook ----------

def _commands(entry) -> list[dict]:
    """一个 hook 条目里带 command 的对象：Cursor 是条目本身，Claude Code / Codex 在 entry["hooks"] 里。"""
    if not isinstance(entry, dict):
        return []
    inner = entry.get("hooks")
    found = [h for h in inner if isinstance(h, dict)] if isinstance(inner, list) else []
    return found + ([entry] if isinstance(entry.get("command"), str) else [])


def _is_ours(entry, sub: str) -> bool:
    return any(HOOK_MARK in str(h.get("command", "")) and str(h["command"]).rstrip().endswith(sub)
               for h in _commands(entry))


def _events(agent):
    for standard, cursor, sub in HOOK_EVENTS:
        if agent == "cursor":
            yield cursor, sub
        elif agent == "antigravity":
            prompt = "PreInvocation"
            yield ("SessionStart" if sub == "session-start" else prompt), sub
        else:
            yield standard, sub


def _hook_key(t):
    # Antigravity 以顶层命名组保存钩子，其余客户端使用 hooks。
    return NAME if t.agent == "antigravity" else "hooks"


def _hook_state(t: Target) -> tuple[dict[str, int | None], dict]:
    """每个事件里 memlog 条目排第几（没有是 None），以及整个文件的内容。"""
    data = _read_json(t.hooks_file)
    hooks = data.get(_hook_key(t)) if isinstance(data.get(_hook_key(t)), dict) else {}
    found = {}
    for event, sub in _events(t.agent):
        entries = hooks.get(event) if isinstance(hooks.get(event), list) else []
        found[event] = next((i for i, e in enumerate(entries) if _is_ours(e, sub)), None)
    return found, data


def _hooks_install(t: Target, python: str | None = None) -> str | None:
    data = _read_json(t.hooks_file)
    hooks = _dict(data, _hook_key(t), t.hooks_file)
    changed = False
    for event, sub in _events(t.agent):
        adapter = t.agent + " " if t.agent == "antigravity" else ""
        command = hook_command(adapter + sub, python)
        entries = hooks.setdefault(event, [])
        if not isinstance(entries, list):
            raise WiringError(f"{t.hooks_file} 里的 hooks.{event} 不是数组，没有改动")
        ours = next((e for e in entries if _is_ours(e, sub)), None)
        if ours is not None:                        # 已经有：路径变了就改命令，位置不动
            for h in _commands(ours):
                if HOOK_MARK in str(h.get("command", "")) and h["command"] != command:
                    h["command"], changed = command, True
            continue
        if t.agent == "antigravity":
            entries.append({"type": "command", "command": command, "timeout": HOOK_TIMEOUT})
        elif t.agent == "cursor":
            entries.append({"command": command, "timeout": HOOK_TIMEOUT})
        else:
            timeout = HOOK_TIMEOUT
            entries.append({"hooks": [{"type": "command", "command": command, "timeout": timeout}]})
        changed = True
    if not changed:
        return None
    if t.agent == "cursor":
        data.setdefault("version", 1)
    _write_json(t.hooks_file, data)
    return f"加主动注入 hook：{t.hooks_file}"


def _hooks_uninstall(t: Target) -> str | None:
    data = _read_json(t.hooks_file)
    hooks = data.get(_hook_key(t))
    if not isinstance(hooks, dict):
        return None
    changed = False
    for event, sub in _events(t.agent):
        entries = hooks.get(event)
        if not isinstance(entries, list):
            continue
        kept = []
        for entry in entries:
            if not _is_ours(entry, sub):
                kept.append(entry)
            elif isinstance(entry.get("hooks"), list):
                others = [h for h in entry["hooks"] if not _is_ours(h, sub)]
                if others:
                    kept.append({**entry, "hooks": others})
        if kept != entries:
            changed = True
            if kept:
                hooks[event] = kept
            else:
                del hooks[event]
    if not changed:
        return None
    if not hooks and t.agent == "antigravity":
        data.pop(NAME, None)
    _write_json(t.hooks_file, data, backup=False)
    return f"移除 hook：{t.hooks_file}"


def _codex_untrusted(t: Target, found: dict[str, int | None]) -> list[str]:
    """Codex 还没确认过的 memlog hook。信任记录在 config.toml 的
    ``[hooks.state."<hooks.json 路径>:<事件>:<第几组>:<第几个>"]`` 里，带 trusted_hash 才算确认过。"""
    try:
        state = (tomllib.loads(_read_text(t.mcp_file)).get("hooks") or {}).get("state") or {}
    except tomllib.TOMLDecodeError:
        return []
    out = []
    for claude_name, _, _ in HOOK_EVENTS:
        index = found.get(claude_name)
        if index is None:
            continue
        snake = "".join("_" + c.lower() if c.isupper() else c for c in claude_name).lstrip("_")
        pin = state.get(f"{t.hooks_file}:{snake}:{index}:0")
        if not (isinstance(pin, dict) and pin.get("trusted_hash")):
            out.append(claude_name)
    return out


# ---------- 对外 ----------

def _detected(t: Target) -> bool:
    if t.agent == "antigravity":
        return t.mcp_file.is_file() or t.hooks_file.is_file() or any(
            (t.home.parent / name).is_dir() for name in ("antigravity", "antigravity-ide", "antigravity-cli"))
    return t.home.is_dir()


def status(agent: str, env=None, home: Path | None = None) -> Status:
    t = targets(env, home)[agent]
    st = Status(agent, detected=_detected(t))
    if not st.detected:
        return st
    try:
        entry = _toml_mcp_get(t) if agent == "codex" else _json_mcp_get(t)
    except WiringError as e:
        entry = None
        st.notes.append(str(e))
    if entry is not None:
        command = str(entry.get("command") or "")
        st.mcp = "ok" if not os.path.isabs(command) or os.path.exists(command) else "stale"
        if entry.get("disabled") is True:
            st.mcp = "disabled"
        elif st.mcp == "stale":
            st.notes.append(f"登记的程序不在了：{command}")
    try:
        found, _ = _hook_state(t)
    except WiringError as e:
        found = {}
        st.notes.append(str(e))
    have = [e for e, i in found.items() if i is not None]
    st.hooks = "ok" if found and len(have) == len(found) else "partial" if have else "missing"
    if agent == "codex" and have:
        waiting = _codex_untrusted(t, found)
        if waiting:
            st.notes.append(f"hook 还没在 Codex 里确认（{'、'.join(waiting)}）：打开 Codex，启动时会提示 "
                            "Hooks need review，选 Trust all and continue；确认前它们不会运行")
    return st


def detected(env=None, home: Path | None = None) -> list[str]:
    return [a for a in AGENTS if _detected(targets(env, home)[a])]


def install(agents=None, hooks: bool = True, env=None, home: Path | None = None,
            command: str | None = None, python: str | None = None) -> list[str]:
    """把 memlog 接进这些 agent（不给就是本机装了的全部）。返回做了什么，一行一条；已经接好的不重复写。"""
    all_targets = targets(env, home)
    out = []
    for agent in agents or detected(env, home):
        t, label = all_targets[agent], LABELS[agent]
        try:
            steps = [(_toml_mcp_install if agent == "codex" else _json_mcp_install)(t, command or memlog_bin())]
            if hooks:
                steps.append(_hooks_install(t, python))
        except WiringError as e:
            out.append(f"❌ {label}：{e}")
            continue
        done = [s for s in steps if s]
        out.append(f"✅ {label}：" + ("；".join(done) if done else "已经接好，没有改动"))
        if agent == "codex" and hooks:
            waiting = _codex_untrusted(t, _hook_state(t)[0])
            if waiting:
                out.append("   Codex 要你确认一次这两个 hook 才会运行：打开 Codex，启动时会提示 Hooks need review，"
                           "选 Trust all and continue")
    return out


def uninstall(agents=None, env=None, home: Path | None = None) -> list[str]:
    all_targets = targets(env, home)
    out = []
    for agent in agents or detected(env, home):
        t, label = all_targets[agent], LABELS[agent]
        try:
            steps = [(_toml_mcp_uninstall if agent == "codex" else _json_mcp_uninstall)(t), _hooks_uninstall(t)]
        except WiringError as e:
            out.append(f"❌ {label}：{e}")
            continue
        done = [s for s in steps if s]
        out.append(f"✅ {label}：" + ("；".join(done) if done else "本来就没接"))
    return out
