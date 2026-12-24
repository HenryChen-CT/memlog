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
import adaptive_local  # noqa: E402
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
        return tomllib.loads((home / "config.toml").read_text(encoding="utf-8")).get("qqdb", {}).get(key, default)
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


GROUP_BY_ID = ('SELECT "40001" AS msg_id, "40050" AS ts, "40020" AS sender_uid, '
               '"40090" AS name_remark, "40093" AS name_card, "40011" AS msg_type, '
               '"40012" AS subtype, "40800" AS blob, "40021" AS conv_key '
               'FROM group_msg_table WHERE "40021" = ? AND "40001" = ? LIMIT 1')
C2C_BY_ID = ('SELECT "40001" AS msg_id, "40050" AS ts, "40020" AS sender_uid, '
             'NULL AS name_remark, NULL AS name_card, "40011" AS msg_type, '
             '"40012" AS subtype, "40800" AS blob, "40021" AS conv_key '
             'FROM c2c_msg_table WHERE "40021" = ? AND "40001" = ? LIMIT 1')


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


def run_mode_and_targets(cursor: dict) -> tuple[str, list[str]]:
    """解析核心下发的运行模式（full / partial / quick）与局部目标列表。"""
    raw_mode = (os.environ.get("MEMLOG_RUN_MODE") or "").strip().lower()
    if os.environ.get("MEMLOG_QUICK") == "1" or raw_mode == "quick":
        return ("quick" if cursor.get("ts") else "full"), []
    if raw_mode == "partial":
        raw_targets = load_json_env("MEMLOG_TARGETS", [])
        targets = [str(t).strip() for t in raw_targets if isinstance(t, str) and t.strip()] \
            if isinstance(raw_targets, list) else []
        return "partial", targets
    return "full", []


def my_names() -> set[str]:
    cfg = state_dir().parent / "config.toml"
    try:
        return set(tomllib.loads(cfg.read_text(encoding="utf-8")).get("qq", {}).get("my_names", []))
    except (OSError, ValueError):
        return set()


def source_signature(account: Path) -> list:
    """(db 大小/mtime, wal 大小/mtime)：判断这轮有没有新数据可读。"""
    return adaptive_local.source_signature(account)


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


def _image_md5s(event: dict) -> list[str]:
    return [
        str(att["md5"]).lower()
        for att in (event.get("attachments") or ())
        if isinstance(att, dict) and att.get("type") == "image" and isinstance(att.get("md5"), str)
    ]


def _has_retryable_ocr_miss(event: dict, ocr) -> bool:
    """判断本条消息是否还有图片因尚未落盘或临时失败而需要延后重试 OCR。"""
    if render.IMAGE not in (event.get("text") or ""):
        return False
    if ocr is None:
        return True
    outcomes = getattr(ocr, "outcomes", None) or {}
    retryable = False
    for att in (event.get("attachments") or ()):
        if not isinstance(att, dict) or att.get("type") != "image":
            continue
        key = att.get("md5") or att.get("local_path") or ""
        status = outcomes.get(key)
        if status in ("missing", "failed", None):
            retryable = True
    return retryable


def _fetch_message_by_id(conn, kind: str, conv_key: str, msg_id: int) -> dict | None:
    sql = GROUP_BY_ID if kind == "group" else C2C_BY_ID
    rows = db.dict_rows(conn, sql, (conv_key, msg_id))
    return rows[0] if rows else None


