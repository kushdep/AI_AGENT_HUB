"""Repositories: the only code that issues SQL (LLD 00 section 4).

Every tenant-scoped query runs inside ``Database.tenant_session`` so RLS applies; platform
writes (tenants, platform agents, enablement, keys) use the ``hub_platform`` pool.
"""

from __future__ import annotations

import builtins
from collections import defaultdict
from collections.abc import Awaitable, Callable, Iterable, Sequence
from dataclasses import dataclass
from typing import Any

from sqlalchemy import and_, func, select, text, update
from sqlalchemy.dialects.postgresql import insert as pg_insert
from sqlalchemy.exc import IntegrityError
from sqlalchemy.ext.asyncio import AsyncConnection

from agent_hub.common.errors import NotFound
from agent_hub.common.ids import new_id
from agent_hub.store import tables as t
from agent_hub.store.db import Database
from agent_hub.store.records import (
    AgentRecord,
    EnabledAgent,
    EventRecord,
    LlmKeyRecord,
    RunRecord,
    SessionRecord,
    TenantRecord,
)


class ActiveRunExists(Exception):
    def __init__(self, active_run_id: str | None) -> None:
        super().__init__("an active run already exists in this session")
        self.active_run_id = active_run_id


class IdempotencyKeyTaken(Exception):
    pass


class TenantStore:
    def __init__(self, db: Database) -> None:
        self._db = db

    async def get_by_external_ref(self, external_ref: str) -> TenantRecord | None:
        async with self._db.app_session() as conn:
            row = (
                await conn.execute(select(t.tenants).where(t.tenants.c.external_ref == external_ref))
            ).first()
        return TenantRecord.from_row(row) if row else None

    async def get(self, tenant_id: str) -> TenantRecord | None:
        async with self._db.app_session() as conn:
            row = (await conn.execute(select(t.tenants).where(t.tenants.c.id == tenant_id))).first()
        return TenantRecord.from_row(row) if row else None

    async def create(self, external_ref: str, name: str) -> tuple[TenantRecord, bool]:
        """Insert a tenant in ``provisioning``; returns ``(tenant, created)``."""
        async with self._db.platform_session() as conn:
            stmt = (
                pg_insert(t.tenants)
                .values(id=new_id("ten"), external_ref=external_ref, name=name, status="provisioning")
                .on_conflict_do_nothing(index_elements=["external_ref"])
                .returning(*t.tenants.c)
            )
            row = (await conn.execute(stmt)).first()
            if row is not None:
                return TenantRecord.from_row(row), True
            existing = (
                await conn.execute(select(t.tenants).where(t.tenants.c.external_ref == external_ref))
            ).one()
            return TenantRecord.from_row(existing), False

    async def update(self, tenant_id: str, **values: Any) -> TenantRecord | None:
        clean = {k: v for k, v in values.items() if v is not None}
        if not clean:
            return await self.get(tenant_id)
        async with self._db.platform_session() as conn:
            stmt = (
                update(t.tenants).where(t.tenants.c.id == tenant_id).values(**clean).returning(*t.tenants.c)
            )
            row = (await conn.execute(stmt)).first()
        return TenantRecord.from_row(row) if row else None


class SettingsStore:
    def __init__(self, db: Database) -> None:
        self._db = db

    async def get(self, tenant_id: str) -> tuple[dict[str, Any], int] | None:
        async with self._db.tenant_session(tenant_id) as conn:
            row = (
                await conn.execute(
                    select(t.tenant_settings.c.settings, t.tenant_settings.c.version).where(
                        t.tenant_settings.c.tenant_id == tenant_id
                    )
                )
            ).first()
        return (dict(row.settings), int(row.version)) if row else None

    async def put(self, tenant_id: str, settings: dict[str, Any], actor: str) -> int:
        async with self._db.platform_session(tenant_id) as conn:
            insert = pg_insert(t.tenant_settings).values(
                tenant_id=tenant_id, settings=settings, version=1, updated_by=actor
            )
            stmt = insert.on_conflict_do_update(
                index_elements=["tenant_id"],
                set_={
                    "settings": insert.excluded.settings,
                    "version": t.tenant_settings.c.version + 1,
                    "updated_by": actor,
                    "updated_at": func.now(),
                },
            ).returning(t.tenant_settings.c.version)
            return int((await conn.execute(stmt)).scalar_one())


