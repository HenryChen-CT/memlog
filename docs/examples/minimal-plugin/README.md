# 最小示例插件（`minimal-notes`）

这是一个可直接运行的虚构 poll 插件，用来对照验证 [插件作者权威指南](../../plugin-author-guide.md) 中的协议与最佳实践。

- 本目录位于 `docs/examples/minimal-plugin/`，**不会被 memlog 自动发现或启用**。
- 所有数据均为虚构（`sample_feed.jsonl`），不联网、不读本机真实账号或数据库。

## 隔离快速验证

在仓库根目录或解压后的发行包目录执行以下命令。脚本在子 shell 中创建隔离临时项目副本和临时 `MEMLOG_HOME` / `MEMLOG_VAULT`，退出时自动清理，**不写入当前目录的 `plugins/`、不污染当前终端环境变量、不触碰真实数据库**（即使当前安装已存在同名 `plugins/minimal-notes` 也不会被修改或删除）：

```bash
(
  set -euo pipefail
  PY="$PWD/.venv/bin/python"
  TMP=$(mktemp -d)
  trap 'rm -rf "$TMP"' EXIT

  SANDBOX="$TMP/sandbox"
  mkdir -p "$SANDBOX/plugins"
  cp -R memlog "$SANDBOX/memlog"
  cp -R docs/examples/minimal-plugin "$SANDBOX/plugins/minimal-notes"

  export MEMLOG_HOME="$TMP/home"
  export MEMLOG_VAULT="$TMP/vault"
  export MEMLOG_OLLAMA_URL=http://127.0.0.1:9

  cd "$SANDBOX"
  PYTHONPATH="$SANDBOX" "$PY" -m memlog.cli once minimal-notes                  # 首次只发现会话，stored=0
  PYTHONPATH="$SANDBOX" "$PY" -m memlog.cli whitelist-sync
  PYTHONPATH="$SANDBOX" "$PY" -m memlog.cli whitelist minimal-notes standup all # 放行 standup 单元
  PYTHONPATH="$SANDBOX" "$PY" -m memlog.cli once minimal-notes                  # 正式入库，stored=2
  PYTHONPATH="$SANDBOX" "$PY" -m memlog.cli once minimal-notes                  # 重复运行，stored=0（无重复）
  PYTHONPATH="$SANDBOX" "$PY" -m memlog.cli search --source minimal-notes "OPS-201"
)
```

## 局部轮隔离验收（`v0.3.0` 扩展）

局部轮由核心调度内部触发，不暴露独立 CLI 子命令。在仓库根目录或解压后的发行包目录运行下方子 shell 命令，可直接按真实 Python 调用签名验证 `load_manifest(plugin_dir)`、`Whitelist(store)`、`run_poll(..., partial=True, targets=[...])` 与随后完整轮的游标/幂等契约：

```bash
(
  set -euo pipefail
  PY="$PWD/.venv/bin/python"
  TMP=$(mktemp -d)
  trap 'rm -rf "$TMP"' EXIT

  SANDBOX="$TMP/sandbox"
  mkdir -p "$SANDBOX/plugins"
  cp -R memlog "$SANDBOX/memlog"
  cp -R docs/examples/minimal-plugin "$SANDBOX/plugins/minimal-notes"

  export MEMLOG_HOME="$TMP/home"
  export MEMLOG_VAULT="$TMP/vault"
  export MEMLOG_OLLAMA_URL=http://127.0.0.1:9

  cd "$SANDBOX"
  PYTHONPATH="$SANDBOX" "$PY" - <<'PY'
import json
from pathlib import Path
from memlog.plugin import load_manifest, run_poll
from memlog.store import Store
from memlog.whitelist import Whitelist

plugin_dir = Path("plugins/minimal-notes")   # 传插件目录，不要传 manifest.toml 文件
m = load_manifest(plugin_dir)
store = Store()
wl = Whitelist(store)

# 1. 首次完整轮发现单元 -> 放行 standup（private-dm 保持未放行）-> 完整轮入库
assert run_poll(m, store, wl)["stored"] == 0
wl.sync()
wl.set("minimal-notes", "standup", "all")
assert run_poll(m, store, wl)["stored"] == 2
cursor_before = store.get_cursor("minimal-notes")

# 2. 向沙盒副本的 sample_feed.jsonl 追加两条新记录（一条已放行、一条未放行）
feed = plugin_dir / "sample_feed.jsonl"
with feed.open("a", encoding="utf-8") as fh:
    fh.write(json.dumps({
        "id": "note-2001", "channel_id": "standup", "channel_name": "Weekly Standup", "channel_kind": "group",
        "ts": "2026-10-21T09:00:00+08:00", "updated_at": "2026-10-21T09:00:00+08:00",
        "author_id": "u-lin", "author_name": "Lin Mei", "is_me": False,
        "text": "Partial refresh follow-up on OPS-202.",
    }) + "\n")
    fh.write(json.dumps({
        "id": "note-2002", "channel_id": "private-dm", "channel_name": "Samira Vance", "channel_kind": "dm",
        "ts": "2026-10-21T09:05:00+08:00", "updated_at": "2026-10-21T09:05:00+08:00",
        "author_id": "u-samira", "author_name": "Samira Vance", "is_me": False,
        "text": "Unallowed DM must not be ingested.",
    }) + "\n")

# 3. 局部轮：只入库已放行目标 standup 的 note-2001；未放行目标不入库；全局游标不变
r_partial = run_poll(m, store, wl, partial=True, targets=["standup", "private-dm"], trigger="fs_change")
assert r_partial["outcome"] == "ok" and r_partial["run_mode"] == "partial"
assert r_partial["stored"] == 1
assert store.get("minimal-notes", "note-2001") is not None
assert store.get("minimal-notes", "note-2002") is None
assert store.get_cursor("minimal-notes") == cursor_before

# 4. 随后完整轮：推进全局游标且不重复入库
r_full = run_poll(m, store, wl)
assert r_full["outcome"] == "ok" and r_full["stored"] == 0 and r_full["unchanged"] == 1
assert store.get_cursor("minimal-notes")["units"]["standup"]["id"] == "note-2001"
print("partial refresh verification passed")
PY
)
```

完整协议说明、字段定义与验收勾选表见 [`docs/plugin-author-guide.md`](../../plugin-author-guide.md)；配套隔离契约测试见 `tests/test_plugin_author_example.py`。
