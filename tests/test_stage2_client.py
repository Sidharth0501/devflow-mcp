"""Stage 2 tests: GitHubClient caching, exponential backoff, rate limits, and errors."""

from __future__ import annotations

import logging

import httpx
import pytest

from devflow.config import Settings
from devflow.github_client import (
    GitHubAuthError,
    GitHubClient,
    GitHubClientError,
    GitHubNotFoundError,
)
from devflow.tools.github_tools import fetch_open_pull_requests


class _FakeClock:
    """Deterministic monotonic clock for testing TTL expiration."""

    def __init__(self, initial: float = 100.0) -> None:
        self.now = initial

    def __call__(self) -> float:
        return self.now

    def advance(self, seconds: float) -> None:
        self.now += seconds


@pytest.mark.asyncio
async def test_caching_hit_miss_ttl_and_stderr_logging(
    caplog: pytest.LogCaptureFixture,
) -> None:
    call_count = 0
    clock = _FakeClock()

    def handler(request: httpx.Request) -> httpx.Response:
        nonlocal call_count
        call_count += 1
        assert request.headers["Authorization"] == "Bearer secret-tok"
        return httpx.Response(
            200,
            json={"ok": True, "call": call_count},
            headers={
                "X-RateLimit-Limit": "5000",
                "X-RateLimit-Remaining": "4999",
                "X-RateLimit-Reset": "1700000000",
            },
        )

    settings = Settings(github_token="secret-tok", cache_ttl_seconds=300)
    transport = httpx.MockTransport(handler)

    with caplog.at_level(logging.INFO, logger="devflow.github_client"):
        async with httpx.AsyncClient(transport=transport) as http_client:
            client = GitHubClient(settings=settings, http_client=http_client, clock=clock)

            first = await client.get_json("/repos/octocat/hello-world")
            second = await client.get_json("/repos/octocat/hello-world")
            assert first == {"ok": True, "call": 1}
            assert second == {"ok": True, "call": 1}
            assert call_count == 1

            # Verify rate-limit headers were parsed.
            assert client.last_rate_limit is not None
            assert client.last_rate_limit.limit == 5000
            assert client.last_rate_limit.remaining == 4999
            assert client.last_rate_limit.reset_epoch == 1700000000

            # Advance clock past the 5-minute TTL -> triggers cache miss.
            clock.advance(301.0)
            third = await client.get_json("/repos/octocat/hello-world")
            assert third == {"ok": True, "call": 2}
            assert call_count == 2

    log_text = caplog.text
    assert "CACHE MISS GET /repos/octocat/hello-world" in log_text
    assert "CACHE HIT GET /repos/octocat/hello-world" in log_text
    assert "ms)" in log_text
    # Token must never appear in logs.
    assert "secret-tok" not in log_text


@pytest.mark.asyncio
@pytest.mark.parametrize("transient_status", [403, 429, 502])
async def test_retry_exponential_backoff_on_transient_errors(
    transient_status: int,
) -> None:
    attempts = 0
    sleep_delays: list[float] = []

    async def fake_sleep(delay: float) -> None:
        sleep_delays.append(delay)

    def handler(_: httpx.Request) -> httpx.Response:
        nonlocal attempts
        attempts += 1
        if attempts <= 2:
            return httpx.Response(transient_status, json={"message": "try again"})
        return httpx.Response(200, json={"recovered": True})

    settings = Settings(github_token="tok")
    transport = httpx.MockTransport(handler)
    async with httpx.AsyncClient(transport=transport) as http_client:
        client = GitHubClient(
            settings=settings,
            http_client=http_client,
            max_retries=3,
            base_backoff=0.5,
            sleep_fn=fake_sleep,
        )
        data = await client.get_json("/repos/a/b")

    assert data == {"recovered": True}
    assert attempts == 3
    assert sleep_delays == [0.5, 1.0]


@pytest.mark.asyncio
async def test_retry_exhausted_raises_rate_limit_error() -> None:
    sleep_delays: list[float] = []

    async def fake_sleep(delay: float) -> None:
        sleep_delays.append(delay)

    def handler(_: httpx.Request) -> httpx.Response:
        return httpx.Response(
            429,
            headers={"X-RateLimit-Remaining": "0"},
            json={"message": "API rate limit exceeded"},
        )

    transport = httpx.MockTransport(handler)
    async with httpx.AsyncClient(transport=transport) as http_client:
        client = GitHubClient(
            settings=Settings(),
            http_client=http_client,
            max_retries=2,
            base_backoff=0.25,
            sleep_fn=fake_sleep,
        )
        with pytest.raises(GitHubClientError) as exc_info:
            await client.get_json("/repos/a/b")

    assert exc_info.value.code == "rate_limited"
    assert sleep_delays == [0.25, 0.5]


@pytest.mark.asyncio
async def test_404_raises_not_found_without_retrying() -> None:
    attempts = 0

    def handler(_: httpx.Request) -> httpx.Response:
        nonlocal attempts
        attempts += 1
        return httpx.Response(404, json={"message": "Not Found"})

    transport = httpx.MockTransport(handler)
    async with httpx.AsyncClient(transport=transport) as http_client:
        client = GitHubClient(settings=Settings(), http_client=http_client)
        with pytest.raises(GitHubNotFoundError) as exc_info:
            await client.get_json("/repos/missing/repo")

    assert attempts == 1
    assert exc_info.value.code == "not_found"
    assert "404" in exc_info.value.message


@pytest.mark.asyncio
async def test_401_bad_token_raises_auth_error_clearly() -> None:
    attempts = 0

    def handler(_: httpx.Request) -> httpx.Response:
        nonlocal attempts
        attempts += 1
        return httpx.Response(401, json={"message": "Bad credentials"})

    transport = httpx.MockTransport(handler)
    async with httpx.AsyncClient(transport=transport) as http_client:
        client = GitHubClient(
            settings=Settings(github_token="bad-token"),
            http_client=http_client,
        )
        with pytest.raises(GitHubAuthError) as exc_info:
            await client.get_json("/repos/octocat/hello-world")

    assert attempts == 1
    assert exc_info.value.code == "unauthorized"
    assert "GITHUB_TOKEN" in exc_info.value.message
    assert "bad-token" not in exc_info.value.message


@pytest.mark.asyncio
async def test_tool_returns_structured_404_error_via_github_client() -> None:
    def handler(_: httpx.Request) -> httpx.Response:
        return httpx.Response(404, json={"message": "Not Found"})

    transport = httpx.MockTransport(handler)
    async with httpx.AsyncClient(transport=transport) as http_client:
        client = GitHubClient(settings=Settings(), http_client=http_client)
        result = await fetch_open_pull_requests("octocat/does-not-exist", github_client=client)

    assert "error" in result
    assert result["error"]["code"] == "not_found"
