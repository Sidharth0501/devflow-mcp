"""Stage 1 tests: scaffold, validation, config security, and list_open_pull_requests."""

from __future__ import annotations

from datetime import datetime, timedelta, timezone
from pathlib import Path

import httpx
import pytest

from devflow.config import Settings
from devflow.github_client import GitHubClient
from devflow.server import mcp
from devflow.tools.github_tools import fetch_open_pull_requests
from devflow.utils import resolve_safe_path, truncate_text, validate_repo


def test_server_name_and_tool_registered() -> None:
    """FastMCP server is named 'devflow' and registers list_open_pull_requests."""
    assert mcp.name == "devflow"
    tool_names = [tool.name for tool in mcp._tool_manager.list_tools()]
    assert "list_open_pull_requests" in tool_names


def test_settings_hides_github_token_in_repr() -> None:
    """GITHUB_TOKEN must never appear in repr(Settings)."""
    settings = Settings(github_token="ghp_super_secret_token_123")
    assert "ghp_super_secret_token_123" not in repr(settings)


@pytest.mark.parametrize(
    "repo,expected",
    [
        ("octocat/hello-world", ("octocat", "hello-world")),
        ("modelcontextprotocol/python-sdk", ("modelcontextprotocol", "python-sdk")),
        ("my.org/my_repo.v2", ("my.org", "my_repo.v2")),
    ],
)
def test_validate_repo_valid(repo: str, expected: tuple[str, str]) -> None:
    assert validate_repo(repo) == expected


@pytest.mark.parametrize(
    "bad_repo",
    [
        "",
        "noslash",
        "a/b/c",
        "../secret",
        "owner/../other",
        "owner/name ",
        " owner/name",
        "owner/.",
        "owner/..",
    ],
)
def test_validate_repo_invalid(bad_repo: str) -> None:
    with pytest.raises(ValueError):
        validate_repo(bad_repo)


def test_resolve_safe_path_blocks_traversal(tmp_path: Path) -> None:
    inside = tmp_path / "src"
    inside.mkdir()
    assert resolve_safe_path("src", base_dir=tmp_path) == inside.resolve()

    with pytest.raises(ValueError, match="outside the allowed base directory"):
        resolve_safe_path("../outside", base_dir=tmp_path)


def test_truncate_text() -> None:
    text = "a" * 50
    truncated = truncate_text(text, max_chars=10)
    assert truncated.startswith("a" * 10)
    assert "[truncated 40 chars]" in truncated


@pytest.mark.asyncio
async def test_list_open_pull_requests_success() -> None:
    now = datetime.now(timezone.utc)
    three_days_ago = (now - timedelta(days=3, hours=2)).isoformat().replace("+00:00", "Z")
    today = now.isoformat().replace("+00:00", "Z")

    def handler(request: httpx.Request) -> httpx.Response:
        assert request.url.path == "/repos/octocat/hello-world/pulls"
        assert request.headers["Authorization"] == "Bearer test-token"
        return httpx.Response(
            200,
            json=[
                {
                    "number": 42,
                    "title": "Add async caching",
                    "user": {"login": "alice"},
                    "created_at": three_days_ago,
                },
                {
                    "number": 43,
                    "title": "Fix typo",
                    "user": {"login": "bob"},
                    "created_at": today,
                },
            ],
        )

    transport = httpx.MockTransport(handler)
    settings = Settings(github_token="test-token")
    async with httpx.AsyncClient(transport=transport) as http_client:
        gh_client = GitHubClient(settings=settings, http_client=http_client)
        result = await fetch_open_pull_requests(
            "octocat/hello-world", limit=5, github_client=gh_client
        )

    assert result["repo"] == "octocat/hello-world"
    assert result["count"] == 2
    assert result["pull_requests"] == [
        {"number": 42, "title": "Add async caching", "author": "alice", "age_days": 3},
        {"number": 43, "title": "Fix typo", "author": "bob", "age_days": 0},
    ]


@pytest.mark.asyncio
async def test_list_open_pull_requests_invalid_repo_returns_structured_error() -> None:
    result = await fetch_open_pull_requests("invalid/repo/path")
    assert "error" in result
    assert result["error"]["code"] == "invalid_repo"