def _backfill_pending_ocr(
    conn,
    pending_ocr: adaptive_local.PendingOcrQueue,
    convs_by_key: dict[str, dict],
    allowed: set[str],
    seen_event_ids: set[str],
    *,
    my_uid: str | None,
    names: set[str],
    ocr,
    remarks: dict[str, str],
    now: int,
    budget: int,
) -> int:
    """完整轮兜底：对之前快速轮/局部轮或图片晚到留下的待补写条目做幂等 OCR 回写。"""
    backfilled = 0
    for item in pending_ocr.due_items(now, allowed):
        if backfilled >= budget:
            break
        ev_id = str(item.get("id") or "")
        if ev_id in seen_event_ids:
            continue
        conv_key = str(item.get("conv_key") or "")
        kind = str(item.get("kind") or "")
        msg_id = int(item.get("msg_id") or 0)
        conv = convs_by_key.get(conv_key)
        if conv is None:
            # 无法在当前会话清单中映射出会话名以复核白名单授权：安全清理，绝不盲目回写
            pending_ocr.mark_done(kind, msg_id)
            continue
        conv = {k: v for k, v in conv.items() if not k.startswith("_")}
        if conv["id"] not in allowed:
            pending_ocr.mark_done(kind, msg_id)
            continue
        row = _fetch_message_by_id(conn, kind, conv_key, msg_id)
        if row is None:
            pending_ocr.mark_done(kind, msg_id)
            continue
        event = render.message_event(conv, row, my_uid=my_uid, my_names=names, ocr=ocr, remarks=remarks)
        if not event:
            pending_ocr.mark_done(kind, msg_id)
            continue
        if _has_retryable_ocr_miss(event, ocr):
            # 仍有晚到图片未落盘：若本次部分图片已识别出文字，仍幂等回写已有进展
            if "[图片 OCR]" in event["text"]:
                emit({"type": "event", "event": event})
                backfilled += 1
            pending_ocr.mark_retry(kind, msg_id, now)
        else:
            if "[图片 OCR]" in event["text"]:
                emit({"type": "event", "event": event})
                backfilled += 1
            pending_ocr.mark_done(kind, msg_id)
    return backfilled


