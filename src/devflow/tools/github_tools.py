"""Read-only GitHub workflow tools."""

from __future__ import annotations

import asyncio
import logging
import re
from typing import Any
from urllib.parse import quote

from mcp.server.fastmcp import FastMCP
from pydantic import ValidationError

from devflow.github_client import (
    GitHubClient,
    GitHubClientError,
    get_shared_github_client,
)
from devflow.models import (
    ChangelogEntry,
    ChangelogResponse,
    GenerateChangelogInput,
    GetRepoHealthInput,
    ListOpenPullRequestsInput,
    OpenPullRequestsResponse,
    PullRequestFileChange,
    PullRequestSummary,
    PullRequestSummaryDetail,
    RepoHealthResponse,
    SummarizePullRequestInput,
)
from devflow.utils import days_since, format_error

logger = logging.getLogger("devflow.github_tools")

# Thresholds and patterns used for PR risk assessment.
_LARGE_DIFF_LINES = 500
_LARGE_DIFF_FILES = 20
_STALE_PR_DAYS = 30

_CONFIG_OR_SECURITY_RE = re.compile(
    r"(^|/)(?:\.env.*|dockerfile|docker-compose.*|pyproject\.toml|package\.json|"
    r"requirements.*\.txt|security.*|auth.*|permissions?.*)|"
    r"\.(?:ya?ml|toml|ini|cfg|pem|key)$|"
    r"(?:^|/)\.github/workflows/",
    re.IGNORECASE,
)

_TEST_FILE_RE = re.compile(
    r"(?:^|/)(?:tests?|__tests__|spec)(?:/|$)|"
    r"(?:^|/)test_[^/]+\.py$|"
    r"_test\.(?:py|go|ts|js)$|"
    r"\.(?:test|spec)\.(?:ts|tsx|js|jsx)$",
    re.IGNORECASE,
)

_CONVENTIONAL_PREFIX_RE = re.compile(r"^(feat|fix)(?:\([^)]+\))?!?:\s*(.+)$", re.IGNORECASE)


def _validation_error_response(exc: ValidationError) -> dict[str, Any]:
    """Convert a Pydantic ValidationError into a clean structured tool error."""
    first = exc.errors()[0]
    field = ".".join(str(part) for part in first.get("loc", ()))
    msg = first.get("msg", "Invalid input parameter.")
    detail = f"{field}: {msg}" if field else msg
    code = f"invalid_{field}" if field in {"repo", "limit"} else "validation_error"
    return format_error(code, detail)


def _compute_pr_risk_flags(
    additions: int,
    deletions: int,
    changed_files_count: int,
    filenames: list[str],
) -> list[str]:
    """Identify review risk flags for a pull request."""
    flags: list[str] = []
    if (additions + deletions) >= _LARGE_DIFF_LINES or changed_files_count >= _LARGE_DIFF_FILES:
        flags.append("large_diff")
    if any(_CONFIG_OR_SECURITY_RE.search(name) for name in filenames):
        flags.append("touches_config_or_security")
    if filenames and not any(_TEST_FILE_RE.search(name) for name in filenames):
        flags.append("no_tests_changed")
    return flags


def _compute_health_score(
    open_issues: int,
    stale_prs: int,
    last_commit_age_days: int | None,
    contributor_count: int,
) -> tuple[int, list[str]]:
    """Compute a simple 0-100 repository health score with human-readable notes."""
    score = 100
    notes: list[str] = []

    if last_commit_age_days is None:
        score -= 20
        notes.append("No recent commit timestamp found (-20)")
    elif last_commit_age_days > 90:
        score -= 25
        notes.append(f"Last commit was {last_commit_age_days} days ago (-25)")
    elif last_commit_age_days > 30:
        score -= 10
        notes.append(f"Last commit was {last_commit_age_days} days ago (-10)")

    if stale_prs > 0:
        penalty = min(30, stale_prs * 5)
        score -= penalty
        notes.append(f"{stale_prs} stale open PR(s) >= {_STALE_PR_DAYS}d old (-{penalty})")

    if open_issues >= 10:
        penalty = min(20, open_issues // 10)
        score -= penalty
        notes.append(f"{open_issues} open issues (-{penalty})")

    if contributor_count <= 1:
        score -= 15
        notes.append("Low contributor bus factor: <= 1 contributor (-15)")
    elif contributor_count == 2:
        score -= 5
        notes.append("Small contributor base: 2 contributors (-5)")

    return max(0, min(100, score)), notes


async def fetch_open_pull_requests(
    repo: str,
    limit: int = 10,
    *,
    github_client: GitHubClient | None = None,
) -> dict[str, Any]:
    """Fetch open pull requests for *repo* ('owner/name') using GitHubClient."""
    try:
        validated = ListOpenPullRequestsInput(repo=repo, limit=limit)
    except ValidationError as exc:
        return _validation_error_response(exc)

    client = github_client or get_shared_github_client()
    path = f"/repos/{validated.repo}/pulls"
    params = {
        "state": "open",
        "per_page": validated.limit,
        "sort": "created",
        "direction": "desc",
    }

    try:
        raw_prs = await client.get_json(path, params=params)
    except GitHubClientError as exc:
        return format_error(exc.code, exc.message)
    except Exception as exc:
        logger.error("Unexpected error listing PRs for %s: %s", validated.repo, type(exc).__name__)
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
        for pr in raw_prs[: validated.limit]
    ]

    result = OpenPullRequestsResponse(
        repo=validated.repo,
        count=len(summaries),
        pull_requests=summaries,
    )
    return result.model_dump()


