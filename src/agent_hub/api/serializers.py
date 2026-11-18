"""Resource representations (LLD 02 section 3)."""

from __future__ import annotations

from typing import Any

from agent_hub.common.time import to_rfc3339
from agent_hub.store.records import EnabledAgent, RunRecord, SessionRecord, TenantRecord
from agent_hub.webhooks.resources import run_resource


def run_view(run: RunRecord, *, cancel_requested: bool | None = None) -> dict[str, Any]:
    return run_resource(run, cancel_requested=cancel_requested)


def session_view(session: SessionRecord, active_run_id: str | None) -> dict[str, Any]:
    return {
        "id": session.id,
        "agent_id": session.agent_id,
        "user_id": session.user_id,
        "title": session.title,
        "status": session.status,
        "metadata": session.metadata,
        "active_run_id": active_run_id,
        "created_at": to_rfc3339(session.created_at),
        "last_active_at": to_rfc3339(session.last_run_at or session.updated_at),
    }


def agent_view(enabled: EnabledAgent) -> dict[str, Any]:
    spec = enabled.spec.get("spec", {})
    return {
        "id": enabled.agent.id,
        "name": enabled.agent.name,
        "title": enabled.agent.title,
        "description": enabled.agent.description,
        "version": enabled.version,
        "graph": spec.get("graph"),
        "capabilities": spec.get("capabilities") or [],
        "model_alias": spec.get("model", {}).get("alias"),
        "scope": "platform" if enabled.agent.tenant_id is None else "tenant",
    }


def tenant_view(tenant: TenantRecord) -> dict[str, Any]:
    return {
        "id": tenant.id,
        "external_ref": tenant.external_ref,
        "name": tenant.name,
        "status": tenant.status,
        "litellm_team_id": tenant.litellm_team_id,
        "created_at": to_rfc3339(tenant.created_at),
        "updated_at": to_rfc3339(tenant.updated_at),
    }
