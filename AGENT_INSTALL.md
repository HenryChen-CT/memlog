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
- **插件排障原则（贯穿全程）**：
  - 安装或配置任何插件遇到报错、缺凭据、路径异常、权限或环境问题时，**先主动排查并尝试修复**，不要只甩一句报错让用户自己折腾。
  - 标准排查顺序：`.venv/bin/memlog doctor` → `$DATA/logs/<source>.log`（和 `$DATA/logs/daemon.log` 或 `core.log`）→ 检查 `$DATA/config.toml`、环境变量与本地桌面端路径/进程状态 → 查对应插件代码或依赖是否齐全 → 修复后重跑 `once <source>` 验证。
  - **只在必须由用户本人操作时才停下来**：系统/钥匙串授权弹窗、登录或退出桌面端、扫码、填写 API token、选择白名单、在 Codex 确认 hook。停下来时说清「原因 + 要点什么/填什么 + 完成后告诉我继续」。
- 仓库目录装好以后不要移动或删除：后台任务和 agent 里登记的都是这个目录下的绝对路径。移动了就在新位置重新运行后台服务和 `memlog install`。

## 获取代码（Agent 自动完成，无需用户手动下载）

如果用户是**从零开始**通过一句话唤起你，本机还没有 memlog 目录，**不要让用户自己去浏览器下载或解压**，直接按系统自动获取到一个新的独立目录（例如 `~/memlog` 或用户指定的位置）：

### macOS（优先官方 Release 发行包，支持一键升级）

1. 查询最新官方 Release 版本号与下载地址（`https://github.com/HenryChen-CT/memlog/releases/latest`）。
2. 下载 `memlog-<ver>.tar.gz` 和 `SHA256SUMS.txt` 到临时目录，校验 SHA-256 通过后再解压到**新的独立目录**（切勿覆盖已有目录）：

   ```bash
   # 先用 GitHub API 或 releases/latest 获取实际 tag（去掉前缀 v 得到 VERSION）
   curl -fsSL "https://api.github.com/repos/HenryChen-CT/memlog/releases/latest" -o /tmp/memlog-rel.json
   VERSION=$(python3 -c 'import json; print(json.load(open("/tmp/memlog-rel.json"))["tag_name"].lstrip("v"))')
   TMPDIR=$(mktemp -d)
   curl -fL "https://github.com/HenryChen-CT/memlog/releases/download/v${VERSION}/memlog-${VERSION}.tar.gz" -o "$TMPDIR/memlog-${VERSION}.tar.gz"
   curl -fL "https://github.com/HenryChen-CT/memlog/releases/download/v${VERSION}/SHA256SUMS.txt" -o "$TMPDIR/SHA256SUMS.txt"
   (cd "$TMPDIR" && shasum -a 256 -c SHA256SUMS.txt --ignore-missing)
   tar -xzf "$TMPDIR/memlog-${VERSION}.tar.gz" -C "$HOME"
   REPO="$HOME/memlog-${VERSION}"
   rm -rf "$TMPDIR" /tmp/memlog-rel.json
   ```

3. 如果当前没有可用 Release、网络无法访问 Releases 或用户明确要求源码开发，改为 `git clone https://github.com/HenryChen-CT/memlog.git "$HOME/memlog"`（macOS 上 `git` 检出目录会被一键更新器主动拦截，后续用 `git pull` 更新）。

### Windows（PowerShell，源码安装）

```powershell
$REPO = "$HOME\memlog"
git clone https://github.com/HenryChen-CT/memlog.git $REPO
```

- 验证：`REPO` 目录存在且包含 `pyproject.toml`、`AGENTS.md` 和 `AGENT_INSTALL.md`。
- 失败时：检查网络 / 代理 / `git` 是否安装；如果目标目录已存在且不是这次安装创建的，先问用户是否换一个目录名，切勿直接覆盖。

## 0. 前提检查

### macOS

