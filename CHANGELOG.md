# 更新记录（Changelog）

按日期倒序记录面向使用者的主要变动、跨仓库联动关系与升级方式。

## 0.6.0（2026-12-30）

- **插件两层架构改造（L1 内置核心 + L2 社区蓝图）**：
  - **L1 内置核心（`plugins/`）**：保留接口稳定、开箱即用的内置来源（`claude-session`、`cursor-session`、`copilot-session`、`jira`、`murmur`），随核心一起更新；
  - **L2 社区蓝图（`recipes/`）**：将强环境或长尾来源（`slack`、`qqdb`、`markdown-notes` 等）沉淀为带 `RECIPE.md` 与参考代码的社区蓝图，由用户的编程 Agent 按本机环境安装适配到 `plugins/<name>/` 并负责排障（受 `.gitignore` 与更新器保护）；
  - **`memlog doctor` 精准提示**：对缺失的本机辅助二进制（如 macOS 缺少 `bin/memlog-keychain`、`bin/memlog-image-ocr`）给出明确编译修复命令，并在已配置手工 Slack 凭据时不误报失败；
  - **更新器平滑保留迁出插件**：官方更新器自动识别并保留用户已启用且已安装的 L2 插件目录（含本地微调），不再被核心更新覆盖或拦截；
  - **暂停采集并更新（`--pause-to-update`）**：当更新仅被后台活跃采集/整理任务拦截时，支持在菜单栏更新面板一键点击「暂停采集并更新」或通过 `memlog update apply --pause-to-update` 临时暂停新采集、等待在途任务结束后继续更新，无论成功、超时还是失败回滚均自动恢复采集（且绝不误解除用户原本手动设置的暂停）；
  - **文档与 Skill 同步升级**：升级 `docs/skills/memlog-plugin-author/SKILL.md`（支持按蓝图安装、故障自愈、从零开发与贡献脱敏蓝图 3 种模式）及中英文文档。

> **升级提示（请留意）**：
> - **macOS 官方发行包一键升级用户**：已启用的 `plugins/slack/`、`plugins/qqdb/` 会**自动保留不断采**，无需手动迁移。
> - **Windows `git pull` 用户**：拉取本次切换提交后，只需**一次性**将 `recipes/slack/` 拷回 `plugins/slack/`（或让你的 Agent 按 `recipes/slack/RECIPE.md` 装回）；之后 `.gitignore` 会永久忽略 `plugins/slack/`，后续 `git pull` 不再受影响。

## 0.5.0（2026-12-30）

- **查询性能与内存优化**：
  - 补齐 5 个关键 SQLite 覆盖/复合索引（会话 ID/名称、`thread_id`、未对应账号、按人过滤），`Store` 启动改为一次性迁移并避免空 `handles` update 拿写锁，设置 WAL 64MB 截断上限；
  - `list_conversations` 改为按来源分批 `GROUP BY` 聚合，`get_topic` 支持并行 Jira 查询与 FTS5 预筛 `refs`，`search` 渲染改为 4KB 惰性生成，`bigram` 覆盖率检查加入 60 秒 TTL 缓存；
  - MCP 子进程启动不再整读近 1GB 向量文件，改为按需经 `mmap` 读取，显著降低多会话并发内存占用。
- **彻底剥离 `deja` 依赖**：移除后台常驻 `deja-bridge`、预热线程与 MCP 回退调用，memlog 完全独立运行。
- **安装文档与首页重构**：支持一句话复制给 Agent 全自动下载并安装，默认安装本地向量模型（Ollama + `bge-m3`），可选数据源插件按平台按需勾选并由 Agent 主动排障。
- **Windows 托盘（`memlog tray`）**：对应 macOS 的原生菜单栏，只用标准库，不加依赖：
  - 图标颜色表示运行、同步、休息、暂停、离线和来源出错；左键在托盘旁打开控制台窗口，右键可看各来源状态、立即刷新、暂停 / 恢复；
  - `memlog tray --install` 设置登录时自动启动并添加开始菜单快捷方式，`--uninstall` 撤销；都不需要管理员。
