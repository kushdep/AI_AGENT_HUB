"""Trigger processes need the application DB and Redis, with no gateway or model-admin secrets."""

from __future__ import annotations

import asyncio
import contextlib
import signal
from typing import Any

from agent_hub.common.redis_client import connect_redis
from agent_hub.common.settings import Settings
from agent_hub.events.archiver import EventArchiver
from agent_hub.events.publisher import RedisEventPublisher
from agent_hub.memory.service import MemoryService
from agent_hub.observability.health_server import HealthServer
from agent_hub.observability.logging import configure_logging
from agent_hub.runs.manager import RunManager
from agent_hub.runs.queue import RunQueue
from agent_hub.store.db import Database
from agent_hub.store.extensions import ExtensionStore
from agent_hub.store.repositories import AgentStore, EventStore, RunStore, SessionStore, SettingsStore
from agent_hub.store.run_tree import RunTreeStore
from agent_hub.tenancy.settings import TenantSettingsService
from agent_hub.triggers.service import TriggerService
from agent_hub.triggers.worker import run_events, run_schedules
from agent_hub.webhooks.outbox import WebhookOutbox, WebhookQueue


async def run_process(settings: Settings, kind: Any) -> None:
    settings.require(kind)
    configure_logging(kind, settings.log_level, settings.version)
    assert settings.database_url and settings.redis_url
    db = Database(settings.database_url, pool_size=settings.db_pool_size)
    redis = connect_redis(settings.redis_url)
    archiver = EventArchiver(EventStore(db))
    queue = RunQueue(redis, stream_maxlen=settings.runs_stream_maxlen)
    publisher = RedisEventPublisher(redis, archiver)
    store = ExtensionStore(db)
    service = TriggerService(
        store,
        RunManager(
            RunStore(db),
            SessionStore(db),
            AgentStore(db),
            TenantSettingsService(SettingsStore(db), redis),
            queue,
            publisher,
            tree=RunTreeStore(db),
            webhook_outbox=WebhookOutbox(WebhookQueue(redis)),
        ),
        redis,
    )
    stop = asyncio.Event()
    for sig in (signal.SIGTERM, signal.SIGINT):
        asyncio.get_running_loop().add_signal_handler(sig, stop.set)

    async def ready() -> dict[str, bool]:
        checks = {"postgres": False, "redis": False}
        with contextlib.suppress(Exception):
            await asyncio.wait_for(db.ping(), 1)
            checks["postgres"] = True
        with contextlib.suppress(Exception):
            checks["redis"] = bool(await asyncio.wait_for(redis.ping(), 1))
        return checks

    async def retention() -> None:
        while not stop.is_set():
            with contextlib.suppress(Exception):
                await MemoryService(store).purge()
            with contextlib.suppress(TimeoutError):
                await asyncio.wait_for(stop.wait(), 60)

    health = HealthServer(settings.internal_port, ready)
    archiver.start()
    await queue.ensure_group()
    await health.start()
    cleanup = asyncio.create_task(retention())
    try:
        await (run_events(service, stop) if kind == "event-ingestor" else run_schedules(service, stop))
    finally:
        stop.set()
        cleanup.cancel()
        await asyncio.gather(cleanup, return_exceptions=True)
        await health.stop()
        await archiver.stop()
        await db.close()
        await redis.aclose()
