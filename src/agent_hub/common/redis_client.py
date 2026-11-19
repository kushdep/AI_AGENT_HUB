"""Shared Redis client construction.

redis-py 8 defaults ``socket_timeout`` to 5 seconds. Stream consumers block ``XREADGROUP``
for up to 5 seconds on an idle queue, so with the default the client gives up just before
Redis answers, logs a read failure and drops the connection. The read timeout must stay
comfortably above the longest ``BLOCK`` any consumer uses.
"""

from __future__ import annotations

from redis.asyncio import Redis

# Longest consumer BLOCK is 5_000 ms (worker, tool executor, webhook dispatcher).
REDIS_SOCKET_TIMEOUT_S = 30.0
REDIS_CONNECT_TIMEOUT_S = 5.0


def connect_redis(url: str) -> Redis:
    return Redis.from_url(
        url,
        socket_timeout=REDIS_SOCKET_TIMEOUT_S,
        socket_connect_timeout=REDIS_CONNECT_TIMEOUT_S,
    )
