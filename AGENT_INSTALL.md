# memlog 安装指南（给 agent 执行）

这份文档写给 Claude Code 等 agent：用户把它交给你，你按顺序执行，帮用户装好 memlog。

## 执行规则

- **按顺序做**，每一步做完先跑「验证」，通过了再做下一步。验证不通过就看「失败时」，还解决不了就停下来，把命令和输出告诉用户。
- 标着 **【问用户】** 的步骤必须先问用户再做，不要替用户决定。
- 标着 **【用户操作】** 的步骤需要用户本人在屏幕上点击或登录，你做不了：说清楚要点什么，等用户说完成。
- 不要改这份文档里没提到的系统设置。不要把用户的聊天内容、token、邮箱贴进任何外部服务。
- 下文用 `$REPO` 指 memlog 仓库的绝对路径（clone 下来的目录），`$DATA` 指 `~/Library/Application Support/memlog`。

## 0. 前提检查

```bash
sw_vers -productName                     # 必须是 macOS
python3.12 --version || python3.13 --version || python3.14 --version
xcode-select -p                          # 需要 Swift 编译器（Command Line Tools）
ls "$HOME/Library/Application Support/Slack/Cookies"   # Slack 桌面端已安装并登录过
which claude                             # Claude Code CLI
```

- 验证：五条都有正常输出。
- 失败时：
  - 没有 Python 3.12+：`brew install python@3.12`。
  - 没有 Command Line Tools：`xcode-select --install`，这一步会弹窗，【用户操作】点「安装」。
  - 没有 Slack Cookies：【用户操作】安装 Slack 桌面端并登录要采集的 workspace。
  - 没有 claude：本文档默认用户在用 Claude Code；没有就停下来问用户。

**【问用户】** 先把下面两点讲给用户，得到确认再继续：
1. memlog 读的是 Slack 桌面端本地保存的登录 cookie，这不是 Slack 官方支持的接入方式，可能不符合用户公司的 IT 规定（README「关于 Slack 的登录方式」）。
2. 数据默认只存在本机。

## 1. 安装 Python 包

```bash
cd "$REPO"
python3.12 -m venv .venv          # 版本号用第 0 步实际找到的
.venv/bin/pip install -e .
```

- 验证：`.venv/bin/memlog --help` 列出 `run`、`doctor`、`mcp` 等子命令。
- 失败时：pip 报编译错误，就把完整报错给用户看。memlog 只依赖 numpy、mcp、anthropic，正常不需要编译。

## 2. 编译钥匙串读取器和菜单栏

```bash
cd "$REPO" && zsh sensors/build.sh keychain menubar
```

- 验证：输出 `built bin/memlog-keychain` 和 `built bin/memlog-menubar`，`ls bin/` 能看到这两个文件。
- 失败时：`swiftc: command not found` 就回到第 0 步装 Command Line Tools。没有签名证书时脚本会自动改用 ad-hoc 签名，这是正常的。

## 3. 第一次读 Slack（需要用户点钥匙串弹窗）

```bash
cd "$REPO" && .venv/bin/memlog once slack
```

**【用户操作】** 这条命令会弹出钥匙串对话框，询问「memlog-keychain 想访问 Slack Safe Storage」。告诉用户：输入 Mac 登录密码，点 **「始终允许」**。点「拒绝」或「允许」（不是始终），后台采集就会一直失败或反复弹窗。

- 验证：命令退出码为 0，输出是一个字典，里面有 `'outcome': 'ok'`；`.venv/bin/memlog status` 里 slack 有最近成功时间。这时 `stored` 是 0 属于正常：还没勾选任何会话。
- 失败时：
  - 输出里有 `keychain`：用户点了拒绝，重新运行这条命令再点一次。
  - 输出里有 `no d cookie`：Slack 桌面端没登录，【用户操作】登录后重试。
  - 输出里有 `NoWorkspace` 或 workspace 相关的报错：如果用户只想采部分 workspace，见第 8 步。

## 4. 后台运行

```bash
cd "$REPO" && .venv/bin/memlog install-launchd
```

- 验证：`launchctl list | grep com.memlog` 能看到 `com.memlog.daemon` 和 `com.memlog.menubar`，菜单栏出现 memlog 图标。
- 失败时：看 `$DATA/logs/daemon.log` 最后 50 行。
- 已经装过、重新安装：直接再运行一次这条命令就行，它会先停掉旧的再装新的。

## 5. 接入 Claude Code：MCP

```bash
claude mcp add -s user memlog -- "$REPO/.venv/bin/memlog" mcp
```

- 验证：`claude mcp list` 里 memlog 显示已连接。
- 提醒用户：已经开着的 Claude Code 会话要重启，或者运行 `/mcp` 重连，才能用上新工具。

## 6. 接入 Claude Code：主动注入 hook（推荐）

**先把下面 JSON 里两处 `$REPO` 换成仓库的真实绝对路径**（例如 `/Users/me/memlog`）。原样粘贴 `$REPO` 的话，hook 不会报错，但永远不会生效。

然后在 `~/.claude/settings.json` 的 `hooks` 里**加上**这两项。如果已经有 `SessionStart` / `UserPromptSubmit`，就把条目追加到原来的数组里，不要覆盖用户已有的 hook。改之前先备份这个文件。

