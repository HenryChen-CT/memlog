"""QQ 本地库插件（poll）：从 nt_msg.db 增量读取白名单会话的消息。

流程：
1. 钥匙串取 key（service=memlog-qq-db-key）；
2. 维护一份 memlog 私有目录里的镜像：首次整份剥离 1024 字节头，之后逐块比较、只写变化的块；
   `-wal` 很小，每次整份覆盖。镜像和源库一样**仍是密文**（只去了文件头）。
3. 用 SQLCipher 打开镜像（页内解密，明文不落盘），按游标读白名单群 / 私聊的新消息。
4. 镜像常驻复用；读失败时删掉镜像，下一轮整份重建。

隐私边界（议题 7）：只有 MEMLOG_ALLOW_FILE 里允许的会话才输出消息正文。

为什么不做"每次整份复制"：QQ 运行期间 nt_msg.db 主文件几乎每十几秒就被 WAL checkpoint
一次（2026-10-22 实测），整份复制会让 15 分钟一轮变成每天上百 GB 写入；增量同步后每轮
只写 checkpoint 变化的少量块。
"""
import json
import os
import sys
import time
import tomllib
from datetime import datetime, timezone
from pathlib import Path

HERE = Path(__file__).resolve().parent
sys.path.insert(0, str(HERE))          # -I 模式不会自动把脚本目录加入 sys.path
import db  # noqa: E402
import ocr as image_ocr  # noqa: E402
import pb  # noqa: E402
import render  # noqa: E402

def _config_value(key: str, env_name: str, default):
    """环境变量 > config.toml 的 [qqdb] 段 > 默认值。"""
    raw = os.environ.get(env_name)
    if raw:
        return raw
    try:
        home = Path(os.environ.get("MEMLOG_STATE_DIR")
                    or Path.home() / "Library/Application Support/memlog/state").parent
        return tomllib.loads((home / "config.toml").read_text()).get("qqdb", {}).get(key, default)
    except (OSError, ValueError):
        return default


OVERLAP_SECONDS = 1800          # 回看 30 分钟，接住迟到 / 编辑消息；重复的由核心按 id 去重
LIST_DAYS = float(_config_value("list_days", "MEMLOG_QQDB_LIST_DAYS", 7))
BACKFILL_DAYS = float(_config_value("backfill_days", "MEMLOG_BACKFILL_DAYS", 3))
MAX_EVENTS = int(_config_value("max_events", "MEMLOG_QQDB_MAX_EVENTS", 20000))

GROUP_SELECT = ('SELECT "40001" AS msg_id, "40050" AS ts, "40020" AS sender_uid, '
                '"40090" AS name_remark, "40093" AS name_card, "40011" AS msg_type, '
                '"40012" AS subtype, "40800" AS blob, "40021" AS conv_key '
                'FROM group_msg_table WHERE "40021" IN ({}) AND "40050" > ? '
                'ORDER BY "40050"')
C2C_SELECT = ('SELECT "40001" AS msg_id, "40050" AS ts, "40020" AS sender_uid, '
              'NULL AS name_remark, NULL AS name_card, "40011" AS msg_type, '
              '"40012" AS subtype, "40800" AS blob, "40021" AS conv_key '
              'FROM c2c_msg_table WHERE "40021" IN ({}) AND "40050" > ? '
              'ORDER BY "40050"')


def emit(obj) -> None:
    print(json.dumps(obj, ensure_ascii=False), flush=True)


def state_dir() -> Path:
    return Path(os.environ.get("MEMLOG_STATE_DIR")
                or Path.home() / "Library/Application Support/memlog/state")


def load_json_env(name: str, default):
    raw = os.environ.get(name)
    if not raw:
        return default
    try:
        return json.loads(raw)
    except ValueError:
        return default


def allowed_ids() -> set[str]:
    try:
        with open(os.environ["MEMLOG_ALLOW_FILE"], encoding="utf-8") as f:
            data = json.load(f)
        return {str(x) for x in data}
    except (OSError, KeyError, ValueError):
        return set()


def my_names() -> set[str]:
    cfg = state_dir().parent / "config.toml"
    try:
        return set(tomllib.loads(cfg.read_text()).get("qq", {}).get("my_names", []))
    except (OSError, ValueError):
        return set()


