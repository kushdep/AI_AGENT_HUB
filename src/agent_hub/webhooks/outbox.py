"""Webhook outbox: subscription matching, delivery rows and Redis fan-out (LLD 17 section 5.1)."""

from __future__ import annotations

import contextlib
import json
import random
import time
from dataclasses import dataclass
from typing import Any

from redis.asyncio import Redis
from redis.exceptions import ResponseError
from sqlalchemy.ext.asyncio import AsyncConnection

from agent_hub.common.ids import new_id
from agent_hub.common.jsonutil import canonical_json
from agent_hub.common.time import to_rfc3339, utcnow
from agent_hub.store.governance_repositories import WebhookStore
from agent_hub.store.records import RunRecord, WebhookSubscriptionRecord
from agent_hub.webhooks.models import (
    JITTER,
    RUN_EVENTS,
    WEBHOOKS_DELAYED,
    WEBHOOKS_GROUP,
    WEBHOOKS_STREAM,
    matches,
)
from agent_hub.webhooks.resources import run_resource


def _text(value: Any) -> str:
    return value.decode() if isinstance(value, bytes) else str(value)


@dataclass(frozen=True)
class DeliveryMessage:
    tenant_id: str
    delivery_id: str
    msg_id: str = ""

    def fields(self) -> dict[str, str]:
        return {"tenant_id": self.tenant_id, "delivery_id": self.delivery_id}

    @classmethod
    def from_fields(cls, raw: dict[Any, Any], msg_id: str = "") -> DeliveryMessage:
        data = {_text(k): _text(v) for k, v in raw.items()}
        return cls(data.get("tenant_id", ""), data.get("delivery_id", ""), msg_id=msg_id)


MOVE_DUE = """
local due = redis.call('ZRANGEBYSCORE', KEYS[1], 0, ARGV[1], 'LIMIT', 0, tonumber(ARGV[2]))
for _, member in ipairs(due) do
  local msg = cjson.decode(member)
  local fields = {}
  for k, v in pairs(msg) do
    table.insert(fields, k); table.insert(fields, tostring(v))
  end
  redis.call('XADD', KEYS[2], 'MAXLEN', '~', ARGV[3], '*', unpack(fields))
  redis.call('ZREM', KEYS[1], member)
end
return #due
"""


class WebhookQueue:
    def __init__(self, redis: Redis, *, stream_maxlen: int = 1_000_000) -> None:
        self.redis = redis
        self._maxlen = stream_maxlen
        self._move_due = redis.register_script(MOVE_DUE)

    async def ensure_group(self) -> None:
        try:
            await self.redis.xgroup_create(WEBHOOKS_STREAM, WEBHOOKS_GROUP, id="$", mkstream=True)
        except ResponseError as exc:
            if "BUSYGROUP" not in str(exc):
                raise

    async def publish(self, tenant_id: str, delivery_id: str) -> str:
        fields: dict[Any, Any] = DeliveryMessage(tenant_id, delivery_id).fields()
        msg_id = await self.redis.xadd(
            WEBHOOKS_STREAM,
            fields,
            maxlen=self._maxlen,
            approximate=True,
        )
        return _text(msg_id)

    async def publish_many(self, tenant_id: str, delivery_ids: list[str]) -> None:
        for delivery_id in delivery_ids:
            # Orphan delivery rows are swept by maintenance (LLD 17 section 5.3).
            with contextlib.suppress(Exception):
                await self.publish(tenant_id, delivery_id)

    async def read(self, consumer: str, count: int, block_ms: int) -> list[DeliveryMessage]:
        block = block_ms if block_ms > 0 else None
        result: Any = await self.redis.xreadgroup(
            WEBHOOKS_GROUP, consumer, {WEBHOOKS_STREAM: ">"}, count=count, block=block
        )
        return [
            DeliveryMessage.from_fields(fields, msg_id=_text(msg_id))
            for _, entries in result or []
            for msg_id, fields in entries
        ]

    async def autoclaim(self, consumer: str, min_idle_ms: int, count: int = 10) -> list[DeliveryMessage]:
        result = await self.redis.xautoclaim(
            WEBHOOKS_STREAM, WEBHOOKS_GROUP, consumer, min_idle_ms, "0-0", count=count
        )
        entries = result[1] if len(result) > 1 else []
        return [DeliveryMessage.from_fields(f, msg_id=_text(m)) for m, f in entries if f]

    async def ack(self, msg_id: str) -> None:
        if msg_id:
            await self.redis.xack(WEBHOOKS_STREAM, WEBHOOKS_GROUP, msg_id)

    async def schedule_delayed(self, message: DeliveryMessage, due_ms: int) -> None:
        member = json.dumps(message.fields(), sort_keys=True)
        await self.redis.zadd(WEBHOOKS_DELAYED, {member: due_ms})

    async def move_due(self, limit: int = 200) -> int:
        now_ms = int(time.time() * 1000)
        return int(
            await self._move_due(
                keys=[WEBHOOKS_DELAYED, WEBHOOKS_STREAM],
                args=[now_ms, limit, self._maxlen],
            )
        )

    async def pending_count(self) -> int:
        try:
            info = await self.redis.xpending(WEBHOOKS_STREAM, WEBHOOKS_GROUP)
            return int(info.get("pending", 0) if isinstance(info, dict) else info[0])
        except ResponseError:
            return 0

    async def delayed_count(self) -> int:
        return int(await self.redis.zcard(WEBHOOKS_DELAYED))


