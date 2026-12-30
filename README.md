<p align="center">
  <picture>
    <source media="(prefers-color-scheme: dark)" srcset="docs/media/banner-zh-dark.svg">
    <source media="(prefers-color-scheme: light)" srcset="docs/media/banner-zh-light.svg">
    <img alt="memlog — 你的电脑，你的记忆，任何 Agent 都能接手。" src="docs/media/banner-zh-light.svg" width="960">
  </picture>
</p>

<p align="center">
  <a href="README.en.md">English</a> · <strong>中文</strong> ·
  <a href="#快速安装">快速安装</a> ·
  <a href="#核心层为你做了什么">核心层</a> ·
  <a href="#开放架构与插件扩展">架构与插件</a> ·
  <a href="docs/reference.md">命令与参考</a> ·
  <a href="CHANGELOG.md">更新记录</a>
</p>

<p align="center">
  <strong>memlog</strong> 是一个开源、本地优先的个人记忆基础设施（macOS &amp; Windows）。<br>
  把你电脑上的聊天、笔记、会议录音、工单和 AI 会话沉淀到本机 SQLite，通过 MCP、Hook、JSON CLI 和本地 Web 控制台（<code>memlog ui</code>）交给任意 Agent 或上层应用按原文追溯。
</p>

<p align="center">
  <img alt="memlog 原生菜单栏搜索 PRJ-104 跨来源记录演示" src="docs/media/memlog-demo.gif" width="820">
</p>

---

## 别再替 AI 手动搬运上下文

一个想法、需求或发布节奏，往往散落在聊天、本地笔记、会议录音、工单和历史 AI 会话里。以前每次打开新的 **Claude Code**、**Cursor** 或 **Codex**，你都得人肉翻记录、一条条复制粘贴给它；装上 **memlog** 后你照常使用电脑，提问时 Agent 会自己按原文去查。

以研发发布为例：你刚在 **Cursor** 里修完 `PRJ-104` 的令牌桶抖动；会里定了灰度节奏，Jira 挂上了压测通过，Slack 里刚报完 10% 灰度观测。晚一点切到另一个 Agent 继续推进发布，直接问就行（*以下为虚构示例，回答由你正在使用的 Agent 基于 memlog 返回的原文生成*）：

> **你：** `PRJ-104 现在能全量了吗？给我依据。`
>
> **Agent：** **还不能全量。现在可以扩到 50%，全量按会里结论留到明早。**
> - **15:37 · 录音（Murmur）· 周四发布同步会 · 发布负责人** — 先走 10% 灰度，没问题再扩到 50%，全量留到明早。
> - **16:17 · Cursor · api-gateway · 我** — 已将 burst 窗口改为滑动计数并补了单测。
> - **16:37 · Jira · PRJ-104 · Nora** — 压测回归全部通过，800 RPS 降级阈值生效，允许进入灰度。
> - **16:46 · Slack · #release-ops · 值班运维** — 10% 观察 15 分钟，5xx 稳定在 0.02%、P99 42ms，可切 50%。

### 已经有 Agent Memory 和官方 MCP，为什么还需要 memlog？

| 工具 | 擅长什么 | 缺什么 |
|---|---|---|
| **Agent Memory（内置记忆 / 偏好库）** | 记住你的偏好、约定和个人习惯 | 那天的评审会和群聊，Agent 并没有参加 |
| **官方 MCP（Slack / Jira 等）** | 查最新状态、发消息、改工单 | 不负责把几周前分散在多渠道的讨论按人、按票串成时间线 |
| **memlog** | 把分散在电脑各渠道的真实记录（聊天、笔记、录音、工单、AI 会话）归档到本机，按人、事、票、天给任意 Agent 按原文调档 | — |

### 装完明天就能怎么用

- **需求与决策回溯**：只给一个票号或关键词，跨聊天、会议录音、本地 Markdown 笔记和工单捋清一件事怎么一步步演变的、还有哪些没敲定。
- **核实背景起草回复**：别人找你确认旧事，先按人读完最近聊天、笔记和相关工单，核对原文事实再起草回复。
- **接手任务与延续思路**：不管换了哪个 AI 工具，自动补全此前的对话、笔记与会议背景再继续拆解或推进。
- **按证据整理复盘与日志**：基于真实聊天、笔记、工单与 AI 会话记录整理日/周报或阶段复盘，不靠回忆硬编。

