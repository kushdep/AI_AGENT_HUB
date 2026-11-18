"""Redis-backed circuit breaker (LLD 12 section 4.3).

Opens at >= 50 % transient failures over the last 60 s with at least 20 calls, or after 5
consecutive transient failures. Open for 30 s (doubling up to 5 min), then half-open with 3 probes.
Only transient failures count.
"""

from __future__ import annotations

import time
from collections.abc import Callable
from typing import Literal

from redis.asyncio import Redis

State = Literal["closed", "open", "half_open"]
WINDOW_S = 60
BUCKET_S = 10
MIN_CALLS = 20
FAILURE_RATIO = 0.5
CONSECUTIVE = 5
BASE_OPEN_S = 30
MAX_OPEN_S = 300
PROBES = 3
IDLE_TTL_S = 3600


def tool_key(tool: str) -> str:
    return f"hub:cb:{tool}"


def upstream_key(host: str) -> str:
    return f"hub:cb:upstream:{host.lower()}"


class CircuitBreaker:
    def __init__(self, redis: Redis, clock: Callable[[], float] = time.time) -> None:
        self._redis = redis
        self._clock = clock

    async def _load(self, key: str) -> dict[str, str]:
        raw = await self._redis.hgetall(key)
        return {
            (k.decode() if isinstance(k, bytes) else k): (v.decode() if isinstance(v, bytes) else v)
            for k, v in raw.items()
        }

    async def state(self, key: str) -> State:
        data = await self._load(key)
        state = data.get("state", "closed")
        if state == "open" and self._clock() - float(data.get("opened_at", 0)) >= float(
            data.get("open_s", BASE_OPEN_S)
        ):
            return "half_open"
        return state  # type: ignore[return-value]

    async def allow(self, key: str) -> bool:
        data = await self._load(key)
        state = data.get("state", "closed")
        if state == "closed":
            return True
        now = self._clock()
        if state == "open":
            if now - float(data.get("opened_at", 0)) < float(data.get("open_s", BASE_OPEN_S)):
                return False
            await self._redis.hset(key, mapping={"state": "half_open", "probes": 0, "probe_ok": 0})
        probes = int(await self._redis.hincrby(key, "probes", 1))
        await self._redis.expire(key, IDLE_TTL_S)
        return probes <= PROBES

    async def record(self, key: str, *, ok: bool, transient: bool = True) -> None:
        if not ok and not transient:
            return
        data = await self._load(key)
        state = data.get("state", "closed")
        now = self._clock()
        if state == "half_open":
            if ok:
                done = int(await self._redis.hincrby(key, "probe_ok", 1))
                if done >= PROBES:
                    await self._redis.delete(key)
                    await self._redis.hset(key, mapping={"state": "closed", "open_s": BASE_OPEN_S})
            else:
                open_s = min(float(data.get("open_s", BASE_OPEN_S)) * 2, MAX_OPEN_S)
                await self._redis.hset(key, mapping={"state": "open", "opened_at": now, "open_s": open_s})
            await self._redis.expire(key, IDLE_TTL_S)
            return
        if state == "open":
            return
        bucket = int(now // BUCKET_S)
        async with self._redis.pipeline(transaction=True) as pipe:
            pipe.hincrby(key, f"c:{bucket}", 1)
            if not ok:
                pipe.hincrby(key, f"f:{bucket}", 1)
                pipe.hincrby(key, "consecutive", 1)
            else:
                pipe.hset(key, "consecutive", 0)
            pipe.expire(key, IDLE_TTL_S)
            await pipe.execute()
        if ok:
            return
        data = await self._load(key)
        oldest = bucket - WINDOW_S // BUCKET_S + 1
        stale = [k for k in data if k[:2] in ("c:", "f:") and int(k[2:]) < oldest]
        if stale:
            await self._redis.hdel(key, *stale)
        calls = sum(int(v) for k, v in data.items() if k.startswith("c:") and int(k[2:]) >= oldest)
        failures = sum(int(v) for k, v in data.items() if k.startswith("f:") and int(k[2:]) >= oldest)
        consecutive = int(data.get("consecutive", 0))
        if consecutive >= CONSECUTIVE or (calls >= MIN_CALLS and failures / calls >= FAILURE_RATIO):
            open_s = float(data.get("open_s", BASE_OPEN_S))
            await self._redis.hset(key, mapping={"state": "open", "opened_at": now, "open_s": open_s})


class UpstreamBreaker:
    """``ToolExecContext.upstream`` for multi-provider native tools."""

    def __init__(self, breaker: CircuitBreaker) -> None:
        self._breaker = breaker

    async def allow(self, host: str) -> bool:
        return await self._breaker.allow(upstream_key(host))

    async def record(self, host: str, *, ok: bool, transient: bool = True) -> None:
        await self._breaker.record(upstream_key(host), ok=ok, transient=transient)
