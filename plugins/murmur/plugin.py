"""Murmur 录音插件（poll）：只读 Murmur（独立的录音 + 本地转写 App）的 SQLite，把转写好的句子交给 memlog。

数据在 <MURMUR_HOME>/murmur.sqlite（默认 ~/Library/Application Support/Murmur），表结构见 Murmur 仓库
pipeline/murmur/store.py。和 qqdb 一样只读、增量：游标是 (updated_at, id)。

- 一行的「版本」= max(句子的 updated_at, 所属录音的 updated_at)：改说话人名字只动那几句，改录音标题会让整条录音
  的句子都重新交一遍（核心按 id 覆盖，会话名随之更新）；两者都没变就什么都不交。
- 只读状态是 done 的录音：转写中的不交，免得交出半截的东西。
- 同一版本的行可能很多（改标题时整条录音共用一个 updated_at），所以游标带上 id，一批没交完下一轮从中间接着交。
- 会话名：「#序号 」（Murmur 给每条录音的简短序号，meta seq:<录音>）+ 用户起的标题 > Claude 整理时写的主题（meta topic:<录音>，写入时 Murmur 会更新录音的 updated_at，所以会重新交一遍）> 「录音 · MM-DD HH:mm」。
- 整理稿：读取 transcripts/YYYY-MM-DD HH.MM.SS.整理.md，作为同一录音里的独立 AI 整理事件（id = <录音>:cleanup）。
  包括要点、结论、待办和通顺全文，不替换逐句原文。游标 cleanups 保存内容指纹；重写文件或改会话名时覆盖，
  trev/crev 不一致、文件消失、录音删除时撤回。处理中暂留旧事件，读文件出错则报错而不误删。
- 隐私：音频本身不进事件，只放本地路径。
- 重新转写会让句子 id 变化：Murmur 把消失的 id 记在 meta（deleted:<id> = 时间），插件用 `delete` 消息交给核心删掉
  （核心只允许插件删自己来源的事件）。游标里的 deleted_at 是已交过的最后一个删除时间。
"""
import hashlib
import json
import os
import sqlite3
from datetime import datetime, timedelta
from pathlib import Path

UNIT = {"id": "murmur:recordings", "name": "Murmur 录音", "kind": "audio"}
BATCH = int(os.environ.get("MEMLOG_MURMUR_BATCH") or 2000)
UNNAMED, UNKNOWN = "未识别说话人", "未知"

SELECT = """
select u.id, u.recording_id, u.start, u."end", u.at, u.speaker_label, u.name, u.text,
       r.title, (select value from meta where key = 'topic:' || r.id) as topic,
       (select value from meta where key = 'seq:' || r.id) as seq,
       (select value from meta where key = 'engine:' || r.id) as engine, r.started_at, r.audio_path, r.pipeline_version,
       max(u.updated_at, r.updated_at) as version
from utterances u join recordings r on r.id = u.recording_id
where r.status = 'done'
  and (max(u.updated_at, r.updated_at) > :t or (max(u.updated_at, r.updated_at) = :t and u.id > :i))
order by version, u.id
limit :n
"""


def emit(obj) -> None:
    print(json.dumps(obj, ensure_ascii=False), flush=True)


def home() -> Path:
    return Path(os.environ.get("MURMUR_HOME") or Path.home() / "Library/Application Support/Murmur")


def unit_allowed() -> bool:
    """MEMLOG_ALLOW_FILE（核心给的）里有这个单元才读库。没勾选时不能让游标往前走，否则勾选之后读不到以前的录音。
    没设这个环境变量 = 默认不采集。"""
    f = os.environ.get("MEMLOG_ALLOW_FILE")
    if not f:
        return False
    try:
        with open(f, encoding="utf-8") as fh:
            return UNIT["id"] in {str(x) for x in json.load(fh)}
    except (OSError, ValueError):
        return False


def conversation_name(title, started_at: str, seq=None) -> str:
    """没起标题的录音叫「录音 · MM-DD HH:mm」（开始时的本地钟点，不换算时区）；有序号的前面加「#12 」，
    在 memlog 里用序号就能锁定这条录音。"""
    name = title or f"录音 · {started_at[5:10]} {started_at[11:16]}"
    return f"#{seq} {name}" if seq else name


