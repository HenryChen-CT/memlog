<p align="center">
  <picture>
    <source media="(prefers-color-scheme: dark)" srcset="docs/media/banner-zh-dark.svg">
    <source media="(prefers-color-scheme: light)" srcset="docs/media/banner-zh-light.svg">
    <img alt="memlog — 你的工作，你的记忆，任何 Agent 都能接手。" src="docs/media/banner-zh-light.svg" width="960">
  </picture>
</p>

<p align="center">
  <a href="README.en.md">English</a> · <strong>中文</strong> ·
  <a href="#快速安装">快速安装</a> ·
  <a href="#开放架构与插件扩展">架构与插件</a> ·
  <a href="docs/reference.md">命令与参考</a> ·
  <a href="CHANGELOG.md">更新记录</a>
</p>

<p align="center">
  <strong>memlog</strong> 是一个开源、本地优先的个人工作记忆基础设施（macOS &amp; Windows）。<br>
  把聊天、会议录音、工单和 AI 开发会话沉淀到本机 SQLite，通过 MCP、Hook、JSON CLI 和本地 Web 控制台（<code>memlog ui</code>）交给任意 Agent 或上层应用按原文追溯。
</p>

<p align="center">
  <img alt="memlog 原生菜单栏搜索 PRJ-104 跨来源记录演示" src="docs/media/memlog-demo.gif" width="820">
</p>

---

## 换一个 Agent，直接接着刚才的工作干

你在 **Cursor** 里刚修完 `PRJ-104` 的令牌桶抖动；会里定了灰度节奏，Jira 挂上了压测通过，Slack 里刚报完 10% 灰度观测。晚一点你切到 **Claude Code** 或 **Codex** 准备继续推进发布——新开的 Agent 对这些一无所知，不用再翻聊天、翻会议纪要重新贴一遍。

直接问当前正在用的 Agent（*以下为虚构示例，回答由你正在使用的 Agent 基于 memlog 返回的原文生成*）：

> **你：** `PRJ-104 现在能全量了吗？给我依据。`
>
> **Agent：** **还不能全量。现在可以扩到 50%，全量按会里结论留到明早。**
> - **15:37 · 录音（Murmur）· 周四发布同步会 · 发布负责人** — 先走 10% 灰度，没问题再扩到 50%，全量留到明早。
> - **16:17 · Cursor · api-gateway · 我** — 已将 burst 窗口改为滑动计数并补了单测。
> - **16:37 · Jira · PRJ-104 · Nora** — 压测回归全部通过，800 RPS 降级阈值生效，允许进入灰度。
> - **16:46 · Slack · #release-ops · 值班运维** — 10% 观察 15 分钟，5xx 稳定在 0.02%、P99 42ms，可切 50%。

### 核心原则

- **本地优先，后台零云端大模型**：采集、白名单过滤、SQLite 存储与本地混合检索全在你的本机运行。memlog 本身不调任何云端 LLM，没有后台总结和持续 token 账单。
- **跨工具、不绑定单一 Agent**：同一份本地记忆同时服务 Claude Code、Cursor、Codex 以及任何支持 MCP 或 CLI 的客户端；换 Agent 不丢上下文。
- **按人、事、票、天查原文，条条带出处**：返回带时间与来源的原始记录，而不是难以核对的二手摘要。
- **开放可扩展**：输入侧遵循极简插件协议，输出侧提供 MCP 服务、结构化 JSON CLI 与零依赖本地 Web 控制台（`memlog ui`）。

> **平台说明**：支持 **macOS & Windows**。
> - **macOS**：完整支持（原生菜单栏、Apple Vision 图片 OCR、官方发行包一键更新、全部来源）。
> - **Windows**：支持核心后台、MCP、CLI、本地 Web UI（`memlog ui`）与 Slack（文字）/ Jira / Claude Code / Cursor / Copilot 来源（暂不含 QQ 本地库采集与图片 OCR）。

---

## 快速安装

### macOS

#### 官方发行包（推荐，支持一键升级）

