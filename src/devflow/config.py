"""Application configuration and stderr-only logging setup."""

from __future__ import annotations

import logging
import os
import sys
from pathlib import Path
from typing import Literal

from dotenv import load_dotenv
from pydantic import BaseModel, Field

# Load variables from a local .env file if present (never overrides existing env vars).
load_dotenv()


class Settings(BaseModel):
    """Runtime configuration for devflow-mcp loaded from environment variables."""

    # repr=False prevents accidental token exposure in logs or tracebacks.
    github_token: str | None = Field(default=None, repr=False)
    transport: Literal["stdio", "http"] = "stdio"
    cache_ttl_seconds: int = Field(default=300, ge=0)
    max_output_chars: int = Field(default=12000, ge=100)
    allowed_base_dir: Path = Field(default_factory=lambda: Path.cwd().resolve())
    github_api_base: str = "https://api.github.com"
    http_host: str = "127.0.0.1"
    http_port: int = Field(default=8000, ge=1, le=65535)


def get_settings() -> Settings:
    """Build a Settings instance from the current environment."""
    raw_transport = os.getenv("DEVFLOW_TRANSPORT", "stdio").strip().lower()
    transport: Literal["stdio", "http"] = "http" if raw_transport == "http" else "stdio"

    raw_ttl = os.getenv("DEVFLOW_CACHE_TTL", "300")
    raw_max_chars = os.getenv("DEVFLOW_MAX_OUTPUT_CHARS", "12000")
    raw_base_dir = os.getenv("DEVFLOW_BASE_DIR")
    raw_port = os.getenv("DEVFLOW_HTTP_PORT", "8000")

    base_dir = Path(raw_base_dir).resolve() if raw_base_dir else Path.cwd().resolve()
    token = os.getenv("GITHUB_TOKEN") or None

    return Settings(
        github_token=token.strip() if token else None,
        transport=transport,
        cache_ttl_seconds=int(raw_ttl),
        max_output_chars=int(raw_max_chars),
        allowed_base_dir=base_dir,
        github_api_base=os.getenv("GITHUB_API_BASE", "https://api.github.com").rstrip("/"),
        http_host=os.getenv("DEVFLOW_HTTP_HOST", "127.0.0.1"),
        http_port=int(raw_port),
    )


def configure_logging(level: int = logging.INFO) -> logging.Logger:
    """Configure the devflow logger to write strictly to STDERR.

    MCP over stdio uses stdout for JSON-RPC protocol frames, so any stdout
    output would corrupt the transport.
    """
    logger = logging.getLogger("devflow")
    logger.setLevel(level)
    logger.propagate = False

    if not logger.handlers:
        handler = logging.StreamHandler(sys.stderr)
        handler.setFormatter(
            logging.Formatter("%(asctime)s [%(levelname)s] %(name)s: %(message)s")
        )
        logger.addHandler(handler)

    return logger
