import json

from memlog import paths
from memlog.refs import extract_refs, known_prefixes


def write_prefixes(keys):
    f = paths.meta_file("jira", "projects")
    f.parent.mkdir(parents=True, exist_ok=True)
    f.write_text(json.dumps(keys))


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
