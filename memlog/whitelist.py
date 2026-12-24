"""统一白名单：每个「采集单元」三档状态（不采 / 全部 / 与我相关）。

- 默认不采（`pending`）；用户可按来源改成「新发现的默认全部」（settings.json 的 default_all_sources，
  如 agent session），或只对私聊这样做（default_dm_sources，如 qqdb）。放行的单元再看 `scope`（all / related）。
- 白名单文件是唯一的手动入口：`- [ ]` 不采、`- [x]` 全部、`- [~]` 与我相关；
  删掉一行 = 不采且不再提示（denied）。
- 核心把结果下发成两个文件给插件：`allow/<source>.json`（放行的单元 id 列表）
  和 `scope/<source>.json`（`{unit_id: "all"|"related"}`）。
- 文件编辑永远不删数据；删历史只能走菜单栏确认框或 `memlog whitelist … --purge`。
"""
from __future__ import annotations

import json
import re
from datetime import datetime, timedelta, timezone

from memlog import paths, settings
from memlog.fsutil import replace_file
from memlog.related import is_dm
from memlog.store import Store, now

LINE_RE = re.compile(r"^- \[(?P<mark>[ xX~])\] .*<!-- (?P<source>[\w-]+):(?P<id>.+?) -->\s*$")
STATES = ("off", "all", "related")
MARKS = {"off": " ", "all": "x", "related": "~"}
NEW_DAYS = 7
HEADER = """# 采集白名单

- `[ ]` 不采；`[x]` 全部；`[~]` 与我相关（私聊、我发的、@ 我的、我参与的 thread）。
- 默认不采（可在菜单栏按来源改为「新发现的默认全部」或「新发现的私聊默认全部」）。删掉某一行表示不采，且不再提示。
- 这里改勾选只改采集范围，不删已采历史；删历史用菜单栏或 `memlog whitelist … --purge`。
"""


def mark_to_state(mark: str) -> str:
    """文件里的勾选符号 → 状态；旧文件只有空 / x / X。"""
    if mark in ("x", "X"):
        return "all"
    if mark == "~":
        return "related"
    return "off"


def row_state(row) -> str:
    """库里的会话行 → 三档状态。"""
    if row["status"] != "allowed":
        return "off"
    scope = row["scope"] if "scope" in row.keys() else "all"
    return scope if scope in ("all", "related") else "all"


def _parse_ts(value: str | None) -> datetime | None:
    if not value:
        return None
    try:
        return datetime.fromisoformat(value)
    except ValueError:
        return None


