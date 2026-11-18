"""Mapping of egress and HTTP failures to tool errors, shared by adapters."""

from __future__ import annotations

from collections.abc import AsyncIterator
from contextlib import asynccontextmanager

import httpx

from agent_hub.common.egress import EgressBlocked, ResponseTooLarge, TooManyRedirects
from agent_hub.tools.errors import ToolFailure

TRANSIENT_STATUS = frozenset({429, 502, 503, 504})


@asynccontextmanager
async def egress_errors() -> AsyncIterator[None]:
    try:
        yield
    except EgressBlocked as exc:
        raise ToolFailure(
            "TOOL_TARGET_BLOCKED",
            "The target address is not allowed.",
            details={"reason": exc.reason, "hop": exc.hop},
        ) from exc
    except TooManyRedirects as exc:
        raise ToolFailure("TOOL_REMOTE_ERROR", str(exc)) from exc
    except ResponseTooLarge as exc:
        raise ToolFailure(
            "TOOL_RESULT_TOO_LARGE", "Upstream response is too large.", details={"limit_bytes": exc.limit}
        ) from exc
    except httpx.TimeoutException as exc:
        raise ToolFailure("TOOL_TIMEOUT", "Upstream request timed out.", retryable=True) from exc
    except httpx.TransportError as exc:
        raise ToolFailure(
            "TOOL_REMOTE_ERROR", f"Upstream connection failed: {type(exc).__name__}", retryable=True
        ) from exc


def status_failure(status: int, payload: object = None) -> ToolFailure:
    return ToolFailure(
        "TOOL_REMOTE_ERROR",
        f"Upstream returned HTTP {status}.",
        retryable=status in TRANSIENT_STATUS,
        payload=payload,
        details={"status": status},
    )
