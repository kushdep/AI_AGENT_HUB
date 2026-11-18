"""Consume ``hub:webhooks`` and drive delivery attempts (LLD 17 section 5)."""

from __future__ import annotations

import asyncio
import contextlib
import time
from collections.abc import Awaitable, Callable
from datetime import timedelta

from agent_hub.common.time import utcnow
from agent_hub.observability.logging import bound_context, get_logger
from agent_hub.observability.metrics import webhook_backlog, webhook_subscriptions_disabled_total
from agent_hub.store.governance_repositories import WebhookStore
from agent_hub.store.records import WebhookDeliveryRecord, WebhookSubscriptionRecord
from agent_hub.webhooks.dispatcher.sender import WebhookSender
from agent_hub.webhooks.models import (
    BACKOFF_S,
    DISABLE_AFTER_FAILURES,
    MAX_ATTEMPTS,
    PER_SUBSCRIPTION_CONCURRENCY,
)
from agent_hub.webhooks.outbox import DeliveryMessage, WebhookQueue, backoff_seconds

log = get_logger(__name__)

SUB_SEM_PREFIX = "hub:sem:webhook:"


class WebhookConsumer:
    def __init__(
        self,
        *,
        queue: WebhookQueue,
        store: WebhookStore,
        sender: WebhookSender,
        dispatcher_id: str,
        concurrency: int = 200,
        reclaim_idle_ms: int = 60_000,
        recovery_interval_s: float = 15,
        move_interval_s: float = 0.5,
        block_ms: int = 5000,
        stale_sweep_interval_s: float = 30,
    ) -> None:
        self._queue = queue
        self._store = store
        self._sender = sender
        self._dispatcher_id = dispatcher_id
        self._concurrency = concurrency
        self._reclaim_idle_ms = reclaim_idle_ms
        self._recovery_interval_s = recovery_interval_s
        self._move_interval_s = move_interval_s
        self._block_ms = block_ms
        self._stale_sweep_interval_s = stale_sweep_interval_s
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

    def spawn(self, msg: DeliveryMessage) -> asyncio.Task[None]:
        task = asyncio.create_task(self.handle(msg), name=f"wh-{msg.delivery_id}")
        self._tasks.add(task)
        task.add_done_callback(self._done)
        self._refresh_capacity()
        return task

    def _done(self, task: asyncio.Task[None]) -> None:
        self._tasks.discard(task)
        self._refresh_capacity()
        if not task.cancelled() and task.exception() is not None:
            log.error("webhook_task_crashed", exc_info=task.exception())

    async def _acquire_sub_slot(self, subscription_id: str, delivery_id: str) -> bool:
        key = f"{SUB_SEM_PREFIX}{subscription_id}"
        redis = self._queue.redis
        now = int(time.time() * 1000)
        await redis.zremrangebyscore(key, 0, now)
        if await redis.zscore(key, delivery_id) is not None:
            return True
        if int(await redis.zcard(key)) >= PER_SUBSCRIPTION_CONCURRENCY:
            return False
        await redis.zadd(key, {delivery_id: now + 60_000})
        return True

    async def _release_sub_slot(self, subscription_id: str, delivery_id: str) -> None:
        await self._queue.redis.zrem(f"{SUB_SEM_PREFIX}{subscription_id}", delivery_id)

    async def handle(self, msg: DeliveryMessage) -> None:
        with bound_context(tenant_id=msg.tenant_id, delivery_id=msg.delivery_id):
            delivery = await self._store.get_delivery(msg.tenant_id, msg.delivery_id)
            if delivery is None:
                await self._queue.ack(msg.msg_id)
                return
            if not await self._acquire_sub_slot(delivery.subscription_id, msg.delivery_id):
                await self._queue.schedule_delayed(msg, int(time.time() * 1000) + 1000)
                await self._queue.ack(msg.msg_id)
                return
            try:
                sub = await self._store.get(msg.tenant_id, delivery.subscription_id)
                if sub is None or not sub.enabled:
                    return
                claimed = await self._store.transition_delivery(
                    msg.tenant_id,
                    msg.delivery_id,
                    to="delivering",
                    allowed_from=["pending", "failed"],
                    values={},
                )
                if claimed is None:
                    return
                outcome = await self._sender.deliver(sub, claimed)
                await self._apply_outcome(msg, sub, claimed, outcome)
            finally:
                await self._release_sub_slot(delivery.subscription_id, msg.delivery_id)
        await self._queue.ack(msg.msg_id)

    async def _apply_outcome(
        self,
        msg: DeliveryMessage,
        sub: WebhookSubscriptionRecord,
        delivery: WebhookDeliveryRecord,
        outcome: dict[str, object],
    ) -> None:
        if outcome.get("ok"):
            await self._store.transition_delivery(
                msg.tenant_id,
                delivery.id,
                to="succeeded",
                allowed_from=["delivering"],
                values={"delivered_at": utcnow(), "last_status_code": outcome.get("status")},
            )
            await self._store.record_outcome(msg.tenant_id, sub.id, success=True)
            return

        status_code = outcome.get("status")
        attempt = delivery.attempt + 1
        if status_code == 410:
            await self._disable(sub, "receiver_gone")
            await self._store.transition_delivery(
                msg.tenant_id,
                delivery.id,
                to="dead",
                allowed_from=["delivering"],
                values={
                    "attempt": attempt,
                    "last_status_code": status_code,
                    "last_error": "receiver returned 410",
                },
            )
            return

        if attempt >= MAX_ATTEMPTS:
            await self._store.transition_delivery(
                msg.tenant_id,
                delivery.id,
                to="dead",
                allowed_from=["delivering"],
                values={
                    "attempt": attempt,
                    "last_status_code": status_code,
                    "last_error": str(outcome.get("detail") or outcome.get("error")),
                },
            )
        else:
            due = utcnow() + timedelta(seconds=backoff_seconds(attempt, BACKOFF_S))
            await self._store.transition_delivery(
                msg.tenant_id,
                delivery.id,
                to="failed",
                allowed_from=["delivering"],
                values={
                    "attempt": attempt,
                    "next_attempt_at": due,
                    "last_status_code": status_code,
                    "last_error": str(outcome.get("detail") or outcome.get("error")),
                },
            )
            await self._queue.schedule_delayed(msg, int(due.timestamp() * 1000))

        failures = await self._store.record_outcome(msg.tenant_id, sub.id, success=False)
        if failures >= DISABLE_AFTER_FAILURES:
            await self._disable(sub, "consecutive_failures")

    async def _disable(self, sub: WebhookSubscriptionRecord, reason: str) -> None:
        await self._store.update(
            sub.tenant_id,
            sub.id,
            {"enabled": False, "disabled_reason": reason, "updated_at": utcnow()},
        )
        webhook_subscriptions_disabled_total.labels(reason=reason).inc()

    async def consume(self, stop: asyncio.Event) -> None:
        self.running = True
        try:
            while not stop.is_set():
                await self._capacity.wait()
                free = self._concurrency - self.active
                try:
                    messages = await self._queue.read(
                        self._dispatcher_id, count=free, block_ms=self._block_ms
                    )
                except asyncio.CancelledError:
                    raise
                except Exception:
                    log.warning("webhook_queue_read_failed", exc_info=True)
                    await asyncio.sleep(1)
                    continue
                for msg in messages:
                    self.spawn(msg)
        finally:
            self.running = False

    async def recover_once(self) -> int:
        reclaimed = await self._queue.autoclaim(self._dispatcher_id, self._reclaim_idle_ms, count=10)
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
        await self._every(stop, self._recovery_interval_s, self.recover_once, "webhook_recover")

    async def move_due(self, stop: asyncio.Event) -> None:
        await self._every(stop, self._move_interval_s, self._queue.move_due, "webhook_move_due")

    async def refresh_metrics(self, stop: asyncio.Event) -> None:
        async def _metrics() -> None:
            pending = await self._queue.pending_count()
            delayed = await self._queue.delayed_count()
            webhook_backlog.set(pending + delayed)

        await self._every(stop, 10, _metrics, "webhook_metrics")

    async def sweep_pending(self, stop: asyncio.Event) -> None:
        async def _sweep() -> None:
            rows = await self._store.find_stale(30, max_rows=200)
            for row in rows:
                await self._queue.publish(row.tenant_id, row.delivery_id)

        await self._every(stop, self._stale_sweep_interval_s, _sweep, "webhook_pending_sweep")

    async def drain(self, grace_s: float) -> None:
        if not self._tasks:
            return
        await asyncio.wait(set(self._tasks), timeout=grace_s)
