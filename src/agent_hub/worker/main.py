"""Worker process bootstrap and signal handling (LLD 05 section 2)."""

from __future__ import annotations

import asyncio
import contextlib
import os
import secrets
import signal
import socket

import httpx

from agent_hub.audit.writer import AuditWriter
from agent_hub.common.crypto import KeyRing
from agent_hub.common.redis_client import connect_redis
from agent_hub.common.settings import Settings
from agent_hub.events.archiver import EventArchiver
from agent_hub.events.publisher import RedisEventPublisher
from agent_hub.graphs.registry import GraphRegistry
from agent_hub.llm.aliases import AliasResolver
from agent_hub.llm.client import LiteLLMModelClient
from agent_hub.llm.keys import KeyCache
from agent_hub.observability.health_server import HealthServer
from agent_hub.observability.langfuse import LangfuseCallbacks
from agent_hub.observability.logging import configure_logging, get_logger
from agent_hub.observability.tracing import setup_tracing
from agent_hub.plugins import memory_service
from agent_hub.runs.approval_resume import ApprovalRunResumer
from agent_hub.runs.maintenance import RunMaintenance
from agent_hub.runs.manager import RunManager
from agent_hub.runs.queue import RunQueue
from agent_hub.store.db import Database, with_driver
from agent_hub.store.extensions import ExtensionStore
from agent_hub.store.governance_repositories import ApprovalStore
from agent_hub.store.repositories import (
    AgentStore,
    EventStore,
    LlmKeyStore,
    RunStore,
    SessionStore,
    SettingsStore,
    TenantStore,
)
from agent_hub.store.run_tree import RunTreeStore
from agent_hub.tenancy.llm_keys import LlmKeyService
from agent_hub.tenancy.settings import TenantSettingsService
from agent_hub.tools.factory import build_tool_stack
from agent_hub.worker.consumer import Consumer
from agent_hub.worker.executor import RunExecutor
from agent_hub.worker.maintenance import MaintenanceLoop

log = get_logger(__name__)


class _Durations:
    def __init__(self, settings: TenantSettingsService) -> None:
        self._settings = settings

    async def max_run_duration_s(self, tenant_id: str) -> int:
        return (await self._settings.get(tenant_id)).max_run_duration_s


