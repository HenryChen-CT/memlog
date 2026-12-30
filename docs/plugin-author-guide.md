# memlog 插件作者权威指南

- **文档版本**：`v1.1`
- **版本适用与兼容基线**：
  - **`v0.2.0` / `v0.2.x`（已发布基线）**：核心插件协议、白名单三档、游标、分块续采（`exit 75`）、快速轮（`MEMLOG_QUICK=1`）、休眠感知与 OSS 更新器保护。
  - **`v0.3.0`（待发布扩展）**：自适应调度第一阶段——休息时间降频（`quiet_interval` / `quiet_hours_*`）、变化提示（`hint`）、局部轮（`capabilities = ["partial_refresh"]` + `MEMLOG_RUN_MODE=partial` + `MEMLOG_TARGETS`）、`[adaptive]` 策略参数与熔断兜底。文中所有 `v0.3.0` 能力均已明确标注，**旧插件零改动即可兼容**。
- **适用对象**：希望按 `recipes/` 蓝图安装适配、排查插件故障，或从零编写新插件并贡献脱敏蓝图的开发者与编程 Agent
- **两层插件结构索引**：
  - **L1 内置核心（`plugins/`）**：`claude-session`、`cursor-session`、`copilot-session`、`jira`、`murmur`，接口稳定、开箱即用、随核心更新（切勿直接修改内置目录）。
  - **L2 社区蓝图（`recipes/`）**：`slack`、`qqdb`、`markdown-notes` 等强环境或长尾数据源蓝图（含 `RECIPE.md` 与参考代码），由用户 Agent 按本机环境装到 `plugins/<name>/` 并排障（受 `.gitignore` 与更新器保护，核心升级自动保留）。
  - **Agent 实操工作流 Skill**：[`docs/skills/memlog-plugin-author/SKILL.md`](skills/memlog-plugin-author/SKILL.md)（含「按蓝图安装适配」「已装插件排障自愈」「从零开发与贡献脱敏蓝图」3 种模式）。

---

## 1. 最短入门（5 分钟跑通）

仓库自带一个不自动启用的虚构示例插件 [`docs/examples/minimal-plugin/`](examples/minimal-plugin/)。在仓库根目录或解压后的发行包目录运行下方子 shell 命令，会在临时隔离项目副本中走完「发现 → 白名单放行 → 采集入库 → 重复运行无重复 → 检索命中」全链路：

- 不复制进当前正在运行的 `plugins/` 目录（即使已有同名自定义插件也原样不动）；
- 在子 shell `(...)` 中运行，不污染当前终端的 `MEMLOG_HOME` / `MEMLOG_VAULT` 等环境变量；
- 通过 `trap` 在正常结束或失败退出时自动清理临时目录，不触碰真实数据库或配置。

```bash
(
  set -euo pipefail
  PY="$PWD/.venv/bin/python"
  TMP=$(mktemp -d)
  trap 'rm -rf "$TMP"' EXIT

  SANDBOX="$TMP/sandbox"
  mkdir -p "$SANDBOX/plugins"
  cp -R memlog "$SANDBOX/memlog"
  cp -R docs/examples/minimal-plugin "$SANDBOX/plugins/minimal-notes"

  export MEMLOG_HOME="$TMP/home"
  export MEMLOG_VAULT="$TMP/vault"
  export MEMLOG_OLLAMA_URL=http://127.0.0.1:9

  cd "$SANDBOX"

  # 1. 首次运行：只发现单元并注册到白名单，未放行时不写事件（stored=0）
  PYTHONPATH="$SANDBOX" "$PY" -m memlog.cli once minimal-notes

  # 2. 同步白名单并放行指定单元
  PYTHONPATH="$SANDBOX" "$PY" -m memlog.cli whitelist-sync
  PYTHONPATH="$SANDBOX" "$PY" -m memlog.cli whitelist minimal-notes standup all

  # 3. 再次运行：写入已放行单元的事件（stored=2）
  PYTHONPATH="$SANDBOX" "$PY" -m memlog.cli once minimal-notes

  # 4. 重复运行：游标已推进且内容未变，无重复入库（stored=0）
  PYTHONPATH="$SANDBOX" "$PY" -m memlog.cli once minimal-notes

  # 5. 验证可检索（返回 JSON 命中列表）
  PYTHONPATH="$SANDBOX" "$PY" -m memlog.cli search --source minimal-notes "OPS-201"
)
```

> 正式将自己开发的插件放到 `plugins/<your-source>/` 并启用到后台常驻守护进程时，再额外执行 `.venv/bin/memlog source <your-source> on` 并重启/等待核心进程加载（详见第 4 节）。

---

## 2. 职责边界（核心 vs 插件作者）

写插件前先明确边界，避免重复造轮子或破坏核心约束。

### 2.1 memlog 核心负责什么

| 能力 | 核心行为 |
|---|---|
| 插件发现与进程管理 | 扫描 `plugins/*/manifest.toml`，按 `interval` / `timeout` 运行 `poll` 插件或守护 `stream` 插件；负责失败退避、超时查杀、`refresh_sources` 立即采集与日志落盘（`logs/<name>.log`） |
| 白名单与范围过滤 | 维护 `off` / `all` / `related` / `deny` 状态，生成 `<MEMLOG_VAULT>/memlog/白名单.md`、`<MEMLOG_HOME>/state/allow/<source>.json` 和 `<MEMLOG_HOME>/state/scope/<source>.json`；在内存拦截未放行和不符合 `related` 规则的事件，不写盘 |
| 存储、去重与索引 | 按 `(source, id)` 做 `upsert`，用 `content_hash` 去重、变更时递增 `version`；自动更新 FTS5、中文 bigram 和可选本地向量索引 |
| 敏感信息脱敏与引用提取 | 入库前用 `memlog/redact.py` 脱敏常见密钥/token/密码；用 `memlog/refs.py` 从正文和会话名提取已知项目前缀的 ticket 号 |
| 遗忘与保留期 | `memlog forget` 写入 tombstone 阻止旧数据回灌；若 manifest 声明 `retention_days`，每天自动清理过期原始事件 |
| 休眠感知与健康检查 | `WakeWatch` 检测 macOS 休眠与 DarkWake，对 `network = true` 的插件延迟联网重试并扣除休眠时长计算 `stale_after`；通过 `Health`、`status.json`、`memlog doctor` 汇总状态 |

### 2.2 插件作者必须实现什么

