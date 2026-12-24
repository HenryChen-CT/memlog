import sys
import pytest

pytestmark = pytest.mark.skipif(sys.platform != "darwin", reason="macOS-only plugin")

import importlib.util
import json
import sqlite3
import subprocess
import sys
from pathlib import Path

HERE = Path(__file__).parent
spec = importlib.util.spec_from_file_location("murmur_plugin", HERE / "plugin.py")
plugin = importlib.util.module_from_spec(spec)
spec.loader.exec_module(plugin)

# 和 murmur/pipeline/murmur/store.py 的 SCHEMA 逐字一致（Murmur 仓库有测试保证 App 和 pipeline 一致；这里是第三份拷贝，
# 改表结构时三处一起改）。
SCHEMA = """
create table if not exists recordings (
  id text primary key, started_at text not null, ended_at text, duration real,
  audio_path text not null, title text,
  status text not null,
  progress text, error text, pipeline_version integer, updated_at text not null);
create table if not exists speakers (
  recording_id text not null, label text not null, seconds real not null, segments integer not null,
  vector text, name text, scores text,
  primary key (recording_id, label));
create table if not exists utterances (
  id text primary key,
  recording_id text not null, start real not null, "end" real not null, at text not null,
  speaker_label text not null, name text, text text not null, updated_at text not null);
create index if not exists utterances_by_rec on utterances(recording_id, start);
create index if not exists utterances_by_update on utterances(updated_at);
create table if not exists people (name text primary key, is_me integer not null default 0);
create table if not exists voice_examples (
  id integer primary key, person text not null references people(name) on delete cascade,
  vector text not null, recording_id text, label text, added_at text not null);
create table if not exists meta (key text primary key, value text);
"""

REC = "rec-20261030-100000"
T0 = "2026-10-30T02:00:00.000000+00:00"


def make_db(home, rec_title=None, status="done"):
    db = sqlite3.connect(home / "murmur.sqlite")
    db.executescript(SCHEMA)
    db.execute("insert into recordings values (?,?,?,?,?,?,?,?,?,?,?)",
               (REC, "2026-10-30T10:00:00+08:00", None, 900.0, "/a/b.m4a", rec_title, status, None, None, 1, T0))
    db.execute("insert into people values ('Avery', 1), ('Blair', 0)")
    db.execute("insert into speakers values (?,?,?,?,?,?,?)",
               (REC, "S1", 100.0, 5, None, "Avery", json.dumps({"Avery": 0.84, "Blair": 0.4})))
    db.execute("insert into speakers values (?,?,?,?,?,?,?)",
               (REC, "S2", 20.0, 2, None, None, json.dumps({"Avery": 0.47, "Blair": 0.45})))
    db.commit()
    return db


def utt(db, start, text, label="S1", name="Avery", at=None, end=None, updated="2026-10-30T02:01:00.000001+00:00"):
    at = at or f"2026-10-30T10:00:{int(start):02d}+08:00"
    db.execute("insert into utterances values (?,?,?,?,?,?,?,?,?)",
               (f"{REC}:{round(start * 1000)}", REC, start, end if end is not None else start + 2.0, at, label, name,
                text, updated))
    db.commit()


def run(home, cursor=None, batch=None, allow=None):
    """allow=None：模拟明确授权；否则是允许文件的内容（已勾选的单元 id 列表）。"""
    env = {"MEMLOG_CURSOR": json.dumps(cursor), "MURMUR_HOME": str(home)}
    if batch:
        env["MEMLOG_MURMUR_BATCH"] = str(batch)
    if allow is None:
        allow = ["murmur:recordings"]
    if Path(home).is_dir():
        f = Path(home) / "allow.json"
        f.write_text(json.dumps(allow), encoding="utf-8")
        env["MEMLOG_ALLOW_FILE"] = str(f)
    out = subprocess.run([sys.executable, "-I", "plugin.py"], cwd=HERE, env=env, capture_output=True, text=True,
                         check=True).stdout
    return [json.loads(x) for x in out.splitlines()]


def events(msgs):
    return [m["event"] for m in msgs if m["type"] == "event"]


def cursor_of(msgs):
    return next(m["value"] for m in msgs if m["type"] == "cursor")


# ---- D1：事件映射 ----

def rows(home):
    db = sqlite3.connect(home / "murmur.sqlite")
    db.row_factory = sqlite3.Row
    return db