```bash
sw_vers -productName                                    # 必须是 macOS
python3.12 --version || python3.13 --version || python3.14 --version
xcode-select -p                                         # Swift 编译器（Command Line Tools）
```

- 验证：第一条输出 `macOS`；第二条至少打印出一个 3.12 以上的版本号（前面几个报 command not found 没关系）；第三条打印出路径。
- 失败时：
  - 没有 Python 3.12 以上：`brew install python@3.12`（没有 Homebrew 就从 python.org 装）。
  - 没有 Command Line Tools：`xcode-select --install`，会弹窗，【用户操作】点「安装」。

### Windows（PowerShell）

```powershell
py -3.12 --version                                      # 需 Python 3.12+
```

- Windows 支持核心后台、MCP、CLI、本地 Web UI（`memlog ui`）与 Slack（文字）/ Jira / Claude Code / Cursor / Copilot 来源（暂不含 QQ 本地库采集与图片 OCR）。
- 直接跳过第 2 步（Swift 编译钥匙串和菜单栏仅 macOS 需要），第 5 步改用 `memlog install-service`（或直接运行 `memlog run`），安装完成后可用 `memlog ui` 打开本地网页控制台。
- Windows 通过 `git clone` 安装（保持在 `main` 分支），后续用托盘「检查更新」或 `memlog update apply` 升级；提示依赖有变化时按提示手动 `git pull` 并重装依赖。

说明给用户：**数据默认只存在本机**；全新安装默认只开启本地 AI 会话（`claude-session`、`cursor-session`、`copilot-session`），Slack / Jira / Murmur / QQ 等外部数据源会在后面的步骤让你自己决定开不开。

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

## 3. 默认安装本地向量模型（Ollama + `bge-m3`）

这一步是**默认安装流程的一部分**（约占 1.2GB 磁盘），装完就具备「关键词 + 本地语义」混合检索。**只有在用户明确说不要、网络受限无法拉取模型，或硬件/磁盘条件不允许时才跳过**，并提醒用户以后随时可按下面命令补装。

**macOS**：

```bash
# 已装过 Ollama 可跳过安装，只确认服务在跑并拉取 bge-m3
command -v ollama >/dev/null 2>&1 || brew install ollama
brew services start ollama || (nohup ollama serve >/tmp/ollama.log 2>&1 &)
ollama pull bge-m3
```

**Windows（PowerShell）**：

```powershell
# 已装过 Ollama 可跳过安装
if (-not (Get-Command ollama -ErrorAction SilentlyContinue)) {
    winget install --id Ollama.Ollama -e --accept-source-agreements --accept-package-agreements
}
ollama pull bge-m3
```

- 验证：`.venv/bin/memlog doctor`（Windows：`.venv\Scripts\memlog doctor`）里「向量模型（Ollama）」是 ✅；或者 `ollama list` 能看到 `bge-m3`。
- 失败时：
  - 先检查 `ollama serve` 是否在运行、本地端口 `11434` 是否通（`curl -s http://127.0.0.1:11434/api/tags`）。
  - macOS 没有 Homebrew 时，从 `https://ollama.com/download` 下载安装后重试 `ollama pull bge-m3`。
  - Windows `winget` 不可用或新装完命令未进 PATH 时，新开终端或用 `"$env:LOCALAPPDATA\Programs\Ollama\ollama.exe"` 执行 `pull bge-m3`。
  - 确实因网络/磁盘/用户拒绝而跳过时，继续后续步骤，并在最终报告里注明当前仅启用关键词检索及补装命令。

## 4. 历史范围和 agent 会话

这一步要在第 5 步（后台运行）**之前**做完：后台一启动就会把现有的 agent 会话读一遍，那时还没放行的不会存，以后也不会再读第二遍。

**【问用户】** 两件事：

1. **历史往前采多久**：近 3 个月（90 天）、近 1 个月（30 天），还是从现在起。agent 会话和后面你勾选的 Slack 等来源用同一个答案。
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

## 7. 选择并配置数据源插件（两层结构，用户按需选择）

