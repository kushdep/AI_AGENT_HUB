"""Caller-side tool wiring shared by the api and the worker."""

from __future__ import annotations

from dataclasses import dataclass

from redis.asyncio import Redis

from agent_hub.approvals.models import RunResumer
from agent_hub.approvals.service import ApprovalNotifier, ApprovalRepo, ApprovalService, TxAudit
from agent_hub.audit.models import AuditEmitter
from agent_hub.common.crypto import KeyRing
from agent_hub.common.settings import Settings
from agent_hub.policy.engine import PolicyEngine, SettingsSource, classifier_from
from agent_hub.policy.grant_token import GrantSigner
from agent_hub.policy.quotas import ToolQuota
from agent_hub.store.db import Database
from agent_hub.store.tool_repositories import (
    McpServerStore,
    OpenApiImportStore,
    ToolCallStore,
    ToolCredentialRepo,
    ToolGrantStore,
    ToolSpecStore,
)
from agent_hub.tools.admin import ToolAdminService
from agent_hub.tools.approval_bridge import GatewayToolBridge
from agent_hub.tools.credentials import ToolCredentialStore
from agent_hub.tools.direct import ApprovalRequester, DirectToolService
from agent_hub.tools.gateway import ToolGateway
from agent_hub.tools.native.loader import load_native_tools
from agent_hub.tools.queue import ToolQueue
from agent_hub.tools.registry import ToolRegistry


@dataclass
class ToolStack:
    registry: ToolRegistry
    policy: PolicyEngine
    gateway: ToolGateway
    queue: ToolQueue
    calls: ToolCallStore
    grants: ToolGrantStore
    credentials: ToolCredentialStore
    mcp_servers: McpServerStore
    openapi_imports: OpenApiImportStore
    audit: AuditEmitter

    def direct(
        self, approvals: ApprovalRequester | None = None, settings: SettingsSource | None = None
    ) -> DirectToolService:
        return DirectToolService(
            registry=self.registry,
            policy=self.policy,
            gateway=self.gateway,
            calls=self.calls,
            audit=self.audit,
            approvals=approvals,
            settings=settings,
        )

    def approvals(
        self,
        store: ApprovalRepo,
        tenant_settings: SettingsSource,
        audit: TxAudit,
        *,
        resumer: RunResumer | None = None,
        notifier: ApprovalNotifier | None = None,
    ) -> ApprovalService:
        return ApprovalService(
            store=store,
            bridge=GatewayToolBridge(self.registry, self.gateway, self.queue),
            policy=self.policy,
            settings=tenant_settings,
            audit=audit,
            resumer=resumer,
            notifier=notifier,
        )

    def admin(self) -> ToolAdminService:
        return ToolAdminService(
            registry=self.registry,
            policy=self.policy,
            credentials=self.credentials,
            grants=self.grants,
            mcp_servers=self.mcp_servers,
            openapi_imports=self.openapi_imports,
            queue=self.queue,
            audit=self.audit,
        )


def build_tool_stack(
    settings: Settings, db: Database, redis: Redis, tenant_settings: SettingsSource, audit: AuditEmitter
) -> ToolStack:
    assert settings.kek and settings.grant_signing_key
    keyring = KeyRing.parse(settings.kek)
    natives = load_native_tools()
    queue = ToolQueue(redis, stream_maxlen=settings.tools_stream_maxlen, keyring=keyring)
    calls = ToolCallStore(db)
    grants = ToolGrantStore(db)
    policy = PolicyEngine(
        grants=grants,
        settings=tenant_settings,
        signer=GrantSigner(settings.grant_signing_key),
        quota=ToolQuota(redis),
        classifier=classifier_from(
            {n: t.effect_classifier for n, t in natives.items() if t.effect_classifier}
        ),
        audit=audit,
    )
    return ToolStack(
        registry=ToolRegistry(ToolSpecStore(db), redis=redis),
        policy=policy,
        gateway=ToolGateway(calls, queue, audit=audit),
        queue=queue,
        calls=calls,
        grants=grants,
        credentials=ToolCredentialStore(ToolCredentialRepo(db), keyring),
        mcp_servers=McpServerStore(db),
        openapi_imports=OpenApiImportStore(db),
        audit=audit,
    )
