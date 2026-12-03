"""Pydantic models for devflow-mcp tool inputs and outputs."""

from __future__ import annotations

from pydantic import BaseModel, Field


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
