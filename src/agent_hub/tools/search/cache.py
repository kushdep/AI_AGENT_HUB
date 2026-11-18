"""Provider cache on top of ``ctx.cache`` (LLD 19 section 4)."""

from __future__ import annotations

from collections.abc import Awaitable, Callable, Sequence
from typing import Any

from agent_hub.tools.context import ToolExecContext
from agent_hub.tools.search.config import SearchConfig
from agent_hub.tools.search.contracts import ProviderRequest


def cache_key_parts(req: ProviderRequest, descriptor_fields: Sequence[str]) -> list[Any]:
    mapping = req.model_dump()
    parts: list[Any] = [req.provider_id]
    for field in descriptor_fields:
        if field == "base_url":
            parts.append(req.provider_config.base_url)
        elif field == "mode":
            parts.append(req.provider_config.mode)
        elif field == "region":
            parts.append(req.provider_config.region)
        else:
            parts.append(mapping.get(field))
    return parts


async def cached_provider_call(
    ctx: ToolExecContext,
    config: SearchConfig,
    req: ProviderRequest,
    *,
    key_fields: Sequence[str],
    credential_names: Sequence[str],
    producer: Callable[[], Awaitable[dict[str, Any]]],
) -> tuple[dict[str, Any], bool]:
    ttl = config.cache_ttl_s
    if ctx.exec_context.cache == "bypass" or ttl <= 0 or ctx.cache is None:
        return await producer(), False
    namespace = f"web.search:{req.provider_id}"

    async def guarded() -> dict[str, Any]:
        value = await producer()
        if value.get("error"):
            raise _CacheSkip()
        return value

    try:
        result = await ctx.cache.get_or_set(
            namespace,
            cache_key_parts(req, key_fields),
            ttl,
            guarded,
            max_entries=100,
            credential_names=credential_names,
        )
    except _CacheSkip:
        return await producer(), False
    return result.value, result.status == "hit"


class _CacheSkip(Exception):
    """Do not persist error payloads."""
