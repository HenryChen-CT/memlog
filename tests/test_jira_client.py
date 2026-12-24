from memlog.jira_client import JiraClient, adf_to_text, base_url


def client():
    return JiraClient(base="https://example.atlassian.net", email="me@example.com", token="secret")


def test_base_url_forms():
    assert base_url("acme") == "https://acme.atlassian.net"
    assert base_url("https://example.atlassian.net/") == "https://example.atlassian.net"


def test_adf_to_text():
    body = {"type": "doc", "content": [{"type": "paragraph", "content": [
        {"type": "text", "text": "看下 "},
        {"type": "mention", "attrs": {"text": "@Rowan Park"}}]}]}
    assert adf_to_text(body).strip() == "看下 @Rowan Park"


def test_search_text_escapes_query_and_normalizes(monkeypatch):
    c = client()
    seen = {}

    def fake_get(path, **params):
        seen.update(path=path, **params)
        return {"issues": [{"key": "PRJ-105", "fields": {
            "summary": "QA 实测", "status": {"name": "In UAT"},
            "assignee": {"displayName": "Luca Hu"},
            "reporter": {"displayName": "Seth Ortiz"},
            "updated": "2026-10-20T10:00:00.000+0800"}}]}

    monkeypatch.setattr(c, "get", fake_get)
    hits = c.search_text('a"b', limit=3)
    assert seen["path"] == "/rest/api/3/search/jql"
    assert 'text ~ "a\\"b"' in seen["jql"]
    assert seen["maxResults"] == 3
    assert hits[0]["key"] == "PRJ-105"
    assert hits[0]["status"] == "In UAT"
    assert hits[0]["assignee"] == "Luca Hu"
    assert hits[0]["layer"] == "jira"


def test_issue_includes_description(monkeypatch):
    c = client()
    monkeypatch.setattr(c, "get", lambda path, **params: {
        "key": "PRJ-1", "fields": {
            "summary": "Bug", "status": {"name": "Open"},
            "description": {"type": "doc", "content": [{"type": "paragraph",
                             "content": [{"type": "text", "text": "详情"}]}]}}})
    issue = c.issue("PRJ-1")
    assert issue["description"].strip() == "详情"
    assert issue["url"].endswith("/browse/PRJ-1")


def test_creds_from_config_toml(memlog_env, monkeypatch):
    from memlog import paths
    from memlog.jira_client import creds
    monkeypatch.delenv("MEMLOG_JIRA_TOKEN", raising=False)
    paths.home().mkdir(parents=True, exist_ok=True)
    (paths.home() / "config.toml").write_text('[jira]\nsite = "acme"\nemail = "me@example.com"\ntoken = "t1"\n', encoding="utf-8")
    assert creds() == ("https://acme.atlassian.net", "me@example.com", "t1")
