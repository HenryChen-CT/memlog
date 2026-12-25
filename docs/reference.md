# memlog 能力与命令参考

[English](reference.en.md) | 中文 | [返回首页](../README.md)

本页汇总 memlog 的常用 CLI、结构化 JSON 接口、MCP 工具清单、可选数据源（Jira / Murmur / QQ / deja-vu / Ollama）及升级迁移细节。

---

## 1. 常用 CLI 命令

`memlog` 默认不装进 PATH：在安装目录里用 `.venv/bin/memlog`，或先 `source .venv/bin/activate`。

| 命令 | 作用 |
|---|---|
| `memlog doctor` | 一次检查采集、检索、各 Agent 接线（MCP / hook）与环境健康 |
| `memlog install` / `memlog uninstall` | 为本机已安装的 Claude Code、Cursor、Codex 自动注册或移除 MCP 与 hook |
| `memlog install-service` / `memlog uninstall-service` | 安装或移除后台自启服务（macOS LaunchAgent / Windows 计划任务） |
| `memlog ui [--port 18421] [--no-open] [--window]` | 启动零依赖跨平台本地 Web 控制台（默认仅监听 `127.0.0.1:18421`，被占用时自动顺延）；`--window` 用独立应用窗口打开 |
| `memlog tray [--open]` / `memlog tray --install` / `memlog tray --uninstall` | Windows 托盘：看状态、刷新、暂停、打开控制台；设置或取消登录时自动启动（macOS 用原生菜单栏） |
| `memlog status` | 查看各数据源最近一次成功 / 失败与健康状态 |
| `memlog source <name> on\|off` | 启用或停用某个数据源插件 |
| `memlog once <name>` | 立刻采集一轮指定来源（如 `memlog once slack`） |
| `memlog setting quiet_hours*` | 配置本地时区休息时间降频（默认关闭，建议 `22:00–08:00`） |
| `memlog pause 1h` / `memlog resume` | 暂停或恢复全部采集（支持 `15m` / `1h` / `forever`） |
| `memlog unread` | 列出未读消息（与 MCP 的 `get_unread` 一致） |
| `memlog usage` | 查看 MCP 调用次数、搜空比例、hook 注入统计 |
| `memlog update check\|apply\|rollback\|notice` | 检查、执行、回滚官方发行包一键更新，或查看/关闭更新提示 |
| `memlog forget …` | 彻底删除指定来源、会话或时间段的历史数据 |

---

## 2. 给外部程序与上层应用用的 JSON CLI

外部脚本或上层应用无需直接打开 SQLite 或依赖内部表结构，可通过只读 JSON 子命令调用（实现见 `memlog/feed.py` 与 `memlog/glossary.py`）：

| 命令 | 输出说明 |
|---|---|
| `memlog search "<query>" [--source ...]` | 关键词 + 本地向量混合检索（与 MCP `search_memory` 同源） |
| `memlog topic PRJ-104` | 返回某张 ticket 的全部关联事件（含 `direct` / `thread` 关联方式） |
| `memlog events [--source ...] [--since ...]` | 按来源、会话、人员、时间范围过滤原始事件 |
| `memlog conversations` | 列出已记录的会话与最近活动时间 |
| `memlog person slack U123` | 解析账号归属：已确认的人员及其在各来源的全部账号 |
| `memlog refs` | 从文本中识别已配置前缀的 ticket 号 |
| `memlog read-state` | 各会话已读位点与未读下限 |
| `memlog refresh` | 请求后台核心立即采集一轮并等待完成 |
| `memlog glossary` | 从近期历史提取高频术语与活跃人名 `{terms, people}`，供 Murmur 等工具纠正 ASR 错词（不返回聊天原文） |

---

## 3. MCP 工具清单（stdio）

`memlog mcp` 向任意兼容 MCP 的客户端提供以下核心工具：

- **检索与追溯**：`search_memory`、`get_topic`、`get_context`、`get_ticket`
- **按人 / 会话 / 日期阅读原文**：`get_person`、`get_messages`、`get_day`、`list_conversations`
- **未读与待处理**：`get_unread`、`get_todo`
- **人员归并、反馈与按需刷新**：`link_person`、`list_people`、`mark_result`、`refresh_sources`

每条返回结果均附带出处：`[来源 · 会话 · 发送人 · 本地时间]`。