### 核心原则与设计取舍

- **本地优先，后台零云端大模型**：采集、白名单过滤、SQLite 存储与本地混合检索全在你的本机运行。memlog 本身不调任何云端 LLM，没有后台总结和持续 token 账单。
- **跨工具、不绑定单一 Agent**：同一份本地记忆同时服务 Claude Code、Cursor、Codex 以及任何支持 MCP 或 CLI 的客户端；换 Agent 不丢上下文。
- **按人、事、票、天查原文，条条带出处**：返回带时间与来源的原始记录，而不是难以核对的二手摘要。
- **开放可扩展**：输入侧遵循极简插件协议，输出侧提供 MCP 服务、结构化 JSON CLI 与零依赖本地 Web 控制台（`memlog ui`）。

<details>
<summary>为什么只存原文不做后台摘要？为什么做关键词 + 向量混合检索？</summary>

- **不存二手摘要**：早期实测把自动摘要和原文混搜时，摘要高频占住首位并吃掉近四成返回篇幅，Agent 仍然要回看原文核对「谁提议 vs 谁拍板」；只存原文既零后台模型成本，也避免转述失真。
- **关键词 + 本地向量混合检索**：精确票号、接口名、错误码靠关键词命中（纯向量容易漏），换了说法的口语讨论靠本地向量兜底（纯关键词搜不到）；两路并行取结果，即使本机向量模型排队或未开启，关键词结果依然秒回。

</details>

> **平台说明**：支持 **macOS & Windows**。
> - **macOS**：完整支持（原生菜单栏、Apple Vision 图片 OCR、官方发行包一键更新、全部来源）。
> - **Windows**：支持核心后台、MCP、CLI、本地 Web UI（`memlog ui`）与 Slack（文字）/ Jira / Claude Code / Cursor / Copilot 来源（暂不含 QQ 本地库采集与图片 OCR）。

---

## 快速安装

### 一句话让 Agent 帮你装（推荐）

不用手动下载代码或解压。直接打开你的 **Claude Code**、**Cursor** 或 **Codex**，复制下面这句话发给它：

```text
请帮我在这台电脑上从零安装 memlog（https://github.com/HenryChen-CT/memlog）：自动按当前系统下载并安装（macOS 下载最新官方 Release 并校验 SHA-256，Windows 用 git clone），读完仓库里的 AGENTS.md 和 AGENT_INSTALL.md 后按流程完成安装；默认装好本地向量模型（Ollama + bge-m3），列出当前平台可选的数据源插件让我选再配置，装插件遇到问题直接帮我排查解决。
```

你的 Agent 会自动完成以下工作（流程图见 [docs/diagrams/install.svg](docs/diagrams/install.svg)）：

- **自动下载与安装**：按系统获取最新官方 Release（macOS，支持一键升级）或 `git clone`（Windows），完成依赖安装、后台服务与 MCP / Hook 接线（不手改 Agent 配置文件）。
- **默认配好语义检索 + 两层插件按需启用**：默认检查并安装 Ollama + `bge-m3` 本地向量模型；默认仅开启 L1 内置本地 AI 会话（`claude-session`、`cursor-session`、`copilot-session`），再列出当前平台可选插件——L1 内置（`jira`、`murmur`）与 L2 社区蓝图（`recipes/` 下的 `slack`、`qqdb`、`markdown-notes` 等）——让你勾选；选中 L2 蓝图后，Agent 会按 `recipes/<name>/RECIPE.md` 适配安装到 `plugins/<name>/`（受 `.gitignore` 与更新器保护，升级核心不覆盖）。
- **遇错主动排障，只在该你操作时停下**：安装或配置插件碰到报错、缺二进制（如 macOS 缺 `bin/memlog-keychain`）、凭据、路径或权限问题时，Agent 会主动查 `memlog doctor`、读日志并协助修复；只有在系统授权弹窗、登录/退出桌面端、填写 token 或勾选白名单等需要你本人操作时才会停下来指引。

