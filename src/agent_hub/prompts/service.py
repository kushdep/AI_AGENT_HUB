from __future__ import annotations

from datetime import timedelta
from typing import Any

from agent_hub.common.errors import Forbidden, NotFound
from agent_hub.common.ids import new_id
from agent_hub.common.specs import AgentSpec
from agent_hub.common.time import utcnow
from agent_hub.identity.principal import HubRole, Principal


class PromptService:
    def __init__(self, store: Any, agents: Any, registry: Any, audit: Any, gates: Any = None) -> None:
        self.store, self.agents, self.registry, self.audit, self.gates = store, agents, registry, audit, gates

    async def propose(self, p: Principal, agent_id: str, system: str, reason: str) -> dict[str, Any]:
        enabled = await self.agents.get_enabled(p.tenant_id, agent_id)
        if enabled is None or enabled.agent.tenant_id != p.tenant_id:
            raise NotFound("tenant agent", agent_id)
        spec = AgentSpec.parse(enabled.spec)
        document = spec.document()
        document["spec"]["prompt"]["system"] = system
        proposed = AgentSpec.parse(document)
        tools = await self.agents.get_resolved_tools(p.tenant_id, agent_id, enabled.version)
        return await self.store.insert(
            "prompt_proposals",
            p.tenant_id,
            {
                "id": new_id("ppr"),
                "agent_id": agent_id,
                "base_version": enabled.version,
                "spec": proposed.document(),
                "resolved_tools": tools,
                "reason": reason,
                "requested_by": p.user_id,
                "status": "pending",
                "expires_at": utcnow() + timedelta(days=7),
            },
        )

    async def decide(self, p: Principal, id_: str, decision: str, note: str = "") -> dict[str, Any]:
        if not p.has_role(HubRole.APPROVER) or p.user_id.startswith("service:"):
            raise Forbidden("A human tenant approver must decide procedural changes.")
        proposal = await self.store.get("prompt_proposals", p.tenant_id, id_)
        if proposal["requested_by"] == p.user_id:
            raise Forbidden("The requester cannot approve their own procedural change.")
        if decision not in {"approve", "reject"}:
            raise ValueError("Procedural decisions are approve or reject")
        if decision == "approve" and self.gates:
            await self.gates.check(
                p.tenant_id,
                proposal["agent_id"],
                AgentSpec.parse(proposal["spec"]).spec_hash(),
                proposal["resolved_tools"],
            )
        return await self.registry.decide_prompt(p.tenant_id, id_, p.user_id, decision, note, self.audit)

    async def rollback(self, p: Principal, agent_id: str, version: int) -> None:
        if not p.has_role(HubRole.ADMIN) or p.user_id.startswith("service:"):
            raise Forbidden("A human tenant admin must activate previous versions.")
        await self.registry.activate(p.tenant_id, agent_id, version)
