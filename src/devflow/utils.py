"""Security, validation, and output-formatting helpers."""

from __future__ import annotations

import re
from datetime import datetime, timezone
from pathlib import Path
from typing import Any

from pydantic import ValidationError

from devflow.config import get_settings

# Strict GitHub "owner/name" pattern: alphanumeric, hyphens, underscores, dots.
_REPO_SEGMENT_RE = re.compile(r"^[A-Za-z0-9._-]+$")


def validate_repo(repo: str) -> tuple[str, str]:
    """Validate that *repo* has the form 'owner/name' and return (owner, name).

    Rejects empty segments, extra slashes, whitespace, and '..' traversal segments.
    """
    if not isinstance(repo, str) or not repo:
        raise ValueError("Repository must be a non-empty string in 'owner/name' format.")

    if repo != repo.strip() or repo.count("/") != 1:
        raise ValueError(
            f"Invalid repository '{repo}'. Expected 'owner/name' with no extra spaces or slashes."
        )

    owner, name = repo.split("/")
    for label, part in (("owner", owner), ("name", name)):
        if (
            not part
            or part in {".", ".."}
            or ".." in part
            or not _REPO_SEGMENT_RE.match(part)
        ):
            raise ValueError(
                f"Invalid repository {label} in '{repo}'. Expected 'owner/name'."
            )

    return owner, name


def resolve_safe_path(user_path: str | Path, base_dir: Path | None = None) -> Path:
    """Resolve *user_path* and ensure it stays inside *base_dir*.

    Prevents directory-traversal attacks (e.g., '../../etc/passwd' or symlinks
    escaping the allowed base directory).
    """
    allowed_root = (base_dir or get_settings().allowed_base_dir).resolve()
    candidate = Path(user_path)
    if not candidate.is_absolute():
        candidate = allowed_root / candidate
    resolved = candidate.resolve()

    if not resolved.is_relative_to(allowed_root):
        raise ValueError(
            f"Access denied: '{user_path}' resolves outside the allowed base directory."
        )
    return resolved


def truncate_text(text: str, max_chars: int | None = None) -> str:
    """Truncate *text* to *max_chars* with a clear indicator if shortened."""
    limit = max_chars if max_chars is not None else get_settings().max_output_chars
    if len(text) <= limit:
        return text
    omitted = len(text) - limit
    return f"{text[:limit]}\n... [truncated {omitted} chars]"


def format_error(code: str, message: str, details: str | None = None) -> dict[str, Any]:
    """Return a structured error dictionary (never a raw stack trace)."""
    payload: dict[str, Any] = {
        "error": {
            "code": code,
            "message": message,
        }
    }
    if details:
        payload["error"]["details"] = truncate_text(details, max_chars=500)
    return payload


def validation_error_response(exc: ValidationError) -> dict[str, Any]:
    """Convert a Pydantic ValidationError into a structured error dictionary."""
    first = exc.errors()[0]
    field = ".".join(str(part) for part in first.get("loc", ()))
    msg = first.get("msg", "Invalid input parameter.")
    detail = f"{field}: {msg}" if field else msg
    code = f"invalid_{field}" if field in {"repo", "limit", "path"} else "validation_error"
    return format_error(code, detail)


def days_since(iso_timestamp: str, now: datetime | None = None) -> int:
    """Compute whole days elapsed since an ISO-8601 UTC timestamp."""
    normalized = iso_timestamp.replace("Z", "+00:00")
    created_at = datetime.fromisoformat(normalized)
    if created_at.tzinfo is None:
        created_at = created_at.replace(tzinfo=timezone.utc)
    reference = now or datetime.now(timezone.utc)
    delta = reference - created_at
    return max(0, delta.days)
