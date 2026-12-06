"""API process bootstrap: wires services and serves the public and internal apps."""

from __future__ import annotations

import asyncio
import contextlib
from typing import Any

import httpx
import uvicorn

from agent_hub.api.app import create_app, create_internal_app
from agent_hub.api.idempotency import IdempotencyStore
from agent_hub.api.services import Services
from agent_hub.audit.reader import AuditReader
from agent_hub.audit.writer import AuditWriter
from agent_hub.common.crypto import KeyRing
from agent_hub.common.egress import EgressPolicy
from agent_hub.common.pagination import CursorCodec
from agent_hub.common.redis_client import connect_redis
from agent_hub.common.settings import Settings
from agent_hub.events.archiver import EventArchiver
from agent_hub.events.fanout import EventFanout
from agent_hub.events.publisher import RedisEventPublisher
from agent_hub.events.reader import EventReader
from agent_hub.extensions import build_extensions
from agent_hub.graphs.registry import GraphRegistry
from agent_hub.identity.authenticator import Authenticator
from agent_hub.identity.roles import RoleMapping
from agent_hub.identity.verifiers import JwksVerifier, ServiceTokenVerifier, SharedSecretVerifier
from agent_hub.knowledge.factory import build_knowledge
from agent_hub.llm.aliases import AliasResolver
from agent_hub.observability.logging import configure_logging
from agent_hub.observability.tracing import setup_tracing
from agent_hub.runs.approval_resume import ApprovalRunResumer
from agent_hub.runs.manager import RunManager
from agent_hub.runs.queue import RunQueue
from agent_hub.store.backend import open_database, store_classes
from agent_hub.tenancy.litellm_admin import LiteLLMAdmin
from agent_hub.tenancy.llm_keys import LlmKeyService
from agent_hub.tenancy.resolver import CachedTenantResolver
from agent_hub.tenancy.settings import TenantSettingsService
from agent_hub.tools.executor.artifacts import DocServiceClient
from agent_hub.tools.factory import build_tool_stack
from agent_hub.tools.search.admin import SearchAdminService
from agent_hub.webhooks.outbox import WebhookOutbox, WebhookQueue
from agent_hub.webhooks.service import WebhookService
from agent_hub.workflows.llm import ModelLlmCaller
from agent_hub.workflows.runner import WorkflowRunner
from agent_hub.workflows.spec import load_workflows

BIND_ALL = "0.0.0.0"  # noqa: S104  containers publish ports explicitly


