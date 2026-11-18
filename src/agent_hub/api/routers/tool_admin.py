"""Tenant tool administration: specs, MCP servers, OpenAPI imports, credentials, grants (LLD 10, LLD 11)."""

from __future__ import annotations

from typing import Any

from fastapi import APIRouter, Body, Depends, Query, Response
from fastapi.responses import JSONResponse

from agent_hub.api.deps import get_services, require_role
from agent_hub.api.routers.common import decode_cursor, page
from agent_hub.api.services import Services
from agent_hub.api.tool_views import (
    CredentialBody,
    SpecStatusBody,
    credential_view,
    grant_view,
    mcp_server_view,
    spec_view,
)
from agent_hub.common.errors import DependencyUnavailable
from agent_hub.common.pagination import clamp_limit
from agent_hub.identity.principal import HubRole, Principal
from agent_hub.tools.admin import GrantBody, McpServerBody, OpenApiImportBody, ToolAdminService
from agent_hub.tools.audit_actor import actor_for

router = APIRouter(prefix="/v1", tags=["tool-admin"])
admin = require_role(HubRole.ADMIN)


def tool_admin(services: Services = Depends(get_services)) -> ToolAdminService:
    if services.tool_admin is None:
        raise DependencyUnavailable("Tool administration is not configured.")
    return services.tool_admin


@router.post("/tool-specs")
async def upsert_tool_spec(
    body: dict[str, Any] = Body(...),
    principal: Principal = Depends(admin),
    svc: ToolAdminService = Depends(tool_admin),
) -> JSONResponse:
    spec, changed = await svc.upsert_spec(
        principal.tenant_id, body, actor_for(principal), principal.request_id
    )
    return JSONResponse(spec_view(spec), status_code=201 if changed else 200)


@router.patch("/tool-specs/{name}")
async def patch_tool_spec(
    name: str,
    body: SpecStatusBody,
    principal: Principal = Depends(admin),
    svc: ToolAdminService = Depends(tool_admin),
) -> dict[str, Any]:
    spec = await svc.set_spec_status(
        principal.tenant_id, name, body.status, actor_for(principal), principal.request_id
    )
    return spec_view(spec)


@router.post("/mcp-servers", status_code=201)
async def create_mcp_server(
    body: McpServerBody,
    principal: Principal = Depends(admin),
    svc: ToolAdminService = Depends(tool_admin),
) -> dict[str, Any]:
    server = await svc.create_mcp_server(
        principal.tenant_id, body, actor_for(principal), principal.request_id
    )
    return mcp_server_view(server)


@router.post("/mcp-servers/{server_id}/sync")
async def sync_mcp_server(
    server_id: str,
    principal: Principal = Depends(admin),
    svc: ToolAdminService = Depends(tool_admin),
) -> dict[str, Any]:
    summary = await svc.sync_mcp_server(
        principal.tenant_id, server_id, actor_for(principal), principal.request_id
    )
    return {"server_id": server_id, **summary}


@router.post("/openapi-imports", status_code=201)
async def import_openapi(
    body: OpenApiImportBody,
    principal: Principal = Depends(admin),
    svc: ToolAdminService = Depends(tool_admin),
) -> dict[str, Any]:
    record, specs = await svc.import_openapi(
        principal.tenant_id, body, actor_for(principal), principal.request_id
    )
    return {
        "id": record.id,
        "service": record.service,
        "tools": [{"name": s.name, "version": s.version, "side_effect": s.side_effect.value} for s in specs],
    }


@router.put("/tool-credentials/{name}")
async def put_credential(
    name: str,
    body: CredentialBody,
    principal: Principal = Depends(admin),
    svc: ToolAdminService = Depends(tool_admin),
) -> dict[str, Any]:
    meta = await svc.put_credential(
        principal.tenant_id, name, body.kind, body.secret, actor_for(principal), principal.request_id
    )
    return credential_view(meta)


@router.get("/tool-credentials")
async def list_credentials(
    principal: Principal = Depends(admin), svc: ToolAdminService = Depends(tool_admin)
) -> dict[str, Any]:
    return {
        "data": [credential_view(m) for m in await svc.list_credentials(principal.tenant_id)],
        "next_cursor": None,
    }


@router.delete("/tool-credentials/{name}", status_code=204)
async def delete_credential(
    name: str, principal: Principal = Depends(admin), svc: ToolAdminService = Depends(tool_admin)
) -> Response:
    await svc.delete_credential(principal.tenant_id, name, actor_for(principal), principal.request_id)
    return Response(status_code=204)


@router.get("/tool-grants")
async def list_grants(
    principal: Principal = Depends(admin),
    services: Services = Depends(get_services),
    svc: ToolAdminService = Depends(tool_admin),
    limit: int | None = Query(default=None),
    cursor: str | None = Query(default=None),
) -> dict[str, Any]:
    size = clamp_limit(limit)
    rows = await svc.list_grants(
        principal.tenant_id, before_id=decode_cursor(services, principal, cursor), limit=size
    )
    return page(
        services, principal, [grant_view(g) for g in rows], rows[-1].id if rows else None, len(rows) == size
    )


@router.post("/tool-grants", status_code=201)
async def create_grant(
    body: GrantBody, principal: Principal = Depends(admin), svc: ToolAdminService = Depends(tool_admin)
) -> dict[str, Any]:
    grant = await svc.create_grant(principal.tenant_id, body, actor_for(principal), principal.request_id)
    return grant_view(grant)


@router.delete("/tool-grants/{grant_id}", status_code=204)
async def delete_grant(
    grant_id: str, principal: Principal = Depends(admin), svc: ToolAdminService = Depends(tool_admin)
) -> Response:
    await svc.delete_grant(principal.tenant_id, grant_id, actor_for(principal), principal.request_id)
    return Response(status_code=204)
