"""FastMCP server entrypoint for devflow-mcp."""

from __future__ import annotations

from mcp.server.fastmcp import FastMCP

from devflow.config import configure_logging
from devflow.tools.analysis_tools import register_analysis_tools
from devflow.tools.ci_tools import register_ci_tools
from devflow.tools.github_tools import register_github_tools

# Configure stderr-only logging before registering or running anything.
configure_logging()

# Expose the FastMCP instance at module scope for `mcp dev src/devflow/server.py`.
mcp = FastMCP("devflow")
register_github_tools(mcp)
register_ci_tools(mcp)
register_analysis_tools(mcp)


def main() -> None:
    """Run the devflow MCP server over stdio."""
    mcp.run(transport="stdio")


if __name__ == "__main__":
    main()
