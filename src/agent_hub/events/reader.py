"""Replay reads with database archive fallback (LLD 04 section 5.2)."""

from __future__ import annotations

from typing import Any, Protocol

from redis.asyncio import Redis

from agent_hub.events.envelope import Event, parse_stream_entry, stream_key
from agent_hub.store.records import EventRecord


class ArchiveSource(Protocol):
    async def list_after(
        self, tenant_id: str, run_id: str, after_seq: int, limit: int
    ) -> list[EventRecord]: ...


class EventReader:
    def __init__(self, redis: Redis, archive: ArchiveSource) -> None:
        self._redis = redis
        self._archive = archive

    async def read_range(self, tenant_id: str, run_id: str, after_seq: int, limit: int = 500) -> list[Event]:
        key = stream_key(run_id)
        entries: Any = await self._redis.xrange(key, min=f"(0-{after_seq}", max="+", count=limit)
        if entries:
            first_tenant, first = parse_stream_entry(run_id, *entries[0])
            if first_tenant != tenant_id:
                return []
            if first.seq == after_seq + 1:
                return [parse_stream_entry(run_id, eid, fields)[1] for eid, fields in entries]
        elif await self._redis.exists(key):
            return []
        # Stream missing or trimmed past after_seq: the archive has everything except deltas.
        records = await self._archive.list_after(tenant_id, run_id, after_seq, limit)
        return [Event(run_id=r.run_id, seq=r.seq, type=r.type, ts=r.ts, payload=r.payload) for r in records]