1. **规范目录与清单**：`plugins/<source-name>/manifest.toml` + 可执行入口（任意语言均可，Python 推荐 `["{python}", "-I", "plugin.py"]`）。
2. **纯 JSONL 输出**：`stdout` 每一行必须是合法 JSON 对象；日志、调试信息、traceback 全部写 `stderr`。
3. **先报会话/单元，再按白名单采集**：先输出 `conversation` 让用户能在白名单看到它；读取 `MEMLOG_ALLOW_FILE`（或 `MEMLOG_SCOPE_FILE`），**未放行单元绝不推进游标**，否则用户日后勾选时会漏掉历史。
4. **稳定唯一的 `id` 与带时区的 ISO-8601 `ts`**。
5. **幂等增量与游标管理**：同一数据重复跑不产生重复事件；出错时先输出 `error` 消息再以非零码退出，不要在失败路径假装成功。
6. **尊重隐私与隔离**：不直接读写 `memlog.db` 或核心私有表；不在磁盘明文保存未勾选会话内容或泄露凭据。

### 2.3 按场景可选实现什么

- **分块续采（`exit 75`、`v0.2.0+`）**：单轮完整采集数据量大或接近 `MEMLOG_TIMEOUT` 时，输出已完成事件和当前游标后以退出码 `75` 退出，核心会保存游标并在 30 秒后继续。
- **快速轮（`MEMLOG_QUICK=1`、`v0.2.0+`）**：响应未读/快速刷新请求，只做最小增量且**不输出 `cursor`**（不影响常规轮次进度）。
- **局部刷新与变化提示（`partial_refresh` / `hint`、`v0.3.0 待发布`）**：声明 `capabilities = ["partial_refresh"]` 后，核心可在收到变化提示时触发短超时局部轮（`MEMLOG_RUN_MODE=partial`、`MEMLOG_TARGETS=[...]`），只扫目标且已授权的单元，**绝不推进全局游标**；若插件或外部监听器能感知变更，也可上报 `type: "hint"` 或写提示文件（详见第 13 节）。
- **休息时间降频配置（`quiet_interval`、`v0.3.0 待发布`）**：自定义插件在用户休息时段内的完整轮间隔，或使用核心默认降频倍数。
- **多会话归属同一白名单单元（`conversation.unit`）**：例如 Jira 按项目前缀授权、录音按集合授权、会话按工作目录授权。
- **删除撤回（`type: "delete"`）**：源端内容被删除或重转写导致旧事件失效时撤回。
- **跨源身份映射（`type: "identity"`）**：提供 `actor_id`、`name`、`email`，核心只存邮箱哈希用于跨源合并。
- **自定义元数据（`type: "meta"`）**：将 JSON 写入 `state/meta/<plugin>/<key>.json`（`key` 仅允许 `[\w-]+`）。
- **排序微调（`extra.order_key`）**：同一秒内多条消息需要稳定前后文顺序时提供可比较字符串。
- **锚点上下文（`extra.context_of`）**：在 `related` 或 `mention_anywhere` 场景附带锚点前后文（核心会独立核验锚点真实性）。
- **联网与保留期声明**：`network = true`、`retention_days`、`permissions`、`sensors`。

### 2.4 当前明确不支持什么

以下能力在当前版本中**不存在或不对第三方插件开放**，切勿在插件中假设或依赖：

- **不支持未声明的推送协议或新增 `kind`**：`manifest.toml` 的 `kind` 仅支持 `"poll"` 和 `"stream"`；`v0.3.0` 的变化提示（`hint`）只用于触发已声明 `partial_refresh` 的 `poll` 局部轮，不会绕过白名单或替代完整轮。
- **不支持 `stream` 插件由核心持久化 `cursor`**：`StreamProcess` 启动时传 `MEMLOG_CURSOR=null`，也不会将 `handler.cursor` 写入 `cursors` 表；`stream` 插件如需状态需自行保存在 `MEMLOG_STATE_DIR/<source>/`。
- **不支持无时区时间**：`ts` 和 `ts_end` 缺少时区（如 `2026-10-20T09:00:00`）会被 `parse_event` 拒绝并计入 `invalid`。
- **不支持第三方插件在全新安装时自动启用**：`settings.adopt()` 仅默认启用内置 `BASE_SOURCES`（agent session 源），其他新发现插件首次都会写入 `disabled_sources`，必须由用户显式开启。
- **不支持第三方插件自动接入内置未读汇总与自动建人**：`memlog/unread.py` 的 `SOURCES` 仅内置 `slack` / `qqdb`；`memlog/people.py` 的 `AUTO_SOURCES`（自动建人）仅内置 `slack` / `jira`，`NICK_SOURCES`（昵称建议）仅内置 `qq` / `qqdb` / `wechat` / `murmur`。第三方插件仍可正常被 `search_memory`、`get_messages`、`get_day`、`get_person`（按显示名/actor_id 或手动 `link_person`）查询。
- **不支持跨源删除**：`delete` 消息只能删除当前插件自己 `source` 下的事件。
- **不支持绕过核心直接写库**：插件只能通过 stdout JSONL 向核心交付数据。

---

## 3. Manifest 规范（`manifest.toml`）

每个插件位于 `plugins/<name>/manifest.toml`，由 `memlog/plugin.py:load_manifest()` 解析：

```toml
name = "minimal-notes"
kind = "poll"
command = ["{python}", "-I", "plugin.py"]
interval = 900
timeout = 120
whitelist = "required"
stale_after = 3600
network = false

# 可选（v0.3.0 待发布扩展；v0.2.x 核心会安全忽略）
quiet_interval = 2700
capabilities = ["partial_refresh"]

[adaptive]
debounce_seconds = 2.0
max_debounce_seconds = 15.0
min_partial_interval = 10.0
max_partials_per_hour = 120
partial_timeout = 30
```

