"""Run value types shared by runs, graphs, llm and api.

Values stored in LangGraph state are plain dicts (TypedDict) so checkpoints never depend on
importable custom classes.
"""

from __future__ import annotations

from enum import StrEnum
from typing import Any, TypedDict


class RunStatus(StrEnum):
    QUEUED = "queued"
    RUNNING = "running"
    WAITING_APPROVAL = "waiting_approval"
    WAITING_CHILDREN = "waiting_children"
    SUCCEEDED = "succeeded"
    FAILED = "failed"
    CANCELLED = "cancelled"


TERMINAL_STATUSES = frozenset({RunStatus.SUCCEEDED, RunStatus.FAILED, RunStatus.CANCELLED})
ACTIVE_STATUSES = frozenset(
    {RunStatus.QUEUED, RunStatus.RUNNING, RunStatus.WAITING_APPROVAL, RunStatus.WAITING_CHILDREN}
)


class RunMode(StrEnum):
    STREAM = "stream"
    ASYNC = "async"
    EVENT = "event"
    SCHEDULED = "scheduled"


class Usage(TypedDict):
    input_tokens: int
    output_tokens: int
    llm_calls: int
    cost_usd: float


class RunOutput(TypedDict):
    message: str
    structured: dict[str, Any] | None


def empty_usage() -> Usage:
    return {"input_tokens": 0, "output_tokens": 0, "llm_calls": 0, "cost_usd": 0.0}


USAGE_RESET: dict[str, Any] = {"__reset__": True}


def add_usage(left: Usage | None, right: Usage | dict[str, Any] | None) -> Usage:
    """LangGraph reducer for ``RunState.usage``; ``USAGE_RESET`` starts a new run's total."""
    base = left or empty_usage()
    if right is None:
        return base
    if right.get("__reset__"):
        return empty_usage()
    return {
        "input_tokens": base["input_tokens"] + int(right.get("input_tokens", 0)),
        "output_tokens": base["output_tokens"] + int(right.get("output_tokens", 0)),
        "llm_calls": base["llm_calls"] + int(right.get("llm_calls", 0)),
        "cost_usd": round(base["cost_usd"] + float(right.get("cost_usd", 0.0)), 8),
    }