全新安装默认只开启 L1 内置的本地 AI 会话（`claude-session`、`cursor-session`、`copilot-session`）。**不要替用户默认全开，也不要跳过询问**。

数据源插件分两层：

- **L1 内置核心（`plugins/`，开箱已有）**：`claude-session`、`cursor-session`、`copilot-session`（默认开），以及可选的 `jira`、`murmur`（仅 macOS）。
- **L2 社区蓝图（`recipes/`，按需由你安装适配到 `plugins/<name>/`）**：`slack`、`qqdb`（仅 macOS）、`markdown-notes` 等。未安装前不在 `plugins/` 目录里；用户选中后，先读 `recipes/<name>/RECIPE.md`（并参照 `docs/skills/memlog-plugin-author/SKILL.md`），把参考代码拷贝并按本机环境适配进 `plugins/<name>/`（受 `.gitignore` 与更新器保护，核心升级自动保留），再启用并验证。

**【问用户】** 先列出当前平台可选的数据源插件，让用户勾选/确认要开启哪些（可以多选，也可以一个都不选）：

- **Jira**（L1 内置，macOS / Windows）：采和你相关的 ticket 状态变化与评论（近 30 天），或只配 `get_ticket` 现查。
- **Murmur**（L1 内置，仅 macOS）：采本机会议录音的逐字稿和 AI 整理稿（需单独同意）。
- **Slack**（L2 蓝图 `recipes/slack/`，macOS / Windows 文字）：采频道和私聊（⚠️ 通过桌面端本机登录 cookie 读取，非官方接入）。
- **QQ**（L2 蓝图 `recipes/qqdb/`，仅 macOS，可选、风险自负）：读本机加密聊天库（非官方接入，需用户本人扫码取 key）。
- **Markdown 笔记**（L2 蓝图 `recipes/markdown-notes/`，macOS / Windows）：采指定本地 Markdown 目录的笔记。

**只配置用户选中的插件，未选中的直接跳过。** 新装完 L2 蓝图到 `plugins/<name>/` 后，如后台守护进程已在运行，记得重载后台服务（macOS 跑 `install-launchd` 或 `launchctl kickstart -k gui/$(id -u)/com.memlog.daemon`；Windows 跑 `install-service`），让核心 `discover()` 识别新插件。

### 插件排障原则（所有插件通用）

安装或配置某个插件碰到任何问题时，**你必须主动接入排查并协助解决**，不要只贴一句报错让用户自己修：

1. 先跑 `.venv/bin/memlog doctor`（Windows：`.venv\Scripts\memlog doctor`）看总体状态。
2. 读取对应日志：`$DATA/logs/<source>.log`（以及 `daemon.log` / `core.log`）末尾 50 行，定位具体报错。
3. 核对前置条件：`$DATA/config.toml` 格式与字段、环境变量、依赖包、桌面端是否安装/登录/正在运行、本地数据库路径与权限。
4. 能自己修的（缺依赖、未启动服务、配置格式问题、路径不对、需要重启后台）直接修完并重跑 `once <source>` 验证。
5. 确实需要用户本人介入的（系统/钥匙串弹窗、退出/登录桌面端、扫码、填写 token、选择白名单），用一句话说清「为什么停下来 + 你要做什么 + 做完告诉我继续」，用户完成后立刻接着跑完验证。

### 若用户选择了 Slack（L2 蓝图 `recipes/slack/`）

0. **先按蓝图装进 `plugins/slack/`**：读取 `recipes/slack/RECIPE.md`，若 `plugins/slack/manifest.toml` 尚不存在，将 `recipes/slack/` 中的参考代码拷贝并按本机环境适配到 `plugins/slack/`（已存在则保留）。

**macOS**：

