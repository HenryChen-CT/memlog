# memlog

[English](README.en.md) | 中文

把你工作里的 Slack 聊天、Jira 动态汇总到本机的一个库里，让 Claude Code 等 agent 能按「人、事、ticket、某一天」查回来。

> 「Dana 上次在 Slack 说的那件事是什么？」「PRJ-104 当时为什么这么定？」「今天有什么要我回的？」
> 这些问题 agent 自己答不了，因为答案在聊天记录里。memlog 就是把聊天记录变成 agent 能查的记忆。

**只支持 macOS**（后台任务用 launchd，Slack 登录用钥匙串）。

## 它做什么

| 部分 | 作用 |
|---|---|
| **采集** | 后台每 15 分钟拉一次 Slack（你勾选的频道、私聊，以及任何地方 @你 的消息）。Jira 可选（默认停用，配好凭据后打开）：每 30 分钟拉一次和你相关的 ticket 的状态变化、评论。全部存在本机 SQLite。 |
| **检索** | 关键词 + 语义（可选，本地向量模型）混合检索，每条结果带出处：来源 · 会话 · 发送人 · 时间。 |
| **MCP 服务** | 给 Claude Code 提供 `search_memory`、`get_person`、`get_messages`、`get_topic`、`get_day`、`get_todo` 等工具。 |
| **主动注入（hook）** | 你在 Claude Code 里提到 ticket 号时，自动把相关的聊天原文塞进上下文。 |
| **菜单栏** | 看各来源状态，一键暂停 / 恢复采集。 |
| **白名单** | 一个 Markdown 文件，逐个会话勾「不采 / 全部 / 与我相关」。默认只采别人 @你 的那几条消息，其余要你勾了才采。 |

## 数据去哪了

- **默认全部留在本机**：数据库在 `~/Library/Application Support/memlog/`，白名单等文件在 `~/memlog-vault/`（都能用环境变量改）。
- **语义检索**用本机的 [Ollama](https://ollama.com) 跑 `bge-m3`，不出本机。不装 Ollama 也能用，只是退回关键词检索。
- **云端大模型归类默认关闭**，见下一节。

## 云端大模型（可选，默认关）

打开后，memlog 每小时把这一小时的**聊天原文**发给 Claude，让它判断每条消息属于哪个 ticket / 话题、哪些消息你已经回复过。检索结果会因此带上归类，`get_topic`、`get_todo` 更准。不打开时采集和检索完全正常。

**打开前请确认你的公司允许把工作聊天发给外部大模型。**

打开：

```bash
memlog setting summary on      # 关：memlog setting summary off
```

在 `~/Library/Application Support/memlog/config.toml` 里选调用方式（三选一）：

```toml
[llm]
provider = "claude-code"   # 经本机 `claude -p` 调用，用 Claude Code 的登录，不用另配 key（默认）
# provider = "anthropic"   # 直接调 Anthropic API
# provider = "vertex"      # 经 Google Cloud Vertex AI

[summary]
model = "claude-opus-5-5"  # 想省钱可换 "claude-sonnet-5-5"

[anthropic]                # provider = "anthropic" 时；不填则读 ANTHROPIC_API_KEY
# api_key = "sk-ant-..."

[vertex]                   # provider = "vertex" 时；不填则读 ANTHROPIC_VERTEX_PROJECT_ID / CLOUD_ML_REGION
# project = "my-gcp-project"
# region = "global"
```

- **发出去的是什么**：每小时一批新消息的原文（带发送人、会话名、时间），加上最近的话题列表。`[summary] local_only_sources` 里的来源只在本地检索，不发。
- **大概多少钱**：按作者实际用量估算，一周约 1000 条 Slack 消息、67 个有消息的小时：Opus 5.5 约 **$2 / 周**，Sonnet 5.5 约 **$1 / 周**。消息越多越贵，大致成正比。
- 调用连续失败会在菜单栏和通知里提醒，不影响采集。

## 关于 Slack 的登录方式（请读）

Slack 插件**读取 Slack 桌面端本地保存的登录 cookie**（从钥匙串取解密密钥），用它换取会话 token 调 Slack API。这样不需要在你的 workspace 里装 Slack App，但：

- 这**不是 Slack 官方支持的接入方式**，Slack 随时可能改变机制让它失效；
- 可能**不符合你公司的 IT / 安全规定**，企业版 workspace 尤其要先确认；
- cookie 只在内存里使用；换到的 token 缓存在 `state/slack/tokens.json`（权限 0600）。

只想采集部分 workspace：在 `config.toml` 写 `[slack] workspaces = ["名字或 team id 或域名"]`。

## 可选：deja（agent 会话历史）

memlog 管「人和事」（聊天、ticket），代码和报错的历史交给 [deja-vu](https://github.com/vshulcz/deja-vu)：它索引你在 Claude Code、Codex、Cursor 里的历史会话。装了 deja，memlog 的检索会多一层「session」结果，`get_context("session:<id>")` 也能直接打开会话。

```bash
brew install vshulcz/tap/deja-vu
```

> ⚠️ Homebrew 官方源里另有一个同名的 `deja`（zsh 自动补全工具，与此无关），两者抢同一个命令名。**一定要用上面带 tap 的命令**，`brew install deja` 会装错。

memlog 会给 deja 单独建一份索引（约 80MB，在 memlog 数据目录下），不和你自己用的 deja 抢锁。不装 deja 一切照常，只是没有 session 这一层。

## 安装

**给人看的简版**：

```bash
git clone <this repo> memlog && cd memlog
python3.12 -m venv .venv && .venv/bin/pip install -e .
zsh sensors/build.sh keychain menubar          # 编译钥匙串读取器和菜单栏
.venv/bin/memlog install-launchd               # 后台运行核心和菜单栏
claude mcp add -s user memlog -- "$PWD/.venv/bin/memlog" mcp
.venv/bin/memlog doctor                        # 全绿 / 只剩提示就装好了
```

然后在 `~/memlog-vault/memlog/白名单.md` 里勾选要采集的频道。

**完整步骤**（含 hook、Jira、Ollama、deja、每一步怎么验证）见 [AGENT_INSTALL.md](AGENT_INSTALL.md)。它写给 agent 照着执行：把这个文件交给你的 Claude Code，让它帮你装。

## 常用命令

| 命令 | 作用 |
|---|---|
| `memlog doctor` | 一次检查采集、检索、hook、MCP 是否正常 |
| `memlog status` | 各来源最近一次成功 / 失败 |
| `memlog once slack` | 立刻采一轮 Slack |
| `memlog pause 1h` / `memlog resume` | 暂停 / 恢复采集 |
| `memlog forget …` | 彻底删除某个来源 / 会话 / 时间段的数据 |
| `memlog setting summary on\|off` | 开关云端大模型归类 |

## 其他来源

核心是按插件设计的：`plugins/<名字>/manifest.toml` + 一个输出 JSON 行的脚本。作者自己还接了 QQ、微信、当面对话录音和 agent 会话，这些插件涉及非官方的本地数据读取或录音同意问题，**没有包含在开源版里**，所以代码里能看到这些来源的名字。不接入它们不影响任何功能。

## 开发

```bash
.venv/bin/pip install pytest
.venv/bin/pytest -q
```

代码注释和提示词是中文的。

## License

MIT
