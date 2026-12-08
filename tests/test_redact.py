from memlog.redact import redact


def test_redacts_common_secrets():
    text = ("token=abcd1234efgh5678 and Bearer eyJhbGciOiJIUzI1NiJ9.eyJzdWIiOiIxIn0.c2lnbmF0dXJl "
            "key AKIAABCDEFGHIJKLMNOP gh ghp_aaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaa "
            "slack xoxc-123-456-789-abcdef url https://noah:hunter2@example.com/x")
    out = redact(text)
    for secret in ("abcd1234efgh5678", "eyJhbGci", "AKIAABCDEFGHIJKLMNOP", "ghp_aaaa", "xoxc-123", "hunter2"):
        assert secret not in out
    assert "[redacted:" in out


def test_leaves_normal_chat_alone():
    text = "PRJ-104 的根因是 sibling 同步，接口版本号 billing-api-interface:2.1.0"
    assert redact(text) == text