1. **必须先编译并验证 `bin/memlog-keychain`**（没有它无法读 Slack 桌面端钥匙串 cookie）：
   ```bash
   cd "$REPO" && test -x bin/memlog-keychain || zsh sensors/build.sh keychain
   ls -l "$REPO/bin/memlog-keychain"
   ```
   验证输出 `built bin/memlog-keychain` 或可执行文件存在；如遇 `swiftc: command not found`，先按第 0 步安装 Command Line Tools。
2. 先告诉用户：memlog 读取的是 Slack 桌面端本机登录 cookie，非官方接入，数据默认留在本地。
3. 检查桌面端是否已登录：`ls "$HOME/Library/Application Support/Slack/Cookies"`（没有则【用户操作】安装 slack.com 版桌面端并登录；App Store 版路径不同读不到）。
4. 运行第一次读取（提前告诉用户会弹出钥匙串对话框「memlog-keychain 想访问 Slack Safe Storage」，请点 **「始终允许」/ Always Allow**；给命令至少 5 分钟超时）：

   ```bash
   cd "$REPO" && .venv/bin/memlog source slack on && .venv/bin/memlog once slack
   ```

   - 验证：退出码 0，输出字典里有 `'outcome': 'ok'`（`stored` 为 0 正常，白名单还没勾）；再跑一次 `.venv/bin/memlog once slack` 确认幂等，并重载后台服务使 `discover()` 生效。
   - 失败时：输出含 `memlog-keychain` 缺失则执行 `zsh sensors/build.sh keychain`；含 `keychain` 拒权则重新运行并请用户点「始终允许」；含 `no d cookie` 则请用户登录 Slack 桌面端后重试；其他错误按上面「插件排障原则」查 `$DATA/logs/slack.log`。

**Windows**：见下文「Windows：Slack 凭据」小节完成首次取 cookie 与验证。

**选择要采集的 Slack 会话**（首次 `once slack` 成功、后台生成白名单后，1～2 分钟出现）：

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

### 若用户选择了其他插件

- **Jira**（L1 内置）：按下方「可选：Jira」执行。
- **Murmur**（L1 内置，仅 macOS）：按下方「可选：Murmur」执行。
- **QQ**（L2 蓝图 `recipes/qqdb/`，仅 macOS）：先按 `recipes/qqdb/RECIPE.md` 装进 `plugins/qqdb/`，再按下方「可选：QQ」执行。
- **Markdown 笔记**（L2 蓝图 `recipes/markdown-notes/`）：按 `recipes/markdown-notes/RECIPE.md` 装进 `plugins/markdown-notes/`，跑 `once`、二次幂等与 `doctor` 验证。

## 8. 最终检查

```bash
cd "$REPO" && .venv/bin/memlog doctor
```

- 验证：没有 ❌（退出码 0；有 ❌ 时退出码是 1）。这些 ⚠️ 是正常的：磁盘提示、用户明确跳过的 Ollama、用户选择不接的 agent、Codex 的 hook 还没确认、未开启任何外部数据源或白名单一个会话都没勾。
- 向用户报告：装了哪些（含 Ollama + `bge-m3` 状态与已启用插件）、跳过了哪些、`doctor` 的结果，以及怎么用：新开一个 agent 会话，直接问「XX 上次在 Slack 说了什么」「我有哪些没读的消息」。

到这里安装就完成了。下面还有一项小增强，**【问用户】** 要不要，不要就跳过：

- **ticket 前缀**（让提到 ticket 号时自动带出聊天原文）

其余插件参考（仅在用户选择对应插件时执行）：**Murmur**、**Jira**、**QQ**、**Windows：Slack 凭据**、**只采部分 Slack workspace**。微信插件未包含。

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

## 可选：QQ（L2 蓝图 `recipes/qqdb/`，读本地加密库，风险自负）

先按 `recipes/qqdb/RECIPE.md` 将蓝图拷贝适配到 `plugins/qqdb/`（若尚不存在）。`plugins/qqdb` 读 QQ 桌面端在本机保存的加密聊天库，和 Slack 放一起搜。**先把下面的风险原原本本讲给用户，用户明确同意再做**，不要替他决定：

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
