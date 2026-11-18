"""Executor-scoped retrieval cache (LLD 20 section 3.1)."""

from __future__ import annotations

from collections.abc import Awaitable, Callable, Sequence
from typing import Any

from agent_hub.tools.context import ToolExecContext


class _CacheSkip(Exception):
    """Do not persist error payloads."""


async def cached_call(
    ctx: ToolExecContext,
    *,
    namespace: str,
    key_parts: Sequence[Any],
    ttl_s: float,
    credential_names: Sequence[str],
    producer: Callable[[], Awaitable[dict[str, Any]]],
) -> tuple[dict[str, Any], bool]:
    if ctx.exec_context.cache == "bypass" or ttl_s <= 0 or ctx.cache is None:
        return await producer(), False

    async def guarded() -> dict[str, Any]:
        value = await producer()
        if value.get("failed"):
            raise _CacheSkip()
        return value

    try:
        result = await ctx.cache.get_or_set(
            namespace,
            list(key_parts),
            ttl_s,
            guarded,
            max_entries=100,
            credential_names=credential_names,
        )
    except _CacheSkip:
        return await producer(), False
    return result.value, result.status == "hit"
