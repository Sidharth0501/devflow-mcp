"""Async GitHub REST API client with TTL caching, rate-limit tracking, and retries."""

from __future__ import annotations

import asyncio
import logging
import time
from collections.abc import Awaitable, Callable
from dataclasses import dataclass
from typing import Any

import httpx
from pydantic import BaseModel

from devflow.config import Settings, get_settings

logger = logging.getLogger("devflow.github_client")

# HTTP status codes considered transient / retryable.
_RETRYABLE_STATUS_CODES = {403, 429, 500, 502, 503, 504}


class RateLimitInfo(BaseModel):
    """Snapshot of GitHub rate-limit headers from the most recent response."""

    limit: int | None = None
    remaining: int | None = None
    reset_epoch: int | None = None


class GitHubClientError(Exception):
    """Structured error raised by GitHubClient (never leaks secrets)."""

    def __init__(
        self,
        code: str,
        message: str,
        *,
        status_code: int | None = None,
    ) -> None:
        super().__init__(message)
        self.code = code
        self.message = message
        self.status_code = status_code


class GitHubNotFoundError(GitHubClientError):
    """Raised when the requested GitHub resource returns 404."""

    def __init__(self, message: str) -> None:
        super().__init__("not_found", message, status_code=404)


class GitHubAuthError(GitHubClientError):
    """Raised when GITHUB_TOKEN is missing, invalid, or lacks permission."""

    def __init__(self, message: str, *, status_code: int = 401) -> None:
        super().__init__("unauthorized", message, status_code=status_code)


@dataclass
class _CacheEntry:
    value: Any
    expires_at: float


