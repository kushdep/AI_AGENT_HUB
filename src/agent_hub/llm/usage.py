"""Usage accounting (LLD 06 section 3.5). Cost comes from LiteLLM's response header."""

from __future__ import annotations

import contextlib
from contextvars import ContextVar
from dataclasses import dataclass
from typing import Any

import httpx

from agent_hub.common.run_types import Usage, add_usage, empty_usage

__all__ = ["CallMeta", "Usage", "add_usage", "capture_response_headers", "current_call", "empty_usage"]

COST_HEADER = "x-litellm-response-cost"
CALL_ID_HEADER = "x-litellm-call-id"


@dataclass
class CallMeta:
    cost_usd: float = 0.0
    litellm_call_id: str | None = None


current_call: ContextVar[CallMeta | None] = ContextVar("current_llm_call", default=None)


async def capture_response_headers(response: httpx.Response) -> None:
    """httpx response hook; runs in the task that issued the request."""
    meta = current_call.get()
    if meta is None:
        return
    raw_cost = response.headers.get(COST_HEADER)
    if raw_cost:
        with contextlib.suppress(ValueError):
            meta.cost_usd = float(raw_cost)
    meta.litellm_call_id = response.headers.get(CALL_ID_HEADER) or meta.litellm_call_id


def usage_from_metadata(usage_metadata: dict[str, Any] | None, cost_usd: float) -> Usage:
    data = usage_metadata or {}
    return {
        "input_tokens": int(data.get("input_tokens", 0)),
        "output_tokens": int(data.get("output_tokens", 0)),
        "llm_calls": 1,
        "cost_usd": cost_usd,
    }