---

## 4. 采集新鲜度与自适应调度（v0.3.0）

memlog 以本地后台定时轮询为基础，并非对所有来源提供毫秒级实时同步：

- **默认定时轮询**：内置插件按 `manifest.toml` 声明的间隔运行（如 AI 会话 `300s`、Murmur `300s`、Slack / QQ 完整轮 `900s`、Jira `1800s`）。
- **自适应局部刷新（可选加速）**：
  - `qqdb`：核心监听本地数据库文件 / WAL 变化（`[adaptive.watch]`），有新消息时先触发局部轮让正文快速入库，图片 OCR 由完整轮幂等补齐。
  - `slack`：启用轻量探测（`[adaptive.probe]`，默认每 `90s` 检查活跃变化），仅对活跃频道/thread 做定向增量；进入休息时间自动暂停热轮、保留完整轮兜底。
- **按需拉取**：在 Agent 中提问前可直接触发 `refresh_sources` 或 CLI `memlog refresh` 立即采一轮。

---

## 5. 数据目录与可选来源

### 本机存储路径
- **数据库与状态**：
  - macOS：`~/Library/Application Support/memlog/`
  - Windows：`%LOCALAPPDATA%\memlog\`（未设置时回退到 `%USERPROFILE%\AppData\Local\memlog\`）
  - 可通过环境变量 `MEMLOG_HOME` 修改。
- **白名单与纯文本文件**：`~/memlog-vault/`（Windows 为 `%USERPROFILE%\memlog-vault\`，可通过 `MEMLOG_VAULT` 修改），普通文件夹，不依赖特定笔记软件。

### Slack（可选，非官方接入）
Slack 插件通过钥匙串解密本机 Slack 桌面端的登录 cookie 换取会话 token（缓存于 `state/slack/tokens.json`，权限 `0600`）。启用方式：

```bash
.venv/bin/memlog source slack on
.venv/bin/memlog once slack   # 首次读取时在钥匙串弹窗点「始终允许」
```

仅采部分 workspace 时，在 `config.toml` 配置 `[slack] workspaces = ["名称或 team id 或域名"]`。

### Jira（可选）
在 `~/Library/Application Support/memlog/config.toml` 配置 `[jira]` 凭据后，采集最近 30 天与你相关的 ticket 状态变化与评论，并支持 `get_ticket` 实时查询；也可跳过，继续使用独立 Jira MCP。详细步骤见 [AGENT_INSTALL.md](../AGENT_INSTALL.md#可选jira默认不采)。

### Azure Pipelines（可选，发布记录）
在 `config.toml` 配置 `[azure-pipelines]`（令牌只需 Build → Read）后，按环境（如 QA / UAT）记录每次 pipeline 运行的结果、部署阶段和提交说明，并按 ticket 号关联，保留 90 天。环境由分支或标签决定，可自行配置。详细步骤见 [AGENT_INSTALL.md](../AGENT_INSTALL.md#可选azure-pipelines发布记录默认不采)。

### Murmur（可选，会议录音与本地转写）
[Murmur](https://github.com/HenryChen-CT/murmur) 是独立的 macOS 菜单栏录音与本地转写 App。**请先征得会议参与者同意**，再按 [AGENT_INSTALL.md](../AGENT_INSTALL.md#可选murmur) 启用 `murmur` 插件，将逐字稿和整理稿纳入统一检索。Murmur 也可调用 `memlog glossary` 获取本地术语表以提升转写准确率。

### deja-vu（可选，跨工具代码/报错会话索引）
memlog 聚焦「人和事」（聊天、会议、工单、开发会话背景）；代码与报错历史可配合 [deja-vu](https://github.com/vshulcz/deja-vu)，安装后 `get_context("session:<id>")` 可按 ID 打开会话摘要：

```bash
brew install vshulcz/tap/deja-vu
```

> ⚠️ Homebrew 官方源里有同名的 `deja`（zsh 补全工具，与此无关），**务必使用上方带 tap 的命令**，不要运行 `brew install deja`。memlog 会维护独立索引（约 80MB），不装也不影响核心功能。

### Ollama 本地语义检索（可选）
安装 [Ollama](https://ollama.com) 并拉取 `bge-m3` 后，memlog 会在本机启用关键词 + 向量混合检索，数据不出本机；未安装时自动退回纯关键词检索。

### QQ 本地加密库（可选，风险自负）

`plugins/qqdb` 读取 QQ 桌面端保存在本机的加密聊天库（`nt_msg.db`，SQLCipher 加密），仅将白名单勾选的群/私聊增量写入 memlog。启用前请确认：

- **非官方方式，可能违反 QQ 服务条款**；QQ 升级随时可能更改路径、加密方式或解密参数导致失效，风险自负。
- **取 key 必须由你本人操作**：`plugins/qqdb/get_key.py` 会退出 QQ 并打开副本窗口供手机扫码登录，在登录瞬间将数据库 key 存入钥匙串（`memlog-qq-db-key`）并校验解密，不修改原版 `/Applications/QQ.app`。若 Agent 因策略不代跑该脚本，直接在终端自行执行第 2 步即可。
- **解密参数按 QQ 7.0.2（53644）实测写死**（见 `plugins/qqdb/db.py`），版本不同需自行对照调整。
- **明文不落盘**：私有镜像保持密文，仅在内存解密过滤，只有白名单勾选会话入库。
- 可选本地 Apple Vision 图片 OCR（不联网、不调大模型）：`zsh sensors/build.sh image_ocr`，不编译则记为 `[图片]`。

```bash
# 1) 安装依赖（Agent 可代做）
brew install sqlcipher
PKG_CONFIG_PATH=/opt/homebrew/opt/sqlcipher/lib/pkgconfig .venv/bin/pip install -e '.[sqlcipher]'