| 字段 | 类型 | 必填 | 默认值 | 引入版本 | 说明 |
|---|---|---|---|---|---|
| `name` | `str` | 是 | — | `v0.2.0` | 插件与数据源唯一标识，建议小写字母/数字/连字符，且与目录名一致；用作 SQLite `source` 字段 |
| `kind` | `"poll" \| "stream"` | 是 | — | `v0.2.0` | `poll` 按周期运行并退出；`stream` 常驻持续输出 JSONL |
| `command` | `list[str]` | 是 | — | `v0.2.0` | 启动命令；支持 `{python}`（替换为当前核心 Python 路径）和 `{repo}`（替换为仓库根目录）。Python 插件强烈建议加 `-I` 隔离模式 |
| `interval` | `int` | 否 | `900` | `v0.2.0` | `poll` 轮询间隔（秒） |
| `timeout` | `int` | 否 | `600` | `v0.2.0` | `poll` 单轮超时（秒），超时会被核心 `kill` 并记 `timeout` 错误；同时注入 `MEMLOG_TIMEOUT` |
| `whitelist` | `str` | 否 | `"none"` | `v0.2.0` | 历史兼容字段（核心已统一为三档白名单，所有来源默认 `pending` 不采）；建议对需用户勾选的源写 `"required"` 以表达语义 |
| `stale_after` | `int` | 否 | `1800` | `v0.2.0` | 健康检查陈旧阈值（秒）：`poll` 看 `last_ok`，`stream` 看 `last_heartbeat`，清醒期超过该值则告警并标红 |
| `permissions` | `list[str]` | 否 | `[]` | `v0.2.0` | 声明依赖的 macOS 权限（如 `["keychain"]`、`["accessibility"]`、`["screen-recording"]`），用于文档与运维核查 |
| `enabled` | `bool` | 否 | `true` | `v0.2.0` | 设为 `false` 时 `discover()` 直接忽略该插件，不会进入核心调度与状态列表 |
| `sensors` | `list[str]` | 否 | `[]` | `v0.2.0` | 依赖的独立 LaunchAgent 标签列表；暂停或停用该源时核心会一起 `bootout`，恢复时 `bootstrap` |
| `retention_days` | `int \| null` | 否 | `null` | `v0.2.0` | 原始事件保留天数；`null`（省略）表示永久保留，设正整数后核心每天自动清理 `ts < now - retention_days` 的事件 |
| `network` | `bool` | 否 | `false` | `v0.2.0` | 设为 `true` 表示需要联网；刚从休眠醒来且网络不通时，核心自动推迟该轮且不记失败；在 `v0.3.0` 中也决定 `[adaptive]` 默认防抖/配额档位 |
| `quiet_interval` | `int \| null` | 否 | `null` | `v0.3.0` | 休息时段内的完整轮间隔（秒，须为正整数，且实际取 `max(interval, quiet_interval)`）；省略时按 `min(interval * 3, max(interval, 3600))` 自动计算 |
| `capabilities` | `list[str]` | 否 | `[]` | `v0.3.0` | 可选能力声明；当前识别 `"partial_refresh"`（支持局部轮）与 `"change_hint"`（会输出变化提示）。未声明 `"partial_refresh"` 时核心不会对该源发起局部轮 |
| `[adaptive]` | `table` | 否 | `{}` | `v0.3.0` | 可选局部轮防抖、间隔、配额与超时参数，以及可选嵌套段 `[adaptive.watch]`（声明式本地文件变化探针，默认关闭）与 `[adaptive.probe]`（通用定时轻探测，默认关闭）；核心会自动做安全钳位（详见第 13.2 节） |

> **Python `-I` 注意事项**：使用 `["{python}", "-I", "plugin.py"]` 时，Python 不会自动把脚本所在目录加入 `sys.path`。如果插件拆分了同目录辅助模块，需在 `plugin.py` 开头显式把 `str(Path(__file__).resolve().parent)` 插入 `sys.path`。

---

## 4. 发现、启用与生命周期

1. **发现机制**：`discover()` 扫描 `plugins/` 下所有包含 `manifest.toml` 且 `enabled = true` 的子目录（按目录名排序）。放在 `docs/examples/` 等其他目录的插件不会被自动发现。
2. **默认停用保护**：核心启动、`memlog doctor` 或 `memlog source` 会调用 `settings.adopt()`。任何未在 `settings.json` 的 `known_sources` 中出现过的新插件（内置 `SESSION_SOURCES` 除外）都会被自动加入 `disabled_sources`，避免新增插件在用户未授权前就开始后台采集。
3. **启用与调试**：
   - 单次隔离调试（不改后台状态）：`.venv/bin/memlog once <name>`（仅支持 `poll` 插件；注意 `once` 会直接运行一次，不检查 `disabled_sources`，适合开发调试）。
   - 正式开启/停用：`.venv/bin/memlog source <name> on` / `off`（或在菜单栏切换开关）。
   - 新增插件后若后台守护进程已在运行，需重启 `com.memlog.daemon`（`launchctl kickstart -k gui/$(id -u)/com.memlog.daemon`）以重新 `discover()`。

---

## 5. 输入与输出协议

### 5.1 核心传给插件的输入

进程工作目录（`cwd`）固定为插件所在目录 `plugins/<name>/`。环境变量由 `memlog/plugin.py:plugin_env()` 构造：

| 环境变量 | 引入版本 | 说明 |
|---|---|---|
| `MEMLOG_CURSOR` | `v0.2.0` | 上一轮保存的游标 JSON 字符串；首次运行或 `stream` 插件为 `"null"` |
| `MEMLOG_STATE_DIR` | `v0.2.0` | 核心状态目录（`<MEMLOG_HOME>/state`）；插件如需私有缓存应放在 `$MEMLOG_STATE_DIR/<source>/` |
| `MEMLOG_ALLOW_FILE` | `v0.2.0` | 白名单放行单元 ID 列表 JSON 文件路径（如 `["standup", "dm-1"]`） |
| `MEMLOG_SCOPE_FILE` | `v0.2.0` | 白名单放行范围字典 JSON 文件路径（如 `{"standup": "all", "dm-1": "related"}`） |
| `MEMLOG_REPO` | `v0.2.0` | memlog 仓库/安装根目录路径 |
| `MEMLOG_TIMEOUT` | `v0.2.0` | 当前轮次生效的超时秒数字符串（完整轮为 `timeout`，快速轮上限 60s，局部轮为 `min(timeout, partial_timeout)`） |
| `MEMLOG_QUICK` | `v0.2.0` | 仅快速轮设置为 `"1"`（此时单轮超时上限为 `min(timeout, 60)` 秒）；其他轮次不会设置 |
| `MEMLOG_PROTOCOL_VERSION` | `v0.3.0 待发布` | 协议版本号，当前为 `"2"`；在 `v0.2.x` 核心上不存在 |
| `MEMLOG_RUN_MODE` | `v0.3.0 待发布` | 当前轮次模式：`"full"` \| `"partial"` \| `"quick"`；兼容 `v0.2.x` 时未设置即按 `"full"`（或看 `MEMLOG_QUICK=1`）处理 |
| `MEMLOG_TARGETS` | `v0.3.0 待发布` | 仅 `MEMLOG_RUN_MODE=partial` 时下发，JSON 字符串数组（如 `["standup"]`，最多 50 项）；为空数组 `[]` 时表示「全量放行单元轻量局部刷新」 |
| `MEMLOG_TRIGGER` | `v0.3.0 待发布` | 已清洗的短触发原因标签（如 `scheduled`、`manual`、`manual_quick`、`hint` 或自定义短标签，仅含 `[A-Za-z0-9_.:-]` 且 ≤48 字符） |
| `MEMLOG_QUIET_HOURS` | `v0.3.0 待发布` | 当前是否处于休息时间窗口：`"1"` 或 `"0"` |

