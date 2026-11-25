"""Platform administration (LLD 02 section 3.7). Requires the platform tenant and ``hub.platform_admin``."""

from __future__ import annotations

from typing import Any

from fastapi import APIRouter, Depends, Header
from fastapi.responses import JSONResponse

from agent_hub.api.deps import get_services, require_platform_admin
from agent_hub.api.idempotency import validate_key
from agent_hub.api.schemas import CreateTenant, UpdateTenant
from agent_hub.api.serializers import tenant_view
from agent_hub.api.services import Services
from agent_hub.common.errors import Conflict, NotFound
from agent_hub.common.jsonutil import request_hash
from agent_hub.identity.principal import Principal
from agent_hub.observability.logging import get_logger
from agent_hub.store.records import TenantRecord
from agent_hub.tenancy.llm_keys import LlmKeyRef

router = APIRouter(prefix="/admin/v1/tenants", tags=["admin"])
log = get_logger(__name__)

PLATFORM_SCOPE = "platform"


def _key_view(ref: LlmKeyRef | None) -> dict[str, Any] | None:
    """``None`` in direct mode (``HUB_LLM_BACKEND=direct``), where agents have no LiteLLM key."""
    if ref is None:
        return None
    return {"id": ref.key_id, "key_alias": ref.key_alias, "status": ref.status}


async def _tenant(services: Services, tenant_id: str) -> TenantRecord:
    tenant = await services.tenants.get(tenant_id)
    if tenant is None:
        raise NotFound("tenant", tenant_id)
    return tenant


def _actor(principal: Principal) -> str:
    return f"{principal.gateway_id}:{principal.user_id}"


@router.post("", status_code=201)
async def create_tenant(
    body: CreateTenant,
    principal: Principal = Depends(require_platform_admin),
    services: Services = Depends(get_services),
    idempotency_key: str | None = Header(default=None, alias="Idempotency-Key"),
) -> JSONResponse:
    """Creates the tenant row, default settings, then the LiteLLM team; retry resumes ``provisioning``.

    In direct mode there is no LiteLLM team; the tenant becomes active after its settings are stored.
    """
    key = validate_key(idempotency_key)
    body_hash = request_hash(body.model_dump(mode="json"))
    if key:
        stored = await services.idempotency.lookup(PLATFORM_SCOPE, "tenants", key, body_hash)
        if stored is not None:
            return JSONResponse(stored.body, status_code=stored.status)
    tenant, created = await services.tenants.create(body.external_ref, body.name)
    if not created and tenant.status != "provisioning":
        raise Conflict("A tenant with this external_ref already exists.", details={"tenant_id": tenant.id})
    await services.tenant_settings.replace(tenant.id, body.settings, _actor(principal))
    await services.llm_keys.ensure_team(
        tenant.id, max_budget=body.litellm.max_budget_usd, budget_duration=body.litellm.budget_duration
    )
    updated = await services.tenants.update(tenant.id, status="active") or tenant
    services.tenant_resolver.invalidate(body.external_ref)
    log.info("tenant_provisioned", tenant_id=tenant.id, actor=_actor(principal))
    view = tenant_view(updated)
    if key:
        await services.idempotency.save(PLATFORM_SCOPE, "tenants", key, body_hash, 201, view)
    return JSONResponse(view, status_code=201)


@router.get("/{tenant_id}")
async def get_tenant(
    tenant_id: str,
    principal: Principal = Depends(require_platform_admin),
    services: Services = Depends(get_services),
) -> dict[str, Any]:
    return tenant_view(await _tenant(services, tenant_id))


@router.patch("/{tenant_id}")
async def update_tenant(
    tenant_id: str,
    body: UpdateTenant,
    principal: Principal = Depends(require_platform_admin),
    services: Services = Depends(get_services),
) -> dict[str, Any]:
    current = await _tenant(services, tenant_id)
    updated = await services.tenants.update(tenant_id, name=body.name, status=body.status) or current
    services.tenant_resolver.invalidate(current.external_ref)
    log.info("tenant_updated", tenant_id=tenant_id, status=updated.status, actor=_actor(principal))
    return tenant_view(updated)


@router.put("/{tenant_id}/settings")
async def replace_settings(
    tenant_id: str,
    body: dict[str, Any],
    principal: Principal = Depends(require_platform_admin),
    services: Services = Depends(get_services),
) -> dict[str, Any]:
    await _tenant(services, tenant_id)
    settings, version = await services.tenant_settings.replace(tenant_id, body, _actor(principal))
    log.info("tenant_settings_changed", tenant_id=tenant_id, version=version, actor=_actor(principal))
    return {"tenant_id": tenant_id, "version": version, "settings": settings.model_dump(mode="json")}


@router.post("/{tenant_id}/agents/{agent_id}/enable")
async def enable_agent(
    tenant_id: str,
    agent_id: str,
    principal: Principal = Depends(require_platform_admin),
    services: Services = Depends(get_services),
) -> dict[str, Any]:
    await _tenant(services, tenant_id)
    if await services.agents.get_visible(tenant_id, agent_id) is None:
        raise NotFound("agent", agent_id)
    await services.agents.set_enabled(tenant_id, agent_id, enabled=True, actor=_actor(principal))
    settings = await services.tenant_settings.get(tenant_id)
    ref = await services.llm_keys.ensure_key(
        tenant_id, agent_id, models=services.aliases.models(settings.allowed_model_aliases)
    )
    log.info("agent_enabled", tenant_id=tenant_id, agent_id=agent_id, actor=_actor(principal))
    return {"tenant_id": tenant_id, "agent_id": agent_id, "enabled": True, "llm_key": _key_view(ref)}


@router.post("/{tenant_id}/agents/{agent_id}/disable")
async def disable_agent(
    tenant_id: str,
    agent_id: str,
    principal: Principal = Depends(require_platform_admin),
    services: Services = Depends(get_services),
) -> dict[str, Any]:
    await _tenant(services, tenant_id)
    await services.agents.set_enabled(tenant_id, agent_id, enabled=False, actor=_actor(principal))
    await services.llm_keys.revoke_key(tenant_id, agent_id)
    log.info("agent_disabled", tenant_id=tenant_id, agent_id=agent_id, actor=_actor(principal))
    return {"tenant_id": tenant_id, "agent_id": agent_id, "enabled": False}


@router.post("/{tenant_id}/agents/{agent_id}/keys/rotate")
async def rotate_key(
    tenant_id: str,
    agent_id: str,
    principal: Principal = Depends(require_platform_admin),
    services: Services = Depends(get_services),
) -> dict[str, Any]:
    await _tenant(services, tenant_id)
    ref = await services.llm_keys.rotate_key(tenant_id, agent_id)
    if ref is not None:
        log.info("llm_key_rotated", tenant_id=tenant_id, agent_id=agent_id, actor=_actor(principal))
    return {"tenant_id": tenant_id, "agent_id": agent_id, "llm_key": _key_view(ref)}