# 2) 获取 key（本人操作；会退出 QQ 并打开副本窗口扫码）
.venv/bin/python plugins/qqdb/get_key.py
# 只读状态检查（不退出 QQ、不抓取）：
.venv/bin/python plugins/qqdb/get_key.py --check

# 3) 启用并采一轮，再在白名单中勾选 QQ 会话
.venv/bin/memlog source qqdb on
.venv/bin/memlog once qqdb
```

运行 `.venv/bin/memlog doctor` 检查「QQ 数据库 key」和「图片文字识别」状态；首次读 key 时在钥匙串弹窗点「始终允许」。微信插件不包含在本公开仓库中。

---

## 6. 官方发行包升级与旧版安全迁移

- **一键更新（仅限官方发行包）**：通过 [GitHub Releases](https://github.com/HenryChen-CT/memlog/releases) 下载的 `memlog-<version>.tar.gz` 包含可信清单 `update-manifest.json`，可通过菜单栏齿轮「检查更新」或 `.venv/bin/memlog update check / apply / rollback` 升级与回滚。
- **git 源码检出边界**：macOS 上 `git clone` 目录会被更新器主动拦截（防止工作树变脏），请直接使用 `git pull` 更新。Windows 的源码安装可用托盘「检查更新」或 `memlog update check / apply`：只快进到官方 `main`，有本地改动、本地提交、不在 `main` 或依赖有变化时拦下；新核心没有正常启动会自动退回。Windows 不支持 `update rollback`。
- **从旧版或 git 源码安全迁移到发行包（严禁覆盖旧目录）**：
  1. 将最新 `memlog-<version>.tar.gz` 解压到**新的独立目录**；如有自定义插件（`plugins/<custom>/`），按需拷入新目录。
  2. 在新目录重新创建 `.venv`、运行 `zsh sensors/build.sh keychain menubar`、`.venv/bin/memlog install-launchd` 和 `.venv/bin/memlog install`（数据库与配置在 `~/Library/Application Support/memlog` 与 `~/memlog-vault` 中自动保留）。
  3. 运行 `.venv/bin/memlog doctor` 确认无 ❌ 后，旧目录可保留作备份或自行清理。

---

## 7. 旧版架构图与安装流程图

- 交互式安装流程图（Agent 自动执行 vs. 人工确认步骤）：[install.svg](diagrams/install.svg)
- 完整安装与排错手册：[AGENT_INSTALL.md](../AGENT_INSTALL.md)
- 插件作者权威指南：[plugin-author-guide.md](plugin-author-guide.md)
- 最小可运行插件示例：[examples/minimal-plugin/](examples/minimal-plugin/)
- 编程 Agent 插件开发 Skill：[skills/memlog-plugin-author/SKILL.md](skills/memlog-plugin-author/SKILL.md)
