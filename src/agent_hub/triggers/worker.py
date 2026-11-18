"""Event consumer/reconciliation and a separate cron leader process."""

from __future__ import annotations

import asyncio
import contextlib
import secrets
import socket
import time
from typing import Any

from redis.exceptions import ResponseError

from agent_hub.observability.logging import get_logger
from agent_hub.triggers.service import STREAM

log = get_logger(__name__)


async def run_events(service: Any, stop: asyncio.Event) -> None:
    consumer = socket.gethostname() + "-" + secrets.token_hex(4)
    try:
        await service.redis.xgroup_create(STREAM, "event-ingestors", id="0", mkstream=True)
    except ResponseError as exc:
        if "BUSYGROUP" not in str(exc):
            raise
    last = 0.0
    while not stop.is_set():
        try:
            if time.monotonic() - last > 30:
                for tenant, id_ in await service.store.pending("receipts"):
                    try:
                        await service.dispatch(tenant, id_)
                    except Exception:
                        log.warning("trigger_dispatch_deferred", receipt_id=id_, exc_info=True)
                last = time.monotonic()
            recovered = await service.redis.xautoclaim(
                STREAM, "event-ingestors", consumer, 60000, "0-0", count=20
            )
            entries = recovered[1]
            if not entries:
                rows = await service.redis.xreadgroup(
                    "event-ingestors", consumer, {STREAM: ">"}, count=20, block=1000
                )
                entries = rows[0][1] if rows else []
            for message_id, raw in entries:
                data = {
                    (k.decode() if isinstance(k, bytes) else k): (v.decode() if isinstance(v, bytes) else v)
                    for k, v in raw.items()
                }
                try:
                    await service.dispatch(data["tenant_id"], data["receipt_id"])
                except Exception:
                    log.warning("trigger_dispatch_deferred", receipt_id=data.get("receipt_id"), exc_info=True)
                else:
                    await service.redis.xack(STREAM, "event-ingestors", message_id)
        except asyncio.CancelledError:
            raise
        except Exception:
            log.warning("event_consumer_retry", exc_info=True)
            with contextlib.suppress(TimeoutError):
                await asyncio.wait_for(stop.wait(), 1)


async def run_schedules(service: Any, stop: asyncio.Event) -> None:
    owner = socket.gethostname() + "-" + secrets.token_hex(4)
    key = "hub:scheduler:leader"
    while not stop.is_set():
        try:
            acquired = await service.redis.set(key, owner, nx=True, ex=60)
            if not acquired:
                acquired = await service.redis.eval(
                    "if redis.call('GET',KEYS[1])==ARGV[1] then "
                    "return redis.call('EXPIRE',KEYS[1],60) else return 0 end",
                    1,
                    key,
                    owner,
                )
            if acquired:
                await service.tick()
        except asyncio.CancelledError:
            raise
        except Exception:
            log.warning("scheduler_tick_failed", exc_info=True)
        with contextlib.suppress(TimeoutError):
            await asyncio.wait_for(stop.wait(), 5)