async def fetch_pull_request_summary(
    repo: str,
    pr_number: int,
    *,
    github_client: GitHubClient | None = None,
) -> dict[str, Any]:
    """Summarize a pull request including diff stats, changed files, and risk flags."""
    try:
        validated = SummarizePullRequestInput(repo=repo, pr_number=pr_number)
    except ValidationError as exc:
        return _validation_error_response(exc)

    client = github_client or get_shared_github_client()
    pr_path = f"/repos/{validated.repo}/pulls/{validated.pr_number}"
    files_path = f"{pr_path}/files"

    try:
        pr_data, raw_files = await asyncio.gather(
            client.get_json(pr_path),
            client.get_json(files_path, params={"per_page": 100}),
        )
    except GitHubClientError as exc:
        return format_error(exc.code, exc.message)
    except Exception as exc:
        logger.error(
            "Unexpected error summarizing PR #%s for %s: %s",
            validated.pr_number,
            validated.repo,
            type(exc).__name__,
        )
        return format_error(
            "internal_error",
            "An unexpected error occurred while summarizing the pull request.",
        )

    file_changes = [
        PullRequestFileChange(
            filename=str(item.get("filename", "")),
            status=str(item.get("status", "modified")),
            additions=int(item.get("additions", 0)),
            deletions=int(item.get("deletions", 0)),
        )
        for item in raw_files
    ]
    filenames = [f.filename for f in file_changes]
    additions = int(pr_data.get("additions", sum(f.additions for f in file_changes)))
    deletions = int(pr_data.get("deletions", sum(f.deletions for f in file_changes)))
    changed_files_count = int(pr_data.get("changed_files", len(file_changes)))

    risk_flags = _compute_pr_risk_flags(
        additions=additions,
        deletions=deletions,
        changed_files_count=changed_files_count,
        filenames=filenames,
    )

    detail = PullRequestSummaryDetail(
        repo=validated.repo,
        pr_number=validated.pr_number,
        title=str(pr_data.get("title", "")),
        author=str((pr_data.get("user") or {}).get("login", "unknown")),
        state=str(pr_data.get("state", "unknown")),
        files_changed=changed_files_count,
        additions=additions,
        deletions=deletions,
        risk_flags=risk_flags,
        files=file_changes[:50],
    )
    return detail.model_dump()


async def build_changelog(
    repo: str,
    from_tag: str,
    to_tag: str,
    *,
    github_client: GitHubClient | None = None,
) -> dict[str, Any]:
    """Compare *from_tag*..*to_tag* and group commits into Features, Fixes, and Chores."""
    try:
        validated = GenerateChangelogInput(repo=repo, from_tag=from_tag, to_tag=to_tag)
    except ValidationError as exc:
        return _validation_error_response(exc)

    client = github_client or get_shared_github_client()
    from_ref = quote(validated.from_tag, safe="")
    to_ref = quote(validated.to_tag, safe="")
    path = f"/repos/{validated.repo}/compare/{from_ref}...{to_ref}"

    try:
        compare_data = await client.get_json(path)
    except GitHubClientError as exc:
        return format_error(exc.code, exc.message)
    except Exception as exc:
        logger.error("Unexpected error generating changelog for %s: %s", validated.repo, type(exc).__name__)
        return format_error(
            "internal_error",
            "An unexpected error occurred while generating the changelog.",
        )

    features: list[ChangelogEntry] = []
    fixes: list[ChangelogEntry] = []
    chores: list[ChangelogEntry] = []

    raw_commits = compare_data.get("commits") or []
    for item in raw_commits:
        commit_obj = item.get("commit") or {}
        full_msg = str(commit_obj.get("message", "")).strip()
        subject = full_msg.splitlines()[0].strip() if full_msg else ""
        author = str(
            (item.get("author") or {}).get("login")
            or (commit_obj.get("author") or {}).get("name")
            or "unknown"
        )
        entry = ChangelogEntry(
            sha=str(item.get("sha", ""))[:7],
            message=subject,
            author=author,
        )

        match = _CONVENTIONAL_PREFIX_RE.match(subject)
        if match:
            prefix = match.group(1).lower()
            if prefix == "feat":
                features.append(entry)
                continue
            if prefix == "fix":
                fixes.append(entry)
                continue
        chores.append(entry)

    response = ChangelogResponse(
        repo=validated.repo,
        from_tag=validated.from_tag,
        to_tag=validated.to_tag,
        total_commits=len(raw_commits),
        features=features,
        fixes=fixes,
        chores=chores,
    )
    return response.model_dump()


