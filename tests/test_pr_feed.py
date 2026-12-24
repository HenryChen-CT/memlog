import json
import subprocess
import time

from memlog import feed, paths
from memlog.cli import main
from memlog.pr_client import GitHubPRClient, _cache_file


def _write_github_config(repos, account="rowan-dev", cache_ttl=120, timeout=15):
    paths.home().mkdir(parents=True, exist_ok=True)
    (paths.home() / "config.toml").write_text(
        "[github]\n"
        f"account = {json.dumps(account)}\n"
        f"repos = {json.dumps(repos)}\n"
        f"cache_ttl = {cache_ttl}\n"
        f"timeout = {timeout}\n"
    , encoding="utf-8")


def _pr_node(
    *,
    repo="acme/core-api",
    number=101,
    title="feat: PRJ-101 add cache",
    branch="PRJ-101",
    base="main",
    state="OPEN",
    draft=False,
    author="rowan-dev",
    review_decision=None,
    review_requests=(),
    latest_reviews=(),
    rollup_state="SUCCESS",
    contexts=(),
    created_at="2026-12-10T01:00:00Z",
    updated_at="2026-12-10T02:00:00Z",
    merged_at=None,
):
    return {
        "repository": {"nameWithOwner": repo},
        "number": number,
        "url": f"https://github.com/{repo}/pull/{number}",
        "title": title,
        "headRefName": branch,
        "baseRefName": base,
        "state": state,
        "isDraft": draft,
        "author": {"login": author} if author else None,
        "reviewDecision": review_decision,
        "reviewRequests": {"nodes": [{"requestedReviewer": r} for r in review_requests]},
        "latestReviews": {"nodes": [{"author": {"login": a}, "state": s} for a, s in latest_reviews]},
        "commits": {
            "nodes": [
                {
                    "commit": {
                        "statusCheckRollup": None
                        if rollup_state is None and not contexts
                        else {"state": rollup_state, "contexts": {"nodes": list(contexts)}}
                    }
                }
            ]
        },
        "createdAt": created_at,
        "updatedAt": updated_at,
        "mergedAt": merged_at,
    }


def _fake_runner(graphql_payload, *, token="gho_FAKE_SECRET_TOKEN_XYZ", fail_on=None):
    calls = []

    def runner(cmd, capture_output=True, text=True, timeout=None, env=None):
        calls.append({"cmd": cmd, "timeout": timeout, "env": env})
        if cmd[:3] == ["gh", "auth", "token"]:
            return subprocess.CompletedProcess(cmd, 0, stdout=f"{token}\n", stderr="")
        if callable(fail_on):
            res = fail_on(cmd, calls)
            if res is not None:
                return res
        data = graphql_payload(cmd, calls) if callable(graphql_payload) else graphql_payload
        return subprocess.CompletedProcess(cmd, 0, stdout=json.dumps(data), stderr="")

    return runner, calls


