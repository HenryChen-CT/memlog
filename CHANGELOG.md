# 更新记录（Changelog）

按日期倒序记录面向使用者的主要变动、跨仓库联动关系与升级方式。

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
