# memlog 安装指南（给 agent 执行）

这份文档写给 Claude Code、Cursor、Codex 这类 agent：用户让你安装 memlog，你按顺序执行。

## 执行规则

- **按顺序做**。每一步做完先跑「验证」，通过了再做下一步。不通过就看「失败时」；还解决不了就停下来，把命令和输出告诉用户。
- **【问用户】** 的步骤先问再做，不要替用户决定。
- **【用户操作】** 的步骤要用户本人在屏幕上点击或输入，你做不了：说清楚要点什么，等用户说完成。
- 不要手工改 agent 的配置文件，接线由第 5 步的 `memlog install` 完成。
- 不要把用户的聊天内容、token、邮箱贴进任何外部服务。
- 下面的命令用到两个变量。你的 shell 不一定保留上一条命令的状态，所以**每条命令前都先赋值**（把第一行换成仓库的真实绝对路径）：

  ```bash
  REPO=/仓库的绝对路径
  DATA="$HOME/Library/Application Support/memlog"
  ```

  没赋值就运行，`cd "$REPO"` 不会报错，命令会跑在别的目录里。
- `memlog` 命令没有装进 PATH，一律写 `"$REPO/.venv/bin/memlog"`（下文简写成 `.venv/bin/memlog`，前面都带 `cd "$REPO"`）。
- 仓库目录装好以后不要移动或删除：后台任务和 agent 里登记的都是这个目录下的绝对路径。移动了就在新位置重新运行第 4、5 步。

## 0. 前提检查

```bash
sw_vers -productName                                    # 必须是 macOS
python3.12 --version || python3.13 --version || python3.14 --version
xcode-select -p                                         # Swift 编译器（Command Line Tools）
ls "$HOME/Library/Application Support/Slack/Cookies"    # Slack 桌面端装过并登录过
```

- 验证：第一条输出 `macOS`；第二条至少打印出一个 3.12 以上的版本号（前面几个报 command not found 没关系）；后两条打印出路径。
- 失败时：
  - 不是 macOS：停下来告诉用户，memlog 目前只支持 macOS。
  - 没有 Python 3.12 以上：`brew install python@3.12`（没有 Homebrew 就从 python.org 装）。
  - 没有 Command Line Tools：`xcode-select --install`，会弹窗，【用户操作】点「安装」。
  - 没有 Slack 的 Cookies 文件：【用户操作】安装 Slack 桌面端并登录要采集的 workspace。要用 slack.com 下载的版本；App Store 版把数据放在别的位置，memlog 读不到。

**【问用户】** 把下面两点讲给用户，得到确认再继续：

1. memlog 读的是 Slack 桌面端保存在本机的登录 cookie。这不是 Slack 官方支持的接入方式，可能不符合用户公司的 IT 规定（见 README「关于 Slack 的登录方式」）。
2. 数据默认只存在本机。

## 1. 安装 Python 包

```bash
cd "$REPO"
python3.12 -m venv .venv          # 版本号用第 0 步实际找到的
.venv/bin/pip install -e .
```

- 验证：`.venv/bin/memlog --help` 列出 `run`、`install`、`doctor`、`mcp` 等子命令。
- 失败时：把 pip 的完整报错给用户看。直接依赖只有 numpy、mcp、anthropic（会带进来几十个间接依赖），都有现成的安装包，正常不需要编译。

## 2. 编译钥匙串读取器和菜单栏

```bash
cd "$REPO" && zsh sensors/build.sh keychain menubar
```

- 验证：输出 `built bin/memlog-keychain` 和 `built bin/memlog-menubar`。中间夹着的 `replacing existing signature` 是正常的。
- 失败时：`swiftc: command not found` 就回第 0 步装 Command Line Tools。没有签名证书时脚本自动用 ad-hoc 签名，这是正常的。

## 3. 第一次读 Slack

```bash
cd "$REPO" && .venv/bin/memlog once slack
```

**【用户操作】** 这条命令会弹出钥匙串对话框：「memlog-keychain 想访问 Slack Safe Storage」。请用户输入 Mac 登录密码，点 **「始终允许」**（英文系统是 **Always Allow**）。点「拒绝」或只点「允许」，后台采集会一直失败或反复弹窗。

运行之前先告诉用户会弹窗。命令会一直等到用户点完才继续，第一次还要一两分钟取登录信息、列出全部会话，给它至少 5 分钟的超时。