若插件需要用户配置，可读取 `<MEMLOG_HOME>/config.toml` 中自己的 `[<source>]` 段（`<MEMLOG_HOME>` 可从 `Path(MEMLOG_STATE_DIR).parent` 获取），切勿修改 `settings.json`。

### 5.2 插件写给核心的输出（stdout JSONL）

每行一个 JSON 对象，非法 JSON、非对象或未知 `type` 会被核心丢弃并计入 `stats["invalid"]`。

| `type` | 必填字段 | 引入版本 | 语义 |
|---|---|---|---|
| `event` | `event`（对象） | `v0.2.0` | 上报一条事件；经过 `parse_event`、白名单/范围过滤、`redact` 后写入 `events` 表，并更新 `last_event` |
| `conversation` | `conversation`（含 `id`/`name`/`kind`，可选 `unit`） | `v0.2.0` | 向白名单注册采集单元；若单元已放行且 `conversation.id != unit.id`，同时记录具体子会话 |
| `delete` | `id`（字符串）或 `ids`（非空字符串列表） | `v0.2.0` | 撤回当前插件之前写入的事件（及其派生表、FTS、向量）；不写 tombstone，后续同 ID 可重新入库 |
| `cursor` | `value`（任意可 JSON 序列化值） | `v0.2.0` | 更新本轮游标；**仅在 `full` 轮以退出码 `0` 或 `75` 结束时落盘**（`quick` 和 `partial` 轮即使输出也会被核心忽略） |
| `heartbeat` | 无 | `v0.2.0` | 更新 `health.last_heartbeat`；`stream` 插件必须定期发送（间隔小于 `stale_after`），`poll` 源不可用但正常跳过时也可用 |
| `error` | `message`（字符串，截断 500 字） | `v0.2.0` | 记录最近错误到 `health.last_error` 与日志；退出非零前先发 `error`，避免状态里只剩 `exit 1` |
| `alert` | `key`、`message` | `v0.2.0` | 触发系统通知与 `alerts.jsonl`（同 key 1 小时冷却）；仅用于必须人工介入的事件（如登录失效、权限被拒） |
| `identity` | `actor_id`、`name`、`email` | `v0.2.0` | 上报账号与邮箱映射，核心只保存邮箱哈希到 `identities` 表 |
| `meta` | `key`（匹配 `^[\w-]+$`）、`value` | `v0.2.0` | 将 JSON 写入 `state/meta/<plugin>/<key>.json` |
| `hint` | 可选 `targets`（或 `conversations`）、`reason` | `v0.3.0 待发布` | 上报变化提示：`{"type":"hint","targets":["standup"],"reason":"fs_change"}`。`targets` 支持字符串列表或单个字符串（最多 50 项）；`reason` 会被清洗为短标签（绝不携带正文或路径） |

### 5.3 `event` 对象字段规范（`memlog/events.py:parse_event`）

```json
{
  "type": "event",
  "event": {
    "id": "note-1001",
    "conversation": {
      "id": "standup",
      "name": "Weekly Standup",
      "kind": "group",
      "unit": {"id": "standup", "name": "Weekly Standup", "kind": "group"}
    },
    "ts": "2026-10-20T09:00:00+08:00",
    "ts_end": "2026-10-20T09:00:12+08:00",
    "thread_id": "note-1001",
    "actor": {"id": "u-lin", "name": "Lin Mei", "is_me": false},
    "text": "Confirmed milestone OPS-201 schedule.",
    "capture": "file",
    "confidence": 1.0,
    "attachments": [{"type": "file", "path": "/path/to/note.md"}],
    "extra": {"order_key": "0001"}
  }
}
```

| 字段 | 必填 | 约束 |
|---|---|---|
| `id` | 是 | 非空字符串；同一 `source` 内全局唯一且跨轮稳定 |
| `conversation` | 是 | 必须包含非空字符串 `id`、`name`、`kind`；可选 `unit` 对象（同样需含 `id`/`name`/`kind`） |
| `ts` | 是 | 带时区的 ISO-8601 字符串（如 `+08:00` 或 `+00:00`/`Z`）；核心统一转存 UTC |
| `ts_end` | 否 | 若提供，同样必须是带时区的 ISO-8601 字符串 |
| `actor` | 否（建议提供） | `{"id": str, "name": str, "is_me": bool}`；`is_me` 决定 `related` 过滤与「我发的」查询 |
| `text` | 是 | 字符串（可为空串，但非字符串会报 `invalid`） |
| `thread_id` | 否 | 字符串；同主题/回复串共享同一个 `thread_id`，`related` 档会保留我参与过的整个 thread |
| `capture` | 否 | 默认 `"api"`；只能是 `"api"`、`"ax"`、`"ocr"`、`"asr"`、`"file"` 之一 |
| `confidence` | 否 | 默认 `1.0`；必须在 `[0.0, 1.0]` 区间 |
| `attachments` | 否 | JSON 数组，默认 `[]` |
| `extra` | 否 | JSON 对象，默认 `{}`；保留键：`order_key`（排序键）、`context_of`（锚点事件 ID） |

---

## 6. 稳定 ID、时间与排序

- **主键是 `(source, id)`**：优先使用源系统的不可变消息/记录 ID（如 Slack `<channel>:<ts>`、数据库主键、录音句子 ID）。严禁使用文件行号、分页序号或每次生成的随机 UUID，否则重放必重复。
- **时间必须带时区**：核心在入库前调用 `to_utc()` 统一转换为 UTC 字符串，因为检索的时间范围过滤依赖字典序比较。不带时区的时间会被直接拒绝。
- **同秒排序用 `extra.order_key`**：若同一会话同一秒内存在多条事件（如批量导入或客户端精确序号），设置可按字典序比较的 `extra.order_key`；前后文读取（`context.py`）使用索引 `coalesce(nullif(json_extract(extra, '$.order_key'), ''), ts), ts`。

---

## 7. 增量采集、游标与重放

