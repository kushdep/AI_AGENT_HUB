"""MongoDB version of ``agent_hub.store.agent_registry`` (tenant agent writes; versions are insert-only)."""

from __future__ import annotations

from typing import Any

from pymongo.errors import DuplicateKeyError

from agent_hub.common.errors import Conflict, NotFound
from agent_hub.common.ids import new_id
from agent_hub.common.specs import AgentSpec
from agent_hub.store.mongo.db import MongoDatabase, MongoTx, row
from agent_hub.store.records import AgentRecord


async def _lock_agent(tx: MongoTx, tenant_id: str, agent_id: str) -> dict[str, Any] | None:
    """``SELECT ... FOR UPDATE``: a write to the agent row serialises concurrent publishers."""
    return await tx.coll("agents").find_one_and_update(
        {"id": agent_id, "tenant_id": tenant_id}, {"$inc": {"publish_lock": 1}}
    )


async def _next_version(tx: MongoTx, agent_id: str) -> int:
    latest = await tx.coll("agent_versions").find_one({"agent_id": agent_id}, sort=[("version", -1)])
    return int(latest["version"]) + 1 if latest else 1


class AgentRegistryStore:
    def __init__(self, db: MongoDatabase) -> None:
        self._db = db

    async def create(self, tenant_id: str, spec: AgentSpec) -> AgentRecord:
        try:
            doc = (
                await self._db.tenant(tenant_id)
                .coll("agents")
                .insert_one(
                    {
                        "id": new_id("agt"),
                        "tenant_id": tenant_id,
                        "name": spec.metadata.name,
                        "title": spec.metadata.title,
                        "description": spec.metadata.description,
                        "status": "disabled",
                        "capabilities": spec.spec.capabilities or [],
                    }
                )
            )
        except DuplicateKeyError as exc:
            raise Conflict("An agent with this name already exists.") from exc
        return AgentRecord.from_row(row(doc))

    async def publish(
        self, tenant_id: str, agent_id: str, spec: AgentSpec, actor: str, tools: list[dict[str, Any]]
    ) -> int:
        async def work(tx: MongoTx) -> int:
            agent = await _lock_agent(tx, tenant_id, agent_id)
            if agent is None:
                raise NotFound("agent", agent_id)
            if agent["name"] != spec.metadata.name:
                raise Conflict("The agent name cannot change.")
            previous = await tx.coll("agent_versions").find_one(
                {"agent_id": agent_id, "spec_hash": spec.spec_hash()}, sort=[("version", -1)]
            )
            if previous and previous["version"] == agent.get("current_version"):
                return int(previous["version"])
            version = await _next_version(tx, agent_id)
            await tx.coll("agent_versions").insert_one(
                {
                    "tenant_id": tenant_id,
                    "agent_id": agent_id,
                    "version": version,
                    "spec": spec.document(),
                    "spec_hash": spec.spec_hash(),
                    "resolved_tools": tools,
                    "capabilities": spec.spec.capabilities or [],
                    "created_by": actor,
                }
            )
            await tx.coll("agents").update_one(
                {"id": agent_id},
                {
                    "$set": {
                        "current_version": version,
                        "status": "active",
                        "title": spec.metadata.title,
                        "description": spec.metadata.description,
                        "capabilities": spec.spec.capabilities or [],
                    }
                },
            )
            return version

        return await self._db.run_tx(tenant_id, work)

    async def archive(self, tenant_id: str, agent_id: str) -> None:
        matched = (
            await self._db.tenant(tenant_id)
            .coll("agents")
            .update_one({"id": agent_id, "tenant_id": tenant_id}, {"$set": {"status": "disabled"}})
        )
        if not matched:
            raise NotFound("agent", agent_id)

    async def activate(self, tenant_id: str, agent_id: str, version: int) -> None:
        async def work(tx: MongoTx) -> None:
            agent = await _lock_agent(tx, tenant_id, agent_id)
            ver = await tx.coll("agent_versions").find_one(
                {"agent_id": agent_id, "version": version, "tenant_id": tenant_id}
            )
            if agent is None or ver is None:
                raise NotFound("agent version")
            await tx.coll("agents").update_one(
                {"id": agent_id},
                {
                    "$set": {
                        "current_version": version,
                        "status": "active",
                        "capabilities": list(ver.get("capabilities") or []),
                        "title": ver["spec"]["metadata"]["title"],
                        "description": ver["spec"]["metadata"].get("description", ""),
                    }
                },
            )

        await self._db.run_tx(tenant_id, work)

    async def decide_prompt(
        self, tenant: str, id_: str, actor: str, decision: str, note: str, audit: Any
    ) -> dict[str, Any]:
        from agent_hub.audit.models import AuditActor, AuditEvent
        from agent_hub.common.errors import Forbidden
        from agent_hub.common.time import utcnow

        async def work(tx: MongoTx) -> dict[str, Any]:
            proposals = tx.coll("prompt_proposals")
            proposal = await proposals.find_one_and_update({"id": id_}, {"$inc": {"decide_lock": 1}})
            if proposal is None:
                raise NotFound("prompt proposal", id_)
            proposal = row(proposal) or {}
            proposal.pop("decide_lock", None)
            target = "approved" if decision == "approve" else "rejected"
            if proposal["status"] != "pending":
                if proposal["status"] == target:
                    return proposal
                raise Conflict("Prompt proposal has already been decided.")
            if proposal["expires_at"] <= utcnow():
                raise Conflict("Prompt proposal expired.")
            if actor == proposal["requested_by"]:
                raise Forbidden("Self-approval is not allowed.")
            version = None
            if decision == "approve":
                agent = await _lock_agent(tx, tenant, proposal["agent_id"])
                if agent is None:
                    raise NotFound("tenant agent")
                if agent.get("current_version") != proposal["base_version"]:
                    raise Conflict("Agent changed since this proposal; submit a new proposal.")
                spec = AgentSpec.parse(dict(proposal["spec"]))
                version = await _next_version(tx, agent["id"])
                await tx.coll("agent_versions").insert_one(
                    {
                        "agent_id": agent["id"],
                        "version": version,
                        "tenant_id": tenant,
                        "spec": spec.document(),
                        "spec_hash": spec.spec_hash(),
                        "resolved_tools": proposal["resolved_tools"],
                        "capabilities": spec.spec.capabilities or [],
                        "created_by": actor,
                    }
                )
                await tx.coll("agents").update_one(
                    {"id": agent["id"]}, {"$set": {"current_version": version}}
                )
                await tx.coll("prompt_versions").insert_one(
                    {
                        "tenant_id": tenant,
                        "agent_id": agent["id"],
                        "agent_version": version,
                        "system": spec.spec.prompt.system,
                        "proposal_id": id_,
                        "created_by": actor,
                    }
                )
            updated = await proposals.find_one_and_update(
                {"id": id_},
                {
                    "$set": {
                        "status": target,
                        "decided_by": actor,
                        "decision_note": note,
                        "published_version": version,
                    }
                },
            )
            if audit:
                await audit.record(
                    tx,
                    tenant,
                    AuditEvent(
                        action="prompt." + target,
                        actor=AuditActor(type="user", id=actor),
                        target_type="prompt_proposal",
                        target_id=id_,
                        outcome="success",
                        details={"agent_id": proposal["agent_id"], "published_version": version},
                    ),
                )
            result = row(updated) or {}
            result.pop("decide_lock", None)
            return result

        return await self._db.run_tx(tenant, work)