class AgentStore:
    def __init__(self, db: Database) -> None:
        self._db = db

    @staticmethod
    def _enabled_query(tenant_id: str) -> Any:
        version = func.coalesce(t.tenant_agents.c.pinned_version, t.agents.c.current_version).label("version")
        return (
            select(t.agents, version, t.agent_versions.c.spec)
            .join(t.tenant_agents, t.tenant_agents.c.agent_id == t.agents.c.id)
            .join(
                t.agent_versions,
                and_(
                    t.agent_versions.c.agent_id == t.agents.c.id,
                    t.agent_versions.c.version
                    == func.coalesce(t.tenant_agents.c.pinned_version, t.agents.c.current_version),
                ),
            )
            .where(
                t.tenant_agents.c.tenant_id == tenant_id,
                t.tenant_agents.c.enabled.is_(True),
                t.agents.c.status == "active",
            )
        )

    @staticmethod
    def _enabled(row: Any) -> EnabledAgent:
        return EnabledAgent(agent=AgentRecord.from_row(row), version=int(row.version), spec=dict(row.spec))

    async def get_enabled(self, tenant_id: str, agent_id: str) -> EnabledAgent | None:
        async with self._db.tenant_session(tenant_id) as conn:
            row = (
                await conn.execute(
                    self._enabled_query(tenant_id).where(
                        (t.agents.c.name == agent_id.removeprefix("platform:"))
                        & t.agents.c.tenant_id.is_(None)
                        if agent_id.startswith("platform:")
                        else t.agents.c.id == agent_id
                    )
                )
            ).first()
        return self._enabled(row) if row else None

    async def list_enabled(self, tenant_id: str) -> list[EnabledAgent]:
        async with self._db.tenant_session(tenant_id) as conn:
            rows = (await conn.execute(self._enabled_query(tenant_id).order_by(t.agents.c.name))).all()
        return [self._enabled(r) for r in rows]

    async def get_version_spec(self, tenant_id: str, agent_id: str, version: int) -> dict[str, Any] | None:
        async with self._db.tenant_session(tenant_id) as conn:
            spec = (
                await conn.execute(
                    select(t.agent_versions.c.spec).where(
                        t.agent_versions.c.agent_id == agent_id, t.agent_versions.c.version == version
                    )
                )
            ).scalar_one_or_none()
        return dict(spec) if spec is not None else None

    async def get_resolved_tools(self, tenant_id: str, agent_id: str, version: int) -> list[dict[str, Any]]:
        async with self._db.tenant_session(tenant_id) as conn:
            resolved = (
                await conn.execute(
                    select(t.agent_versions.c.resolved_tools).where(
                        t.agent_versions.c.agent_id == agent_id, t.agent_versions.c.version == version
                    )
                )
            ).scalar_one_or_none()
        return [dict(x) for x in (resolved or [])]

    async def get_visible(self, tenant_id: str, agent_id: str) -> AgentRecord | None:
        async with self._db.tenant_session(tenant_id) as conn:
            row = (await conn.execute(select(t.agents).where(t.agents.c.id == agent_id))).first()
        return AgentRecord.from_row(row) if row else None

    async def set_enabled(self, tenant_id: str, agent_id: str, *, enabled: bool, actor: str) -> None:
        async with self._db.platform_session(tenant_id) as conn:
            stmt = pg_insert(t.tenant_agents).values(
                tenant_id=tenant_id, agent_id=agent_id, enabled=enabled, enabled_by=actor
            )
            stmt = stmt.on_conflict_do_update(
                index_elements=["tenant_id", "agent_id"],
                set_={"enabled": enabled, "enabled_by": actor, "updated_at": func.now()},
            )
            await conn.execute(stmt)


