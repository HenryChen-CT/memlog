"""全文索引：events 的 FTS5 trigram 外部内容表，由触发器同步。"""

FTS_COLS = "text, conv_name, actor_name"
NEW_VALS = "new.text, new.conv_name, coalesce(new.actor_name, '')"
OLD_VALS = "old.text, old.conv_name, coalesce(old.actor_name, '')"

SCHEMA = f"""
create virtual table events_fts using fts5({FTS_COLS}, content='events', content_rowid='rowid', tokenize='trigram');
create trigger events_ai after insert on events begin
  insert into events_fts(rowid, {FTS_COLS}) values (new.rowid, {NEW_VALS});
end;
create trigger events_ad after delete on events begin
  insert into events_fts(events_fts, rowid, {FTS_COLS}) values ('delete', old.rowid, {OLD_VALS});
end;
create trigger events_au after update of text, conv_name, actor_name on events begin
  insert into events_fts(events_fts, rowid, {FTS_COLS}) values ('delete', old.rowid, {OLD_VALS});
  insert into events_fts(rowid, {FTS_COLS}) values (new.rowid, {NEW_VALS});
end;
"""


def ensure_index(db) -> None:
    """每个对象都按「不存在才创建」；只在索引表新建时回填一次（触发器缺失也能自动补上）。"""
    created = not db.execute("select 1 from sqlite_master where name='events_fts'").fetchone()
    db.executescript(SCHEMA.replace("create virtual table ", "create virtual table if not exists ")
                           .replace("create trigger ", "create trigger if not exists "))
    if created:
        db.execute("insert into events_fts(events_fts) values ('rebuild')")   # 回填已有数据
    db.commit()
