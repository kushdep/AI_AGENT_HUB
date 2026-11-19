"""tool-executor process bootstrap (LLD 12 section 3.2)."""

from __future__ import annotations

import asyncio
import contextlib
import os
import secrets
import signal
import socket
from typing import Any

from agent_hub.audit.models import AuditEmitter
from agent_hub.audit.writer import AuditWriter
from agent_hub.common.crypto import KeyRing
from agent_hub.common.egress import EgressPolicy
from agent_hub.common.redis_client import connect_redis
from agent_hub.common.settings import Settings
from agent_hub.common.tool_specs import SideEffect, ToolSource, ToolSpec
from agent_hub.events.archiver import EventArchiver
from agent_hub.events.publisher import RedisEventPublisher
from agent_hub.extensions import build_extensions
from agent_hub.knowledge.factory import build_knowledge
from agent_hub.observability.health_server import HealthServer
from agent_hub.observability.logging import configure_logging, get_logger
from agent_hub.observability.tracing import setup_tracing
from agent_hub.plugins import PluginToolAdapter
from agent_hub.policy.engine import classifier_from, classify_effect
from agent_hub.policy.grant_token import GrantSigner
from agent_hub.runs.manager import RunManager
from agent_hub.runs.queue import RunQueue
from agent_hub.store.db import Database
from agent_hub.store.repositories import AgentStore, EventStore, RunStore, SessionStore, SettingsStore
from agent_hub.store.run_tree import RunTreeStore
from agent_hub.store.tool_repositories import (
    ArtifactRepo,
    McpServerStore,
    ToolCallStore,
    ToolCredentialRepo,
    ToolSpecStore,
)
from agent_hub.tenancy.settings import TenantSettingsService
from agent_hub.tools.executor.adapters.mcp import McpAdapter
from agent_hub.tools.executor.adapters.native import NativeAdapter
from agent_hub.tools.executor.adapters.openapi import OpenApiAdapter
from agent_hub.tools.executor.artifacts import DocServiceClient, artifact_store_factory
from agent_hub.tools.executor.breaker import CircuitBreaker
from agent_hub.tools.executor.cache import CacheStore
from agent_hub.tools.executor.cancel import CancelRegistry
from agent_hub.tools.executor.consumer import ToolConsumer
from agent_hub.tools.executor.egress import EgressFactory
from agent_hub.tools.executor.limits import ToolLimits
from agent_hub.tools.executor.mcp_sync import McpSyncHandler
from agent_hub.tools.executor.runner import RunnerConfig, RunnerDeps, TerminalHook, ToolRunner
from agent_hub.tools.executor.sweeper import ArtifactSweeper
from agent_hub.tools.native.loader import load_native_tools
from agent_hub.tools.queue import ToolQueue
from agent_hub.tools.registry import ToolRegistry
from agent_hub.tools.sources.mcp_source import SdkMcpConnector

log = get_logger(__name__)
DEFAULT_MAX_RESPONSE_BYTES = 5 * 1024 * 1024


def effect_classifier() -> Any:
    natives = load_native_tools()
    classifier = classifier_from({n: t.effect_classifier for n, t in natives.items() if t.effect_classifier})

    def classify(spec: ToolSpec, args: dict[str, Any]) -> SideEffect:
        return classify_effect(classifier, spec, args)

    return classify


