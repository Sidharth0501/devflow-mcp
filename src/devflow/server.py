"""FastMCP server entrypoint for devflow-mcp."""

from __future__ import annotations

import argparse
import logging
from typing import Literal

from mcp.server.fastmcp import FastMCP

from devflow.config import Settings, configure_logging, get_settings
from devflow.github_client import (
    GitHubClient,
    GitHubClientError,
    get_shared_github_client,
)
from devflow.tools.analysis_tools import register_analysis_tools
from devflow.tools.ci_tools import register_ci_tools
from devflow.tools.github_tools import register_github_tools
from devflow.utils import truncate_text, validate_repo

logger = logging.getLogger("devflow.server")

# Configure stderr-only logging before registering or running anything.
configure_logging()
_settings = get_settings()

# Expose the FastMCP instance at module scope for `mcp dev src/devflow/server.py`.
mcp = FastMCP(
    "devflow",
    host=_settings.http_host,
    port=_settings.http_port,
)
register_github_tools(mcp)
register_ci_tools(mcp)
register_analysis_tools(mcp)


async def fetch_repo_readme(
    owner: str,
    name: str,
    *,
    github_client: GitHubClient | None = None,
) -> str:
    """Fetch a repository README as truncated markdown via GitHubClient."""
    try:
        valid_owner, valid_name = validate_repo(f"{owner}/{name}")
    except ValueError as exc:
        return f"Error: {exc}"

    client = github_client or get_shared_github_client()
    path = f"/repos/{valid_owner}/{valid_name}/readme"

    try:
        readme_text = await client.get_text(path, accept="application/vnd.github.raw+json")
    except GitHubClientError as exc:
        return f"Error ({exc.code}): {exc.message}"
    except Exception as exc:
        logger.error("Unexpected error fetching README for %s/%s: %s", valid_owner, valid_name, type(exc).__name__)
        return "Error (internal_error): Unable to retrieve repository README."

    return truncate_text(readme_text, max_chars=client.settings.max_output_chars)


@mcp.resource("repo://{owner}/{name}/readme", mime_type="text/markdown")
async def repo_readme_resource(owner: str, name: str) -> str:
    """Read-only MCP resource returning a GitHub repository's README.md."""
    return await fetch_repo_readme(owner, name)


@mcp.prompt()
def code_review_checklist(repo: str, pr_number: int) -> str:
    """Generate a structured code-review checklist prompt for a pull request."""
    try:
        owner, name = validate_repo(repo)
        repo_label = f"{owner}/{name}"
    except ValueError:
        repo_label = repo

    return (
        f"Perform a thorough, read-only code review for PR #{pr_number} in `{repo_label}`.\n\n"
        "Follow these steps using the devflow MCP tools:\n"
        f"1. Call `summarize_pull_request(repo='{repo_label}', pr_number={pr_number})` to inspect "
        "diff size, changed files, and risk flags.\n"
        f"2. Read the `repo://{repo_label}/readme` resource if you need project context.\n"
        f"3. Call `get_ci_status(repo='{repo_label}')` to verify CI status; if any run failed, "
        "call `find_failing_tests` with its `run_id`.\n"
        "4. If reviewing a local checkout, run `analyze_repo_complexity`, `find_dead_code`, and "
        "`find_todo_comments` on the changed directory.\n\n"
        "Evaluate the PR against this checklist:\n"
        "- [ ] Correctness & edge cases (nulls, bounds, async/error paths)\n"
        "- [ ] Security (no hardcoded secrets, input validation, path-traversal safety)\n"
        "- [ ] Tests (new behavior covered, no skipped or weakened assertions)\n"
        "- [ ] Maintainability (small functions, clear naming, no dead code or duplicate logic)\n"
        "- [ ] CI & configuration impact (check risk flags for config/workflow changes)\n"
    )


def resolve_mcp_transport(
    settings: Settings,
    cli_transport: str | None = None,
) -> Literal["stdio", "streamable-http"]:
    """Map 'stdio' or 'http' config/CLI values to FastMCP transport literals."""
    selected = (cli_transport or settings.transport).strip().lower()
    if selected == "http":
        return "streamable-http"
    return "stdio"


def main(argv: list[str] | None = None) -> None:
    """Run the devflow MCP server over stdio (default) or streamable HTTP."""
    parser = argparse.ArgumentParser(description="Run the devflow-mcp server.")
    parser.add_argument(
        "--transport",
        choices=["stdio", "http"],
        default=None,
        help="Transport protocol (overrides DEVFLOW_TRANSPORT; default: stdio).",
    )
    parser.add_argument(
        "--host",
        default=None,
        help="HTTP bind host when using --transport http (default: 127.0.0.1).",
    )
    parser.add_argument(
        "--port",
        type=int,
        default=None,
        help="HTTP bind port when using --transport http (default: 8000).",
    )
    args = parser.parse_args(argv)

    settings = get_settings()
    if args.host is not None:
        mcp.settings.host = args.host
    if args.port is not None:
        mcp.settings.port = args.port

    transport = resolve_mcp_transport(settings, cli_transport=args.transport)
    logger.info("Starting devflow-mcp server with transport=%s", transport)
    mcp.run(transport=transport)


if __name__ == "__main__":
    main()