- 验证：退出码 0，输出的字典里有 `'outcome': 'ok'`。这时 `stored` 是 0 属于正常：白名单还没生成，什么都不会存。
- 失败时：
  - 输出里有 `keychain`：用户点了拒绝，重新运行再点一次。
  - 输出里有 `no d cookie`：Slack 桌面端没登录，【用户操作】登录后重试。
  - 只想采部分 workspace：见「可选配置」。

## 4. 后台运行

```bash
cd "$REPO" && .venv/bin/memlog install-launchd
```

- 运行之前：`launchctl list | grep com.memlog` 如果已经有输出，说明这台机器上装过 memlog（可能来自另一个目录）。这条命令会用当前目录的替换它，**【问用户】** 确认后再运行。
- 验证：`launchctl list | grep com.memlog` 能看到 `com.memlog.daemon` 和 `com.memlog.menubar`。再请用户看一眼菜单栏有没有出现 memlog 图标。
- 失败时：看 `$DATA/logs/daemon.log` 最后 50 行。
- 重新安装：再运行一次这条命令就行，它会先停掉旧的。

## 5. 接进 agent

```bash
cd "$REPO" && .venv/bin/memlog install
```

这条命令给本机装了的 Claude Code、Cursor、Codex 各注册一个 memlog 的 MCP 服务，并加上两个 hook（会话开始、提交提问）。「装了」是看 `~/.claude`、`~/.cursor`、`~/.codex` 这三个目录在不在，不在的不会出现在输出里。

默认三个都接。用户只想接其中几个，就写名字：`.venv/bin/memlog install claude-code cursor`。只要 MCP 不要 hook：加 `--no-hooks`。

它改的文件（原来就有的文件，第一次改之前备份成 `<文件名>.memlog-bak`；重复运行不会重复写）：

| agent | MCP | hook |
|---|---|---|
| Claude Code | `~/.claude.json` | `~/.claude/settings.json` |
| Cursor | `~/.cursor/mcp.json` | `~/.cursor/hooks.json` |
| Codex | `~/.codex/config.toml` | `~/.codex/hooks.json` |

- 验证：每个 agent 一行 `✅`；`.venv/bin/memlog doctor` 里 Claude Code 和 Cursor 的「接入 …」是 ✅，Codex 在用户确认 hook 之前是 ⚠️（见下面）。
- 失败时：某一行是 `❌`，后面写着原因（多半是那个配置文件本身不是合法的 JSON / TOML）。把原因告诉用户，修好那个文件后重新运行；不要自己重写用户的配置文件。
- **【用户操作】（只有 Codex）** Codex 不运行没确认过的 hook。下次打开 Codex 时会提示 **Hooks need review**，请用户选 **Trust all and continue**。确认之前 `doctor` 会提示「hook 还没在 Codex 里确认」，MCP 不受影响。
- 提醒用户：已经开着的 agent 会话要重开（Claude Code 里也可以运行 `/mcp` 重连）才能用上 memlog。你自己当前这个会话也一样，看不到刚注册的工具是正常的。
- 说明：两个 hook 做同一件事：对话里（或当前目录名里）出现 ticket 号时，把相关的聊天原文加进上下文。ticket 号靠 Jira 的项目清单识别，所以**没接 Jira（见「可选」）时 hook 什么都不做**。出任何错都静默退出，不会挡住对话。

## 6. 选择要采集的会话

白名单文件由后台进程生成，第 4 步装好后 1～2 分钟出现，里面列出用户能看到的全部 Slack 频道和私聊。检查它在不在：

```bash
ls "$HOME/memlog-vault/memlog/白名单.md"
```

过了 5 分钟还没有，按第 4 步「失败时」看日志。文件里每个会话一行，像这样：

```markdown
- [ ] general <!-- slack:C0AAAAAAA01 -->
- [x] team-backend <!-- slack:C0BBBBBBB02 -->
```

**【问用户】** 要采集哪些频道或私聊。有三种做法，让用户选：他自己用编辑器打开这个文件改；在菜单栏面板的「白名单」页里勾；或者告诉你要哪些，你来改对应的行（只动方括号里的标记，别的不动）。

标记：`[x]` 全部采，`[~]` 只采和我相关的（@我、我发的、我参与的 thread），`[ ]` 不采。把一行整个删掉 = 这个会话拉黑，@我 的消息也不采，以后也不再列出来。

- 验证：保存后运行 `.venv/bin/memlog whitelist-sync`，再运行 `.venv/bin/memlog once slack`。勾选的会话最近有消息的话，输出里 `stored` 大于 0；最近没人说话就还是 0，这不算失败。