def _emit_all(account: Path, conn, work: Path, db_key: str, cursor: dict,
              allowed: set[str], sig: list, now: int, quick: bool = False,
              run_mode: str | None = None, targets: list[str] | None = None,
              pending_ocr: adaptive_local.PendingOcrQueue | None = None) -> int:
    """支持三种轮次：
    - full：完整轮，含 OCR、延后 OCR 幂等补写、会话列表与全局游标推进；
    - quick（MEMLOG_QUICK=1）：未读现查快速轮，不做 OCR、不交游标，但上报已读位置；
    - partial（MEMLOG_RUN_MODE=partial）：变化提示触发的局部轮，不做 OCR、不报会话列表、不推进全局游标，
      仅扫描白名单内（及可选 targets 交集）的新消息，并将含图片消息记入延后 OCR 队列。
    """
    mode = run_mode or ("quick" if quick else "full")
    fast = mode in ("quick", "partial")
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
    if not fast:            # 快速轮与局部轮不报会话清单：核心每收到一个会话就写一次库，几十个会话要多等一两秒
        for conv in sorted(conversations.values(), key=lambda c: (c["kind"], c["name"])):
            emit({"type": "conversation",
                  "conversation": {"id": conv["id"], "name": conv["name"], "kind": conv["kind"]}})

    # 每个会话的起读点：白名单老会话只看游标之后（含重叠），新勾选的会话回填 BACKFILL_DAYS
    previously = set(cursor.get("allow") or [])
    base_since = int(cursor.get("ts") or 0) - OVERLAP_SECONDS
    if not cursor.get("ts"):
        base_since = now - int(BACKFILL_DAYS * 86400)
    backfill_since = now - int(BACKFILL_DAYS * 86400)
    if fast:
        # 快速轮/局部轮只要游标之后的新消息，不回看、不回填：游标不早于完整轮见过的最新一条消息，回看到的都是
        # 完整轮已经带着图片文字入库的，再交一遍（不带图片文字）会把它们盖掉（2026-11-27 实测盖了 3 条）
        floor = int(cursor.get("ts") or (now - OVERLAP_SECONDS))
        base_since = backfill_since = floor
    target_set = set(targets or ())
    since_by_key = {}
    for conv in conversations.values():
        if conv["id"] not in allowed:
            continue
        if mode == "partial" and target_set and conv["id"] not in target_set and conv["_key"] not in target_set:
            continue
        since_by_key[conv["_key"]] = backfill_since if conv["id"] not in previously else base_since

    wanted = {k: v for k, v in convs_by_key.items() if k in since_by_key}
    if mode != "partial":
        try:
            read = read_positions(conn, wanted, my_uid, now - int(LIST_DAYS * 86400), masks)
        except Exception as e:          # 未读表的结构是推断的：读不了不能影响采消息
            print(f"[qqdb] 已读位置读取失败：{e}", file=sys.stderr)
            read = {}
        if read:
            emit({"type": "meta", "key": "read", "value": {"at": iso(now), "conversations": read}})
        lap("已读位置")

    queue = pending_ocr if pending_ocr is not None else adaptive_local.PendingOcrQueue(work)
    queue.prune(now, allowed)

    emitted = 0
    ocr_backfilled = 0
    seen_event_ids: set[str] = set()
    max_ts = int(cursor.get("ts") or 0)
    ocr = None if fast else image_ocr.ImageOcr(account)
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
            row_ts = int(row.get("ts") or 0)
            max_ts = max(max_ts, row_ts)
            event = render.message_event(conv, row, my_uid=my_uid, my_names=names, ocr=ocr, remarks=remarks)
            if not event:
                continue
            emit({"type": "event", "event": event})
            emitted += 1
            seen_event_ids.add(event["id"])
            conv_key = str(row.get("conv_key") or "")
            msg_id = int(row.get("msg_id") or 0)
            if fast:
                if render.IMAGE in event["text"] and conv_key and msg_id:
                    queue.enqueue(
                        conv_id=conv["id"],
                        conv_key=conv_key,
                        kind=conv["kind"],
                        msg_id=msg_id,
                        ts=row_ts,
                        md5s=_image_md5s(event),
                        now_ts=now,
                    )
            else:
                if _has_retryable_ocr_miss(event, ocr) and conv_key and msg_id:
                    is_new = queue.enqueue(
                        conv_id=conv["id"],
                        conv_key=conv_key,
                        kind=conv["kind"],
                        msg_id=msg_id,
                        ts=row_ts,
                        md5s=_image_md5s(event),
                        now_ts=now,
                    )
                    if not is_new:
                        queue.mark_retry(conv["kind"], msg_id, now)
                elif msg_id:
                    queue.mark_done(conv["kind"], msg_id)
            if emitted >= MAX_EVENTS:
                break
        if not fast and emitted < MAX_EVENTS:
            ocr_backfilled = _backfill_pending_ocr(
                conn,
                queue,
                convs_by_key,
                allowed,
                seen_event_ids,
                my_uid=my_uid,
                names=names,
                ocr=ocr,
                remarks=remarks,
                now=now,
                budget=MAX_EVENTS - emitted,
            )
            emitted += ocr_backfilled
    finally:
        queue.save()
        if ocr is not None:
            ocr.close()
    lap("读消息 + 渲染")
    steps[-1] += f"（其中读库 {read_s:.1f}s）"
    if ocr is not None and any(ocr.stats.values()):
        took = "，".join(f"{k} {v:.1f}s" for k, v in ocr.seconds.items())
        print(f"[qqdb] 图片识别 {ocr.stats}（{took}）", file=sys.stderr)
    mode_tag = "快速轮 " if mode == "quick" else ("局部轮 " if mode == "partial" else "")
    backfill_note = f"（延后 OCR 补写 {ocr_backfilled} 条）" if ocr_backfilled else ""
    print(f"[qqdb] {mode_tag}各步 {'，'.join(steps)}，消息 {emitted} 条{backfill_note}", file=sys.stderr)

    if not fast:
        # 游标 = max(上次, 本轮见到的最新消息, now-重叠)：单调不回退；空闲时下次只看最近一小时
        cursor_ts = max(int(cursor.get("ts") or 0), max_ts, now - OVERLAP_SECONDS)
        emit({"type": "cursor", "value": {"ts": cursor_ts, "my_uid": my_uid, "sig": sig,
                                          "allow": sorted(allowed), "account": str(account)}})
    emit({"type": "heartbeat"})
    return 0


def find_account(cursor: dict, fast: bool) -> Path | None:
    """快速轮/局部轮直接用上一个完整轮记下的账号目录（找一遍要 0.7 秒），目录不在了再重新找。"""
    cached = Path(cursor["account"]) if fast and isinstance(cursor.get("account"), str) else None
    if cached and (cached / "nt_db" / "nt_msg.db").is_file():
        return cached
    return db.account_dir()


