"""总结用的大模型调用：可替换接口（complete）+ Claude Code（API usage）/ Anthropic API / Vertex 实现 + 测试用假实现。"""
import json
import os
import re
import shutil
import subprocess
import tempfile
import time
from dataclasses import dataclass


class LLMError(RuntimeError):
    pass


class LLMAuthError(LLMError):
    """403 / 认证失败：多半是 VPN / WARP 出口切换。请求在鉴权阶段就被拒，不产生模型输出，不花 token。"""


AUTH_RETRY_WAITS = (20, 60, 120)   # 单次调用内最多再试 3 次，共约 3 分钟；其余失败不在这里重试


MAX_TOKENS = 32000


@dataclass
class Reply:
    text: str
    input_tokens: int = 0
    output_tokens: int = 0
    model: str = ""
    stop_reason: str = "end_turn"


class _StreamingLLM:
    label = ""

    def complete(self, system: str, user: str, max_tokens: int = MAX_TOKENS) -> Reply:
        # 流式：max_tokens 大时 SDK 要求流式，否则可能超时；思考也算在输出 token 里
        try:
            with self.client.messages.stream(model=self.model, max_tokens=max_tokens, system=system,
                                             messages=[{"role": "user", "content": user}]) as stream:
                r = stream.get_final_message()
        except Exception as e:
            raise LLMError(f"{self.label} 调用失败：{type(e).__name__}: {str(e)[:200]}") from e
        text = "".join(b.text for b in r.content if getattr(b, "type", "") == "text")
        return Reply(text, r.usage.input_tokens, r.usage.output_tokens, self.model, r.stop_reason or "")


class ClaudeCodeLLM:
    """通过 ``claude -p`` 调模型，走 Claude Code 登录的 API usage。
    有的 API key 被组织限制，直接调 API 只放行部分模型，经 Claude Code 发出的请求不受影响。
    关掉 hooks / MCP / 工具 / 会话记录：不触发 deja，也不让 memlog 把自己的总结会话再采回来。"""

    def __init__(self, model: str, binary: str | None = None, timeout: float = 600):
        self.model, self.timeout = model, timeout
        self.binary = binary or shutil.which("claude") or os.path.expanduser("~/.local/bin/claude")

    def complete(self, system: str, user: str, max_tokens: int = MAX_TOKENS) -> Reply:
        cmd = [self.binary, "-p", "--model", self.model, "--system-prompt", system, "--tools", "",
               "--setting-sources", "project", "--strict-mcp-config", "--no-session-persistence",
               "--output-format", "json"]
        env = {**os.environ, "CLAUDE_CODE_MAX_OUTPUT_TOKENS": str(max_tokens)}
        for k in ("CLAUDE_CODE_USE_VERTEX", "CLAUDE_CODE_USE_BEDROCK"):
            env.pop(k, None)
        for wait in (*AUTH_RETRY_WAITS, None):
            try:
                return self._call(cmd, env, user, max_tokens)
            except LLMAuthError:
                if wait is None:
                    raise
                time.sleep(wait)

    def _call(self, cmd: list, env: dict, user: str, max_tokens: int) -> Reply:
        try:
            out = subprocess.run(cmd, input=user, capture_output=True, text=True, env=env,
                                 timeout=self.timeout, cwd=tempfile.gettempdir())
            d = json.loads(out.stdout)
        except (OSError, subprocess.TimeoutExpired, json.JSONDecodeError) as e:
            raise LLMError(f"Claude Code 调用失败：{type(e).__name__}: {str(e)[:200]}") from e
        usage = d.get("usage") or {}
        tokens_in = sum(usage.get(k) or 0 for k in
                        ("input_tokens", "cache_creation_input_tokens", "cache_read_input_tokens"))
        result = str(d.get("result") or "")
        if d.get("is_error"):
            if "output token maximum" in result:
                return Reply("", tokens_in, max_tokens, self.model, "max_tokens")
            err = LLMAuthError if re.search(r"\b403\b|Failed to authenticate", result) else LLMError
            raise err(f"Claude Code 调用失败：{result[:200]}")
        return Reply(result, tokens_in, usage.get("output_tokens") or 0, self.model, "end_turn")


