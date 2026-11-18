"""Consumer loop and crash recovery for ``hub:runs`` (LLD 03 sections 5.2 and 5.3, LLD 05)."""

from __future__ import annotations

import asyncio
import contextlib

from agent_hub.observability.logging import bound_context, get_logger
from agent_hub.observability.metrics import worker_active_runs, worker_slots_free
from agent_hub.runs.manager import RunManager
from agent_hub.runs.models import Claimed, Deferred, Duplicate, NotRunnable, RunMessage
from agent_hub.runs.queue import RunQueue
from agent_hub.worker.executor import RunExecutor
from agent_hub.worker.heartbeat import heartbeat

log = get_logger(__name__)


class Consumer:
    def __init__(
        self,
        *,
        queue: RunQueue,
        manager: RunManager,
        executor: RunExecutor,
        worker_id: str,
        concurrency: int = 20,
        heartbeat_s: float = 10,
        reclaim_idle_ms: int = 60_000,
        recovery_interval_s: float = 15,
        block_ms: int = 5000,
    ) -> None:
        self._queue = queue
        self._manager = manager
        self._executor = executor
        self._worker_id = worker_id
        self._concurrency = concurrency
        self._heartbeat_s = heartbeat_s
        self._reclaim_idle_ms = reclaim_idle_ms
        self._recovery_interval_s = recovery_interval_s
        self._block_ms = block_ms
        self._tasks: set[asyncio.Task[None]] = set()
        self._capacity = asyncio.Event()
        self._capacity.set()
        self.running = False

    @property
    def active(self) -> int:
        return len(self._tasks)

    def _update_gauges(self) -> None:
        worker_active_runs.set(self.active)
        worker_slots_free.set(max(0, self._concurrency - self.active))
        if self.active < self._concurrency:
            self._capacity.set()
        else:
            self._capacity.clear()

    def _spawn(self, msg: RunMessage) -> None:
        task = asyncio.create_task(self.handle(msg), name=f"run-{msg.run_id}")
        self._tasks.add(task)
        task.add_done_callback(self._done)
        self._update_gauges()

    def _done(self, task: asyncio.Task[None]) -> None:
        self._tasks.discard(task)
        self._update_gauges()
        if not task.cancelled() and task.exception() is not None:
            log.error("run_task_crashed", exc_info=task.exception())

    async def handle(self, msg: RunMessage) -> None:
        with bound_context(tenant_id=msg.tenant_id, run_id=msg.run_id, request_id=msg.request_id or None):
            result = await self._manager.claim(msg, self._worker_id)
            if isinstance(result, Deferred):
                await self._manager.defer(msg, result.due_ms)
                await self._queue.ack(msg.msg_id)
                return
            if isinstance(result, Duplicate | NotRunnable):
                await self._queue.ack(msg.msg_id)
                return
            assert isinstance(result, Claimed)
            beat = asyncio.create_task(
                heartbeat(
                    self._queue,
                    tenant_id=msg.tenant_id,
                    run_id=msg.run_id,
                    msg_id=msg.msg_id,
                    worker_id=self._worker_id,
                    interval_s=self._heartbeat_s,
                )
            )
            try:
                await self._executor.execute(result.run, msg)
                await self._queue.ack(msg.msg_id)
            except asyncio.CancelledError:
                # Shutdown: keep the message pending and free the lease so another worker resumes it.
                await asyncio.shield(self._queue.release_lease(msg.run_id, self._worker_id))
                await asyncio.shield(self._queue.release_slot(msg.tenant_id, msg.run_id))
                raise
            finally:
                beat.cancel()
                with contextlib.suppress(asyncio.CancelledError):
                    await beat

    async def consume(self, stop: asyncio.Event) -> None:
        self.running = True
        try:
            while not stop.is_set():
                await self._capacity.wait()
                free = self._concurrency - self.active
                try:
                    messages = await self._queue.read(self._worker_id, count=free, block_ms=self._block_ms)
                except asyncio.CancelledError:
                    raise
                except Exception:
                    log.warning("run_queue_read_failed", exc_info=True)
                    await asyncio.sleep(1)
                    continue
                for msg in messages:
                    self._spawn(msg)
        finally:
            self.running = False

    async def recover_once(self) -> int:
        reclaimed = await self._queue.autoclaim(self._worker_id, self._reclaim_idle_ms, count=10)
        for msg in reclaimed:
            action, updated = await self._manager.recover(msg, self._worker_id)
            if action == "claim":
                self._spawn(updated)
            elif action == "ack":
                await self._queue.ack(msg.msg_id)
        return len(reclaimed)

    async def recover(self, stop: asyncio.Event) -> None:
        while not stop.is_set():
            try:
                await self.recover_once()
            except asyncio.CancelledError:
                raise
            except Exception:
                log.warning("run_recovery_failed", exc_info=True)
            with contextlib.suppress(TimeoutError):
                await asyncio.wait_for(stop.wait(), timeout=self._recovery_interval_s)

    async def drain(self, grace_s: float) -> None:
        """Waits for active runs, then cancels the rest without acknowledging their messages."""
        if self._tasks:
            _, pending = await asyncio.wait(set(self._tasks), timeout=grace_s)
            for task in pending:
                task.cancel()
            if pending:
                await asyncio.gather(*pending, return_exceptions=True)
