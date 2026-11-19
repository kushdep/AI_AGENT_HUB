"""Repositories for tenants, settings, agents, keys, sessions, runs and run events."""

from __future__ import annotations

import builtins
from collections import defaultdict
from collections.abc import Awaitable, Callable, Iterable, Sequence
from dataclasses import dataclass
from datetime import timedelta
from typing import Any

from pymongo.errors import BulkWriteError, DuplicateKeyError

from agent_hub.common.errors import NotFound
from agent_hub.common.ids import new_id
from agent_hub.common.time import utcnow
from agent_hub.store.db import MongoDatabase, MongoTx, clean, row, rows
from agent_hub.store.records import (
    AgentRecord,
    EnabledAgent,
    EventRecord,
    LlmKeyRecord,
    RunRecord,
    SessionRecord,
    TenantRecord,
)
from agent_hub.store.schema import ACTIVE_SESSION_STATUSES

DUPLICATE_KEY = 11000


class ActiveRunExists(Exception):
    def __init__(self, active_run_id: str | None) -> None:
        super().__init__("an active run already exists in this session")
        self.active_run_id = active_run_id


class IdempotencyKeyTaken(Exception):
    pass


@dataclass(frozen=True)
class StaleRun:
    tenant_id: str
    run_id: str
    attempt: int


def literal(values: dict[str, Any]) -> dict[str, Any]:
    """Pipeline-update values: wrap every literal so strings starting with ``$`` are not field paths."""
    return {k: {"$literal": clean(v)} for k, v in values.items()}


def active_session_expr(status: str) -> Any:
    """``runs_one_active_per_session`` helper field for a run moving to ``status``."""
    if status in ACTIVE_SESSION_STATUSES:
        return {"$cond": [{"$eq": [{"$type": "$session_id"}, "string"]}, "$session_id", "$$REMOVE"]}
    return "$$REMOVE"


def duplicate_index(exc: DuplicateKeyError | BulkWriteError) -> str:
    details = exc.details or {}
    if isinstance(exc, BulkWriteError):
        errors = details.get("writeErrors") or [{}]
        details = errors[0]
    message = str(details.get("errmsg", "")) + str(exc)
    return message


class TenantStore:
    def __init__(self, db: MongoDatabase) -> None:
        self._db = db

    async def get_by_external_ref(self, external_ref: str) -> TenantRecord | None:
        doc = await self._db.system().coll("tenants").find_one({"external_ref": external_ref})
        return TenantRecord.from_row(row(doc)) if doc else None

    async def get(self, tenant_id: str) -> TenantRecord | None:
        doc = await self._db.system().coll("tenants").find_one({"id": tenant_id})
        return TenantRecord.from_row(row(doc)) if doc else None

    async def create(self, external_ref: str, name: str) -> tuple[TenantRecord, bool]:
        tenants = self._db.platform().coll("tenants")
        try:
            doc = await tenants.insert_one(
                {"id": new_id("ten"), "external_ref": external_ref, "name": name, "status": "provisioning"}
            )
            return TenantRecord.from_row(row(doc)), True
        except DuplicateKeyError:
            existing = await tenants.find_one({"external_ref": external_ref})
            assert existing is not None
            return TenantRecord.from_row(row(existing)), False

    async def update(self, tenant_id: str, **values: Any) -> TenantRecord | None:
        clean_values = {k: v for k, v in values.items() if v is not None}
        if not clean_values:
            return await self.get(tenant_id)
        doc = (
            await self._db.platform()
            .coll("tenants")
            .find_one_and_update({"id": tenant_id}, {"$set": clean_values})
        )
        return TenantRecord.from_row(row(doc)) if doc else None


class SettingsStore:
    def __init__(self, db: MongoDatabase) -> None:
        self._db = db

    async def get(self, tenant_id: str) -> tuple[dict[str, Any], int] | None:
        doc = await self._db.tenant(tenant_id).coll("tenant_settings").find_one({"tenant_id": tenant_id})
        return (dict(doc["settings"]), int(doc["version"])) if doc else None

    async def put(self, tenant_id: str, settings: dict[str, Any], actor: str) -> int:
        doc = (
            await self._db.platform()
            .coll("tenant_settings")
            .find_one_and_update(
                {"_id": tenant_id},
                {
                    "$set": {"settings": settings, "updated_by": actor},
                    "$inc": {"version": 1},
                    "$setOnInsert": {"tenant_id": tenant_id},
                },
                upsert=True,
            )
        )
        assert doc is not None
        return int(doc["version"])