def actor_of(row, people: dict) -> dict:
    name, label, rec = row["name"], row["speaker_label"], row["recording_id"]
    if name:
        return {"id": f"voice:{name}", "name": name, "is_me": bool(people.get(name))}
    return {"id": f"voice:anon:{rec}:{label}", "name": UNKNOWN if label == "?" else UNNAMED, "is_me": False}


def confidence_of(row, scores: dict, confirmed: dict) -> float:
    """用户亲口指认过的说话人 = 1；声纹命名的取它和这个人的相似度；没名字 = 0.5。"""
    name = row["name"]
    if not name:
        return 0.5
    if confirmed.get((row["recording_id"], row["speaker_label"])) == name:
        return 1.0
    mine = scores.get((row["recording_id"], row["speaker_label"])) or {}
    value = mine.get(name, max(mine.values()) if mine else 0.5)
    return round(min(1.0, max(0.0, float(value))), 2)


def to_event(row, people: dict, scores: dict, confirmed: dict) -> dict:
    seconds = round(row["end"] - row["start"])
    ts_end = (datetime.fromisoformat(row["at"]) + timedelta(seconds=seconds)).isoformat(timespec="seconds")
    return {
        "id": row["id"],
        "conversation": {"id": row["recording_id"], "name": conversation_name(row["title"] or row["topic"], row["started_at"], row["seq"]),
                         "kind": "audio", "unit": UNIT},
        "thread_id": row["recording_id"],
        "ts": row["at"], "ts_end": ts_end,
        "actor": actor_of(row, people),
        "text": row["text"],
        "capture": "asr",
        "confidence": confidence_of(row, scores, confirmed),
        "attachments": [{"type": "audio", "path": row["audio_path"], "start": row["start"], "end": row["end"]}],
        "extra": {"speaker_label": row["speaker_label"], "recording_id": row["recording_id"],
                  "pipeline_version": row["pipeline_version"], "engine": row["engine"] or "local", **({"seq": int(row["seq"])} if row["seq"] else {})},
    }


def lookups(db, recordings: set) -> tuple[dict, dict, dict]:
    people = {r["name"]: r["is_me"] for r in db.execute("select name, is_me from people")}
    scores = {}
    if recordings:
        marks = ",".join("?" * len(recordings))
        for r in db.execute(f"select recording_id, label, scores from speakers where recording_id in ({marks})",
                            tuple(recordings)):
            try:
                scores[(r["recording_id"], r["label"])] = json.loads(r["scores"] or "{}")
            except json.JSONDecodeError:
                pass
    confirmed = {}
    for r in db.execute("select key, value from meta where key like 'confirmed:%'"):
        rec, _, label = r["key"][len("confirmed:"):].rpartition(":")
        confirmed[(rec, label)] = r["value"]
    return people, scores, confirmed


def cleanup_changes(db, previous):
    """独立于逐句游标扫描整理稿；固定 id 覆盖，文件消失 / 录音删除 / 版本过期时撤回。
    指纹包含内容和会话名，不能只看录音 updated_at（重新整理不一定改它）。"""
    current, changed = {}, []
    metadata = dict(db.execute("select key, value from meta"))
    for row in db.execute("select * from recordings"):
        rec = row["id"]
        if row["status"] != "done":
            if rec in previous:
                current[rec] = previous[rec]       # 处理中先保留，成功后再核对版本
            continue
        trev = int(metadata.get(f"trev:{rec}") or 0)
        crev = int(metadata.get(f"crev:{rec}") or 0)
        if trev > 0 and trev != crev:
            continue
        start = datetime.fromisoformat(row["started_at"])
        path = home() / "transcripts" / (start.strftime("%Y-%m-%d %H.%M.%S") + ".整理.md")
        try:
            text = path.read_text(encoding="utf-8")
        except FileNotFoundError:
            continue
        except (OSError, UnicodeError) as e:
            emit({"type": "error", "message": f"读不了整理稿 {rec}：{e}"})
            if rec in previous:
                current[rec] = previous[rec]       # 暂时读不了不当成删除
            continue
        if not text.strip():
            continue
        seq = metadata.get(f"seq:{rec}")
        name = conversation_name(row["title"] or metadata.get(f"topic:{rec}"), row["started_at"], seq)
        event = {
            "id": f"{rec}:cleanup",
            "conversation": {"id": rec, "name": name, "kind": "audio", "unit": UNIT},
            "thread_id": rec, "ts": row["started_at"],
            "actor": {"id": "murmur:ai-cleanup", "name": "AI 整理", "is_me": False},
            "text": "【AI 整理稿：可能有误，核实请对照同一录音的逐句原文】\n\n" + text,
            "capture": "file", "confidence": 0.5,
            "attachments": [{"type": "file", "path": str(path)}],
            "extra": {"recording_id": rec, "content_kind": "cleanup", "ai_generated": True,
                      "engine": metadata.get(f"engine:{rec}") or "local",
                      **({"seq": int(seq)} if seq else {})},
        }
        fingerprint = hashlib.sha256(json.dumps(event, ensure_ascii=False, sort_keys=True).encode()).hexdigest()
        current[rec] = fingerprint
        if previous.get(rec) != fingerprint:
            changed.append(event)
    removed = [f"{rec}:cleanup" for rec in previous if rec not in current]
    return current, changed, removed


