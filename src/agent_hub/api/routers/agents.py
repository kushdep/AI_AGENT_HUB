"""Agents enabled for the tenant and tenant settings (LLD 02 section 3.1)."""

from __future__ import annotations

from typing import Any

from fastapi import APIRouter, Depends, Query

from agent_hub.api.deps import get_services, require_principal, require_role
from agent_hub.api.serializers import agent_view
from agent_hub.api.services import Services
from agent_hub.common.errors import NotFound
from agent_hub.common.specs import AgentSpec
from agent_hub.identity.principal import HubRole, Principal
from agent_hub.registry.service import resolve_tools, validate_agent, validate_targets

router = APIRouter(tags=["agents"])


@router.get("/v1/agents")
async def list_agents(
    principal: Principal = Depends(require_principal),
    services: Services = Depends(get_services),
    capability: str | None = Query(default=None, max_length=64),
) -> dict[str, Any]:
    agents = await services.agents.list_enabled(principal.tenant_id)
    return {
        "data": [
            agent_view(a)
            for a in agents
            if capability is None or capability in (a.spec.get("spec", {}).get("capabilities") or [])
        ],
        "next_cursor": None,
    }


@router.get("/v1/agents/{agent_id}")
async def get_agent(
    agent_id: str,
    principal: Principal = Depends(require_principal),
    services: Services = Depends(get_services),
) -> dict[str, Any]:
    agent = await services.agents.get_enabled(principal.tenant_id, agent_id)
    if agent is None:
        raise NotFound("agent", agent_id)
    return agent_view(agent)


@router.get("/v1/settings")
async def get_settings(
    principal: Principal = Depends(require_role(HubRole.ADMIN)), services: Services = Depends(get_services)
) -> dict[str, Any]:
    settings = await services.tenant_settings.get(principal.tenant_id)
    return {"tenant_id": principal.tenant_id, "settings": settings.model_dump(mode="json")}


@router.post("/v1/agents", status_code=201)
async def create_agent(
    body: dict[str, Any],
    principal: Principal = Depends(require_role(HubRole.ADMIN)),
    services: Services = Depends(get_services),
) -> dict[str, Any]:
    if services.agent_registry is None:
        raise NotFound("agent registry")
    spec = AgentSpec.parse(body)
    record = await services.agent_registry.create(principal.tenant_id, spec)
    return {"id": record.id, "name": record.name, "status": record.status, "version": None}


@router.post("/v1/agents/{agent_id}/versions", status_code=201)
async def publish_version(
    agent_id: str,
    body: dict[str, Any],
    principal: Principal = Depends(require_role(HubRole.ADMIN)),
    services: Services = Depends(get_services),
) -> dict[str, Any]:
    if services.agent_registry is None or services.graph_registry is None:
        raise NotFound("agent registry")
    owned = await services.agents.get_visible(principal.tenant_id, agent_id)
    if owned is None or owned.tenant_id != principal.tenant_id:
        raise NotFound("agent", agent_id)
    spec = AgentSpec.parse(body)
    settings = await services.tenant_settings.get(principal.tenant_id)
    validate_agent(spec, settings, services.aliases, services.graph_registry.graph_types)
    await validate_targets(services.agents, principal.tenant_id, spec)
    tools = await resolve_tools(services.registry_tools, principal.tenant_id, spec)
    if services.extensions is not None:
        await services.extensions.gates.check(principal.tenant_id, agent_id, spec.spec_hash(), tools)
    version = await services.agent_registry.publish(
        principal.tenant_id, agent_id, spec, principal.user_id, tools
    )
    # Provision the agent key before admitting runs through enablement (a no-op in direct mode).
    await services.llm_keys.ensure_key(
        principal.tenant_id, agent_id, models=services.aliases.models(settings.allowed_model_aliases)
    )
    await services.agents.set_enabled(principal.tenant_id, agent_id, enabled=True, actor=principal.user_id)
    return {"id": agent_id, "version": version, "spec_hash": spec.spec_hash()}


@router.delete("/v1/agents/{agent_id}")
async def archive_agent(
    agent_id: str,
    principal: Principal = Depends(require_role(HubRole.ADMIN)),
    services: Services = Depends(get_services),
) -> dict[str, Any]:
    if services.agent_registry is None:
        raise NotFound("agent registry")
    await services.agent_registry.archive(principal.tenant_id, agent_id)
    return {"id": agent_id, "status": "disabled"}
