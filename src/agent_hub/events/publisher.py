"""Event publisher: atomic seq assignment and append with one Lua script (LLD 04 section 3.3)."""

from __future__ import annotations

import asyncio
import json
import time
from typing import Any, Protocol

from pydantic import BaseModel
from redis.asyncio import Redis
from redis.exceptions import RedisError

from agent_hub.common.errors import DependencyUnavailable
from agent_hub.common.time import to_rfc3339, utcnow
from agent_hub.events.archiver import EventArchiver
from agent_hub.events.envelope import (
    NOT_ARCHIVED,
    TERMINAL_TYPES,
    EventType,
    seq_key,
    stream_key,
    validate_payload,
)
from agent_hub.observability.metrics import event_publish_seconds, events_published_total
from agent_hub.store.records import EventRecord

PUBLISH_LUA = """
local seq = redis.call('INCR', KEYS[1])
redis.call('XADD', KEYS[2], 'MAXLEN', '~', ARGV[5], '0-' .. seq,
           'tenant_id', ARGV[1], 'type', ARGV[2], 'ts', ARGV[3], 'payload', ARGV[4])
if ARGV[6] == '1' then
  redis.call('EXPIRE', KEYS[1], ARGV[7]); redis.call('EXPIRE', KEYS[2], ARGV[7])
end
return seq
"""


class EventPublisher(Protocol):
    async def publish(
        self, tenant_id: str, run_id: str, type_: EventType, payload: BaseModel | dict[str, Any]
    ) -> int: ...

    def delta_writer(self, tenant_id: str, run_id: str, message_id: str) -> DeltaWriter: ...


class RedisEventPublisher:
    def __init__(
        self,
        redis: Redis,
        archiver: EventArchiver | None,
        *,
        maxlen: int = 20_000,
        ttl_s: int = 86_400,
        delta_flush_ms: int = 50,
        retry_budget_s: float = 10.0,
    ) -> None:
        self._redis = redis
        self._script = redis.register_script(PUBLISH_LUA)
        self._archiver = archiver
        self._maxlen = maxlen
        self._ttl = ttl_s
        self._delta_flush_ms = delta_flush_ms
        self._retry_budget = retry_budget_s

    async def publish(
        self, tenant_id: str, run_id: str, type_: EventType, payload: BaseModel | dict[str, Any]
    ) -> int:
        body = validate_payload(type_, payload)
        terminal = type_ in TERMINAL_TYPES
        ts = utcnow()
        if terminal and self._archiver is not None:
            await self._archiver.flush()
        started = time.perf_counter()
        seq = await self._eval_with_retry(
            tenant_id, run_id, type_, ts_iso=to_rfc3339(ts) or "", body=body, terminal=terminal
        )
        event_publish_seconds.observe(time.perf_counter() - started)
        events_published_total.labels(type=type_.value).inc()
        if self._archiver is not None and type_ not in NOT_ARCHIVED:
            self._archiver.add(
                EventRecord(
                    tenant_id=tenant_id, run_id=run_id, seq=seq, type=type_.value, ts=ts, payload=body
                )
            )
            if terminal:
                await self._archiver.flush()
        return seq

    async def _eval_with_retry(
        self,
        tenant_id: str,
        run_id: str,
        type_: EventType,
        *,
        ts_iso: str,
        body: dict[str, Any],
        terminal: bool,
    ) -> int:
        deadline = time.monotonic() + self._retry_budget
        delay = 0.1
        args = [
            tenant_id,
            type_.value,
            ts_iso,
            json.dumps(body, separators=(",", ":")),
            self._maxlen,
            "1" if terminal else "0",
            self._ttl,
        ]
        while True:
            try:
                return int(await self._script(keys=[seq_key(run_id), stream_key(run_id)], args=args))
            except RedisError as exc:
                if time.monotonic() + delay > deadline:
                    raise DependencyUnavailable("Event bus is unavailable.") from exc
                await asyncio.sleep(delay)
                delay = min(delay * 2, 2.0)

    def delta_writer(self, tenant_id: str, run_id: str, message_id: str) -> DeltaWriter:
        return DeltaWriter(self, tenant_id, run_id, message_id, flush_ms=self._delta_flush_ms)


class DeltaWriter:
    """Buffers tokens; flushes every ``flush_ms`` or 64 characters, whichever comes first."""

    MAX_CHARS = 64

    def __init__(
        self, publisher: EventPublisher, tenant_id: str, run_id: str, message_id: str, *, flush_ms: int = 50
    ) -> None:
        self._publisher = publisher
        self._tenant_id = tenant_id
        self._run_id = run_id
        self.message_id = message_id
        self._interval = flush_ms / 1000
        self._buffer: list[str] = []
        self._chars = 0
        self._last_flush = time.monotonic()

    async def write(self, text: str) -> None:
        if not text:
            return
        self._buffer.append(text)
        self._chars += len(text)
        if self._chars >= self.MAX_CHARS or time.monotonic() - self._last_flush >= self._interval:
            await self.flush()

    async def flush(self) -> None:
        self._last_flush = time.monotonic()
        if not self._buffer:
            return
        text, self._buffer, self._chars = "".join(self._buffer), [], 0
        await self._publisher.publish(
            self._tenant_id,
            self._run_id,
            EventType.ASSISTANT_DELTA,
            {"message_id": self.message_id, "text": text},
        )