async def sync_platform_agent(
    conn: AsyncConnection,
    spec: dict[str, Any],
    spec_hash: str,
    created_by: str,
    resolved_tools: list[dict[str, Any]] | None = None,
) -> tuple[str, int, bool]:
    """Create or version a platform agent (``tenant_id IS NULL``). Returns ``(id, version, changed)``."""
    meta = spec["metadata"]
    row = (
        await conn.execute(
            select(t.agents.c.id, t.agents.c.current_version).where(
                t.agents.c.tenant_id.is_(None), t.agents.c.name == meta["name"]
            )
        )
    ).first()
    if row is None:
        agent_id = new_id("agt")
        await conn.execute(
            t.agents.insert().values(
                id=agent_id,
                tenant_id=None,
                name=meta["name"],
                title=meta["title"],
                description=meta.get("description", ""),
                status="active",
                current_version=None,
            )
        )
        current = 0
    else:
        agent_id, current = row.id, int(row.current_version or 0)
        latest_hash = (
            await conn.execute(
                select(t.agent_versions.c.spec_hash).where(
                    t.agent_versions.c.agent_id == agent_id, t.agent_versions.c.version == current
                )
            )
        ).scalar_one_or_none()
        latest_tools = (
            await conn.execute(
                select(t.agent_versions.c.resolved_tools).where(
                    t.agent_versions.c.agent_id == agent_id, t.agent_versions.c.version == current
                )
            )
        ).scalar_one_or_none()
        if latest_hash == spec_hash and (resolved_tools is None or latest_tools == resolved_tools):
            return agent_id, current, False
    version = current + 1
    await conn.execute(
        t.agent_versions.insert().values(
            agent_id=agent_id,
            version=version,
            tenant_id=None,
            spec=spec,
            spec_hash=spec_hash,
            resolved_tools=resolved_tools or [],
            capabilities=spec["spec"].get("capabilities") or [],
            created_by=created_by,
        )
    )
    await conn.execute(
        update(t.agents)
        .where(t.agents.c.id == agent_id)
        .values(
            current_version=version,
            title=meta["title"],
            description=meta.get("description", ""),
            capabilities=spec["spec"].get("capabilities") or [],
        )
    )
    return agent_id, version, True


class LlmKeyStore:
    def __init__(self, db: Database) -> None:
        self._db = db

    async def get(self, tenant_id: str, agent_id: str) -> LlmKeyRecord | None:
        async with self._db.tenant_session(tenant_id) as conn:
            row = (
                await conn.execute(
                    select(t.llm_keys).where(
                        t.llm_keys.c.tenant_id == tenant_id, t.llm_keys.c.agent_id == agent_id
                    )
                )
            ).first()
        return LlmKeyRecord.from_row(row) if row else None

    async def upsert(
        self,
        *,
        tenant_id: str,
        agent_id: str,
        litellm_team_id: str,
        key_alias: str,
        key_ciphertext: bytes,
        kek_id: str,
        rotated: bool,
    ) -> LlmKeyRecord:
        async with self._db.platform_session(tenant_id) as conn:
            values = {
                "tenant_id": tenant_id,
                "agent_id": agent_id,
                "litellm_team_id": litellm_team_id,
                "key_alias": key_alias,
                "key_ciphertext": key_ciphertext,
                "kek_id": kek_id,
                "status": "active",
            }
            insert = pg_insert(t.llm_keys).values(id=new_id("key"), **values)
            set_: dict[str, Any] = dict(values)
            if rotated:
                set_["rotated_at"] = func.now()
            stmt = insert.on_conflict_do_update(
                index_elements=["tenant_id", "agent_id"], set_=set_
            ).returning(*t.llm_keys.c)
            return LlmKeyRecord.from_row((await conn.execute(stmt)).one())

    async def set_status(self, tenant_id: str, agent_id: str, status: str) -> None:
        async with self._db.platform_session(tenant_id) as conn:
            await conn.execute(
                update(t.llm_keys)
                .where(t.llm_keys.c.tenant_id == tenant_id, t.llm_keys.c.agent_id == agent_id)
                .values(status=status)
            )


