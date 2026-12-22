# memlog

[English](README.en.md) | 中文

把工作里的聊天、会议录音、工单和 agent 会话汇总到本机 SQLite，通过 MCP 和 hook 交给 Claude Code、Cursor、Codex 这类编程 agent，让它们能按「人、事、ticket、某一天」直接查到原文。

> 「Dana 上次在 Slack 说的那件事是什么？」「PRJ-104 当时为什么这么定？」「今天会里定的结论是什么？」「我有哪些消息还没读？」
> 这些问题 agent 自己答不了，因为答案散在聊天记录和会议讨论里。memlog 把它们变成 agent 随时可查、带出处的本地记忆。

**只支持 macOS**（后台任务用 launchd，凭据存在钥匙串）。

## 为什么用 memlog

- **采集和检索零 token 消耗**：后台采集、索引和本地向量检索全部在本机完成，memlog 自己不调用任何云端大模型，没有后台总结和持续的 token 开销；只在你真正向 agent 提问时，把查到的原文交给当前 agent 处理。
- **数据默认留在本机**：所有记录存在本机 SQLite，语义检索走本地 [Ollama](https://ollama.com)（`bge-m3`），不装 Ollama 也能用纯关键词检索。
- **插件化，容易自己扩展数据源**：每个数据源就是一个 `plugins/<名字>/manifest.toml` + 输出 JSON 行的脚本。你可以直接让你的编程 agent 按这套协议接入公司内部工具、邮件、笔记或其他聊天源，不用改核心代码。
- **不只搜关键词，按人的工作习惯查**：支持按人查最近所有对话、按会话读时间段原文、按天看概览、按 ticket 自动注入上下文、查 Slack 未读，每条结果都带 `来源 · 会话 · 发送人 · 时间`。
- **白名单可控**：默认只采别人 @你 的消息，其他频道 / 私聊都在白名单里勾选后才入库，随时可以暂停采集或彻底删掉某段历史。

## 它做什么

| 部分 | 作用 |
|---|---|
| **多源采集** | 后台定时运行启用的插件，全部写入本机 SQLite。内置 `claude-session` 和 `cursor-session`（全新安装默认开启，采集 Claude Code 与 Cursor 会话）、`slack`（按需开启，支持多 workspace）、`jira`、`qqdb`（可选、风险自负）、`murmur`（可选，接会议录音逐字稿和整理稿）。 |
| **混合检索** | 关键词 + 本地向量（可选 Ollama `bge-m3`）混合检索，每条结果带出处：`来源 · 会话 · 发送人 · 时间`。 |
| **MCP 工具** | 提供 `search_memory`、`get_person`、`get_messages`、`get_day`、`get_topic`、`get_ticket`、`get_todo`、`get_unread`、`get_context`、`list_conversations`、`refresh_sources`、`link_person` 等。 |
| **主动注入（hook）** | 在 agent 里提到 ticket 号时，自动把相关聊天原文塞进上下文（在 `config.toml` 配 `[refs] prefixes`，或启用 Jira）。 |
| **一键接进 agent** | `memlog install` 一条命令给本机的 Claude Code、Cursor、Codex 注册 MCP 和 hook，`memlog uninstall` 撤掉。 |
| **菜单栏与白名单** | 原生菜单栏主面板查看各来源健康状态、启用开关、异常重试、一键暂停 / 恢复和异常通知，支持顶部快搜与按源进入行内记录范围选择（全部 / 与我相关 / 不记录 / 完全不记录、@我例外）；白名单同时同步为 `~/memlog-vault/memlog/白名单.md`。 |

## 常见用法

装好并接进 agent 后，直接用自然语言问你的 agent 即可，不用背工具名：

- **查某人说过的话**：`"Dana 最近在 Slack 上跟我聊了什么？"`（agent 会调 `get_person` / `get_messages` 读原文，不靠猜关键词）
- **追溯一个需求或决策**：`"PRJ-104 当时为什么决定这样做？把相关讨论列出来"`（hook 自动注入 + `get_topic` / `search_memory`）
- **看某天发生了什么 / 写日报周报**：`"帮我整理昨天所有渠道里我参与的讨论和结论"`（`get_day`）
- **查还没读或待回复的消息**：`"我现在有哪些未读消息？有没有需要我回复的？"`（`get_unread` / `get_todo`）
- **拉最新消息再查**：`"刷新一下 Slack，看看刚才大家在讨论什么"`（`refresh_sources`）
- **配合 [Murmur](https://github.com/HenryChen-CT/murmur) 查会议讨论**：`"把今天评审会录音里定的结论整理出来，对照一下 ticket 描述"`

## 架构与扩展数据源

![memlog 架构图](docs/diagrams/architecture.svg)

后台核心进程按间隔启动各个插件，读取它们输出的 JSON 行；每条消息先经过白名单，放行的才写入本机 SQLite。agent 侧通过 stdio MCP 服务直接读这个库；hook 在你提到 ticket 号时把相关原文注入上下文。整条链路都在本机运行，memlog 自身不调用任何云端大模型。

### 接入自己的数据源（插件机制）

所有内置来源都遵循同一个插件协议：

```text
plugins/<source-name>/
├── manifest.toml   # 声明名称、轮询间隔、超时、白名单策略等
└── plugin.py       # 任意可执行脚本，向 stdout 输出 JSON 行（事件 / 游标 / 删除）
```

- **插件作者权威指南**：完整协议、白名单与游标约束、休眠与重试规范、验收勾选表见 [`docs/plugin-author-guide.md`](docs/plugin-author-guide.md)。
- **最小可运行示例**：[`docs/examples/minimal-plugin/`](docs/examples/minimal-plugin/)（默认不自动启用，采用隔离临时副本验证，含契约测试 `tests/test_plugin_author_example.py`）。
- **给编程 Agent 用的 Skill**：[`docs/skills/memlog-plugin-author/SKILL.md`](docs/skills/memlog-plugin-author/SKILL.md)（按权威指南询问必要信息、实现并验收；Agent 可直接读取该路径，也可按需手工复制到 `.claude/skills/memlog-plugin-author/SKILL.md`，`.claude/` 不纳入 memlog 更新管理）。

你可以直接对编程 agent 说：

> 读一下 `docs/skills/memlog-plugin-author/SKILL.md` 和 `docs/plugin-author-guide.md`，帮我写一个 memlog 插件接入 `<你的数据源>`，并按指南验收勾选表完成隔离测试。

## 数据去哪了

- **全部留在本机**：数据库在 `~/Library/Application Support/memlog/`，白名单等本地 Markdown 文件在 `~/memlog-vault/`（可用环境变量 `MEMLOG_HOME`、`MEMLOG_VAULT` 修改）。`~/memlog-vault/` 就是普通文件夹，用任意文本或 Markdown 编辑器直接读写即可，不依赖任何特定笔记软件。
- **语义检索本地跑**：通过本机 [Ollama](https://ollama.com) 跑 `bge-m3`，不出本机；不装 Ollama 自动退回关键词检索。
- **不调云端大模型**：没有后台自动总结或分类；归纳、总结由你正在用的 agent 在你提问时按原文现做。agent 通过 MCP 读到的原文会随当前对话发给该 agent 使用的模型。

## 关于 Slack 的登录方式（请读）

Slack 插件**读取 Slack 桌面端本地保存的登录 cookie**（从钥匙串取解密密钥），用它换取会话 token 调 Slack API。这样不需要在 workspace 里安装 Slack App，但：

- 这**不是 Slack 官方支持的接入方式**，Slack 随时可能改变机制导致失效；
- cookie 只在内存里使用；换到的 token 缓存在 `state/slack/tokens.json`（权限 `0600`）。

只想采集部分 workspace：在 `config.toml` 里配置 `[slack] workspaces = ["名字或 team id 或域名"]`。

## 安装

### 方式一：官方发行包安装（推荐，支持一键更新）

从 [GitHub Releases](https://github.com/HenryChen-CT/memlog/releases) 下载最新的 `memlog-<version>.tar.gz`（内含可信清单 `update-manifest.json`）并校验 `SHA256SUMS.txt` 后，解压到一个**新的独立目录**（不要覆盖已有安装目录）：

```bash
tar -xzf memlog-<version>.tar.gz && cd memlog-<version>
```

> **边界说明**：若尚未发布对应 Release，或你需要本地二次开发，请使用下方源码 `git clone` 方式；`git` 检出目录不支持一键自动升级（会明确拦截，避免工作树变脏），请用 `git pull` 更新。

解压完成后，既可以让 agent 帮你装，也可以手动执行：

#### 让 agent 帮你装（推荐）

1. 在解压后的发行包目录（或源码目录）里打开 Claude Code、Cursor 或 Codex。
2. 对它说：

   > 这个目录是 memlog。读一下 `AGENTS.md`，帮我把它装到我这台 Mac 上。

3. 它会读 [AGENTS.md](AGENTS.md)，照 [AGENT_INSTALL.md](AGENT_INSTALL.md) 一步步执行并自检；接线由 `memlog install` 完成，不手改你的配置文件。需要你本人操作的步骤（钥匙串点「始终允许」、选频道与回填范围、Codex 确认 hook）会停下来等你。

![让 agent 安装 memlog 的流程](docs/diagrams/install.svg)

上面一行是 agent 自动执行的步骤，下面一行是需要你本人确认的地方。

#### 手动安装

```bash
# 官方发行包（支持后续一键更新）：先解压 memlog-<version>.tar.gz 并 cd 进入
# 若暂无 Release 或需要源码开发：git clone https://github.com/HenryChen-CT/memlog.git && cd memlog
python3.12 -m venv .venv && .venv/bin/pip install -e .
zsh sensors/build.sh keychain menubar                 # 编译钥匙串读取器和菜单栏
.venv/bin/memlog source slack on                      # 启用 Slack 来源（全新安装默认只开 agent 会话：claude-session / cursor-session）
.venv/bin/memlog once slack                           # 第一次读 Slack：钥匙串弹窗点「始终允许」
.venv/bin/memlog install-launchd                      # 后台运行核心和菜单栏
.venv/bin/memlog install                              # 接进本机的 Claude Code / Cursor / Codex（MCP + hook）
```

装好后等一两分钟，在菜单栏面板点击对应来源（或编辑 `~/memlog-vault/memlog/白名单.md`）选择要记录的频道，最后运行 `.venv/bin/memlog doctor`，没有 ❌ 即安装完成。历史回填、排错以及 Jira / Ollama / Murmur / deja 等可选项见 [AGENT_INSTALL.md](AGENT_INSTALL.md)。

### 从旧版或 git 源码安全迁移到发行包（不覆盖旧目录）

如果你之前是通过 `git clone` 或旧版无清单目录安装的，切勿把新发行包直接覆盖解压到旧目录：

1. 将官方 `memlog-<version>.tar.gz` 解压到**新的独立目录**，备份你在旧目录里的自定义插件（`plugins/<custom>/`）并按需拷入新目录。
2. 在新目录执行 `.venv` 安装、`sensors/build.sh keychain menubar`、`.venv/bin/memlog install-launchd` 与 `.venv/bin/memlog install`（你的聊天数据库与配置都在 `~/Library/Application Support/memlog` 和 `~/memlog-vault`，会自动保留）。
3. 运行 `.venv/bin/memlog doctor` 确认全绿后，旧目录可保留作备份或自行清理；之后即可通过菜单栏齿轮「检查更新」或 `.venv/bin/memlog update` 一键升级。

## 常用命令

`memlog` 默认不装进 PATH：在仓库目录里用 `.venv/bin/memlog`，或先 `source .venv/bin/activate`。

| 命令 | 作用 |
|---|---|
| `memlog doctor` | 一次检查采集、检索、各 agent 的接线是否正常 |
| `memlog install` / `memlog uninstall` | 把 memlog 接进 / 撤出 Claude Code、Cursor、Codex |
| `memlog status` | 查看各来源最近一次成功 / 失败 |
| `memlog source <name> on\|off` | 启用 / 停用某个数据源插件 |
| `memlog once <name>` | 立刻采一轮指定来源（如 `memlog once slack`） |
| `memlog unread` | 列出还没读的消息（和 MCP 的 `get_unread` 一样） |
| `memlog person slack U123` | 某个账号是谁：已确认的人和他在各来源的全部账号（JSON，给别的程序用） |
| `memlog refs` / `events` / `conversations` / `read-state` / `refresh` | 认 ticket 号、按条件取消息、列会话、已读位置、马上采一轮（JSON，给别的程序用，见 `memlog/feed.py`） |
| `memlog usage` | 查看 MCP 调用次数、搜空比例、hook 注入统计 |
| `memlog pause 1h` / `memlog resume` | 暂停 / 恢复全部采集 |
| `memlog update check` / `apply` / `rollback` / `notice` | 检查、执行、回滚官方公开版一键更新或查看/关闭跨进程更新结果（先备份、默认保护本地定制；菜单栏齿轮「检查更新」会打开独立原生更新面板展示实时阶段与结果） |
| `memlog forget …` | 彻底删除某个来源 / 会话 / 时间段的数据 |

## 可选来源与配套工具

- **Jira**：在 `config.toml` 配置 `[jira]` 凭据后，采集最近 30 天的 ticket 状态变化和评论并支持 `get_ticket` 实时查询；也可以跳过，继续用 Jira MCP。
- **[Murmur](https://github.com/HenryChen-CT/murmur)**：独立的 macOS 菜单栏会议录音与本地转写 App。征得参与者同意后启用 `murmur` 插件，即可把会议逐字稿和 AI 整理稿纳入 memlog 统一检索。见 [安装步骤](AGENT_INSTALL.md#可选murmur)。
- **[deja-vu](https://github.com/vshulcz/deja-vu)**：memlog 管「人和事」（聊天、会议、ticket），代码和报错的历史可以交给 `deja-vu` 跨工具（Claude Code / Codex / Cursor）索引。装好后 `get_context("session:<id>")` 可按会话 id 打开任意会话摘要：

  ```bash
  brew install vshulcz/tap/deja-vu
  ```

  > ⚠️ Homebrew 官方源里另有同名的 `deja`（zsh 补全工具，与此无关），**一定要用上面带 tap 的命令**，不要跑 `brew install deja`。memlog 会建独立索引（约 80MB），不和你自己用的 deja 抢锁；不装也不影响其他功能。

- **QQ（读本地库，风险自负）**：见下方章节。微信插件不包含在本仓库。

### 可选：QQ（读本地库，风险自负）

`plugins/qqdb` 读取 QQ 桌面端保存在本机的加密聊天库（`nt_msg.db`，SQLCipher 加密），按白名单勾选的群 / 私聊增量采集进 memlog。装之前请读清楚：

- **非官方、可能违反 QQ 服务条款**。QQ 升级随时可能改数据库路径、解密参数或加密方式导致失效，风险自负。
- **取 key 必须由你本人操作**：`plugins/qqdb/get_key.py` 会退出 QQ 并打开一个 QQ 副本窗口让你手机扫码登录，在登录瞬间把数据库 key 存入钥匙串（`memlog-qq-db-key`）并校验解密，不改动原版 `/Applications/QQ.app`。需要 Xcode 命令行工具和 macOS 版 QQ 桌面端。用 agent 安装时，如果 agent 不愿代跑抓 key 命令，自己在终端执行下面第 2 步即可。
- **解密参数按 QQ 7.0.2（53644）实测写死**（见 `plugins/qqdb/db.py`），版本不同打不开时需要对着自己的库调整参数。
- **明文不落盘**：私有镜像仍为密文，只在内存解密过滤，仅白名单勾选的会话入库。
- 图片文字可选本地 OCR（Apple Vision，不联网、不调大模型）：`zsh sensors/build.sh image_ocr`，不编译则记 `[图片]`。

```bash
# 1) 安装依赖（agent 可代做）
brew install sqlcipher
PKG_CONFIG_PATH=/opt/homebrew/opt/sqlcipher/lib/pkgconfig .venv/bin/pip install -e '.[sqlcipher]'

# 2) 获取 key（本人操作；会退出 QQ 并打开副本窗口扫码）
.venv/bin/python plugins/qqdb/get_key.py
# 只检查状态（不退出 QQ、不抓取）：
.venv/bin/python plugins/qqdb/get_key.py --check

# 3) 启用并采一轮，再在白名单中勾选 QQ 会话
.venv/bin/memlog source qqdb on
.venv/bin/memlog once qqdb
```

运行 `.venv/bin/memlog doctor` 查看「QQ 数据库 key」和「图片文字识别」状态；首次读 key 时在钥匙串弹窗点「始终允许」。

## 开发

```bash
.venv/bin/pip install pytest
.venv/bin/pytest -q
```

代码注释是中文的。测试数据都是虚构的，请保持这样：测试和注释里不要出现真实的人名、频道名、票号。

这个仓库由作者的工作副本整理后发布，提交历史按批次同步。欢迎提 issue 和 PR；PR 会手工合进工作副本，随下一次发布同步到这里。

## License

MIT
