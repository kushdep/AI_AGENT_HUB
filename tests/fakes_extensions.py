from __future__ import annotations

import copy
from typing import Any

from agent_hub.common.errors import Conflict, NotFound
from agent_hub.common.time import utcnow


class FakeExtensions:
    def __init__(self) -> None:
        self.rows: dict[tuple[str, str, str, int], dict[str, Any]] = {}

    async def insert(self, table: str, tenant: str, values: dict[str, Any], *, dedupe: bool = False) -> Any:
        record = {"created_at": utcnow(), **copy.deepcopy(values), "tenant_id": tenant}
        existing = await self.list(table, tenant, limit=500)
        key = (
            table,
            tenant,
            record.get("id", record.get("agent_id", "")),
            record.get("version", record.get("revision", 0)),
        )
        duplicate = key in self.rows
        if table == "memory_records":
            duplicate |= any(
                all(r[k] == record[k] for k in ("kind", "scope", "scope_id", "fingerprint")) for r in existing
            )
        if table == "trigger_receipts":
            duplicate |= any(
                all(r[k] == record[k] for k in ("source_kind", "source_id", "event_id")) for r in existing
            )
        if duplicate:
            if dedupe:
                return None
            raise Conflict("Duplicate record")
        self.rows[key] = record
        return copy.deepcopy(record)

    async def list(
        self, table: str, tenant: str, filters: dict | None = None, *, limit: int = 100
    ) -> list[dict]:
        rows = [
            copy.deepcopy(r)
            for (kind, t, _, _), r in self.rows.items()
            if kind == table and t == tenant and all(r.get(k) == v for k, v in (filters or {}).items())
        ]
        rows.sort(key=lambda r: (r.get("version", r.get("revision", 0)), r["created_at"]), reverse=True)
        return rows[:limit]

    async def get(self, table: str, tenant: str, id_: str) -> dict:
        rows = await self.list(table, tenant, {"id": id_})
        if not rows:
            raise NotFound(table, id_)
        return rows[0]

    async def update(
        self, table: str, tenant: str, id_: str, values: dict, *, expected: dict | None = None
    ) -> dict:
        for (kind, t, id__, _), row in self.rows.items():
            if (kind, t, id__) == (table, tenant, id_):
                if not all(row.get(k) == v for k, v in (expected or {}).items()):
                    raise Conflict("Concurrent update")
                row.update(copy.deepcopy(values))
                return copy.deepcopy(row)
        raise NotFound(table, id_)

    async def delete(self, table: str, tenant: str, id_: str, *, filters: dict | None = None) -> bool:
        for key, row in list(self.rows.items()):
            if key[:3] == (table, tenant, id_) and all(row.get(k) == v for k, v in (filters or {}).items()):
                del self.rows[key]
                return True
        return False

    async def pending(self, kind: str) -> list[tuple[str, str]]:
        return [
            (tenant, id_)
            for (table, tenant, id_, _), row in self.rows.items()
            if (kind == "receipts" and table == "trigger_receipts" and not row.get("run_id"))
            or (kind == "schedules" and table == "schedules" and row.get("enabled"))
            or (kind == "expired_memory" and table == "memory_records" and row["expires_at"] <= utcnow())
        ]

    async def partner_identity(self, id_: str) -> dict:
        for (table, _, id__, _), row in self.rows.items():
            if table == "partners" and id__ == id_:
                return copy.deepcopy(row)
        raise NotFound("partner")
