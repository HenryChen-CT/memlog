import hashlib
import json
import sqlite3
import threading
from datetime import datetime, timezone

from memlog import paths
from memlog.events import Event
from memlog.fsutil import replace_file
from memlog.bigram import ensure_bigram, index_row as bigram_index_row
from memlog.index import ensure_index
from memlog.vector import ensure_vector
from memlog.redact import redact
from memlog.refs import extract_refs

SCHEMA = """
create table if not exists events(
  source text not null, id text not null,
  ts text not null, ts_end text,
  conv_id text not null, conv_name text not null, conv_kind text not null,
  actor_id text, actor_name text, is_me integer not null default 0,
  text text not null, thread_id text, capture text not null, confidence real not null,
  attachments text not null default '[]', refs text not null default '[]', extra text not null default '{}',
  content_hash text not null, version integer not null default 1,
  first_seen text not null, updated_at text not null,
  primary key (source, id));
create index if not exists events_ts on events(ts);
create index if not exists events_conv on events(source, conv_id, ts);
-- 「今日新增」每分钟数一次（health.today_counts）：没有这个索引时按来源把全部事件过一遍
create index if not exists events_first_seen on events(source, first_seen);
-- 外部程序按 (updated_at, source, id) 增量游标拉取更新（晚到 OCR、编辑正文）
create index if not exists events_updated_at on events(updated_at, source, id);
-- 读前后文用（context.event_context）：表达式要和 context._order() 一字不差，否则用不上
create index if not exists events_conv_order on events(source, conv_id,
  coalesce(nullif(json_extract(extra, '$.order_key'), ''), ts), ts);
-- 按会话 id / 名字找会话（conversations.find_conversations）：两个都有索引，or 条件才不用全表扫
create index if not exists events_conv_id on events(conv_id);
create index if not exists events_conv_name_src on events(conv_name, source, conv_id);
-- 取同一个 thread 的消息：只有 (source, …) 可用时等于扫这个来源的全部行
create index if not exists events_thread on events(source, thread_id) where thread_id is not null;
-- 列未对应账号（people.unlinked / pending）的覆盖索引
create index if not exists events_unlinked_cover on events(source, actor_id, is_me, conv_id, actor_name, ts);
create table if not exists cursors(plugin text primary key, value text not null, updated_at text not null);
create table if not exists conversations(
  source text not null, conv_id text not null, name text not null, kind text not null,
  status text not null, listed integer not null default 0, first_seen text not null, last_seen text not null,
  primary key (source, conv_id));
create table if not exists health(
  plugin text primary key, last_ok text, last_event text, last_heartbeat text,
  last_error text, last_error_at text, restarts text not null default '[]');
create table if not exists tombstones(source text not null, conv_id text, before text, created_at text not null);
-- 跨源同一个人（议题 4：按邮箱合并）。只存邮箱的哈希，不存邮箱本身
create table if not exists identities(
  source text not null, actor_id text not null, name text not null, email_hash text not null,
  updated_at text not null, primary key (source, actor_id));
create index if not exists identities_email on identities(email_hash);
"""

UTC_FLAG = "store:utc-v1"
WAL_SIZE_LIMIT = 64 * 1024 * 1024      # checkpoint 后把 WAL 文件截回这个大小，不停在历史高水位

HEALTH_FIELDS = {"last_ok", "last_event", "last_heartbeat", "last_error", "last_error_at", "restarts"}


