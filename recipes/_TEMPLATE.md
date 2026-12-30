# Recipe: <插件显示名>（`<source-name>`）

> 适用平台：macOS / Windows / Linux（按实际填写）  
> 目标安装目录：`plugins/<source-name>/`（已被 `.gitignore` 忽略，核心升级不会覆盖）  
> 协议参考：`docs/plugin-author-guide.md`

---

## 1. 接入思路

- **数据源**：说明数据存放在哪里（本地文件/数据库路径、HTTP API 或 CLI）以及如何增量发现变更。
- **鉴权方式**：说明凭据来源（钥匙串、DPAPI、环境变量、`config.toml` 或无需鉴权），以及哪些步骤必须由用户本人操作。
- **游标与去重**：说明 `MEMLOG_CURSOR` 里保存什么字段、如何保证重复执行幂等、以及未放行白名单单元不推进游标的策略。
- **隐私与白名单**：说明 `whitelist = "required"` 或 `"none"` 的选择理由，以及事件里不落盘/不输出的敏感字段。

## 2. 已知环境坑

- **系统权限 / 锁定**：例如 macOS 钥匙串弹窗、Windows 文件独占锁、Full Disk Access 等。
- **版本差异 / 格式变化**：例如客户端升级后的路径、schema 或加密参数变化，及排障入口。
- **常见报错自愈**：按「报错关键词 → 原因 → 建议动作」列出 2–4 条高频问题。

## 3. 参考实现与安装步骤（给 Agent 执行）

1. **前置依赖**（如无额外依赖可写「纯 Python 标准库」）：
   ```bash
   # 安装可选依赖或编译 sensor（若有）
   ```
2. **复制到 `plugins/<source-name>/`**：
   ```bash
   cp -R recipes/<source-name> plugins/<source-name>
   ```
   > 若用户本机路径/版本有差异，只改 `plugins/<source-name>/`，不要改 `recipes/<source-name>/`。
3. **配置凭据 / 路径**（若有）：
   说明 `$DATA/config.toml` 配置段或环境变量名（提醒用户不要把真实 token 粘贴在聊天里）。
4. **启用并首轮采集**：
   ```bash
   .venv/bin/memlog source <source-name> on
   .venv/bin/memlog once <source-name>
   ```
5. **配置白名单并同步**（若适用）：
   ```bash
   .venv/bin/memlog whitelist-sync
   .venv/bin/memlog once <source-name>
   ```

## 4. 验收勾选标准

- [ ] `plugins/<source-name>/manifest.toml` 可被核心发现，且 `git status` 不把 `plugins/<source-name>/` 标为未跟踪变更。
- [ ] `.venv/bin/memlog once <source-name>` 返回 `outcome == "ok"`，stderr 无未处理异常。
- [ ] 白名单勾选至少一个会话后再次运行 `once`，`stored` 符合预期；连续跑两次幂等无重复入库。
- [ ] `.venv/bin/memlog search <关键词>` 或 MCP `search_memory` 能检索到刚采集的内容。
- [ ] 对应单测 `.venv/bin/pytest -q recipes/<source-name>` 全部通过（全虚构数据）。