```json
{
  "hooks": {
    "SessionStart": [
      {"hooks": [{"type": "command", "command": "$REPO/.venv/bin/python -I -m memlog.hook session-start", "timeout": 5}]}
    ],
    "UserPromptSubmit": [
      {"hooks": [{"type": "command", "command": "$REPO/.venv/bin/python -I -m memlog.hook prompt", "timeout": 5}]}
    ]
  }
}
```

- 验证（三条都要过）：
  - `python3 -m json.tool ~/.claude/settings.json > /dev/null` 不报错；
  - `grep -c "$REPO/.venv/bin/python -I -m memlog.hook" ~/.claude/settings.json` 输出 2（这里的 `$REPO` 是 shell 变量，要先设成真实路径）；
  - 手动跑一次：`echo '{"session_id":"t1","cwd":"/tmp","prompt":"hello"}' | "$REPO/.venv/bin/python" -I -m memlog.hook prompt; echo $?`，输出 `0`。
- 说明：hook 出任何错都会静默退出，不会挡住对话。只有 Jira 开着（第 9 步）、能识别 ticket 号时，它才会注入内容。

## 7. 选择要采集的会话

白名单文件由核心进程生成。第 4 步装好后等 1～2 分钟，文件里会列出用户能看到的全部 Slack 频道和私聊。文件还不存在，就再等一会儿，或者按第 4 步「失败时」看日志。文件出来后打开：

```bash
open "$HOME/memlog-vault/memlog/白名单.md"
```

**【问用户】** 要采集哪些频道或私聊。标记规则：`[x]` 全部采，`[~]` 只采和我相关的（@我、我发的、我参与的 thread），`[ ]` 不采。删掉一行表示以后不再提示。可以用户自己改；用户让你改的话，你就按他说的改对应行的标记，别的不动。

- 验证：保存后运行 `.venv/bin/memlog whitelist-sync`，再运行 `.venv/bin/memlog once slack`，输出里 `stored` 大于 0。
- 想在 Claude Code 里试检索：当前会话看不到刚注册的 MCP 工具，要请用户新开一个会话（或运行 `/mcp` 重连）后再问。

## 8. 可选配置：`$DATA/config.toml`

文件不存在就新建。只写用户需要的段落：

```toml
[slack]
workspaces = ["workspace 名字、team id 或域名"]   # 不写就采所有已登录的 workspace
```

## 9. 可选：Jira（默认停用）

**【问用户】** 要不要接 Jira。要的话，请用户提供 Atlassian 站点名（如 `acme`，即 `acme.atlassian.net`）、登录邮箱，以及 API token（在 https://id.atlassian.com/manage-profile/security/api-tokens 创建）。

先收紧文件权限，再写 token：

```bash
touch "$HOME/Library/Application Support/memlog/config.toml"
chmod 600 "$HOME/Library/Application Support/memlog/config.toml"
```

把下面这段追加进 `$DATA/config.toml`：

```toml
[jira]
site = "acme"
email = "me@example.com"
token = "..."
```

```bash
cd "$REPO" && .venv/bin/memlog source jira on && .venv/bin/memlog once jira
```

- 验证：`memlog status` 里 jira 成功；白名单文件里出现 Jira 项目，按第 7 步的方式勾选。
- 失败时：401 是邮箱或 token 不对；404 是站点名不对。

## 10. 可选：语义检索（Ollama）

**【问用户】** 要不要装（大约占 1.2GB 磁盘）。要的话：

```bash
brew install ollama && brew services start ollama
ollama pull bge-m3
```

- 验证：`memlog doctor` 里「向量模型（Ollama）」是 ✅。不装的话这一项是提示，不影响使用。

## 11. 可选：deja（agent 会话历史）

**【问用户】** 要不要装。要的话：

```bash
brew install vshulcz/tap/deja-vu
deja --version
```

⚠️ 一定要用带 tap 的命令：Homebrew 官方源的 `deja` 是另一个不相关的 zsh 工具，会和它抢同一个命令名。如果 `brew install` 报 `deja` 冲突，就说明已经装了那个，【问用户】是否卸载它（`brew uninstall deja`）。

- 验证：`deja --version` 输出 deja-vu 的版本；memlog 第一次用到 deja 时，会在 `$DATA/deja-index/` 建自己的索引。

## 12. 可选：云端大模型归类（默认关）

**【问用户】** 先说明：打开后，memlog 会每小时把聊天原文发给 Claude，做 ticket / 话题归类，按 README 的估算，每周大约 $1–2。要确认用户的公司允许这样做。用户同意才打开：

```bash
cd "$REPO" && .venv/bin/memlog setting summary on
```

默认经本机 `claude -p` 调用，不用另外配置。想改成直接调 API 或走 Vertex，见 README「云端大模型」一节。

## 13. 最终检查

```bash
cd "$REPO" && .venv/bin/memlog doctor
```

- 验证：没有 ❌。以下 ⚠️ 是正常的：磁盘提示、没装 Ollama、用户选择不接的部分。
- 最后向用户报告：装了哪些、跳过了哪些、`doctor` 的结果，以及怎么用：在 Claude Code 里直接问「XX 上次在 Slack 说了什么」。

## 卸载

```bash
cd "$REPO" && .venv/bin/memlog uninstall-launchd
claude mcp remove -s user memlog
# 删掉 ~/.claude/settings.json 里的两条 memlog hook
# 数据：rm -rf "$HOME/Library/Application Support/memlog" "$HOME/memlog-vault"（先问用户）
```
