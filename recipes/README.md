# memlog 社区插件蓝图（L2 Recipes）

`recipes/` 存放 memlog 的 **L2 社区插件蓝图**：它们不被 `memlog` 核心自动扫描或启用，而是作为**参考实现 + Agent 安装说明书**存在。

## 两层插件分工

| 层级 | 目录 | 定位 | 是否纳入 git 跟踪 |
|---|---|---|---|
| **L1 内置核心** | `plugins/`（`claude-session`、`cursor-session`、`copilot-session`、`jira`、`murmur`） | 跨平台稳定或零侵入核心来源，随版本更新 | 是 |
| **L2 社区蓝图** | `recipes/<name>/` | 需要本地凭据提取、特定桌面端适配或按需定制的数据源蓝图 | 是（蓝图源码与文档） |
| **已安装的 L2 / 自定义插件** | `plugins/<name>/`（由用户或 Agent 安装） | 核心实际加载执行的插件副本 | **否**（`.gitignore` 忽略，升级核心不覆盖） |

## 如何使用一份蓝图

直接对你的编码 Agent（Claude Code / Cursor / Codex）说：

> 请阅读 `recipes/<name>/RECIPE.md`，帮我把这个数据源安装到 `plugins/<name>/` 并完成验收。

Agent 会按 `RECIPE.md` 完成：
1. 核对前置条件、系统依赖与已知环境坑；
2. 将参考实现复制到 `plugins/<name>/`（或按你的本机环境调整适配）；
3. 引导你完成必须由本人操作的步骤（如钥匙串授权、退出桌面端、扫码取 key、填 token、选白名单）；
4. 执行验收命令并确认入库正常。

## 现有蓝图

| 蓝图 | 适用平台 | 说明 |
|---|---|---|
| [`slack/`](slack/RECIPE.md) | macOS / Windows | 通过 Slack 桌面端本地登录凭据或手工凭据增量采集频道、私聊、thread 与图片 OCR |
| [`qqdb/`](qqdb/RECIPE.md) | macOS | 读取 QQ 桌面端本地加密数据库（SQLCipher），可选本机 Apple Vision 图片 OCR |
| [`markdown-notes/`](markdown-notes/RECIPE.md) | macOS / Windows / Linux | 跨平台最小样板：将任意本地 Markdown / Obsidian 笔记目录按修改时间增量接入 memlog |

## 贡献新蓝图

复制 [`_TEMPLATE.md`](_TEMPLATE.md) 为 `recipes/<your-source>/RECIPE.md`，附上最小可运行参考实现（`manifest.toml`、`plugin.py`、`test_*.py`，全部测试必须使用虚构数据，不含真实人名、频道或票号），并确保 `pytest -q` 全量通过。
