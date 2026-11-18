"""Publish-time validation at the agent trust boundary."""

from __future__ import annotations

from typing import Any

from agent_hub.common.errors import AgentSpecInvalid
from agent_hub.common.specs import AgentSpec, TenantSettings
from agent_hub.llm.aliases import AliasResolver


def validate_agent(
    spec: AgentSpec, settings: TenantSettings, aliases: AliasResolver, graph_types: list[str]
) -> None:
    errors = []
    body = spec.spec
    if body.graph not in graph_types:
        errors.append({"path": "/spec/graph", "message": "graph is not registered"})
    required = {body.model.alias, *body.model.extra_aliases}
    if body.graph in ("router", "orchestrator", "plan_execute", "workflow") and "fast" not in required:
        errors.append({"path": "/spec/model/extra_aliases", "message": "control graphs require fast"})
    for alias in required:
        if alias not in settings.allowed_model_aliases or alias not in aliases.names:
            errors.append({"path": "/spec/model", "message": f"alias {alias} is unavailable"})
    if body.orchestrator and body.bounds and body.orchestrator.max_specialists > body.bounds.max_fanout:
        errors.append({"path": "/spec/orchestrator/max_specialists", "message": "exceeds max_fanout"})
    if body.bounds:
        for field in type(body.bounds).model_fields:
            if getattr(body.bounds, field) > getattr(settings.bounds, field):
                errors.append({"path": f"/spec/bounds/{field}", "message": "exceeds tenant bounds"})
    if body.context and body.context.compact and "fast" not in required:
        errors.append({"path": "/spec/model/extra_aliases", "message": "compaction requires fast"})
    if body.memory and body.memory.semantic and "fast" not in required:
        errors.append({"path": "/spec/model/extra_aliases", "message": "semantic extraction requires fast"})
    if errors:
        raise AgentSpecInvalid("Agent cannot be published.", details={"errors": errors})


async def resolve_tools(registry: Any, tenant_id: str, spec: AgentSpec) -> list[dict[str, Any]]:
    try:
        tools = await registry.resolve_offered(tenant_id, spec.spec.tools)
    except AgentSpecInvalid as exc:
        raise AgentSpecInvalid(
            "Agent tools could not be resolved.",
            details={"errors": [{"path": "/spec/tools", "message": exc.message}]},
        ) from exc
    return [{"name": t.name, "version": t.version} for t in tools]


async def validate_targets(agents: Any, tenant_id: str, spec: AgentSpec) -> None:
    targets: list[tuple[str, str]] = []
    body = spec.spec
    if body.workflow:
        targets += [
            (f"/spec/workflow/steps/{i}/agent_id", s.agent_id) for i, s in enumerate(body.workflow.steps)
        ]
    if body.router:
        targets += [("/spec/router/fallback_agent_id", body.router.fallback_agent_id)]
        targets += [
            (f"/spec/router/routes/{i}/agent_id", s.agent_id) for i, s in enumerate(body.router.routes)
        ]
    if body.planner:
        targets += [(f"/spec/planner/agent_ids/{i}", id_) for i, id_ in enumerate(body.planner.agent_ids)]
    errors = [
        {"path": path, "message": "target agent is not enabled for this tenant"}
        for path, id_ in targets
        if await agents.get_enabled(tenant_id, id_) is None
    ]
    if errors:
        raise AgentSpecInvalid("Agent targets could not be resolved.", details={"errors": errors})