def source_signature(account: Path) -> list:
    """(db 大小/mtime, wal 大小/mtime)：判断这轮有没有新数据可读。"""
    sig = []
    for name in ("nt_msg.db", "nt_msg.db-wal"):
        try:
            st = (account / "nt_db" / name).stat()
            sig += [st.st_size, st.st_mtime_ns]
        except OSError:
            sig += [0, 0]
    return sig


def detect_my_uid(conn) -> str | None:
    """我的 uid：私聊里「发送人 ≠ 对方」出现最多的那个；没有私聊就取群聊 direction=1 的发送人。"""
    row = conn.execute(
        'SELECT "40020", COUNT(*) FROM c2c_msg_table '
        'WHERE "40020" IS NOT NULL AND "40020" <> "" AND "40020" <> "40021" '
        'GROUP BY 1 ORDER BY 2 DESC LIMIT 1').fetchone()
    if row:
        return row[0]
    row = conn.execute(
        'SELECT "40020", COUNT(*) FROM group_msg_table '
        'WHERE "40013" = 1 AND "40020" IS NOT NULL AND "40020" <> "" '
        'GROUP BY 1 ORDER BY 2 DESC LIMIT 1').fetchone()
    return row[0] if row else None


MUTED_MASKS = (2, 3, 4)     # 群的消息设置（group_list 60252）：1 接收并提醒，2 收进群助手，3 屏蔽，4 接收不提醒


def read_groups(account: Path, work: Path, db_key: str) -> tuple[dict[int, str], dict[int, int]]:
    """(群名, 消息设置)，都按群号。消息设置的取值是按本机数据对出来的（2026-11-27：用户确认设了免打扰的
    「午饭」是 4，没设的两个群是 1），QQ 的 Dock 角标不算免打扰的群。读不到这一列时只给群名。"""
    path = db.strip_copy_small(account / "nt_db" / "group_info.db", work, "group_info")
    if path is None:
        return {}, {}
    names, masks = {}, {}
    try:
        conn = db.open_encrypted(path, db_key)
        try:
            rows = conn.execute('SELECT "60001", "60007", "60026", "60252" FROM group_list').fetchall()
        except Exception:
            rows = [(*r, None) for r in conn.execute('SELECT "60001", "60007", "60026" FROM group_list')]
        for code, name, remark, mask in rows:
            name = (name or "").strip() or (remark or "").strip()
            if code is not None and name:
                names[int(code)] = name
                if isinstance(mask, int):
                    masks[int(code)] = mask
        conn.close()
    except Exception:
        return {}, {}
    finally:
        path.unlink(missing_ok=True)
    return names, masks


def read_group_names(account: Path, work: Path, db_key: str) -> dict[int, str]:
    return read_groups(account, work, db_key)[0]


def read_profiles(account: Path, work: Path, db_key: str) -> tuple[dict[str, str], dict[str, str]]:
    """(显示名, 好友备注)，都按 uid。显示名 = 备注 > 昵称；备注只含我给好友设过备注的。"""
    path = db.strip_copy_small(account / "nt_db" / "profile_info.db", work, "profile_info")
    if path is None:
        return {}, {}
    names, remarks = {}, {}
    try:
        conn = db.open_encrypted(path, db_key)
        for uid, nick, remark in conn.execute('SELECT "1000", "20002", "20009" FROM profile_info_v6'):
            remark = (remark or "").strip()
            name = remark or (nick or "").strip()
            if uid and name:
                names[uid] = name
            if uid and remark:
                remarks[uid] = remark
        conn.close()
    except Exception:
        return {}, {}
    finally:
        path.unlink(missing_ok=True)
    return names, remarks


def read_profile_names(account: Path, work: Path, db_key: str) -> dict[str, str]:
    return read_profiles(account, work, db_key)[0]