class AgentStore:
    def __init__(self, db: MongoDatabase) -> None:
        self._db = db

    async def _enabled(self, tx: MongoTx, agent_filter: dict[str, Any] | None = None) -> list[EnabledAgent]:
        links = {
            d["agent_id"]: d
            for d in await tx.coll("tenant_agents").find({"tenant_id": tx.tenant_id, "enabled": True})
        }
        if not links:
            return []
        query: dict[str, Any] = {"id": {"$in": list(links)}, "status": "active"}
        if agent_filter:
            query.update(agent_filter)
        agents = await tx.coll("agents").find(query, sort=[("name", 1)])
        result: list[EnabledAgent] = []
        for agent in agents:
            link = links[agent["id"]]
            version = link.get("pinned_version") or agent.get("current_version")
            if version is None:
                continue
            ver = await tx.coll("agent_versions").find_one({"agent_id": agent["id"], "version": int(version)})
            if ver is None:
                continue
            result.append(
                EnabledAgent(
                    agent=AgentRecord.from_row(row(agent)), version=int(version), spec=dict(ver["spec"])
                )
            )
        return result

    async def get_enabled(self, tenant_id: str, agent_id: str) -> EnabledAgent | None:
        if agent_id.startswith("platform:"):
            agent_filter: dict[str, Any] = {"name": agent_id.removeprefix("platform:"), "tenant_id": None}
        else:
            agent_filter = {"id": agent_id}
        found = await self._enabled(self._db.tenant(tenant_id), agent_filter)
        return found[0] if found else None

    async def list_enabled(self, tenant_id: str) -> list[EnabledAgent]:
        return await self._enabled(self._db.tenant(tenant_id))

    async def get_version_spec(self, tenant_id: str, agent_id: str, version: int) -> dict[str, Any] | None:
        doc = (
            await self._db.tenant(tenant_id)
            .coll("agent_versions")
            .find_one({"agent_id": agent_id, "version": version})
        )
        return dict(doc["spec"]) if doc else None

    async def get_resolved_tools(self, tenant_id: str, agent_id: str, version: int) -> list[dict[str, Any]]:
        doc = (
            await self._db.tenant(tenant_id)
            .coll("agent_versions")
            .find_one({"agent_id": agent_id, "version": version})
        )
        return [dict(x) for x in ((doc or {}).get("resolved_tools") or [])]

    async def get_visible(self, tenant_id: str, agent_id: str) -> AgentRecord | None:
        doc = await self._db.tenant(tenant_id).coll("agents").find_one({"id": agent_id})
        return AgentRecord.from_row(row(doc)) if doc else None

    async def set_enabled(self, tenant_id: str, agent_id: str, *, enabled: bool, actor: str) -> None:
        await (
            self._db.platform()
            .coll("tenant_agents")
            .upsert({"tenant_id": tenant_id, "agent_id": agent_id}, {"enabled": enabled, "enabled_by": actor})
        )


async def sync_platform_agent(
    conn: MongoTx,
    spec: dict[str, Any],
    spec_hash: str,
    created_by: str,
    resolved_tools: list[dict[str, Any]] | None = None,
) -> tuple[str, int, bool]:
    """Create or version a platform agent (``tenant_id`` null). Returns ``(id, version, changed)``."""
    meta = spec["metadata"]
    agents = conn.coll("agents")
    versions = conn.coll("agent_versions")
    existing = await agents.find_one({"tenant_id": None, "name": meta["name"]})
    if existing is None:
        agent_id = new_id("agt")
        await agents.insert_one(
            {
                "id": agent_id,
                "tenant_id": None,
                "name": meta["name"],
                "title": meta["title"],
                "description": meta.get("description", ""),
                "status": "active",
                "current_version": None,
            }
        )
        current = 0
    else:
        agent_id, current = existing["id"], int(existing.get("current_version") or 0)
        latest = await versions.find_one({"agent_id": agent_id, "version": current})
        if (
            latest is not None
            and latest["spec_hash"] == spec_hash
            and (resolved_tools is None or latest.get("resolved_tools") == resolved_tools)
        ):
            return agent_id, current, False
    version = current + 1
    capabilities = spec["spec"].get("capabilities") or []
    await versions.insert_one(
        {
            "agent_id": agent_id,
            "version": version,
            "tenant_id": None,
            "spec": spec,
            "spec_hash": spec_hash,
            "resolved_tools": resolved_tools or [],
            "capabilities": capabilities,
            "created_by": created_by,
        }
    )
    await agents.update_one(
        {"id": agent_id},
        {
            "$set": {
                "current_version": version,
                "title": meta["title"],
                "description": meta.get("description", ""),
                "capabilities": capabilities,
            }
        },
    )
    return agent_id, version, True