class SessionStore:
    def __init__(self, db: Database) -> None:
        self._db = db

    async def create(
        self, *, tenant_id: str, agent_id: str, user_id: str, title: str | None, metadata: dict[str, str]
    ) -> SessionRecord:
        async with self._db.tenant_session(tenant_id) as conn:
            stmt = (
                t.sessions.insert()
                .values(
                    id=new_id("ses"),
                    tenant_id=tenant_id,
                    agent_id=agent_id,
                    user_id=user_id,
                    title=title,
                    status="active",
                    metadata=metadata,
                )
                .returning(*t.sessions.c)
            )
            return SessionRecord.from_row((await conn.execute(stmt)).one())

    async def get(self, tenant_id: str, session_id: str) -> SessionRecord | None:
        async with self._db.tenant_session(tenant_id) as conn:
            row = (await conn.execute(select(t.sessions).where(t.sessions.c.id == session_id))).first()
        return SessionRecord.from_row(row) if row else None

    async def list(
        self, tenant_id: str, *, user_id: str | None, before_id: str | None, limit: int
    ) -> list[SessionRecord]:
        stmt = select(t.sessions).where(t.sessions.c.tenant_id == tenant_id)
        if user_id is not None:
            stmt = stmt.where(t.sessions.c.user_id == user_id)
        if before_id is not None:
            stmt = stmt.where(t.sessions.c.id < before_id)
        stmt = stmt.order_by(t.sessions.c.id.desc()).limit(limit)
        async with self._db.tenant_session(tenant_id) as conn:
            rows = (await conn.execute(stmt)).all()
        return [SessionRecord.from_row(r) for r in rows]

    async def archive(self, tenant_id: str, session_id: str) -> SessionRecord | None:
        async with self._db.tenant_session(tenant_id) as conn:
            stmt = (
                update(t.sessions)
                .where(t.sessions.c.id == session_id)
                .values(status="archived")
                .returning(*t.sessions.c)
            )
            row = (await conn.execute(stmt)).first()
        return SessionRecord.from_row(row) if row else None

    async def touch(self, tenant_id: str, session_id: str) -> None:
        async with self._db.tenant_session(tenant_id) as conn:
            await conn.execute(
                update(t.sessions).where(t.sessions.c.id == session_id).values(last_run_at=func.now())
            )


@dataclass(frozen=True)
class StaleRun:
    tenant_id: str
    run_id: str
    attempt: int


