# memlog

[English](README.en.md) | 中文

把你工作里的 Slack 聊天和 Claude Code 的 agent 会话汇总到本机的一个库里，让 Claude Code、Cursor、Codex 这类 agent 能按「人、事、ticket、某一天」查回来。

> 「Dana 上次在 Slack 说的那件事是什么？」「PRJ-104 当时为什么这么定？」「我有哪些消息还没读？」
> 这些问题 agent 自己答不了，因为答案在聊天记录里。memlog 就是把聊天记录变成 agent 能查的记忆。

**只支持 macOS**（后台任务用 launchd，Slack 登录用钥匙串）。

## 它做什么

| 部分 | 作用 |
|---|---|
| **采集** | 后台每 15 分钟拉一次 Slack（你勾选的频道、私聊，以及任何地方 @你 的消息），并采集你的 Claude Code agent 会话。Jira 可选（见下）。全部存在本机 SQLite。 |
| **检索** | 关键词 + 语义（可选，本地向量模型）混合检索，每条结果带出处：来源 · 会话 · 发送人 · 时间。 |
| **MCP 服务** | 给 agent 提供 `search_memory`、`get_person`、`get_messages`、`get_topic`、`get_day`、`get_todo`、`get_unread` 等工具。 |
| **未读** | `get_unread` 按 Slack 客户端自己记的已读位置，列出你还没读的消息，问的时候现查。 |
| **主动注入（hook）** | 你在 agent 里提到 ticket 号时，自动把相关的聊天原文塞进上下文（在 `config.toml` 配 `[refs] prefixes`、或接 Jira 后识别 ticket 号）。 |
| **接进 agent** | `memlog install` 一条命令给本机的 Claude Code、Cursor、Codex 注册 MCP 和 hook，`memlog uninstall` 撤掉。 |
| **菜单栏** | 一个面板：各来源状态、未读、白名单勾选、设置；可以一键暂停 / 恢复采集。 |
| **白名单** | 一个 Markdown 文件，逐个会话勾「不采 / 全部 / 与我相关」。默认只采别人 @你 的那几条消息，其余要你勾了才采。 |

## 架构

![memlog 架构图](docs/diagrams/architecture.svg)

后台的核心进程定时启动各个插件，读回它们输出的 JSON 行；每条消息先过白名单，放行的才写进本机的 SQLite 库。agent 这一侧，每个 agent 各起一个 MCP 服务直接读这个库；hook 在你提到 ticket 号时把相关原文加进上下文。框里的都在你的 Mac 上，memlog 自己不调用任何云端大模型；agent 通过 MCP 读到的原文，会随对话发给那个 agent 用的模型。

## 数据去哪了

