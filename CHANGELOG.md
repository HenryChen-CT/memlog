# 更新记录（Changelog）

按日期倒序记录面向使用者的主要变动、跨仓库联动关系与升级方式。

## 0.2.0（2026-12-21）

- **新增**：OSS 公开版一键更新（`memlog update check / apply / rollback` 与菜单栏齿轮「检查更新」入口）。
- **默认保护**：通过 `update-manifest.json` 校验受管文件完整性与来源；缺少可信清单、存在本地定制、脏工作树、活跃采集或环境不兼容时一律拦截并给出说明（不提供强制覆盖）；保护自定义插件、配置、数据库、签名与 Agent 接线。
- **备份与回滚**：更新前自动备份受管文件、待重编二进制与 SQLite 数据库；替换后校验版本与服务健康，失败自动回滚，也可随时运行 `.venv/bin/memlog update rollback`。
- **可重现发版**：新增 `VERSION`、`scripts/make-manifest.py`、`scripts/package-release.py` 与 `.github/workflows/release.yml`。

## 2026-12-18

- **新增**：`memlog glossary` 只读子命令（`memlog/glossary.py`），从最近历史中提取高频英文术语、缩写与活跃同事名字，输出 JSON `{terms, people}`（纯本地 SQLite 只读，排除 `murmur` 自身数据防自污染，不返回聊天原文）。
- **跨仓库联动**：供 [Murmur](https://github.com/HenryChen-CT/murmur)（2026-12-18 及之后）在生成整理稿前可选调用，帮助大模型纠正同音/近音 ASR 错词。
- **如何升级**：在仓库目录执行 `git pull`（若不是可编辑安装，再执行 `pip install -e .`）；无需重启采集进程。
