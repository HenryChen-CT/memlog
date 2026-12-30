# Recipe: QQ 本地加密库（`qqdb`）

> 适用平台：仅 macOS  
> 目标安装目录：`plugins/qqdb/`（已被 `.gitignore` 忽略，核心升级不会覆盖）  
> 风险说明：本蓝图通过读取 QQ 桌面端保存在本机的加密 SQLite 数据库（`nt_msg.db`）实现离线增量采集。属于非官方接入方式；QQ 客户端升级可能导致数据库路径、表结构、解密参数或取 key 方式变化而失效，请用户知情并自行承担使用风险。

---

## 1. 接入思路

- **数据源**：macOS QQ 桌面端本地加密库 `~/Library/Containers/com.tencent.qq/Data/Library/Application Support/QQ/nt_qq_<uid>/nt_db/nt_msg.db`（SQLCipher 加密，配合 `nt_msg.db-wal` 监听增量变化）。
- **正文与附件解码**：`pb.py` / `render.py` 以纯 Python 解析 `40800` protobuf 消息段，提取文本与附件元数据（不复制原文件）；可选配合 Apple Vision OCR（`bin/memlog-image-ocr`）识别本地缓存图片文字，支持局部轮先入库正文、完整轮幂等补写 OCR。
- **鉴权方式**：数据库密钥保存在 macOS 钥匙串（`memlog-qq-db-key`），运行时通过 `bin/memlog-keychain` 读取；密钥获取脚本 `get_key.py` 需由**用户本人**在终端运行并扫码登录 QQ 副本窗口（不修改原版 `/Applications/QQ.app`）。
- **游标与本地监听**：按会话维护最新消息序号/时间戳，`manifest.toml` 声明 `[adaptive.watch]` 监听 `nt_db/nt_msg.db` 与 `nt_db/nt_msg.db-wal`，变化防抖后触发 `partial_refresh`。
- **隐私边界**：`whitelist = "required"`，只有 `MEMLOG_ALLOW_FILE` 里用户明确勾选的群或私聊才会输出消息正文；未放行会话不推进游标。

## 2. 已知环境坑

- **解密参数与 QQ 版本强绑定**：`db.py` 中解密参数按 QQ 7.0.2（53644）实测写死。若用户本机 QQ 版本不同导致 `file is not a database`，需对照 `plugins/qqdb/db.py` 调整参数或重新运行 `get_key.py`。
- **取 key 必须由用户本人操作**：`get_key.py` 会退出 QQ 并打开临时副本窗口供手机扫码登录，需要 Xcode Command Line Tools（`lldb`）。若 Agent 因策略不代跑取 key 脚本，直接将命令交给用户本人执行，等用户确认完成后再继续。
- **编译 `sqlcipher3` 需要系统库**：默认 `.venv` 不安装 `sqlcipher3`，必须先 `brew install sqlcipher` 并指定 `PKG_CONFIG_PATH` 安装可选依赖 `.[sqlcipher]`。
- **本机 OCR 二进制编译**：`sensors/build.sh` 的脚本参数名与源文件基名一致，执行 `zsh sensors/build.sh image_ocr` 会编译生成 `bin/memlog-image-ocr`（同时需要 `zsh sensors/build.sh keychain` 生成 `bin/memlog-keychain`）。未编译 OCR 时插件自动降级为 `[图片]` 占位，不影响正文入库。
- **常见报错自愈**：
  - `找不到 QQ 数据库 key` / 钥匙串读取失败 → 确认已编译 `bin/memlog-keychain`，运行 `.venv/bin/python plugins/qqdb/get_key.py --check`（退出码 `0` 可用、`1` 缺失或失效、`2` 环境依赖问题）。
  - `file is not a database` → key 失效或 QQ 版本解密参数不匹配，先重跑 `get_key.py`，仍失败则调整 `plugins/qqdb/db.py`。
  - `No module named 'sqlcipher3'` → 按第 3.2 步补装 `sqlcipher` 与 `.[sqlcipher]`。
  - 首次读取钥匙串卡住或拒绝 → 提醒用户在系统钥匙串弹窗中点击「始终允许」。

## 3. 参考实现与安装步骤（给 Agent 执行）

### 3.1 复制蓝图到 `plugins/qqdb/`

```bash
cp -R recipes/qqdb plugins/qqdb
```

### 3.2 安装系统依赖与编译 macOS 辅助二进制

```bash
brew install sqlcipher
PKG_CONFIG_PATH=/opt/homebrew/opt/sqlcipher/lib/pkgconfig .venv/bin/pip install -e '.[sqlcipher]'
zsh sensors/build.sh keychain
zsh sensors/build.sh image_ocr    # 可选：Apple Vision 本机截图 OCR（生成 bin/memlog-image-ocr）
```

### 3.3 获取并校验数据库密钥（【用户本人操作】）

先做只读检查（不退出 QQ）：

```bash
.venv/bin/python plugins/qqdb/get_key.py --check
```

若退出码为 `1`（尚未获取或已失效），请向用户说明上方风险，并请**用户本人**在终端运行并在弹出的 QQ 副本窗口中扫码登录：

```bash
.venv/bin/python plugins/qqdb/get_key.py
```

等用户确认完成后，再次运行 `--check` 确认返回码为 `0`。

### 3.4 启用、首轮采集与勾选白名单

可选：在 `$DATA/config.toml` 中设置回填天数（默认 3 天）：

```toml
[qqdb]
backfill_days = 7
```

启用并运行首轮采集（仅上报会话列表）：

```bash
.venv/bin/memlog source qqdb on
.venv/bin/memlog once qqdb
```

在白名单中勾选需要采集的群或私聊，同步并再次采集：

```bash
.venv/bin/memlog whitelist-sync
.venv/bin/memlog once qqdb
```

## 4. 验收勾选标准

- [ ] `plugins/qqdb/manifest.toml` 已就位，且 `git status` 未将其标为未跟踪文件。
- [ ] `.venv/bin/python plugins/qqdb/get_key.py --check` 返回 `0`。
- [ ] `bin/memlog-keychain` 存在（若启用图片 OCR，`bin/memlog-image-ocr` 也存在）。
- [ ] `.venv/bin/memlog once qqdb` 返回 `'outcome': 'ok'`，无解密或权限报错。
- [ ] 勾选白名单会话并 `whitelist-sync` 后再次 `once qqdb`，正文正常入库且重复运行幂等。
- [ ] 单测 `.venv/bin/pytest -q recipes/qqdb` 全部通过。