def build_services(settings: Settings, *, partner_only: bool = False) -> Services:
    assert settings.redis_url and settings.kek
    redis = connect_redis(settings.redis_url)
    db = open_database(settings, "app", with_platform=True)
    S = store_classes(db)
    http = httpx.AsyncClient(timeout=httpx.Timeout(10, connect=2))

    verifier: ServiceTokenVerifier
    if settings.identity_verifier == "jwks" and not partner_only:
        assert settings.gateway_jwks_url and settings.gateway_issuer
        verifier = JwksVerifier(
            settings.gateway_jwks_url,
            issuer=settings.gateway_issuer,
            audience=settings.gateway_audience,
            allowed_subjects=settings.allowed_subjects,
            http=http,
        )
    else:
        verifier = SharedSecretVerifier(
            [] if partner_only else settings.token_hashes, gateway_id=settings.gateway_id
        )

    tenants = S.TenantStore(db)
    resolver = CachedTenantResolver(tenants, ttl_s=settings.tenant_cache_ttl_s)
    tenant_settings = TenantSettingsService(
        S.SettingsStore(db), redis, ttl_s=settings.tenant_settings_cache_ttl_s
    )
    archiver = EventArchiver(S.EventStore(db))
    publisher = RedisEventPublisher(
        redis,
        archiver,
        maxlen=settings.events_stream_maxlen,
        ttl_s=settings.events_ttl_s,
        delta_flush_ms=settings.events_delta_flush_ms,
    )
    reader = EventReader(redis, S.EventStore(db))
    fanout = EventFanout(
        redis, reader, readers=settings.fanout_readers, buffer=settings.fanout_subscriber_buffer
    )
    queue = RunQueue(redis, stream_maxlen=settings.runs_stream_maxlen, lease_ttl_s=settings.run_lease_ttl_s)
    webhook_queue = WebhookQueue(redis)
    webhook_outbox = WebhookOutbox(webhook_queue)
    run_store, sessions, agents = S.RunStore(db), S.SessionStore(db), S.AgentStore(db)
    # Direct mode (D-056) has no LiteLLM: team/key provisioning, rotation and revocation are no-ops.
    litellm = settings.llm_backend == "litellm"
    admin = (
        LiteLLMAdmin(settings.litellm_base_url, settings.litellm_admin_key, http=http)
        if litellm and settings.litellm_admin_key and not partner_only
        else None
    )
    llm_keys = LlmKeyService(
        S.LlmKeyStore(db),
        tenants,
        KeyRing.parse(settings.kek),
        admin=admin,
        cache_ttl_s=settings.llm_key_cache_ttl_s,
        provisioning=litellm,
    )
    audit = AuditWriter(db.tenant_session)
    tool_stack = build_tool_stack(settings, db, redis, tenant_settings, audit)
    approvals = tool_stack.approvals(
        S.ApprovalStore(db), tenant_settings, audit, resumer=ApprovalRunResumer(queue)
    )
    doc_client: DocServiceClient | None = None
    artifact_repo: Any = None
    if settings.artifacts_enabled:
        assert settings.doc_service_url and settings.doc_service_api_key
        doc_client = DocServiceClient(
            settings.doc_service_url,
            settings.doc_service_api_key,
            timeout_s=settings.doc_service_timeout_s,
        )
        artifact_repo = S.ArtifactRepo(db)
    knowledge_service = build_knowledge(settings, db, redis, tenant_settings)
    background: list[asyncio.Task[None]] = []
    stopping = asyncio.Event()

    async def readiness() -> dict[str, bool]:
        checks = {"mongo": False, "redis": False}
        with contextlib.suppress(Exception):
            await asyncio.wait_for(db.ping(), 1)
            checks["mongo"] = True
        with contextlib.suppress(Exception):
            checks["redis"] = bool(await asyncio.wait_for(redis.ping(), 1))
        if settings.artifacts_enabled and settings.doc_service_url:
            checks["doc_service"] = False
            with contextlib.suppress(Exception):
                from urllib.parse import urlparse

                parsed = urlparse(settings.doc_service_url)
                host = parsed.hostname or "localhost"
                port = parsed.port or (443 if parsed.scheme == "https" else 80)
                _reader, writer = await asyncio.wait_for(asyncio.open_connection(host, port), 1)
                writer.close()
                with contextlib.suppress(Exception):
                    await writer.wait_closed()
                checks["doc_service"] = True
        return checks

    async def start() -> None:
        archiver.start()
        fanout.start()
        await queue.ensure_group()
        await webhook_queue.ensure_group()
        await tool_stack.queue.ensure_group()
        background.append(asyncio.create_task(tenant_settings.listen_for_invalidations()))
        background.append(asyncio.create_task(tool_stack.registry.listen(stopping)))

    async def stop() -> None:
        stopping.set()
        for task in background:
            task.cancel()
        await asyncio.gather(*background, return_exceptions=True)
        await fanout.stop()
        await archiver.stop()
        if doc_client is not None:
            await doc_client.aclose()
        await knowledge_service.models.aclose()
        if knowledge_service.documents:
            await knowledge_service.documents.aclose()
        await http.aclose()
        await db.close()
        await redis.aclose()

    run_manager = RunManager(
        run_store,
        sessions,
        agents,
        tenant_settings,
        queue,
        publisher,
        max_attempts=settings.run_max_attempts,
        webhook_outbox=webhook_outbox,
        tree=S.RunTreeStore(db),
    )
    extensions = build_extensions(settings, db, redis, run_manager, tool_stack.credentials, audit)
    graph_registry = GraphRegistry(None)
    graph_registry.load_plugins()
    direct_tools = tool_stack.direct(approvals, tenant_settings)
    files = S.FileStore(db)
    return Services(
        settings=settings,
        authenticator=Authenticator(
            verifier,
            RoleMapping.load(settings.role_mapping_path),
            resolver,
            platform_tenant_ref=settings.platform_tenant_ref,
        ),
        runs=run_manager,
        extensions=extensions,
        run_store=run_store,
        sessions=sessions,
        agents=agents,
        tenants=tenants,
        tenant_resolver=resolver,
        tenant_settings=tenant_settings,
        llm_keys=llm_keys,
        aliases=AliasResolver.load(settings.model_aliases_path),
        events=reader,
        fanout=fanout,
        cursors=CursorCodec(
            (settings.cursor_signing_key or __import__("secrets").token_urlsafe(32)).encode()
        ),
        idempotency=IdempotencyStore(redis),
        readiness=readiness,
        knowledge=knowledge_service,
        agent_registry=S.AgentRegistryStore(db),
        graph_registry=graph_registry,
        registry_tools=tool_stack.registry,
        tools=direct_tools,
        workflows=WorkflowRunner(
            load_workflows(settings.workflows_dir),
            tools=direct_tools,
            audit=audit,
            runs=run_manager,
            run_store=run_store,
            # The knowledge Model Client follows HUB_LLM_BACKEND, so llm: steps can run on a local model.
            llm=ModelLlmCaller(knowledge_service.models, agents),
            files=files,
        ),
        files=files,
        format_profiles=S.FormatProfileStore(db),
        service_history=S.ServiceHistoryStore(db, settings.service_history_database),
        tool_admin=tool_stack.admin(),
        search_admin=SearchAdminService(
            settings=tenant_settings,
            credentials=tool_stack.credentials,
            direct_tools=direct_tools,
            audit=audit,
        ),
        approvals=approvals,
        webhooks=WebhookService(
            S.WebhookStore(db),
            db,
            tenant_settings,
            KeyRing.parse(settings.kek),
            EgressPolicy.from_settings(
                settings.egress_allow_private, max_redirects=settings.egress_max_redirects, env=settings.env
            ),
            webhook_outbox,
            audit=audit,
        ),
        audit_reader=AuditReader(S.AuditStore(db)),
        audit_exports=S.AuditExportStore(db),
        artifact_repo=artifact_repo,
        doc_service=doc_client,
        startup=[start],
        shutdown=[stop],
    )


async def run_api(settings: Settings) -> None:
    settings.require("api")
    configure_logging("api", settings.log_level, settings.version)
    setup_tracing(settings.otel_service_name or "agent-hub-api", settings.otel_exporter_otlp_endpoint)
    services = build_services(settings)
    public = uvicorn.Server(
        uvicorn.Config(
            create_app(services),
            host=BIND_ALL,
            port=settings.api_port,
            log_config=None,
            access_log=False,
            proxy_headers=True,
            timeout_graceful_shutdown=30,
        )
    )
    internal = uvicorn.Server(
        uvicorn.Config(
            create_internal_app(services),
            host=BIND_ALL,
            port=settings.internal_port,
            log_config=None,
            access_log=False,
            lifespan="off",
        )
    )
    internal_task = asyncio.create_task(internal.serve())
    try:
        await public.serve()
    finally:
        internal.should_exit = True
        await internal_task