def test_named_utterance_maps_to_an_event(tmp_path):
    db = make_db(tmp_path)
    utt(db, 3, "好的。")
    e = events(run(tmp_path))[0]
    assert e["id"] == f"{REC}:3000"
    assert e["conversation"] == {"id": REC, "name": "录音 · 10-30 10:00", "kind": "audio",
                                 "unit": {"id": "murmur:recordings", "name": "Murmur 录音", "kind": "audio"}}
    assert e["thread_id"] == REC
    assert e["ts"] == "2026-10-30T10:00:03+08:00" and e["ts_end"] == "2026-10-30T10:00:05+08:00"
    assert e["actor"] == {"id": "voice:Avery", "name": "Avery", "is_me": True}
    assert e["capture"] == "asr" and e["confidence"] == 0.84 and e["text"] == "好的。"
    assert e["attachments"] == [{"type": "audio", "path": "/a/b.m4a", "start": 3.0, "end": 5.0}]
    assert e["extra"] == {"speaker_label": "S1", "recording_id": REC, "pipeline_version": 1, "engine": "local"}


def test_title_is_used_as_the_conversation_name(tmp_path):
    db = make_db(tmp_path, rec_title="周会")
    utt(db, 3, "好的。")
    assert events(run(tmp_path))[0]["conversation"]["name"] == "周会"


def test_topic_names_an_untitled_recording_and_the_title_still_wins(tmp_path):
    db = make_db(tmp_path)
    utt(db, 3, "好的。")
    db.execute("insert into meta values (?, ?)", (f"topic:{REC}", "上线计划"))
    db.commit()
    assert events(run(tmp_path))[0]["conversation"]["name"] == "上线计划"
    db.execute("update recordings set title='周会'")
    db.commit()
    assert events(run(tmp_path))[0]["conversation"]["name"] == "周会"


def test_conversation_name_and_extra_carry_the_recording_number(tmp_path):
    db = make_db(tmp_path, rec_title="周会")
    utt(db, 3, "好的。")
    db.execute("insert into meta values (?, ?)", (f"seq:{REC}", "12"))
    db.commit()
    e = events(run(tmp_path))[0]
    assert e["conversation"]["name"] == "#12 周会"                    # 在 memlog 里用「#12」锁定这条录音
    assert e["extra"]["seq"] == 12
    db.execute("update recordings set title=null")
    db.execute("insert into meta values (?, ?)", (f"topic:{REC}", "上线计划"))
    db.commit()
    assert events(run(tmp_path))[0]["conversation"]["name"] == "#12 上线计划"
    db.execute("delete from meta where key like 'topic:%'")
    db.commit()
    assert events(run(tmp_path))[0]["conversation"]["name"].startswith("#12 录音 · ")


def test_events_say_which_engine_recognised_them(tmp_path):
    db = make_db(tmp_path)
    utt(db, 3, "好的。")
    assert events(run(tmp_path))[0]["extra"]["engine"] == "local"                  # 没记的（早于云端识别功能）都是本地
    db.execute("insert into meta values (?, ?)", (f"engine:{REC}", "assemblyai"))
    db.commit()
    assert events(run(tmp_path))[0]["extra"]["engine"] == "assemblyai"


def test_no_number_keeps_the_old_name(tmp_path):
    db = make_db(tmp_path, rec_title="周会")
    utt(db, 3, "好的。")
    e = events(run(tmp_path))[0]
    assert e["conversation"]["name"] == "周会" and "seq" not in e["extra"]


def test_unnamed_and_unknown_speakers(tmp_path):
    db = make_db(tmp_path)
    utt(db, 3, "是谁？", label="S2", name=None)
    utt(db, 8, "嗯。", label="?", name=None)
    a, b = events(run(tmp_path))
    assert a["actor"] == {"id": f"voice:anon:{REC}:S2", "name": "未识别说话人", "is_me": False}
    assert a["confidence"] == 0.5
    assert b["actor"] == {"id": f"voice:anon:{REC}:?", "name": "未知", "is_me": False} and b["confidence"] == 0.5


def test_a_speaker_the_user_named_is_fully_trusted(tmp_path):
    db = make_db(tmp_path)
    db.execute("update speakers set name='Blair', scores=? where label='S2'", (json.dumps({"Avery": 0.47}),))
    db.execute("insert into meta values (?, ?)", (f"confirmed:{REC}:S2", "Blair"))
    db.commit()
    utt(db, 3, "是我。", label="S2", name="Blair")
    e = events(run(tmp_path))[0]
    assert e["actor"] == {"id": "voice:Blair", "name": "Blair", "is_me": False} and e["confidence"] == 1.0


