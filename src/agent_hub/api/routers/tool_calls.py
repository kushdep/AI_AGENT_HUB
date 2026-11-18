"""Tool call resource, cancel and artifacts (LLD 13 sections 3.2a, 3.3 and 8)."""

from __future__ import annotations

from typing import Any

from fastapi import APIRouter, Depends, Query
from fastapi.responses import JSONResponse, Response

from agent_hub.api.deps import get_services, require_principal, require_role
from agent_hub.api.routers.common import decode_cursor, page
from agent_hub.api.routers.tools import direct_tools
from agent_hub.api.services import Services
from agent_hub.api.tool_views import tool_call_view
from agent_hub.common.errors import ArtifactsDisabled, NotFound, StorageUnavailable
from agent_hub.common.pagination import clamp_limit
from agent_hub.common.time import to_rfc3339
from agent_hub.identity.principal import HubRole, Principal
from agent_hub.policy.models import PolicySubject
from agent_hub.tools.direct import DirectToolService
from agent_hub.tools.executor.artifacts import download_artifact

router = APIRouter(prefix="/v1/tool-calls", tags=["tools"])


@router.get("")
async def list_tool_calls(
    principal: Principal = Depends(require_role(HubRole.ADMIN)),
    services: Services = Depends(get_services),
    tools: DirectToolService = Depends(direct_tools),
    tool: str | None = Query(default=None),
    status: str | None = Query(default=None),
    user_id: str | None = Query(default=None),
    run_id: str | None = Query(default=None),
    limit: int | None = Query(default=None),
    cursor: str | None = Query(default=None),
) -> dict[str, Any]:
    size = clamp_limit(limit)
    rows = await tools.list_calls(
        principal.tenant_id,
        tool_name=tool,
        status=status,
        user_id=user_id,
        run_id=run_id,
        before_id=decode_cursor(services, principal, cursor),
        limit=size,
    )
    return page(
        services,
        principal,
        [tool_call_view(r) for r in rows],
        rows[-1].id if rows else None,
        len(rows) == size,
    )


@router.get("/{tool_call_id}")
async def get_tool_call(
    tool_call_id: str,
    principal: Principal = Depends(require_principal),
    tools: DirectToolService = Depends(direct_tools),
) -> dict[str, Any]:
    call = await tools.get_call(
        PolicySubject.from_principal(principal), tool_call_id, is_admin=principal.is_admin
    )
    return tool_call_view(call)


@router.post("/{tool_call_id}/cancel")
async def cancel_tool_call(
    tool_call_id: str,
    principal: Principal = Depends(require_role(HubRole.TOOL_INVOKER)),
    tools: DirectToolService = Depends(direct_tools),
) -> JSONResponse:
    call = await tools.cancel(
        PolicySubject.from_principal(principal), tool_call_id, is_admin=principal.is_admin
    )
    return JSONResponse(tool_call_view(call), status_code=200 if call.status == "cancelled" else 202)


@router.get("/{tool_call_id}/artifacts")
async def list_artifacts(
    tool_call_id: str,
    principal: Principal = Depends(require_principal),
    services: Services = Depends(get_services),
    tools: DirectToolService = Depends(direct_tools),
) -> dict[str, Any]:
    if not services.settings.artifacts_enabled or services.artifact_repo is None:
        raise ArtifactsDisabled("Artifacts are not enabled.")
    await tools.get_call(PolicySubject.from_principal(principal), tool_call_id, is_admin=principal.is_admin)
    rows = await services.artifact_repo.list_for_call(principal.tenant_id, tool_call_id)
    return {
        "data": [
            {
                "name": r.name,
                "content_type": r.content_type,
                "size_bytes": r.size_bytes,
                "sha256": r.sha256,
                "created_at": to_rfc3339(r.created_at),
                "expires_at": to_rfc3339(r.expires_at) if r.expires_at else None,
            }
            for r in rows
            if r.status == "stored"
        ]
    }


@router.get("/{tool_call_id}/artifacts/{name}")
async def read_artifact(
    tool_call_id: str,
    name: str,
    principal: Principal = Depends(require_principal),
    services: Services = Depends(get_services),
    tools: DirectToolService = Depends(direct_tools),
    offset: int | None = Query(default=None, ge=0),
    limit: int | None = Query(default=None, ge=1, le=1_048_576),
) -> Response:
    if (
        not services.settings.artifacts_enabled
        or services.artifact_repo is None
        or services.doc_service is None
    ):
        raise ArtifactsDisabled("Artifacts are not enabled.")
    await tools.get_call(PolicySubject.from_principal(principal), tool_call_id, is_admin=principal.is_admin)
    record = await services.artifact_repo.get_by_name(principal.tenant_id, tool_call_id, name)
    if record is None:
        raise NotFound("Tool call not found.")
    try:
        data = await download_artifact(
            services.artifact_repo,
            services.doc_service,
            record,
            offset=offset or 0,
            limit=limit,
            max_bytes=services.settings.artifact_max_bytes,
        )
    except StorageUnavailable:
        raise
    headers = {"Content-Type": record.content_type}
    if offset is None and limit is None:
        headers["Content-Disposition"] = f'attachment; filename="{record.name}"'
        return Response(content=data, media_type=record.content_type, headers=headers)
    start = offset or 0
    end = start + len(data) - 1 if data else start
    headers["Content-Range"] = f"bytes {start}-{end}/{record.size_bytes}"
    return Response(content=data, status_code=206 if start or limit else 200, headers=headers)
