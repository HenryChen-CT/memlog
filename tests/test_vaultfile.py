from memlog import paths
from memlog.store import Store
from memlog.summaries import get_summary, save_summary
from memlog.vaultfile import scan_edits, write_managed


def test_first_write_and_rewrite(memlog_env):
    f = paths.vault() / "Journal/2026-10-20.md"
    assert write_managed(f, "v1") == "written"
    assert write_managed(f, "v2") == "written"
    assert f.read_text() == "v2\n"


def test_user_edit_switches_to_append_only(memlog_env):
    db = Store().db
    f = paths.vault() / "tickets/PRJ-1.md"
    save_summary(db, "ticket", "PRJ-1", "PRJ-1", "机器版")
    write_managed(f, "机器版", kind="ticket", key="PRJ-1", db=db)
    f.write_text("用户改过\n")
    assert write_managed(f, "机器版 2", kind="ticket", key="PRJ-1", db=db,
                         append="### 10-21 更新\n新进展") == "appended"
    text = f.read_text()
    assert text.startswith("用户改过") and "新进展" in text and "机器版 2" not in text
    assert get_summary(db, "ticket:PRJ-1")["edited"] == 1
    # 之后一直只追加，即使文件没再变
    assert write_managed(f, "机器版 3", kind="ticket", key="PRJ-1", db=db, append="再追加") == "appended"
    assert "机器版 3" not in f.read_text()


def test_user_edit_without_append_is_left_alone(memlog_env):
    f = paths.vault() / "Journal/2026-10-20.md"
    write_managed(f, "v1")
    f.write_text("用户版\n")
    assert write_managed(f, "v2") == "skipped"
    assert f.read_text() == "用户版\n"


def test_existing_file_not_written_by_us_counts_as_user_file(memlog_env):
    f = paths.vault() / "Journal/2026-10-20.md"
    f.parent.mkdir(parents=True)
    f.write_text("用户自己建的\n")
    assert write_managed(f, "机器版") == "skipped"


def test_scan_edits_syncs_user_changes_into_summaries(memlog_env):
    db = Store().db
    f = paths.vault() / "Journal/2026-10-20.md"
    save_summary(db, "day", "2026-10-20", "日报", "机器版")
    write_managed(f, "机器版", kind="day", key="2026-10-20", db=db)
    assert scan_edits(db) == []
    f.write_text("用户补了一句\n")
    assert scan_edits(db) == ["Journal/2026-10-20.md"]
    row = get_summary(db, "day:2026-10-20")
    assert row["edited"] == 1 and "用户补了一句" in row["body"]
    assert scan_edits(db) == []                     # 同一次修改只同步一次