- **Windows 一键更新**：托盘「检查更新…」和 `memlog update check / apply` 支持 git 源码安装：显示更新内容，确认后快进到官方 `main` 并重启核心，新核心没有正常启动就自动退回旧版；有本地改动、本地提交、不在 `main` 分支或依赖有变化时拦下并说明原因，不强行覆盖。macOS 的更新方式不变。
- **独立窗口（`memlog ui --window`）**：macOS / Windows / Linux 上借用本机的 Edge、Chrome、Brave 或 Chromium 打开没有地址栏的窗口，没有时退回默认浏览器；可用环境变量 `MEMLOG_BROWSER` 指定浏览器。
- **Windows 真机适配修复**（Windows 11 24H2，中文系统、普通用户权限）：
  - `install-service` 改为只在当前用户登录时触发的计划任务，不再需要管理员；注册后立即启动，不弹控制台窗口，用电池或运行超过 72 小时也不会被系统停掉；失败时如实报错并返回非 0；
  - hook 命令改用正斜杠路径（带空格时用 8.3 短路径），Git Bash / PowerShell / cmd 都能执行；hook 输入输出固定 UTF-8，中文系统下不再乱码；
  - Claude Code 会话文件路径超过 260 个字符时不再让整个来源失败；
  - Copilot 支持新版 VS Code 的 `chatSessions/*.jsonl` 增量日志（macOS 同样生效）；
  - Cursor / Copilot 的工作目录统一盘符大小写和斜杠，同一目录不再拆成几个采集单元；Cursor 会补用会话头里的工作目录；
  - 目标文件被别的进程占用时重试；心跳和请求单被占用不再让核心退出；向量索引被 MCP 服务映射时也能重建；
  - `memlog ui` 端口被占用时正确顺延；拒绝写请求时客户端稳定收到 403，不再偶发连接中断；
  - `config.toml` 和 agent 配置文件允许带 BOM；Slack 凭据失效时给出明确提示；
  - Slack 支持自动读取 Windows 桌面端的登录 cookie（DPAPI + AES-GCM，只用系统自带的加密接口），读到后用 DPAPI 加密缓存；首次读取要先退出 Slack；
  - 语义检索默认连 `127.0.0.1`（Windows 上 `localhost` 每次多等 2 秒）；没有独立显卡的机器补算向量不再因超时毫无进展，并自动缩小批次。

## 0.4.0（2026-12-24）

- **Windows 跨平台支持**：
  - 核心路径（`%LOCALAPPDATA%\memlog`）、心跳/唤醒、文件锁、UTF-8 编码与信号处理全面适配 Windows；
  - 新增跨平台后台自启命令 `memlog install-service` / `memlog uninstall-service`（macOS LaunchAgent / Windows 计划任务），并适配 `memlog doctor`；
  - 支持 Slack（纯文字）、Jira、Claude Code / Cursor / Copilot 来源（暂不含 QQ 本地库采集与图片 OCR）；
  - 新增 GitHub Actions `windows-latest` CI。
- **零依赖跨平台本地 Web UI（`memlog ui`）**：
  - 默认监听 `127.0.0.1:18421`（支持 `--port` 与 `--no-open`），仅使用 Python 标准库，无额外依赖；
  - 支持状态总览、暂停/恢复、休息时间配置、数据源开关、白名单勾选、只读搜索与精确上下文查看；
  - 加固 Host / Content-Length 校验与数据库连接管理，异常时返回 503 JSON。
- **稳定性与性能优化**：
  - `housekeeping` 性能修复：人员归并改为单遍顺序扫描，`bigram` 增加轻量游标指纹跳过全表扫描，`whitelist` 合并计数并避免无变化重写；
  - `status.json` 心跳刷新与 `housekeeping` 解耦，避免慢清理期间误报「核心未运行」；
  - `qqdb` 图片目录按近 2 个月懒加载，避免全量扫盘；`refresh` 拆离 quick/full 请求，避免超时；
  - 修复 Windows 信号处理自死锁、UTF-8 读取编码与重建索引前的 memmap 释放问题。

## 0.3.0（2026-12-22）

