"""Tenant administration and user-scoped memory APIs."""

from __future__ import annotations

from typing import Any, Literal
from zoneinfo import ZoneInfo

from fastapi import APIRouter, Depends
from pydantic import BaseModel, ConfigDict, Field, field_validator

from agent_hub.api.deps import get_services, require_principal, require_role
from agent_hub.api.services import Services
from agent_hub.common.errors import NotFound
from agent_hub.common.ids import new_id
from agent_hub.common.time import utcnow
from agent_hub.identity.principal import HubRole, Principal
from agent_hub.knowledge.sql import quote
from agent_hub.triggers.cron import parse_cron

router = APIRouter(prefix="/v1", tags=["memory", "triggers", "catalogs"])
admin = require_role(HubRole.ADMIN)


class Strict(BaseModel):
    model_config = ConfigDict(extra="forbid")


class ServicePrincipalIn(Strict):
    name: str = Field(min_length=1, max_length=120)
    roles: list[Literal["hub.user", "hub.tool_invoker"]] = Field(default=["hub.user"])
    scopes: list[str] = Field(default_factory=list, max_length=64)

    @field_validator("scopes")
    @classmethod
    def scopes_safe(cls, value: list[str]) -> list[str]:
        if any(s.startswith(("platform:", "tenant:", "approvals:")) or len(s) > 100 for s in value):
            raise ValueError("Human administrative scopes are not available to service principals")
        return sorted(set(value))


class PartnerIn(Strict):
    name: str = Field(min_length=1, max_length=120)
    principal_id: str
    rpm: int = Field(default=60, ge=1, le=10000)


class TriggerIn(Strict):
    name: str = Field(min_length=1, max_length=120)
    event_type: str = Field(min_length=1, max_length=120)
    agent_id: str
    principal_id: str
    conditions: dict[str, Any] = Field(default_factory=dict, max_length=20)
    input_mapping: dict[str, Any] = Field(max_length=20)


class ScheduleIn(Strict):
    name: str = Field(min_length=1, max_length=120)
    cron: str
    timezone: str = "UTC"
    agent_id: str
    principal_id: str
    input: dict[str, Any]
    misfire: Literal["latest", "skip", "catch_up"] = "latest"

    @field_validator("cron")
    @classmethod
    def valid_cron(cls, value: str) -> str:
        parse_cron(value)
        return value

    @field_validator("timezone")
    @classmethod
    def valid_timezone(cls, value: str) -> str:
        ZoneInfo(value)
        return value

    @field_validator("input")
    @classmethod
    def valid_input(cls, value: dict[str, Any]) -> dict[str, Any]:
        if not isinstance(value.get("message"), str) or not 1 <= len(value["message"]) <= 100000:
            raise ValueError("Schedule input requires a bounded message")
        return value


class SkillIn(Strict):
    id: str | None = None
    name: str = Field(min_length=1, max_length=120)
    version: int = Field(default=1, ge=1)
    description: str = Field(max_length=2000)
    content: str = Field(min_length=1, max_length=50000)


class SqlSourceIn(Strict):
    name: str = Field(min_length=1, max_length=120)
    credential_ref: str = Field(pattern=r"^sql_[a-z0-9_]{1,58}$")
    tables: dict[str, list[str]] = Field(min_length=1, max_length=100)
    row_limit: int = Field(default=100, ge=1, le=1000)
    timeout_ms: int = Field(default=5000, ge=100, le=30000)

    @field_validator("tables")
    @classmethod
    def valid_tables(cls, value: dict[str, list[str]]) -> dict[str, list[str]]:
        for table, columns in value.items():
            if len(table.split(".")) != 2 or not columns or len(columns) > 100:
                raise ValueError("Use schema-qualified tables with a bounded column allowlist")
            for part in [*table.split("."), *columns]:
                quote(part)
        return value


class ProposalIn(Strict):
    system: str = Field(min_length=1, max_length=20000)
    reason: str = Field(min_length=1, max_length=2000)


class DecisionIn(Strict):
    decision: Literal["approve", "reject"]
    note: str = Field(default="", max_length=2000)


