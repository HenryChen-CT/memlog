# Codex、Antigravity

客户端接入与历史采集相互独立。安装 MCP 后可以查询已经入库的其他来源；要让其他客户端也能查到本机对话，需单独开启相应数据源。

| 客户端参数 | 会话来源 | MCP 配置 | Hook 配置及事件 |
| --- | --- | --- | --- |
| `codex` | `codex-session` | `~/.codex/config.toml` | `~/.codex/hooks.json`，SessionStart、UserPromptSubmit |
| `antigravity` | `antigravity-session` | `~/.gemini/config/mcp_config.json` | `~/.gemini/config/hooks.json`，SessionStart、PreInvocation |

## 注册和验证

在已安装的 Python 环境中运行。指定需要接入的客户端；省略名称时检测本机客户端。仅有 `~/.gemini` 目录不会注册 Antigravity。首次使用尚无检测标记时可显式指定客户端。

```sh
memlog install codex antigravity
memlog doctor
```

只需要查询时，首次安装可用 `memlog install --no-hooks antigravity`，不会删除已有 Hook。修改已有配置前首次备份到同目录的 `.memlog-bak`。配置必须为合法 JSON 或 TOML。重新连接 MCP 或重开客户端，按客户端提示审核 Hook。doctor 检查配置，无法保证客户端已经信任并执行。

工单召回需要配置 [ticket 前缀](../AGENT_INSTALL.md)。Antigravity 的 PreInvocation 可能在一个用户回合内多次触发，沿用每会话每工单一次的去重。参见 [Antigravity Hooks](https://antigravity.google/docs/hooks/)。

## 明确允许后采集

以下两个来源初始均关闭。每个来源只有一个 history 单元，放行会导入该来源可见的全部历史，包括同一系统用户目录下不同登录账号的记录。样例选择 Codex，其他来源替换第一行即可。

```sh
src=codex-session
memlog source "$src" on
memlog once "$src"
memlog whitelist "$src" history all
memlog once "$src"
memlog search "示例关键词" --source "$src"
memlog search "示例关键词" --source session
```

第一次轮询登记单元，授权后再次轮询才读正文。可在另一个客户端调用 search_memory，指定 source 或用 session 跨会话来源检索。未命中时检查本地文件、白名单和 memlog status。正常轮询间隔为 180 秒。

- Codex 从 CODEX_HOME（默认 ~/.codex）的 sessions 与 archived_sessions 读取 rollout-*.jsonl 中的 response_item 消息。跳过系统、开发者、工具、推理事件和进度消息。后台进程也需要能看到自定义 CODEX_HOME。
- Antigravity 扫描 ~/.gemini 下 antigravity、antigravity-ide 和 antigravity-cli 的 brain/*/.system_generated/logs/transcript.jsonl，只读取 USER_INPUT 和 PLANNER_RESPONSE 的正文。不解析专有数据库或旧版二进制会话。

项目排除规则仅在能识别项目时生效（Codex 的 cwd）。Antigravity 记录未提供可靠项目路径，无法做项目级排除。Codex、Antigravity 按追加日志处理。原地重写、轮转和删除原文件不能保证撤回旧记录。文本过滤无法保证移除全部敏感信息。检索或 Hook 注入的片段可能随请求交给客户端模型。

## 停用

```sh
memlog source "$src" off
memlog forget --source "$src" --dry-run
memlog uninstall antigravity
```

停用来源会停止后续采集。dry-run 仅预览清理范围。卸载客户端接入仅移除 memlog 条目，不清除已有历史。
