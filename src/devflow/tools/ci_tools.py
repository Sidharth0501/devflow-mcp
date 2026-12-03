"""Read-only GitHub Actions CI tools."""

from __future__ import annotations

import asyncio
import logging
import re
from datetime import datetime, timezone
from typing import Any

from mcp.server.fastmcp import FastMCP
from pydantic import ValidationError

from devflow.github_client import (
    GitHubClient,
    GitHubClientError,
    get_shared_github_client,
)
from devflow.models import (
    CIStatusResponse,
    FailingTestEntry,
    FailingTestsResponse,
    FindFailingTestsInput,
    GetCIStatusInput,
    WorkflowRunSummary,
)
from devflow.utils import format_error, truncate_text, validation_error_response

logger = logging.getLogger("devflow.ci_tools")

# Strip ANSI color escape sequences and GitHub Actions timestamp prefixes.
_ANSI_RE = re.compile(r"\x1b\[[0-9;]*m")
_GH_TS_RE = re.compile(r"^\d{4}-\d{2}-\d{2}T\d{2}:\d{2}:\d{2}(?:\.\d+)?Z\s+")

# Common CI test-failure patterns.
_PYTEST_FAILED_RE = re.compile(r"^(?:FAILED|ERROR)\s+([^\s]+)(?:\s+-\s+(.*))?$")
_PYTEST_HEADER_RE = re.compile(r"^_{3,}\s+(.+?)\s+_{3,}$")
_UNITTEST_FAIL_RE = re.compile(r"^(?:FAIL|ERROR):\s+(.+)$")
_JEST_FAIL_RE = re.compile(r"^\s*●\s+(.+)$")
_GH_ERROR_RE = re.compile(r"^##\[error\](.+)$")


def _parse_iso(ts: str | None) -> datetime | None:
    if not ts:
        return None
    dt = datetime.fromisoformat(ts.replace("Z", "+00:00"))
    return dt if dt.tzinfo else dt.replace(tzinfo=timezone.utc)


def _compute_duration_seconds(start_ts: str | None, end_ts: str | None) -> int | None:
    start = _parse_iso(start_ts)
    end = _parse_iso(end_ts)
    if start is None or end is None:
        return None
    return max(0, int((end - start).total_seconds()))


def _clean_log_line(line: str) -> str:
    cleaned = _ANSI_RE.sub("", line).rstrip()
    return _GH_TS_RE.sub("", cleaned)


def _extract_failing_tests_from_log(job_name: str, raw_log: str) -> list[FailingTestEntry]:
    """Parse pytest, unittest, Jest, or GitHub Actions error lines from job logs."""
    lines = [_clean_log_line(line) for line in raw_log.splitlines()]
    entries: list[FailingTestEntry] = []
    seen_tests: set[str] = set()

    # Pass 1: Look for detailed pytest failure blocks (`___ test_name ___` + `E ...`).
    i = 0
    while i < len(lines):
        header_match = _PYTEST_HEADER_RE.match(lines[i])
        if header_match:
            test_name = header_match.group(1).strip()
            error_lines: list[str] = []
            j = i + 1
            while j < len(lines) and not _PYTEST_HEADER_RE.match(lines[j]) and not lines[j].startswith("==="):
                stripped = lines[j].strip()
                if stripped.startswith("E   ") or stripped.startswith("E\t"):
                    error_lines.append(stripped[1:].strip())
                j += 1
            if error_lines and test_name not in seen_tests:
                seen_tests.add(test_name)
                entries.append(
                    FailingTestEntry(
                        job_name=job_name,
                        test_name=test_name,
                        error_message=truncate_text(" | ".join(error_lines), max_chars=400),
                    )
                )
            i = j
            continue
        i += 1

    # Pass 2: Check summary lines (pytest FAILED/ERROR, unittest FAIL/ERROR, Jest ●).
    for idx, line in enumerate(lines):
        if match := _PYTEST_FAILED_RE.match(line.strip()):
            test_name = match.group(1).strip()
            short_test = test_name.split("::")[-1]
            if test_name not in seen_tests and short_test not in seen_tests:
                seen_tests.add(test_name)
                msg = (match.group(2) or "Test failed (see CI logs).").strip()
                entries.append(
                    FailingTestEntry(
                        job_name=job_name,
                        test_name=test_name,
                        error_message=truncate_text(msg, max_chars=400),
                    )
                )
        elif match := _UNITTEST_FAIL_RE.match(line.strip()):
            test_name = match.group(1).strip()
            if test_name not in seen_tests:
                seen_tests.add(test_name)
                context = " ".join(lines[idx + 1 : idx + 4]).strip()
                entries.append(
                    FailingTestEntry(
                        job_name=job_name,
                        test_name=test_name,
                        error_message=truncate_text(context or "Unittest failure", max_chars=400),
                    )
                )
        elif match := _JEST_FAIL_RE.match(line):
            test_name = match.group(1).strip()
            if test_name not in seen_tests:
                seen_tests.add(test_name)
                context = " ".join(lines[idx + 1 : idx + 5]).strip()
                entries.append(
                    FailingTestEntry(
                        job_name=job_name,
                        test_name=test_name,
                        error_message=truncate_text(context or "Jest test failure", max_chars=400),
                    )
                )

    # Pass 3: Fallback to GitHub Actions ##[error] annotations if no test runner lines matched.
    if not entries:
        for line in lines:
            if match := _GH_ERROR_RE.match(line.strip()):
                entries.append(
                    FailingTestEntry(
                        job_name=job_name,
                        test_name=f"{job_name} (workflow error)",
                        error_message=truncate_text(match.group(1).strip(), max_chars=400),
                    )
                )

    return entries


