# Recipe: 本地 Markdown / Obsidian 笔记（`markdown-notes`）

> 适用平台：macOS / Windows / Linux（纯 Python 标准库，零外部依赖）  
> 目标安装目录：`plugins/markdown-notes/`（已被 `.gitignore` 忽略，核心升级不会覆盖）  
> 定位：跨平台最小可运行样板蓝图，演示如何把任意本地 Markdown 或 Obsidian 笔记目录按修改时间增量接入 memlog。

---

## 1. 接入思路

- **数据源**：扫描本地指定目录（`MEMLOG_MARKDOWN_NOTES_DIR` 或 `$DATA/config.toml` 的 `[markdown-notes] dir`）下所有 `.md` 文件（自动跳过 `.obsidian/`、`.git/`、`.trash/`、`node_modules/` 等隐藏/构建目录）。
- **会话单元划分**：默认按相对路径的**顶级子目录**作为采集单元（例如 `projects/alpha.md` → 单元 `projects`，根目录下的文件归入单元 `root`），每个笔记文件作为一条可覆盖更新的事件（`id` 为相对路径的 POSIX 形式）。
- **鉴权方式**：无（纯本机文件只读访问）。
- **游标与增量**：`MEMLOG_CURSOR` 为每个已放行单元记录 `{rel_path: mtime_ns}`：
  - 首次或文件修改时间变化时输出事件（同 `id` 覆盖更新）；
  - 已跟踪文件从磁盘删除时输出 `delete` 撤回记录；
  - **未放行白名单单元不推进游标**，用户后续勾选后自动完整补采；
  - 支持 `MEMLOG_QUICK=1` 与 `MEMLOG_RUN_MODE=partial`（局部轮仅扫描 `MEMLOG_TARGETS` 命中且已放行的单元，不推进全局游标）。
- **隐私与白名单**：`whitelist = "required"`，首次运行只上报目录单元，不读取正文；仅当用户在白名单勾选后才读取对应子目录的笔记内容。

## 2. 已知环境坑

- **目录未配置或路径不存在**：未配置目录时插件直接报错退出且不推进游标；确认 `$DATA/config.toml` 中路径使用正斜杠或双反斜杠转义（Windows）。
- **超大文件与二进制伪装 `.md`**：默认跳过超过 `max_bytes`（默认 512 KB）的文件，读文本使用 `utf-8` + `errors="replace"`，避免坏编码中断整轮采集。
- **Obsidian 同步冲突 / 隐藏目录**：已默认忽略所有 `.` 开头的隐藏目录及文件；如需自定义忽略目录，可在 `plugins/markdown-notes/plugin.py` 调整 `SKIP_DIRS`。
- **常见报错自愈**：
  - `notes directory not configured` → 按第 3.2 步配置 `[markdown-notes] dir` 或环境变量 `MEMLOG_MARKDOWN_NOTES_DIR`。
  - `notes directory not found` → 检查路径拼写、外部盘挂载状态或 Windows 路径转义。

## 3. 参考实现与安装步骤（给 Agent 执行）

### 3.1 复制蓝图到 `plugins/markdown-notes/`

```bash
cp -R recipes/markdown-notes plugins/markdown-notes
```

### 3.2 配置笔记目录

在 `$DATA/config.toml` 中添加（把路径替换为用户实际的笔记或 Obsidian Vault 目录）：

```toml
[markdown-notes]
dir = "/path/to/your/notes"
# max_bytes = 524288          # 可选：单文件最大字节数（默认 512 KB）
# author_name = "Me"          # 可选：写入事件的作者显示名
```

也可通过环境变量 `MEMLOG_MARKDOWN_NOTES_DIR` 覆盖（优先级高于 `config.toml`）。

### 3.3 启用、首轮发现单元与勾选白名单

```bash
.venv/bin/memlog source markdown-notes on
.venv/bin/memlog once markdown-notes
```

首轮会在白名单中列出笔记根目录下的各个子目录单元。请用户勾选需要检索的目录后执行：

```bash
.venv/bin/memlog whitelist-sync
.venv/bin/memlog once markdown-notes
```

## 4. 验收勾选标准

- [ ] `plugins/markdown-notes/manifest.toml` 已就位，且 `git status` 未将其标为未跟踪文件。
- [ ] 首轮 `once markdown-notes` 返回 `'outcome': 'ok'`，上报目录单元但不写入未放行正文。
- [ ] 白名单勾选目标目录并 `whitelist-sync` 后，再次 `once markdown-notes` 成功入库，且连续跑两次幂等无重复。
- [ ] 修改某篇已放行笔记后再次 `once markdown-notes`，检索结果更新为最新正文；删除该笔记后再次运行，旧事件被撤回。
- [ ] 单测 `.venv/bin/pytest -q recipes/markdown-notes` 全部通过。
