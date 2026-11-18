"""Tenant tool administration (LLD 10, LLD 11): specs, MCP servers, OpenAPI imports, credentials, grants."""

from __future__ import annotations

import builtins
from datetime import datetime
from typing import Any, Literal, Protocol

from pydantic import BaseModel, ConfigDict, Field, ValidationError, field_validator

from agent_hub.audit.models import AuditActor, AuditEmitter, AuditEvent
from agent_hub.common.errors import NotFound, ToolSpecInvalid
from agent_hub.common.specs import pydantic_errors
from agent_hub.common.tool_specs import CREDENTIAL_NAME_RE, TOOL_REF_RE, ToolSpec
from agent_hub.policy.engine import PolicyEngine
from agent_hub.policy.models import ArgConstraint, CallerKind
from agent_hub.store.records import CredentialMeta, GrantRecord, McpServerRecord, OpenApiImportRecord
from agent_hub.tools.credentials import CredentialKind, ToolCredentialStore
from agent_hub.tools.gateway import request_mcp_sync
from agent_hub.tools.queue import ToolQueue
from agent_hub.tools.registry import ToolRegistry
from agent_hub.tools.sources.openapi_source import specs_from_document

MCP_SYNC_TIMEOUT_S = 60
ALL_CALLERS: tuple[CallerKind, ...] = ("agent", "direct")


class GrantBody(BaseModel):
    model_config = ConfigDict(extra="forbid")

    subject_type: Literal["role", "user", "agent", "client_app"]
    subject: str = Field(min_length=1, max_length=200)
    tool_pattern: str
    effect: Literal["allow", "deny"] = "allow"
    callers: list[CallerKind] = Field(default_factory=lambda: list(ALL_CALLERS), min_length=1)
    constraints: list[ArgConstraint] = Field(default_factory=list, max_length=20)
    approval: Literal["inherit", "always", "never"] = "inherit"
    expires_at: datetime | None = None

    @field_validator("tool_pattern")
    @classmethod
    def _pattern(cls, value: str) -> str:
        if value != "*" and not TOOL_REF_RE.match(value):
            raise ValueError("tool_pattern must be a tool name, a prefix pattern such as crm.* or *")
        return value


class McpServerBody(BaseModel):
    model_config = ConfigDict(extra="forbid")

    name: str = Field(pattern=r"^[a-z][a-z0-9_]{1,31}$")
    transport: Literal["streamable_http", "sse"] = "streamable_http"
    url: str = Field(pattern=r"^https?://", max_length=2048)
    credential_ref: str | None = Field(default=None, pattern=CREDENTIAL_NAME_RE.pattern)
    tool_overrides: dict[str, dict[str, Any]] = Field(default_factory=dict)
    sync_interval_s: int = Field(default=21600, ge=300, le=604800)


class OpenApiImportBody(BaseModel):
    model_config = ConfigDict(extra="forbid")

    service: str = Field(pattern=r"^[a-z][a-z0-9_]{1,31}$")
    base_url: str = Field(pattern=r"^https?://", max_length=2048)
    document: dict[str, Any]
    operation_allowlist: list[str] = Field(min_length=1, max_length=200)
    side_effects: dict[str, Literal["read", "write", "destructive"]] = Field(default_factory=dict)
    credential_ref: str | None = Field(default=None, pattern=CREDENTIAL_NAME_RE.pattern)


class SpecWriter(Protocol):
    async def upsert(self, tenant_id: str, values: dict[str, Any]) -> OpenApiImportRecord: ...


class McpServers(Protocol):
    async def create(self, tenant_id: str, values: dict[str, Any]) -> McpServerRecord: ...
    async def get(self, tenant_id: str, server_id: str) -> McpServerRecord | None: ...
    async def list(self, tenant_id: str) -> builtins.list[McpServerRecord]: ...


class Grants(Protocol):
    async def list(
        self, tenant_id: str, *, before_id: str | None = None, limit: int = 50
    ) -> builtins.list[GrantRecord]: ...
    async def create(self, tenant_id: str, values: dict[str, Any]) -> GrantRecord: ...
    async def delete(self, tenant_id: str, grant_id: str) -> bool: ...


