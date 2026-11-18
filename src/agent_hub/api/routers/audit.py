"""Audit log queries and exports (LLD 16 section 7)."""

from __future__ import annotations

from datetime import datetime
from typing import Any

from fastapi import APIRouter, Depends, Query
from fastapi.responses import JSONResponse
from pydantic import BaseModel, ConfigDict

from agent_hub.api.deps import get_services, require_platform_admin, require_role
from agent_hub.api.governance_views import audit_view
from agent_hub.api.services import Services
from agent_hub.audit.models import PLATFORM_SCOPE
from agent_hub.audit.reader import AuditFilters, AuditReader
from agent_hub.common.errors import ArtifactsDisabled, DependencyUnavailable, NotFound
from agent_hub.common.pagination import Cursor, clamp_limit
from agent_hub.identity.principal import HubRole, Principal
from agent_hub.store.records import AuditExportRecord

router = APIRouter(tags=["audit"])


class ExportBody(BaseModel):
    model_config = ConfigDict(extra="forbid")

    action: str | None = None
    actor_id: str | None = None
    target_id: str | None = None
    from_: datetime | None = None
    to: datetime | None = None


def reader(services: Services = Depends(get_services)) -> AuditReader:
    if services.audit_reader is None:
        raise DependencyUnavailable("Audit is not configured.")
    return services.audit_reader


async def _query(
    services: Services,
    svc: AuditReader,
    tenant_id: str,
    cursor_scope: str,
    filters: AuditFilters,
    limit: int | None,
    cursor: str | None,
) -> dict[str, Any]:
    size = clamp_limit(limit)
    before = int(services.cursors.decode(cursor_scope, cursor).id) if cursor else None
    rows = await svc.query(tenant_id, filters, before_seq=before, limit=size)
    next_cursor = (
        services.cursors.encode(cursor_scope, Cursor(id=str(rows[-1].seq)))
        if rows and len(rows) == size
        else None
    )
    return {"data": [audit_view(r) for r in rows], "next_cursor": next_cursor}


@router.get("/v1/audit")
async def list_audit(
    principal: Principal = Depends(require_role(HubRole.ADMIN)),
    services: Services = Depends(get_services),
    svc: AuditReader = Depends(reader),
    action: str | None = Query(default=None),
    actor_id: str | None = Query(default=None),
    target_id: str | None = Query(default=None),
    request_id: str | None = Query(default=None),
    from_: datetime | None = Query(default=None, alias="from"),
    to: datetime | None = Query(default=None),
    limit: int | None = Query(default=None),
    cursor: str | None = Query(default=None),
) -> dict[str, Any]:
    filters = AuditFilters(
        action=action, actor_id=actor_id, target_id=target_id, request_id=request_id, since=from_, until=to
    )
    return await _query(services, svc, principal.tenant_id, principal.tenant_id, filters, limit, cursor)


@router.get("/admin/v1/audit")
async def list_platform_audit(
    principal: Principal = Depends(require_platform_admin),
    services: Services = Depends(get_services),
    svc: AuditReader = Depends(reader),
    tenant_id: str = Query(default=PLATFORM_SCOPE),
    action: str | None = Query(default=None),
    actor_id: str | None = Query(default=None),
    target_id: str | None = Query(default=None),
    from_: datetime | None = Query(default=None, alias="from"),
    to: datetime | None = Query(default=None),
    limit: int | None = Query(default=None),
    cursor: str | None = Query(default=None),
) -> dict[str, Any]:
    filters = AuditFilters(action=action, actor_id=actor_id, target_id=target_id, since=from_, until=to)
    return await _query(services, svc, tenant_id, f"platform:{tenant_id}", filters, limit, cursor)


def export_view(e: AuditExportRecord) -> dict[str, Any]:
    return {
        "id": e.id,
        "status": e.status,
        "filters": e.filters,
        "size_bytes": e.size_bytes,
        "sha256": e.sha256,
        "created_at": e.created_at.isoformat(),
        "finished_at": e.finished_at.isoformat() if e.finished_at else None,
        "expires_at": e.expires_at.isoformat() if e.expires_at else None,
        "links": {"download": f"/v1/audit/exports/{e.id}/download"} if e.status == "succeeded" else {},
    }


@router.post("/v1/audit/exports")
async def create_export(
    body: ExportBody,
    principal: Principal = Depends(require_role(HubRole.ADMIN)),
    services: Services = Depends(get_services),
) -> JSONResponse:
    if not services.settings.artifacts_enabled or services.audit_exports is None:
        raise ArtifactsDisabled("Audit exports need the document service (HUB_ARTIFACTS_ENABLED).")
    export = await services.audit_exports.create(
        principal.tenant_id,
        filters=body.model_dump(mode="json", exclude_none=True),
        created_by=principal.user_id,
    )
    return JSONResponse(export_view(export), status_code=202)


@router.get("/v1/audit/exports/{export_id}")
async def get_export(
    export_id: str,
    principal: Principal = Depends(require_role(HubRole.ADMIN)),
    services: Services = Depends(get_services),
) -> dict[str, Any]:
    if services.audit_exports is None:
        raise ArtifactsDisabled("Audit exports are not enabled.")
    export = await services.audit_exports.get(principal.tenant_id, export_id)
    if export is None:
        raise NotFound("audit_export", export_id)
    return export_view(export)