class RunStore:
    def __init__(self, db: Database) -> None:
        self._db = db

    async def insert(self, values: dict[str, Any]) -> RunRecord:
        try:
            async with self._db.tenant_session(values["tenant_id"]) as conn:
                row = (await conn.execute(t.runs.insert().values(**values).returning(*t.runs.c))).one()
        except IntegrityError as exc:
            message = str(exc.orig)
            if "runs_one_active_per_session" in message:
                active = await self.active_for_session(values["tenant_id"], values["session_id"])
                raise ActiveRunExists(active.id if active else None) from exc
            if "runs_idem_uq" in message:
                raise IdempotencyKeyTaken() from exc
            raise
        return RunRecord.from_row(row)

    async def get(self, tenant_id: str, run_id: str) -> RunRecord | None:
        async with self._db.tenant_session(tenant_id) as conn:
            row = (await conn.execute(select(t.runs).where(t.runs.c.id == run_id))).first()
        return RunRecord.from_row(row) if row else None

    async def get_by_idempotency(self, tenant_id: str, key: str) -> RunRecord | None:
        async with self._db.tenant_session(tenant_id) as conn:
            row = (
                await conn.execute(
                    select(t.runs).where(t.runs.c.tenant_id == tenant_id, t.runs.c.idempotency_key == key)
                )
            ).first()
        return RunRecord.from_row(row) if row else None

    async def active_for_session(self, tenant_id: str, session_id: str) -> RunRecord | None:
        async with self._db.tenant_session(tenant_id) as conn:
            row = (
                await conn.execute(
                    select(t.runs).where(
                        t.runs.c.session_id == session_id,
                        t.runs.c.status.in_(["queued", "running", "waiting_approval", "waiting_children"]),
                    )
                )
            ).first()
        return RunRecord.from_row(row) if row else None

    async def list(
        self,
        tenant_id: str,
        *,
        user_id: str | None = None,
        session_id: str | None = None,
        status: str | None = None,
        agent_id: str | None = None,
        mode: str | None = None,
        label: str | None = None,
        before_id: str | None = None,
        after_id: str | None = None,
        ascending: bool = False,
        limit: int = 50,
    ) -> list[RunRecord]:
        stmt = select(t.runs).where(t.runs.c.tenant_id == tenant_id)
        for column, value in (
            (t.runs.c.user_id, user_id),
            (t.runs.c.session_id, session_id),
            (t.runs.c.status, status),
            (t.runs.c.agent_id, agent_id),
            (t.runs.c.mode, mode),
        ):
            if value is not None:
                stmt = stmt.where(column == value)
        if label is not None:
            key, _, wanted = label.partition(":")
            if wanted:
                stmt = stmt.where(t.runs.c.labels.contains({key: wanted}))
            else:
                stmt = stmt.where(t.runs.c.labels.has_key(key))
        if before_id is not None:
            stmt = stmt.where(t.runs.c.id < before_id)
        if after_id is not None:
            stmt = stmt.where(t.runs.c.id > after_id)
        stmt = stmt.order_by(t.runs.c.id.asc() if ascending else t.runs.c.id.desc()).limit(limit)
        async with self._db.tenant_session(tenant_id) as conn:
            rows = (await conn.execute(stmt)).all()
        return [RunRecord.from_row(r) for r in rows]

    async def transition(
        self,
        tenant_id: str,
        run_id: str,
        *,
        to: str,
        allowed_from: Iterable[str],
        values: dict[str, Any],
        hook: Callable[[AsyncConnection, RunRecord], Awaitable[None]] | None = None,
    ) -> RunRecord | None:
        """Conditional update; ``None`` means another actor won the race (LLD 03 section 3.1).

        ``hook`` runs in the same transaction (webhook outbox, LLD 17 section 5.1).
        """
        stmt = (
            update(t.runs)
            .where(t.runs.c.id == run_id, t.runs.c.status.in_(list(allowed_from)))
            .values(status=to, **values)
            .returning(*t.runs.c)
        )
        async with self._db.tenant_session(tenant_id) as conn:
            row = (await conn.execute(stmt)).first()
            record = RunRecord.from_row(row) if row else None
            if record is not None and hook is not None:
                await hook(conn, record)
        return record

    async def claim(self, tenant_id: str, run_id: str, worker_id: str) -> RunRecord | None:
        """``queued -> running``; keeps the first ``started_at`` across attempts."""
        return await self.transition(
            tenant_id,
            run_id,
            to="running",
            allowed_from=["queued"],
            values={"worker_id": worker_id, "started_at": func.coalesce(t.runs.c.started_at, func.now())},
        )

    async def touch_enqueued(self, tenant_id: str, run_id: str) -> None:
        """Deferred runs are not orphans; keeps the stale-queued sweep from re-adding them."""
        async with self._db.tenant_session(tenant_id) as conn:
            await conn.execute(
                update(t.runs)
                .where(t.runs.c.id == run_id, t.runs.c.status == "queued")
                .values(enqueued_at=func.now())
            )

    async def update_fields(
        self, tenant_id: str, run_id: str, values: dict[str, Any], *, only_status: Sequence[str] | None = None
    ) -> RunRecord | None:
        stmt = update(t.runs).where(t.runs.c.id == run_id)
        if only_status is not None:
            stmt = stmt.where(t.runs.c.status.in_(list(only_status)))
        stmt = stmt.values(**values).returning(*t.runs.c)
        async with self._db.tenant_session(tenant_id) as conn:
            row = (await conn.execute(stmt)).first()
        return RunRecord.from_row(row) if row else None

    async def allowance(self, tenant_id: str, run_id: str) -> tuple[int, float]:
        run = await self.get(tenant_id, run_id)
        if run is None:
            raise NotFound("run", run_id)
        async with self._db.tenant_session(tenant_id) as conn:
            allocated = (
                await conn.execute(
                    select(
                        func.coalesce(func.sum(t.runs.c.budget_tokens), 0),
                        func.coalesce(func.sum(t.runs.c.budget_cost_usd), 0),
                    ).where(t.runs.c.parent_run_id == run_id)
                )
            ).one()
        used = run.usage or {}
        return (
            run.budget_tokens
            - int(allocated[0])
            - int(used.get("input_tokens", 0))
            - int(used.get("output_tokens", 0)),
            float(run.budget_cost_usd) - float(allocated[1]) - float(used.get("cost_usd", 0)),
        )

    async def add_usage(self, tenant_id: str, run_id: str, usage: dict[str, Any]) -> RunRecord | None:
        async with self._db.tenant_session(tenant_id) as conn:
            row = (
                await conn.execute(
                    text("""UPDATE hub.runs SET usage=jsonb_build_object(
                'input_tokens',coalesce((usage->>'input_tokens')::bigint,0)+:input_tokens,
                'output_tokens',coalesce((usage->>'output_tokens')::bigint,0)+:output_tokens,
                'llm_calls',coalesce((usage->>'llm_calls')::bigint,0)+:llm_calls,
                'cost_usd',coalesce((usage->>'cost_usd')::numeric,0)+:cost_usd)
                WHERE id=:id RETURNING *"""),
                    dict(
                        id=run_id,
                        input_tokens=int(usage.get("input_tokens", 0)),
                        output_tokens=int(usage.get("output_tokens", 0)),
                        llm_calls=int(usage.get("llm_calls", 0)),
                        cost_usd=float(usage.get("cost_usd", 0)),
                    ),
                )
            ).first()
        return RunRecord.from_row(row) if row else None

    async def bump_event_seq(self, tenant_id: str, run_id: str, seq: int) -> None:
        async with self._db.tenant_session(tenant_id) as conn:
            await conn.execute(
                update(t.runs)
                .where(t.runs.c.id == run_id)
                .values(last_event_seq=func.greatest(t.runs.c.last_event_seq, seq))
            )

    async def find_stale_queued(self, older_than_s: int, max_rows: int = 500) -> builtins.list[StaleRun]:
        """Cross-tenant read through the SECURITY DEFINER function (LLD 90 section 6)."""
        async with self._db.app_session() as conn:
            rows = (
                await conn.execute(
                    text(
                        "SELECT tenant_id, run_id, attempt FROM hub.hub_find_stale_queued_runs("
                        "make_interval(secs => :secs), :max_rows)"
                    ),
                    {"secs": older_than_s, "max_rows": max_rows},
                )
            ).all()
        return [StaleRun(r.tenant_id, r.run_id, int(r.attempt)) for r in rows]

    async def ensure_partitions(self, months_ahead: int = 3) -> None:
        async with self._db.app_session() as conn:
            await conn.execute(text("SELECT hub.hub_ensure_partitions(:m)"), {"m": months_ahead})