1. **退出码与游标提交规则（`memlog/plugin.py:run_poll`）**：
   - `exit 0`：本轮成功，保存 `cursor`（若有输出），更新 `last_ok`（非快速轮）。
   - `exit 75`（`PARTIAL_EXIT`）：本轮完成一部分，保存 `cursor`，不更新 `last_ok`，核心 30 秒后自动续跑。
   - 其他非零退出码 / 超时被杀 / `sleep_interrupted`：**绝不保存 `cursor`**，下一轮从旧游标重试。
2. **复合游标避免漏数据**：若多条记录可能共享同一个 `updated_at`（如批量修改标题），游标必须用 `(updated_at, id)` 复合推进，并按 `(updated_at, id)` 升序遍历，才能在分批截断时无缝衔接。
3. **按单元维护游标，未放行绝不推进**：用户在白名单勾选某个新单元前，该单元的历史不能被跳过。将游标按 `unit_id` 拆分（或只更新已放行单元的游标），未放行单元保持原位。
4. **重放幂等**：即使游标丢失或手动回拨，只要 `id` 稳定且同一记录生成一致字段，核心会通过 `content_hash` 识别为 `unchanged`，不会产生重复行。
5. **快速轮（`MEMLOG_QUICK=1`）**：只采最轻量的最新状态，**不要输出 `cursor`**，让下一次完整轮继续按原游标执行。

---

## 8. 权限、白名单与记录范围

- **白名单三档 + 拉黑**：
  - `off`（`pending`）：不采；核心会在内存中丢弃该单元事件（`dropped`）。
  - `all`：该单元全部事件入库。
  - `related`：仅与用户相关的事件入库（私聊、`actor.is_me`、正文含 `@我的名字`、所在 `thread_id` 有我发言）。
  - `deny`（拉黑）：不采、不再提示，即使开了 `mention_anywhere_sources` 也不放行。
- **`kind` 与私聊判定**：默认 `dm` 和 `private` 视为私聊（`memlog/related.py:DM_KINDS`）；群聊/频道建议用 `group`、`public`、`channel` 等非私聊值，不要把私有群/私有频道写成 `private`，否则在 `related` 档会被当成私聊全部放行。
- **采集单元（`conversation.unit`）**：若源数据的授权粒度比单条会话更粗（如 Jira 项目包含多张票、目录包含多个文件），在 `conversation.unit` 填授权单元，在 `conversation` 填具体子会话。先发 `conversation` 注册单元，再按 `MEMLOG_ALLOW_FILE` 过滤。
- **锚点上下文（`extra.context_of`）**：若插件在 `related` 或 `mention_anywhere` 场景附带某条命中的前后文，可在上下文事件上设置 `extra.context_of = "<锚点事件 id>"`。核心会自行核对锚点是否在同一会话、已入库且确实与用户相关；锚点在同一批晚些时候出现时，核心会自动挂起并在本批 `finish()` 时复核。
- **权限与凭据**：需要 macOS 权限（Keychain、Accessibility、Screen Recording）时在 `manifest.toml` 的 `permissions` 字段声明，并在插件文档中写清首次授权方式；缓存的 token 文件必须设为 `0600` 权限并放在 `MEMLOG_STATE_DIR/<source>/`。

---

## 9. 去重、修改与删除

- **去重与编辑覆盖**：核心对 `[to_utc(ts), conv(不含 unit), actor, redacted_text, thread_id, attachments, extra]` 计算 SHA-256 作为 `content_hash`。完全一致返回 `unchanged`；源端编辑正文、补齐 OCR 或改会话名时，插件用**相同 `id`**重新输出事件，核心自动更新记录、递增 `version` 并刷新索引。
- **OCR 置信度保护**：当 `capture == "ocr"` 且新事件 `confidence` 低于旧记录、同时正文发生变化时，核心保留旧正文（避免更差的识别结果覆盖好结果）。
- **删除撤回**：源端删除消息或重转写导致旧 ID 失效时，输出 `{"type": "delete", "id": "..."}` 或 `{"type": "delete", "ids": [...]}`。
- **用户遗忘（`memlog forget`）**：用户执行 `forget` 后，核心会写入 `tombstones` 表；插件若再次上报命中 tombstone 范围的旧事件，核心会自动返回 `tombstoned` 并忽略，防止已遗忘数据回灌。

---

## 10. 隐私与安全边界

- **最小采集原则**：插件应在读取前先读 `MEMLOG_ALLOW_FILE` / `MEMLOG_SCOPE_FILE`，未放行的会话不要拉取或落盘；核心的 `dropped` / `filtered` 是兜底防线，不是鼓励插件全量拉取的理由。
- **脱敏**：核心入库时会自动对 PEM 私钥、JWT、AWS/GitHub/Slack/OpenAI/npm/Google key、URL 凭据、Bearer token、`api_key=/token=/secret=/password=` 做脱敏。插件自身仍应避免把凭据或原始敏感数据打印到 `stderr` 日志。
- **文件与缓存**：所有插件自有缓存放在 `MEMLOG_STATE_DIR/<source>/`，凭据类文件权限设为 `0600`；不要写入用户主目录或仓库源码目录。
- **公开与测试数据**：单测、示例和文档一律使用虚构人名、虚构频道名和虚构票号，禁止出现真实聊天记录、真实邮箱、真实工作区 ID 或本机路径。

---

## 11. 错误处理、限流与重试

- **总是先发 `error` 再退出**：遇到断网、限流、认证失败或文件损坏时，先向 stdout 输出 `{"type": "error", "message": "可读原因"}`，再以非零码退出（日志详情写 stderr）。核心会保留该错误原因并展示在 `memlog status`、`memlog doctor` 和菜单栏。
- **谨慎使用 `alert`**：`alert` 会弹系统通知（同 `key` 冷却 1 小时），只用于需要用户介入的问题（例如 token 失效需重新登录），不要对临时网络抖动发 `alert`。
- **核心重试与退避策略**：
  - `poll` 完整轮失败或超时：按 `1、2、4、8…` 分钟指数退避重试，上限为**当前生效间隔**（`v0.2.0` 为 `manifest.interval`；`v0.3.0` 开启休息时间后上限自动随 `effective_interval` 扩展到 `quiet_interval`）。
  - `poll` 完整轮返回 `exit 75`（分块续采）：30 秒后自动续跑，不计入连续失败退避。
  - `poll` 局部轮（`v0.3.0`）失败或超时：**不影响完整轮的排程、`poll_failures`、`last_ok` 或 `last_error`**；局部轮连续失败 3 次（`PARTIAL_CIRCUIT_LIMIT = 3`，`sleep_interrupted` 和 `killed` 不计入）后自动触发熔断（`circuit_open`），之后忽略提示回退到完整轮，直到下一次完整轮成功自动解除熔断。
  - `stream` 异常退出：稳定运行超过 10 分钟重置计数，否则按 `min(5 * 2^failures, 300)` 秒退避重启；10 分钟内重启 5 次触发崩溃告警。