def test_ts_end_crosses_a_minute_boundary(tmp_path):
    db = make_db(tmp_path)
    utt(db, 58, "跨分钟。", at="2026-10-30T10:00:58+08:00", end=63.0)
    assert events(run(tmp_path))[0]["ts_end"] == "2026-10-30T10:01:03+08:00"


# ---- D2：读 Murmur 的库，带游标 ----

def test_missing_database_only_sends_a_heartbeat(tmp_path):
    msgs = run(tmp_path / "nope")
    assert [m["type"] for m in msgs] == ["heartbeat"]


def test_first_run_emits_everything_then_nothing(tmp_path):
    db = make_db(tmp_path)
    utt(db, 3, "一。")
    utt(db, 9, "二。", updated="2026-10-30T02:01:00.000002+00:00")
    first = run(tmp_path)
    assert [e["id"] for e in events(first)] == [f"{REC}:3000", f"{REC}:9000"]
    assert [m["type"] for m in first][-2:] == ["cursor", "heartbeat"]
    assert any(m["type"] == "conversation" and m["conversation"]["id"] == "murmur:recordings" for m in first)
    assert events(run(tmp_path, cursor_of(first))) == []


def test_renaming_a_speaker_re_emits_only_those_rows(tmp_path):
    db = make_db(tmp_path)
    utt(db, 3, "一。", label="S2", name=None)
    utt(db, 9, "二。", updated="2026-10-30T02:01:00.000002+00:00")
    cur = cursor_of(run(tmp_path))
    db.execute("update utterances set name='Blair', updated_at='2026-10-30T02:05:00.000000+00:00' where start=3")
    db.commit()
    again = events(run(tmp_path, cur))
    assert [e["id"] for e in again] == [f"{REC}:3000"] and again[0]["actor"]["name"] == "Blair"


def test_changing_the_title_re_emits_the_whole_recording(tmp_path):
    db = make_db(tmp_path)
    utt(db, 3, "一。")
    utt(db, 9, "二。", updated="2026-10-30T02:01:00.000002+00:00")
    cur = cursor_of(run(tmp_path))
    db.execute("update recordings set title='周会', updated_at='2026-10-30T02:09:00.000000+00:00'")
    db.commit()
    again = events(run(tmp_path, cur))
    assert [e["conversation"]["name"] for e in again] == ["周会", "周会"]


def test_only_finished_recordings_are_read(tmp_path):
    db = make_db(tmp_path, status="processing")
    utt(db, 3, "一。")
    assert events(run(tmp_path)) == []
    db.execute("update recordings set status='done', updated_at='2026-10-30T02:09:00.000000+00:00'")
    db.commit()
    assert len(events(run(tmp_path))) == 1


def test_batches_continue_from_the_cursor_even_inside_rows_with_the_same_version(tmp_path):
    db = make_db(tmp_path)
    for i in range(5):
        utt(db, 3 + i * 5, f"第{i}句。", updated="2026-10-30T02:01:00.000001+00:00")      # 五行同一个 updated_at
    seen, cur = [], None
    for _ in range(5):
        msgs = run(tmp_path, cur, batch=2)
        got = events(msgs)
        if not got:
            break
        seen += [e["text"] for e in got]
        cur = cursor_of(msgs)
    assert len(seen) == 5 and sorted(seen) == [f"第{i}句。" for i in range(5)]      # 不漏不重（同版本的行按 id 字符串顺序，顺序无所谓）


# ---- 白名单：没勾选的单元只让它出现在列表里，不读库、游标不动（勾选之后才能把历史补进来） ----

def test_a_unit_that_is_not_allowed_is_listed_but_not_read_and_the_cursor_stays(tmp_path):
    db = make_db(tmp_path)
    utt(db, 3, "一。")
    for allow in ([], ["别的单元"]):
        msgs = run(tmp_path, allow=allow)
        assert events(msgs) == []
        assert any(m["type"] == "conversation" and m["conversation"]["id"] == "murmur:recordings" for m in msgs)
        assert cursor_of(msgs) == {}                                 # 游标没动
    msgs = run(tmp_path, allow=["murmur:recordings"])               # 勾选之后：以前的录音也补进来
    assert [e["text"] for e in events(msgs)] == ["一。"]


