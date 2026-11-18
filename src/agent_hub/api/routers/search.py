"""Search operator endpoints (LLD 19 section 7.3)."""

from __future__ import annotations

from typing import Any

from fastapi import APIRouter, Depends, Header
from pydantic import BaseModel, ConfigDict, Field

from agent_hub.api.deps import get_services, require_role
from agent_hub.api.idempotency import validate_key
from agent_hub.api.services import Services
from agent_hub.api.tool_views import invoke_view
from agent_hub.common.errors import DependencyUnavailable
from agent_hub.identity.principal import HubRole, Principal
from agent_hub.policy.models import PolicySubject
from agent_hub.tools.audit_actor import actor_for
from agent_hub.tools.search.admin import SearchAdminService

router = APIRouter(prefix="/v1", tags=["search"])
admin = require_role(HubRole.ADMIN)


class SearchTestBody(BaseModel):
    model_config = ConfigDict(extra="forbid")

    provider: str = Field(min_length=1)
    query: str = Field(min_length=1)


def search_admin(services: Services = Depends(get_services)) -> SearchAdminService:
    if services.search_admin is None:
        raise DependencyUnavailable("Search administration is not configured.")
    return services.search_admin


@router.get("/search/status")
async def search_status(
    principal: Principal = Depends(admin),
    svc: SearchAdminService = Depends(search_admin),
) -> dict[str, Any]:
    return await svc.status(principal.tenant_id)


@router.post("/search/test")
async def search_test(
    body: SearchTestBody,
    principal: Principal = Depends(admin),
    svc: SearchAdminService = Depends(search_admin),
    idempotency_key: str | None = Header(default=None, alias="Idempotency-Key"),
) -> dict[str, Any]:
    key = validate_key(idempotency_key)
    result = await svc.test(
        PolicySubject.from_principal(principal),
        provider=body.provider,
        query=body.query,
        idempotency_key=key or principal.request_id,
        request_id=principal.request_id,
        actor=actor_for(principal),
    )
    _status, view = invoke_view(result)
    return view
