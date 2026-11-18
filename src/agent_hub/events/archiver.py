"""Batch archive of events into ``run_events`` (LLD 04 section 3.4).

Batches flush every 500 ms or 100 events, and synchronously before a terminal event is
published. A failed batch is retried 3 times, then dropped (events stay in Redis for 24 h).
"""

from __future__ import annotations

import asyncio
import contextlib
from collections.abc import Sequence
from typing import Protocol

from agent_hub.observability.logging import get_logger
from agent_hub.observability.metrics import event_archive_failures_total
from agent_hub.store.records import EventRecord

log = get_logger(__name__)


class EventSink(Protocol):
    async def insert_many(self, events: Sequence[EventRecord]) -> None: ...


class EventArchiver:
    def __init__(
        self,
        sink: EventSink,
        *,
        flush_interval_s: float = 0.5,
        max_batch: int = 100,
        retries: int = 3,
        retry_delay_s: float = 0.2,
    ) -> None:
        self._sink = sink
        self._interval = flush_interval_s
        self._max_batch = max_batch
        self._retries = retries
        self._retry_delay = retry_delay_s
        self._buffer: list[EventRecord] = []
        self._lock = asyncio.Lock()
        self._wake = asyncio.Event()
        self._task: asyncio.Task[None] | None = None

    def add(self, record: EventRecord) -> None:
        self._buffer.append(record)
        if len(self._buffer) >= self._max_batch:
            self._wake.set()

    async def flush(self) -> None:
        async with self._lock:
            while self._buffer:
                batch, self._buffer = self._buffer[: self._max_batch], self._buffer[self._max_batch :]
                await self._write(batch)

    async def _write(self, batch: list[EventRecord]) -> None:
        for attempt in range(self._retries + 1):
            try:
                await self._sink.insert_many(batch)
                return
            except Exception:
                if attempt == self._retries:
                    event_archive_failures_total.inc()
                    log.warning("event_archive_failed", events=len(batch), exc_info=True)
                    return
                await asyncio.sleep(self._retry_delay * (2**attempt))

    async def _loop(self) -> None:
        while True:
            with contextlib.suppress(TimeoutError):
                await asyncio.wait_for(self._wake.wait(), timeout=self._interval)
            self._wake.clear()
            await self.flush()

    def start(self) -> None:
        if self._task is None:
            self._task = asyncio.create_task(self._loop(), name="event-archiver")

    async def stop(self) -> None:
        if self._task is not None:
            self._task.cancel()
            with contextlib.suppress(asyncio.CancelledError):
                await self._task
            self._task = None
        await self.flush()