- **自适应采集核心与休息时间降频**：
  - 新增可选 v2 插件协议（`MEMLOG_PROTOCOL_VERSION=2`、`MEMLOG_RUN_MODE`、`MEMLOG_TARGETS`、`MEMLOG_TRIGGER`、`MEMLOG_QUIET_HOURS`）与 `HintCoordinator` 防抖合并、冷却、小时预算及连续失败熔断回退；局部轮严禁推进全局游标、不延后完整轮、严格受原白名单授权约束；新增脱敏运行指标 `state/metrics/adaptive.jsonl`（不含消息正文或会话名）。
  - 新增本机时区跨午夜休息时间设置（默认关闭，建议 `22:00–08:00`），支持在菜单栏齿轮菜单直接开关与编辑起止时间（起止相同拒绝、不覆盖其他偏好）以及 `memlog setting quiet_hours*` CLI；休息时间降频不停止、不覆盖显式暂停，健康检查同步放宽阈值并在离开或中途关闭后即时恢复且不误报。
  - 新增核心托管、默认关闭的声明式本地文件变化探针（`[adaptive.watch]`）与可选定时轻探测调度（`[adaptive.probe]`），复用既有核心调度，不新增独立后台服务。
- **已接入自适应加速的内置来源**：
  - **QQ 本地库（`qqdb`）**：接入 `[adaptive.watch]` 声明式 WAL 变化监听，局部轮先让正文与 `[图片]` 占位快速入库，图片晚到后由完整轮按同一事件 ID 幂等补写 OCR；待补写队列仅存不可逆哈希指纹，尊重后续撤销授权。
  - **Slack（`slack`）**：接入 `[adaptive.probe]`（默认 90 秒轻探测，休息时间自动停止热轮并保留完整轮兜底），基于已有授权 `users.counts` 发现主时间线新消息并对活跃频道/thread 做定向增量；遵守多工作区隔离、单轮请求上限、429 冷却与超上限频道防饥饿。
  - 其余内置来源（`jira`、`claude-session`、`cursor-session`、`copilot-session`、`murmur`）及未声明 `partial_refresh` 的旧插件保持既有完整轮采集，完全向后兼容。
- **插件作者权威指南与示例**：新增 `docs/plugin-author-guide.md`、`docs/skills/memlog-plugin-author/SKILL.md` 与 `docs/examples/minimal-plugin/`，覆盖白名单、游标、去重与 `v0.3.0` 可选自适应协议。
- **独立原生更新面板与跨进程状态（合并原计划 0.2.1 更新体验）**：
  - 点击菜单栏齿轮「检查更新」立即弹出独立原生更新窗口，不再受菜单栏弹窗失焦收起影响；单次确认后按阶段展示真实进度（下载、校验、备份、安装、重启与健康验证），并防重复点击。
  - 新增 `state/update-state.json` 跨进程状态记录，下载失败、二次预检拦截、异常退出、自动回滚及重启成功后的原因与结果均可靠保留至用户关闭；保留现有本地定制保护与 `memlog update` CLI 兼容。
  - **从 v0.2.0 直升提示**：从 `v0.2.0` 首次一键升级到 `v0.3.0` 时，触发阶段仍由旧版 `v0.2.0` 更新器执行；升级重启后即自动切入 `v0.3.0` 新版独立更新面板并保留备份与更新完成提示。

## 0.2.0（2026-12-21）

- **新增**：OSS 公开版一键更新（`memlog update check / apply / rollback` 与菜单栏齿轮「检查更新」入口）。
- **默认保护**：通过 `update-manifest.json` 校验受管文件完整性与来源；缺少可信清单、存在本地定制、脏工作树、活跃采集或环境不兼容时一律拦截并给出说明（不提供强制覆盖）；保护自定义插件、配置、数据库、签名与 Agent 接线。
- **备份与回滚**：更新前自动备份受管文件、待重编二进制与 SQLite 数据库；替换后校验版本与服务健康，失败自动回滚，也可随时运行 `.venv/bin/memlog update rollback`。
- **可重现发版**：新增 `VERSION`、`scripts/make-manifest.py`、`scripts/package-release.py` 与 `.github/workflows/release.yml`。

## 2026-12-18

- **新增**：`memlog glossary` 只读子命令（`memlog/glossary.py`），从最近历史中提取高频英文术语、缩写与活跃同事名字，输出 JSON `{terms, people}`（纯本地 SQLite 只读，排除 `murmur` 自身数据防自污染，不返回聊天原文）。
- **跨仓库联动**：供 [Murmur](https://github.com/HenryChen-CT/murmur)（2026-12-18 及之后）在生成整理稿前可选调用，帮助大模型纠正同音/近音 ASR 错词。
- **如何升级**：在仓库目录执行 `git pull`（若不是可编辑安装，再执行 `pip install -e .`）；无需重启采集进程。