- **限流与节流**：调用外部 API 时应做串行节流并遵守 `Retry-After`；不要开大量并发线程硬撞限流。单轮接近 `MEMLOG_TIMEOUT`（建议预留 5～30 秒余量）时，立即输出当前游标并以 `exit 75` 优雅收尾。

---

## 12. 性能与后台运行约束

- **后台 QoS 限速**：`com.memlog.daemon` 由 launchd 以 `ProcessType=Background` 启动，定时轮次运行在低优先级能效核且磁盘 I/O 限速（实测可能比前台慢 5～8 倍）；仅 `refresh_sources` / 快速轮会由核心通过 `taskpolicy` 提速到前台策略。
- **设计建议**：
  - 控制单轮工作量（设置合理的批量上限 `BATCH`），超量就 `exit 75` 分块完成，不要拖满 `timeout` 被强杀。
  - 优先增量读取，避免每轮全量扫大文件或全量翻页。
  - 本地 SQLite 源请以只读 URI（`file:<path>?mode=ro`）打开，必要时使用合理 `timeout`，避免与源 App 争锁。

---

## 13. 休眠恢复与自适应调度

### 13.1 休眠与唤醒恢复（`v0.2.0` 已发布）

- **联网插件务必声明 `network = true`**：macOS 合盖期间可能周期性 DarkWake，此时网络通常不可用。声明 `network = true` 后，核心在唤醒宽限期（20 分钟）内会先探测网络，离线时直接推迟该轮（包含完整轮和局部轮），不记失败、不污染故障状态。
- **唤醒错峰与并发上限**：核心醒来后会按「本地源优先、联网源在后」每隔 15 秒错峰排程，并限制唤醒窗口内最多 2 个自动 `poll` 并发。
- **休眠打断**：若一轮 `poll` 在途时系统真实休眠导致异常中止，核心识别为 `sleep_interrupted`，不推进游标、不记 `last_error`，15 秒后快速重跑。
- **`stale_after` 设置**：应明显大于 `interval + timeout`（常见设置如 `interval = 900` 配 `stale_after = 3600`），避免正常长轮次触发误报。核心计算陈旧度时会自动扣除真实休眠时长。

### 13.2 变化提示、局部轮与 `[adaptive]` 策略（`v0.3.0`）

`v0.3.0` 在不改变旧插件协议的前提下，引入可选的「变化提示 → 防抖合并 → 局部刷新」路径（`memlog/adaptive.py`、`memlog/local_watch.py`）：

1. **声明能力**：在 `manifest.toml` 中添加 `capabilities = ["partial_refresh"]`（若插件自身会在 stdout 输出提示，可同时写 `"change_hint"`）。**未声明 `partial_refresh` 的插件收到提示时会被核心安全忽略（记为 `unsupported_partial`），继续按完整轮采集。**
2. **四种变化提示来源（均复用核心调度，无需独立后台服务）**：
   - **stdout JSONL**：`{"type": "hint", "targets": ["standup"], "reason": "fs_change"}`（`targets` 也兼容 `conversations` 字段名或单个字符串）。
   - **外部提示文件**（供独立监听脚本/传感器调用 `memlog.refresh.hint(source, targets=[...], reason="...")`）：原子写入 `state/refresh/hints/<source>.<id>.hint.json` 并复用 `SIGUSR1` 立即唤醒核心，不阻塞调用方。
   - **核心托管声明式本地文件监听（`[adaptive.watch]`，默认关闭）**：由 `Supervisor.tick()` 内的 `LocalWatchManager` 对声明的少量相对路径做 `os.stat()`，**绝不导入插件代码、不扫描全目录、不按每次写入直接拉起插件**。适用于有固定本地数据库/日志文件且游标里保存了根目录的本地源（如 `qqdb`）。
   - **核心托管定时轻探测（`[adaptive.probe]`，默认关闭）**：由 `Supervisor.tick()` 内的 `PeriodicProbeScheduler` 按低频间隔向 `HintCoordinator` 投递 `reason="periodic_probe"` 提示。适用于无本地文件变更信号、但远端 API 提供低成本变更探测接口（如 `users.counts`）的联网源（当前内置源仅 `slack` 显式开启；`jira`、agent session、`murmur` 等未开启）。
   - **脱敏约束**：`targets` 最多保留 50 个非空单元 ID；`reason` 会被清洗为 `[A-Za-z0-9_.:-]` 且 ≤48 字符的短标签，**绝不要把消息正文或本地文件路径放进 `reason`**。
3. **`[adaptive]` 参数、默认值与核心安全钳位**：

| 参数 | 本地源默认 (`network=false`) | 联网源默认 (`network=true`) | 核心钳位范围 | 含义 |
|---|---|---|---|---|
| `debounce_seconds` | `2.0` | `5.0` | `[0.5, 60.0]` | 距最后一条提示满该秒数后触发合并局部轮 |
| `max_debounce_seconds` | `15.0` | `15.0` | `[debounce, 120.0]` | 持续有新提示时距第一条提示的最长等待，防饿死 |
| `min_partial_interval` | `10.0` | `30.0` | `[1.0, 600.0]` | 两次局部轮之间的最小冷却间隔（秒） |
| `max_partials_per_hour` | `120` | `60` | `[1, 600]` | 滚动 1 小时内最多允许的局部轮次数 |
| `partial_timeout` | `60` | `60` | `[5, min(timeout, 300)]` | 局部轮单轮超时上限（秒） |

4. **`[adaptive.watch]` 声明式本地文件变化探针（可选，默认关闭）**：