class MemoryIn(Strict):
    agent_id: str
    content: str = Field(min_length=1, max_length=2000)
    retention_days: int = Field(default=30, ge=1, le=365)


def extension(services: Services) -> Any:
    if services.extensions is None:
        raise NotFound("extensions")
    return services.extensions


async def target(services: Services, p: Principal, id_: str) -> None:
    if await services.agents.get_enabled(p.tenant_id, id_) is None:
        raise NotFound("enabled agent", id_)


@router.post("/service-principals", status_code=201)
async def create_principal(
    body: ServicePrincipalIn, p: Principal = Depends(admin), s: Services = Depends(get_services)
) -> dict[str, Any]:
    return await extension(s).store.insert(
        "service_principals",
        p.tenant_id,
        {"id": new_id("spr"), **body.model_dump(), "created_by": p.user_id, "enabled": True},
    )


@router.get("/service-principals")
async def principals(p: Principal = Depends(admin), s: Services = Depends(get_services)) -> dict[str, Any]:
    return {"data": await extension(s).store.list("service_principals", p.tenant_id)}


@router.delete("/service-principals/{id_}")
async def revoke_principal(
    id_: str, p: Principal = Depends(admin), s: Services = Depends(get_services)
) -> dict[str, Any]:
    return await extension(s).store.update("service_principals", p.tenant_id, id_, {"enabled": False})


@router.post("/partners", status_code=201)
async def create_partner(
    body: PartnerIn, p: Principal = Depends(admin), s: Services = Depends(get_services)
) -> dict[str, Any]:
    return await extension(s).partners.create(p.tenant_id, body.name, body.principal_id, body.rpm)


@router.get("/partners")
async def partners(p: Principal = Depends(admin), s: Services = Depends(get_services)) -> dict[str, Any]:
    return {
        "data": [
            {k: r[k] for k in ("id", "name", "principal_id", "rpm", "enabled")}
            for r in await extension(s).store.list("partners", p.tenant_id)
        ]
    }


@router.delete("/partners/{id_}")
async def revoke_partner(
    id_: str, p: Principal = Depends(admin), s: Services = Depends(get_services)
) -> dict[str, Any]:
    await extension(s).store.update("partners", p.tenant_id, id_, {"enabled": False})
    return {"id": id_, "enabled": False}


@router.post("/triggers", status_code=201)
async def create_trigger(
    body: TriggerIn, p: Principal = Depends(admin), s: Services = Depends(get_services)
) -> dict[str, Any]:
    await target(s, p, body.agent_id)
    await extension(s).triggers.principal(p.tenant_id, body.principal_id)
    return await extension(s).store.insert(
        "triggers", p.tenant_id, {"id": new_id("trg"), **body.model_dump(), "enabled": True}
    )


@router.get("/triggers")
async def triggers(p: Principal = Depends(admin), s: Services = Depends(get_services)) -> dict[str, Any]:
    return {"data": await extension(s).store.list("triggers", p.tenant_id)}


@router.delete("/triggers/{id_}")
async def disable_trigger(
    id_: str, p: Principal = Depends(admin), s: Services = Depends(get_services)
) -> dict[str, Any]:
    return await extension(s).store.update("triggers", p.tenant_id, id_, {"enabled": False})


@router.post("/schedules", status_code=201)
async def create_schedule(
    body: ScheduleIn, p: Principal = Depends(admin), s: Services = Depends(get_services)
) -> dict[str, Any]:
    await target(s, p, body.agent_id)
    await extension(s).triggers.principal(p.tenant_id, body.principal_id)
    return await extension(s).store.insert(
        "schedules",
        p.tenant_id,
        {"id": new_id("sch"), **body.model_dump(), "enabled": True, "last_tick": utcnow()},
    )


@router.get("/schedules")
async def schedules(p: Principal = Depends(admin), s: Services = Depends(get_services)) -> dict[str, Any]:
    return {"data": await extension(s).store.list("schedules", p.tenant_id)}