def conversation_list(conn, groups: dict[int, str], profiles: dict[str, str], since: int) -> dict[str, dict]:
    """最近有消息的群 / 私聊；会话 id 与 AX 插件一致，用显示名。"""
    convs: dict[str, dict] = {}
    for code, _last in conn.execute(
            'SELECT "40021", MAX("40050") FROM group_msg_table WHERE "40050" > ? '
            'GROUP BY 1 ORDER BY 2 DESC', (since,)):
        try:
            name = groups.get(int(code))
        except (TypeError, ValueError):
            continue
        if name:
            convs[name] = {"id": name, "name": name, "kind": "group", "_key": str(code)}
    for uid, _last in conn.execute(
            'SELECT "40021", MAX("40050") FROM c2c_msg_table WHERE "40050" > ? '
            'GROUP BY 1 ORDER BY 2 DESC', (since,)):
        name = profiles.get(uid)
        if name:
            convs[name] = {"id": name, "name": name, "kind": "private", "_key": uid}
    return convs


def fetch_new_messages(conn, convs: dict[str, dict], since_by_key: dict[str, int]):
    """一次扫描读回所有白名单会话的新消息；按 ts 排序产出 (conv, row)。"""
    group_keys = [k for k, c in convs.items() if c["kind"] == "group"]
    c2c_keys = [k for k, c in convs.items() if c["kind"] == "private"]
    marks = {}
    for kind, keys, sql in (("group", group_keys, GROUP_SELECT), ("c2c", c2c_keys, C2C_SELECT)):
        if not keys:
            continue
        since = min(since_by_key[k] for k in keys)
        placeholder = ",".join("?" * len(keys))
        for row in db.dict_rows(conn, sql.format(placeholder), (*keys, since)):
            marks.setdefault(row.get("conv_key"), []).append(row)
    for key, rows in marks.items():
        conv = convs.get(key)
        if conv is None:
            continue
        public = {k: v for k, v in conv.items() if not k.startswith("_")}
        floor = since_by_key[key]
        for row in rows:
            if int(row.get("ts") or 0) > floor:
                yield public, row


MSG_TABLES = {"group": ("group_msg_table", "2_"), "private": ("c2c_msg_table", "1_")}
READ_TAIL = 20          # 找已读那条消息的时间时，看已读序号及之前的最后几行


def iso(ts: int) -> str:
    """和 render.message_event 的 ts 同一种写法，核心拿它和事件时间直接比大小。"""
    return datetime.fromtimestamp(int(ts), tz=timezone.utc).isoformat()


def read_positions(conn, convs: dict[str, dict], my_uid: str | None, since: int,
                   masks: dict[int, int] | None = None) -> dict[str, dict]:
    """白名单会话 → 我读到哪了，给核心算未读用（memlog/unread.py）。

    QQ 在 ``msg_unread_info_table`` 里给每个会话记了已读到的消息序号（含义是推断的，见 pb.unread_info）；
    这里换成那条消息的时间。只管 `convs`（白名单里、最近有消息的会话），每个会话两次走索引的查询。
    时间只到秒：和已读的那条同一秒到的下一条会被当成已读。
    本地库只记在这台电脑上读到哪：手机上读的不会写进来（2026-11-27 实测），核心另外用 Dock 角标修正。
    `masks` 给了就给免打扰的群标上 muted（角标不算它们，核心不列正文）。"""
    info = dict(conn.execute('SELECT "48901", "48902" FROM msg_unread_info_table'))
    # 私聊的消息表按内部编号（40027）建索引，不是 uid；群的 40027 就是群号
    c2c_ids = dict(conn.execute('SELECT "40021", MAX("40027") FROM c2c_msg_table WHERE "40050" > ? GROUP BY 1',
                                (since,)))
    out = {}
    for key, conv in convs.items():
        table, prefix = MSG_TABLES.get(conv["kind"], (None, None))
        if not table:
            continue
        seqs = pb.unread_info(info.get(prefix + str(key)))
        if "read_seq" not in seqs:
            continue
        try:
            peer = int(key) if conv["kind"] == "group" else c2c_ids.get(key)
        except (TypeError, ValueError):
            peer = None
        if peer is None:
            continue
        read = seqs["read_seq"]
        # 取已读序号及之前最后几行里最晚的时间：同一个序号可能有两行，其中一行是时间为 0 的占位行
        # （实测一个群因此把已读位置算成 1970 年，194 条看过的消息被列成未读）
        row = conn.execute(f'SELECT MAX(ts) FROM (SELECT "40050" AS ts FROM {table} WHERE "40027" = ? '
                           f'AND "40003" <= ? ORDER BY "40003" DESC LIMIT {READ_TAIL})', (peer, read)).fetchone()
        newer = conn.execute(f'SELECT 1 FROM {table} WHERE "40027" = ? AND "40003" > ? '
                             f'AND ("40020" IS NULL OR "40020" <> ?) LIMIT 1', (peer, read, my_uid or "")).fetchone()
        last_read = row[0] if row and row[0] else 0
        if not last_read and newer is None:
            continue                       # 这个会话在库里没有可比的消息
        out[conv["id"]] = {"last_read": iso(last_read), "has_unread": newer is not None, "mentions": 0}
        if conv["kind"] == "group" and (masks or {}).get(peer) in MUTED_MASKS:
            out[conv["id"]]["muted"] = True
    return out


