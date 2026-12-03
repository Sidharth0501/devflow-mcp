"""Stage 4 tests: CI tools, local code analysis tools, and path-traversal protection."""

from __future__ import annotations

from pathlib import Path

import httpx
import pytest

from devflow.config import Settings
from devflow.github_client import GitHubClient
from devflow.server import mcp
from devflow.tools.analysis_tools import (
    run_complexity_analysis,
    run_dead_code_analysis,
    run_todo_search,
)
from devflow.tools.ci_tools import fetch_ci_status, fetch_failing_tests


def test_stage4_tools_registered_on_server() -> None:
    tool_names = {tool.name for tool in mcp._tool_manager.list_tools()}
    assert {
        "get_ci_status",
        "find_failing_tests",
        "analyze_repo_complexity",
        "find_dead_code",
        "find_todo_comments",
    }.issubset(tool_names)


@pytest.mark.asyncio
async def test_get_ci_status_returns_runs_and_duration() -> None:
    def handler(request: httpx.Request) -> httpx.Response:
        assert request.url.path == "/repos/acme/app/actions/runs"
        assert request.url.params["branch"] == "main"
        return httpx.Response(
            200,
            json={
                "workflow_runs": [
                    {
                        "id": 9001,
                        "name": "CI",
                        "status": "completed",
                        "conclusion": "success",
                        "run_started_at": "2026-12-01T10:00:00Z",
                        "updated_at": "2026-12-01T10:02:15Z",
                        "created_at": "2026-12-01T09:59:55Z",
                        "html_url": "https://github.com/acme/app/actions/runs/9001",
                    }
                ]
            },
        )

    async with httpx.AsyncClient(transport=httpx.MockTransport(handler)) as http_client:
        client = GitHubClient(Settings(), http_client=http_client)
        result = await fetch_ci_status("acme/app", branch="main", github_client=client)

    assert result["count"] == 1
    run = result["runs"][0]
    assert run["run_id"] == 9001
    assert run["status"] == "completed"
    assert run["conclusion"] == "success"
    assert run["duration_seconds"] == 135


@pytest.mark.asyncio
async def test_find_failing_tests_extracts_pytest_failures() -> None:
    pytest_log = """
2026-12-01T10:01:00Z ============================= test session starts =============================
2026-12-01T10:01:02Z ================================== FAILURES ===================================
2026-12-01T10:01:02Z _____________________________ test_rate_limiting ______________________________
2026-12-01T10:01:02Z >       assert retry_count == 3
2026-12-01T10:01:02Z E       AssertionError: assert 1 == 3
2026-12-01T10:01:02Z =========================== short test summary info ===========================
2026-12-01T10:01:02Z FAILED tests/test_client.py::test_rate_limiting - AssertionError: assert 1 == 3
2026-12-01T10:01:02Z FAILED tests/test_auth.py::test_token_expiry - ValueError: expired token
""".strip()

    def handler(request: httpx.Request) -> httpx.Response:
        if request.url.path == "/repos/acme/app/actions/runs/555/jobs":
            return httpx.Response(
                200,
                json={
                    "jobs": [
                        {"id": 101, "name": "lint", "conclusion": "success"},
                        {"id": 102, "name": "unit-tests", "conclusion": "failure"},
                    ]
                },
            )
        if request.url.path == "/repos/acme/app/actions/jobs/102/logs":
            return httpx.Response(200, text=pytest_log)
        return httpx.Response(404)

    async with httpx.AsyncClient(transport=httpx.MockTransport(handler)) as http_client:
        client = GitHubClient(Settings(), http_client=http_client)
        result = await fetch_failing_tests("acme/app", 555, github_client=client)

    assert result["failed_jobs"] == ["unit-tests"]
    names = [item["test_name"] for item in result["failing_tests"]]
    assert "test_rate_limiting" in names
    assert "tests/test_auth.py::test_token_expiry" in names
    assert "AssertionError: assert 1 == 3" in result["failing_tests"][0]["error_message"]


def test_analyze_repo_complexity_top_10(tmp_path: Path) -> None:
    sample = tmp_path / "complex.py"
    sample.write_text(
        '''
def simple():
    return 1

def complex_fn(a, b, c, d):
    if a:
        if b and c:
            return 1
        elif d:
            return 2
    for i in range(3):
        if i % 2 == 0:
            continue
    return 0
''',
        encoding="utf-8",
    )
    settings = Settings(allowed_base_dir=tmp_path)
    result = run_complexity_analysis(".", settings=settings)

    assert result["files_scanned"] == 1
    assert result["total_functions"] == 2
    assert result["top_functions"][0]["name"] == "complex_fn"
    assert result["top_functions"][0]["complexity"] > result["top_functions"][1]["complexity"]


def test_find_dead_code_detects_unused_imports_and_functions(tmp_path: Path) -> None:
    module = tmp_path / "sample.py"
    module.write_text(
        '''
import os
import json

def used_helper():
    return json.dumps({"ok": True})

def unused_helper():
    return 42

def run():
    return used_helper()

run()
''',
        encoding="utf-8",
    )
    settings = Settings(allowed_base_dir=tmp_path)
    result = run_dead_code_analysis(".", settings=settings)

    unused_import_names = [item["name"] for item in result["unused_imports"]]
    unused_func_names = [item["name"] for item in result["unused_functions"]]
    assert unused_import_names == ["os"]
    assert unused_func_names == ["unused_helper"]


def test_find_todo_comments_finds_tags_with_line_numbers(tmp_path: Path) -> None:
    src = tmp_path / "notes.py"
    src.write_text(
        "# regular comment\n"
        "x = 1  # TODO: validate upper bound\n"
        "# FIXME: handle empty payload\n"
        "// HACK: temporary workaround\n",
        encoding="utf-8",
    )
    settings = Settings(allowed_base_dir=tmp_path)
    result = run_todo_search(".", settings=settings)

    assert result["count"] == 3
    assert result["items"] == [
        {"file": "notes.py", "line": 2, "tag": "TODO", "text": "validate upper bound"},
        {"file": "notes.py", "line": 3, "tag": "FIXME", "text": "handle empty payload"},
        {"file": "notes.py", "line": 4, "tag": "HACK", "text": "temporary workaround"},
    ]


@pytest.mark.parametrize(
    "runner",
    [run_complexity_analysis, run_dead_code_analysis, run_todo_search],
)
def test_analysis_tools_block_path_traversal(tmp_path: Path, runner) -> None:
    base = tmp_path / "allowed"
    base.mkdir()
    outside = tmp_path / "secret.py"
    outside.write_text("SECRET = 'nope'\n", encoding="utf-8")

    settings = Settings(allowed_base_dir=base)
    result = runner("../secret.py", settings=settings)

    assert "error" in result
    assert result["error"]["code"] == "path_traversal_denied"
