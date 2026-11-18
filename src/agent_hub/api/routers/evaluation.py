from __future__ import annotations

from typing import Any

from fastapi import APIRouter, Depends
from pydantic import BaseModel, ConfigDict, Field, model_validator

from agent_hub.api.deps import get_services, require_role
from agent_hub.api.routers.extensions import extension
from agent_hub.api.services import Services
from agent_hub.common.errors import NotFound
from agent_hub.common.ids import new_id
from agent_hub.common.specs import AgentSpec
from agent_hub.evaluation.replay import replay_graph
from agent_hub.identity.principal import HubRole, Principal
from agent_hub.registry.service import resolve_tools, validate_agent

router = APIRouter(prefix="/v1/evals", tags=["evaluation"])
admin = require_role(HubRole.ADMIN)


class DatasetIn(BaseModel):
    model_config = ConfigDict(extra="forbid")
    id: str | None = None
    name: str = Field(min_length=1, max_length=120)
    revision: int = Field(default=1, ge=1)
    cases: list[dict[str, Any]] = Field(min_length=1, max_length=500)

    @model_validator(mode="after")
    def valid(self) -> DatasetIn:
        ids = set()
        for case in self.cases:
            if (
                not isinstance(case.get("id"), str)
                or case["id"] in ids
                or not isinstance(case.get("input"), dict)
            ):
                raise ValueError("Cases need unique IDs and an input object")
            if not any(key in case for key in ("expected", "contains", "excludes", "citations")):
                raise ValueError("Cases need a rule assertion; model judges can add a rubric")
            ids.add(case["id"])
        return self


class EvalIn(BaseModel):
    model_config = ConfigDict(extra="forbid")
    agent_id: str
    spec: dict[str, Any]
    dataset_id: str
    revision: int = Field(default=1, ge=1)


class BaselineIn(BaseModel):
    model_config = ConfigDict(extra="forbid")
    report_id: str
    min_score: float = Field(default=0.85, ge=0, le=1)
    max_drop: float = Field(default=0, ge=0, le=1)


@router.post("/datasets", status_code=201)
async def dataset(
    body: DatasetIn, p: Principal = Depends(admin), s: Services = Depends(get_services)
) -> dict[str, Any]:
    return await extension(s).store.insert(
        "eval_datasets",
        p.tenant_id,
        {**body.model_dump(), "id": body.id or new_id("eds"), "created_by": p.user_id},
    )


@router.post("/runs", status_code=201)
async def evaluate(
    body: EvalIn, p: Principal = Depends(admin), s: Services = Depends(get_services)
) -> dict[str, Any]:
    owned = await s.agents.get_visible(p.tenant_id, body.agent_id)
    if owned is None or owned.tenant_id != p.tenant_id:
        raise NotFound("tenant agent", body.agent_id)
    spec = AgentSpec.parse(body.spec)
    if s.graph_registry is None:
        raise NotFound("graph registry")
    validate_agent(spec, await s.tenant_settings.get(p.tenant_id), s.aliases, s.graph_registry.graph_types)
    tools = await resolve_tools(s.registry_tools, p.tenant_id, spec)
    datasets = await extension(s).store.list(
        "eval_datasets", p.tenant_id, {"id": body.dataset_id, "revision": body.revision}, limit=1
    )
    if not datasets:
        raise NotFound("dataset", body.dataset_id)
    return await extension(s).gates.evaluate(
        p.tenant_id, body.agent_id, spec, tools, datasets[0], replay_graph
    )


@router.post("/baselines", status_code=201)
async def baseline(
    body: BaselineIn, p: Principal = Depends(admin), s: Services = Depends(get_services)
) -> dict[str, Any]:
    store = extension(s).store
    report = await store.get("eval_reports", p.tenant_id, body.report_id)
    values = {
        "agent_id": report["agent_id"],
        "dataset_id": report["dataset_id"],
        "dataset_revision": report["dataset_revision"],
        "min_score": body.min_score,
        "max_drop": body.max_drop,
        "report_id": body.report_id,
    }
    existing = await store.list("eval_baselines", p.tenant_id, {"agent_id": report["agent_id"]}, limit=1)
    if existing:
        return await store.update("eval_baselines", p.tenant_id, existing[0]["id"], values)
    return await store.insert("eval_baselines", p.tenant_id, {"id": new_id("eds"), **values})


@router.get("/reports/{id_}")
async def report(
    id_: str, p: Principal = Depends(admin), s: Services = Depends(get_services)
) -> dict[str, Any]:
    return await extension(s).store.get("eval_reports", p.tenant_id, id_)