## 7. 最终检查

```bash
cd "$REPO" && .venv/bin/memlog doctor
```

- 验证：没有 ❌（退出码 0；有 ❌ 时退出码是 1）。这些 ⚠️ 是正常的：磁盘提示、没装 Ollama、用户选择不接的 agent、Codex 的 hook 还没确认、白名单还没生成或一个会话都没勾。
- 向用户报告：装了哪些、跳过了哪些、`doctor` 的结果，以及怎么用：新开一个 agent 会话，直接问「XX 上次在 Slack 说了什么」「我有哪些没读的消息」。

到这里核心功能就装好了。下面每一项都是可选的，**【问用户】** 要不要，不要就跳过。

## 可选：deja（agent 会话历史）

memlog 管聊天和 ticket；代码、报错的历史交给 [deja-vu](https://github.com/vshulcz/deja-vu)。装了它，memlog 能按会话 id 打开 agent 会话（`get_context("session:<id>")`）。memlog 的检索结果里不会出现 agent 会话；要搜会话内容，用 deja 自己的工具（见本节最后一条）。

```bash
brew install vshulcz/tap/deja-vu
deja --version
```

⚠️ 一定要用带 tap 的命令：Homebrew 官方源里的 `deja` 是另一个不相关的 zsh 工具，会抢同一个命令名。如果 `brew install` 报 `deja` 冲突，说明已经装了那个，**【问用户】** 是否卸载它（`brew uninstall deja`）。

- 验证：`deja --version` 输出形如 `deja 0.23.0`，并且 `deja --help` 的第一行是 `deja - persistent memory for coding agents`（另一个同名工具没有这一行）。memlog 第一次用到它时会在 `$DATA/deja-index/` 建自己的一份索引（约 80MB），不和用户自己用的 deja 抢锁。
- 想让 deja 自己也接进 agent：`deja install --auto`，这是 deja 自己的功能，和 memlog 无关。

## 可选：语义检索（Ollama）

大约占 1.2GB 磁盘。不装就只有关键词检索。

```bash
brew install ollama && brew services start ollama
ollama pull bge-m3
```

- 验证：`.venv/bin/memlog doctor` 里「向量模型（Ollama）」是 ✅。

## 可选：Jira（默认停用）

需要 Atlassian 站点名（如 `acme`，即 `acme.atlassian.net`）、登录邮箱和 API token（在 https://id.atlassian.com/manage-profile/security/api-tokens 创建）。token 不要让用户贴在对话里：你先建好文件、写好下面这段的前两行，**【用户操作】** 请用户自己打开文件填 `token`。

```bash
touch "$DATA/config.toml" && chmod 600 "$DATA/config.toml"
```

```toml
[jira]
site = "acme"
email = "me@example.com"
token = "..."
```

```bash
cd "$REPO" && .venv/bin/memlog source jira on && .venv/bin/memlog once jira
```

- 验证：`once jira` 输出的字典里有 `'outcome': 'ok'`；过一两分钟白名单文件里出现 Jira 项目，按第 6 步的方式勾选。
- 失败时：401 是邮箱或 token 不对；404 是站点名不对。

## 可选：只采部分 Slack workspace

在 `$DATA/config.toml` 里写（文件不存在就新建）：

```toml
[slack]
workspaces = ["workspace 名字、team id 或域名"]   # 不写就采所有已登录的 workspace
```

## 可选：云端大模型归类（默认关）

先向用户说明：打开后，memlog 每小时把聊天原文发给所选的大模型，做 ticket / 话题归类。要确认用户的公司允许这样做。用户同意才打开：

```bash
cd "$REPO" && .venv/bin/memlog setting summary on
```

用哪家模型、怎么配，见 README「云端大模型」一节（默认的 `claude-code` 要求本机装了并登录了 Claude Code 的命令行）。配好后用 `.venv/bin/memlog llm-test` 试一次。

## 卸载

```bash
cd "$REPO"
.venv/bin/memlog uninstall            # 从 agent 里撤掉 MCP 和 hook
.venv/bin/memlog uninstall-launchd    # 停掉后台进程和菜单栏
# 数据：rm -rf "$HOME/Library/Application Support/memlog" "$HOME/memlog-vault"（先问用户）
```

- 验证：`.venv/bin/memlog doctor` 里各 agent 显示「MCP 没注册，hook 没接」；`launchctl list | grep com.memlog` 没有输出。
- 安装时留下的 `*.memlog-bak` 备份不会自动删。