def _safe_unlink_slack_images(local_paths: list[str], state_dir) -> int:
    """只删除位于 ``state/slack/images/`` 目录内的文件，并同步移除 index.json 里的对应条目。"""
    import os
    import tempfile
    from pathlib import Path

    root = (Path(state_dir) / "slack" / "images").resolve()
    if not root.is_dir():
        return 0
    removed_resolved: set[str] = set()
    removed = 0
    for raw in local_paths:
        if not raw or not isinstance(raw, str):
            continue
        try:
            target = Path(raw).resolve()
            target.relative_to(root)
        except (OSError, ValueError):
            continue
        if target.name == "index.json":
            continue
        try:
            if target.is_file():
                target.unlink()
                removed_resolved.add(str(target))
                removed += 1
        except OSError:
            continue
    idx = root / "index.json"
    if removed_resolved and idx.is_file():
        try:
            data = json.loads(idx.read_text(encoding="utf-8"))
        except (OSError, ValueError):
            data = None
        if isinstance(data, dict):
            changed = False
            for fid in list(data.keys()):
                entry = data[fid]
                epath = entry.get("path") if isinstance(entry, dict) else None
                if not epath:
                    continue
                try:
                    resolved = str(Path(epath).resolve())
                except OSError:
                    resolved = epath
                if resolved in removed_resolved:
                    del data[fid]
                    changed = True
            if changed:
                raw_out = json.dumps(data, ensure_ascii=False, separators=(",", ":")).encode("utf-8")
                fd, tmp = tempfile.mkstemp(prefix=".index.", suffix=".tmp", dir=str(root))
                try:
                    os.write(fd, raw_out)
                    os.close(fd)
                    replace_file(tmp, idx)
                except Exception:
                    try:
                        os.close(fd)
                    except OSError:
                        pass
                    try:
                        os.unlink(tmp)
                    except OSError:
                        pass
    return removed


def now() -> str:
    return datetime.now(timezone.utc).isoformat()


def to_utc(ts: str | None) -> str | None:
    """统一存成 UTC：检索按时间过滤、排序都是字符串比较，时区不同会比错（Jira 用 -04:00）。"""
    if ts is None:
        return None
    return datetime.fromisoformat(ts).astimezone(timezone.utc).isoformat()


def legacy_unit(row) -> str:
    """老事件的采集单元（与插件上报单元的规则一致）。"""
    from memlog.filters import SESSION_SOURCES
    if row["source"] == "jira":
        return row["conv_id"].split("-", 1)[0]
    if row["source"] in SESSION_SOURCES:
        try:
            cwd = json.loads(row["extra"] or "{}").get("cwd")
        except json.JSONDecodeError:
            cwd = None
        return cwd or row["conv_id"]
    return row["conv_id"]


def open_readonly() -> sqlite3.Connection:
    """只读连接：不建表、不迁移、不跑 pragma optimize，daemon 正持有写事务时也能立刻读。
    库文件还不存在时退回 Store() 初始化一次，避免全新环境下只读命令报错。"""
    path = paths.db_path()
    if not path.is_file():
        s = Store()
        s.close_thread()
    conn = sqlite3.connect(f"{path.as_uri()}?mode=ro", uri=True, timeout=30)
    conn.row_factory = sqlite3.Row
    conn.execute("pragma query_only = on")
    return conn