从 [GitHub Releases](https://github.com/HenryChen-CT/memlog/releases) 下载最新发行包并校验 `SHA256SUMS.txt`，解压到**新的独立目录**（切勿覆盖已有目录）：

```bash
VERSION=0.4.0
tar -xzf "memlog-${VERSION}.tar.gz" && cd "memlog-${VERSION}"
```

> 需要源码开发或尚未发布对应 Release 时，可用 `git clone https://github.com/HenryChen-CT/memlog.git && cd memlog`。**macOS 上 `git` 检出目录会被一键更新器主动拦截**，请直接用 `git pull` 更新。

**让你的 Agent 自动安装（推荐）**：打开 **Claude Code**、**Cursor** 或 **Codex**，对它说：

> https://github.com/HenryChen-CT/memlog 这个目录是 memlog。读一下 `AGENTS.md`，帮我把它装到这台电脑上。

Agent 会按 [AGENTS.md](AGENTS.md) 与 [AGENT_INSTALL.md](AGENT_INSTALL.md) 逐步安装并自检，通过 `memlog install` 自动接线（不手改配置文件），遇到钥匙串授权、选择白名单等需要你本人操作的步骤会停下来等你（流程图见 [docs/diagrams/install.svg](docs/diagrams/install.svg)）。

**或手动安装（默认仅开启本地 AI 会话）**：

```bash
python3.12 -m venv .venv && .venv/bin/pip install -e .
zsh sensors/build.sh keychain menubar        # 编译钥匙串读取器与原生菜单栏
.venv/bin/memlog install-launchd             # 启动后台核心与菜单栏（或 memlog install-service）
.venv/bin/memlog install                     # 接进本机 Claude Code / Cursor / Codex（MCP + Hook）
.venv/bin/memlog ui                          # 可选：打开本地 Web 控制台（127.0.0.1:18421）
.venv/bin/memlog doctor                      # 检查采集、检索与 Agent 接线
```

### Windows（PowerShell）

Windows 通过源码安装，用托盘「检查更新」、`memlog update apply` 或 `git pull` 升级，支持核心后台计划任务、MCP、CLI、本地 Web 控制台（`memlog ui`）以及 Slack（文字）/ Jira / Claude Code / Cursor / Copilot 来源。

**让你的 Agent 自动安装**：打开 **Claude Code**、**Cursor** 或 **Codex**，对它说：

> https://github.com/HenryChen-CT/memlog 这个目录是 memlog。读一下 `AGENTS.md`，帮我把它装到这台电脑上。

**或手动安装（PowerShell）**：

```powershell
git clone https://github.com/HenryChen-CT/memlog.git
cd memlog
py -3.12 -m venv .venv
.venv\Scripts\pip install -e .
.venv\Scripts\memlog install-service         # 注册 Windows 计划任务（或直接运行 .venv\Scripts\memlog run）
.venv\Scripts\memlog install                 # 接进本机 Claude Code / Cursor / Codex（MCP + Hook）
.venv\Scripts\memlog ui                      # 打开本地 Web 控制台（127.0.0.1:18421）
.venv\Scripts\memlog tray --install          # 可选：常驻托盘，登录时自动启动
.venv\Scripts\memlog doctor                  # 检查采集、检索与 Agent 接线
```

全新安装**不会自动开启** Slack、Jira、Murmur、QQ 等可选来源；需要时在菜单栏、本地 Web 控制台（`memlog ui`）或通过 `memlog source <名称> on` 自行开启并勾选白名单，详见 [docs/reference.md](docs/reference.md) 与 [AGENT_INSTALL.md](AGENT_INSTALL.md)。

<details>
<summary>从旧版或 git 源码安全迁移到官方发行包（不覆盖旧目录）</summary>

1. 将官方发行包解压到**新的独立目录**，把旧目录里的自定义插件（`plugins/<custom>/`）按需拷入新目录。
2. 在新目录重新执行上述手动安装步骤（数据库与白名单配置保存在用户目录，会自动保留）。
3. 运行 `.venv/bin/memlog doctor` 确认无 ❌ 后，旧目录可保留作备份或删除；后续可通过菜单栏「检查更新」或 `.venv/bin/memlog update` 一键升级。

</details>

---

## 已交付能力 vs. 可构建的上层应用

| 层次 | 已交付（开箱可用） | 可基于 memlog 构建的上层应用 |
|---|---|---|
| **数据源（输入）** | 默认开启 `claude-session`、`cursor-session`、`copilot-session`；按需开启 `slack`、`jira`（近 30 天）、`azure-pipelines`（发布记录）、`murmur`（会议录音）、`qqdb`（可选、风险自负）。 | 用插件协议接入邮件、Obsidian/Notion 笔记、Linear、内部 IM 或客服系统。 |
| **记忆核心** | 本机 SQLite 存储、逐会话白名单、关键词 + 可选本地语义混合检索、定时轮询与自适应局部刷新、休息时间降频、macOS 原生菜单栏、跨平台本地 Web UI（`memlog ui`）与一键更新。 | — |
| **消费接口（输出）** | stdio **MCP 服务**、提到票号自动注入上下文的 **Prompt Hook**、只读结构化 **JSON CLI**。 | 每日/每周工作复盘、跨渠道未读与待回复分诊台、会议转写术语纠错（如 Murmur 调用 `memlog glossary`）、自定义个人助手或桌面 UI。 |

> **关于新鲜度**：memlog 以本地后台定时轮询为主，并非所有来源都实时同步；部分来源支持自适应局部刷新，提问前也可让 Agent 按需触发一次刷新。具体调度参数见 [docs/reference.md](docs/reference.md#4-采集新鲜度与自适应调度v030)。

---

## 开放架构与插件扩展

<p align="center">
  <picture>
    <source media="(prefers-color-scheme: dark)" srcset="docs/media/architecture-zh-dark.svg">
    <source media="(prefers-color-scheme: light)" srcset="docs/media/architecture-zh-light.svg">
    <img alt="memlog 开放工作记忆架构图" src="docs/media/architecture-zh-light.svg" width="960">
  </picture>
</p>

每个数据源都遵循同一套插件契约——不改核心代码即可接入新来源：

```text
plugins/<source-name>/
├── manifest.toml   # 声明名称、轮询间隔、白名单策略与可选自适应能力
└── plugin.py       # 任意可执行脚本，向 stdout 输出 JSON 行
```

- **插件作者权威指南**：[`docs/plugin-author-guide.md`](docs/plugin-author-guide.md)
- **最小可运行示例**：[`docs/examples/minimal-plugin/`](docs/examples/minimal-plugin/)
- **给编程 Agent 用的 Skill**：[`docs/skills/memlog-plugin-author/SKILL.md`](docs/skills/memlog-plugin-author/SKILL.md)

可以直接对你的编程 Agent 说：

> 读一下 `docs/skills/memlog-plugin-author/SKILL.md` 和 `docs/plugin-author-guide.md`，帮我写一个 memlog 插件接入 `<你的数据源>`，并按验收勾选表完成隔离测试。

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
