"""GitHub PR 只读客户端（经由 `gh` CLI，不落 token，不写任何状态）。

配置在 `<memlog home>/config.toml` 的 `[github]` 段：
- `account`: 用于判定 `is_me` / `review_requested_me` 及取 token 的 GitHub 账号名（不写则用 `gh` 当前激活账号）
- `repos`: 要查的仓库列表，如 `["org/repo-a", "org/repo-b"]`
- `cache_ttl`: 缓存秒数（默认 120）
- `timeout`: 单次 `gh` 请求超时秒数（默认 15）
"""
import hashlib
import json
import os
import re
import subprocess
import time
from pathlib import Path

from memlog import config, paths
from memlog.fsutil import replace_file

DEFAULT_TIMEOUT = 15.0
DEFAULT_CACHE_TTL = 120
DEFAULT_LIMIT_PER_KEY = 20
BATCH_SIZE = 10

TICKET_RE = re.compile(r"^[A-Z][A-Z0-9]{1,9}-\d+$")

_PR_FRAGMENT = """
... on PullRequest {
  number
  title
  url
  headRefName
  baseRefName
  state
  isDraft
  createdAt
  updatedAt
  mergedAt
  author { login }
  reviewDecision
  reviewRequests(first: 20) {
    nodes {
      requestedReviewer {
        ... on User { login }
        ... on Team { slug name }
      }
    }
  }
  latestReviews(first: 20) {
    nodes {
      author { login }
      state
    }
  }
  commits(last: 1) {
    nodes {
      commit {
        statusCheckRollup {
          state
          contexts(first: 50) {
            nodes {
              __typename
              ... on CheckRun { name status conclusion }
              ... on StatusContext { context state }
            }
          }
        }
      }
    }
  }
  repository { nameWithOwner }
}
""".strip()

_FAIL_CONCLUSIONS = frozenset({"FAILURE", "ERROR", "TIMED_OUT", "STARTUP_FAILURE", "ACTION_REQUIRED", "CANCELLED"})
_FAIL_STATES = frozenset({"FAILURE", "ERROR"})
_PENDING_STATUSES = frozenset({"QUEUED", "IN_PROGRESS", "WAITING", "PENDING", "REQUESTED"})
_PENDING_STATES = frozenset({"PENDING", "EXPECTED"})


class GitHubError(RuntimeError):
    def __init__(self, kind: str, message: str = ""):
        super().__init__(message or kind)
        self.kind = kind


def load_settings() -> dict:
    """从 config.toml [github] 与环境变量读取配置（不含任何硬编码的个人仓库或账号）。"""
    cfg = config.load().get("github") or {}
    account = (os.environ.get("MEMLOG_GITHUB_ACCOUNT") or cfg.get("account") or "").strip() or None
    env_repos = os.environ.get("MEMLOG_GITHUB_REPOS")
    if env_repos is not None:
        repos = [r.strip() for r in env_repos.split(",") if r.strip()]
    else:
        raw_repos = cfg.get("repos") or []
        repos = [str(r).strip() for r in raw_repos if str(r).strip()]
    try:
        cache_ttl = float(os.environ.get("MEMLOG_GITHUB_CACHE_TTL") or cfg.get("cache_ttl", DEFAULT_CACHE_TTL))
    except (TypeError, ValueError):
        cache_ttl = float(DEFAULT_CACHE_TTL)
    try:
        timeout = float(os.environ.get("MEMLOG_GITHUB_TIMEOUT") or cfg.get("timeout", DEFAULT_TIMEOUT))
    except (TypeError, ValueError):
        timeout = float(DEFAULT_TIMEOUT)
    return {"account": account, "repos": repos, "cache_ttl": max(0.0, cache_ttl), "timeout": max(1.0, timeout)}


def _classify_gh_error(returncode: int, stderr: str) -> str:
    low = (stderr or "").lower()
    if any(k in low for k in ("401", "403", "not logged in", "bad credentials", "authentication", "no oauth token", "gh auth login")):
        return "auth"
    if any(k in low for k in ("rate limit", "secondary rate limit", "api rate limit")):
        return "rate_limit"
    if any(k in low for k in ("timeout", "timed out", "504", "context deadline")):
        return "timeout"
    if any(k in low for k in ("could not resolve", "connection refused", "network is unreachable", "dial tcp", "eof", "502", "503")):
        return "network"
    return "other"