```toml
[adaptive.watch]
cursor_root = "account"                        # 游标 JSON 中的根目录字段名（字符串）
files = ["nt_db/nt_msg.db", "nt_db/nt_msg.db-wal"]  # 仅 stat 这些安全相对路径（最多 8 个，禁止绝对路径或 ..）
poll_interval = 2.0                            # 探测间隔秒数（钳位 [0.5, 60.0]；休息时段自动 ×3）
noise_cooldown = 2.0                           # 仅主文件 mtime 轻触但大小与辅助文件未变时的冷却秒数（钳位 [0.0, 60.0]）
require_allow = true                           # 默认 true：allow/<source>.json 为空时零开销跳过
```

   - **适用条件与边界**：仅当插件同时声明 `capabilities = ["partial_refresh"]` 且已完成首轮完整轮（游标存在且包含 `cursor_root`）时生效；重启后若游标带同长度 `sig` 数组，核心会直接复用为基线以发现停机期间的变化。暂停、停用、休眠唤醒宽限期、白名单为空（`require_allow=true`）或局部轮已熔断时均不探测；遇到 `PermissionError` / `OSError` 自动按 `15s → 30s → … → 300s` 指数退避并记 `fallback="watch_permission_denied"`，权限恢复或完整轮成功后自动清零。

5. **`[adaptive.probe]` 可选定时轻探测（可选，默认关闭）**：

```toml
[adaptive.probe]
enabled = true          # 默认 false；必须显式设为 true 才启用
interval = 90           # 探测间隔秒数（钳位 [30.0, 600.0]，建议 60–120）
pause_in_quiet = true   # 默认 true：休息时段停止定时热轮，仅保留完整轮兜底
require_cursor = true   # 默认 true：冷启动尚无游标时不触发探测
```

   - **适用条件与边界**：必须同时声明 `capabilities = ["partial_refresh"]` 且 `enabled = true`；完整轮临近到期（`<= min(15s, interval * 0.25)`）时不发探测（绝不挤占完整轮）；完整轮失败退避期、休眠刚醒/离线、暂停、停用或局部轮熔断时一律不触发；每次探测产出标准提示并进入 `HintCoordinator` 统一防抖、最小间隔与小时预算限制。插件侧遇到远端 `429` 限流时应立即进入冷却并放弃当轮局部刷新，由完整轮兜底。

6. **资源保护、授权边界与退化兜底**：
   - **每源单活 + 全局并发上限**：同一来源上一轮未结束绝不并发拉起；全局同时最多运行 `MAX_CONCURRENT_PARTIALS = 2` 个局部轮；后台提示触发的局部轮保持后台 QoS（只有手动刷新 `refresh_sources` 或 `quick` 轮切前台）。
   - **严格受原授权白名单与撤销授权约束**：`MEMLOG_TARGETS` 只是缩小扫描范围的提示，**绝不能绕过白名单或 `deny` 拉黑**。插件应取 `allowed_units ∩ MEMLOG_TARGETS`；核心 `Handler` 也会按原白名单与 `all`/`related` 范围复核每条入库事件。若插件维护延后补写队列（如延后 OCR），**只应持久化不可逆哈希指纹与内部 ID（不落明文会话名或正文），并在每次运行前按当前 `MEMLOG_ALLOW_FILE` 清理已撤销授权的条目**。
   - **手动刷新与暂停优先**：手动 `refresh_sources` 不受休息时间或局部预算限制；用户执行 `memlog pause` 时会清空积压提示、重置本地监听与探测状态并停止所有采集（优先级高于休息时间与提示）。
   - **完整轮兜底与熔断**：完整轮启动时自动清理此前已合并的提示；局部轮连续失败 3 次后触发熔断（`circuit_open`），自动退化为仅跑完整轮，直到下一次完整轮成功自动解除熔断。
   - **脱敏指标**：核心将每轮模式、触发原因、耗时、排队等待、新入库延迟分位数与计数写入 `state/metrics/adaptive.jsonl`（最多保留 2000 行），不含任何消息正文、路径或会话名。

### 13.3 休息时段降频（`v0.3.0`）

- **用户配置**：在菜单栏齿轮菜单「休息时间降频」直接开关并设置起止时间，或在 `settings.json` / `memlog setting` CLI 中配置 `quiet_hours_enabled`（默认 `false`）、`quiet_hours_start`（默认 `"22:00"`）、`quiet_hours_end`（默认 `"08:00"`）或复合键 `quiet_hours`（如 `22:00-08:00`）。按本机时区 `[start, end)` 左闭右开判断，支持跨午夜窗口，起止相同会被拒绝，保存不覆盖其他偏好。
- **降频不停止**：进入休息时段后，完整轮间隔拉长为 `quiet_interval`（未配置时默认 `min(interval * 3, max(interval, 3600))`），局部轮预算同步收紧（最小间隔 ×3、每小时配额 ÷3 且至少为 1），`[adaptive.probe]` 在 `pause_in_quiet = true` 时暂停热轮，并向插件注入 `MEMLOG_QUIET_HOURS="1"`。
- **健康阈值同步放宽与出窗恢复**：休息时段内及离开/中途关闭休息时段后的一个正常周期过渡期内，`effective_stale_after` 自动放宽至 `max(stale_after, quiet_interval * 2)`，避免降频触发误报（真实持续故障照常报警）；离开或中途关闭休息时段时，核心按正常周期收回被拉长的 `next_poll`（已超正常周期的立即补采），避免出窗后白等。`stream` 插件不走 `poll` 降频。

### 13.4 局部轮（`MEMLOG_RUN_MODE=partial`）与分块续采（`exit 75`）对比

两者名字都带 "partial"，但语义完全不同，切勿混用：

| 维度 | 局部轮（`MEMLOG_RUN_MODE=partial`，`v0.3.0`） | 分块续采（`exit 75` / `PARTIAL_EXIT`，`v0.2.0`） |
|---|---|---|
| 触发原因 | 收到变化提示（`hint`），想低延迟补采少数变动单元 | 完整轮数据量太大或接近 `MEMLOG_TIMEOUT`，一轮跑不完 |
| 扫描范围 | 仅 `MEMLOG_TARGETS ∩ allowed_units`（空列表时轻量扫放行单元） | 全部已放行单元，按游标顺序分段推进 |
| 全局游标 | **严禁推进**（核心直接忽略局部轮输出的 `cursor`） | **必须保存**当前已完成位置的 `cursor`，下轮接着做 |
| `last_ok` / `last_error` | 不写 `last_ok`，不覆盖完整轮 `last_error` | 不写 `last_ok`；记一条阶段进度提示（无真实错误时不触发误报） |
| 后续排程 | 不延后完整轮；连续失败 3 次熔断回退完整轮 | 核心 30 秒后自动续跑下一块完整轮，不计入失败退避 |
| 超时与 QoS | `min(timeout, partial_timeout)`，后台 QoS | `timeout`（`MEMLOG_TIMEOUT`），常规后台 / 手动刷新前台 |