class Whitelist:
    def __init__(self, store: Store, required: set[str] | None = None):
        # required 是旧参数，保留为了兼容调用方（supervisor / 插件 / 测试）；统一白名单后不再起作用
        self.store = store

    # ── 插件查询 ──────────────────────────────────────────────────────────
    def allowed_unit(self, source: str, unit: dict) -> tuple[bool, str]:
        """返回 (是否放行, scope)。`unit` 至少含 id/name/kind；聊天源就是会话本身。"""
        default_on = settings.default_all(source) or (settings.default_dm(source) and is_dm(source, unit.get("kind")))
        default = "allowed" if default_on else "pending"   # 新单元才用得上默认值
        status = self.store.touch_conversation(source, unit, default)
        if status != "allowed":
            return False, "all"
        row = self.store.db.execute(
            "select scope from conversations where source=? and conv_id=?", (source, unit["id"])).fetchone()
        scope = (row["scope"] if row and row["scope"] in ("all", "related") else "all")
        return True, scope

    def status(self, source: str, unit_id: str) -> str | None:
        """库里该单元的状态：allowed / pending / denied（用户删掉那一行 = 拉黑）；没见过返回 None。"""
        row = self.store.db.execute(
            "select status from conversations where source=? and conv_id=?", (source, unit_id)).fetchone()
        return row["status"] if row else None

    def allowed(self, source: str, unit: dict) -> bool:
        """兼容旧调用方（plugin.Handler / 测试）。"""
        return self.allowed_unit(source, unit)[0]

    # ── 文件 ──────────────────────────────────────────────────────────────
    def _file(self):
        return paths.vault_memlog_dir() / "白名单.md"

    def sync(self) -> None:
        """把文件里的手动修改吸收进库；然后按库状态重写文件、allow / scope / 菜单清单。

        必须处理**所有有会话记录的来源**，只处理部分来源会把其他来源的行当成「用户删除」标成 denied。
        """
        f = self._file()
        exists = f.exists()
        marks: dict[tuple[str, str], str] = {}
        if exists:
            for line in f.read_text(encoding="utf-8").splitlines():
                m = LINE_RE.match(line.strip())
                if m:
                    marks[(m["source"], m["id"])] = mark_to_state(m["mark"])
        for c in self.store.conversations():
            key = (c["source"], c["conv_id"])
            if key in marks:
                # 和库里一样就不写：原来每分钟把文件里的每一行都重写一遍（两条 UPDATE 加一次提交）。
                # 拉黑的会话被用户重新写回文件时照旧要改回来
                if marks[key] != row_state(c) or c["status"] == "denied":
                    self._apply(c["source"], c["conv_id"], marks[key])
            elif c["listed"] and exists and c["status"] != "denied":
                # 用户删掉了这一行：不采且不再提示。整个文件被删时不当作拒绝。
                self.store.set_conversation(c["source"], c["conv_id"], status="denied")
        self._write()

    def set(self, source: str, unit_id: str, state) -> None:
        """菜单栏 / 命令行勾选。state: off|all|related|deny；兼容旧布尔（True=all, False=off）。

        deny = 拉黑：不采、不再提示，「任何会话 @我 都采」也不放行（同在白名单文件里删掉那一行）。
        拉黑的会话可以用 off / all / related 改回来。"""
        if isinstance(state, bool):
            state = "all" if state else "off"
        if state not in STATES + ("deny",):
            raise ValueError(f"未知的白名单状态：{state!r}（只支持 off / all / related / deny）")
        self.sync()          # 先吸收文件里的手动修改
        if not any(c["conv_id"] == unit_id for c in self.store.conversations(source)):
            raise KeyError(f"{source}:{unit_id}")
        if state == "deny":
            self.store.set_conversation(source, unit_id, status="denied", scope="all")
        else:
            self._apply(source, unit_id, state)
        self._write()

    def set_default(self, source: str, enabled: bool, apply_existing: bool = False, dm: bool = False) -> int:
        """菜单栏「新发现的默认全部」开关；dm=True 时只管私聊（「新发现的私聊默认全部」）。
        apply_existing：把现有「不采」的单元（dm=True 时只限私聊）也改成全部（用户删掉的不动）。
        关掉开关不回收已放行的单元。返回改动的单元数。"""
        (settings.set_default_dm if dm else settings.set_default_all)(source, enabled)
        self.sync()
        changed = 0
        if enabled and apply_existing:
            for c in self.store.conversations(source):
                if c["status"] == "pending" and (not dm or is_dm(source, c["kind"])):
                    self._apply(source, c["conv_id"], "all")
                    changed += 1
        self._write()
        return changed

    def _apply(self, source: str, unit_id: str, state: str) -> None:
        if state == "off":
            self.store.set_conversation(source, unit_id, status="pending", scope="all")
        else:
            self.store.set_conversation(source, unit_id, status="allowed", scope=state)

    def _write(self) -> None:
        lines = [HEADER]
        convs_by_source: dict[str, list] = {}
        for c in self.store.conversations():
            convs_by_source.setdefault(c["source"], []).append(c)
        menu: dict[str, list] = {}
        new_cutoff = datetime.now(timezone.utc) - timedelta(days=NEW_DAYS)
        counts_by_source: dict[str, dict[str, int]] = {}
        for src, unit_id, cnt in self.store.db.execute(   # 一次覆盖索引扫描拿全量各单元条数
            "select source, unit_id, count(*) from events group by source, unit_id"
        ):
            counts_by_source.setdefault(src, {})[unit_id] = int(cnt)
        for source in sorted(convs_by_source):
            all_convs = convs_by_source[source]
            convs = [c for c in all_convs if c["status"] != "denied"]
            denied_convs = [c for c in all_convs if c["status"] == "denied"]
            lines.append(f"## {source}\n")
            items = []
            allowed, scope = [], {}
            counts = counts_by_source.get(source, {})
            for c in convs:
                state = row_state(c)
                lines.append(f"- [{MARKS[state]}] {c['name']} <!-- {source}:{c['conv_id']} -->")
                if not c["listed"]:      # 已经标过的不重写：原来每分钟给每个会话各提交一次（869 个会话）
                    self.store.set_conversation(source, c["conv_id"], listed=1)
                if state != "off":
                    allowed.append(c["conv_id"])
                    scope[c["conv_id"]] = state
                first = _parse_ts(c["first_seen"])
                items.append({
                    "id": c["conv_id"], "name": c["name"], "allowed": state != "off",
                    "state": state, "dm": is_dm(source, c["kind"]),
                    "new": state == "off" and first is not None and first >= new_cutoff,
                    "events": int(counts.get(c["conv_id"], 0)),
                })
            # 已拉黑（denied）的会话仅写入菜单栏专用清单（state="deny", allowed=False, new=False），
            # 绝不进入 allow / scope / 白名单.md，避免被误放行或作为新发现提示
            for c in denied_convs:
                items.append({
                    "id": c["conv_id"], "name": c["name"], "allowed": False,
                    "state": "deny", "dm": is_dm(source, c["kind"]),
                    "new": False,
                    "events": int(counts.get(c["conv_id"], 0)),
                })
            lines.append("")
            menu[source] = items

            af = paths.allow_file(source)
            af_text = json.dumps(sorted(allowed), ensure_ascii=False)
            if not af.exists() or af.read_text(encoding="utf-8") != af_text:
                af.parent.mkdir(parents=True, exist_ok=True)
                af.write_text(af_text, encoding="utf-8")

            sf = paths.scope_file(source)
            sf_text = json.dumps(scope, ensure_ascii=False)
            if not sf.exists() or sf.read_text(encoding="utf-8") != sf_text:
                sf.parent.mkdir(parents=True, exist_ok=True)
                sf.write_text(sf_text, encoding="utf-8")

        state_file = paths.whitelist_state()
        menu_text = json.dumps(menu, ensure_ascii=False)
        if not state_file.exists() or state_file.read_text(encoding="utf-8") != menu_text:
            tmp = state_file.with_suffix(".tmp")
            tmp.write_text(menu_text, encoding="utf-8")
            replace_file(tmp, state_file)

        content = "\n".join(lines)
        f = self._file()
        f.parent.mkdir(parents=True, exist_ok=True)
        if not f.exists() or f.read_text(encoding="utf-8") != content:   # 内容没变就不写，避免无谓落盘和文件监听抖动
            tmp = f.with_suffix(".tmp")
            tmp.write_text(content, encoding="utf-8")
            replace_file(tmp, f)

