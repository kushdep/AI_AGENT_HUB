"""Per-tenant, per-tool call quotas (LLD 11 section 4, step 5)."""

from __future__ import annotations

import time
from collections.abc import Callable, Mapping

from redis.asyncio import Redis

from agent_hub.common.tool_specs import tool_pattern_matches

DEFAULT_LIMIT = 600


def limit_for(limits: Mapping[str, int], tool_name: str) -> int:
    """Exact name first, then the most specific pattern, then ``*``."""
    if tool_name in limits:
        return limits[tool_name]
    patterns = sorted(
        (p for p in limits if p != "*" and tool_pattern_matches(p, tool_name)), key=len, reverse=True
    )
    if patterns:
        return limits[patterns[0]]
    return limits.get("*", DEFAULT_LIMIT)


class ToolQuota:
    def __init__(self, redis: Redis, clock: Callable[[], float] = time.time) -> None:
        self._redis = redis
        self._clock = clock

    async def consume(self, tenant_id: str, tool_name: str, limit: int) -> tuple[bool, int]:
        """``(within_limit, seconds_until_next_window)``; raises on Redis errors."""
        now = self._clock()
        minute = int(now // 60)
        key = f"hub:tenant:{tenant_id}:toolrate:{tool_name}:{minute}"
        async with self._redis.pipeline(transaction=True) as pipe:
            pipe.incr(key)
            pipe.expire(key, 120)
            count, _ = await pipe.execute()
        return int(count) <= limit, max(1, 60 - int(now % 60))
