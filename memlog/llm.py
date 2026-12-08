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


COPILOT_PROMPT_MAX = 800_000      # 提问走命令行参数，macOS 全部参数加起来约 1 MB
COPILOT_EXTRA_PATH = ("/opt/homebrew/bin", "/usr/local/bin", os.path.expanduser("~/.local/bin"))


class CopilotLLM:
    """通过 GitHub Copilot CLI（``copilot -p``）调模型，用本机已登录的 Copilot 账号（2026-11-27 用户定）。

    - 用 memlog 自己的 COPILOT_HOME：不加载用户的 hooks、MCP（deja）、自定义指令；会话记录也不落在
      ``~/.copilot``（deja 会索引那里），每次调用后删掉。登录信息在钥匙串里，换目录照样可用（实测）。
    - 不给工具（``--available-tools`` 后面不带名字）。CLI 没有 system prompt 参数，system 拼在提问前面。
    - 纯文本输出拿不到 token 数，Reply 里记 0。实测一次调用 13～17 秒，大半是 CLI 自己启动。"""

    def __init__(self, model: str = "auto", binary: str | None = None, timeout: float = 600,
                 home: str | None = None):
        from memlog import paths
        self.model, self.timeout = model, timeout
        self.binary = binary or shutil.which("copilot") or os.path.expanduser("~/.local/bin/copilot")
        self.home = home or str(paths.home() / "copilot-home")

    def complete(self, system: str, user: str, max_tokens: int = MAX_TOKENS) -> Reply:
        prompt = f"{system}\n\n{user}"
        if len(prompt.encode()) > COPILOT_PROMPT_MAX:
            raise LLMError(f"Copilot 调用失败：提问太长（{len(prompt.encode()) // 1024} KB），命令行放不下")
        # --output-format json：纯文本输出会按终端宽度给长行折行，JSON 字符串中间多出换行就解析不了
        # （2026-11-27 实测：归类第一个小时就报 Invalid control character）；事件流里的 content 是原样的
        cmd = [self.binary, f"--prompt={prompt}", "-s", "--model", self.model, "--no-custom-instructions",
               "--disable-builtin-mcps", "--no-ask-user", "--no-auto-update", "--available-tools", "--stream", "off",
               "--output-format", "json"]
        os.makedirs(self.home, exist_ok=True)
        workdir = tempfile.mkdtemp(prefix="memlog-copilot-")
        # 这台机器上 Copilot CLI 没有单独登录，靠的是 gh 的登录（它在 PATH 里找 gh）。核心由 launchd 启动，
        # PATH 只有系统目录，找不到 homebrew 装的 gh，会报「No authentication information found」（2026-11-27 实测）
        path = os.pathsep.join([*COPILOT_EXTRA_PATH, os.environ.get("PATH", "/usr/bin:/bin")])
        try:
            out = subprocess.run(cmd, capture_output=True, text=True, timeout=self.timeout, cwd=workdir,
                                 env={**os.environ, "COPILOT_HOME": self.home, "PATH": path})
        except (OSError, subprocess.TimeoutExpired) as e:
            raise LLMError(f"Copilot 调用失败：{type(e).__name__}: {str(e)[:200]}") from e
        finally:
            shutil.rmtree(workdir, ignore_errors=True)
            shutil.rmtree(os.path.join(self.home, "session-state"), ignore_errors=True)   # 会话里有聊天原文
            for name in ("session-store.db", "session-store.db-shm", "session-store.db-wal"):
                try:
                    os.unlink(os.path.join(self.home, name))
                except OSError:
                    pass
        text, model = self._final_message(out.stdout)
        if out.returncode != 0 or not text:
            detail = (out.stderr.strip() or out.stdout.strip() or f"exit {out.returncode}")[:200]
            if re.search(r"(?i)not logged in|log ?in|authenticat|unauthorized|\b40[13]\b", detail):
                raise LLMAuthError(f"Copilot 调用失败（没有登录：运行 copilot login 或 gh auth login）：{detail}")
            raise LLMError(f"Copilot 调用失败：{detail}")
        return Reply(text, 0, 0, model or self.model, "end_turn")

    @staticmethod
    def _final_message(stdout: str) -> tuple[str, str]:
        """事件流（每行一个 JSON）里最后一条 assistant.message 的 (正文, 实际用的模型)；没有就是 ("", "")。"""
        text, model = "", ""
        for line in stdout.splitlines():
            try:
                event = json.loads(line)
            except ValueError:
                continue
            data = event.get("data") if isinstance(event, dict) else None
            if event.get("type") == "assistant.message" and isinstance(data, dict) and data.get("content"):
                text, model = str(data["content"]).strip(), str(data.get("model") or "")
        return text, model


