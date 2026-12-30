# Recipe: Slack（`slack`）

> 适用平台：macOS / Windows  
> 目标安装目录：`plugins/slack/`（已被 `.gitignore` 忽略，核心升级不会覆盖）  
> 说明：默认通过本机 Slack 桌面端登录凭据调用 Slack Web API（非官方集成；启用前请先告知用户并确认）。

---

## 1. 接入思路

- **数据源**：Slack Web API（`users.conversations`、`conversations.history`、`conversations.replies`、`search.messages` 等），支持多 workspace、频道/私聊/thread、图片缓存与 macOS 本机 Vision OCR。
- **鉴权方式**（优先级从高到低）：
  1. 手工凭据：环境变量 `MEMLOG_SLACK_COOKIE` + `MEMLOG_SLACK_TOKENS`（或 `MEMLOG_SLACK_TOKEN`），或 `$DATA/config.toml` 的 `[slack]` 段 `cookie` / `tokens`；
  2. 自动读取本机 Slack 桌面端凭据：
     - **macOS**：通过 `bin/memlog-keychain` 从钥匙串读取 `Slack Safe Storage` 解密桌面端 `Cookies` 中的 `d` cookie，并从桌面端本地存储提取各 workspace 的 `xoxc-` token；
     - **Windows**：通过 `win_cookie.py` 用 Windows DPAPI + AES-GCM 解密 `%APPDATA%\Slack\Network\Cookies`，并将结果用 DPAPI 加密缓存到 `$DATA\state\slack\cookie.bin`。
- **游标与增量**：按 workspace + 会话维护 `last_run` 与各会话最新 `ts`，支持 `[adaptive.probe]`（90s 轻探测）与 `partial_refresh` 局部轮；支持 `[slack] backfill_days` 分批补历史（不重复入库）。
- **白名单与范围**：`manifest.toml` 设 `whitelist = "none"` 由插件读取 `MEMLOG_SCOPE_FILE` 精细控制：
  - `[x]`（`all`）：全量采集；
  - `[~]`（`related`）：只采 @我、我发的、我参与的 thread；
  - `[ ]`：默认仅采别处 @我 的消息及上下文；删掉整行则彻底拉黑。

## 2. 已知环境坑

- **macOS 必须先编译钥匙串读取器**：未执行 `zsh sensors/build.sh keychain` 会导致找不到 `bin/memlog-keychain`。首次读取钥匙串时系统会弹窗，需要**用户本人**点「始终允许」。
- **macOS 图片 OCR（可选）**：若需要识别 Slack 截图文字，另需编译 `zsh sensors/build.sh image_ocr`（生成 `bin/memlog-image-ocr`）；未编译时照常入库 `[图片]` 占位，不影响正文。
- **Windows 首次必须完全退出 Slack 桌面端**：Slack 运行时会独占 `Network\Cookies` 文件，直接读取会报 `CookieLocked` /「Slack 正在运行」。需从系统托盘完全退出 Slack 跑完首轮 `once slack`，cookie 缓存到 `$DATA\state\slack\cookie.bin` 后即可重新打开 Slack 常驻采集。重新登录过 Slack 后需重做一次。
- **Windows Chrome/Electron v20 cookie**：若 Slack 桌面端启用了无法直接读取的 v20 加密格式，直接改用手工凭据（见第 3 节）。
- **常见报错自愈**：
  - `invalid_auth` / `token_revoked`：桌面端登录过期或 cookie 失效 → 重新登录 Slack（Windows 需退出重跑首轮）或更新手工 `cookie` / `tokens`。
  - `ratelimited` / `429`：频道过多触发限流 → 插件自带节流与冷却，检查 `$DATA/logs/slack.log`，必要时用 `[slack] workspaces = [...]` 只采目标 workspace。
  - 首次 `once slack` 超时：频道多或配置了 `backfill_days` 时首轮耗时较长（5–10 分钟正常），历史会在后台按轮分批补完，可看 `grep 补历史 "$DATA/logs/slack.log" | tail -1`。

## 3. 参考实现与安装步骤（给 Agent 执行）

### 3.1 复制蓝图到 `plugins/slack/`

```bash
cp -R recipes/slack plugins/slack
```

### 3.2 准备本机凭据环境

- **macOS（必跑）**：编译钥匙串读取器（以及可选的图片 OCR）：
  ```bash
  zsh sensors/build.sh keychain
  zsh sensors/build.sh image_ocr   # 可选：Slack 截图本机 OCR
  ```
- **Windows**：请**用户本人**从系统托盘完全退出 Slack 桌面端（只关窗口不算），待第 3.4 步首轮 `once slack` 完成后再重新打开。
- **手工凭据（macOS / Windows 通用兜底）**：若自动读取不可用或用户更倾向手工配置，先收紧 `$DATA/config.toml` 权限（macOS `chmod 600`），让**用户本人**填入（不要把真实 token 贴在对话中）：
  ```toml
  [slack]
  cookie = "xoxd-..."
  tokens = ["xoxc-..."]          # 每个 workspace 一个
  # workspaces = ["Acme"]        # 可选：只采指定 workspace
  # backfill_days = 30           # 可选：新勾选会话往前补历史天数
  ```
  或通过环境变量 `MEMLOG_SLACK_COOKIE` 与 `MEMLOG_SLACK_TOKENS`（逗号分隔）提供。

### 3.3 启用并首轮采集

```bash
# macOS
.venv/bin/memlog source slack on
.venv/bin/memlog once slack

# Windows (PowerShell / cmd)
.venv\Scripts\memlog source slack on
.venv\Scripts\memlog once slack
```

首次运行请给足 5–10 分钟超时。macOS 若弹出钥匙串授权框，请用户点「始终允许」。

### 3.4 配置白名单并同步

首轮成功后确认会话已写入白名单，询问用户选择默认策略之一，再同步并采一轮：

- 全部频道和私聊都采：`.venv/bin/memlog whitelist-default slack on --apply-existing`
- 只采私聊，频道手动勾：`.venv/bin/memlog whitelist-default slack on --dm --apply-existing`
- 全部手动勾：保持默认，在白名单文件里将目标行改为 `[x]` 或 `[~]`

```bash
.venv/bin/memlog whitelist-sync
.venv/bin/memlog once slack
```

## 4. 验收勾选标准

- [ ] `plugins/slack/manifest.toml` 已就位，且 `git status` 未将其标为未跟踪文件。
- [ ] macOS 已编译 `bin/memlog-keychain`（Windows 已生成 `$DATA\state\slack\cookie.bin` 或已配置手工凭据）。
- [ ] `.venv/bin/memlog once slack` 返回 `'outcome': 'ok'`，`$DATA/logs/slack.log` 无认证或致命错误。
- [ ] 白名单勾选至少一个有近期消息的会话并 `whitelist-sync` 后，`once slack` 正常入库（`stored >= 0` 且重复运行无重复事件）。
- [ ] `.venv/bin/memlog doctor` 无 Slack 相关 ❌ 项。
- [ ] 单测 `.venv/bin/pytest -q recipes/slack` 全部通过。