def _matches_ticket(key: str, text: str) -> bool:
    if not text:
        return False
    return re.search(rf"(?<![A-Za-z0-9]){re.escape(key)}(?![0-9])", text, re.IGNORECASE) is not None


def _extract_review(node: dict, me: str | None) -> tuple[str, list[str], bool]:
    """返回 (review_state, reviewers, review_requested_me)。"""
    me_low = me.lower() if me else None
    requested_users: list[str] = []
    review_requested_me = False
    for item in (node.get("reviewRequests") or {}).get("nodes") or []:
        if not isinstance(item, dict):
            continue
        rr = item.get("requestedReviewer") or {}
        login = rr.get("login")
        if login:
            if login not in requested_users:
                requested_users.append(login)
            if me_low and login.lower() == me_low:
                review_requested_me = True

    latest = (node.get("latestReviews") or {}).get("nodes") or []
    reviewers: list[str] = []
    states: set[str] = set()
    for rv in latest:
        if not isinstance(rv, dict):
            continue
        login = (rv.get("author") or {}).get("login")
        st = (rv.get("state") or "").upper()
        if st in ("APPROVED", "CHANGES_REQUESTED", "COMMENTED", "DISMISSED") and login and login not in reviewers:
            reviewers.append(login)
        if st in ("APPROVED", "CHANGES_REQUESTED"):
            states.add(st)
    for login in requested_users:
        if login not in reviewers:
            reviewers.append(login)

    decision = (node.get("reviewDecision") or "").upper()
    if decision == "APPROVED":
        review = "approved"
    elif decision == "CHANGES_REQUESTED":
        review = "changes_requested"
    elif "CHANGES_REQUESTED" in states:
        review = "changes_requested"
    elif "APPROVED" in states:
        review = "approved"
    else:
        review = "pending"
    return review, reviewers, review_requested_me


def _extract_checks(node: dict) -> tuple[str, list[str]]:
    """返回 (checks_state, failed_checks)。checks_state ∈ passing / failing / pending / none。"""
    commit_nodes = (node.get("commits") or {}).get("nodes") or []
    rollup = None
    if commit_nodes and isinstance(commit_nodes[0], dict):
        rollup = (commit_nodes[0].get("commit") or {}).get("statusCheckRollup")
    if not rollup:
        return "none", []

    contexts = (rollup.get("contexts") or {}).get("nodes") or []
    failed: list[str] = []
    has_pending = False
    has_any = False

    for ctx in contexts:
        if not isinstance(ctx, dict):
            continue
        has_any = True
        typename = ctx.get("__typename")
        if typename == "CheckRun" or ("conclusion" in ctx or "status" in ctx):
            name = ctx.get("name") or "unknown"
            status = (ctx.get("status") or "").upper()
            conclusion = (ctx.get("conclusion") or "").upper()
            if conclusion in _FAIL_CONCLUSIONS:
                if name not in failed:
                    failed.append(name)
            elif status in _PENDING_STATUSES or not conclusion:
                has_pending = True
        else:
            name = ctx.get("context") or "unknown"
            state = (ctx.get("state") or "").upper()
            if state in _FAIL_STATES:
                if name not in failed:
                    failed.append(name)
            elif state in _PENDING_STATES:
                has_pending = True

    if failed:
        return "failing", failed
    if has_pending:
        return "pending", []
    rollup_state = (rollup.get("state") or "").upper()
    if rollup_state in _FAIL_STATES:
        return "failing", failed
    if rollup_state in _PENDING_STATES:
        return "pending", []
    if rollup_state == "SUCCESS" or has_any:
        return "passing", []
    return "none", []


def normalize_pr(node: dict, me: str | None = None) -> dict:
    """把 GitHub GraphQL PullRequest 节点规整成约定字段。"""
    author = (node.get("author") or {}).get("login")
    is_me = bool(me and author and author.lower() == me.lower())
    raw_state = (node.get("state") or "").upper()
    state = {"OPEN": "open", "MERGED": "merged", "CLOSED": "closed"}.get(raw_state, raw_state.lower() or "unknown")
    review, reviewers, review_requested_me = _extract_review(node, me)
    checks, failed_checks = _extract_checks(node)
    return {
        "repo": (node.get("repository") or {}).get("nameWithOwner") or "",
        "number": node.get("number"),
        "url": node.get("url") or "",
        "title": node.get("title") or "",
        "branch": node.get("headRefName") or "",
        "base": node.get("baseRefName") or "",
        "state": state,
        "draft": bool(node.get("isDraft")),
        "author": author,
        "is_me": is_me,
        "review": review,
        "reviewers": reviewers,
        "review_requested_me": review_requested_me,
        "checks": checks,
        "failed_checks": failed_checks,
        "created_at": node.get("createdAt"),
        "updated_at": node.get("updatedAt"),
        "merged_at": node.get("mergedAt"),
    }