class EventStore:
    def __init__(self, db: Database) -> None:
        self._db = db

    async def insert_many(self, events: Sequence[EventRecord]) -> None:
        by_tenant: dict[str, list[EventRecord]] = defaultdict(list)
        for event in events:
            by_tenant[event.tenant_id].append(event)
        for tenant_id, batch in by_tenant.items():
            stmt = (
                pg_insert(t.run_events)
                .values(
                    [
                        {
                            "tenant_id": e.tenant_id,
                            "run_id": e.run_id,
                            "seq": e.seq,
                            "type": e.type,
                            "ts": e.ts,
                            "payload": e.payload,
                        }
                        for e in batch
                    ]
                )
                .on_conflict_do_nothing()
            )
            async with self._db.tenant_session(tenant_id) as conn:
                await conn.execute(stmt)

    async def list_after(self, tenant_id: str, run_id: str, after_seq: int, limit: int) -> list[EventRecord]:
        stmt = (
            select(t.run_events)
            .where(t.run_events.c.run_id == run_id, t.run_events.c.seq > after_seq)
            .order_by(t.run_events.c.seq)
            .limit(limit)
        )
        async with self._db.tenant_session(tenant_id) as conn:
            rows = (await conn.execute(stmt)).all()
        return [EventRecord.from_row(r) for r in rows]
