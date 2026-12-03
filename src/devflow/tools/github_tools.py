"""Read-only GitHub workflow tools."""

from __future__ import annotations

import logging
from typing import Any

import httpx
from mcp.server.fastmcp import FastMCP

from devflow.config import Settings, get_settings
from devflow.models import OpenPullRequestsResponse, PullRequestSummary
from devflow.utils import days_since, format_error, validate_repo

logger = logging.getLogger("devflow.github_tools")


async def fetch_open_pull_requests(
    repo: str,
    limit: int = 10,
    *,
    settings: Settings | None = None,
    http_client: httpx.AsyncClient | None = None,
) -> dict[str, Any]:
    """Fetch open pull requests for *repo* ('owner/name') from the GitHub REST API.

    Returns a dictionary containing PR number, title, author, and age in days,
    or a structured error dictionary on validation or HTTP failure.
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

    cfg = settings or get_settings()
    headers = {
        "Accept": "application/vnd.github+json",
        "X-GitHub-Api-Version": "2022-11-28",
        "User-Agent": "devflow-mcp/0.1.0",
    }
    if cfg.github_token:
        headers["Authorization"] = f"Bearer {cfg.github_token}"

    url = f"{cfg.github_api_base}/repos/{owner}/{name}/pulls"
    params = {
        "state": "open",
        "per_page": limit,
        "sort": "created",
        "direction": "desc",
    }

    try:
        if http_client is not None:
            response = await http_client.get(url, headers=headers, params=params)
        else:
            async with httpx.AsyncClient(timeout=15.0) as client:
                response = await client.get(url, headers=headers, params=params)
        response.raise_for_status()
        raw_prs = response.json()
    except httpx.HTTPStatusError as exc:
        status = exc.response.status_code
        if status == 404:
            return format_error("not_found", f"Repository '{owner}/{name}' was not found.")
        if status == 401:
            return format_error(
                "unauthorized",
                "GitHub authentication failed. Check that GITHUB_TOKEN is valid.",
            )
        return format_error(
            "github_http_error",
            f"GitHub API returned HTTP {status} for '{owner}/{name}'.",
        )
    except httpx.RequestError as exc:
        logger.warning("GitHub network error for %s/%s: %s", owner, name, type(exc).__name__)
        return format_error(
            "network_error",
            f"Unable to reach GitHub API: {type(exc).__name__}.",
        )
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