async def run_tool_executor(
    settings: Settings,
    *,
    audit: AuditEmitter | None = None,
    terminal_hook: TerminalHook | None = None,
) -> None:
    settings.require("tool-executor")
    assert (
        settings.executor_database_url and settings.redis_url and settings.kek and settings.grant_signing_key
    )
    configure_logging("tool-executor", settings.log_level, settings.version)
    setup_tracing(
        settings.otel_service_name or "agent-hub-tool-executor", settings.otel_exporter_otlp_endpoint
    )
    executor_id = f"{socket.gethostname()}-{os.getpid()}-{secrets.token_hex(3)}"

    redis = connect_redis(settings.redis_url)
    db = Database(settings.executor_database_url, pool_size=settings.db_pool_size)
    keyring = KeyRing.parse(settings.kek)
    queue = ToolQueue(redis, stream_maxlen=settings.tools_stream_maxlen, keyring=keyring)
    await queue.ensure_group()
    tenant_settings = TenantSettingsService(
        SettingsStore(db), redis, ttl_s=settings.tenant_settings_cache_ttl_s
    )
    specs = ToolSpecStore(db)
    registry = ToolRegistry(specs, redis=redis)
    credentials = ToolCredentialRepo(db)
    servers = McpServerStore(db)
    connector = SdkMcpConnector()
    breaker = CircuitBreaker(redis)
    cancels = CancelRegistry(queue)
    egress = EgressFactory(
        EgressPolicy.from_settings(
            settings.egress_allow_private, max_redirects=settings.egress_max_redirects, env=settings.env
        ),
        default_max_bytes=DEFAULT_MAX_RESPONSE_BYTES,
        proxy=settings.egress_proxy,
    )
    doc_client: DocServiceClient | None = None
    artifact_factory = None
    if settings.artifacts_enabled:
        assert settings.doc_service_url and settings.doc_service_api_key
        doc_client = DocServiceClient(
            settings.doc_service_url,
            settings.doc_service_api_key,
            timeout_s=settings.doc_service_timeout_s,
        )
        artifact_factory = artifact_store_factory(
            ArtifactRepo(db),
            doc_client,
            max_bytes=settings.artifact_max_bytes,
            retention_days=settings.artifact_retention_days,
        )
    knowledge_service = build_knowledge(settings, db, redis, tenant_settings)
    extension_audit = audit or AuditWriter(db.tenant_session)
    extension_archiver = EventArchiver(EventStore(db))
    extension_archiver.start()
    extension_manager = RunManager(
        RunStore(db),
        SessionStore(db),
        AgentStore(db),
        tenant_settings,
        RunQueue(redis),
        RedisEventPublisher(redis, extension_archiver),
        tree=RunTreeStore(db),
    )
    extension_services = build_extensions(
        settings, db, redis, extension_manager, credentials, extension_audit
    )
    runner = ToolRunner(
        RunnerDeps(
            calls=ToolCallStore(db),
            specs=specs,
            settings=tenant_settings,
            credentials=credentials,
            queue=queue,
            signer=GrantSigner(settings.grant_signing_key),
            breaker=breaker,
            limits=ToolLimits(queue),
            cancels=cancels,
            cache=CacheStore(
                max_entries=settings.tool_cache_max_entries,
                max_entry_bytes=settings.tool_cache_max_entry_bytes,
            ),
            adapters={
                ToolSource.NATIVE: NativeAdapter(),
                ToolSource.MCP: McpAdapter(servers, connector),
                ToolSource.OPENAPI: OpenApiAdapter(),
                ToolSource.PLUGIN: PluginToolAdapter(),
            },
            keyring=keyring,
            audit=audit or AuditWriter(db.tenant_session),
            classify=effect_classifier(),
            egress=egress,
            artifacts=artifact_factory,
            terminal_hook=terminal_hook,
            knowledge=knowledge_service,
            extensions=extension_services,
        ),
        RunnerConfig(
            executor_id=executor_id,
            inline_max_bytes=settings.tool_result_inline_max_bytes,
            artifact_max_bytes=settings.artifact_max_bytes,
        ),
    )
    mcp_sync = McpSyncHandler(
        servers=servers,
        registry=registry,
        connector=connector,
        credentials=credentials,
        keyring=keyring,
        queue=queue,
    )
    consumer = ToolConsumer(
        queue=queue,
        handlers={"call": runner.handle, "mcp_sync": mcp_sync.handle},
        cancels=cancels,
        executor_id=executor_id,
        concurrency=settings.executor_concurrency,
    )

    async def readiness() -> dict[str, bool]:
        checks = {"postgres": False, "redis": False, "consumer": consumer.running}
        with contextlib.suppress(Exception):
            await asyncio.wait_for(db.ping(), 1)
            checks["postgres"] = True
        with contextlib.suppress(Exception):
            checks["redis"] = bool(await asyncio.wait_for(redis.ping(), 1))
        if settings.artifacts_enabled and settings.doc_service_url:
            checks["doc_service"] = False
            with contextlib.suppress(Exception):
                from urllib.parse import urlparse

                parsed = urlparse(settings.doc_service_url)
                host = parsed.hostname or "localhost"
                port = parsed.port or (443 if parsed.scheme == "https" else 80)
                reader, writer = await asyncio.wait_for(asyncio.open_connection(host, port), 1)
                writer.close()
                with contextlib.suppress(Exception):
                    await writer.wait_closed()
                del reader
                checks["doc_service"] = True
        return checks

    health = HealthServer(settings.internal_port, readiness)
    await health.start()
    stop = asyncio.Event()
    loop = asyncio.get_running_loop()
    for sig in (signal.SIGTERM, signal.SIGINT):
        loop.add_signal_handler(sig, stop.set)

    consume_task = asyncio.create_task(consumer.consume(stop), name="tool-consumer")
    background = [
        asyncio.create_task(consumer.recover(stop), name="tool-recovery"),
        asyncio.create_task(consumer.move_due(stop), name="tool-move-due"),
        asyncio.create_task(cancels.listen(stop), name="tool-cancel-listener"),
        asyncio.create_task(registry.listen(stop), name="registry-invalidation"),
        asyncio.create_task(tenant_settings.listen_for_invalidations(), name="settings-invalidation"),
    ]
    if doc_client is not None:
        sweeper = ArtifactSweeper(queue, ArtifactRepo(db), doc_client, executor_id=executor_id)
        background.append(asyncio.create_task(sweeper.run(stop), name="artifact-sweeper"))
    log.info(
        "tool_executor_started",
        executor_id=executor_id,
        concurrency=settings.executor_concurrency,
        artifacts=settings.artifacts_enabled,
    )
    await stop.wait()
    log.info("tool_executor_stopping", active_calls=consumer.active)
    consume_task.cancel()
    with contextlib.suppress(asyncio.CancelledError):
        await consume_task
    await consumer.drain(settings.executor_shutdown_grace_s)
    for task in background:
        task.cancel()
    await asyncio.gather(*background, return_exceptions=True)
    await health.stop()
    if doc_client is not None:
        await doc_client.aclose()
    await extension_archiver.stop()
    await knowledge_service.models.aclose()
    if knowledge_service.documents:
        await knowledge_service.documents.aclose()
    await db.close()
    await redis.aclose()
    log.info("tool_executor_stopped")