class LlmKeyStore:
    def __init__(self, db: MongoDatabase) -> None:
        self._db = db

    async def get(self, tenant_id: str, agent_id: str) -> LlmKeyRecord | None:
        doc = await self._db.tenant(tenant_id).coll("llm_keys").find_one({"agent_id": agent_id})
        return LlmKeyRecord.from_row(row(doc)) if doc else None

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
        values: dict[str, Any] = {
            "litellm_team_id": litellm_team_id,
            "key_alias": key_alias,
            "key_ciphertext": key_ciphertext,
            "kek_id": kek_id,
            "status": "active",
        }
        if rotated:
            values["rotated_at"] = utcnow()
        keys = self._db.platform().coll("llm_keys")
        doc = await keys.find_one_and_update({"tenant_id": tenant_id, "agent_id": agent_id}, {"$set": values})
        if doc is None:
            try:
                doc = await keys.insert_one(
                    {"id": new_id("key"), "tenant_id": tenant_id, "agent_id": agent_id, **values}
                )
            except DuplicateKeyError:
                doc = await keys.find_one_and_update(
                    {"tenant_id": tenant_id, "agent_id": agent_id}, {"$set": values}
                )
        assert doc is not None
        return LlmKeyRecord.from_row(row(doc))

    async def set_status(self, tenant_id: str, agent_id: str, status: str) -> None:
        await (
            self._db.platform()
            .coll("llm_keys")
            .update_one({"tenant_id": tenant_id, "agent_id": agent_id}, {"$set": {"status": status}})
        )


class SessionStore:
    def __init__(self, db: MongoDatabase) -> None:
        self._db = db

    async def create(
        self, *, tenant_id: str, agent_id: str, user_id: str, title: str | None, metadata: dict[str, str]
    ) -> SessionRecord:
        doc = (
            await self._db.tenant(tenant_id)
            .coll("sessions")
            .insert_one(
                {
                    "id": new_id("ses"),
                    "tenant_id": tenant_id,
                    "agent_id": agent_id,
                    "user_id": user_id,
                    "title": title,
                    "status": "active",
                    "metadata": metadata,
                }
            )
        )
        return SessionRecord.from_row(row(doc))

    async def get(self, tenant_id: str, session_id: str) -> SessionRecord | None:
        doc = await self._db.tenant(tenant_id).coll("sessions").find_one({"id": session_id})
        return SessionRecord.from_row(row(doc)) if doc else None

    async def list(
        self, tenant_id: str, *, user_id: str | None, before_id: str | None, limit: int
    ) -> list[SessionRecord]:
        query: dict[str, Any] = {}
        if user_id is not None:
            query["user_id"] = user_id
        if before_id is not None:
            query["id"] = {"$lt": before_id}
        docs = await self._db.tenant(tenant_id).coll("sessions").find(query, sort=[("id", -1)], limit=limit)
        return [SessionRecord.from_row(r) for r in rows(docs)]

    async def archive(self, tenant_id: str, session_id: str) -> SessionRecord | None:
        doc = (
            await self._db.tenant(tenant_id)
            .coll("sessions")
            .find_one_and_update({"id": session_id}, {"$set": {"status": "archived"}})
        )
        return SessionRecord.from_row(row(doc)) if doc else None

    async def touch(self, tenant_id: str, session_id: str) -> None:
        await (
            self._db.tenant(tenant_id)
            .coll("sessions")
            .update_one({"id": session_id}, {"$set": {"last_run_at": utcnow()}})
        )


RUN_HOOK = Callable[[MongoTx, RunRecord], Awaitable[None]]


