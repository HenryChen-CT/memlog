# 更新记录（Changelog）

按日期倒序记录面向使用者的主要变动、跨仓库联动关系与升级方式。

## 2026-12-18

- **新增**：`memlog glossary` 只读子命令（`memlog/glossary.py`），从最近历史中提取高频英文术语、缩写与活跃同事名字，输出 JSON `{terms, people}`（纯本地 SQLite 只读，排除 `murmur` 自身数据防自污染，不返回聊天原文）。
- **跨仓库联动**：供 [Murmur](https://github.com/HenryChen-CT/murmur)（2026-12-18 及之后）在生成整理稿前可选调用，帮助大模型纠正同音/近音 ASR 错词。
- **如何升级**：在仓库目录执行 `git pull`（若不是可编辑安装，再执行 `pip install -e .`）；无需重启采集进程。