def test_a_missing_allow_file_means_nothing_is_allowed(tmp_path):
    db = make_db(tmp_path)
    utt(db, 3, "一。")
    env = {"MEMLOG_CURSOR": "null", "MURMUR_HOME": str(tmp_path), "MEMLOG_ALLOW_FILE": str(tmp_path / "nope.json")}
    out = subprocess.run([sys.executable, "-I", "plugin.py"], cwd=HERE, env=env, capture_output=True, text=True,
                         check=True).stdout
    assert [m for m in map(json.loads, out.splitlines()) if m["type"] == "event"] == []


# ---- 重新转写后消失的句子：交给核心删掉（Murmur 在 meta 里记 deleted:<id> = 时间） ----

def deleted(msgs):
    return [i for m in msgs if m["type"] == "delete" for i in m["ids"]]


def mark_deleted(db, uid, at):
    db.execute("insert or replace into meta values (?, ?)", (f"deleted:{uid}", at))
    db.commit()


def test_vanished_utterances_are_sent_as_deletes_before_the_new_events(tmp_path):
    db = make_db(tmp_path)
    utt(db, 3, "新的一句。")
    mark_deleted(db, f"{REC}:2500", "2026-10-30T02:02:00.000001+00:00")
    mark_deleted(db, f"{REC}:7000", "2026-10-30T02:02:00.000002+00:00")
    msgs = run(tmp_path)
    assert deleted(msgs) == [f"{REC}:2500", f"{REC}:7000"]
    kinds = [m["type"] for m in msgs]
    assert kinds.index("delete") < kinds.index("event")              # 先删旧的，再交新的
    assert cursor_of(msgs)["deleted_at"] == "2026-10-30T02:02:00.000002+00:00"


def test_deletes_are_sent_once_and_new_ones_after_the_cursor(tmp_path):
    db = make_db(tmp_path)
    mark_deleted(db, f"{REC}:2500", "2026-10-30T02:02:00.000001+00:00")
    first = run(tmp_path)
    assert deleted(first) == [f"{REC}:2500"]
    assert deleted(run(tmp_path, cursor_of(first))) == []
    mark_deleted(db, f"{REC}:9000", "2026-10-30T02:09:00.000000+00:00")
    again = run(tmp_path, cursor_of(first))
    assert deleted(again) == [f"{REC}:9000"]


def test_deletes_keep_the_event_cursor(tmp_path):
    db = make_db(tmp_path)
    utt(db, 3, "一。")
    cur = cursor_of(run(tmp_path))
    mark_deleted(db, f"{REC}:2500", "2026-10-30T02:09:00.000000+00:00")
    msgs = run(tmp_path, cur)
    assert events(msgs) == [] and deleted(msgs) == [f"{REC}:2500"]
    assert cursor_of(msgs)["updated_at"] == cur["updated_at"] and cursor_of(msgs)["id"] == cur["id"]


def test_deletes_wait_while_the_unit_is_not_allowed(tmp_path):
    db = make_db(tmp_path)
    mark_deleted(db, f"{REC}:2500", "2026-10-30T02:02:00.000001+00:00")
    msgs = run(tmp_path, allow=[])
    assert deleted(msgs) == [] and cursor_of(msgs) == {}


def test_delete_batches_resume_from_the_cursor(tmp_path):
    db = make_db(tmp_path)
    for i in range(5):
        mark_deleted(db, f"{REC}:{1000 + i}", f"2026-10-30T02:02:00.00000{i}+00:00")
    seen, cur = [], None
    for _ in range(5):
        msgs = run(tmp_path, cur, batch=2)
        got = deleted(msgs)
        if not got:
            break
        seen += got
        cur = cursor_of(msgs)
    assert seen == [f"{REC}:{1000 + i}" for i in range(5)]


# 整理稿：独立事件，同一录音固定 id；内容或标题变了覆盖，过期 / 删除时撤回。
def tidy_file(home, text="## 要点\n\n- 确认上线\n\n## 全文\n\n整理过的话"):
    folder = home / "transcripts"
    folder.mkdir(exist_ok=True)
    path = folder / "2026-10-30 10.00.00.整理.md"
    path.write_text(text, encoding="utf-8")
    return path


def tidy_events(msgs):
    return [e for e in events(msgs) if e.get("extra", {}).get("content_kind") == "cleanup"]


