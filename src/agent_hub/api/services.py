"""Service container for the api process. Tests construct it with fakes."""

from __future__ import annotations

from collections.abc import Awaitable, Callable
from dataclasses import dataclass, field
from typing import Any

from agent_hub.api.idempotency import IdempotencyStore
from agent_hub.approvals.service import ApprovalService
from agent_hub.audit.reader import AuditReader
from agent_hub.common.pagination import CursorCodec
from agent_hub.common.settings import Settings
from agent_hub.events.fanout import EventFanout
from agent_hub.events.reader import EventReader
from agent_hub.identity.authenticator import Authenticator
from agent_hub.llm.aliases import AliasResolver
from agent_hub.runs.manager import RunManager
from agent_hub.store.files import FileStore
from agent_hub.store.format_profiles import FormatProfileStore
from agent_hub.store.governance_repositories import AuditExportStore
from agent_hub.store.repositories import AgentStore, RunStore, SessionStore, TenantStore
from agent_hub.store.service_history import ServiceHistoryStore
from agent_hub.tenancy.llm_keys import LlmKeyService
from agent_hub.tenancy.resolver import CachedTenantResolver
from agent_hub.tenancy.settings import TenantSettingsService
from agent_hub.tools.admin import ToolAdminService
from agent_hub.tools.direct import DirectToolService
from agent_hub.tools.search.admin import SearchAdminService
from agent_hub.webhooks.service import WebhookService
from agent_hub.workflows.runner import WorkflowRunner


@dataclass
class Services:
    settings: Settings
    authenticator: Authenticator
    runs: RunManager
    run_store: RunStore
    sessions: SessionStore
    agents: AgentStore
    tenants: TenantStore
    tenant_resolver: CachedTenantResolver
    tenant_settings: TenantSettingsService
    llm_keys: LlmKeyService
    aliases: AliasResolver
    events: EventReader
    fanout: EventFanout
    cursors: CursorCodec
    idempotency: IdempotencyStore
    readiness: Callable[[], Awaitable[dict[str, bool]]]
    extensions: Any | None = None
    knowledge: Any | None = None
    agent_registry: Any | None = None
    graph_registry: Any | None = None
    registry_tools: Any | None = None
    tools: DirectToolService | None = None
    tool_admin: ToolAdminService | None = None
    search_admin: SearchAdminService | None = None
    approvals: ApprovalService | None = None
    audit_reader: AuditReader | None = None
    audit_exports: AuditExportStore | None = None
    artifact_repo: Any | None = None
    doc_service: Any | None = None
    webhooks: WebhookService | None = None
    workflows: WorkflowRunner | None = None
    files: FileStore | None = None
    format_profiles: FormatProfileStore | None = None
    service_history: ServiceHistoryStore | None = None
    startup: list[Callable[[], Awaitable[Any]]] = field(default_factory=list)
    shutdown: list[Callable[[], Awaitable[Any]]] = field(default_factory=list)
    sse_open: int = 0
