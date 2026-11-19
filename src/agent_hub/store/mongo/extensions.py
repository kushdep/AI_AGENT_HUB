"""MongoDB version of ``agent_hub.store.extensions`` (R3/R4 tenant catalogs)."""

from __future__ import annotations

import builtins
from typing import Any

from pymongo.errors import DuplicateKeyError

from agent_hub.common.errors import Conflict, NotFound
from agent_hub.common.time import utcnow
from agent_hub.store.extensions import COLUMNS, columns
from agent_hub.store.mongo.db import MongoDatabase, MongoTx, row

HELPER_FIELDS = ("decide_lock",)
# FOREIGN KEY(tenant_id, field) REFERENCES target(tenant_id, id) in the R3 DDL
REFERENCES: dict[str, dict[str, str]] = {
    "partners": {"principal_id": "service_principals"},
    "triggers": {"principal_id": "service_principals"},
    "schedules": {"principal_id": "service_principals"},
    "trigger_receipts": {"principal_id": "service_principals"},
    "a2a_tasks": {"run_id": "runs"},
}


async def check_references(tx: MongoTx, table: str, values: dict[str, Any]) -> None:
    for field_name, target in REFERENCES.get(table, {}).items():
        value = values.get(field_name)
        if value is not None and not await tx.coll(target).count({"id": value}):
            raise Conflict("Catalog record conflicts with an existing record or reference.")


def _public(doc: dict[str, Any] | None) -> dict[str, Any] | None:
    result = row(doc)
    if result is None:
        return None
    for name in HELPER_FIELDS:
        result.pop(name, None)
    return result


def _order(table: str) -> list[tuple[str, int]]:
    if table == "skills":
        return [("version", -1)]
    if "created_at" in COLUMNS[table]:
        return [("created_at", -1)]
    if table == "prompt_versions":
        return [("agent_version", -1)]
    return [("id", 1)]


class ExtensionStore:
    def __init__(self, db: MongoDatabase) -> None:
        self.db = db

    async def insert(
        self, table: str, tenant: str, values: dict[str, Any], *, dedupe: bool = False
    ) -> dict[str, Any] | None:
        columns(table, values)

        async def work(tx: MongoTx) -> dict[str, Any]:
            await check_references(tx, table, values)
            return await tx.coll(table).insert_one({"tenant_id": tenant, **values})

        try:
            doc = await self.db.run_tx(tenant, work)
        except DuplicateKeyError as exc:
            if dedupe:
                return None
            raise Conflict("Catalog record conflicts with an existing record or reference.") from exc
        return _public(doc)

    async def get(self, table: str, tenant: str, id_: str) -> dict[str, Any]:
        found = await self.list(table, tenant, {"id": id_}, limit=1)
        if not found:
            raise NotFound(table, id_)
        return found[0]

    async def list(
        self, table: str, tenant: str, filters: dict[str, Any] | None = None, *, limit: int = 100
    ) -> list[dict[str, Any]]:
        filters = filters or {}
        columns(table, filters)
        docs = (
            await self.db.tenant(tenant)
            .coll(table)
            .find(dict(filters), sort=_order(table), limit=min(max(limit, 1), 500))
        )
        return [r for r in (_public(d) for d in docs) if r is not None]

    async def update(
        self,
        table: str,
        tenant: str,
        id_: str,
        values: dict[str, Any],
        *,
        expected: dict[str, Any] | None = None,
    ) -> dict[str, Any]:
        columns(table, values)
        columns(table, expected or {})
        if not values or "id" in values:
            raise ValueError("Invalid update")

        async def work(tx: MongoTx) -> dict[str, Any] | None:
            await check_references(tx, table, values)
            return await tx.coll(table).find_one_and_update({"id": id_, **(expected or {})}, {"$set": values})

        doc = await self.db.run_tx(tenant, work)
        if doc is None:
            await self.get(table, tenant, id_)
            raise Conflict("Resource changed concurrently.")
        result = _public(doc)
        assert result is not None
        return result

    async def delete(
        self, table: str, tenant: str, id_: str, *, filters: dict[str, Any] | None = None
    ) -> bool:
        columns(table, filters or {})
        return bool(await self.db.tenant(tenant).coll(table).delete_one({"id": id_, **(filters or {})}))

    async def pending(self, kind: str) -> builtins.list[tuple[str, str]]:
        """Cross-tenant work lists (``hub_r3_pending``)."""
        if kind not in {"receipts", "schedules", "expired_memory"}:
            raise ValueError("Unknown pending kind")
        system = self.db.system()
        if kind == "receipts":
            docs = await system.coll("trigger_receipts").find(
                {"run_id": None}, projection={"tenant_id": 1, "id": 1}
            )
        elif kind == "schedules":
            docs = await system.coll("schedules").find(
                {"enabled": True}, projection={"tenant_id": 1, "id": 1}
            )
        else:
            docs = await system.coll("memory_records").find(
                {"expires_at": {"$lte": utcnow()}}, projection={"tenant_id": 1, "id": 1}
            )
        return [(d["tenant_id"], d["id"]) for d in docs]

    async def partner_identity(self, id_: str) -> dict[str, Any]:
        doc = await self.db.system().coll("partners").find_one({"id": id_, "enabled": True})
        if doc is None:
            raise NotFound("partner")
        result = _public(doc)
        assert result is not None
        return result