def test_cleanup_is_a_labeled_event_alongside_original(tmp_path):
    from memlog.events import parse_event
    db = make_db(tmp_path, rec_title="周会")
    utt(db, 3, "原话")
    db.execute("insert into meta values (?, ?)", (f"seq:{REC}", "12"))
    db.commit()
    tidy_file(tmp_path)
    msgs = run(tmp_path)
    assert len(events(msgs)) == 2
    e = tidy_events(msgs)[0]
    assert e["id"] == f"{REC}:cleanup"
    assert e["conversation"]["id"] == REC and e["conversation"]["name"] == "#12 周会"
    assert e["actor"]["name"] == "AI 整理" and not e["actor"]["is_me"]
    assert "AI 整理" in e["text"] and "确认上线" in e["text"] and "整理过的话" in e["text"]
    assert e["extra"]["seq"] == 12 and e["capture"] == "file"
    parse_event(e, "murmur")


def test_cleanup_updates_without_database_timestamp_change(tmp_path):
    db = make_db(tmp_path)
    f = tidy_file(tmp_path)
    first = run(tmp_path)
    cur = cursor_of(first)
    assert tidy_events(run(tmp_path, cur)) == []
    f.write_text("重新整理的结论", encoding="utf-8")
    again = run(tmp_path, cur)
    assert tidy_events(again)[0]["id"] == tidy_events(first)[0]["id"]
    assert "重新整理的结论" in tidy_events(again)[0]["text"]
    assert tidy_events(run(tmp_path, cursor_of(again))) == []
    db.execute("update recordings set title='新标题'")
    db.commit()
    assert tidy_events(run(tmp_path, cursor_of(again)))[0]["conversation"]["name"] == "新标题"


def test_cleanup_stale_then_regenerated(tmp_path):
    db = make_db(tmp_path)
    tidy_file(tmp_path)
    cur = cursor_of(run(tmp_path))
    db.execute("insert into meta values (?, ?)", (f"trev:{REC}", "1"))
    db.commit()
    stale = run(tmp_path, cur)
    assert tidy_events(stale) == [] and f"{REC}:cleanup" in deleted(stale)
    assert deleted(run(tmp_path, cursor_of(stale))) == []
    db.execute("insert into meta values (?, ?)", (f"crev:{REC}", "1"))
    db.commit()
    assert len(tidy_events(run(tmp_path, cursor_of(stale)))) == 1


def test_removed_cleanup_or_recording_retracts_only_cleanup(tmp_path):
    db = make_db(tmp_path)
    f = tidy_file(tmp_path)
    cur = cursor_of(run(tmp_path))
    f.unlink()
    assert deleted(run(tmp_path, cur)) == [f"{REC}:cleanup"]
    tidy_file(tmp_path)
    db.execute("delete from recordings")
    db.commit()
    assert deleted(run(tmp_path, cur)) == [f"{REC}:cleanup"]


def test_cleanup_obeys_whitelist_and_does_not_depend_on_utterance_batch(tmp_path):
    db = make_db(tmp_path)
    for i in range(3):
        utt(db, i + 1, "原话")
    tidy_file(tmp_path)
    assert tidy_events(run(tmp_path, allow=[])) == []
    msgs = run(tmp_path, batch=1)
    assert len(tidy_events(msgs)) == 1
    assert tidy_events(run(tmp_path, cursor_of(msgs), batch=1)) == []


def test_each_recording_is_registered_even_when_no_event_changed(tmp_path):
    db = make_db(tmp_path, rec_title="周会")
    utt(db, 3, "原话")
    cur = cursor_of(run(tmp_path))
    again = run(tmp_path, cur)
    children = [m["conversation"] for m in again if m["type"] == "conversation" and m["conversation"]["id"] == REC]
    assert len(children) == 1 and children[0]["name"] == "周会" and children[0]["unit"] == {"id": "murmur:recordings", "name": "Murmur 录音", "kind": "audio"}
    assert events(again) == []
    assert all(m["conversation"]["id"] != REC for m in run(tmp_path, allow=[]) if m["type"] == "conversation")


def test_no_allow_environment_cannot_read(tmp_path):
    utt(make_db(tmp_path), 3, "不可见")
    out = subprocess.check_output([sys.executable, "-I", "plugin.py"], cwd=HERE,
                                  env={"MURMUR_HOME": str(tmp_path)}, text=True)
    assert not events([json.loads(x) for x in out.splitlines()])