> 实战规则：如果插件处在 `MEMLOG_RUN_MODE=partial`，**不要输出 `cursor`，也不要用 `exit 75` 试图续采全局进度**；把全局游标推进留给 `MEMLOG_RUN_MODE=full`。

---

## 14. 测试与验收

### 14.1 隔离测试原则

- 所有测试必须使用 `tmp_path` + `monkeypatch` 覆盖 `MEMLOG_HOME` 与 `MEMLOG_VAULT`（可直接使用 `tests/conftest.py` 中的 `memlog_env` fixture），并将 `MEMLOG_OLLAMA_URL=http://127.0.0.1:9` 验证无 Ollama 时的关键词检索路径。
- 禁止访问真实网络、真实数据库、真实账号、真实 LaunchAgent 或用户主目录。
- 局部轮（`v0.3.0`）不在 CLI 暴露单独子命令；开发验收时请按 Python 内部接口调用：`load_manifest(plugin_dir)`（参数是**插件目录路径**，不是 `manifest.toml` 文件）、`store = Store()`、`wl = Whitelist(store)`、`run_poll(m, store, wl, partial=True, targets=[...], trigger="fs_change")`，再紧接一轮完整 `run_poll(m, store, wl)` 断言游标只在完整轮推进且无重复入库。可直接复制执行的隔离验收命令见 [`docs/examples/minimal-plugin/README.md`](examples/minimal-plugin/README.md#局部轮隔离验收v030-待发布扩展)。
- 参考本仓库隔离契约测试：[`tests/test_plugin_author_example.py`](../tests/test_plugin_author_example.py)。

### 14.2 端到端契约验收勾选表

发布或提交任何第三方插件前，逐项核对：

- [ ] **Manifest 合规**：`load_manifest()` 可解析；`name` 唯一；`kind` 为 `poll` 或 `stream`；联网插件已设 `network = true`；`stale_after > interval`。
- [ ] **stdout 纯净**：仅输出合法 JSONL，`stats["invalid"] == 0`；诊断日志全部走 `stderr`。
- [ ] **默认不泄露**：未放行单元只上报 `conversation`，不写入事件（`stored == 0`），且**不推进该单元游标**。
- [ ] **放行后完整补采**：将单元设为 `all` 后再运行，历史事件全部入库且可被 `memlog search` 命中。
- [ ] **可重复运行无重复**：连续运行同一数据源，第二轮 `stored == 0`、事件总数不变。
- [ ] **范围过滤生效**：单元设为 `related` 时，非私聊且与用户无关的消息被过滤（`filtered > 0`），我发的/提及我的/同 thread 消息保留。
- [ ] **更新与删除**：相同 `id` 内容变更时覆盖更新并递增 `version`；`delete` 消息能撤回已入库事件。
- [ ] **分块与快速轮**：大批量或超时预算触发 `exit 75` 时保存游标并可续采；`MEMLOG_QUICK=1` 不推进游标。
- [ ] **局部轮与兼容（若声明 `partial_refresh`，`v0.3.0`）**：`MEMLOG_RUN_MODE=partial` 仅扫 `MEMLOG_TARGETS ∩ allowed_units`、绝不推进全局游标、绝不绕过未放行/拉黑单元；未设置 `MEMLOG_RUN_MODE` 时按 `full` 正常兼容 `v0.2.x`。
- [ ] **错误语义清晰**：源缺失/不可读时输出 `type: "error"` 并以非零退出，且不推进游标。
- [ ] **无副作用与隐私合规**：测试全程离线、虚构数据、隔离 `MEMLOG_HOME` / `MEMLOG_VAULT`，不触碰真实环境。

---

## 15. 升级兼容与分发

- **自定义插件目录受 OSS 更新器保护**：在官方 Release 发行包安装中，`plugins/<custom>/` 不在 `update-manifest.json` 的 `builtin_plugins` 清单内。执行 `memlog update` 一键升级时，核心会自动保留 `plugins/<custom>/` 目录、用户数据库（`MEMLOG_HOME`）和白名单（`MEMLOG_VAULT`）。
- **切勿修改内置插件目录**：修改官方 `builtin_plugins` 或其他受管文件会被一键更新器识别为本地改动并阻断升级；第三方插件请始终放在独立的 `plugins/<custom>/` 目录，且不要与官方内置插件重名。
- **旧插件与跨版本双向兼容**：
  - **`v0.2.x` 旧插件运行在 `v0.3.0` 核心上**：无需任何修改。未声明 `capabilities = ["partial_refresh"]` 时，核心照常按完整轮调度，并在收到提示时安全跳过（`unsupported_partial`）；旧插件可忽略新增的 `MEMLOG_PROTOCOL_VERSION` / `MEMLOG_RUN_MODE` / `MEMLOG_QUIET_HOURS` 等环境变量。
  - **带 `v0.3.0` 可选字段的新插件运行在 `v0.2.x` 核心上**：`v0.2.x` 的 `load_manifest()` 会忽略未知键（`quiet_interval`、`capabilities`、`[adaptive]`）；插件代码只要将缺失的 `MEMLOG_RUN_MODE` 默认按 `"full"`（或看 `MEMLOG_QUICK=1`）处理，即可无缝兼容已发布的 `v0.2.x` 核心。
- **游标向前兼容**：建议在游标对象中带上 `"version": 1` 字段，升级插件时若遇到旧格式游标能安全迁移或降级，避免崩溃或重复全量拉取。
- **参考实现（L1 内置 + L2 社区蓝图）**：
  - 本地数据库增量 + 删除撤回 + 统一单元：`plugins/murmur/`（L1 内置）
  - 项目级单元 + `identity` + `meta` + `retention_days`：`plugins/jira/`（L1 内置）
  - 本地文件偏移增量：`plugins/claude-session/`（L1 内置）
  - 联网 API + 限流 + 分块 `exit 75` + `MEMLOG_QUICK` + `context_of`：`recipes/slack/`（L2 社区蓝图）
  - 本地加密库 + `[adaptive.watch]` WAL 监听：`recipes/qqdb/`（L2 社区蓝图）
  - 轻量本地 Markdown 笔记采集：`recipes/markdown-notes/`（L2 社区蓝图）
- **贡献新蓝图到 `recipes/`**：不必写跨全平台的万能插件。只要把跑通的插件脱敏（去掉真实人名、频道、工作区 ID、本机路径与凭据），整理成 `recipes/<name>/RECIPE.md`（写清适用平台、接入思路、参考代码、避坑清单与 `once` / `doctor` 验收步骤）提交 PR，就能让其他用户的 Agent 直接按本机环境安装适配。
