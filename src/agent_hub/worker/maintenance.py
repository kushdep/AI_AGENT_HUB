"""Maintenance leader loop (LLD 03 section 5.4): one worker at a time holds ``hub:lock:maintenance``."""

from __future__ import annotations

import asyncio
import contextlib
import time
from collections.abc import Awaitable, Callable

from agent_hub.observability.logging import get_logger
from agent_hub.observability.metrics import queue_runnable_depth, stream_pending
from agent_hub.runs.maintenance import MaxDurationProvider, RunMaintenance
from agent_hub.runs.queue import RUNS_STREAM, RunQueue

log = get_logger(__name__)


class MaintenanceLoop:
    def __init__(
        self,
        *,
        queue: RunQueue,
        maintenance: RunMaintenance,
        durations: MaxDurationProvider,
        worker_id: str,
        clock: Callable[[], float] = time.monotonic,
        reconcile_children: Callable[[], Awaitable[object]] | None = None,
    ) -> None:
        self._queue = queue
        self._maintenance = maintenance
        self._durations = durations
        self._worker_id = worker_id
        self._clock = clock
        self._reconcile_children = reconcile_children
        self._last_run: dict[str, float] = {}
        self.is_leader = False

    def _due(self, name: str, interval_s: float) -> bool:
        now = self._clock()
        if now - self._last_run.get(name, float("-inf")) >= interval_s:
            self._last_run[name] = now
            return True
        return False

    async def _task(self, name: str, interval_s: float, fn: Callable[[], Awaitable[object]]) -> None:
        if not self._due(name, interval_s):
            return
        try:
            await fn()
        except asyncio.CancelledError:
            raise
        except Exception:
            log.warning("maintenance_task_failed", task=name, exc_info=True)

    async def tick(self) -> None:
        self.is_leader = await self._queue.try_lead(self._worker_id)
        if not self.is_leader:
            return
        if self._reconcile_children:
            await self._task("child_fanin", 5, self._reconcile_children)
        await self._task("delayed_mover", 1, self._maintenance.move_delayed)
        await self._task("orphan_queued", 30, self._maintenance.requeue_orphans)
        await self._task("stream_metrics", 15, self._record_pending)
        await self._task("stale_inflight", 300, lambda: self._maintenance.clean_inflight(self._durations))
        await self._task("partitions", 86_400, self._maintenance.ensure_partitions)

    async def _record_pending(self) -> None:
        depth = await self._queue.pending_count()
        stream_pending.labels(stream=RUNS_STREAM).set(depth)
        queue_runnable_depth.set(depth)

    async def run(self, stop: asyncio.Event) -> None:
        while not stop.is_set():
            try:
                await self.tick()
            except asyncio.CancelledError:
                raise
            except Exception:
                log.warning("maintenance_tick_failed", exc_info=True)
            with contextlib.suppress(TimeoutError):
                await asyncio.wait_for(stop.wait(), timeout=1)
