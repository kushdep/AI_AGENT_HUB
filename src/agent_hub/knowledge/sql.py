"""Read-only, structured SQL queries: identifiers are allowlisted and values are bound."""

from __future__ import annotations

import re
from typing import Any

from sqlalchemy import text
from sqlalchemy.ext.asyncio import create_async_engine

from agent_hub.common.errors import HubError
from agent_hub.common.jsonutil import canonical_json, sha256_hex
from agent_hub.store.extensions import ExtensionStore

IDENTIFIER = re.compile(r"^[a-zA-Z_][a-zA-Z0-9_]{0,62}$")


def quote(value: str) -> str:
    if not IDENTIFIER.fullmatch(value):
        raise HubError("Invalid SQL identifier.", code="INVALID_ARGUMENTS")
    return '"' + value + '"'


def build_select(
    source: dict[str, Any], table: str, columns: list[str], filters: dict[str, Any], limit: int
) -> tuple[str, dict[str, Any]]:
    allowed = source["tables"].get(table)
    if (
        not isinstance(allowed, list)
        or not allowed
        or not columns
        or set(columns) - set(allowed)
        or set(filters) - set(allowed)
    ):
        raise HubError("SQL table or column is not allowlisted.", code="SQL_NOT_ALLOWED")
    parts = table.split(".")
    if len(parts) != 2:
        raise HubError("Use a schema-qualified table.", code="INVALID_ARGUMENTS")
    where = []
    bindings = {"row_limit": min(limit, source["row_limit"], 1000)}
    for i, (key, value) in enumerate(filters.items()):
        if not isinstance(value, (str, int, float, bool, type(None))):
            raise HubError("SQL filters accept scalar equality values.", code="INVALID_ARGUMENTS")
        if value is None:
            where.append(f"{quote(key)} IS NULL")
        else:
            where.append(f"{quote(key)}=:p{i}")
            bindings[f"p{i}"] = value
    sql = "SELECT " + ",".join(quote(c) for c in columns) + " FROM " + ".".join(quote(p) for p in parts)  # noqa: S608 - identifiers validated and quoted above
    if where:
        sql += " WHERE " + " AND ".join(where)
    return sql + " LIMIT :row_limit", bindings


def with_driver(url: str, driver: str | None) -> str:
    """Rewrite a tenant source's ``postgresql://`` URL to the SQLAlchemy driver."""
    scheme, sep, rest = url.partition("://")
    if not sep or not scheme.startswith("postgres"):
        raise ValueError("expected a postgresql:// URL")
    return f"postgresql+{driver}://{rest}" if driver else f"postgresql://{rest}"


class SqlRetriever:
    def __init__(self, store: ExtensionStore, credentials: Any) -> None:
        self.store, self.credentials = store, credentials

    async def query(
        self,
        tenant: str,
        source_id: str,
        table: str,
        columns: list[str],
        filters: dict[str, Any],
        limit: int,
        *,
        credentials: Any = None,
    ) -> dict[str, Any]:
        source = await self.store.get("sql_sources", tenant, source_id)
        sql, bindings = build_select(source, table, columns, filters, limit)
        if credentials is None:
            raise HubError("SQL credential resolver is unavailable.", code="TOOL_UNAVAILABLE")
        secret = await credentials.get(source["credential_ref"])
        url = secret.get("database_url")
        if not isinstance(url, str):
            raise HubError("SQL source needs a read-only PostgreSQL credential.", code="TOOL_UNAVAILABLE")
        engine = create_async_engine(with_driver(url, "asyncpg"), pool_size=1, max_overflow=0)
        try:
            async with engine.connect() as conn, conn.begin():
                await conn.execute(text("SET TRANSACTION READ ONLY"))
                await conn.execute(
                    text("SELECT set_config('statement_timeout',:timeout,true)"),
                    {"timeout": str(source["timeout_ms"])},
                )
                rows = (await conn.execute(text(sql), bindings)).mappings().all()
        finally:
            await engine.dispose()
        receipt = sha256_hex(
            canonical_json({"source": source_id, "table": table, "columns": columns, "filters": filters})
        )[:24]
        return {
            "rows": [dict(r) for r in rows],
            "source_id": source_id,
            "table": table,
            "citation": f"[sql:{source_id}:{receipt}]",
        }