class GitHubClient:
    """Async read-only GitHub REST client with in-memory TTL caching and backoff."""

    def __init__(
        self,
        settings: Settings | None = None,
        *,
        http_client: httpx.AsyncClient | None = None,
        max_retries: int = 3,
        base_backoff: float = 0.5,
        clock: Callable[[], float] = time.monotonic,
        sleep_fn: Callable[[float], Awaitable[None]] = asyncio.sleep,
    ) -> None:
        self._settings = settings or get_settings()
        self._external_client = http_client
        self._owned_client: httpx.AsyncClient | None = None
        self._max_retries = max_retries
        self._base_backoff = base_backoff
        self._clock = clock
        self._sleep = sleep_fn
        self._cache: dict[tuple[str, tuple[tuple[str, Any], ...]], _CacheEntry] = {}
        self.last_rate_limit: RateLimitInfo | None = None

    @property
    def settings(self) -> Settings:
        """Return the active Settings for this client."""
        return self._settings

    async def __aenter__(self) -> GitHubClient:
        return self

    async def __aexit__(self, *_: object) -> None:
        await self.aclose()

    async def aclose(self) -> None:
        """Close the internally managed httpx.AsyncClient, if any."""
        if self._owned_client is not None:
            await self._owned_client.aclose()
            self._owned_client = None

    def clear_cache(self) -> None:
        """Clear all cached GET responses."""
        self._cache.clear()

    def _get_http_client(self) -> httpx.AsyncClient:
        if self._external_client is not None:
            return self._external_client
        if self._owned_client is None:
            self._owned_client = httpx.AsyncClient(timeout=15.0, follow_redirects=True)
        return self._owned_client

    def _build_headers(self, accept: str = "application/vnd.github+json") -> dict[str, str]:
        headers = {
            "Accept": accept,
            "X-GitHub-Api-Version": "2022-11-28",
            "User-Agent": "devflow-mcp/0.1.0",
        }
        if self._settings.github_token:
            headers["Authorization"] = f"Bearer {self._settings.github_token}"
        return headers

    def _update_rate_limit(self, headers: httpx.Headers) -> None:
        """Parse GitHub X-RateLimit-* headers and warn on stderr if low."""
        limit = _parse_optional_int(headers.get("x-ratelimit-limit"))
        remaining = _parse_optional_int(headers.get("x-ratelimit-remaining"))
        reset_epoch = _parse_optional_int(headers.get("x-ratelimit-reset"))

        if limit is not None or remaining is not None or reset_epoch is not None:
            self.last_rate_limit = RateLimitInfo(
                limit=limit,
                remaining=remaining,
                reset_epoch=reset_epoch,
            )
            if remaining is not None and remaining <= 10:
                logger.warning(
                    "GitHub rate limit low: remaining=%s limit=%s reset=%s",
                    remaining,
                    limit,
                    reset_epoch,
                )

    def _compute_backoff(self, attempt: int, headers: httpx.Headers) -> float:
        """Compute exponential backoff, honoring Retry-After when present."""
        retry_after = _parse_optional_int(headers.get("retry-after"))
        if retry_after is not None and retry_after > 0:
            return float(retry_after)
        return self._base_backoff * (2**attempt)

    async def get_json(
        self,
        path: str,
        params: dict[str, Any] | None = None,
    ) -> Any:
        """Perform a cached, retried GET request and return parsed JSON."""
        return await self._get(path, params=params, parse_json=True)

    async def get_text(
        self,
        path: str,
        params: dict[str, Any] | None = None,
        *,
        accept: str = "application/vnd.github+json",
    ) -> str:
        """Perform a cached, retried GET request and return raw text."""
        return await self._get(path, params=params, parse_json=False, accept=accept)

    async def _get(
        self,
        path: str,
        *,
        params: dict[str, Any] | None = None,
        parse_json: bool = True,
        accept: str = "application/vnd.github+json",
    ) -> Any:
        normalized_path = path if path.startswith("/") else f"/{path}"
        sorted_params = tuple(sorted((params or {}).items()))
        cache_key = (f"{accept}:{normalized_path}", sorted_params)
        ttl = self._settings.cache_ttl_seconds

        start = self._clock()
        if ttl > 0:
            entry = self._cache.get(cache_key)
            if entry is not None and entry.expires_at > start:
                duration_ms = (self._clock() - start) * 1000
                logger.info("CACHE HIT GET %s (%.1f ms)", normalized_path, duration_ms)
                return entry.value
            if entry is not None:
                # Expired entry: remove before refetching.
                del self._cache[cache_key]

        url = f"{self._settings.github_api_base}{normalized_path}"
        headers = self._build_headers(accept=accept)
        client = self._get_http_client()

        last_error: GitHubClientError | None = None
        for attempt in range(self._max_retries + 1):
            try:
                response = await client.get(url, headers=headers, params=params)
            except httpx.RequestError as exc:
                last_error = GitHubClientError(
                    "network_error",
                    f"Unable to reach GitHub API ({type(exc).__name__}).",
                )
                if attempt < self._max_retries:
                    delay = self._base_backoff * (2**attempt)
                    logger.warning(
                        "RETRY attempt=%d/%d GET %s error=%s backoff=%.2fs",
                        attempt + 1,
                        self._max_retries,
                        normalized_path,
                        type(exc).__name__,
                        delay,
                    )
                    await self._sleep(delay)
                    continue
                break

            self._update_rate_limit(response.headers)
            status = response.status_code

            if 200 <= status < 300:
                payload = response.json() if parse_json else response.text
                if ttl > 0:
                    self._cache[cache_key] = _CacheEntry(
                        value=payload,
                        expires_at=self._clock() + ttl,
                    )
                duration_ms = (self._clock() - start) * 1000
                logger.info(
                    "CACHE MISS GET %s status=%d (%.1f ms)",
                    normalized_path,
                    status,
                    duration_ms,
                )
                return payload

            if status == 404:
                duration_ms = (self._clock() - start) * 1000
                logger.info("CACHE MISS GET %s status=404 (%.1f ms)", normalized_path, duration_ms)
                raise GitHubNotFoundError(
                    f"GitHub resource '{normalized_path}' was not found (404)."
                )

            if status == 401:
                duration_ms = (self._clock() - start) * 1000
                logger.warning("CACHE MISS GET %s status=401 (%.1f ms)", normalized_path, duration_ms)
                raise GitHubAuthError(
                    "GitHub authentication failed (401). Check that GITHUB_TOKEN is valid and not expired.",
                    status_code=401,
                )

            if status in _RETRYABLE_STATUS_CODES:
                last_error = _classify_retryable_status(status, normalized_path, response.headers)
                if attempt < self._max_retries:
                    delay = self._compute_backoff(attempt, response.headers)
                    logger.warning(
                        "RETRY attempt=%d/%d GET %s status=%d backoff=%.2fs",
                        attempt + 1,
                        self._max_retries,
                        normalized_path,
                        status,
                        delay,
                    )
                    await self._sleep(delay)
                    continue
                break

            # Non-retryable 4xx error
            raise GitHubClientError(
                "github_http_error",
                f"GitHub API returned HTTP {status} for '{normalized_path}'.",
                status_code=status,
            )

        assert last_error is not None
        duration_ms = (self._clock() - start) * 1000
        logger.error(
            "FAILED GET %s code=%s (%.1f ms)",
            normalized_path,
            last_error.code,
            duration_ms,
        )
        raise last_error


def _parse_optional_int(value: str | None) -> int | None:
    if value is None:
        return None
    try:
        return int(value)
    except ValueError:
        return None


def _classify_retryable_status(
    status: int,
    path: str,
    headers: httpx.Headers,
) -> GitHubClientError:
    remaining = _parse_optional_int(headers.get("x-ratelimit-remaining"))
    if status == 429 or (status == 403 and remaining == 0):
        return GitHubClientError(
            "rate_limited",
            f"GitHub API rate limit exceeded (HTTP {status}) for '{path}'.",
            status_code=status,
        )
    if status == 403:
        return GitHubAuthError(
            f"GitHub API denied access (HTTP 403) for '{path}'. Check token permissions or rate limits.",
            status_code=403,
        )
    return GitHubClientError(
        "github_server_error",
        f"GitHub API returned HTTP {status} for '{path}' after retries.",
        status_code=status,
    )


_shared_client: GitHubClient | None = None


def get_shared_github_client() -> GitHubClient:
    """Return a process-wide GitHubClient so the 5-minute cache persists across tool calls."""
    global _shared_client
    if _shared_client is None:
        _shared_client = GitHubClient()
    return _shared_client