class RunStore:
    def __init__(self, db: MongoDatabase) -> None:
        self._db = db

    @staticmethod
    def _status_update(
        to: str, values: dict[str, Any], extra: dict[str, Any] | None = None
    ) -> list[dict[str, Any]]:
        stage: dict[str, Any] = {"status": {"$literal": to}, **literal(values), **(extra or {})}
        stage["active_session"] = active_session_expr(to)
        return [{"$set": stage}]

    async def insert(self, values: dict[str, Any]) -> RunRecord:
        values = dict(values)
        status = values.get("status", "queued")
        if values.get("session_id") and status in ACTIVE_SESSION_STATUSES:
            values["active_session"] = values["session_id"]
        try:
            doc = await self._db.tenant(values["tenant_id"]).coll("runs").insert_one(values)
        except DuplicateKeyError as exc:
            message = duplicate_index(exc)
            if "runs_one_active_per_session" in message:
                active = await self.active_for_session(values["tenant_id"], values["session_id"])
                raise ActiveRunExists(active.id if active else None) from exc
            if "runs_idem_uq" in message:
                raise IdempotencyKeyTaken() from exc
            raise
        return RunRecord.from_row(row(doc))

    async def get(self, tenant_id: str, run_id: str) -> RunRecord | None:
        doc = await self._db.tenant(tenant_id).coll("runs").find_one({"id": run_id})
        return RunRecord.from_row(row(doc)) if doc else None

    async def get_by_idempotency(self, tenant_id: str, key: str) -> RunRecord | None:
        doc = await self._db.tenant(tenant_id).coll("runs").find_one({"idempotency_key": key})
        return RunRecord.from_row(row(doc)) if doc else None

    async def active_for_session(self, tenant_id: str, session_id: str) -> RunRecord | None:
        doc = (
            await self._db.tenant(tenant_id)
            .coll("runs")
            .find_one({"session_id": session_id, "status": {"$in": list(ACTIVE_SESSION_STATUSES)}})
        )
        return RunRecord.from_row(row(doc)) if doc else None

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
        query: dict[str, Any] = {
            k: v
            for k, v in (
                ("user_id", user_id),
                ("session_id", session_id),
                ("status", status),
                ("agent_id", agent_id),
                ("mode", mode),
            )
            if v is not None
        }
        if label is not None:
            key, _, wanted = label.partition(":")
            query[f"labels.{key}"] = wanted if wanted else {"$exists": True}
        bounds: dict[str, Any] = {}
        if before_id is not None:
            bounds["$lt"] = before_id
        if after_id is not None:
            bounds["$gt"] = after_id
        if bounds:
            query["id"] = bounds
        docs = (
            await self._db.tenant(tenant_id)
            .coll("runs")
            .find(query, sort=[("id", 1 if ascending else -1)], limit=limit)
        )
        return [RunRecord.from_row(r) for r in rows(docs)]

    async def transition(
        self,
        tenant_id: str,
        run_id: str,
        *,
        to: str,
        allowed_from: Iterable[str],
        values: dict[str, Any],
        hook: RUN_HOOK | None = None,
        _extra: dict[str, Any] | None = None,
    ) -> RunRecord | None:
        """Conditional update; ``None`` means another actor won the race. ``hook`` joins the transaction."""
        update = self._status_update(to, values, _extra)
        query = {"id": run_id, "status": {"$in": list(allowed_from)}}
        if hook is None:
            doc = await self._db.tenant(tenant_id).coll("runs").find_one_and_update(query, update)
            return RunRecord.from_row(row(doc)) if doc else None

        async def work(tx: MongoTx) -> RunRecord | None:
            doc = await tx.coll("runs").find_one_and_update(query, update)
            if doc is None:
                return None
            record = RunRecord.from_row(row(doc))
            await hook(tx, record)
            return record

        return await self._db.run_tx(tenant_id, work)

    async def claim(self, tenant_id: str, run_id: str, worker_id: str) -> RunRecord | None:
        """``queued -> running``; keeps the first ``started_at`` across attempts."""
        return await self.transition(
            tenant_id,
            run_id,
            to="running",
            allowed_from=["queued"],
            values={"worker_id": worker_id},
            _extra={"started_at": {"$ifNull": ["$started_at", "$$NOW"]}},
        )

    async def touch_enqueued(self, tenant_id: str, run_id: str) -> None:
        await (
            self._db.tenant(tenant_id)
            .coll("runs")
            .update_one({"id": run_id, "status": "queued"}, {"$set": {"enqueued_at": utcnow()}})
        )

    async def update_fields(
        self, tenant_id: str, run_id: str, values: dict[str, Any], *, only_status: Sequence[str] | None = None
    ) -> RunRecord | None:
        query: dict[str, Any] = {"id": run_id}
        if only_status is not None:
            query["status"] = {"$in": list(only_status)}
        values = dict(values)
        if "status" in values:
            update: Any = self._status_update(values.pop("status"), values)
        else:
            update = {"$set": values}
        doc = await self._db.tenant(tenant_id).coll("runs").find_one_and_update(query, update)
        return RunRecord.from_row(row(doc)) if doc else None

    async def allowance(self, tenant_id: str, run_id: str) -> tuple[int, float]:
        run = await self.get(tenant_id, run_id)
        if run is None:
            raise NotFound("run", run_id)
        tokens, cost = await children_allocation(self._db.tenant(tenant_id), run_id)
        used = run.usage or {}
        return (
            run.budget_tokens - tokens - int(used.get("input_tokens", 0)) - int(used.get("output_tokens", 0)),
            float(run.budget_cost_usd) - cost - float(used.get("cost_usd", 0)),
        )

    async def add_usage(self, tenant_id: str, run_id: str, usage: dict[str, Any]) -> RunRecord | None:
        def plus(field: str, amount: Any) -> dict[str, Any]:
            return {"$add": [{"$ifNull": [f"$usage.{field}", 0]}, {"$literal": amount}]}

        update = [
            {
                "$set": {
                    "usage": {
                        "input_tokens": plus("input_tokens", int(usage.get("input_tokens", 0))),
                        "output_tokens": plus("output_tokens", int(usage.get("output_tokens", 0))),
                        "llm_calls": plus("llm_calls", int(usage.get("llm_calls", 0))),
                        "cost_usd": plus("cost_usd", float(usage.get("cost_usd", 0))),
                    }
                }
            }
        ]
        doc = await self._db.tenant(tenant_id).coll("runs").find_one_and_update({"id": run_id}, update)
        return RunRecord.from_row(row(doc)) if doc else None

    async def bump_event_seq(self, tenant_id: str, run_id: str, seq: int) -> None:
        await (
            self._db.tenant(tenant_id)
            .coll("runs")
            .update_one({"id": run_id}, {"$max": {"last_event_seq": seq}})
        )

    async def find_stale_queued(self, older_than_s: int, max_rows: int = 500) -> builtins.list[StaleRun]:
        now = utcnow()
        docs = (
            await self._db.system()
            .coll("runs")
            .find(
                {
                    "status": "queued",
                    "enqueued_at": {"$lt": now - timedelta(seconds=older_than_s)},
                    "available_at": {"$lte": now},
                },
                sort=[("enqueued_at", 1)],
                limit=max_rows,
                projection={"tenant_id": 1, "id": 1, "attempt": 1},
            )
        )
        return [StaleRun(d["tenant_id"], d["id"], int(d["attempt"])) for d in docs]

    async def ensure_partitions(self, months_ahead: int = 3) -> None:
        """Kept for the maintenance loop; MongoDB collections need no partitions."""

    @staticmethod
    async def mark_resumable(conn: MongoTx, tenant_id: str, run_id: str) -> bool:
        """``waiting_approval -> queued`` inside the approval transaction (ApprovalRunResumer)."""
        now = utcnow()
        doc = await conn.coll("runs").find_one_and_update(
            {"tenant_id": tenant_id, "id": run_id, "status": "waiting_approval"},
            RunStore._status_update("queued", {"available_at": now, "enqueued_at": now}),
        )
        return doc is not None


