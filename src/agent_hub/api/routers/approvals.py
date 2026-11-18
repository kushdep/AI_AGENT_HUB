"""Approvals (LLD 14 section 3.2)."""

from __future__ import annotations

from typing import Any

from fastapi import APIRouter, Depends, Header, Query
from fastapi.responses import JSONResponse

from agent_hub.api.deps import get_services, require_principal
from agent_hub.api.governance_views import approval_view
from agent_hub.api.idempotency import validate_key
from agent_hub.api.routers.common import decode_cursor, page
from agent_hub.api.services import Services
from agent_hub.approvals.models import DecisionIn
from agent_hub.approvals.service import ApprovalService
from agent_hub.common.errors import DependencyUnavailable
from agent_hub.common.jsonutil import request_hash
from agent_hub.common.pagination import clamp_limit
from agent_hub.identity.principal import Principal

router = APIRouter(prefix="/v1/approvals", tags=["approvals"])


def approvals(services: Services = Depends(get_services)) -> ApprovalService:
    if services.approvals is None:
        raise DependencyUnavailable("Approvals are not configured.")
    return services.approvals


@router.get("")
async def list_approvals(
    principal: Principal = Depends(require_principal),
    services: Services = Depends(get_services),
    svc: ApprovalService = Depends(approvals),
    status: str | None = Query(default=None),
    tool: str | None = Query(default=None),
    run_id: str | None = Query(default=None),
    limit: int | None = Query(default=None),
    cursor: str | None = Query(default=None),
) -> dict[str, Any]:
    size = clamp_limit(limit)
    rows = await svc.list(
        principal,
        status=status,
        tool_name=tool,
        run_id=run_id,
        before_id=decode_cursor(services, principal, cursor),
        limit=size,
    )
    return page(
        services,
        principal,
        [approval_view(r) for r in rows],
        rows[-1].id if rows else None,
        len(rows) == size,
    )


@router.get("/{approval_id}")
async def get_approval(
    approval_id: str,
    principal: Principal = Depends(require_principal),
    svc: ApprovalService = Depends(approvals),
) -> dict[str, Any]:
    approval, tool = await svc.detail(principal, approval_id)
    return approval_view(approval, tool)


@router.post("/{approval_id}/decision")
async def decide(
    approval_id: str,
    body: DecisionIn,
    principal: Principal = Depends(require_principal),
    services: Services = Depends(get_services),
    svc: ApprovalService = Depends(approvals),
    idempotency_key: str | None = Header(default=None, alias="Idempotency-Key"),
) -> JSONResponse:
    key = validate_key(idempotency_key)
    scope = f"approval:{approval_id}:{principal.user_id}"
    body_hash = request_hash(body.model_dump(mode="json"))
    if key:
        stored = await services.idempotency.lookup(principal.tenant_id, scope, key, body_hash)
        if stored is not None:
            return JSONResponse(stored.body, status_code=stored.status)
    approval = await svc.decide(principal, approval_id, body, request_id=principal.request_id)
    view = approval_view(approval)
    if key:
        await services.idempotency.save(principal.tenant_id, scope, key, body_hash, 200, view)
    return JSONResponse(view)
