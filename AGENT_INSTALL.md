# memlog 安装指南（给 agent 执行）

这份文档写给 Claude Code、Cursor、Codex 这类 agent：用户让你安装 memlog，你按顺序执行。

## 执行规则

- **安装来源与升级边界**：
  - 优先使用 [GitHub Releases](https://github.com/HenryChen-CT/memlog/releases) 的官方发行包 `memlog-<version>.tar.gz`（含 `update-manifest.json`，校验 `SHA256SUMS.txt` 后解压到**新的独立目录**）；只有这种方式支持后续菜单栏 / `memlog update` 一键更新。
  - 若当前尚无对应 Release，或用户明确要基于源码开发，可使用 `git clone`；**macOS 上 `git` 检出目录不支持一键自动升级**（更新器会主动拦截，避免工作树永久变脏），后续请用 `git pull` 更新。
  - **迁移旧安装时严禁覆盖旧目录**：从旧版无清单安装或 `git` 安装迁到发行包时，必须解压到新目录、保留自定义插件 `plugins/<custom>/`，在新目录重跑第 1、2、5、6 步并验证 `doctor`（数据在 `$DATA` 和 `~/memlog-vault` 中自动保留）。
- **按顺序做**。每一步做完先跑「验证」，通过了再做下一步。不通过就看「失败时」；还解决不了就停下来，把命令和输出告诉用户。
- **【问用户】** 的步骤先问再做，不要替用户决定。
- **【用户操作】** 的步骤要用户本人在屏幕上点击或输入，你做不了：说清楚要点什么，等用户说完成。
- 不要手工改 agent 的配置文件，接线由第 6 步的 `memlog install` 完成。
- 不要把用户的聊天内容、token、邮箱贴进任何外部服务。
- 下面的命令用到两个变量。你的 shell 不一定保留上一条命令的状态，所以**每条命令前都先赋值**（把第一行换成仓库的真实绝对路径）：

  - **macOS（zsh / bash）**：

    ```bash
    REPO=/仓库的绝对路径
    DATA="$HOME/Library/Application Support/memlog"
    ```

  - **Windows（PowerShell）**：

    ```powershell
    $REPO = "C:\仓库的绝对路径"
    $DATA = "$env:LOCALAPPDATA\memlog"
    ```

  没赋值就运行，`cd "$REPO"` 不会报错，命令会跑在别的目录里。
- `memlog` 命令没有装进 PATH：macOS 一律写 `"$REPO/.venv/bin/memlog"`（下文简写成 `.venv/bin/memlog`），Windows 一律写 `"$REPO\.venv\Scripts\memlog"`。
- 仓库目录装好以后不要移动或删除：后台任务和 agent 里登记的都是这个目录下的绝对路径。移动了就在新位置重新运行第 5、6 步。

## 0. 前提检查

### macOS

```bash
sw_vers -productName                                    # 必须是 macOS
python3.12 --version || python3.13 --version || python3.14 --version
xcode-select -p                                         # Swift 编译器（Command Line Tools）
ls "$HOME/Library/Application Support/Slack/Cookies"    # Slack 桌面端装过并登录过
```

- 验证：第一条输出 `macOS`；第二条至少打印出一个 3.12 以上的版本号（前面几个报 command not found 没关系）；后两条打印出路径。
- 失败时：
  - 没有 Python 3.12 以上：`brew install python@3.12`（没有 Homebrew 就从 python.org 装）。
  - 没有 Command Line Tools：`xcode-select --install`，会弹窗，【用户操作】点「安装」。
  - 没有 Slack 的 Cookies 文件：【用户操作】安装 Slack 桌面端并登录要采集的 workspace。要用 slack.com 下载的版本；App Store 版把数据放在别的位置，memlog 读不到。

### Windows（PowerShell）

```powershell
py -3.12 --version                                      # 需 Python 3.12+
Test-Path "$env:APPDATA\Slack\Network\Cookies"          # 如要采 Slack，检查桌面端是否装过并登录
```

- Windows 支持核心后台、MCP、CLI、本地 Web UI（`memlog ui`）与 Slack（文字）/ Jira / Claude Code / Cursor / Copilot 来源（暂不含 QQ 本地库采集与图片 OCR）。
- 直接跳过第 2 步（Swift 编译钥匙串和菜单栏仅 macOS 需要），第 5 步改用 `memlog install-service`（或直接运行 `memlog run`），安装完成后可用 `memlog ui` 打开本地网页控制台。
- Windows 通过 `git clone` 安装（保持在 `main` 分支），后续用托盘「检查更新」或 `memlog update apply` 升级；提示依赖有变化时按提示手动 `git pull` 并重装依赖。

**【问用户】** 把下面两点讲给用户，得到确认再继续：

1. memlog 读的是 Slack 桌面端保存在本机的登录 cookie。这不是 Slack 官方支持的接入方式（见 README「关于 Slack 的登录方式」）。
2. 数据默认只存在本机。

## 1. 安装 Python 包

**macOS**：

```bash
cd "$REPO"
python3.12 -m venv .venv          # 版本号用第 0 步实际找到的
.venv/bin/pip install -e .
```

**Windows（PowerShell）**：

```powershell
cd "$REPO"
py -3.12 -m venv .venv
.venv\Scripts\pip install -e .
```

- 验证：`.venv/bin/memlog --help`（Windows：`.venv\Scripts\memlog --help`）列出 `run`、`ui`、`install`、`install-service`、`doctor`、`mcp` 等子命令。
- 失败时：把 pip 的完整报错给用户看。直接依赖只有 numpy、mcp（会带进来一些间接依赖），都有现成的安装包，正常不需要编译。

## 2. 编译钥匙串读取器和菜单栏（仅 macOS，Windows 跳过）

```bash
cd "$REPO" && zsh sensors/build.sh keychain menubar
```

- 验证：输出 `built bin/memlog-keychain` 和 `built bin/memlog-menubar`。中间夹着的 `replacing existing signature` 是正常的。
- 失败时：`swiftc: command not found` 就回第 0 步装 Command Line Tools。没有签名证书时脚本自动用 ad-hoc 签名，这是正常的。

## 3. 第一次读 Slack

```bash
cd "$REPO" && .venv/bin/memlog source slack on && .venv/bin/memlog once slack
```

**【用户操作】** 这条命令会弹出钥匙串对话框：「memlog-keychain 想访问 Slack Safe Storage」。请用户输入 Mac 登录密码，点 **「始终允许」**（英文系统是 **Always Allow**）。点「拒绝」或只点「允许」，后台采集会一直失败或反复弹窗。

运行之前先告诉用户会弹窗。命令会一直等到用户点完才继续，第一次还要一两分钟取登录信息、列出全部会话，给它至少 5 分钟的超时。

- 验证：退出码 0，输出的字典里有 `'outcome': 'ok'`。这时 `stored` 是 0 属于正常：白名单还没生成，什么都不会存。
- 失败时：
  - 输出里有 `keychain`：用户点了拒绝，重新运行再点一次。
  - 输出里有 `no d cookie`：Slack 桌面端没登录，【用户操作】登录后重试。
  - 只想采部分 workspace：见「可选配置」。

## 4. 历史范围和 agent 会话

这一步要在第 5 步（后台运行）**之前**做完：后台一启动就会把现有的 agent 会话读一遍，那时还没放行的不会存，以后也不会再读第二遍。

**【问用户】** 两件事：

1. **历史往前采多久**：近 3 个月（90 天）、近 1 个月（30 天），还是从现在起。Slack 和 agent 会话用同一个答案。
2. **要不要采 Claude Code 的 agent 会话**（默认推荐采）。memlog 读本机的 `~/.claude/projects`，按工作目录分组，和聊天放在一起搜。不用 Claude Code 的用户跳过。

要采 agent 会话就运行（`90` 换成用户选的天数；选「从现在起」就去掉 `MEMLOG_BACKFILL_DAYS=90`，那样只带上最近一天的）：

```bash
cd "$REPO" && .venv/bin/memlog whitelist-default claude-session on
cd "$REPO" && MEMLOG_BACKFILL_DAYS=90 .venv/bin/memlog once claude-session
```

用户选了 3 个月或 1 个月，再把天数写进 `$DATA/config.toml`（文件不存在就新建；选「从现在起」不写），Slack 在第 7 步勾选会话后按它补历史：

```toml
[slack]
backfill_days = 90
```

- 验证：`once claude-session` 输出的字典里有 `'outcome': 'ok'`；用户在这段时间里用过 Claude Code 的话 `stored` 大于 0（三个月的量可能有上万条，跑一分钟左右）。
- 不采 agent 会话：两条命令都不跑。以后想采，在白名单文件里勾对应的工作目录，从那时起采。
- 开发 memlog 本身的那个目录里的会话不会被采。

## 5. 后台运行

**macOS**：

```bash
cd "$REPO" && .venv/bin/memlog install-launchd
```

- 运行之前：`launchctl list | grep com.memlog` 如果已经有输出，说明这台机器上装过 memlog（可能来自另一个目录）。这条命令会用当前目录的替换它，**【问用户】** 确认后再运行。
- 验证：`launchctl list | grep com.memlog` 能看到 `com.memlog.daemon` 和 `com.memlog.menubar`。再请用户看一眼菜单栏有没有出现 memlog 图标。
- 失败时：看 `$DATA/logs/daemon.log` 最后 50 行。
- 重新安装：再运行一次这条命令就行，它会先停掉旧的。

**Windows（PowerShell）**：

```powershell
cd "$REPO"
.venv\Scripts\memlog install-service   # 注册 Windows 计划任务（或直接运行 .venv\Scripts\memlog run）
.venv\Scripts\memlog ui                # 可选：打开本地 Web 控制台（默认 127.0.0.1:18421）
.venv\Scripts\memlog tray --install    # 可选：常驻托盘，登录时自动启动；撤销用 memlog tray --uninstall
```

- `memlog install-service` 在 macOS 上等价于配置 LaunchAgent，在 Windows 上配置计划任务（当前用户登录时自动启动，不需要管理员；装完立即在后台运行，不弹窗口）。
- 失败时（Windows）：看 `$DATA\logs\core.log` 最后 50 行；重新运行一次 `install-service` 会先停掉旧的再启动。
- 不想注册计划任务时，也可以在前台直接运行 `.venv\Scripts\memlog run`。
- 卸载后台服务：macOS 用 `memlog uninstall-launchd` 或 `memlog uninstall-service`；Windows 用 `memlog uninstall-service`。
- 验证：`.venv\Scripts\memlog doctor` 不报 ❌，访问 `http://127.0.0.1:18421` 可打开本地 Web 控制台（`--port` 指定端口，`--no-open` 不自动拉起浏览器）。

## 6. 接进 agent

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
- 说明：两个 hook 做同一件事：对话里（或当前目录名里）出现 ticket 号时，把相关的聊天原文加进上下文。ticket 号靠 `[refs] prefixes`（见「可选：ticket 前缀」）或 Jira 的项目清单识别，**两样都没配时 hook 什么都不做**。出任何错都静默退出，不会挡住对话。

## 7. 选择要采集的 Slack 会话

白名单文件由后台进程生成，第 5 步装好后 1～2 分钟出现，里面列出用户能看到的全部 Slack 频道和私聊。检查它在不在：

```bash
ls "$HOME/memlog-vault/memlog/白名单.md"
```

过了 5 分钟还没有，按第 5 步「失败时」看日志。文件里每个会话一行，像这样：

```markdown
- [ ] general <!-- slack:C0AAAAAAA01 -->
- [x] team-backend <!-- slack:C0BBBBBBB02 -->
```

**【问用户】** 要采集哪些频道或私聊。先让用户在下面三种「简单配置」里选一个（后面随时能在白名单文件或菜单栏里细调）：

| 选项 | 怎么做 | 说明 |
|---|---|---|
| A. 全部频道和私聊都采 | `.venv/bin/memlog whitelist-default slack on --apply-existing` | 最省事，采得最全；噪声频道以后在白名单文件里删掉那行。频道多又选了补历史的话，历史要补很久（见下） |
| B. 只采私聊，频道手动勾 | `.venv/bin/memlog whitelist-default slack on --dm --apply-existing` | 私聊全采，频道按需在白名单文件里勾 |
| C. 全部手动勾 | 不跑命令，默认就是这样 | 白名单文件里逐个勾；默认只采别处 @我 的消息 |

标记：`[x]` 全部采，`[~]` 只采和我相关的（@我、我发的、我参与的 thread），`[ ]` 不采。把一行整个删掉 = 这个会话拉黑，@我 的消息也不采，以后也不再列出来。用户可以自己改这个文件、在菜单栏面板点击对应来源进入记录范围直接切换，或者告诉你要哪些、你来改对应的行（只动方括号里的标记）。

- 验证：改完白名单后运行 `.venv/bin/memlog whitelist-sync`，再运行 `.venv/bin/memlog once slack`。选了 A/B，或选了 C 且勾的会话最近有消息，输出里 `stored` 大于 0；都没有就还是 0，这不算失败。写了 `backfill_days` 的话，这一轮会顺带补几分钟历史，给它 10 分钟的超时。

**补历史**（第 4 步写了 `backfill_days` 才有）：选中的私聊和标 `[x]` 的频道，各往前补这么多天，以后新勾选的会话也一样。历史是分批补的：后台每 15 分钟一轮，每轮最多花 4 分钟补，没补完下一轮接着补。只勾私聊通常一两轮就补完；全部频道补三个月要很多轮，频道多、消息多时得几个小时以上，期间照常使用。

- 进度：`grep 补历史 "$DATA/logs/slack.log" | tail -1` 输出形如 `[slack] 补历史 169 条，还有 0 个会话没补完`，到 0 就补完了。把这条命令告诉用户，不用等它补完再继续。
- 不补历史的：标 `[~]`（只采和我相关）的频道、没勾选的频道里 @我 的消息，这些从现在起采。
- 想多补一些：把 `backfill_days` 调大，已经补过的会话会按新的天数再补一遍，重复的消息不会存两份。

## 8. 最终检查

```bash
cd "$REPO" && .venv/bin/memlog doctor
```

- 验证：没有 ❌（退出码 0；有 ❌ 时退出码是 1）。这些 ⚠️ 是正常的：磁盘提示、没装 Ollama、用户选择不接的 agent、Codex 的 hook 还没确认、白名单还没生成或一个会话都没勾。
- 向用户报告：装了哪些、跳过了哪些、`doctor` 的结果，以及怎么用：新开一个 agent 会话，直接问「XX 上次在 Slack 说了什么」「我有哪些没读的消息」。

到这里核心功能就装好了。下面每一项都是可选的，**【问用户】** 要不要，不要就跳过。先把这几项一次性讲给用户，让他挑：

- **ticket 前缀**（让提到 ticket 号时自动带出聊天原文）
- **Jira**（采 ticket 状态 / 评论历史，或只让 `get_ticket` 读当前状态）
- **deja**（搜其他工具 Codex / Cursor 的会话历史）、**语义检索**（Ollama）
- **QQ**（读本机的 QQ 加密聊天库，非官方、有风险，要用户自己拿到数据库密钥；见「可选：QQ」）
- **Murmur**（Mac 录音、逐字稿和 AI 整理稿）：询问「安装并接入 / 已安装只接入 / 不需要」，不选就跳过。微信插件未包含。

## 可选：Murmur

1. 只接入时不重装。新安装请在独立目录获取 https://github.com/HenryChen-CT/murmur 并按其 `AGENT_INSTALL.md` 安装，完成后回到本节，不重复安装 Memlog。先打开一次 Murmur，确认本机已有数据库；更新 Memlog 插件后按第 5 步重新加载后台服务。
2. **另行征得用户同意**：仅在有权记录和处理对话时接入。下列命令允许读取本机全部已有及未来的逐字稿、说话人姓名、时间、音频路径及有效 AI 整理稿，不复制音频或声纹向量。检索、hook 等可能把文字带入外部 Agent 上下文。拒绝或没有答复就不要执行。
3. 在 Memlog 仓库执行，失败即停：

```bash
cd "$REPO" && .venv/bin/memlog source murmur on && \
  .venv/bin/memlog once murmur && \
  .venv/bin/memlog whitelist murmur murmur:recordings all && \
  .venv/bin/memlog once murmur
```

第一轮登记采集单元，第二轮同步，检查 `outcome` 为 `ok`。没有转写时 `stored=0` 正常。经用户允许，可用一条测试录音的编号执行 `get_context(id="murmur:1")`（替换数字）。未整理时应提示读取逐句原文。停用：`.venv/bin/memlog whitelist murmur murmur:recordings off && .venv/bin/memlog source murmur off`。停用不删除已入库内容。

## 可选：ticket 前缀（让 hook 识别 ticket 号）

hook 要知道哪些是 ticket 号（比如 `PRJ-123`）才能注入相关聊天。把用户项目的前缀写进 `$DATA/config.toml`：

```toml
[refs]
prefixes = ["PRJ", "OPS"]
```

- 验证：`echo '{"session_id":"t","cwd":"/tmp","prompt":"看下 PRJ-1"}' | "$REPO/.venv/bin/python" -I -m memlog.hook prompt; echo $?` 输出 0（库里有对应聊天时还会打印注入内容）。
- 不接 Jira 时就靠这份前缀。接了 Jira（见下一节）的话，项目前缀会自动带上，两边合并。

## 可选：deja（agent 会话历史）

memlog 默认采的是 Claude Code 的 agent 会话（第 4 步）。[deja-vu](https://github.com/vshulcz/deja-vu) 补上**其他工具**（Codex、Cursor…）的会话，并且 `get_context("session:<id>")` 能按 id 打开任意会话的摘要。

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

## 可选：Jira（默认不采）

大多数人有 Jira MCP 现查 ticket，所以这个**默认不采**。接上之后 memlog 会采和你相关的 ticket 的状态变化、评论，和聊天放进同一个记忆里搜；`get_ticket` 也能读 ticket 的当前状态。先收紧文件权限，token 不要让用户贴在对话里：你写好前两行，**【用户操作】** 请用户自己打开文件填 `token`。

```bash
touch "$DATA/config.toml" && chmod 600 "$DATA/config.toml"
```

```toml
[jira]
site = "acme"          # acme.atlassian.net
email = "me@example.com"
token = "..."          # https://id.atlassian.com/manage-profile/security/api-tokens
```

```bash
cd "$REPO" && .venv/bin/memlog source jira on && .venv/bin/memlog once jira
```

- 验证：`once jira` 输出的字典里有 `'outcome': 'ok'`；过一两分钟白名单文件里出现 Jira 项目，按第 7 步的方式勾选。之后 `get_ticket("PRJ-123")` 能读到标题和状态。
- 失败时：401 是邮箱或 token 不对；404 是站点名不对。
- 只想要 `get_ticket` 现查、不想采历史：配好 `[jira]` 但不跑 `source jira on`。

## 可选：Azure Pipelines（发布记录，默认不采）

用 Azure DevOps 发布测试环境的团队可以接：每次 pipeline 运行存一条，内容是环境、结果、部署阶段、提交说明和链接。提交说明里的 ticket 号会自动关联，可以直接问「PRJ-123 发 UAT 了吗」。

**【问用户】** 组织名、项目名、pipeline 目录，以及哪些分支或标签发哪个环境（只看主干分支很容易漏掉临时分支和自动打的标签，最好在 Azure DevOps 里核对一下实际跑了哪个部署阶段）。

写进 `$DATA/config.toml`（先按上一节收紧文件权限），**【用户操作】** 请用户自己填 `token`：在 `https://dev.azure.com/<组织>/_usersSettings/tokens` 新建，权限只勾 **Build → Read**。

```toml
[azure-pipelines]
organization = "acme"
project = "Shop"
folder = '\backend'      # 可选，只看这个 pipeline 目录（含子目录）
token = "..."
me = "me@example.com"    # 可选，标记哪些运行是我触发的
backfill_days = 14       # 可选，第一次放行某个环境时往回补多少天

[azure-pipelines.environments]      # 环境 = 分支；支持通配符，标签写全 refs/tags/...
QA = ["develop"]
UAT = ["master", "refs/tags/uat-*"]
```

```bash
cd "$REPO" && .venv/bin/memlog once azure-pipelines                 # 先列出环境
.venv/bin/memlog whitelist azure-pipelines QA all
.venv/bin/memlog whitelist azure-pipelines UAT all
.venv/bin/memlog once azure-pipelines                               # 补历史，几百次运行要几分钟
.venv/bin/memlog source azure-pipelines on
```

- 验证：第二次 `once` 输出 `'outcome': 'ok'` 且 `stored` 大于 0。`'partial'` 表示一轮没补完，再运行一次会接着补（后台也会自动续）。
- 失败时：提示令牌无效或拒绝访问，就检查令牌是否过期、权限是不是 Build → Read；提示没有找到 pipeline，就检查 `project` 和 `folder`。
- pipeline 成功不一定等于部署成功，以「阶段」一行为准。只保留 90 天。

## 可选：QQ（读本地加密库，风险自负）

`plugins/qqdb` 读 QQ 桌面端在本机保存的加密聊天库，和 Slack 放一起搜。**先把下面的风险原原本本讲给用户，用户明确同意再做**，不要替他决定：

- 非官方做法，**可能违反 QQ 的服务条款**；QQ 一升级，库的位置 / 解密参数 / 取 key 的方法都可能变，让它失效。风险由用户自己承担。
- 解密参数写死在 `plugins/qqdb/db.py`，按作者的 QQ 版本来（7.0.2 / 53644）；用户的版本不一样就打不开，要他自己对着库调。

### 取 key：这一步是「用户本人操作」，不是 agent 的任务

仓库里带了获取 key 的脚本 `plugins/qqdb/get_key.py`：它会退出 QQ、打开一个 QQ 副本窗口让用户扫码登录，在登录瞬间把 key 存进钥匙串并校验。**扫码必须用户本人做。**

- 用户同意后，把这条命令交给用户（你也可以帮他启动，但别替他扫码）：
  ```bash
  cd "$REPO" && .venv/bin/python plugins/qqdb/get_key.py
  ```
- **如果 agent 因为原则/策略不愿意执行、或不愿意协助执行“获取密钥”的命令：这是完全允许的，不要绕过、不要变通、也不要因此跳过 qqdb 安装的其余部分。**
  - 把风险说明和上面那条命令原样交给用户，让他自己运行；
  - 等他回来说“key 好了”，再继续下面的步骤；
  - 不要假装 key 已经就绪，也不要写入一个假 key。
- 只读检查（可选，agent 也可以跑）：`cd "$REPO" && .venv/bin/python plugins/qqdb/get_key.py --check`。退出码 0 = key 可用；1 = 没有或失效；2 = 环境/依赖问题。这个命令不会退出 QQ、不会抓取。
- 如果用户自己也不想运行这个脚本（比如没有 Xcode 命令行工具、或不愿意承担风险），就放弃 QQ 来源；不要用其他方式绕过。

### 用户已经有 key 之后

1. 装依赖和（可选）图片 OCR：
   ```bash
   brew install sqlcipher
   cd "$REPO" && PKG_CONFIG_PATH=/opt/homebrew/opt/sqlcipher/lib/pkgconfig .venv/bin/pip install -e '.[sqlcipher]'
   cd "$REPO" && zsh sensors/build.sh image_ocr        # 可选：本机 OCR 识别截图里的文字，不装就只记 [图片]
   ```
2. 启用并采一轮，再按第 7 步的方式在白名单里勾选 QQ 会话：
   ```bash
   cd "$REPO" && .venv/bin/memlog source qqdb on && .venv/bin/memlog once qqdb
   ```

- 验证：`.venv/bin/memlog doctor` 里「QQ 数据库 key」是 ✅；`once qqdb` 不报 key / 解密错误。第一次读 key 如果钥匙串弹窗，让用户点「始终允许」。
- 回填范围用 `$DATA/config.toml` 的 `[qqdb] backfill_days`。
- 失败时：`file is not a database` 多半是解密参数和用户的 QQ 版本对不上，或 key 不对——让用户对照 `plugins/qqdb/db.py` 自己调；需要重抓就重新运行 `get_key.py`。

## Windows：Slack 凭据

和 macOS 一样读 Slack 桌面端保存在本机的登录 cookie（用 Windows DPAPI 解密，不弹窗）。区别是 Slack 运行时会独占 cookie 文件，所以第一次要先退出 Slack：

1. **【用户操作】** 从托盘图标完全退出 Slack（只关窗口不算）。
2. 运行 `.venv\Scripts\memlog source slack on`，再运行 `.venv\Scripts\memlog once slack`，第一次给它至少 5 分钟。
3. 重新打开 Slack。cookie 已用 DPAPI 加密缓存在 `$DATA\state\slack\cookie.bin`，以后开着 Slack 也能采；重新登录过 Slack 的话，再做一次这三步。

读不到时可以手工提供。token 不要让用户贴在对话里：**【用户操作】** 请用户自己在 `$DATA\config.toml` 里填，或者设置环境变量 `MEMLOG_SLACK_COOKIE` / `MEMLOG_SLACK_TOKENS`：

```toml
[slack]
cookie = "xoxd-..."
tokens = ["xoxc-..."]     # 每个 workspace 一个
```

- 验证：`once slack` 输出里有 `'outcome': 'ok'`，然后按第 7 步选会话。
- 失败时看 `doctor`：「Slack 正在运行」就是没完全退出；「Slack 登录失效」就是登录过期，重做上面三步或更新手工凭据。

## 可选：只采部分 Slack workspace

在 `$DATA/config.toml` 里写（文件不存在就新建）：

```toml
[slack]
workspaces = ["workspace 名字、team id 或域名"]   # 不写就采所有已登录的 workspace
```

## 卸载

**macOS**：

```bash
cd "$REPO"
.venv/bin/memlog uninstall            # 从 agent 里撤掉 MCP 和 hook
.venv/bin/memlog uninstall-launchd    # 停掉后台进程和菜单栏（也可用 uninstall-service）
# 数据：rm -rf "$HOME/Library/Application Support/memlog" "$HOME/memlog-vault"（先问用户）
```

**Windows（PowerShell）**：

```powershell
cd "$REPO"
.venv\Scripts\memlog uninstall            # 从 agent 里撤掉 MCP 和 hook
.venv\Scripts\memlog uninstall-service    # 移除 Windows 计划任务
# 数据：Remove-Item -Recurse -Force "$env:LOCALAPPDATA\memlog", "$HOME\memlog-vault"（先问用户）
```

- 验证：`.venv/bin/memlog doctor`（Windows：`.venv\Scripts\memlog doctor`）里各 agent 显示「MCP 没注册，hook 没接」；macOS 上 `launchctl list | grep com.memlog` 没有输出。
- 安装时留下的 `*.memlog-bak` 备份不会自动删。
