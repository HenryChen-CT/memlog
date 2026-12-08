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


def test_copilot_llm_runs_isolated_and_cleans_up(monkeypatch, tmp_path):
    import os
    import subprocess
    from memlog import llm
    home = tmp_path / "copilot-home"
    seen = {}

    def run(cmd, **kw):
        seen.update(cmd=cmd, env=kw["env"], cwd=kw["cwd"])
        (home / "session-state" / "abc").mkdir(parents=True)          # CLI 会把会话（含聊天原文）写在这里
        (home / "session-store.db").write_text("x")
        # 事件流：每行一个 JSON，正文在最后一条 assistant.message 里（纯文本输出会给长行折行，不能用）
        events = [{"type": "session.start", "data": {}},
                  {"type": "assistant.message", "data": {"content": '{"a": "一行很长的话"}', "model": "gpt-6-luna"}},
                  {"type": "result", "data": None}]
        return subprocess.CompletedProcess(cmd, 0, "\n".join(json.dumps(e, ensure_ascii=False) for e in events), "")

    monkeypatch.setattr(subprocess, "run", run)
    r = llm.CopilotLLM("auto", binary="copilot", home=str(home)).complete("系统提示", "这一小时的消息")
    assert (r.text, r.model, r.stop_reason) == ('{"a": "一行很长的话"}', "gpt-6-luna", "end_turn")
    assert seen["cmd"][-2:] == ["--output-format", "json"]
    assert seen["cmd"][1] == "--prompt=系统提示\n\n这一小时的消息"
    # 不加载用户的自定义指令和内置 MCP，不给工具（--available-tools 后面紧跟的是另一个开关）
    cmd = seen["cmd"]
    assert "--no-custom-instructions" in cmd and "--disable-builtin-mcps" in cmd
    assert cmd[cmd.index("--available-tools") + 1] == "--stream"
    assert seen["env"]["COPILOT_HOME"] == str(home) and seen["cwd"] != os.getcwd()
    assert seen["env"]["PATH"].startswith("/opt/homebrew/bin:")        # launchd 的 PATH 里找不到 gh，Copilot 就没有登录信息
    assert not (home / "session-state").exists() and not (home / "session-store.db").exists()
    assert not os.path.exists(seen["cwd"])


def test_copilot_llm_errors(monkeypatch, tmp_path):
    import subprocess
    from memlog import llm
    m = llm.CopilotLLM("auto", binary="copilot", home=str(tmp_path / "h"))
    monkeypatch.setattr(subprocess, "run", lambda cmd, **kw: subprocess.CompletedProcess(
        cmd, 1, "", "Error: Not logged in. Run `copilot login`"))
    with pytest.raises(llm.LLMAuthError, match="Not logged in"):
        m.complete("s", "u")
    monkeypatch.setattr(subprocess, "run", lambda cmd, **kw: subprocess.CompletedProcess(
        cmd, 0, '{"type": "session.start", "data": {}}\n', ""))           # 跑完了但没有回复
    with pytest.raises(LLMError, match="Copilot 调用失败"):
        m.complete("s", "u")
    with pytest.raises(LLMError, match="太长"):
        m.complete("s", "长" * 400_000)


def test_deepseek_llm_request_and_errors():
    import io
    import urllib.error
    from memlog import llm
    seen = {}

    class Resp(io.BytesIO):
        def __enter__(self): return self
        def __exit__(self, *a): return False

    def ok(req, timeout):
        seen.update(url=req.full_url, auth=req.get_header("Authorization"), body=json.loads(req.data))
        return Resp(json.dumps({"choices": [{"message": {"content": '{"a": 1}'}, "finish_reason": "stop"}],
                                "usage": {"prompt_tokens": 12, "completion_tokens": 5}}).encode())

    m = llm.DeepSeekLLM("deepseek-chat", "sk-x", _urlopen=ok)
    r = m.complete("sys", "user", max_tokens=32000)
    assert (r.text, r.input_tokens, r.output_tokens, r.stop_reason) == ('{"a": 1}', 12, 5, "end_turn")
    assert seen["url"] == "https://api.deepseek.com/chat/completions" and seen["auth"] == "Bearer sk-x"
    assert seen["body"]["max_tokens"] == 8192 and [x["role"] for x in seen["body"]["messages"]] == ["system", "user"]

    def cut(req, timeout):
        return Resp(json.dumps({"choices": [{"message": {"content": "没写完"}, "finish_reason": "length"}]}).encode())
    assert llm.DeepSeekLLM("m", "k", _urlopen=cut).complete("s", "u").stop_reason == "max_tokens"

    def denied(req, timeout):
        raise urllib.error.HTTPError(req.full_url, 401, "Unauthorized", {}, io.BytesIO(b'{"error": "bad key"}'))
    with pytest.raises(llm.LLMAuthError, match="401"):
        llm.DeepSeekLLM("m", "k", _urlopen=denied).complete("s", "u")

    def down(req, timeout):
        raise OSError("connection refused")
    with pytest.raises(LLMError, match="DeepSeek 调用失败"):
        llm.DeepSeekLLM("m", "k", _urlopen=down).complete("s", "u")


def test_provider_and_model_come_from_the_settings_ui(memlog_env, monkeypatch):
    from memlog import config, llm, settings
    monkeypatch.setattr(config, "llm_key", lambda provider: None)
    assert llm.selection() == ("claude-code", "claude-opus-5-5")           # 没在界面上选过：config.toml / 默认
    settings.set_value("llm_provider", "copilot")
    assert llm.selection() == ("copilot", "auto")                          # 来源自己的默认模型，不是 Claude 的模型名
    assert isinstance(llm.from_config(), llm.CopilotLLM)
    settings.set_value("llm_model", "gpt-5.6")
    assert llm.selection() == ("copilot", "gpt-5.6")
    settings.set_value("llm_provider", "deepseek")                         # 换来源：上一个来源的模型名作废
    assert llm.selection() == ("deepseek", "deepseek-chat")
    with pytest.raises(llm.LLMAuthError, match="DeepSeek key"):
        llm.from_config()
    monkeypatch.setattr(config, "llm_key", lambda provider: "sk-x")
    assert isinstance(llm.from_config(), llm.DeepSeekLLM)
    settings.set_value("llm_model", "deepseek-reasoner")
    settings.set_value("llm_model", "default")
    assert llm.selection() == ("deepseek", "deepseek-chat")
    with pytest.raises(ValueError):
        settings.set_value("llm_provider", "openai")
