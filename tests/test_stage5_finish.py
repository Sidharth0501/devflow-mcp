"""Stage 5 tests: MCP resource, prompt template, HTTP transport config, and full toolset."""

from __future__ import annotations

import httpx
import pytest

from devflow.config import Settings, get_settings
from devflow.github_client import GitHubClient
from devflow.server import (
    code_review_checklist,
    fetch_repo_readme,
    mcp,
    resolve_mcp_transport,
)


def test_all_tools_resource_and_prompt_registered() -> None:
    tool_names = {tool.name for tool in mcp._tool_manager.list_tools()}
    assert tool_names == {
        "list_open_pull_requests",
        "summarize_pull_request",
        "generate_changelog",
        "get_repo_health",
        "get_ci_status",
        "find_failing_tests",
        "analyze_repo_complexity",
        "find_dead_code",
        "find_todo_comments",
    }

    templates = mcp._resource_manager.list_templates()
    assert any(t.uri_template == "repo://{owner}/{name}/readme" for t in templates)

    prompts = {p.name for p in mcp._prompt_manager.list_prompts()}
    assert "code_review_checklist" in prompts


@pytest.mark.asyncio
async def test_fetch_repo_readme_success_and_truncation() -> None:
    def handler(request: httpx.Request) -> httpx.Response:
        assert request.url.path == "/repos/acme/app/readme"
        assert request.headers["Accept"] == "application/vnd.github.raw+json"
        return httpx.Response(200, text="# Acme App\n" + ("x" * 200))

    settings = Settings(max_output_chars=100)
    async with httpx.AsyncClient(transport=httpx.MockTransport(handler)) as http_client:
        client = GitHubClient(settings=settings, http_client=http_client)
        readme = await fetch_repo_readme("acme", "app", github_client=client)

    assert readme.startswith("# Acme App\n")
    assert "[truncated" in readme


@pytest.mark.asyncio
async def test_fetch_repo_readme_not_found_and_invalid_repo() -> None:
    def handler(_: httpx.Request) -> httpx.Response:
        return httpx.Response(404)

    async with httpx.AsyncClient(transport=httpx.MockTransport(handler)) as http_client:
        client = GitHubClient(Settings(), http_client=http_client)
        missing = await fetch_repo_readme("acme", "missing", github_client=client)

    assert "not_found" in missing

    bad = await fetch_repo_readme("bad..owner", "repo")
    assert bad.startswith("Error:")


def test_code_review_checklist_prompt() -> None:
    prompt_text = code_review_checklist("acme/app", 42)
    assert "PR #42" in prompt_text
    assert "acme/app" in prompt_text
    assert "summarize_pull_request" in prompt_text
    assert "repo://acme/app/readme" in prompt_text
    assert "get_ci_status" in prompt_text


def test_transport_config_and_cli_override(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("DEVFLOW_TRANSPORT", "http")
    settings = get_settings()
    assert settings.transport == "http"
    assert resolve_mcp_transport(settings) == "streamable-http"
    assert resolve_mcp_transport(settings, cli_transport="stdio") == "stdio"

    monkeypatch.setenv("DEVFLOW_TRANSPORT", "stdio")
    settings_stdio = get_settings()
    assert resolve_mcp_transport(settings_stdio) == "stdio"
    assert resolve_mcp_transport(settings_stdio, cli_transport="http") == "streamable-http"
