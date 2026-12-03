"""Stage 3 tests: summarize_pull_request, generate_changelog, get_repo_health."""

from __future__ import annotations

from datetime import datetime, timedelta, timezone

import httpx
import pytest

from devflow.config import Settings
from devflow.github_client import GitHubClient
from devflow.server import mcp
from devflow.tools.github_tools import (
    build_changelog,
    fetch_pull_request_summary,
    fetch_repo_health,
)


def test_stage3_tools_registered_on_server() -> None:
    tool_names = {tool.name for tool in mcp._tool_manager.list_tools()}
    assert {
        "list_open_pull_requests",
        "summarize_pull_request",
        "generate_changelog",
        "get_repo_health",
    }.issubset(tool_names)


@pytest.mark.asyncio
async def test_summarize_pull_request_triggers_all_risk_flags() -> None:
    def handler(request: httpx.Request) -> httpx.Response:
        if request.url.path == "/repos/acme/app/pulls/12":
            return httpx.Response(
                200,
                json={
                    "number": 12,
                    "title": "Update auth middleware and workflow",
                    "user": {"login": "alice"},
                    "state": "open",
                    "additions": 480,
                    "deletions": 60,
                    "changed_files": 2,
                },
            )
        if request.url.path == "/repos/acme/app/pulls/12/files":
            return httpx.Response(
                200,
                json=[
                    {
                        "filename": "src/auth_handler.py",
                        "status": "modified",
                        "additions": 450,
                        "deletions": 50,
                    },
                    {
                        "filename": ".github/workflows/deploy.yml",
                        "status": "modified",
                        "additions": 30,
                        "deletions": 10,
                    },
                ],
            )
        return httpx.Response(404)

    async with httpx.AsyncClient(transport=httpx.MockTransport(handler)) as http_client:
        client = GitHubClient(Settings(), http_client=http_client)
        result = await fetch_pull_request_summary("acme/app", 12, github_client=client)

    assert result["pr_number"] == 12
    assert result["author"] == "alice"
    assert result["files_changed"] == 2
    assert result["additions"] == 480
    assert result["deletions"] == 60
    assert set(result["risk_flags"]) == {
        "large_diff",
        "touches_config_or_security",
        "no_tests_changed",
    }


@pytest.mark.asyncio
async def test_summarize_pull_request_clean_with_tests() -> None:
    def handler(request: httpx.Request) -> httpx.Response:
        if request.url.path == "/repos/acme/app/pulls/7":
            return httpx.Response(
                200,
                json={
                    "number": 7,
                    "title": "Refactor helper",
                    "user": {"login": "bob"},
                    "state": "closed",
                    "additions": 20,
                    "deletions": 10,
                    "changed_files": 2,
                },
            )
        if request.url.path == "/repos/acme/app/pulls/7/files":
            return httpx.Response(
                200,
                json=[
                    {"filename": "src/math_utils.py", "status": "modified", "additions": 10, "deletions": 5},
                    {"filename": "tests/test_math_utils.py", "status": "modified", "additions": 10, "deletions": 5},
                ],
            )
        return httpx.Response(404)

    async with httpx.AsyncClient(transport=httpx.MockTransport(handler)) as http_client:
        client = GitHubClient(Settings(), http_client=http_client)
        result = await fetch_pull_request_summary("acme/app", 7, github_client=client)

    assert result["risk_flags"] == []


@pytest.mark.asyncio
async def test_summarize_pull_request_validation_error() -> None:
    result = await fetch_pull_request_summary("acme/app", 0)
    assert result["error"]["code"] == "validation_error"


@pytest.mark.asyncio
async def test_generate_changelog_groups_conventional_commits() -> None:
    def handler(request: httpx.Request) -> httpx.Response:
        assert request.url.path == "/repos/acme/app/compare/v1.0.0...v1.1.0"
        return httpx.Response(
            200,
            json={
                "commits": [
                    {
                        "sha": "1111111abcdef",
                        "author": {"login": "alice"},
                        "commit": {"message": "feat(cli): add http transport flag\n\nLonger body"},
                    },
                    {
                        "sha": "2222222abcdef",
                        "author": {"login": "bob"},
                        "commit": {"message": "fix: handle 404 responses cleanly"},
                    },
                    {
                        "sha": "3333333abcdef",
                        "author": None,
                        "commit": {"message": "chore: bump dependencies", "author": {"name": "Carol"}},
                    },
                    {
                        "sha": "4444444abcdef",
                        "author": {"login": "dave"},
                        "commit": {"message": "Update README badges"},
                    },
                ]
            },
        )

    async with httpx.AsyncClient(transport=httpx.MockTransport(handler)) as http_client:
        client = GitHubClient(Settings(), http_client=http_client)
        result = await build_changelog("acme/app", "v1.0.0", "v1.1.0", github_client=client)

    assert result["total_commits"] == 4
    assert len(result["features"]) == 1
    assert result["features"][0] == {
        "sha": "1111111",
        "message": "feat(cli): add http transport flag",
        "author": "alice",
    }
    assert len(result["fixes"]) == 1
    assert result["fixes"][0]["sha"] == "2222222"
    assert len(result["chores"]) == 2
    assert result["chores"][0]["author"] == "Carol"


@pytest.mark.asyncio
async def test_generate_changelog_rejects_bad_tag() -> None:
    result = await build_changelog("acme/app", "v1.0..v2.0", "v2.0")
    assert result["error"]["code"] == "validation_error"


@pytest.mark.asyncio
async def test_get_repo_health_computes_metrics_and_score() -> None:
    now = datetime.now(timezone.utc)
    recent_iso = (now - timedelta(days=5)).isoformat().replace("+00:00", "Z")
    stale_iso = (now - timedelta(days=45)).isoformat().replace("+00:00", "Z")

    def handler(request: httpx.Request) -> httpx.Response:
        path = request.url.path
        if path == "/repos/acme/app":
            return httpx.Response(200, json={"open_issues_count": 12, "pushed_at": recent_iso})
        if path == "/repos/acme/app/pulls":
            return httpx.Response(
                200,
                json=[
                    {"number": 1, "created_at": stale_iso, "updated_at": stale_iso},
                    {"number": 2, "created_at": recent_iso, "updated_at": recent_iso},
                ],
            )
        if path == "/repos/acme/app/commits":
            return httpx.Response(
                200,
                json=[{"commit": {"committer": {"date": recent_iso}}}],
            )
        if path == "/repos/acme/app/contributors":
            return httpx.Response(200, json=[{"login": "a"}, {"login": "b"}, {"login": "c"}])
        return httpx.Response(404)

    async with httpx.AsyncClient(transport=httpx.MockTransport(handler)) as http_client:
        client = GitHubClient(Settings(), http_client=http_client)
        result = await fetch_repo_health("acme/app", github_client=client)

    assert result["repo"] == "acme/app"
    assert result["open_issues"] == 12
    assert result["open_prs"] == 2
    assert result["stale_prs"] == 1
    assert result["last_commit_date"] == recent_iso
    assert result["contributor_count"] == 3
    # 100 - 5 (1 stale PR) - 1 (12 open issues // 10) = 94
    assert result["health_score"] == 94


@pytest.mark.asyncio
async def test_get_repo_health_not_found() -> None:
    def handler(_: httpx.Request) -> httpx.Response:
        return httpx.Response(404)

    async with httpx.AsyncClient(transport=httpx.MockTransport(handler)) as http_client:
        client = GitHubClient(Settings(), http_client=http_client)
        result = await fetch_repo_health("acme/missing", github_client=client)

    assert result["error"]["code"] == "not_found"