def run_event_data(run: RunRecord, *, max_output_bytes: int = 65_536) -> dict[str, Any]:
    data = run_resource(run)
    output = data.get("output")
    if output is not None:
        encoded = canonical_json(output).encode()
        if len(encoded) > max_output_bytes:
            data = {**data, "output": None, "output_truncated": True}
    return data


class WebhookOutbox:
    def __init__(self, queue: WebhookQueue) -> None:
        self._queue = queue

    async def publish(self, tenant_id: str, delivery_ids: list[str]) -> None:
        await self._queue.publish_many(tenant_id, delivery_ids)

    @staticmethod
    def _context(run: RunRecord) -> dict[str, Any]:
        return {"agent_id": run.agent_id, "mode": run.mode, "labels": run.labels or {}, "tool": None}

    async def enqueue_run(
        self, conn: AsyncConnection, tenant_id: str, run: RunRecord, event: str
    ) -> list[str]:
        return await self._enqueue(conn, tenant_id, event, run_event_data(run), self._context(run))

    async def enqueue_event(
        self,
        conn: AsyncConnection,
        tenant_id: str,
        event: str,
        data: dict[str, Any],
        context: dict[str, Any],
    ) -> list[str]:
        return await self._enqueue(conn, tenant_id, event, data, context)

    @staticmethod
    async def enqueue_subscription(
        conn: AsyncConnection, sub: WebhookSubscriptionRecord, event: str, data: dict[str, Any]
    ) -> str:
        now = utcnow()
        delivery_id = new_id("whd")
        body = {
            "id": delivery_id,
            "event": event,
            "tenant_id": sub.tenant_id,
            "created_at": to_rfc3339(now),
            "data": data,
        }
        await WebhookOutbox._persist_deliveries(
            conn,
            [
                {
                    "id": delivery_id,
                    "tenant_id": sub.tenant_id,
                    "subscription_id": sub.id,
                    "event": event,
                    "payload": body,
                    "status": "pending",
                    "attempt": 0,
                    "created_at": now,
                }
            ],
        )
        return delivery_id

    @staticmethod
    async def _subs_for_event(
        conn: AsyncConnection, tenant_id: str, event: str
    ) -> list[WebhookSubscriptionRecord]:
        if hasattr(conn, "subs"):
            return [
                s for s in conn.subs.values() if s.tenant_id == tenant_id and s.enabled and event in s.events
            ]
        rows = await WebhookStore.enabled_for_event(conn, event)
        return [s for s in rows if s.tenant_id == tenant_id]

    @staticmethod
    async def _persist_deliveries(conn: AsyncConnection, rows: list[dict[str, Any]]) -> None:
        inserter = getattr(conn, "insert_deliveries_rows", None)
        if inserter is not None:
            await inserter(rows)
            return
        await WebhookStore.insert_deliveries(conn, rows)

    @staticmethod
    async def _enqueue(
        conn: AsyncConnection, tenant_id: str, event: str, data: dict[str, Any], context: dict[str, Any]
    ) -> list[str]:
        subs = await WebhookOutbox._subs_for_event(conn, tenant_id, event)
        matched = [sub for sub in subs if matches(sub.filters or {}, context)]
        if not matched:
            return []
        now = utcnow()
        body = {
            "event": event,
            "tenant_id": tenant_id,
            "created_at": to_rfc3339(now),
            "data": data,
        }
        rows: list[dict[str, Any]] = []
        delivery_ids: list[str] = []
        for sub in matched:
            delivery_id = new_id("whd")
            delivery_ids.append(delivery_id)
            rows.append(
                {
                    "id": delivery_id,
                    "tenant_id": tenant_id,
                    "subscription_id": sub.id,
                    "event": event,
                    "payload": {**body, "id": delivery_id},
                    "status": "pending",
                    "attempt": 0,
                    "created_at": now,
                }
            )
        await WebhookOutbox._persist_deliveries(conn, rows)
        return delivery_ids

    @staticmethod
    def event_for_run_status(status: str) -> str | None:
        return RUN_EVENTS.get(status)


class RunTerminalHook:
    def __init__(self, outbox: WebhookOutbox, event: str, pending: list[str]) -> None:
        self._outbox = outbox
        self._event = event
        self._pending = pending

    async def __call__(self, conn: AsyncConnection, run: RunRecord) -> None:
        self._pending.extend(await self._outbox.enqueue_run(conn, run.tenant_id, run, self._event))


def backoff_seconds(attempt: int, schedule: tuple[int, ...]) -> int:
    """Attempt is 1-based after a failure."""
    if attempt <= 0 or attempt > len(schedule):
        return schedule[-1]
    base = schedule[attempt - 1]
    jitter = int(base * JITTER * random.uniform(-1, 1))  # noqa: S311
    return max(1, base + jitter)