async def fetch_ci_status(
    repo: str,
    branch: str = "main",
    *,
    github_client: GitHubClient | None = None,
) -> dict[str, Any]:
    """Fetch the latest GitHub Actions workflow runs for *repo* and *branch*."""
    try:
        validated = GetCIStatusInput(repo=repo, branch=branch)
    except ValidationError as exc:
        return validation_error_response(exc)

    client = github_client or get_shared_github_client()
    path = f"/repos/{validated.repo}/actions/runs"
    params = {"branch": validated.branch, "per_page": 10}

    try:
        data = await client.get_json(path, params=params)
    except GitHubClientError as exc:
        return format_error(exc.code, exc.message)
    except Exception as exc:
        logger.error("Unexpected error fetching CI status for %s: %s", validated.repo, type(exc).__name__)
        return format_error("internal_error", "Failed to fetch CI workflow runs.")

    raw_runs = data.get("workflow_runs") or []
    runs = [
        WorkflowRunSummary(
            run_id=int(run["id"]),
            name=str(run.get("name") or run.get("display_title") or "workflow"),
            status=str(run.get("status", "unknown")),
            conclusion=run.get("conclusion"),
            duration_seconds=_compute_duration_seconds(
                run.get("run_started_at") or run.get("created_at"),
                run.get("updated_at"),
            ),
            created_at=run.get("created_at"),
            html_url=run.get("html_url"),
        )
        for run in raw_runs[:10]
    ]

    return CIStatusResponse(
        repo=validated.repo,
        branch=validated.branch,
        count=len(runs),
        runs=runs,
    ).model_dump()


async def fetch_failing_tests(
    repo: str,
    run_id: int,
    *,
    github_client: GitHubClient | None = None,
) -> dict[str, Any]:
    """Extract failing test names and error messages from failed CI job logs."""
    try:
        validated = FindFailingTestsInput(repo=repo, run_id=run_id)
    except ValidationError as exc:
        return validation_error_response(exc)

    client = github_client or get_shared_github_client()
    jobs_path = f"/repos/{validated.repo}/actions/runs/{validated.run_id}/jobs"

    try:
        jobs_data = await client.get_json(jobs_path, params={"per_page": 100})
    except GitHubClientError as exc:
        return format_error(exc.code, exc.message)
    except Exception as exc:
        logger.error(
            "Unexpected error fetching jobs for %s run %s: %s",
            validated.repo,
            validated.run_id,
            type(exc).__name__,
        )
        return format_error("internal_error", "Failed to fetch workflow run jobs.")

    all_jobs = jobs_data.get("jobs") or []
    failed_jobs = [
        job
        for job in all_jobs
        if job.get("conclusion") in {"failure", "timed_out"}
    ]

    if not failed_jobs:
        return FailingTestsResponse(
            repo=validated.repo,
            run_id=validated.run_id,
            failed_jobs=[],
            failing_tests=[],
            log_excerpt=None,
        ).model_dump()

    # Cap to first 5 failed jobs to keep log fetching bounded.
    target_jobs = failed_jobs[:5]

    async def _fetch_job_log(job_id: int) -> str:
        log_path = f"/repos/{validated.repo}/actions/jobs/{job_id}/logs"
        return await client.get_text(log_path)

    log_results = await asyncio.gather(
        *(_fetch_job_log(int(job["id"])) for job in target_jobs),
        return_exceptions=True,
    )

    failing_tests: list[FailingTestEntry] = []
    combined_excerpt_parts: list[str] = []

    for job, result in zip(target_jobs, log_results, strict=True):
        job_name = str(job.get("name", f"job-{job['id']}"))
        if isinstance(result, GitHubClientError):
            failing_tests.append(
                FailingTestEntry(
                    job_name=job_name,
                    test_name=job_name,
                    error_message=result.message,
                )
            )
            continue
        if isinstance(result, Exception):
            failing_tests.append(
                FailingTestEntry(
                    job_name=job_name,
                    test_name=job_name,
                    error_message="Unable to retrieve job log.",
                )
            )
            continue

        extracted = _extract_failing_tests_from_log(job_name, result)
        failing_tests.extend(extracted)
        if not extracted and result.strip():
            combined_excerpt_parts.append(f"=== {job_name} ===\n{result[-2000:]}")

    log_excerpt = (
        truncate_text(
            "\n\n".join(combined_excerpt_parts),
            max_chars=client.settings.max_output_chars,
        )
        if combined_excerpt_parts
        else None
    )

    return FailingTestsResponse(
        repo=validated.repo,
        run_id=validated.run_id,
        failed_jobs=[str(job.get("name", job["id"])) for job in failed_jobs],
        failing_tests=failing_tests,
        log_excerpt=log_excerpt,
    ).model_dump()


def register_ci_tools(mcp: FastMCP) -> None:
    """Register GitHub Actions CI tools on the FastMCP server instance."""

    @mcp.tool()
    async def get_ci_status(repo: str, branch: str = "main") -> dict[str, Any]:
        """Get the latest GitHub Actions workflow runs for a repository branch.

        Args:
            repo: Repository in 'owner/name' format.
            branch: Branch name to check (default 'main').
        """
        return await fetch_ci_status(repo=repo, branch=branch)

    @mcp.tool()
    async def find_failing_tests(repo: str, run_id: int) -> dict[str, Any]:
        """Extract failing test names and error messages from a failed CI run's job logs.

        Args:
            repo: Repository in 'owner/name' format.
            run_id: GitHub Actions workflow run ID.
        """
        return await fetch_failing_tests(repo=repo, run_id=run_id)
