"""Tool catalog and direct invocation (LLD 13 sections 3.1 and 3.2)."""

from __future__ import annotations

from typing import Any

from fastapi import APIRouter, Depends, Header, Query
from fastapi.responses import JSONResponse

from agent_hub.api.deps import get_services, require_principal, require_role
from agent_hub.api.idempotency import validate_key
from agent_hub.api.services import Services
from agent_hub.api.tool_views import InvokeBody, invoke_view, tool_view
from agent_hub.common.errors import DependencyUnavailable
from agent_hub.common.pagination import Cursor, clamp_limit
from agent_hub.identity.principal import HubRole, Principal
from agent_hub.policy.models import PolicySubject
from agent_hub.tools.direct import DirectToolService, InvokeRequest

router = APIRouter(prefix="/v1/tools", tags=["tools"])


def direct_tools(services: Services = Depends(get_services)) -> DirectToolService:
    if services.tools is None:
        raise DependencyUnavailable("Tools are not configured.")
    return services.tools


@router.get("")
async def list_tools(
    principal: Principal = Depends(require_principal),
    services: Services = Depends(get_services),
    tools: DirectToolService = Depends(direct_tools),
    tag: list[str] | None = Query(default=None),
    q: str | None = Query(default=None, max_length=200),
    limit: int | None = Query(default=None),
    cursor: str | None = Query(default=None),
) -> dict[str, Any]:
    size = clamp_limit(limit)
    after = services.cursors.decode(principal.tenant_id, cursor).id if cursor else None
    pairs = await tools.catalog(PolicySubject.from_principal(principal), tags=tag, q=q)
    if after is not None:
        pairs = [p for p in pairs if p[0].name > after]
    window = pairs[:size]
    next_cursor = (
        services.cursors.encode(principal.tenant_id, Cursor(id=window[-1][0].name))
        if len(pairs) > size and window
        else None
    )
    return {"data": [tool_view(s, h) for s, h in window], "next_cursor": next_cursor}


@router.get("/{name}")
async def get_tool(
    name: str,
    principal: Principal = Depends(require_principal),
    tools: DirectToolService = Depends(direct_tools),
    version: int | None = Query(default=None, ge=1),
) -> dict[str, Any]:
    spec, hint = await tools.describe(PolicySubject.from_principal(principal), name, version)
    return tool_view(spec, hint)


@router.post("/{name}/invoke")
async def invoke_tool(
    name: str,
    body: InvokeBody,
    principal: Principal = Depends(require_role(HubRole.TOOL_INVOKER)),
    tools: DirectToolService = Depends(direct_tools),
    idempotency_key: str | None = Header(default=None, alias="Idempotency-Key"),
) -> JSONResponse:
    result = await tools.invoke(
        PolicySubject.from_principal(principal),
        name,
        InvokeRequest(
            args=body.args,
            version=body.version,
            confirm=body.confirm,
            mode=body.mode,
            session_id=body.session_id,
            reason=body.reason,
        ),
        idempotency_key=validate_key(idempotency_key),
        request_id=principal.request_id,
    )
    status, view = invoke_view(result)
    return JSONResponse(view, status_code=status)
