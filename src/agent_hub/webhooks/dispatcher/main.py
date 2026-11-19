"""webhook-dispatcher process bootstrap (LLD 17 section 2)."""

from __future__ import annotations

import asyncio
import contextlib
import os
import secrets
import signal
import socket

from agent_hub.common.crypto import KeyRing
from agent_hub.common.egress import EgressPolicy, GuardedHttp
from agent_hub.common.redis_client import connect_redis
from agent_hub.common.settings import Settings
from agent_hub.observability.health_server import HealthServer
from agent_hub.observability.logging import configure_logging, get_logger
from agent_hub.observability.tracing import setup_tracing
from agent_hub.store.db import Database
from agent_hub.store.governance_repositories import WebhookStore
from agent_hub.store.repositories import SettingsStore
from agent_hub.tenancy.settings import TenantSettingsService
from agent_hub.webhooks.dispatcher.consumer import WebhookConsumer
from agent_hub.webhooks.dispatcher.sender import WebhookSender
from agent_hub.webhooks.outbox import WebhookOutbox, WebhookQueue
from agent_hub.webhooks.service import WebhookService

log = get_logger(__name__)


async def run_webhook_dispatcher(settings: Settings) -> None:
    settings.require("webhook-dispatcher")
    assert settings.database_url and settings.redis_url and settings.kek
    configure_logging("webhook-dispatcher", settings.log_level, settings.version)
    setup_tracing(
        settings.otel_service_name or "agent-hub-webhook-dispatcher", settings.otel_exporter_otlp_endpoint
    )
    dispatcher_id = f"{socket.gethostname()}-{os.getpid()}-{secrets.token_hex(3)}"

    redis = connect_redis(settings.redis_url)
    db = Database(settings.database_url, pool_size=settings.db_pool_size)
    keyring = KeyRing.parse(settings.kek)
    queue = WebhookQueue(redis)
    await queue.ensure_group()
    store = WebhookStore(db)
    tenant_settings = TenantSettingsService(
        SettingsStore(db), redis, ttl_s=settings.tenant_settings_cache_ttl_s
    )
    policy = EgressPolicy.from_settings(
        settings.egress_allow_private, max_redirects=settings.egress_max_redirects, env=settings.env
    )
    outbox = WebhookOutbox(queue)
    service = WebhookService(store, db, tenant_settings, keyring, policy, outbox)
    client = GuardedHttp(
        policy,
        timeout_s=settings.webhook_timeout_s,
        user_agent="AgentHub-Webhooks/1",
        max_response_bytes=1_048_576,
    )
    sender = WebhookSender(service=service, client=client, timeout_s=settings.webhook_timeout_s)
    consumer = WebhookConsumer(
        queue=queue,
        store=store,
        sender=sender,
        dispatcher_id=dispatcher_id,
        concurrency=settings.webhook_concurrency,
    )

    async def readiness() -> dict[str, bool]:
        checks = {"postgres": False, "redis": False, "consumer": consumer.running}
        with contextlib.suppress(Exception):
            await asyncio.wait_for(db.ping(), 1)
            checks["postgres"] = True
        with contextlib.suppress(Exception):
            checks["redis"] = bool(await asyncio.wait_for(redis.ping(), 1))
        return checks

    health = HealthServer(settings.internal_port, readiness)
    await health.start()
    stop = asyncio.Event()
    loop = asyncio.get_running_loop()
    for sig in (signal.SIGTERM, signal.SIGINT):
        loop.add_signal_handler(sig, stop.set)

    consume_task = asyncio.create_task(consumer.consume(stop), name="webhook-consumer")
    background = [
        asyncio.create_task(consumer.recover(stop), name="webhook-recovery"),
        asyncio.create_task(consumer.move_due(stop), name="webhook-move-due"),
        asyncio.create_task(consumer.refresh_metrics(stop), name="webhook-metrics"),
        asyncio.create_task(consumer.sweep_pending(stop), name="webhook-pending-sweep"),
    ]
    log.info(
        "webhook_dispatcher_started",
        dispatcher_id=dispatcher_id,
        concurrency=settings.webhook_concurrency,
    )
    await stop.wait()
    log.info("webhook_dispatcher_stopping", active_deliveries=consumer.active)
    consume_task.cancel()
    with contextlib.suppress(asyncio.CancelledError):
        await consume_task
    await consumer.drain(settings.executor_shutdown_grace_s)
    for task in background:
        task.cancel()
    await asyncio.gather(*background, return_exceptions=True)
    await client.aclose()
    await health.stop()
    await db.close()
    await redis.aclose()
    log.info("webhook_dispatcher_stopped")