<details>
<summary>手动安装（macOS / Windows）</summary>

#### macOS（官方发行包，推荐，支持一键升级）

从 [GitHub Releases](https://github.com/HenryChen-CT/memlog/releases) 下载最新发行包并校验 `SHA256SUMS.txt`，解压到**新的独立目录**（切勿覆盖已有目录）：

```bash
VERSION=0.6.0
tar -xzf "memlog-${VERSION}.tar.gz" && cd "memlog-${VERSION}"
python3.12 -m venv .venv && .venv/bin/pip install -e .
zsh sensors/build.sh keychain menubar        # 编译钥匙串读取器与原生菜单栏
brew install ollama && brew services start ollama && ollama pull bge-m3  # 默认本地向量模型
.venv/bin/memlog install-launchd             # 启动后台核心与菜单栏（或 memlog install-service）
.venv/bin/memlog install                     # 接进本机 Claude Code / Cursor / Codex（MCP + Hook）
.venv/bin/memlog ui                          # 可选：打开本地 Web 控制台（127.0.0.1:18421）
.venv/bin/memlog doctor                      # 检查采集、检索与 Agent 接线
```

> 需要源码开发或尚未发布对应 Release 时，可用 `git clone https://github.com/HenryChen-CT/memlog.git && cd memlog`。**macOS 上 `git` 检出目录会被一键更新器主动拦截**，请直接用 `git pull` 更新。

#### Windows（PowerShell）

Windows 通过源码安装，用托盘「检查更新」、`memlog update apply` 或 `git pull` 升级，支持核心后台计划任务、MCP、CLI、本地 Web 控制台（`memlog ui`）以及 Slack（文字）/ Jira / Claude Code / Cursor / Copilot 来源：

```powershell
git clone https://github.com/HenryChen-CT/memlog.git
cd memlog
py -3.12 -m venv .venv
.venv\Scripts\pip install -e .
winget install Ollama.Ollama; ollama pull bge-m3  # 默认本地向量模型（若尚未安装 Ollama）
.venv\Scripts\memlog install-service         # 注册 Windows 计划任务（或直接运行 .venv\Scripts\memlog run）
.venv\Scripts\memlog install                 # 接进本机 Claude Code / Cursor / Codex（MCP + Hook）
.venv\Scripts\memlog ui                      # 打开本地 Web 控制台（127.0.0.1:18421）
.venv\Scripts\memlog tray --install          # 可选：常驻托盘，登录时自动启动
.venv\Scripts\memlog doctor                  # 检查采集、检索与 Agent 接线
```

全新安装**不会自动开启** Slack、Jira、Murmur、QQ 等可选来源；需要时在菜单栏、本地 Web 控制台（`memlog ui`）或通过 `memlog source <名称> on` 自行开启并勾选白名单，详见 [docs/reference.md](docs/reference.md) 与 [AGENT_INSTALL.md](AGENT_INSTALL.md)。

</details>

<details>
<summary>从旧版或 git 源码安全迁移到官方发行包（不覆盖旧目录）</summary>

1. 将官方发行包解压到**新的独立目录**，把旧目录里的自定义插件（`plugins/<custom>/`）按需拷入新目录。
2. 在新目录重新执行上述手动安装步骤（数据库与白名单配置保存在用户目录，会自动保留）。
3. 运行 `.venv/bin/memlog doctor` 确认无 ❌ 后，旧目录可保留作备份或删除；后续可通过菜单栏「检查更新」或 `.venv/bin/memlog update` 一键升级。

</details>

---

## 核心层为你做了什么

插件只负责把原始数据吐给 stdout，其余的脏活累活都由 **memlog 核心层**统一兜底：

1. **统一调度与自愈**：统一游标增量、退避重试、Mac 休眠/唤醒感知不误报、跨午夜「休息时间」降频、以及可选的自适应局部快轮（热频道/本地库变化快速跟进，不拖慢全量）。
2. **显式白名单与隐私护栏**：逐会话四态控制（全采 / 仅 `@我` 及前后文 / 不采 / 彻底拉黑），未放行直接丢弃不落盘；支持随时暂停采集、按源/时间段彻底删除（`forget`）与保留期自动清理。
3. **跨来源归档与关联**：无论来自聊天、本地笔记、录音还是 3 种 AI 编程工具，全部归一化成带出处的统一事件存进单个 SQLite（WAL 模式读写分离）；自动提取票号引用、把同一个人在不同平台的账号关联起来。
4. **混合检索与严格防失真（后台零云端模型成本）**：关键词（FTS5 + 中文两字词索引）与本机语义向量（Ollama `bge-m3`）两路并行、RRF 融合，精确命中优先；向量排队或未开时关键词照常毫秒级返回；不存二手 AI 摘要，条条带出处和精确前后文。
5. **跨平台控制与安全演进**：macOS 原生菜单栏、Windows 系统托盘、跨平台零依赖本地 Web UI（`memlog ui`）、以及带完整性校验、自动备份与「暂停采集并更新」的一键升级；对外以标准 **MCP + Prompt Hook + JSON CLI** 服务任意 Agent 和上层应用。

---

## 已交付能力 vs. 可构建的上层应用

| 层次 | 已交付（开箱可用） | 可基于 memlog 构建的上层应用 |
|---|---|---|
| **数据源（输入）** | **L1 内置核心（`plugins/`）**：默认开启 `claude-session`、`cursor-session`、`copilot-session`，按需开启 `jira`（近 30 天）、`murmur`（会议录音）；<br>**L2 社区蓝图（`recipes/`）**：`slack`、`qqdb`（可选、风险自负）、`markdown-notes` 等，由你的 Agent 按本机环境装到 `plugins/` 并排障。 | 用插件协议或社区蓝图接入邮件、Obsidian/Notion 笔记、Linear、内部 IM 或客服系统。 |
| **记忆核心** | 本机 SQLite 存储、逐会话白名单、关键词 + 可选本地语义混合检索、定时轮询与自适应局部刷新、休息时间降频、macOS 原生菜单栏、跨平台本地 Web UI（`memlog ui`）与一键更新。 | — |
| **消费接口（输出）** | stdio **MCP 服务**、提到票号自动注入上下文的 **Prompt Hook**、只读结构化 **JSON CLI**。 | 每日/每周工作复盘、跨渠道未读与待回复分诊台、会议转写术语纠错（如 Murmur 调用 `memlog glossary`）、自定义个人助手或桌面 UI。 |

> **关于新鲜度**：memlog 以本地后台定时轮询为主，并非所有来源都实时同步；部分来源支持自适应局部刷新，提问前也可让 Agent 按需触发一次刷新。具体调度参数见 [docs/reference.md](docs/reference.md#4-采集新鲜度与自适应调度v030)。

---

## 开放架构与插件扩展

<p align="center">
  <picture>
    <source media="(prefers-color-scheme: dark)" srcset="docs/media/architecture-zh-dark.svg">
    <source media="(prefers-color-scheme: light)" srcset="docs/media/architecture-zh-light.svg">
    <img alt="memlog 开放个人记忆架构图" src="docs/media/architecture-zh-light.svg" width="960">
  </picture>
</p>

每个数据源都遵循同一套插件契约——不改核心代码即可接入新来源，采用**两层插件结构**：

- **L1 内置核心（`plugins/`）**：`claude-session`、`cursor-session`、`copilot-session`、`jira`、`murmur`。接口稳定、开箱即用、随核心一起更新。
- **L2 社区蓝图（`recipes/`）**：`slack`、`qqdb`、`markdown-notes` 等强环境或长尾来源。蓝图分享接入思路、参考代码、避坑清单与验收标准，由你的 Agent 按本机环境装到 `plugins/<name>/` 并负责排障（受 `.gitignore` 与更新器保护，核心升级自动保留，不覆盖）。

```text
plugins/<source-name>/       # L1 内置插件 + Agent 从 recipes/ 装入的本机插件
├── manifest.toml            # 声明名称、轮询间隔、白名单策略与可选自适应能力
└── plugin.py                # 任意可执行脚本，向 stdout 输出 JSON 行

recipes/<recipe-name>/       # L2 社区蓝图（供 Agent 按本机环境安装适配）
├── RECIPE.md                # 接入思路、前置条件、避坑清单与验收标准
└── ...                      # 脱敏参考代码（manifest.toml / plugin.py 等）
```

- **插件作者权威指南**：[`docs/plugin-author-guide.md`](docs/plugin-author-guide.md)
- **最小可运行示例**：[`docs/examples/minimal-plugin/`](docs/examples/minimal-plugin/)
- **给编程 Agent 用的 Skill**：[`docs/skills/memlog-plugin-author/SKILL.md`](docs/skills/memlog-plugin-author/SKILL.md)

### 用两句话让 Agent 帮你装插件或排障

不用从零手写协议，也不用自己翻日志修环境。直接打开你的编程 Agent，按场景复制下面任意一句发给它：

**1. 按蓝图安装适配 / 接入新数据源**

```text
请在本机已安装的 memlog 目录中（仓库地址：https://github.com/HenryChen-CT/memlog），读一下 docs/skills/memlog-plugin-author/SKILL.md，帮我安装并适配 <蓝图名，如 slack / markdown-notes>（或按 docs/plugin-author-guide.md 写一个新插件接入 <你的数据源>）到 plugins/ 下并完成验证。
```

**2. 插件报错时让 Agent 主动排障自愈**

```text
我本机的 memlog <插件名> 采集出错了（仓库地址：https://github.com/HenryChen-CT/memlog），请读一下 docs/skills/memlog-plugin-author/SKILL.md 的排障模式，跑 memlog doctor 并检查日志帮我定位修复。
```

### 贡献蓝图 PR

不需要写跨全平台的万能插件。如果你在自己电脑上跑通了一个新数据源，把个人路径、真实人名/频道/票号和凭据脱敏后，提一份 `recipes/<name>/RECIPE.md`（附参考代码、避坑清单和验收命令）的 PR，就能让其他用户的 Agent 直接按各自环境装起来。

---

## 隐私、默认采集范围与风险说明（请读）

1. **默认采集范围与例外**：
   - 全新安装**默认仅开启本地 AI 会话**（`claude-session`、`cursor-session`、`copilot-session`）；Slack、Jira、Murmur、QQ 默认停用，需你主动开启。
   - 开启聊天来源后受白名单控制：未勾选的 Slack 频道默认**仅采集 `@我` 的消息及其上下文**（设为「完全不记录」的会话除外）；其余频道与私聊仅在你勾选后入库。随时可暂停采集或彻底删除历史。
2. **第三方 Agent 隐私边界**：
   - 所有记录默认留在你的本机，memlog 后台**不调用任何云端大模型**；
   - 但当你向 Claude Code、Cursor、Codex 等外部 Agent 提问时，**本次查询命中的原文片段会随对话发给该 Agent 使用的模型**。
3. **非官方接入与授权风险**：
   - **Slack**：通过钥匙串读取 Slack 桌面端本机登录 cookie 换取会话 token，**并非 Slack 官方支持的接入方式**，Slack 变更机制可能随时导致失效（可在配置中限定仅采集部分 workspace）。
   - **QQ（可选、风险自负）**：读取本机加密聊天库，**非官方接入**，取密钥须由你本人扫码操作，且依赖特定版本参数。微信插件不包含在本仓库。

---

## 文档导航与开发

- **命令表、JSON CLI、MCP 工具、存储路径与可选插件细节**：[`docs/reference.md`](docs/reference.md)
- **完整安装与排错手册**：[`AGENT_INSTALL.md`](AGENT_INSTALL.md) · [`AGENTS.md`](AGENTS.md)
- **版本更新记录**：[`CHANGELOG.md`](CHANGELOG.md)
- **旧版流程图与架构图**：[`docs/diagrams/install.svg`](docs/diagrams/install.svg) · [`docs/diagrams/architecture.svg`](docs/diagrams/architecture.svg)

```bash
.venv/bin/pip install pytest && .venv/bin/pytest -q
```

代码注释为中文；测试数据请保持虚构，勿写入真实人名、频道名或票号。欢迎提 Issue 与 PR。

## License

MIT
