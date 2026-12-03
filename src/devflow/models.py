"""Pydantic models for devflow-mcp tool inputs and outputs."""

from __future__ import annotations

import re

from pydantic import BaseModel, Field, field_validator

from devflow.utils import validate_repo

_TAG_RE = re.compile(r"^[A-Za-z0-9._/@+-]+$")


def _check_git_ref(value: str, field_name: str) -> str:
    """Validate a git tag or branch reference (no spaces, '..' traversal, or control chars)."""
    if not isinstance(value, str) or not value or value != value.strip():
        raise ValueError(f"Invalid {field_name}: must be a non-empty string without leading/trailing spaces.")
    if ".." in value or not _TAG_RE.match(value):
        raise ValueError(f"Invalid {field_name} '{value}': contains disallowed characters.")
    return value


# ---------------------------------------------------------------------------
# Input models
# ---------------------------------------------------------------------------


class RepoInput(BaseModel):
    """Validated repository input in 'owner/name' format."""

    repo: str = Field(..., description="GitHub repository in 'owner/name' format")

    @field_validator("repo")
    @classmethod
    def _validate_repo(cls, value: str) -> str:
        owner, name = validate_repo(value)
        return f"{owner}/{name}"


class ListOpenPullRequestsInput(RepoInput):
    """Input schema for list_open_pull_requests."""

    limit: int = Field(default=10, ge=1, le=100, description="Max open PRs to return (1-100)")

    @field_validator("limit", mode="before")
    @classmethod
    def _reject_bool_limit(cls, value: object) -> object:
        if isinstance(value, bool):
            raise ValueError("must be an integer, not a boolean")
        return value


class SummarizePullRequestInput(RepoInput):
    """Input schema for summarize_pull_request."""

    pr_number: int = Field(..., ge=1, description="Pull request number (>= 1)")

    @field_validator("pr_number", mode="before")
    @classmethod
    def _reject_bool_pr_number(cls, value: object) -> object:
        if isinstance(value, bool):
            raise ValueError("must be an integer, not a boolean")
        return value


class GenerateChangelogInput(RepoInput):
    """Input schema for generate_changelog."""

    from_tag: str = Field(..., description="Starting git tag or ref (older)")
    to_tag: str = Field(..., description="Ending git tag or ref (newer)")

    @field_validator("from_tag")
    @classmethod
    def _validate_from_tag(cls, value: str) -> str:
        return _check_git_ref(value, "from_tag")

    @field_validator("to_tag")
    @classmethod
    def _validate_to_tag(cls, value: str) -> str:
        return _check_git_ref(value, "to_tag")


class GetRepoHealthInput(RepoInput):
    """Input schema for get_repo_health."""


class GetCIStatusInput(RepoInput):
    """Input schema for get_ci_status."""

    branch: str = Field(default="main", description="Branch name to filter workflow runs")

    @field_validator("branch")
    @classmethod
    def _validate_branch(cls, value: str) -> str:
        return _check_git_ref(value, "branch")


class FindFailingTestsInput(RepoInput):
    """Input schema for find_failing_tests."""

    run_id: int = Field(..., ge=1, description="GitHub Actions workflow run ID (>= 1)")

    @field_validator("run_id", mode="before")
    @classmethod
    def _reject_bool_run_id(cls, value: object) -> object:
        if isinstance(value, bool):
            raise ValueError("must be an integer, not a boolean")
        return value


class PathInput(BaseModel):
    """Input schema for local read-only code-analysis tools."""

    path: str = Field(default=".", description="Relative or allowed path inside base directory")

    @field_validator("path")
    @classmethod
    def _non_empty_path(cls, value: str) -> str:
        if not isinstance(value, str) or not value.strip():
            raise ValueError("path must be a non-empty string")
        return value


# ---------------------------------------------------------------------------
# Output models
# ---------------------------------------------------------------------------


class PullRequestSummary(BaseModel):
    """Compact summary of an open pull request."""

    number: int = Field(..., description="Pull request number")
    title: str = Field(..., description="Pull request title")
    author: str = Field(..., description="GitHub login of the PR author")
    age_days: int = Field(..., ge=0, description="Age of the PR in whole days")


