import json

from memlog import paths
from memlog.refs import extract_refs, known_prefixes


def write_prefixes(keys):
    f = paths.meta_file("jira", "projects")
    f.parent.mkdir(parents=True, exist_ok=True)
    f.write_text(json.dumps(keys), encoding="utf-8")


def test_only_known_prefixes(memlog_env):
    write_prefixes(["PRJ", "OPS"])
    text = "PRJ-104 和 OPS-12 有关，UTF-8 和 SP-22 不是 ticket"
    assert extract_refs(text) == ["OPS-12", "PRJ-104"]


def test_conversation_name_is_case_insensitive(memlog_env):
    write_prefixes(["PRJ"])
    assert extract_refs("", conv_name="app/prj-104-bug-when-editing") == ["PRJ-104"]


def test_no_prefix_file_means_no_refs(memlog_env):
    assert known_prefixes() == set()
    assert extract_refs("PRJ-1") == []


def test_prefixes_from_config_when_no_jira_plugin(memlog_env):
    # 没接 Jira 插件（没有 projects 文件）时，ticket 前缀从 config.toml [refs] prefixes 来
    from memlog import paths, refs
    assert refs.known_prefixes() == set()
    (paths.home()).mkdir(parents=True, exist_ok=True)
    (paths.home() / "config.toml").write_text('[refs]\nprefixes = ["prj", "OPS"]\n', encoding="utf-8")
    assert refs.known_prefixes() == {"PRJ", "OPS"}
    assert refs.extract_refs("修一下 PRJ-12 和 OPS-7，还有 ZZ-9") == ["OPS-7", "PRJ-12"]
    # Jira 插件在的话两边合并
    f = paths.meta_file("jira", "projects"); f.parent.mkdir(parents=True, exist_ok=True)
    f.write_text('["ABC"]', encoding="utf-8")
    assert refs.known_prefixes() == {"PRJ", "OPS", "ABC"}