def _emit_all(account: Path, conn, work: Path, db_key: str, cursor: dict,
              allowed: set[str], sig: list, now: int, quick: bool = False) -> int:
    """quick（MEMLOG_QUICK=1，get_unread 要的快速轮）：不做图片识别、不交游标。下一个完整轮从原来的
    位置重读这些消息，把图片里的文字补上（核心按 id 更新）。"""
    steps = []                      # 各步用时，写进 qqdb.log：刷新慢时看大头在哪（2026-10-28）
    mark = time.monotonic()

    def lap(name):
        nonlocal mark
        steps.append(f"{name} {time.monotonic() - mark:.1f}s")
        mark = time.monotonic()

    groups, masks = read_groups(account, work, db_key)
    lap("群名")
    profiles, remarks = read_profiles(account, work, db_key)
    lap("昵称")
    my_uid = cursor.get("my_uid") or detect_my_uid(conn)
    names = my_names()
    lap("我的 uid")

    conversations = conversation_list(conn, groups, profiles, now - int(LIST_DAYS * 86400))
    lap("会话列表")
    convs_by_key = {c["_key"]: c for c in conversations.values()}
    if not quick:           # 快速轮不报会话清单：核心每收到一个会话就写一次库，几十个会话要多等一两秒
        for conv in sorted(conversations.values(), key=lambda c: (c["kind"], c["name"])):
            emit({"type": "conversation",
                  "conversation": {"id": conv["id"], "name": conv["name"], "kind": conv["kind"]}})

    # 每个会话的起读点：白名单老会话只看游标之后（含重叠），新勾选的会话回填 BACKFILL_DAYS
    previously = set(cursor.get("allow") or [])
    base_since = int(cursor.get("ts") or 0) - OVERLAP_SECONDS
    if not cursor.get("ts"):
        base_since = now - int(BACKFILL_DAYS * 86400)
    backfill_since = now - int(BACKFILL_DAYS * 86400)
    if quick:
        # 快速轮只要游标之后的新消息，不回看、不回填：游标不早于完整轮见过的最新一条消息，回看到的都是
        # 完整轮已经带着图片文字入库的，再交一遍（不带图片文字）会把它们盖掉（2026-11-27 实测盖了 3 条）
        base_since = backfill_since = int(cursor.get("ts") or 0)
    since_by_key = {}
    for conv in conversations.values():
        if conv["id"] not in allowed:
            continue
        since_by_key[conv["_key"]] = backfill_since if conv["id"] not in previously else base_since

    wanted = {k: v for k, v in convs_by_key.items() if k in since_by_key}
    try:
        read = read_positions(conn, wanted, my_uid, now - int(LIST_DAYS * 86400), masks)
    except Exception as e:          # 未读表的结构是推断的：读不了不能影响采消息
        print(f"[qqdb] 已读位置读取失败：{e}", file=sys.stderr)
        read = {}
    if read:
        emit({"type": "meta", "key": "read", "value": {"at": iso(now), "conversations": read}})
    lap("已读位置")
    emitted = 0
    max_ts = int(cursor.get("ts") or 0)
    ocr = None if quick else image_ocr.ImageOcr(account)
    read_s = 0.0
    try:
        rows = fetch_new_messages(conn, wanted, since_by_key)
        while True:
            t = time.monotonic()
            try:
                conv, row = next(rows)
            except StopIteration:
                read_s += time.monotonic() - t
                break
            read_s += time.monotonic() - t
            max_ts = max(max_ts, int(row.get("ts") or 0))
            event = render.message_event(conv, row, my_uid=my_uid, my_names=names, ocr=ocr, remarks=remarks)
            if not event:
                continue
            emit({"type": "event", "event": event})
            emitted += 1
            if emitted >= MAX_EVENTS:
                break
    finally:
        if ocr is not None:
            ocr.close()
    lap("读消息 + 渲染")
    steps[-1] += f"（其中读库 {read_s:.1f}s）"
    if ocr is not None and any(ocr.stats.values()):
        took = "，".join(f"{k} {v:.1f}s" for k, v in ocr.seconds.items())
        print(f"[qqdb] 图片识别 {ocr.stats}（{took}）", file=sys.stderr)
    print(f"[qqdb] {'快速轮 ' if quick else ''}各步 {'，'.join(steps)}，消息 {emitted} 条", file=sys.stderr)

    if not quick:
        # 游标 = max(上次, 本轮见到的最新消息, now-重叠)：单调不回退；空闲时下次只看最近一小时
        cursor_ts = max(int(cursor.get("ts") or 0), max_ts, now - OVERLAP_SECONDS)
        emit({"type": "cursor", "value": {"ts": cursor_ts, "my_uid": my_uid, "sig": sig,
                                          "allow": sorted(allowed), "account": str(account)}})
    emit({"type": "heartbeat"})
    return 0


