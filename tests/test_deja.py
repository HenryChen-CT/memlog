from memlog.filters import dev_project
DEV = dev_project("/")
import os
import sys

import pytest

from memlog.deja import deja_ctx, deja_search

_POSIX_ONLY = pytest.mark.skipif(sys.platform == "win32", reason="uses POSIX executable script shebang")


def fake_deja(tmp_path, body):
    path = tmp_path / "deja"
    path.write_text("#!/usr/bin/env python3\n" + body, encoding="utf-8")
    path.chmod(0o755)
    return str(path)


@_POSIX_ONLY
def test_search_parses_bare_array_and_envelope(memlog_env, tmp_path, monkeypatch):
    script = fake_deja(tmp_path, """
import json, sys
print(json.dumps([
  {"session": {"id": "s1", "title": "PRJ-105", "updated": "2026-10-19T10:00:00Z"},
   "snippets": ["镜像 a1b2c3d", "实测通过"], "score": 2.5}
]))
""")
    monkeypatch.setenv("MEMLOG_DEJA_BIN", script)
    hits = deja_search("PRJ-105", limit=3)
    assert hits[0]["id"] == "s1"
    assert hits[0]["text"] == "镜像 a1b2c3d；实测通过"
    assert hits[0]["layer"] == "session"

    script2 = fake_deja(tmp_path, """
import json, sys
print(json.dumps({"hits": [{"session": {"id": "s2", "title": "t"},
                             "snippets": ["x"], "score": 1}]}))
""")
    monkeypatch.setenv("MEMLOG_DEJA_BIN", script2)
    assert [h["id"] for h in deja_search("x")] == ["s2"]


@_POSIX_ONLY
def test_ctx_and_missing_binary(memlog_env, tmp_path, monkeypatch):
    script = fake_deja(tmp_path, """
import sys
print("# deja context: claude · app · s1")
print("## user\\n\\n看一下 PRJ-105")
""")
    monkeypatch.setenv("MEMLOG_DEJA_BIN", script)
    assert "PRJ-105" in deja_ctx("s1")

    monkeypatch.setenv("MEMLOG_DEJA_BIN", str(tmp_path / "not-there"))
    assert deja_ctx("s1") == ""
    assert deja_search("x") == []


@_POSIX_ONLY
def test_timeout_returns_empty(memlog_env, tmp_path, monkeypatch):
    script = fake_deja(tmp_path, """
import time
time.sleep(2)
print("[]")
""")
    monkeypatch.setenv("MEMLOG_DEJA_BIN", script)
    assert deja_search("x", timeout=0.1) == []
    assert deja_ctx("x", timeout=0.1) == ""


@_POSIX_ONLY
def test_search_drops_excluded_projects_and_forgotten_sessions(memlog_env, tmp_path, monkeypatch):
    # 开发 memlog 的会话（含验收题答案）和被 forget 的会话不能经 deja 漏出来
    script = fake_deja(tmp_path, """
import json
print(json.dumps({"hits": [
  {"session": {"id": "eval-run", "project": "%s"}, "snippets": ["答案"], "score": 3},
  {"session": {"id": "forgotten", "project": "alice/projects"}, "snippets": ["答案"], "score": 2},
  {"session": {"id": "real", "project": "PRJ/105"}, "snippets": ["镜像 a1b2c3d"], "score": 1}]}))
""" % DEV)
    monkeypatch.setenv("MEMLOG_DEJA_BIN", script)
    hits = deja_search("镜像", exclude_ids={"forgotten"})
    assert [h["id"] for h in hits] == ["real"]



@_POSIX_ONLY
def test_deja_runs_on_memlogs_own_index_with_exclusions(memlog_env, tmp_path, monkeypatch):
    # 与用户自己的 deja 共用索引时互相等锁（M2 验收 deja ctx 等满 20 秒）；memlog 用独立索引并排除开发会话
    from memlog import paths
    from memlog.deja import deja_env
    env = deja_env()
    assert env["DEJA_INDEX_DIR"] == str(paths.home() / "deja-index")
    assert DEV in env["DEJA_EXCLUDE_PROJECTS"]
    out = tmp_path / "env"
    script = fake_deja(tmp_path, f"""
import os
open({str(out)!r}, "w").write(os.environ.get("DEJA_INDEX_DIR", ""))
print("ok")
""")
    monkeypatch.setenv("MEMLOG_DEJA_BIN", script)
    deja_ctx("s1")
    assert out.read_text(encoding="utf-8") == str(paths.home() / "deja-index")


def test_extra_excluded_projects_come_from_config_and_env(memlog_env, monkeypatch):
    # 后台进程和各 agent 起的 MCP 服务拿不到同一份环境变量，所以写在 config.toml 里
    from memlog import paths
    from memlog.deja import deja_env
    from memlog.filters import session_project_excluded
    assert not session_project_excluded("alice/scratch")
    paths.home().mkdir(parents=True, exist_ok=True)
    (paths.home() / "config.toml").write_text('[session]\nexclude = ["alice/scratch"]\n', encoding="utf-8")
    monkeypatch.setenv("MEMLOG_SESSION_EXCLUDE", "bob-notes")
    assert session_project_excluded("alice/scratch") and session_project_excluded("-Users-alice-scratch")
    assert session_project_excluded("x/bob-notes") and not session_project_excluded("alice/other")
    assert "alice/scratch" in deja_env()["DEJA_EXCLUDE_PROJECTS"] and "bob-notes" in deja_env()["DEJA_EXCLUDE_PROJECTS"]