@router.delete("/schedules/{id_}")
async def disable_schedule(
    id_: str, p: Principal = Depends(admin), s: Services = Depends(get_services)
) -> dict[str, Any]:
    return await extension(s).store.update("schedules", p.tenant_id, id_, {"enabled": False})


@router.post("/skills", status_code=201)
async def publish_skill(
    body: SkillIn, p: Principal = Depends(admin), s: Services = Depends(get_services)
) -> dict[str, Any]:
    return await extension(s).store.insert(
        "skills", p.tenant_id, {**body.model_dump(), "id": body.id or new_id("skl")}
    )


@router.post("/knowledge/sql-sources", status_code=201)
async def create_sql_source(
    body: SqlSourceIn, p: Principal = Depends(admin), s: Services = Depends(get_services)
) -> dict[str, Any]:
    return await extension(s).store.insert(
        "sql_sources", p.tenant_id, {"id": new_id("sql"), **body.model_dump()}
    )


@router.get("/memory")
async def recall(
    agent_id: str,
    query: str = "",
    p: Principal = Depends(require_principal),
    s: Services = Depends(get_services),
) -> dict[str, Any]:
    await target(s, p, agent_id)
    return {"data": await extension(s).memory.recall(p.tenant_id, p.user_id, agent_id, query)}


@router.post("/memory", status_code=201)
async def remember(
    body: MemoryIn, p: Principal = Depends(require_principal), s: Services = Depends(get_services)
) -> dict[str, Any]:
    await target(s, p, body.agent_id)
    return await extension(s).memory.remember(
        p.tenant_id, p.user_id, body.agent_id, body.content, retention_days=body.retention_days
    )


@router.delete("/memory/{id_}")
async def forget(
    id_: str, p: Principal = Depends(require_principal), s: Services = Depends(get_services)
) -> dict[str, Any]:
    await extension(s).memory.forget(p.tenant_id, p.user_id, id_, admin=p.is_admin)
    return {"id": id_, "deleted": True}


@router.post("/agents/{agent_id}/prompt-proposals", status_code=201)
async def propose(
    agent_id: str,
    body: ProposalIn,
    p: Principal = Depends(require_principal),
    s: Services = Depends(get_services),
) -> dict[str, Any]:
    return await extension(s).prompts.propose(p, agent_id, body.system, body.reason)


@router.get("/prompt-proposals")
async def proposals(
    p: Principal = Depends(require_role(HubRole.ADMIN, HubRole.APPROVER)), s: Services = Depends(get_services)
) -> dict[str, Any]:
    return {"data": await extension(s).store.list("prompt_proposals", p.tenant_id, {"status": "pending"})}


@router.post("/prompt-proposals/{id_}/decisions")
async def decide(
    id_: str,
    body: DecisionIn,
    p: Principal = Depends(require_role(HubRole.APPROVER)),
    s: Services = Depends(get_services),
) -> dict[str, Any]:
    return await extension(s).prompts.decide(p, id_, body.decision, body.note)


@router.post("/agents/{agent_id}/versions/{version}/activate")
async def activate(
    agent_id: str, version: int, p: Principal = Depends(admin), s: Services = Depends(get_services)
) -> dict[str, Any]:
    await extension(s).prompts.rollback(p, agent_id, version)
    return {"id": agent_id, "version": version}


class SandboxServerIn(Strict):
    name: str = Field(min_length=1, max_length=120)
    command: list[str] = Field(min_length=1, max_length=20)

    @field_validator("command")
    @classmethod
    def bounded_command(cls, value: list[str]) -> list[str]:
        if any(not v or len(v) > 2000 or "\0" in v for v in value):
            raise ValueError("Invalid MCP command")
        return value


@router.post("/sandbox/mcp-servers", status_code=201)
async def sandbox_server(
    body: SandboxServerIn, p: Principal = Depends(admin), s: Services = Depends(get_services)
) -> dict[str, Any]:
    return await extension(s).store.insert(
        "sandbox_servers", p.tenant_id, {"id": new_id("mcp"), **body.model_dump()}
    )
