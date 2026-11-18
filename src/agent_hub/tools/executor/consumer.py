"""``hub:tools`` consumer loop, crash recovery and the delayed-queue mover (LLD 12 section 3.2)."""

from __future__ import annotations

import asyncio
import contextlib
from collections.abc import Awaitable, Callable

from agent_hub.observability.logging import bound_context, get_logger
from agent_hub.tools.executor.cancel import CancelRegistry
from agent_hub.tools.queue import ToolMessage, ToolQueue

log = get_logger(__name__)

Handler = Callable[[ToolMessage], Awaitable[bool]]
MAINTENANCE_LOCK = "hub:lock:tool-maintenance"


class ToolConsumer:
    def __init__(
        self,
        *,
        queue: ToolQueue,
        handlers: dict[str, Handler],
        cancels: CancelRegistry,
        executor_id: str,
        concurrency: int = 100,
        reclaim_idle_ms: int = 60_000,
        recovery_interval_s: float = 15,
        move_interval_s: float = 0.5,
        block_ms: int = 5000,
    ) -> None:
        self._queue = queue
        self._handlers = handlers
        self._cancels = cancels
        self._executor_id = executor_id
        self._concurrency = concurrency
        self._reclaim_idle_ms = reclaim_idle_ms
        self._recovery_interval_s = recovery_interval_s
        self._move_interval_s = move_interval_s
        self._block_ms = block_ms
        self._tasks: set[asyncio.Task[None]] = set()
        self._capacity = asyncio.Event()
        self._capacity.set()
        self.running = False

    @property
    def active(self) -> int:
        return len(self._tasks)

    def _refresh_capacity(self) -> None:
        if self.active < self._concurrency:
            self._capacity.set()
        else:
            self._capacity.clear()

    def spawn(self, msg: ToolMessage) -> asyncio.Task[None]:
        task = asyncio.create_task(self.handle(msg), name=f"tool-{msg.tool_call_id}")
        self._tasks.add(task)
        task.add_done_callback(self._done)
        self._refresh_capacity()
        return task

    def _done(self, task: asyncio.Task[None]) -> None:
        self._tasks.discard(task)
        self._refresh_capacity()
        if not task.cancelled() and task.exception() is not None:
            log.error("tool_task_crashed", exc_info=task.exception())

    async def handle(self, msg: ToolMessage) -> None:
        handler = self._handlers.get(msg.kind)
        if handler is None:
            log.warning("unknown_tool_message_kind", kind=msg.kind)
            await self._queue.ack(msg.msg_id)
            return
        with bound_context(
            tenant_id=msg.tenant_id, tool_call_id=msg.tool_call_id, request_id=msg.request_id or None
        ):
            if await handler(msg):
                await self._queue.ack(msg.msg_id)

    async def consume(self, stop: asyncio.Event) -> None:
        self.running = True
        try:
            while not stop.is_set():
                await self._capacity.wait()
                free = self._concurrency - self.active
                try:
                    messages = await self._queue.read(self._executor_id, count=free, block_ms=self._block_ms)
                except asyncio.CancelledError:
                    raise
                except Exception:
                    log.warning("tool_queue_read_failed", exc_info=True)
                    await asyncio.sleep(1)
                    continue
                for msg in messages:
                    self.spawn(msg)
        finally:
            self.running = False

    async def recover_once(self) -> int:
        reclaimed = await self._queue.autoclaim(self._executor_id, self._reclaim_idle_ms, count=10)
        for msg in reclaimed:
            self.spawn(msg)
        return len(reclaimed)

    async def _every(
        self, stop: asyncio.Event, interval_s: float, step: Callable[[], Awaitable[object]], name: str
    ) -> None:
        while not stop.is_set():
            try:
                await step()
            except asyncio.CancelledError:
                raise
            except Exception:
                log.warning(f"{name}_failed", exc_info=True)
            with contextlib.suppress(TimeoutError):
                await asyncio.wait_for(stop.wait(), timeout=interval_s)

    async def recover(self, stop: asyncio.Event) -> None:
        await self._every(stop, self._recovery_interval_s, self.recover_once, "tool_recovery")

    async def move_due(self, stop: asyncio.Event) -> None:
        async def step() -> None:
            if await self._queue.try_lock(MAINTENANCE_LOCK, self._executor_id, ttl_s=10):
                await self._queue.move_due()

        await self._every(stop, self._move_interval_s, step, "tool_move_due")

    async def drain(self, grace_s: float) -> None:
        """Let in-flight calls finish, then abandon the rest (no terminal write, message unacknowledged)."""
        if not self._tasks:
            return
        _, pending = await asyncio.wait(set(self._tasks), timeout=grace_s)
        if pending:
            self._cancels.shutdown_all()
            _, still = await asyncio.wait(pending, timeout=5)
            for task in still:
                task.cancel()
            await asyncio.gather(*pending, return_exceptions=True)