async def fetch_repo_health(
    repo: str,
    *,
    github_client: GitHubClient | None = None,
) -> dict[str, Any]:
    """Compute repository health metrics and a 0-100 health score."""
    try:
        validated = GetRepoHealthInput(repo=repo)
    except ValidationError as exc:
        return _validation_error_response(exc)

    client = github_client or get_shared_github_client()
    base = f"/repos/{validated.repo}"

    try:
        repo_data, open_prs, latest_commits, contributors = await asyncio.gather(
            client.get_json(base),
            client.get_json(f"{base}/pulls", params={"state": "open", "per_page": 100}),
            client.get_json(f"{base}/commits", params={"per_page": 1}),
            client.get_json(f"{base}/contributors", params={"per_page": 100, "anon": "false"}),
        )
    except GitHubClientError as exc:
        return format_error(exc.code, exc.message)
    except Exception as exc:
        logger.error("Unexpected error checking health for %s: %s", validated.repo, type(exc).__name__)
        return format_error(
            "internal_error",
            "An unexpected error occurred while evaluating repository health.",
        )

    open_issues = int(repo_data.get("open_issues_count", 0))
    open_pr_count = len(open_prs)
    stale_prs = sum(
        1
        for pr in open_prs
        if days_since(str(pr.get("updated_at") or pr["created_at"])) >= _STALE_PR_DAYS
    )

    last_commit_date: str | None = None
    if latest_commits:
        commit_meta = latest_commits[0].get("commit") or {}
        last_commit_date = (
            (commit_meta.get("committer") or {}).get("date")
            or (commit_meta.get("author") or {}).get("date")
        )
    if not last_commit_date:
        last_commit_date = repo_data.get("pushed_at")

    last_commit_age_days = days_since(last_commit_date) if last_commit_date else None
    contributor_count = len(contributors) if isinstance(contributors, list) else 0

    health_score, notes = _compute_health_score(
        open_issues=open_issues,
        stale_prs=stale_prs,
        last_commit_age_days=last_commit_age_days,
        contributor_count=contributor_count,
    )

    response = RepoHealthResponse(
        repo=validated.repo,
        open_issues=open_issues,
        open_prs=open_pr_count,
        stale_prs=stale_prs,
        last_commit_date=last_commit_date,
        last_commit_age_days=last_commit_age_days,
        contributor_count=contributor_count,
        health_score=health_score,
        notes=notes,
    )
    return response.model_dump()


def register_github_tools(mcp: FastMCP) -> None:
    """Register all read-only GitHub tools on the FastMCP server instance."""

    @mcp.tool()
    async def list_open_pull_requests(repo: str, limit: int = 10) -> dict[str, Any]:
        """List open pull requests for a GitHub repository.

        Args:
            repo: Repository in 'owner/name' format (e.g. 'modelcontextprotocol/python-sdk').
            limit: Maximum number of open PRs to return (1-100, default 10).
        """
        return await fetch_open_pull_requests(repo=repo, limit=limit)

    @mcp.tool()
    async def summarize_pull_request(repo: str, pr_number: int) -> dict[str, Any]:
        """Summarize a GitHub pull request with diff statistics and risk flags.

        Args:
            repo: Repository in 'owner/name' format.
            pr_number: Pull request number (>= 1).
        """
        return await fetch_pull_request_summary(repo=repo, pr_number=pr_number)

    @mcp.tool()
    async def generate_changelog(repo: str, from_tag: str, to_tag: str) -> dict[str, Any]:
        """Generate a grouped changelog between two tags using conventional commits.

        Args:
            repo: Repository in 'owner/name' format.
            from_tag: Starting git tag or reference (older).
            to_tag: Ending git tag or reference (newer).
        """
        return await build_changelog(repo=repo, from_tag=from_tag, to_tag=to_tag)

    @mcp.tool()
    async def get_repo_health(repo: str) -> dict[str, Any]:
        """Evaluate repository health (open issues, stale PRs, activity, contributors, score).

        Args:
            repo: Repository in 'owner/name' format.
        """
        return await fetch_repo_health(repo=repo)
