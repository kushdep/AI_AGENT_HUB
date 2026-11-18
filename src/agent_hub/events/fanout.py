"""Per-process event fan-out for SSE (LLD 04 section 3.5).

``N`` reader tasks each own a shard of runs and multiplex ``XREAD BLOCK`` over up to 500 streams.
A subscriber registers first, then reads its backlog, then joins live delivery; duplicates at
the join point are dropped by ``seq``.
"""

from __future__ import annotations

import asyncio
import contextlib
import zlib
from collections.abc import AsyncIterator
from dataclasses import dataclass, field
from typing import Any

from redis.asyncio import Redis

from agent_hub.events.envelope import Event, parse_stream_entry, stream_key
from agent_hub.events.reader import EventReader
from agent_hub.observability.logging import get_logger
from agent_hub.observability.metrics import fanout_overflow_total, fanout_streams, fanout_subscribers

log = get_logger(__name__)

MAX_STREAMS_PER_READ = 500


class SubscriberOverflow(Exception):
    """The subscriber fell too far behind; the client should reconnect with ``Last-Event-ID``."""


_OVERFLOW = object()


@dataclass
class _Subscriber:
    tenant_id: str
    queue: asyncio.Queue[object]


@dataclass
class _RunStream:
    cursor: int
    subscribers: set[int] = field(default_factory=set)


class EventFanout:
    def __init__(
        self,
        redis: Redis,
        reader: EventReader,
        *,
        readers: int = 4,
        buffer: int = 1000,
        block_ms: int = 1000,
    ) -> None:
        self._redis = redis
        self._reader = reader
        self._buffer = buffer
        self._block_ms = block_ms
        self._shards: list[dict[str, _RunStream]] = [{} for _ in range(readers)]
        self._wakeups = [asyncio.Event() for _ in range(readers)]
        self._subs: dict[int, _Subscriber] = {}
        self._next_id = 0
        self._tasks: list[asyncio.Task[None]] = []

    def _shard(self, run_id: str) -> int:
        return zlib.crc32(run_id.encode()) % len(self._shards)

    def start(self) -> None:
        if not self._tasks:
            self._tasks = [
                asyncio.create_task(self._read_loop(i), name=f"event-fanout-{i}")
                for i in range(len(self._shards))
            ]

    async def stop(self) -> None:
        for task in self._tasks:
            task.cancel()
        for task in self._tasks:
            with contextlib.suppress(asyncio.CancelledError):
                await task
        self._tasks = []

    def _register(self, tenant_id: str, run_id: str, after_seq: int) -> int:
        sub_id = self._next_id
        self._next_id += 1
        self._subs[sub_id] = _Subscriber(tenant_id, asyncio.Queue(self._buffer))
        shard_index = self._shard(run_id)
        shard = self._shards[shard_index]
        stream = shard.get(run_id)
        if stream is None:
            stream = shard[run_id] = _RunStream(cursor=after_seq)
            self._wakeups[shard_index].set()
        else:
            stream.cursor = min(stream.cursor, after_seq)
        stream.subscribers.add(sub_id)
        self._update_gauges()
        return sub_id

    def _unregister(self, run_id: str, sub_id: int) -> None:
        self._subs.pop(sub_id, None)
        shard = self._shards[self._shard(run_id)]
        stream = shard.get(run_id)
        if stream is not None:
            stream.subscribers.discard(sub_id)
            if not stream.subscribers:
                del shard[run_id]
        self._update_gauges()

    def _update_gauges(self) -> None:
        fanout_subscribers.set(len(self._subs))
        fanout_streams.set(sum(len(s) for s in self._shards))

    async def subscribe(self, tenant_id: str, run_id: str, after_seq: int) -> AsyncIterator[Event]:
        """Yields events after ``after_seq`` until a terminal event. Raises ``SubscriberOverflow``."""
        sub_id = self._register(tenant_id, run_id, after_seq)
        last = after_seq
        try:
            while True:
                backlog = await self._reader.read_range(tenant_id, run_id, last, limit=500)
                for event in backlog:
                    if event.seq > last:
                        last = event.seq
                        yield event
                        if event.terminal:
                            return
                if len(backlog) < 500:
                    break
            queue = self._subs[sub_id].queue
            while True:
                item = await queue.get()
                if item is _OVERFLOW:
                    raise SubscriberOverflow()
                assert isinstance(item, Event)
                if item.seq <= last:
                    continue
                if item.seq > last + 1:
                    # Gap (for example a trimmed stream): fill it from the reader before continuing.
                    for event in await self._reader.read_range(
                        tenant_id, run_id, last, limit=item.seq - last - 1
                    ):
                        if event.seq > last:
                            last = event.seq
                            yield event
                            if event.terminal:
                                return
                last = item.seq
                yield item
                if item.terminal:
                    return
        finally:
            self._unregister(run_id, sub_id)

    def _dispatch(self, run_id: str, stream: _RunStream, tenant_id: str, event: Event) -> None:
        for sub_id in list(stream.subscribers):
            sub = self._subs.get(sub_id)
            if sub is None or sub.tenant_id != tenant_id:
                continue
            try:
                sub.queue.put_nowait(event)
            except asyncio.QueueFull:
                fanout_overflow_total.inc()
                stream.subscribers.discard(sub_id)
                while not sub.queue.empty():
                    sub.queue.get_nowait()
                sub.queue.put_nowait(_OVERFLOW)

    async def _read_loop(self, index: int) -> None:
        shard = self._shards[index]
        wakeup = self._wakeups[index]
        while True:
            if not shard:
                wakeup.clear()
                await wakeup.wait()
                continue
            run_ids = list(shard.keys())[:MAX_STREAMS_PER_READ]
            streams: dict[Any, Any] = {stream_key(r): f"0-{shard[r].cursor}" for r in run_ids}
            try:
                result: Any = await self._redis.xread(streams, count=100, block=self._block_ms)
            except asyncio.CancelledError:
                raise
            except Exception:
                log.warning("fanout_read_failed", exc_info=True)
                await asyncio.sleep(0.5)
                continue
            for key, entries in result or []:
                key_str = key.decode() if isinstance(key, bytes) else key
                run_id = key_str.split(":")[2]
                stream = shard.get(run_id)
                if stream is None:
                    continue
                for entry_id, fields in entries:
                    tenant_id, event = parse_stream_entry(run_id, entry_id, fields)
                    stream.cursor = max(stream.cursor, event.seq)
                    self._dispatch(run_id, stream, tenant_id, event)
