"""Durable knowledge consumer; pending jobs survive process loss."""

from __future__ import annotations

import asyncio
import os
import secrets
import signal
import socket
import time

from redis.exceptions import ResponseError

from agent_hub.common.redis_client import connect_redis
from agent_hub.common.settings import Settings
from agent_hub.knowledge.service import INGEST_STREAM, KnowledgeService
from agent_hub.observability.logging import get_logger

log = get_logger(__name__)
GROUP = "knowledge-workers"


async def consume(service: KnowledgeService, stop: asyncio.Event) -> None:
    redis = service.redis
    consumer = f"knowledge-{socket.gethostname()}-{os.getpid()}-{secrets.token_hex(3)}"
    try:
        await redis.xgroup_create(INGEST_STREAM, GROUP, id="0", mkstream=True)
    except ResponseError as exc:
        if "BUSYGROUP" not in str(exc):
            raise
    last_sweep = 0.0
    while not stop.is_set():
        if time.monotonic() - last_sweep > 30:
            for job in await service.store.pending_jobs():
                await service.enqueue(job["tenant_id"], job)
            last_sweep = time.monotonic()
        recovered = await redis.xautoclaim(INGEST_STREAM, GROUP, consumer, 60000, "0-0", count=1)
        entries = recovered[1]
        if not entries:
            messages = await redis.xreadgroup(GROUP, consumer, {INGEST_STREAM: ">"}, count=1, block=1000)
            entries = messages[0][1] if messages else []
        for message_id, fields in entries:
            data = {
                (k.decode() if isinstance(k, bytes) else k): (v.decode() if isinstance(v, bytes) else v)
                for k, v in fields.items()
            }
            tenant, id_, gen = data["tenant_id"], data["document_id"], int(data["generation"])
            lock = f"hub:ingest:{id_}:{gen}:lease"
            if not await redis.set(lock, consumer, nx=True, ex=180):
                continue
            try:
                async with asyncio.timeout(120):
                    await service.ingest(tenant, id_, gen)
            except asyncio.CancelledError:
                raise
            except Exception as exc:
                await service.store.fail(tenant, id_, gen, type(exc).__name__)
                log.warning("knowledge_ingest_failed", document_id=id_, error=type(exc).__name__)
            else:
                log.info("knowledge_ingested", document_id=id_)
            finally:
                await redis.delete(lock)
            await redis.xack(INGEST_STREAM, GROUP, message_id)


async def run_knowledge_worker(settings: Settings) -> None:
    from agent_hub.knowledge.factory import build_knowledge
    from agent_hub.store.db import Database
    from agent_hub.store.repositories import SettingsStore
    from agent_hub.tenancy.settings import TenantSettingsService

    settings.require("knowledge-worker")
    assert settings.database_url and settings.redis_url and settings.kek
    db = Database(settings.database_url, pool_size=settings.db_pool_size)
    redis = connect_redis(settings.redis_url)
    tenant_settings = TenantSettingsService(SettingsStore(db), redis)
    service = build_knowledge(settings, db, redis, tenant_settings)
    stop = asyncio.Event()
    for sig in (signal.SIGTERM, signal.SIGINT):
        asyncio.get_running_loop().add_signal_handler(sig, stop.set)
    from agent_hub.observability.health_server import HealthServer

    async def ready() -> dict[str, bool]:
        await db.ping()
        return {"redis": bool(await redis.ping())}

    health = HealthServer(settings.internal_port, ready)
    await health.start()
    try:
        await consume(service, stop)
    finally:
        await health.stop()
        await service.models.aclose()
        if service.documents:
            await service.documents.aclose()
        await db.close()
        await redis.aclose()
