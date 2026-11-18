"""Request bodies and representations for the tool endpoints (LLD 10, 11, 13)."""

from __future__ import annotations

from typing import Any, Literal

from pydantic import BaseModel, ConfigDict, Field

from agent_hub.common.time import to_rfc3339
from agent_hub.common.tool_specs import ToolSpec
from agent_hub.policy.models import CatalogHint
from agent_hub.store.records import CredentialMeta, GrantRecord, McpServerRecord, ToolCallRecord
from agent_hub.tools.credentials import CredentialKind
from agent_hub.tools.gateway import ToolCallResult
from agent_hub.webhooks.resources import tool_call_links, tool_call_resource


class _Body(BaseModel):
    model_config = ConfigDict(extra="forbid")


class InvokeBody(_Body):
    args: dict[str, Any]
    version: int | None = Field(default=None, ge=1)
    confirm: bool = False
    mode: Literal["sync", "async"] = "sync"
    session_id: str | None = None
    reason: str | None = Field(default=None, max_length=500)


class CredentialBody(_Body):
    kind: CredentialKind
    secret: dict[str, Any]


class SpecStatusBody(_Body):
    status: Literal["active", "deprecated", "disabled"]


def tool_view(spec: ToolSpec, hint: CatalogHint) -> dict[str, Any]:
    return {
        "name": spec.name,
        "version": spec.version,
        "title": spec.title,
        "description": spec.description,
        "side_effect": spec.side_effect.value,
        "input_schema": spec.input_schema,
        "output_schema": spec.output_schema,
        "tags": spec.tags,
        "invocation": hint.model_dump(),
    }


links = tool_call_links


def invoke_view(result: ToolCallResult) -> tuple[int, dict[str, Any]]:
    """HTTP status and body for ``POST /v1/tools/{name}/invoke`` (LLD 13 section 3.2)."""
    body: dict[str, Any] = {"tool_call_id": result.tool_call_id, "status": result.status}
    if result.status in ("succeeded", "failed", "cancelled"):
        body["result"] = result.result
        if result.result_ref:
            body["result_ref"] = result.result_ref
            body["links"] = links(result.tool_call_id, result.result_ref)
        if result.error is not None:
            body["error"] = result.error.model_dump()
        body["duration_ms"] = result.duration_ms
        return 200, body
    if result.status == "pending_approval":
        body["approval_id"] = result.approval_id
    body["links"] = links(result.tool_call_id)
    return 202, body


def tool_call_view(call: ToolCallRecord) -> dict[str, Any]:
    return tool_call_resource(call)


def credential_view(meta: CredentialMeta) -> dict[str, Any]:
    return {
        "name": meta.name,
        "kind": meta.kind,
        "revision": meta.revision,
        "created_by": meta.created_by,
        "created_at": to_rfc3339(meta.created_at),
        "rotated_at": to_rfc3339(meta.rotated_at),
    }


def grant_view(grant: GrantRecord) -> dict[str, Any]:
    return {
        "id": grant.id,
        "subject_type": grant.subject_type,
        "subject": grant.subject,
        "tool_pattern": grant.tool_pattern,
        "effect": grant.effect,
        "callers": grant.callers,
        "constraints": grant.constraints,
        "approval": grant.approval,
        "expires_at": to_rfc3339(grant.expires_at),
        "created_by": grant.created_by,
        "created_at": to_rfc3339(grant.created_at),
    }


def mcp_server_view(server: McpServerRecord) -> dict[str, Any]:
    return {
        "id": server.id,
        "name": server.name,
        "transport": server.transport,
        "url": server.url,
        "credential_ref": server.credential_ref,
        "tool_overrides": server.tool_overrides,
        "sync_interval_s": server.sync_interval_s,
        "status": server.status,
        "last_synced_at": to_rfc3339(server.last_synced_at),
        "last_sync_status": server.last_sync_status,
        "last_sync_error": server.last_sync_error,
        "created_at": to_rfc3339(server.created_at),
    }


def spec_view(spec: ToolSpec) -> dict[str, Any]:
    return spec.model_dump(mode="json", exclude={"tenant_id"})