def main() -> None:
    cursor = json.loads(os.environ.get("MEMLOG_CURSOR") or "null") or {}
    path = home() / "murmur.sqlite"
    if not path.exists():                       # 还没装 / 还没录过：只报个心跳
        emit({"type": "heartbeat"})
        return
    if not unit_allowed():                      # 让白名单列表里出现「Murmur 录音」，但不读、游标不动
        emit({"type": "conversation", "conversation": UNIT})
        emit({"type": "cursor", "value": cursor})
        emit({"type": "heartbeat"})
        return
    try:
        db = sqlite3.connect(f"file:{path}?mode=ro", uri=True, timeout=5)
        db.row_factory = sqlite3.Row
        registrations = db.execute("select r.id, r.title, r.started_at, "
                                   "(select value from meta where key='topic:' || r.id) topic, "
                                   "(select value from meta where key='seq:' || r.id) seq "
                                   "from recordings r where r.status='done'").fetchall()
        rows = db.execute(SELECT, {"t": cursor.get("updated_at") or "", "i": cursor.get("id") or "",
                                   "n": BATCH}).fetchall()
        gone = db.execute("select key, value from meta where key like 'deleted:%' and value > ? "
                          "order by value limit ?", (cursor.get("deleted_at") or "", BATCH)).fetchall()
        people, scores, confirmed = lookups(db, {r["recording_id"] for r in rows})
        cleanup_state, cleanups, cleanup_removed = cleanup_changes(db, cursor.get("cleanups") or {})
    except sqlite3.Error as e:                  # 库正被写入 / 表还没建：这一轮跳过，游标不动，下一轮再来
        emit({"type": "error", "message": f"读不了 Murmur 的库：{e}"})
        emit({"type": "cursor", "value": cursor})
        return
    emit({"type": "conversation", "conversation": UNIT})     # 让白名单列表里先出现「Murmur 录音」
    for r in registrations:
        emit({"type": "conversation", "conversation": {
            "id": r["id"], "name": conversation_name(r["title"] or r["topic"], r["started_at"], r["seq"]),
            "kind": "audio", "unit": UNIT}})
    if gone:                                                 # 先删旧的，再交新的
        emit({"type": "delete", "ids": [r["key"][len("deleted:"):] for r in gone]})
        cursor = {**cursor, "deleted_at": gone[-1]["value"]}
    if cleanup_removed:
        emit({"type": "delete", "ids": cleanup_removed})
    for row in rows:
        emit({"type": "event", "event": to_event(row, people, scores, confirmed)})
    for event in cleanups:
        emit({"type": "event", "event": event})
    if cleanup_state or "cleanups" in cursor:
        cursor = {**cursor, "cleanups": cleanup_state}
    if rows:
        cursor = {**cursor, "updated_at": rows[-1]["version"], "id": rows[-1]["id"]}
    emit({"type": "cursor", "value": cursor})
    emit({"type": "heartbeat"})


if __name__ == "__main__":
    main()