class DeepSeekLLM:
    """DeepSeek（或任何 OpenAI 兼容的接口）：直接调 ``/chat/completions``。key 在钥匙串里
    （``memlog llm-key deepseek`` 或界面写入），不进配置文件。"""

    def __init__(self, model: str, api_key: str, base_url: str = "https://api.deepseek.com",
                 timeout: float = 300, max_output: int = 8192, _urlopen=None):
        self.model, self.api_key, self.base_url = model, api_key, base_url.rstrip("/")
        self.timeout, self.max_output = timeout, max_output
        self._urlopen = _urlopen

    def complete(self, system: str, user: str, max_tokens: int = MAX_TOKENS) -> Reply:
        import urllib.error
        import urllib.request
        body = json.dumps({"model": self.model, "max_tokens": min(max_tokens, self.max_output), "stream": False,
                           "messages": [{"role": "system", "content": system}, {"role": "user", "content": user}]},
                          ensure_ascii=False).encode()
        req = urllib.request.Request(f"{self.base_url}/chat/completions", data=body, headers={
            "Content-Type": "application/json", "Authorization": f"Bearer {self.api_key}"})
        try:
            with (self._urlopen or urllib.request.urlopen)(req, timeout=self.timeout) as resp:
                d = json.load(resp)
            choice = d["choices"][0]
            text = choice["message"].get("content") or ""
        except urllib.error.HTTPError as e:
            detail = e.read().decode("utf-8", "replace")[:200]
            err = LLMAuthError if e.code in (401, 403) else LLMError
            raise err(f"DeepSeek 调用失败：HTTP {e.code} {detail}") from e
        except (OSError, ValueError, KeyError, IndexError, TypeError) as e:
            raise LLMError(f"DeepSeek 调用失败：{type(e).__name__}: {str(e)[:200]}") from e
        usage = d.get("usage") or {}
        return Reply(text, usage.get("prompt_tokens") or 0, usage.get("completion_tokens") or 0, self.model,
                     "max_tokens" if choice.get("finish_reason") == "length" else "end_turn")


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


PROVIDERS = ("copilot", "deepseek", "claude-code", "anthropic", "vertex")
# 这两个来源不用 [summary] model（那是 Claude 的模型名）：界面 / settings.json 没单独指定时用这里的
PROVIDER_MODELS = {"copilot": "auto", "deepseek": "deepseek-chat"}


def selection(cfg: dict | None = None) -> tuple[str, str]:
    """现在该用的 (来源, 模型)。来源：界面选的 > config.toml [llm] provider；
    模型：界面填的 > 该来源的默认 > [summary] model。"""
    from memlog import config
    cfg = cfg or config.load()
    provider = cfg["llm"]["provider"]
    model = cfg["llm"].get("model") or PROVIDER_MODELS.get(provider) or cfg["summary"]["model"]
    return provider, model


def from_config(cfg: dict | None = None, model: str | None = None) -> _StreamingLLM:
    """按配置选实现：copilot（Copilot CLI）、deepseek（OpenAI 兼容接口）、claude-code（API usage）、anthropic、vertex。"""
    from memlog import config
    cfg = cfg or config.load()
    provider, chosen = selection(cfg)
    model = model or chosen
    if provider == "copilot":
        return CopilotLLM(model, cfg["llm"].get("copilot_bin"))
    if provider == "deepseek":
        own = cfg.get("deepseek", {})
        key = config.deepseek_api_key(cfg)
        if not key:
            raise LLMAuthError("没有 DeepSeek key：在菜单栏「设置」里填，或运行 memlog llm-key deepseek")
        return DeepSeekLLM(model, key, own.get("base_url") or "https://api.deepseek.com",
                           max_output=int(own.get("max_tokens") or 8192))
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
    raise LLMError(f"不认识的 [llm] provider：{provider}（可选 {' / '.join(PROVIDERS)}）")