class OpenPullRequestsResponse(BaseModel):
    """Structured response returned by list_open_pull_requests."""

    repo: str
    count: int
    pull_requests: list[PullRequestSummary]


class PullRequestFileChange(BaseModel):
    """Summary of a single file modified in a pull request."""

    filename: str
    status: str
    additions: int = Field(ge=0)
    deletions: int = Field(ge=0)


class PullRequestSummaryDetail(BaseModel):
    """Detailed pull request summary with risk flags."""

    repo: str
    pr_number: int
    title: str
    author: str
    state: str
    files_changed: int = Field(ge=0)
    additions: int = Field(ge=0)
    deletions: int = Field(ge=0)
    risk_flags: list[str]
    files: list[PullRequestFileChange]


class ChangelogEntry(BaseModel):
    """Single commit entry in a generated changelog."""

    sha: str
    message: str
    author: str


class ChangelogResponse(BaseModel):
    """Grouped changelog between two tags."""

    repo: str
    from_tag: str
    to_tag: str
    total_commits: int = Field(ge=0)
    features: list[ChangelogEntry]
    fixes: list[ChangelogEntry]
    chores: list[ChangelogEntry]


class RepoHealthResponse(BaseModel):
    """Repository health metrics and composite score (0-100)."""

    repo: str
    open_issues: int = Field(ge=0)
    open_prs: int = Field(ge=0)
    stale_prs: int = Field(ge=0, description="Open PRs inactive for 30+ days")
    last_commit_date: str | None = None
    last_commit_age_days: int | None = None
    contributor_count: int = Field(ge=0)
    health_score: int = Field(ge=0, le=100)
    notes: list[str]


class WorkflowRunSummary(BaseModel):
    """Summary of a GitHub Actions workflow run."""

    run_id: int
    name: str
    status: str
    conclusion: str | None = None
    duration_seconds: int | None = None
    created_at: str | None = None
    html_url: str | None = None


class CIStatusResponse(BaseModel):
    """Latest GitHub Actions runs for a repository branch."""

    repo: str
    branch: str
    count: int = Field(ge=0)
    runs: list[WorkflowRunSummary]


class FailingTestEntry(BaseModel):
    """A failing test or job error extracted from CI logs."""

    job_name: str
    test_name: str
    error_message: str


class FailingTestsResponse(BaseModel):
    """Extracted failing test details from a failed workflow run."""

    repo: str
    run_id: int
    failed_jobs: list[str]
    failing_tests: list[FailingTestEntry]
    log_excerpt: str | None = None


class FunctionComplexity(BaseModel):
    """Cyclomatic complexity metric for a single function or method."""

    file: str
    name: str
    line: int = Field(ge=1)
    complexity: int = Field(ge=1)
    rank: str


class ComplexityAnalysisResponse(BaseModel):
    """Top 10 most complex functions in the analyzed path."""

    path: str
    files_scanned: int = Field(ge=0)
    total_functions: int = Field(ge=0)
    top_functions: list[FunctionComplexity]


class UnusedImport(BaseModel):
    """An unused import detected via AST analysis."""

    file: str
    line: int = Field(ge=1)
    name: str
    module: str | None = None


class UnusedFunction(BaseModel):
    """A top-level function with no detected call sites."""

    file: str
    line: int = Field(ge=1)
    name: str


class DeadCodeResponse(BaseModel):
    """Unused imports and functions discovered via Python AST."""

    path: str
    files_scanned: int = Field(ge=0)
    unused_imports: list[UnusedImport]
    unused_functions: list[UnusedFunction]


class TodoItem(BaseModel):
    """A TODO/FIXME/HACK comment location."""

    file: str
    line: int = Field(ge=1)
    tag: str
    text: str


class TodoCommentsResponse(BaseModel):
    """TODO/FIXME/HACK comments discovered under the target path."""

    path: str
    files_scanned: int = Field(ge=0)
    count: int = Field(ge=0)
    truncated: bool = False
    items: list[TodoItem]