async def run_worker(settings: Settings) -> None:
    settings.require("worker")
    assert settings.redis_url and settings.database_url and settings.lg_database_url and settings.kek
    configure_logging("worker", settings.log_level, settings.version)
    setup_tracing(settings.otel_service_name or "agent-hub-worker", settings.otel_exporter_otlp_endpoint)
    worker_id = f"{socket.gethostname()}-{os.getpid()}-{secrets.token_hex(3)}"

    from langgraph.checkpoint.postgres.aio import AsyncPostgresSaver
    from psycopg.rows import dict_row
    from psycopg_pool import AsyncConnectionPool

    redis = connect_redis(settings.redis_url)
    db = Database(settings.database_url, pool_size=settings.db_pool_size)
    lg_pool = AsyncConnectionPool(
        with_driver(settings.lg_database_url, None),
        max_size=settings.lg_pool_size,
        kwargs={
            "autocommit": True,
            "prepare_threshold": 0,
            "row_factory": dict_row,
            "options": "-c search_path=lg",
        },
        open=False,
    )
    await lg_pool.open()

    tenant_settings = TenantSettingsService(
        SettingsStore(db), redis, ttl_s=settings.tenant_settings_cache_ttl_s
    )
    archiver = EventArchiver(EventStore(db))
    publisher = RedisEventPublisher(
        redis,
        archiver,
        maxlen=settings.events_stream_maxlen,
        ttl_s=settings.events_ttl_s,
        delta_flush_ms=settings.events_delta_flush_ms,
    )
    queue = RunQueue(
        redis,
        stream_maxlen=settings.runs_stream_maxlen,
        lease_ttl_s=settings.run_lease_ttl_s,
        fair=settings.fair_queue_enabled,
    )
    await queue.ensure_group()
    from agent_hub.webhooks.outbox import WebhookOutbox, WebhookQueue

    webhook_outbox = WebhookOutbox(WebhookQueue(redis))
    runs, sessions, agents, tenants = RunStore(db), SessionStore(db), AgentStore(db), TenantStore(db)
    manager = RunManager(
        runs,
        sessions,
        agents,
        tenant_settings,
        queue,
        publisher,
        max_attempts=settings.run_max_attempts,
        webhook_outbox=webhook_outbox,
        tree=RunTreeStore(db),
    )
    keys = LlmKeyService(
        LlmKeyStore(db), tenants, KeyRing.parse(settings.kek), cache_ttl_s=settings.llm_key_cache_ttl_s
    )
    models = LiteLLMModelClient(
        base_url=settings.litellm_base_url,
        aliases=AliasResolver.load(settings.model_aliases_path),
        keys=KeyCache(keys),
        settings=tenant_settings,
        read_timeout_s=settings.llm_read_timeout_s,
        stream_idle_timeout_s=settings.llm_stream_idle_timeout_s,
    )
    registry = GraphRegistry(AsyncPostgresSaver(lg_pool), cache_size=settings.graph_cache_size)  # type: ignore[arg-type]
    registry.load_plugins()
    audit = AuditWriter(db.tenant_session)
    tool_stack = build_tool_stack(settings, db, redis, tenant_settings, audit)
    await tool_stack.queue.ensure_group()
    approvals = tool_stack.approvals(
        ApprovalStore(db), tenant_settings, audit, resumer=ApprovalRunResumer(queue)
    )
    executor = RunExecutor(
        manager=manager,
        queue=queue,
        registry=registry,
        models=models,
        events=publisher,
        specs=agents,
        tenants=tenants,
        sessions=sessions,
        settings=tenant_settings,
        worker_id=worker_id,
        langfuse=LangfuseCallbacks(
            settings.langfuse_host,
            settings.langfuse_public_key,
            settings.langfuse_secret_key,
            settings.langfuse_sample_rate,
        ),
        tool_registry=tool_stack.registry,
        policy=tool_stack.policy,
        tools=tool_stack.gateway,
        approvals=approvals,
        memory=memory_service(settings, ExtensionStore(db)),
    )
    consumer = Consumer(
        queue=queue,
        manager=manager,
        executor=executor,
        worker_id=worker_id,
        concurrency=settings.worker_concurrency,
        heartbeat_s=settings.run_heartbeat_s,
        reclaim_idle_ms=settings.run_reclaim_idle_ms,
        recovery_interval_s=settings.run_recovery_interval_s,
    )
    maintenance = MaintenanceLoop(
        queue=queue,
        maintenance=RunMaintenance(runs, queue),
        reconcile_children=manager.reconcile_children,
        durations=_Durations(tenant_settings),
        worker_id=worker_id,
    )
    probe = httpx.AsyncClient(timeout=1)

    async def readiness() -> dict[str, bool]:
        checks = {"postgres": False, "redis": False, "litellm": False, "consumer": consumer.running}
        with contextlib.suppress(Exception):
            await asyncio.wait_for(db.ping(), 1)
            checks["postgres"] = True
        with contextlib.suppress(Exception):
            checks["redis"] = bool(await asyncio.wait_for(redis.ping(), 1))
        with contextlib.suppress(Exception):
            response = await probe.get(f"{settings.litellm_base_url.rstrip('/')}/health/liveliness")
            checks["litellm"] = response.status_code == 200
        return checks

    health = HealthServer(settings.internal_port, readiness)
    await health.start()
    archiver.start()

    stop = asyncio.Event()
    loop = asyncio.get_running_loop()
    for sig in (signal.SIGTERM, signal.SIGINT):
        loop.add_signal_handler(sig, stop.set)

    consume_task = asyncio.create_task(consumer.consume(stop), name="consumer")
    background = [
        asyncio.create_task(consumer.recover(stop), name="recovery"),
        asyncio.create_task(maintenance.run(stop), name="maintenance"),
        asyncio.create_task(tenant_settings.listen_for_invalidations(), name="settings-invalidation"),
    ]
    log.info("worker_started", worker_id=worker_id, concurrency=settings.worker_concurrency)
    await stop.wait()
    log.info("worker_stopping", active_runs=consumer.active)
    consume_task.cancel()
    with contextlib.suppress(asyncio.CancelledError):
        await consume_task
    await consumer.drain(settings.worker_shutdown_grace_s)
    for task in background:
        task.cancel()
    await asyncio.gather(*background, return_exceptions=True)
    await archiver.stop()
    await health.stop()
    await probe.aclose()
    await models.aclose()
    await lg_pool.close()
    await db.close()
    await redis.aclose()
    log.info("worker_stopped")
