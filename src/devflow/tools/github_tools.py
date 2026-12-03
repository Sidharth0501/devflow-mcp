"""Read-only GitHub workflow tools."""

from __future__ import annotations

import logging
from typing import Any

from mcp.server.fastmcp import FastMCP

from devflow.github_client import (
    GitHubClient,
    GitHubClientError,
    get_shared_github_client,
)
from devflow.models import OpenPullRequestsResponse, PullRequestSummary
from devflow.utils import days_since, format_error, validate_repo

logger = logging.getLogger("devflow.github_tools")


async def fetch_open_pull_requests(
    repo: str,
    limit: int = 10,
    *,
    github_client: GitHubClient | None = None,
) -> dict[str, Any]:
    """Fetch open pull requests for *repo* ('owner/name') using GitHubClient.

    Returns a dictionary containing PR number, title, author, and age in days,
    or a structured error dictionary on validation or GitHub API failure.
    """
    try:
        owner, name = validate_repo(repo)
    except ValueError as exc:
        return format_error("invalid_repo", str(exc))

    if not isinstance(limit, int) or isinstance(limit, bool) or not (1 <= limit <= 100):
        return format_error(
            "invalid_limit",
            "Parameter 'limit' must be an integer between 1 and 100.",
        )

    client = github_client or get_shared_github_client()
    path = f"/repos/{owner}/{name}/pulls"
    params = {
        "state": "open",
        "per_page": limit,
        "sort": "created",
        "direction": "desc",
    }

    try:
        raw_prs = await client.get_json(path, params=params)
    except GitHubClientError as exc:
        return format_error(exc.code, exc.message)
    except Exception as exc:
        logger.error("Unexpected error listing PRs for %s/%s: %s", owner, name, type(exc).__name__)
        return format_error(
            "internal_error",
            "An unexpected error occurred while fetching pull requests.",
        )

    summaries = [
        PullRequestSummary(
            number=int(pr["number"]),
            title=str(pr.get("title", "")),
            author=str((pr.get("user") or {}).get("login", "unknown")),
            age_days=days_since(str(pr["created_at"])),
        )
        for pr in raw_prs[:limit]
    ]

    result = OpenPullRequestsResponse(
        repo=f"{owner}/{name}",
        count=len(summaries),
        pull_requests=summaries,
    )
    return result.model_dump()


def register_github_tools(mcp: FastMCP) -> None:
    """Register GitHub tools on the FastMCP server instance."""

    @mcp.tool()
    async def list_open_pull_requests(repo: str, limit: int = 10) -> dict[str, Any]:
        """List open pull requests for a GitHub repository.

        Args:
            repo: Repository in 'owner/name' format (e.g. 'modelcontextprotocol/python-sdk').
            limit: Maximum number of open PRs to return (1-100, default 10).
        """
        return await fetch_open_pull_requests(repo=repo, limit=limit)
