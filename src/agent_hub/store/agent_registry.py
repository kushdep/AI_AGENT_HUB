"""Tenant-owned agent writes; published version rows are insert-only."""

from __future__ import annotations

from typing import Any

from sqlalchemy import func, select, update
from sqlalchemy.exc import IntegrityError

from agent_hub.common.errors import Conflict, NotFound
from agent_hub.common.ids import new_id
from agent_hub.common.specs import AgentSpec
from agent_hub.store import tables as t
from agent_hub.store.db import Database
from agent_hub.store.records import AgentRecord


class AgentRegistryStore:
    def __init__(self, db: Database) -> None:
        self._db = db

    async def create(self, tenant_id: str, spec: AgentSpec) -> AgentRecord:
        try:
            async with self._db.tenant_session(tenant_id) as conn:
                row = (
                    await conn.execute(
                        t.agents.insert()
                        .values(
                            id=new_id("agt"),
                            tenant_id=tenant_id,
                            name=spec.metadata.name,
                            title=spec.metadata.title,
                            description=spec.metadata.description,
                            status="disabled",
                            capabilities=spec.spec.capabilities or [],
                        )
                        .returning(*t.agents.c)
                    )
                ).one()
        except IntegrityError as exc:
            if "agents_name_uq" in str(exc.orig):
                raise Conflict("An agent with this name already exists.") from exc
            raise
        return AgentRecord.from_row(row)

    async def publish(
        self, tenant_id: str, agent_id: str, spec: AgentSpec, actor: str, tools: list[dict[str, Any]]
    ) -> int:
        async with self._db.tenant_session(tenant_id) as conn:
            agent = (
                await conn.execute(
                    select(t.agents)
                    .where(
                        t.agents.c.id == agent_id,
                        t.agents.c.tenant_id == tenant_id,
                    )
                    .with_for_update()
                )
            ).first()
            if agent is None:
                raise NotFound("agent", agent_id)
            if agent.name != spec.metadata.name:
                raise Conflict("The agent name cannot change.")
            previous = (
                await conn.execute(
                    select(t.agent_versions)
                    .where(
                        t.agent_versions.c.agent_id == agent_id,
                        t.agent_versions.c.spec_hash == spec.spec_hash(),
                    )
                    .order_by(t.agent_versions.c.version.desc())
                )
            ).first()
            if previous and previous.version == agent.current_version:
                return int(previous.version)
            version = (
                int(
                    (
                        await conn.execute(
                            select(func.coalesce(func.max(t.agent_versions.c.version), 0)).where(
                                t.agent_versions.c.agent_id == agent_id
                            )
                        )
                    ).scalar_one()
                )
                + 1
            )
            await conn.execute(
                t.agent_versions.insert().values(
                    tenant_id=tenant_id,
                    agent_id=agent_id,
                    version=version,
                    spec=spec.document(),
                    spec_hash=spec.spec_hash(),
                    resolved_tools=tools,
                    capabilities=spec.spec.capabilities or [],
                    created_by=actor,
                )
            )
            await conn.execute(
                update(t.agents)
                .where(t.agents.c.id == agent_id)
                .values(
                    current_version=version,
                    status="active",
                    title=spec.metadata.title,
                    description=spec.metadata.description,
                    capabilities=spec.spec.capabilities or [],
                )
            )
        return version

    async def archive(self, tenant_id: str, agent_id: str) -> None:
        async with self._db.tenant_session(tenant_id) as conn:
            row = (
                await conn.execute(
                    update(t.agents)
                    .where(
                        t.agents.c.id == agent_id,
                        t.agents.c.tenant_id == tenant_id,
                    )
                    .values(status="disabled")
                    .returning(t.agents.c.id)
                )
            ).first()
            if row is None:
                raise NotFound("agent", agent_id)

    async def activate(self, tenant_id: str, agent_id: str, version: int) -> None:
        async with self._db.tenant_session(tenant_id) as conn:
            agent = (
                await conn.execute(
                    select(t.agents)
                    .where(
                        t.agents.c.id == agent_id,
                        t.agents.c.tenant_id == tenant_id,
                    )
                    .with_for_update()
                )
            ).first()
            row = (
                await conn.execute(
                    select(t.agent_versions).where(
                        t.agent_versions.c.agent_id == agent_id,
                        t.agent_versions.c.version == version,
                        t.agent_versions.c.tenant_id == tenant_id,
                    )
                )
            ).first()
            if agent is None or row is None:
                raise NotFound("agent version")
            await conn.execute(
                update(t.agents)
                .where(t.agents.c.id == agent_id)
                .values(
                    current_version=version,
                    status="active",
                    capabilities=list(row.capabilities),
                    title=row.spec["metadata"]["title"],
                    description=row.spec["metadata"].get("description", ""),
                )
            )

    async def decide_prompt(
        self, tenant: str, id_: str, actor: str, decision: str, note: str, audit: Any
    ) -> dict[str, Any]:
        from sqlalchemy import text

        from agent_hub.audit.models import AuditActor, AuditEvent
        from agent_hub.common.errors import Forbidden
        from agent_hub.common.time import utcnow

        async with self._db.tenant_session(tenant) as conn:
            proposal = (
                (
                    await conn.execute(
                        text("SELECT * FROM hub.prompt_proposals WHERE id=:id FOR UPDATE"), {"id": id_}
                    )
                )
                .mappings()
                .first()
            )
            if proposal is None:
                raise NotFound("prompt proposal", id_)
            target = "approved" if decision == "approve" else "rejected"
            if proposal["status"] != "pending":
                if proposal["status"] == target:
                    return dict(proposal)
                raise Conflict("Prompt proposal has already been decided.")
            if proposal["expires_at"] <= utcnow():
                raise Conflict("Prompt proposal expired.")
            if actor == proposal["requested_by"]:
                raise Forbidden("Self-approval is not allowed.")
            version = None
            if decision == "approve":
                agent = (
                    await conn.execute(
                        select(t.agents)
                        .where(t.agents.c.id == proposal["agent_id"], t.agents.c.tenant_id == tenant)
                        .with_for_update()
                    )
                ).first()
                if agent is None:
                    raise NotFound("tenant agent")
                if agent.current_version != proposal["base_version"]:
                    raise Conflict("Agent changed since this proposal; submit a new proposal.")
                spec = AgentSpec.parse(dict(proposal["spec"]))
                version = (
                    int(
                        (
                            await conn.execute(
                                select(func.max(t.agent_versions.c.version)).where(
                                    t.agent_versions.c.agent_id == agent.id
                                )
                            )
                        ).scalar_one()
                    )
                    + 1
                )
                await conn.execute(
                    t.agent_versions.insert().values(
                        agent_id=agent.id,
                        version=version,
                        tenant_id=tenant,
                        spec=spec.document(),
                        spec_hash=spec.spec_hash(),
                        resolved_tools=proposal["resolved_tools"],
                        capabilities=spec.spec.capabilities or [],
                        created_by=actor,
                    )
                )
                await conn.execute(
                    update(t.agents).where(t.agents.c.id == agent.id).values(current_version=version)
                )
                await conn.execute(
                    text("""INSERT INTO hub.prompt_versions
                    (tenant_id,agent_id,agent_version,system,proposal_id,created_by)
                    VALUES(:tenant,:agent,:version,:system,:proposal,:actor)"""),
                    {
                        "tenant": tenant,
                        "agent": agent.id,
                        "version": version,
                        "system": spec.spec.prompt.system,
                        "proposal": id_,
                        "actor": actor,
                    },
                )
            row = (
                (
                    await conn.execute(
                        text("""UPDATE hub.prompt_proposals SET status=:status,decided_by=:actor,
                decision_note=:note,published_version=:version WHERE id=:id RETURNING *"""),
                        {"status": target, "actor": actor, "note": note, "version": version, "id": id_},
                    )
                )
                .mappings()
                .one()
            )
            if audit:
                await audit.record(
                    conn,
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
            return dict(row)
