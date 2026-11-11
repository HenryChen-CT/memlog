import json

import pytest

from memlog.llm import FakeLLM, LLMError, complete_json, parse_json


def test_parse_json_tolerates_fences_and_prose():
    assert parse_json('好的：\n```json\n{"a": 1}\n```') == {"a": 1}


def test_parse_json_rejects_non_json():
    with pytest.raises(LLMError):
        parse_json("没有 JSON")


def test_complete_json_retries_once_on_bad_output():
    llm = FakeLLM(["不是 JSON", {"summary": "ok"}])
    data, reply = complete_json(llm, "sys", "user")
    assert data == {"summary": "ok"} and len(llm.calls) == 2


def test_complete_json_gives_up_after_two_bad_outputs():
    with pytest.raises(LLMError):
        complete_json(FakeLLM(["x", "y"]), "sys", "user")


def test_fake_llm_can_raise():
    with pytest.raises(LLMError):
        FakeLLM([LLMError("down")]).complete("s", "u")


def test_truncated_output_is_reported():
    from memlog.llm import Reply

    class Cut:
        def complete(self, system, user, max_tokens=8000):
            return Reply('{"a": "没写完', stop_reason="max_tokens")

    with pytest.raises(LLMError, match="截断"):
        complete_json(Cut(), "s", "u")


def test_from_config_picks_provider(monkeypatch):
    from memlog import config, llm
    monkeypatch.setattr(config, "anthropic_api_key", lambda cfg=None: "sk-ant-x")
    cfg = {"summary": {"model": "m"}, "llm": {"provider": "anthropic"}}
    assert isinstance(llm.from_config(cfg), llm.AnthropicLLM)
    monkeypatch.setattr(config, "anthropic_api_key", lambda cfg=None: None)
    with pytest.raises(LLMError, match="API key"):
        llm.from_config(cfg)
    with pytest.raises(LLMError, match="provider"):
        llm.from_config({"summary": {"model": "m"}, "llm": {"provider": "openai"}})


def test_claude_code_llm_parses_json(monkeypatch):
    import subprocess
    from memlog import llm
    seen = {}

    def run(cmd, **kw):
        seen.update(cmd=cmd, input=kw["input"], env=kw["env"])
        out = {"is_error": False, "result": '{"a": 1}',
               "usage": {"input_tokens": 2, "cache_creation_input_tokens": 500, "output_tokens": 7}}
        return subprocess.CompletedProcess(cmd, 0, json.dumps(out), "")

    monkeypatch.setattr(subprocess, "run", run)
    monkeypatch.setenv("CLAUDE_CODE_USE_VERTEX", "1")
    r = llm.ClaudeCodeLLM("m", binary="claude").complete("sys", "很长的输入", max_tokens=99)
    assert (r.text, r.input_tokens, r.output_tokens, r.stop_reason) == ('{"a": 1}', 502, 7, "end_turn")
    assert seen["input"] == "很长的输入" and "--no-session-persistence" in seen["cmd"]
    assert seen["env"]["CLAUDE_CODE_MAX_OUTPUT_TOKENS"] == "99" and "CLAUDE_CODE_USE_VERTEX" not in seen["env"]


def test_claude_code_llm_errors(monkeypatch):
    import subprocess
    from memlog import llm

    def reply(out):
        monkeypatch.setattr(subprocess, "run",
                            lambda cmd, **kw: subprocess.CompletedProcess(cmd, 1, json.dumps(out), ""))

    m = llm.ClaudeCodeLLM("m", binary="claude")
    reply({"is_error": True, "result": "API Error: Claude's response exceeded the 30 output token maximum."})
    assert m.complete("s", "u").stop_reason == "max_tokens"
    reply({"is_error": True, "result": "Not logged in · Please run /login"})
    with pytest.raises(LLMError, match="Not logged in"):
        m.complete("s", "u")


def test_claude_code_llm_retries_403_only(monkeypatch):
    import subprocess
    from memlog import llm
    sleeps, calls = [], []
    monkeypatch.setattr(llm.time, "sleep", sleeps.append)

    def run(cmd, **kw):
        calls.append(1)
        if len(calls) <= 2:
            out = {"is_error": True, "result": "Failed to authenticate. API Error: 403 Request not allowed"}
        else:
            out = {"is_error": False, "result": "ok", "usage": {}}
        return subprocess.CompletedProcess(cmd, 1, json.dumps(out), "")

    monkeypatch.setattr(subprocess, "run", run)
    assert llm.ClaudeCodeLLM("m", binary="claude").complete("s", "u").text == "ok"
    assert len(calls) == 3 and sleeps == [20, 60]

    # 一直 403：只试 4 次（1 + 3 次重试）就放弃，抛 LLMAuthError
    calls.clear(); sleeps.clear()
    monkeypatch.setattr(subprocess, "run", lambda cmd, **kw: (calls.append(1), subprocess.CompletedProcess(
        cmd, 1, json.dumps({"is_error": True, "result": "API Error: 403"}), ""))[1])
    with pytest.raises(llm.LLMAuthError):
        llm.ClaudeCodeLLM("m", binary="claude").complete("s", "u")
    assert len(calls) == 4

    # 其他错误不重试
    calls.clear()
    monkeypatch.setattr(subprocess, "run", lambda cmd, **kw: (calls.append(1), subprocess.CompletedProcess(
        cmd, 1, json.dumps({"is_error": True, "result": "Not logged in"}), ""))[1])
    with pytest.raises(LLMError):
        llm.ClaudeCodeLLM("m", binary="claude").complete("s", "u")
    assert len(calls) == 1