- **默认全部留在本机**：数据库在 `~/Library/Application Support/memlog/`，白名单等文件在 `~/memlog-vault/`（分别能用环境变量 `MEMLOG_HOME`、`MEMLOG_VAULT` 改）。
- **语义检索**用本机的 [Ollama](https://ollama.com) 跑 `bge-m3`，不出本机。不装 Ollama 也能用，只是退回关键词检索。
- **不调用云端大模型**：没有自动总结、自动归类。归纳、总结交给你正在用的 agent 读原文时现做。

## 关于 Slack 的登录方式（请读）

Slack 插件**读取 Slack 桌面端本地保存的登录 cookie**（从钥匙串取解密密钥），用它换取会话 token 调 Slack API。这样不需要在你的 workspace 里装 Slack App，但：

- 这**不是 Slack 官方支持的接入方式**，Slack 随时可能改变机制让它失效；
- cookie 只在内存里使用；换到的 token 缓存在 `state/slack/tokens.json`（权限 0600）。

只想采集部分 workspace：在 `config.toml` 写 `[slack] workspaces = ["名字或 team id 或域名"]`。

## 可选：deja（agent 会话历史）

memlog 管「人和事」（聊天、ticket），代码和报错的历史交给 [deja-vu](https://github.com/vshulcz/deja-vu)：它索引你在 Claude Code、Codex、Cursor 里的历史会话。memlog 默认就采你的 Claude Code agent 会话，所以检索结果里本来就有它们；deja 补上其他工具（Codex、Cursor…）的会话，并且 `get_context("session:<id>")` 能按会话 id 打开任意会话的摘要。要跨工具搜会话内容，用 deja 自己的工具（`deja install --auto` 把它接进 agent）。

```bash
brew install vshulcz/tap/deja-vu
```

> ⚠️ Homebrew 官方源里另有一个同名的 `deja`（zsh 自动补全工具，与此无关），两者抢同一个命令名。**一定要用上面带 tap 的命令**，`brew install deja` 会装错。

memlog 会给 deja 单独建一份索引（约 80MB，在 memlog 数据目录下），不和你自己用的 deja 抢锁。不装 deja 一切照常，只是不能按 id 打开会话。

## 安装

### 让 agent 帮你装（推荐）

1. clone 这个仓库，用编辑器 / 终端在仓库目录里打开 Claude Code、Cursor 或 Codex。
2. 对它说一句，比如：

   > 这个仓库是 memlog。读一下 `AGENTS.md`，帮我把它装到我这台 Mac 上。

3. 它会读 [AGENTS.md](AGENTS.md)，照 [AGENT_INSTALL.md](AGENT_INSTALL.md) 一步步做，每一步做完自己验证。

这份安装文档就是写给 agent 照着执行的：每步都有命令、怎么算成功、失败了怎么办，接线（给各 agent 注册 MCP 和 hook）由 `memlog install` 完成，agent 不手改你的配置文件。中间有几处要你本人操作，agent 会停下来等你：钥匙串弹窗点「始终允许」、选要采集的频道和回填多久、（用 Codex 的话）确认 hook。

![让 agent 安装 memlog 的流程](docs/diagrams/install.svg)

上面一行是 agent 自己执行的步骤，下面一行是要你本人操作的地方。

**自己装**：

```bash
git clone https://github.com/HenryChen-CT/memlog.git && cd memlog
python3.12 -m venv .venv && .venv/bin/pip install -e .
zsh sensors/build.sh keychain menubar          # 编译钥匙串读取器和菜单栏
.venv/bin/memlog source slack on               # 启用 Slack 来源（全新安装默认只开 agent 会话）
.venv/bin/memlog once slack                    # 第一次读 Slack：钥匙串弹窗点「始终允许」
.venv/bin/memlog whitelist-default claude-session on   # 采 Claude Code 的 agent 会话（不想采就跳过）
.venv/bin/memlog install-launchd               # 后台运行核心和菜单栏
.venv/bin/memlog install                       # 接进本机的 Claude Code / Cursor / Codex（MCP + hook）
```

装好后等一两分钟，在 `~/memlog-vault/memlog/白名单.md`（或菜单栏面板的「白名单」页）里勾选要采集的频道，最后运行 `.venv/bin/memlog doctor`，没有 ❌ 就装好了。默认从现在起采；要补近 1 个月或 3 个月的历史、每一步怎么验证、失败了怎么办，以及 Jira、Ollama、deja 这些可选项，见 [AGENT_INSTALL.md](AGENT_INSTALL.md)。

## 常用命令

`memlog` 没有装进 PATH：在仓库目录里写 `.venv/bin/memlog`，或者先 `source .venv/bin/activate`。

| 命令 | 作用 |
|---|---|
| `memlog doctor` | 一次检查采集、检索、各 agent 的接线是否正常 |
| `memlog install` / `memlog uninstall` | 把 memlog 接进 / 撤出 Claude Code、Cursor、Codex |
| `memlog unread` | 列出还没读的消息（和 MCP 的 `get_unread` 一样） |
| `memlog status` | 各来源最近一次成功 / 失败 |
| `memlog once slack` | 立刻采一轮 Slack |
| `memlog pause 1h` / `memlog resume` | 暂停 / 恢复采集 |
| `memlog forget …` | 彻底删除某个来源 / 会话 / 时间段的数据 |

## 其他来源

核心是按插件设计的：`plugins/<名字>/manifest.toml` + 一个输出 JSON 行的脚本。

**Jira 可选**：配好 `[jira]` 凭据后，memlog 可以采它的 ticket 状态和评论历史，和聊天放进同一个记忆里搜；不想用也行，有 Jira MCP 就够了。`get_ticket` 读某个 ticket 的当前状态也用这份凭据。

**QQ 可选，有风险**：`plugins/qqdb` 能读 QQ 桌面端在本机保存的加密聊天库，和 Slack 聊天放进同一个记忆里搜。这是非官方的做法、风险自负，见下面「可选：QQ」。

**可选：[Murmur](https://github.com/HenryChen-CT/murmur)**。安装独立的 macOS 录音应用后，可将历史及后续逐字稿和 AI 整理稿纳入检索。默认不采集，先征得参与者同意。参见 [安装步骤](AGENT_INSTALL.md#可选murmur)。微信插件仍不包含在本仓库。

## 可选：QQ（读本地库，风险自负）

`plugins/qqdb` 读 QQ 桌面端保存在本机的加密聊天库（`nt_msg.db`，SQLCipher 加密），按白名单勾选的群 / 私聊增量采进 memlog。装之前请读清楚下面几条：

- **非官方、可能违反 QQ 的服务条款**。QQ 随时可能改数据库位置、解密参数或加密方式让它失效，升级一次就可能全部重来。用不用、风险都由你自己承担。
- **取 key 由仓库里的脚本完成，但这一步必须你本人操作**：`plugins/qqdb/get_key.py` 会让你退出 QQ，打开一个 QQ 副本窗口，用手机扫码登录；它会在登录瞬间把数据库 key 存进钥匙串（service `memlog-qq-db-key`、account `qq`），并校验能解密。原版 `/Applications/QQ.app` 不会被改动。需要 Xcode 命令行工具（`xcode-select --install`，装 memlog 的传感器本来也要）和 macOS 版 QQ 桌面端。
  - 用 agent 安装时：agent 可以在你同意后帮你启动这个脚本，但扫码必须你本人；**如果 agent 出于原则不愿意执行获取密钥的命令，完全没问题**——你自己在终端运行下面「获取 key」那条命令即可，不影响安装的其他步骤。
- **解密参数是写死的**（见 `plugins/qqdb/db.py`：`cipher_page_size`、`kdf_iter`、`HMAC_SHA512` 等），按作者本机的 QQ 版本（7.0.2 / 53644）实测得来，你的版本不一样就打不开，需要对着自己的库调这些参数。
- **明文不落盘**：memlog 在私有目录里留一份镜像，但镜像**仍是密文**（只去掉 QQ 自定义的文件头），只在内存里解密、过滤；只有白名单里勾选的会话才会写进库。
- 图片里的文字可选做本机 OCR（Apple Vision，不联网、不调大模型）：`zsh sensors/build.sh image_ocr`，不编译就只记 `[图片]` 占位。

步骤：

```bash
# 1) 先装依赖（agent 可以代做）
brew install sqlcipher
PKG_CONFIG_PATH=/opt/homebrew/opt/sqlcipher/lib/pkgconfig .venv/bin/pip install -e '.[sqlcipher]'

# 2) 获取 key（用户本人操作；会退出 QQ 并打开副本窗口扫码）
.venv/bin/python plugins/qqdb/get_key.py
# 只检查状态（不退出 QQ、不抓取）：
.venv/bin/python plugins/qqdb/get_key.py --check

# 3) 启用并采一轮，然后按白名单勾选 QQ 会话（和 Slack 一样）
.venv/bin/memlog source qqdb on
.venv/bin/memlog once qqdb
```

`.venv/bin/memlog doctor` 的「QQ 数据库 key」和「图片文字识别」会告诉你还缺什么。如果 key 抓到了但解不开，说明 QQ 版本不同、解密参数要调（见 `plugins/qqdb/db.py`）；第一次读 key 时如果钥匙串弹窗，点「始终允许」。

`~/memlog-vault/` 是一个普通目录，里面是 Markdown 文件；它的结构按 Obsidian 库来放，用 Obsidian 打开会更好看，不用也行。

## 开发

```bash
.venv/bin/pip install pytest
.venv/bin/pytest -q
```

代码注释是中文的。测试数据都是虚构的，请保持这样：测试和注释里不要出现真实的人名、频道名、票号。

这个仓库由作者的工作副本整理后发布，所以提交历史是一批一批的。欢迎提 issue 和 PR；PR 会由作者手工合进工作副本，再随下一次发布出现在这里。

## License

MIT