class AnthropicLLM(_StreamingLLM):
    label = "Anthropic API"

    def __init__(self, model: str, api_key: str, timeout: float = 300):
        from anthropic import Anthropic
        self.client = Anthropic(api_key=api_key, timeout=timeout)
        self.model = model


class VertexLLM(_StreamingLLM):
    label = "Vertex"

    def __init__(self, model: str, project: str, region: str = "global",
                 credentials: str | None = None, timeout: float = 300):
        from anthropic import AnthropicVertex
        kwargs = {}
        if credentials:
            from google.oauth2 import service_account
            kwargs["credentials"] = service_account.Credentials.from_service_account_file(
                credentials, scopes=["https://www.googleapis.com/auth/cloud-platform"])
        self.client = AnthropicVertex(project_id=project, region=region, timeout=timeout, **kwargs)
        self.model = model


class FakeLLM:
    """测试用：按顺序返回预设回复；回复是 dict 时序列化成 JSON，是异常时抛出。"""

    def __init__(self, replies):
        self.replies = list(replies)
        self.calls: list[tuple[str, str]] = []

    def complete(self, system: str, user: str, max_tokens: int = MAX_TOKENS) -> Reply:
        self.calls.append((system, user))
        r = self.replies.pop(0)
        if isinstance(r, Exception):
            raise r
        return Reply(r if isinstance(r, str) else json.dumps(r, ensure_ascii=False), 100, 50, "fake")


_JSON = re.compile(r"\{.*\}", re.S)


def parse_json(text: str) -> dict:
    m = _JSON.search(text or "")
    if not m:
        raise LLMError("模型没有返回 JSON")
    try:
        return json.loads(m.group(0))
    except json.JSONDecodeError as e:
        raise LLMError(f"JSON 解析失败：{e}") from e


def complete_json(llm, system: str, user: str, max_tokens: int = MAX_TOKENS) -> tuple[dict, Reply]:
    """要求模型返回 JSON；格式不对时重试一次，输出被截断时直接报错（重试也一样会截断）。"""
    error = None
    for _ in range(2):
        reply = llm.complete(system, user, max_tokens)
        if reply.stop_reason == "max_tokens":
            raise LLMError(f"模型输出被截断（max_tokens={max_tokens}，已输出 {reply.output_tokens} token）")
        try:
            return parse_json(reply.text), reply
        except LLMError as e:
            error = e
    raise error


def from_config(cfg: dict | None = None, model: str | None = None) -> _StreamingLLM:
    """按 config.toml [llm] provider 选实现：claude-code（默认，API usage）、anthropic 或 vertex。"""
    from memlog import config
    cfg = cfg or config.load()
    model = model or cfg["summary"]["model"]
    provider = cfg["llm"]["provider"]
    if provider == "vertex":
        v = config.vertex_settings(cfg)
        if not v["project"]:
            raise LLMError("没有配置 Vertex project（config.toml [vertex] 或 Claude Code settings）")
        return VertexLLM(model, v["project"], v["region"], v["credentials"])
    if provider == "claude-code":
        return ClaudeCodeLLM(model, cfg["llm"].get("claude_bin"))
    if provider == "anthropic":
        key = config.anthropic_api_key(cfg)
        if not key:
            raise LLMError("没有 Anthropic API key（config.toml [anthropic] api_key、ANTHROPIC_API_KEY，"
                           "或先用 API usage 登录 Claude Code）")
        return AnthropicLLM(model, key)
    raise LLMError(f"不认识的 [llm] provider：{provider}（可选 claude-code / anthropic / vertex）")