async def children_allocation(tx: MongoTx, parent_id: str) -> tuple[int, float]:
    result = await tx.coll("runs").aggregate(
        [
            {"$match": {"parent_run_id": parent_id}},
            {
                "$group": {
                    "_id": None,
                    "tokens": {"$sum": "$budget_tokens"},
                    "cost": {"$sum": "$budget_cost_usd"},
                }
            },
        ]
    )
    if not result:
        return 0, 0.0
    return int(result[0]["tokens"]), float(result[0]["cost"])


class EventStore:
    def __init__(self, db: MongoDatabase) -> None:
        self._db = db

    async def insert_many(self, events: Sequence[EventRecord]) -> None:
        by_tenant: dict[str, list[EventRecord]] = defaultdict(list)
        for event in events:
            by_tenant[event.tenant_id].append(event)
        for tenant_id, batch in by_tenant.items():
            docs = [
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
            try:
                await self._db.tenant(tenant_id).coll("run_events").insert_many(docs, ordered=False)
            except BulkWriteError as exc:  # ON CONFLICT DO NOTHING
                if any(err.get("code") != DUPLICATE_KEY for err in exc.details.get("writeErrors", [])):
                    raise

    async def list_after(self, tenant_id: str, run_id: str, after_seq: int, limit: int) -> list[EventRecord]:
        docs = (
            await self._db.tenant(tenant_id)
            .coll("run_events")
            .find({"run_id": run_id, "seq": {"$gt": after_seq}}, sort=[("seq", 1)], limit=limit)
        )
        return [EventRecord.from_row(r) for r in rows(docs)]