def _partial_sig_covered(watch_state: dict, sig: list, allowed_sorted: list[str], targets: list[str]) -> bool:
    """判断本轮局部刷新是否已被上一次同签名的局部轮完全覆盖（去重空转，仅比较哈希指纹）。"""
    allow_h = adaptive_local.list_hash(allowed_sorted)
    if watch_state.get("partial_sig") != sig or watch_state.get("partial_allow_hash") != allow_h:
        return False
    if watch_state.get("partial_all_targets") is True:
        return True
    prev_hashes = watch_state.get("partial_target_hashes")
    if not isinstance(prev_hashes, list) or not targets:
        return False
    want_hashes = {adaptive_local.conv_hash(t) for t in targets}
    return want_hashes.issubset(set(prev_hashes))


def main() -> int:
    now = int(time.time())
    if adaptive_local.is_paused(state_dir(), now_ts=now):
        emit({"type": "heartbeat"})
        return 0        # 采集已暂停：零开销跳过

    cursor = load_json_env("MEMLOG_CURSOR", {}) or {}
    mode, targets = run_mode_and_targets(cursor)
    fast = mode in ("quick", "partial")
    account = find_account(cursor, fast)
    if account is None:
        emit({"type": "error", "message": "找不到 QQ 账号数据目录（nt_qq_*/nt_db/nt_msg.db）"})
        return 1
    allowed = allowed_ids()
    allowed_sorted = sorted(allowed)
    work = state_dir() / "qqdb"
    change_filter = adaptive_local.ChangeFilter(work)
    pending_ocr = adaptive_local.PendingOcrQueue(work)
    pending_ocr.prune(now, allowed)
    pending_ocr.save()

    if mode == "partial":
        if not allowed:
            emit({"type": "heartbeat"})
            return 0    # 白名单为空：局部轮无需解密或同步镜像
        watch_state = change_filter.load()
        if now < change_filter.backoff_until(watch_state):
            emit({"type": "heartbeat"})
            return 0    # 局部轮退避期：让完整轮兜底恢复

    sig = source_signature(account)
    same_source_and_allow = (
        cursor.get("sig") == sig
        and cursor.get("allow") == allowed_sorted
        and bool(cursor.get("ts"))
    )
    if same_source_and_allow:
        if fast or not pending_ocr.has_ready_image(account, now, allowed, image_ocr.has_image_on_disk):
            emit({"type": "heartbeat"})
            return 0    # 源库、白名单都没变且无已落盘的延后 OCR 图片：直接空轮跳过
    elif mode == "partial":
        watch_state = change_filter.load()
        if _partial_sig_covered(watch_state, sig, allowed_sorted, targets):
            emit({"type": "heartbeat"})
            return 0    # 同一份 WAL 签名已被前一次局部轮扫过：去噪跳过

    try:
        db_key = db.key()
    except Exception as e:
        if mode == "partial":
            change_filter.record_failure(now)
        emit({"type": "error", "message": str(e)[:300]})
        return 1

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
            rc = _emit_all(
                account, conn, work, db_key, cursor, allowed, sig, now,
                quick=(mode == "quick"), run_mode=mode, targets=targets,
                pending_ocr=pending_ocr,
            )
            if rc == 0:
                if mode == "partial":
                    st = change_filter.load()
                    st["partial_sig"] = list(sig)
                    st["partial_allow_hash"] = adaptive_local.list_hash(allowed_sorted)
                    st["partial_all_targets"] = not bool(targets)
                    st["partial_target_hashes"] = sorted({adaptive_local.conv_hash(t) for t in targets})
                    st.pop("partial_allow", None)
                    st.pop("partial_targets", None)
                    st["last_sig"] = list(sig)
                    st["last_emit_at"] = float(now)
                    st["failures"] = 0
                    st["backoff_until"] = 0.0
                    change_filter.save(st)
                elif mode == "full":
                    change_filter.record_success(sig, now)
            return rc
        except Exception as e:
            last_error = e
            db.invalidate_mirror(work)      # 下一轮（或本次重试）整份重建
        finally:
            if conn is not None:
                try:
                    conn.close()
                except Exception:
                    pass
    if mode == "partial":
        change_filter.record_failure(now)
    emit({"type": "error", "message": f"读取 QQ 数据库失败：{last_error}"[:500]})
    return 1


if __name__ == "__main__":
    sys.exit(main())