def _cache_file() -> Path:
    return paths.state_dir() / "cache" / "pr_feed.json"


def _cache_key(ticket: str, repos: list[str], account: str | None) -> str:
    sig = hashlib.sha1(json.dumps({"r": sorted(repos), "a": account or ""}, sort_keys=True).encode()).hexdigest()[:10]
    return f"{ticket}:{sig}"


def _read_cache(now: float, ttl: float) -> dict[str, dict]:
    if ttl <= 0:
        return {}
    f = _cache_file()
    if not f.exists():
        return {}
    try:
        data = json.loads(f.read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return {}
    if not isinstance(data, dict):
        return {}
    return {k: v for k, v in data.items() if isinstance(v, dict) and now - float(v.get("ts", 0)) < ttl}


def _write_cache(entries: dict[str, dict]) -> None:
    f = _cache_file()
    try:
        f.parent.mkdir(parents=True, exist_ok=True)
        tmp = f.with_suffix(".tmp")
        tmp.write_text(json.dumps(entries, ensure_ascii=False), encoding="utf-8")
        replace_file(tmp, f)
    except OSError:
        pass


class GitHubPRClient:
    """通过 `gh` CLI 做只读 GraphQL 查询；不把 token 写进任何文件、日志或异常文本。"""

    def __init__(self, account: str | None = None, repos: list[str] | None = None,
                 timeout: float | None = None, cache_ttl: float | None = None, runner=None):
        settings = load_settings()
        self.account = account if account is not None else settings["account"]
        self.repos = list(repos) if repos is not None else settings["repos"]
        self.timeout = float(timeout) if timeout is not None else settings["timeout"]
        self.cache_ttl = float(cache_ttl) if cache_ttl is not None else settings["cache_ttl"]
        self._runner = runner or subprocess.run
        self._token: str | None = None
        self._resolved_account: str | None = self.account

    def _run_gh(self, args: list[str], env_override: dict[str, str] | None = None) -> str:
        env = None
        if env_override:
            env = {**os.environ, **env_override}
        try:
            proc = self._runner(
                ["gh", *args],
                capture_output=True,
                text=True,
                timeout=self.timeout,
                env=env,
            )
        except FileNotFoundError as e:
            raise GitHubError("gh_not_found", "未找到 gh 命令") from e
        except subprocess.TimeoutExpired as e:
            raise GitHubError("timeout", "gh 请求超时") from e
        except OSError as e:
            raise GitHubError("other", f"gh 执行失败：{type(e).__name__}") from e
        if proc.returncode != 0:
            kind = _classify_gh_error(proc.returncode, proc.stderr or "")
            raise GitHubError(kind, f"gh 返回 {proc.returncode} ({kind})")
        return proc.stdout or ""

    def _auth_env(self) -> dict[str, str] | None:
        """若配置了指定 account，经由 `gh auth token --user <account>` 在内存中取 token 传给 GH_TOKEN。"""
        if not self.account:
            return None
        if self._token is None:
            tok = self._run_gh(["auth", "token", "--user", self.account]).strip()
            if not tok:
                raise GitHubError("auth", "无法获取指定账号的 gh token")
            self._token = tok
        return {"GH_TOKEN": self._token}

    def _graphql(self, query: str) -> dict:
        raw = self._run_gh(["api", "graphql", "-f", f"query={query}"], env_override=self._auth_env())
        try:
            payload = json.loads(raw)
        except ValueError as e:
            raise GitHubError("other", "GitHub GraphQL 返回了非法 JSON") from e
        if not isinstance(payload, dict):
            raise GitHubError("other", "GitHub GraphQL 返回格式异常")
        if payload.get("errors") and not payload.get("data"):
            msg = " ".join(str(err.get("message", "")) for err in payload["errors"] if isinstance(err, dict))
            raise GitHubError(_classify_gh_error(1, msg), "GitHub GraphQL 返回错误")
        return payload.get("data") or {}

    def _query_batch(self, keys: list[str]) -> tuple[dict[str, list[dict]], str | None]:
        repo_q = " ".join(f"repo:{r}" for r in self.repos)
        parts = []
        if not self._resolved_account:
            parts.append("viewer { login }")
        for i, key in enumerate(keys):
            q_head = f"is:pr {repo_q} head:{key}"
            q_title = f"is:pr {repo_q} {key} in:title"
            parts.append(f'h{i}: search(query: {json.dumps(q_head)}, type: ISSUE, first: {DEFAULT_LIMIT_PER_KEY}) {{ nodes {{ {_PR_FRAGMENT} }} }}')
            parts.append(f't{i}: search(query: {json.dumps(q_title)}, type: ISSUE, first: {DEFAULT_LIMIT_PER_KEY}) {{ nodes {{ {_PR_FRAGMENT} }} }}')
        data = self._graphql("query { " + " ".join(parts) + " }")
        me = self._resolved_account or ((data.get("viewer") or {}).get("login") or None)
        if me:
            self._resolved_account = me

        out: dict[str, list[dict]] = {}
        for i, key in enumerate(keys):
            seen: dict[tuple[str, int], dict] = {}
            for alias in (f"h{i}", f"t{i}"):
                nodes = (data.get(alias) or {}).get("nodes") or []
                for node in nodes:
                    if not isinstance(node, dict) or node.get("number") is None:
                        continue
                    branch = node.get("headRefName") or ""
                    title = node.get("title") or ""
                    if not (_matches_ticket(key, branch) or _matches_ticket(key, title)):
                        continue
                    repo = (node.get("repository") or {}).get("nameWithOwner") or ""
                    k = (repo, int(node["number"]))
                    if k not in seen:
                        seen[k] = normalize_pr(node, me=me)
            prs = sorted(seen.values(), key=lambda p: p.get("updated_at") or "", reverse=True)
            out[key] = prs
        return out, me

    def query_tickets(self, keys: list[str], use_cache: bool = True) -> list[dict]:
        """按票号查 PR 状态（与输入同序）。单票格式错误或查询失败只返回 {"key", "error"}，不影响其他票。"""
        if not keys:
            return []
        normalized = [k.strip().upper() for k in keys]
        if not self.repos:
            return [{"key": k, "error": "no_repos_configured"} for k in normalized]

        results: dict[str, dict] = {}
        to_fetch: list[str] = []
        now = time.time()
        cache = _read_cache(now, self.cache_ttl) if use_cache else {}

        for key in normalized:
            if key in results:
                continue
            if not TICKET_RE.match(key):
                results[key] = {"key": key, "error": "invalid_key"}
                continue
            ck = _cache_key(key, self.repos, self.account)
            if use_cache and ck in cache and isinstance(cache[ck].get("prs"), list):
                results[key] = {"key": key, "prs": cache[ck]["prs"]}
            elif key not in to_fetch:
                to_fetch.append(key)

        cache_dirty = False
        for start in range(0, len(to_fetch), BATCH_SIZE):
            batch = to_fetch[start:start + BATCH_SIZE]
            try:
                fetched, _ = self._query_batch(batch)
                for key in batch:
                    prs = fetched.get(key, [])
                    results[key] = {"key": key, "prs": prs}
                    if use_cache and self.cache_ttl > 0:
                        cache[_cache_key(key, self.repos, self.account)] = {"ts": now, "prs": prs}
                        cache_dirty = True
            except GitHubError as e:
                if e.kind in ("auth", "gh_not_found", "rate_limit", "timeout", "network") or len(batch) == 1:
                    for key in batch:
                        results[key] = {"key": key, "error": e.kind}
                else:
                    # 批量报错且非全局故障时逐票回退，避免一张怪票连累同批其他票
                    for key in batch:
                        try:
                            single, _ = self._query_batch([key])
                            prs = single.get(key, [])
                            results[key] = {"key": key, "prs": prs}
                            if use_cache and self.cache_ttl > 0:
                                cache[_cache_key(key, self.repos, self.account)] = {"ts": now, "prs": prs}
                                cache_dirty = True
                        except GitHubError as e2:
                            results[key] = {"key": key, "error": e2.kind}

        if cache_dirty:
            _write_cache(cache)

        return [results[k] for k in normalized]