def find_account(cursor: dict, quick: bool) -> Path | None:
    """快速轮直接用上一个完整轮记下的账号目录（找一遍要 0.7 秒），目录不在了再重新找。"""
    cached = Path(cursor["account"]) if quick and isinstance(cursor.get("account"), str) else None
    if cached and (cached / "nt_db" / "nt_msg.db").is_file():
        return cached
    return db.account_dir()


def main() -> int:
    cursor = load_json_env("MEMLOG_CURSOR", {}) or {}
    # 快速轮（get_unread 现查）：还没跑过完整轮就照常跑完整轮
    quick = os.environ.get("MEMLOG_QUICK") == "1" and bool(cursor.get("ts"))
    account = find_account(cursor, quick)
    if account is None:
        emit({"type": "error", "message": "找不到 QQ 账号数据目录（nt_qq_*/nt_db/nt_msg.db）"})
        return 1
    allowed = allowed_ids()
    sig = source_signature(account)
    if (cursor.get("sig") == sig and cursor.get("allow") == sorted(allowed) and cursor.get("ts")):
        emit({"type": "heartbeat"})
        return 0        # 源库和授权会话都没变：直接跳过
    try:
        db_key = db.key()
    except Exception as e:
        emit({"type": "error", "message": str(e)[:300]})
        return 1

    work = state_dir() / "qqdb"
    now = int(time.time())
    last_error = None
    for attempt in (1, 2):
        conn = None
        try:
            t0 = time.monotonic()
            clean, written, full = db.prepare_mirror(account / "nt_db" / "nt_msg.db", work,
                                                     force_rebuild=(attempt == 2))
            t1 = time.monotonic()
            conn = db.open_encrypted(clean, db_key)
            print(f"[qqdb] 镜像{'整份' if full else '增量'}写 {written/1e6:.1f}MB 用时 {t1-t0:.1f}s，"
                  f"打开 {time.monotonic()-t1:.2f}s", file=sys.stderr)
            return _emit_all(account, conn, work, db_key, cursor, allowed, sig, now, quick=quick)
        except Exception as e:
            last_error = e
            db.invalidate_mirror(work)      # 下一轮（或本次重试）整份重建
        finally:
            if conn is not None:
                try:
                    conn.close()
                except Exception:
                    pass
    emit({"type": "error", "message": f"读取 QQ 数据库失败：{last_error}"[:500]})
    return 1


if __name__ == "__main__":
    sys.exit(main())