class Store:
    def __init__(self):
        paths.ensure_dirs()
        self.path = paths.db_path()
        self._local = threading.local()
        self._conns: list[tuple[threading.Thread, sqlite3.Connection]] = []
        self._conns_lock = threading.Lock()
        self.db.execute("pragma journal_mode=wal")
        self.db.executescript(SCHEMA)
        ensure_index(self.db)
        ensure_bigram(self.db)
        from memlog.people import ensure_people   # people 引用 store.now，放这里避免循环导入
        ensure_people(self.db)          # 人员对应（persons / handles）；首次打开时迁移旧的 people 表
        ensure_vector(self.db)
        self.lock = threading.Lock()
        self._once(UTC_FLAG, self._migrate_utc)
        self._migrate_columns()
        self._migrate_unit_id()
        self._drop_llm_tables()
        self.optimize(all_tables=True)

    def optimize(self, all_tables: bool = False) -> None:
        """让 SQLite 按需更新查询规划用的统计（sqlite_stat1）。库从没 ANALYZE 过时，向量检索加 person
        过滤会先扫全部向量再逐条过滤，单次 0.7 秒、整层超时（2026-10-22）；有统计后不到 1 毫秒。
        统计已是新的时几乎不花时间：打开时查全部表（0x10002），之后由整理周期定期调用。"""
        try:
            if all_tables and sqlite3.sqlite_version_info < (3, 46, 0):
                # 0x10000（打开时检查全部表）是 SQLite 3.46 才有的，旧版本没统计时直接 ANALYZE
                if not self.db.execute("select 1 from sqlite_master where name='sqlite_stat1'").fetchone():
                    self.db.execute("analyze")
            self.db.execute("pragma optimize=0x10002" if all_tables else "pragma optimize")
            self.db.commit()
        except sqlite3.OperationalError:          # 被锁住就下次再说，不能影响打开 / 整理
            pass

    @property
    def db(self) -> sqlite3.Connection:
        """每个线程一个连接：核心进程的插件线程和整理线程共用一个连接时，出现过
        InterfaceError('bad parameter or other API misuse')（2026-10-21）。WAL 模式支持多连接并发。

        线程结束后它的连接不会马上关：sqlite3.Connection 自带引用环，要等循环垃圾回收。核心每轮采集
        开一个新线程，句柄越积越多，到 launchd 的 256 上限就崩（Too many open files，2026-10-26/27
        两次；11-02 运行 2.7 天已占 139 个）。所以开新连接时顺手关掉已结束线程留下的连接。
        check_same_thread=False 只是为了能从别的线程关掉它；用的时候仍然每个线程只用自己的。"""
        conn = getattr(self._local, "conn", None)
        if conn is None:
            conn = sqlite3.connect(self.path, timeout=30, check_same_thread=False)
            conn.row_factory = sqlite3.Row
            conn.execute(f"pragma journal_size_limit = {WAL_SIZE_LIMIT}")
            self._local.conn = conn
            with self._conns_lock:
                self._close_dead_threads()
                self._conns.append((threading.current_thread(), conn))
        return conn

    def _close_dead_threads(self) -> None:
        alive = []
        for thread, conn in self._conns:
            if thread.is_alive():
                alive.append((thread, conn))
            else:
                conn.close()
        self._conns = alive

    def close_thread(self) -> None:
        """当前线程用完了：马上关掉它的连接（不等下一个线程来清理）。"""
        conn = getattr(self._local, "conn", None)
        if conn is None:
            return
        self._local.conn = None
        with self._conns_lock:
            self._conns = [(t, c) for t, c in self._conns if c is not conn]
        conn.close()

    def close_all(self) -> None:
        """核心退出时主动关闭所有线程留下的数据库连接，及时释放 SQLite 句柄与未提交事务。"""
        with self._conns_lock:
            conns = list(self._conns)
            self._conns = []
        self._local.conn = None
        for _, conn in conns:
            try:
                conn.close()
            except sqlite3.Error:
                pass

    def _once(self, flag: str, migrate) -> None:
        """一次性迁移：cursors 里有标记就跳过，每次打开库都全表扫一遍太慢。"""
        if self.db.execute("select 1 from cursors where plugin=?", (flag,)).fetchone():
            return
        migrate()
        self.db.execute("insert or ignore into cursors values (?,?,?)", (flag, json.dumps(now()), now()))
        self.db.commit()

    def _migrate_utc(self) -> None:
        rows = self.db.execute("select rowid, ts, ts_end from events where ts not like '%+00:00' "
                               "or (ts_end is not null and ts_end not like '%+00:00')").fetchall()
        for r in rows:
            self.db.execute("update events set ts=?, ts_end=? where rowid=?",
                            (to_utc(r["ts"]), to_utc(r["ts_end"]), r["rowid"]))
        if rows:
            self.db.commit()

    def _migrate_columns(self) -> None:
        """统一白名单（2026-10-22）：事件记录所属采集单元；会话记录采集范围。"""
        cols = {r[1] for r in self.db.execute("pragma table_info(events)")}
        if "unit_id" not in cols:
            self.db.execute("alter table events add column unit_id text")
        self.db.execute("create index if not exists events_unit on events(source, unit_id)")
        cols = {r[1] for r in self.db.execute("pragma table_info(conversations)")}
        if "scope" not in cols:
            self.db.execute("alter table conversations add column scope text not null default 'all'")
        self.db.commit()

    def _migrate_unit_id(self) -> None:
        """老事件没有 unit_id：Jira 取项目前缀，agent session 取工作目录，其他源就是会话本身。"""
        rows = self.db.execute("select rowid, source, conv_id, extra from events where unit_id is null").fetchall()
        for r in rows:
            self.db.execute("update events set unit_id=? where rowid=?", (legacy_unit(r), r["rowid"]))
        if rows:
            self.db.commit()

    LLM_TABLES = ("summaries_fts", "summaries", "digests", "attributions", "topic_events", "topics")

    def _drop_llm_tables(self) -> None:
        """2026-12-10 去掉了云端大模型：机器总结、每小时归类（ticket / 话题归属）没有人再读，表和总结的向量一起删掉。"""
        found = {r[0] for r in self.db.execute("select name from sqlite_master where type='table'")}
        drop = [t for t in self.LLM_TABLES if t in found]
        if not drop:
            return
        for table in drop:
            self.db.execute(f"drop table {table}")
        self.db.execute("delete from embeddings where source='summary'")
        self.db.execute("delete from cursors where plugin='summarizer'")
        self.db.execute("delete from health where plugin='summarizer'")
        self.db.commit()

    # ---- events ----
    def _tombstoned(self, e: Event) -> bool:
        rows = self.db.execute("select conv_id, before from tombstones where source=?", (e.source,)).fetchall()
        return any((r["conv_id"] in (None, e.conversation["id"])) and (r["before"] is None or e.ts < r["before"])
                   for r in rows)

    def upsert(self, e: Event) -> str:
        text = redact(e.text)
        refs = extract_refs(text, e.conversation["name"])
        conv = {k: v for k, v in e.conversation.items() if k != "unit"}   # 单元不算内容，变了不算更新
        unit = (e.conversation.get("unit") or {}).get("id") or e.conversation["id"]
        digest = hashlib.sha256(json.dumps(
            [to_utc(e.ts), conv, e.actor, text, e.thread_id, e.attachments, e.extra],
            ensure_ascii=False, sort_keys=True
        ).encode()).hexdigest()
        with self.lock:
            if self._tombstoned(e):
                return "tombstoned"
            old = self.db.execute(
                "select content_hash, confidence, version, text from events where source=? and id=?",
                (e.source, e.id)).fetchone()
            if old and old["content_hash"] == digest:
                return "unchanged"
            if (old and e.capture == "ocr" and e.confidence < old["confidence"]
                    and text != old["text"]):
                # OCR 后一帧更差时保留更好的文字；文字没变时仍允许修正顺序 / 时间。
                return "unchanged"
            ts_now = now()
            values = dict(
                source=e.source, id=e.id, ts=to_utc(e.ts), ts_end=to_utc(e.ts_end),
                conv_id=e.conversation["id"], conv_name=e.conversation["name"], conv_kind=e.conversation["kind"],
                unit_id=unit,
                actor_id=e.actor.get("id"), actor_name=e.actor.get("name"), is_me=int(bool(e.actor.get("is_me"))),
                text=text, thread_id=e.thread_id, capture=e.capture, confidence=e.confidence,
                attachments=json.dumps(e.attachments, ensure_ascii=False), refs=json.dumps(refs),
                extra=json.dumps(e.extra, ensure_ascii=False), content_hash=digest, updated_at=ts_now,
            )
            from memlog.people import person_for_event     # 发送人对应到哪个人（跨来源）；新的 Slack / Jira 账号自动建人
            values["person_id"] = person_for_event(self.db, e.source, values["actor_id"], values["actor_name"])
            if old:
                values["version"] = old["version"] + 1
                sets = ", ".join(f"{k}=:{k}" for k in values if k not in ("source", "id"))
                self.db.execute(f"update events set {sets} where source=:source and id=:id", values)
                rowid = self.db.execute("select rowid from events where source=? and id=?",
                                        (e.source, e.id)).fetchone()[0]
                result = "updated"
            else:
                values.update(version=1, first_seen=ts_now)
                cols = ", ".join(values)
                rowid = self.db.execute(f"insert into events({cols}) values ({', '.join(':' + k for k in values)})",
                                        values).lastrowid
                result = "inserted"
            bigram_index_row(self.db, rowid, digest, text, values["conv_name"], values["actor_name"])
            self.db.commit()
            return result

    def set_text(self, source: str, id: str, text: str) -> bool:
        """只改一条事件的正文（回填用，比如 2026-11-11 给旧 Slack 消息补 [图片] 标记）。
        版本 +1、refs 和 bigram 索引一起更新；向量由触发器删掉、后台重算。content_hash 置空：
        插件下次再交出这条时一定按「更新」处理，不会被当成没变。"""
        with self.lock:
            row = self.db.execute("select rowid, conv_name, actor_name, text from events where source=? and id=?",
                                  (source, id)).fetchone()
            if not row or row["text"] == text:
                return False
            text = redact(text)
            self.db.execute("update events set text=?, refs=?, content_hash='', version=version+1, updated_at=? "
                            "where rowid=?", (text, json.dumps(extract_refs(text, row["conv_name"])), now(), row["rowid"]))
            bigram_index_row(self.db, row["rowid"], "", text, row["conv_name"], row["actor_name"])
            self.db.commit()
            return True

    def set_text_and_attachments(self, source: str, id: str, text: str, attachments: list[dict]) -> bool:
        """回填更新一条事件的正文与附件（如补采 Slack 历史图片 OCR 和 local_path）。
        版本 +1、refs 和 bigram 索引同步更新；content_hash 置空以便后续插件更新不被忽略。"""
        with self.lock:
            row = self.db.execute(
                "select rowid, conv_name, actor_name, text, attachments from events where source=? and id=?",
                (source, id)).fetchone()
            if not row:
                return False
            new_text = redact(text)
            new_atts = json.dumps(attachments, ensure_ascii=False)
            if row["text"] == new_text and row["attachments"] == new_atts:
                return False
            self.db.execute(
                "update events set text=?, attachments=?, refs=?, content_hash='', version=version+1, updated_at=? "
                "where rowid=?",
                (new_text, new_atts, json.dumps(extract_refs(new_text, row["conv_name"])), now(), row["rowid"]))
            bigram_index_row(self.db, row["rowid"], "", new_text, row["conv_name"], row["actor_name"])
            self.db.commit()
            return True

    def get(self, source: str, id: str):
        row = self.db.execute("select * from events where source=? and id=?", (source, id)).fetchone()
        return dict(row) if row else None

    def purge_unit(self, source: str, unit_id: str) -> int:
        """用户取消勾选并选择「同时删除历史」：删掉这个单元已采的事件和派生数据。

        不写 tombstone：之后重新勾选可以再从源头采。FTS 和向量由 events 上的触发器跟着删。
        """
        return self._delete_events(source, "unit_id=?", (unit_id,))

    def purge_before(self, source: str, before: str) -> int:
        """保留期清理：删 ts < before 的事件和派生数据。不写 tombstone（过期不代表用户不要）。"""
        return self._delete_events(source, "ts < ?", (to_utc(before),))

    def delete_events(self, source: str, ids: list[str]) -> int:
        """插件交上来的「删除」：只删这个来源自己的、按 id 指定的事件，连同派生数据；不写 tombstone
        （插件之后再交同一个 id 就是重新入库）。返回实际删掉几条。"""
        deleted = 0
        for i in range(0, len(ids), 500):                  # SQLite 变量数有上限
            chunk = ids[i:i + 500]
            deleted += self._delete_events(source, f"id in ({','.join('?' * len(chunk))})", tuple(chunk))
        return deleted

    DERIVED_TABLES = ("replies",)

    def _cleanup_slack_image_files(self, source: str, attachments_rows: list[str]) -> int:
        """安全删除待删 Slack 事件在 state/slack/images/ 下的本地图片文件，绝不碰目录外文件（如 QQ 原图），
        也不删仍被库内其他 Slack 事件引用的共享文件。"""
        if source != "slack" or not attachments_rows:
            return 0
        from pathlib import Path
        local_paths: list[str] = []
        for raw in attachments_rows:
            if not raw or raw == "[]":
                continue
            try:
                atts = json.loads(raw)
            except (TypeError, ValueError):
                continue
            if not isinstance(atts, list):
                continue
            for att in atts:
                if isinstance(att, dict) and isinstance(att.get("local_path"), str) and att["local_path"]:
                    local_paths.append(att["local_path"])
        if not local_paths:
            return 0
        # 若同一图片被多条事件（如转发 / 共享 file_id）引用，仍存在于库中的路径保留不删
        still_referenced: set[str] = set()
        with self.lock:
            rows = self.db.execute(
                "select attachments from events where source='slack' and attachments != '[]'"
            ).fetchall()
        for (raw,) in rows:
            try:
                atts = json.loads(raw)
            except (TypeError, ValueError):
                continue
            if not isinstance(atts, list):
                continue
            for att in atts:
                lp = att.get("local_path") if isinstance(att, dict) else None
                if isinstance(lp, str) and lp:
                    try:
                        still_referenced.add(str(Path(lp).resolve()))
                    except OSError:
                        still_referenced.add(lp)
        if still_referenced:
            filtered = []
            for lp in local_paths:
                try:
                    resolved = str(Path(lp).resolve())
                except OSError:
                    resolved = lp
                if resolved not in still_referenced:
                    filtered.append(lp)
            local_paths = filtered
        if not local_paths:
            return 0
        return _safe_unlink_slack_images(local_paths, paths.state_dir())

    def _delete_events(self, source: str, cond: str, args: tuple) -> int:
        """按条件删某来源的事件，连同引用它们的派生表；FTS 和向量由 events 上的触发器跟着删。"""
        with self.lock:
            rows = self.db.execute(
                f"select id, attachments from events where source=? and {cond}",
                (source, *args)).fetchall()
            if not rows:
                return 0
            ids = [r[0] for r in rows]
            att_rows = [r[1] for r in rows]
            for table in self.DERIVED_TABLES:
                if self.db.execute("select 1 from sqlite_master where name=?", (table,)).fetchone():
                    self.db.executemany(f"delete from {table} where source=? and id=?", [(source, i) for i in ids])
            self.db.execute(f"delete from events where source=? and {cond}", (source, *args))
            self.db.commit()
        self._cleanup_slack_image_files(source, att_rows)
        return len(ids)

    def forget(self, source: str, conv_id: str | None = None, before: str | None = None, dry_run=False) -> int:
        where, args = ["source=?"], [source]
        if conv_id:
            where.append("conv_id=?")
            args.append(conv_id)
        if before:
            where.append("ts<?")
            args.append(before)
        cond = " and ".join(where)
        att_rows: list[str] = []
        with self.lock:
            if dry_run:
                n = self.db.execute(f"select count(*) from events where {cond}", args).fetchone()[0]
            else:
                rows = self.db.execute(f"select attachments from events where {cond}", args).fetchall()
                n = len(rows)
                att_rows = [r[0] for r in rows]
                self.db.execute(f"delete from events where {cond}", args)
                self.db.execute("insert into tombstones values (?,?,?,?)", (source, conv_id, before, now()))
                self.db.commit()
        if not dry_run:
            self._cleanup_slack_image_files(source, att_rows)
        return n

    def count_since(self, source: str, since: str) -> int:
        return self.db.execute("select count(*) from events where source=? and first_seen>=?",
                               (source, since)).fetchone()[0]

    # ---- cursors ----
    def get_cursor(self, plugin: str):
        row = self.db.execute("select value from cursors where plugin=?", (plugin,)).fetchone()
        return json.loads(row["value"]) if row else None

    def set_cursor(self, plugin: str, value) -> None:
        with self.lock:
            self.db.execute("insert into cursors values (?,?,?) on conflict(plugin) do update set "
                            "value=excluded.value, updated_at=excluded.updated_at",
                            (plugin, json.dumps(value, ensure_ascii=False), now()))
            self.db.commit()

    # ---- conversations ----
    def touch_conversation(self, source: str, conv: dict, default_status: str) -> str:
        ts_now = now()
        with self.lock:
            row = self.db.execute("select status from conversations where source=? and conv_id=?",
                                  (source, conv["id"])).fetchone()
            if row:
                self.db.execute("update conversations set name=?, kind=?, last_seen=? where source=? and conv_id=?",
                                (conv["name"], conv["kind"], ts_now, source, conv["id"]))
                status = row["status"]
            else:
                self.db.execute("insert into conversations(source, conv_id, name, kind, status, listed, "
                                "first_seen, last_seen) values (?,?,?,?,?,0,?,?)",
                                (source, conv["id"], conv["name"], conv["kind"], default_status, ts_now, ts_now))
                status = default_status
            self.db.commit()
            return status

    def conversations(self, source: str | None = None) -> list[dict]:
        q, args = "select * from conversations", ()
        if source:
            q, args = q + " where source=?", (source,)
        return [dict(r) for r in self.db.execute(q + " order by source, last_seen desc", args)]

    def set_conversation(self, source: str, conv_id: str, status: str | None = None, listed: int | None = None,
                         scope: str | None = None):
        with self.lock:
            if scope is not None:
                self.db.execute("update conversations set scope=? where source=? and conv_id=?",
                                (scope, source, conv_id))
            if status is not None:
                self.db.execute("update conversations set status=? where source=? and conv_id=?",
                                (status, source, conv_id))
            if listed is not None:
                self.db.execute("update conversations set listed=? where source=? and conv_id=?",
                                (listed, source, conv_id))
            self.db.commit()

    # ---- health ----
    # ---- identities ----
    def upsert_identity(self, source: str, actor_id: str, name: str, email: str) -> None:
        email_hash = hashlib.sha256(email.strip().lower().encode()).hexdigest()
        with self.lock:
            self.db.execute("insert into identities values (?,?,?,?,?) on conflict(source, actor_id) do update set "
                            "name=excluded.name, email_hash=excluded.email_hash, updated_at=excluded.updated_at",
                            (source, actor_id, name, email_hash, now()))
            self.db.commit()
            from memlog.people import on_identity       # 邮箱相同的账号合成同一个人
            on_identity(self.db, source, actor_id, name)

    def health_update(self, plugin: str, **fields) -> None:
        unknown = set(fields) - HEALTH_FIELDS
        if unknown:
            raise ValueError(f"unknown health fields: {unknown}")
        with self.lock:
            self.db.execute("insert into health(plugin) values (?) on conflict(plugin) do nothing", (plugin,))
            for k, v in fields.items():
                self.db.execute(f"update health set {k}=? where plugin=?", (v, plugin))
            self.db.commit()

    def health(self) -> list[dict]:
        return [dict(r) for r in self.db.execute("select * from health order by plugin")]