def test_multi_pr_merged_failing_checks_review_requested_and_empty(memlog_env):
    _write_github_config(["acme/core-api", "acme/ops-deploy"], account="rowan-dev")

    pr_open_fail = _pr_node(
        repo="acme/core-api",
        number=42,
        title="PRJ-101: fix cache invalidation",
        branch="PRJ-101",
        base="main",
        state="OPEN",
        draft=False,
        author="alex-dev",
        review_decision="CHANGES_REQUESTED",
        review_requests=[{"login": "rowan-dev"}, {"slug": "acme/backend"}],
        latest_reviews=[("sam-dev", "CHANGES_REQUESTED"), ("rowan-dev", "COMMENTED")],
        rollup_state="FAILURE",
        contexts=[
            {"__typename": "CheckRun", "name": "unit-tests", "status": "COMPLETED", "conclusion": "FAILURE"},
            {"__typename": "CheckRun", "name": "lint", "status": "COMPLETED", "conclusion": "SUCCESS"},
            {"__typename": "StatusContext", "context": "deploy/preview", "state": "ERROR"},
        ],
        updated_at="2026-12-12T10:00:00Z",
    )
    pr_merged = _pr_node(
        repo="acme/ops-deploy",
        number=9,
        title="deploy PRJ-101 config",
        branch="PRJ-101-ops",
        base="main",
        state="MERGED",
        draft=False,
        author="rowan-dev",
        review_decision="APPROVED",
        latest_reviews=[("alex-dev", "APPROVED")],
        rollup_state="SUCCESS",
        contexts=[{"__typename": "CheckRun", "name": "ci", "status": "COMPLETED", "conclusion": "SUCCESS"}],
        updated_at="2026-12-11T09:00:00Z",
        merged_at="2026-12-11T09:00:00Z",
    )
    # 误匹配噪声（PRJ-1010 不应命中 PRJ-101）
    pr_noise = _pr_node(repo="acme/core-api", number=99, title="PRJ-1010 unrelated", branch="PRJ-1010")

    payload = {
        "data": {
            "h0": {"nodes": [pr_open_fail, pr_merged, pr_noise]},
            "t0": {"nodes": [pr_open_fail]},  # 重复命中，应去重
            "h1": {"nodes": []},
            "t1": {"nodes": []},
        }
    }
    runner, calls = _fake_runner(payload)
    client = GitHubPRClient(runner=runner)

    out = feed.prs(["prj-101", "PRJ-102"], client=client)
    assert [r["key"] for r in out] == ["PRJ-101", "PRJ-102"]

    # PRJ-101: 一票多 PR，按 updated_at 倒序，已去重，噪声已过滤
    prs_101 = out[0]["prs"]
    assert [p["number"] for p in prs_101] == [42, 9]

    p0 = prs_101[0]
    assert p0["repo"] == "acme/core-api"
    assert p0["state"] == "open" and p0["draft"] is False
    assert p0["author"] == "alex-dev" and p0["is_me"] is False
    assert p0["review"] == "changes_requested"
    assert p0["review_requested_me"] is True
    assert p0["reviewers"] == ["sam-dev", "rowan-dev"]
    assert p0["checks"] == "failing"
    assert p0["failed_checks"] == ["unit-tests", "deploy/preview"]

    p1 = prs_101[1]
    assert p1["repo"] == "acme/ops-deploy"
    assert p1["state"] == "merged" and p1["merged_at"] == "2026-12-11T09:00:00Z"
    assert p1["is_me"] is True
    assert p1["review"] == "approved" and p1["review_requested_me"] is False
    assert p1["checks"] == "passing" and p1["failed_checks"] == []

    # PRJ-102: 没有 PR
    assert out[1] == {"key": "PRJ-102", "prs": []}

    # token 通过 GH_TOKEN 环境变量传入，且不落缓存文件和输出
    gql_call = [c for c in calls if c["cmd"][:3] == ["gh", "api", "graphql"]][0]
    assert gql_call["env"]["GH_TOKEN"] == "gho_FAKE_SECRET_TOKEN_XYZ"
    assert "gho_FAKE_SECRET_TOKEN_XYZ" not in json.dumps(out)
    assert "gho_FAKE_SECRET_TOKEN_XYZ" not in _cache_file().read_text(encoding="utf-8")


def test_checks_pending_and_none(memlog_env):
    _write_github_config(["acme/core-api"], account="rowan-dev")
    pr_pending = _pr_node(
        number=51,
        title="PRJ-201 wip",
        branch="PRJ-201",
        draft=True,
        rollup_state="PENDING",
        contexts=[{"__typename": "CheckRun", "name": "build", "status": "IN_PROGRESS", "conclusion": None}],
    )
    pr_none = _pr_node(
        number=52,
        title="PRJ-202 docs",
        branch="PRJ-202",
        rollup_state=None,
        contexts=[],
    )
    payload = {
        "data": {
            "h0": {"nodes": [pr_pending]},
            "t0": {"nodes": []},
            "h1": {"nodes": [pr_none]},
            "t1": {"nodes": []},
        }
    }
    runner, _ = _fake_runner(payload)
    out = feed.prs(["PRJ-201", "PRJ-202"], client=GitHubPRClient(runner=runner))
    assert out[0]["prs"][0]["checks"] == "pending" and out[0]["prs"][0]["draft"] is True
    assert out[1]["prs"][0]["checks"] == "none" and out[1]["prs"][0]["failed_checks"] == []