class ToolAdminService:
    def __init__(
        self,
        *,
        registry: ToolRegistry,
        policy: PolicyEngine,
        credentials: ToolCredentialStore,
        grants: Grants,
        mcp_servers: McpServers,
        openapi_imports: SpecWriter,
        queue: ToolQueue,
        audit: AuditEmitter,
    ) -> None:
        self._registry = registry
        self._policy = policy
        self._credentials = credentials
        self._grants = grants
        self._servers = mcp_servers
        self._imports = openapi_imports
        self._queue = queue
        self._audit = audit

    async def _emit(
        self,
        tenant_id: str,
        actor: AuditActor,
        action: str,
        target_type: str,
        target_id: str,
        request_id: str | None,
        **details: Any,
    ) -> None:
        await self._audit.emit(
            tenant_id,
            AuditEvent(
                action=action,
                actor=actor,
                target_type=target_type,
                target_id=target_id,
                outcome="success",
                request_id=request_id,
                details=details,
            ),
        )

    # --- specs ----------------------------------------------------------------------------
    async def upsert_spec(
        self, tenant_id: str, body: dict[str, Any], actor: AuditActor, request_id: str | None
    ) -> tuple[ToolSpec, bool]:
        try:
            spec = ToolSpec.model_validate({**body, "tenant_id": tenant_id})
        except ValidationError as exc:
            raise ToolSpecInvalid("Tool spec is invalid.", details={"errors": pydantic_errors(exc)}) from exc
        stored, changed = await self._registry.upsert_tenant(tenant_id, spec, "admin")
        if changed:
            await self._emit(
                tenant_id,
                actor,
                "tool_spec.upserted",
                "tool",
                stored.name,
                request_id,
                version=stored.version,
            )
        return stored, changed

    async def set_spec_status(
        self, tenant_id: str, name: str, status: str, actor: AuditActor, request_id: str | None
    ) -> ToolSpec:
        current = await self._registry.get(tenant_id, name)
        if current.tenant_id is None:
            raise NotFound("tool", name)
        await self._registry.set_status(tenant_id, name, status)
        await self._emit(
            tenant_id, actor, "tool_spec.status_changed", "tool", name, request_id, status=status
        )
        return current.model_copy(update={"status": status})

    # --- MCP --------------------------------------------------------------------------------
    async def create_mcp_server(
        self, tenant_id: str, body: McpServerBody, actor: AuditActor, request_id: str | None
    ) -> McpServerRecord:
        server = await self._servers.create(tenant_id, body.model_dump())
        await self._emit(
            tenant_id, actor, "mcp_server.created", "mcp_server", server.id, request_id, name=server.name
        )
        return server

    async def sync_mcp_server(
        self, tenant_id: str, server_id: str, actor: AuditActor, request_id: str | None
    ) -> dict[str, Any]:
        if await self._servers.get(tenant_id, server_id) is None:
            raise NotFound("mcp_server", server_id)
        summary = await request_mcp_sync(self._queue, tenant_id, server_id, timeout_s=MCP_SYNC_TIMEOUT_S)
        await self._emit(
            tenant_id,
            actor,
            "mcp_server.synced",
            "mcp_server",
            server_id,
            request_id,
            **{k: len(v) for k, v in summary.items()},
        )
        return summary

    # --- OpenAPI ----------------------------------------------------------------------------
    async def import_openapi(
        self, tenant_id: str, body: OpenApiImportBody, actor: AuditActor, request_id: str | None
    ) -> tuple[OpenApiImportRecord, list[ToolSpec]]:
        specs = specs_from_document(
            tenant_id=tenant_id,
            service=body.service,
            base_url=body.base_url,
            document=body.document,
            allowlist=body.operation_allowlist,
            side_effects=body.side_effects,
            credential_ref=body.credential_ref,
        )
        stored = [(await self._registry.upsert_tenant(tenant_id, spec, "openapi"))[0] for spec in specs]
        record = await self._imports.upsert(
            tenant_id,
            {
                "service": body.service,
                "base_url": body.base_url,
                "document": body.document,
                "operation_allowlist": body.operation_allowlist,
                "credential_ref": body.credential_ref,
                "created_by": actor.id,
            },
        )
        await self._emit(
            tenant_id, actor, "openapi.imported", "openapi_import", record.id, request_id, tools=len(stored)
        )
        return record, stored

    # --- credentials ------------------------------------------------------------------------
    async def put_credential(
        self,
        tenant_id: str,
        name: str,
        kind: CredentialKind,
        secret: dict[str, Any],
        actor: AuditActor,
        request_id: str | None,
    ) -> CredentialMeta:
        meta = await self._credentials.put(tenant_id, name, kind, secret, actor=actor.id)
        await self._emit(
            tenant_id,
            actor,
            "credential.put",
            "credential",
            name,
            request_id,
            kind=kind,
            revision=meta.revision,
        )
        return meta

    async def list_credentials(self, tenant_id: str) -> list[CredentialMeta]:
        return list((await self._credentials.list(tenant_id)).values())

    async def delete_credential(
        self, tenant_id: str, name: str, actor: AuditActor, request_id: str | None
    ) -> None:
        if not await self._credentials.delete(tenant_id, name):
            raise NotFound("credential", name)
        await self._emit(tenant_id, actor, "credential.deleted", "credential", name, request_id)

    # --- grants -----------------------------------------------------------------------------
    async def list_grants(self, tenant_id: str, *, before_id: str | None, limit: int) -> list[GrantRecord]:
        return await self._grants.list(tenant_id, before_id=before_id, limit=limit)

    async def create_grant(
        self, tenant_id: str, body: GrantBody, actor: AuditActor, request_id: str | None
    ) -> GrantRecord:
        values = body.model_dump(mode="json")
        values["expires_at"] = body.expires_at
        grant = await self._grants.create(tenant_id, {**values, "created_by": actor.id})
        self._policy.invalidate(tenant_id)
        await self._emit(
            tenant_id,
            actor,
            "grant.created",
            "grant",
            grant.id,
            request_id,
            subject_type=grant.subject_type,
            subject=grant.subject,
            tool_pattern=grant.tool_pattern,
            effect=grant.effect,
            approval=grant.approval,
        )
        return grant

    async def delete_grant(
        self, tenant_id: str, grant_id: str, actor: AuditActor, request_id: str | None
    ) -> None:
        if not await self._grants.delete(tenant_id, grant_id):
            raise NotFound("grant", grant_id)
        self._policy.invalidate(tenant_id)
        await self._emit(tenant_id, actor, "grant.deleted", "grant", grant_id, request_id)
