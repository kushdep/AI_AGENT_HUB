"""R3 tenant catalogs. SQL identifiers come only from this server-owned schema map."""

from __future__ import annotations

import builtins
from typing import Any

from sqlalchemy import Column, MetaData, Table, Text, delete, select, text, update
from sqlalchemy.dialects.postgresql import JSONB
from sqlalchemy.dialects.postgresql import insert as pg_insert
from sqlalchemy.exc import IntegrityError
from sqlalchemy.types import NullType

from agent_hub.common.errors import Conflict, NotFound
from agent_hub.store.db import Database

COLUMNS = {
    "skills": {"id", "name", "version", "description", "content"},
    "sql_sources": {"id", "name", "credential_ref", "tables", "row_limit", "timeout_ms"},
    "memory_records": {
        "id",
        "kind",
        "scope",
        "scope_id",
        "agent_id",
        "content",
        "fingerprint",
        "embedding",
        "expires_at",
        "created_at",
    },
    "prompt_proposals": {
        "id",
        "agent_id",
        "base_version",
        "spec",
        "resolved_tools",
        "reason",
        "requested_by",
        "status",
        "decided_by",
        "decision_note",
        "published_version",
        "created_at",
        "expires_at",
    },
    "prompt_versions": {"agent_id", "agent_version", "system", "proposal_id", "created_by", "created_at"},
    "service_principals": {"id", "name", "roles", "scopes", "enabled", "created_by", "created_at"},
    "partners": {
        "id",
        "principal_id",
        "name",
        "token_hash",
        "webhook_secret",
        "kek_id",
        "rpm",
        "enabled",
        "created_at",
    },
    "triggers": {
        "id",
        "name",
        "event_type",
        "agent_id",
        "principal_id",
        "conditions",
        "input_mapping",
        "enabled",
        "created_at",
    },
    "schedules": {
        "id",
        "name",
        "cron",
        "timezone",
        "agent_id",
        "principal_id",
        "input",
        "misfire",
        "last_tick",
        "enabled",
        "created_at",
    },
    "trigger_receipts": {
        "id",
        "source_kind",
        "source_id",
        "event_id",
        "principal_id",
        "agent_id",
        "input",
        "run_id",
        "created_at",
    },
    "a2a_tasks": {"id", "partner_id", "run_id", "request_hash", "created_at"},
}
COLUMNS["sandbox_servers"] = {"id", "name", "command"}
COLUMNS.update(
    {
        "eval_datasets": {"id", "name", "revision", "cases", "created_by", "created_at"},
        "eval_reports": {
            "id",
            "agent_id",
            "spec_hash",
            "tools_hash",
            "dataset_id",
            "dataset_revision",
            "score",
            "cases",
            "recording_hash",
            "created_at",
        },
        "eval_baselines": {
            "id",
            "agent_id",
            "dataset_id",
            "dataset_revision",
            "min_score",
            "max_drop",
            "report_id",
            "created_at",
        },
    }
)
JSON_COLUMNS = {
    "command",
    "cases",
    "tables",
    "spec",
    "resolved_tools",
    "roles",
    "scopes",
    "conditions",
    "input_mapping",
    "input",
}
METADATA = MetaData(schema="hub")
TABLES = {
    name: Table(
        name,
        METADATA,
        Column("tenant_id", Text),
        *(Column(column, JSONB if column in JSON_COLUMNS else NullType) for column in sorted(names)),
    )
    for name, names in COLUMNS.items()
}


def columns(table: str, values: dict[str, Any]) -> None:
    if table not in COLUMNS or set(values) - COLUMNS[table]:
        raise ValueError("Unknown repository table or column")


class ExtensionStore:
    def __init__(self, db: Database) -> None:
        self.db = db

    async def insert(
        self, table: str, tenant: str, values: dict[str, Any], *, dedupe: bool = False
    ) -> dict[str, Any] | None:
        columns(table, values)
        target = TABLES[table]
        statement = pg_insert(target).values(tenant_id=tenant, **values)
        if dedupe:
            statement = statement.on_conflict_do_nothing()
        try:
            async with self.db.tenant_session(tenant) as conn:
                row = (await conn.execute(statement.returning(target))).mappings().first()
        except IntegrityError as exc:
            raise Conflict("Catalog record conflicts with an existing record or reference.") from exc
        return dict(row) if row else None

    async def get(self, table: str, tenant: str, id_: str) -> dict[str, Any]:
        rows = await self.list(table, tenant, {"id": id_}, limit=1)
        if not rows:
            raise NotFound(table, id_)
        return rows[0]

    async def list(
        self, table: str, tenant: str, filters: dict[str, Any] | None = None, *, limit: int = 100
    ) -> list[dict[str, Any]]:
        filters = filters or {}
        columns(table, filters)
        target = TABLES[table]
        statement = select(target).where(target.c.tenant_id == tenant)
        for key, value in filters.items():
            statement = statement.where(target.c[key] == value)
        order = (
            target.c.version.desc()
            if table == "skills"
            else target.c.created_at.desc()
            if "created_at" in COLUMNS[table]
            else target.c.agent_version.desc()
            if table == "prompt_versions"
            else target.c.id
        )
        async with self.db.tenant_session(tenant) as conn:
            rows = (
                (await conn.execute(statement.order_by(order).limit(min(max(limit, 1), 500))))
                .mappings()
                .all()
            )
        return [dict(r) for r in rows]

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
        target = TABLES[table]
        statement = update(target).where(target.c.tenant_id == tenant, target.c.id == id_).values(**values)
        for key, value in (expected or {}).items():
            statement = statement.where(target.c[key] == value)
        async with self.db.tenant_session(tenant) as conn:
            row = (await conn.execute(statement.returning(target))).mappings().first()
        if row is None:
            await self.get(table, tenant, id_)
            raise Conflict("Resource changed concurrently.")
        return dict(row)

    async def delete(
        self, table: str, tenant: str, id_: str, *, filters: dict[str, Any] | None = None
    ) -> bool:
        columns(table, filters or {})
        target = TABLES[table]
        statement = delete(target).where(target.c.tenant_id == tenant, target.c.id == id_)
        for key, value in (filters or {}).items():
            statement = statement.where(target.c[key] == value)
        async with self.db.tenant_session(tenant) as conn:
            row = (await conn.execute(statement.returning(target.c.id))).first()
        return row is not None

    async def pending(self, kind: str) -> builtins.list[tuple[str, str]]:
        if kind not in {"receipts", "schedules", "expired_memory"}:
            raise ValueError("Unknown pending kind")
        async with self.db.app_session() as conn:
            rows = (await conn.execute(text("SELECT * FROM hub.hub_r3_pending(:kind)"), {"kind": kind})).all()
        return [(r.tenant_id, r.id) for r in rows]

    async def partner_identity(self, id_: str) -> dict[str, Any]:
        async with self.db.app_session() as conn:
            row = (
                (await conn.execute(text("SELECT * FROM hub.hub_partner_identity(:id)"), {"id": id_}))
                .mappings()
                .first()
            )
        if row is None:
            raise NotFound("partner")
        return dict(row)