def test_invalid_key_isolated_from_valid_tickets(memlog_env):
    _write_github_config(["acme/core-api"], account="rowan-dev")
    pr_ok = _pr_node(number=7, title="PRJ-301 ok", branch="PRJ-301")
    runner, _ = _fake_runner({"data": {"h0": {"nodes": [pr_ok]}, "t0": {"nodes": []}}})
    out = feed.prs(["not-a-ticket", "PRJ-301"], client=GitHubPRClient(runner=runner))
    assert out[0] == {"key": "NOT-A-TICKET", "error": "invalid_key"}
    assert out[1]["key"] == "PRJ-301" and len(out[1]["prs"]) == 1


def test_timeout_and_network_errors(memlog_env):
    _write_github_config(["acme/core-api"], account="rowan-dev", timeout=3)

    def raise_timeout(cmd, calls):
        raise subprocess.TimeoutExpired(cmd=cmd, timeout=3)

    runner, calls = _fake_runner({}, fail_on=raise_timeout)
    out = feed.prs(["PRJ-401", "PRJ-402"], client=GitHubPRClient(runner=runner))
    assert out == [{"key": "PRJ-401", "error": "timeout"}, {"key": "PRJ-402", "error": "timeout"}]
    gql_call = [c for c in calls if c["cmd"][:3] == ["gh", "api", "graphql"]][0]
    assert gql_call["timeout"] == 3.0

    def fail_net(cmd, calls):
        return subprocess.CompletedProcess(cmd, 1, stdout="", stderr="dial tcp: lookup api.github.com: no such host")

    runner2, _ = _fake_runner({}, fail_on=fail_net)
    out2 = feed.prs(["PRJ-401"], client=GitHubPRClient(runner=runner2))
    assert out2 == [{"key": "PRJ-401", "error": "network"}]


def test_cache_hit_and_no_cache_flag(memlog_env):
    _write_github_config(["acme/core-api"], account="rowan-dev", cache_ttl=120)
    pr_ok = _pr_node(number=12, title="PRJ-501 cached", branch="PRJ-501")
    runner, calls = _fake_runner({"data": {"h0": {"nodes": [pr_ok]}, "t0": {"nodes": []}}})

    out1 = feed.prs(["PRJ-501"], client=GitHubPRClient(runner=runner))
    assert len(out1[0]["prs"]) == 1
    gql_count_1 = sum(1 for c in calls if c["cmd"][:3] == ["gh", "api", "graphql"])
    assert gql_count_1 == 1

    # 短时间内重复查命中缓存，不再打 GitHub
    out2 = feed.prs(["PRJ-501"], client=GitHubPRClient(runner=runner))
    assert out2 == out1
    gql_count_2 = sum(1 for c in calls if c["cmd"][:3] == ["gh", "api", "graphql"])
    assert gql_count_2 == 1

    # no_cache=True 绕过缓存
    out3 = feed.prs(["PRJ-501"], client=GitHubPRClient(runner=runner), no_cache=True)
    assert out3 == out1
    gql_count_3 = sum(1 for c in calls if c["cmd"][:3] == ["gh", "api", "graphql"])
    assert gql_count_3 == 2


def test_no_repos_configured_returns_explicit_error(memlog_env):
    _write_github_config([], account="rowan-dev")
    out = feed.prs(["PRJ-601"])
    assert out == [{"key": "PRJ-601", "error": "no_repos_configured"}]


def test_cli_pr_command(memlog_env, monkeypatch, capsys):
    _write_github_config(["acme/core-api"], account="rowan-dev")
    pr_ok = _pr_node(number=88, title="PRJ-701 cli", branch="PRJ-701")
    runner, _ = _fake_runner({"data": {"h0": {"nodes": [pr_ok]}, "t0": {"nodes": []}}})
    monkeypatch.setattr(subprocess, "run", runner)

    assert main(["pr", "PRJ-701", "BAD", "--json"]) == 0
    got = json.loads(capsys.readouterr().out)
    assert got[0]["key"] == "PRJ-701" and got[0]["prs"][0]["number"] == 88
    assert got[1] == {"key": "BAD", "error": "invalid_key"}
