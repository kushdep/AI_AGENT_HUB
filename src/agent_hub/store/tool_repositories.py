"""Repositories for the tool tables (LLD 10, 11, 12; DDL in alembic 0002)."""

from __future__ import annotations

import builtins
from collections.abc import Awaitable, Callable, Iterable, Sequence
from dataclasses import dataclass
from typing import Any

from sqlalchemy import func, or_, select, text, update
from sqlalchemy.dialects.postgresql import insert as pg_insert
from sqlalchemy.exc import IntegrityError
from sqlalchemy.ext.asyncio import AsyncConnection

from agent_hub.common.ids import new_id
from agent_hub.common.tool_specs import ToolSpec
from agent_hub.store import tables as t
from agent_hub.store.db import Database
from agent_hub.store.records import (
    ArtifactRecord,
    CredentialMeta,
    GrantRecord,
    McpServerRecord,
    OpenApiImportRecord,
    ToolCallRecord,
)

_SPEC_FIELDS = set(ToolSpec.model_fields)
_CREDENTIAL_META_COLUMNS = [
    t.tool_credentials.c[name]
    for name in (
        "id",
        "tenant_id",
        "name",
        "kind",
        "kek_id",
        "revision",
        "created_by",
        "created_at",
        "rotated_at",
    )
]


class DuplicateName(Exception):
    pass


def spec_from_row(row: Any) -> ToolSpec:
    mapping = row._mapping if hasattr(row, "_mapping") else row
    values = {k: v for k, v in mapping.items() if k in _SPEC_FIELDS}
    for key in ("scopes", "redact_paths", "tags", "credential_refs"):
        values[key] = list(values.get(key) or [])
    return ToolSpec.model_validate(values)


def spec_to_values(spec: ToolSpec) -> dict[str, Any]:
    values = spec.model_dump(mode="json")
    values["side_effect"] = spec.side_effect.value
    values["source"] = spec.source.value
    return values


class ToolSpecStore:
    def __init__(self, db: Database) -> None:
        self._db = db

    async def get(self, tenant_id: str, name: str, version: int | None = None) -> ToolSpec | None:
        """Visible spec (platform or own). Without a version: the newest non-disabled version."""
        stmt = select(t.tool_specs).where(
            t.tool_specs.c.name == name,
            or_(t.tool_specs.c.tenant_id.is_(None), t.tool_specs.c.tenant_id == tenant_id),
        )
        if version is not None:
            stmt = stmt.where(t.tool_specs.c.version == version)
        else:
            stmt = stmt.where(t.tool_specs.c.status != "disabled")
        stmt = stmt.order_by(t.tool_specs.c.version.desc()).limit(1)
        async with self._db.tenant_session(tenant_id) as conn:
            row = (await conn.execute(stmt)).first()
        return spec_from_row(row) if row else None

    async def list_visible(self, tenant_id: str) -> builtins.list[ToolSpec]:
        """Latest active or deprecated version of every visible tool, ordered by name."""
        stmt = (
            select(t.tool_specs)
            .where(
                or_(t.tool_specs.c.tenant_id.is_(None), t.tool_specs.c.tenant_id == tenant_id),
                t.tool_specs.c.status != "disabled",
            )
            .order_by(t.tool_specs.c.name, t.tool_specs.c.version.desc())
        )
        async with self._db.tenant_session(tenant_id) as conn:
            rows = (await conn.execute(stmt)).all()
        latest: dict[str, ToolSpec] = {}
        for row in rows:
            latest.setdefault(row.name, spec_from_row(row))
        return list(latest.values())

    async def list_by_prefix(self, tenant_id: str, prefix: str) -> builtins.list[ToolSpec]:
        stmt = select(t.tool_specs).where(
            t.tool_specs.c.tenant_id == tenant_id, t.tool_specs.c.name.startswith(prefix)
        )
        async with self._db.tenant_session(tenant_id) as conn:
            rows = (await conn.execute(stmt.order_by(t.tool_specs.c.name, t.tool_specs.c.version))).all()
        return [spec_from_row(r) for r in rows]

    async def platform_name_exists(self, tenant_id: str, name: str) -> bool:
        stmt = select(func.count()).where(t.tool_specs.c.tenant_id.is_(None), t.tool_specs.c.name == name)
        async with self._db.tenant_session(tenant_id) as conn:
            return int((await conn.execute(stmt)).scalar_one()) > 0

    async def upsert_version(self, spec: ToolSpec) -> tuple[ToolSpec, bool]:
        """Insert a new version unless the newest one has the same schema hash.

        Tenant specs use the tenant session; platform specs (``tenant_id`` None) the platform pool.
        """
        spec = spec.with_hash()
        session = self._db.tenant_session(spec.tenant_id) if spec.tenant_id else self._db.platform_session()
        async with session as conn:
            owner = (
                t.tool_specs.c.tenant_id.is_(None)
                if spec.tenant_id is None
                else t.tool_specs.c.tenant_id == spec.tenant_id
            )
            latest = (
                await conn.execute(
                    select(t.tool_specs)
                    .where(owner, t.tool_specs.c.name == spec.name)
                    .order_by(t.tool_specs.c.version.desc())
                    .limit(1)
                )
            ).first()
            if latest is not None and latest.schema_hash == spec.schema_hash:
                current = spec_from_row(latest)
                if current.status != spec.status or current.tags != spec.tags:
                    row = (
                        await conn.execute(
                            update(t.tool_specs)
                            .where(t.tool_specs.c.id == current.id)
                            .values(status=spec.status, tags=spec.tags)
                            .returning(*t.tool_specs.c)
                        )
                    ).one()
                    return spec_from_row(row), True
                return current, False
            version = int(latest.version) + 1 if latest is not None else 1
            values = spec_to_values(spec.model_copy(update={"id": new_id("tsp"), "version": version}))
            row = (
                await conn.execute(t.tool_specs.insert().values(**values).returning(*t.tool_specs.c))
            ).one()
            return spec_from_row(row), True

    async def set_status(self, tenant_id: str | None, name: str, status: str) -> int:
        session = self._db.tenant_session(tenant_id) if tenant_id else self._db.platform_session()
        owner = (
            t.tool_specs.c.tenant_id.is_(None) if tenant_id is None else t.tool_specs.c.tenant_id == tenant_id
        )
        async with session as conn:
            result = await conn.execute(
                update(t.tool_specs).where(owner, t.tool_specs.c.name == name).values(status=status)
            )
        return int(result.rowcount or 0)


class McpServerStore:
    def __init__(self, db: Database) -> None:
        self._db = db

    async def create(self, tenant_id: str, values: dict[str, Any]) -> McpServerRecord:
        try:
            async with self._db.tenant_session(tenant_id) as conn:
                row = (
                    await conn.execute(
                        t.mcp_servers.insert()
                        .values(id=new_id("mcp"), tenant_id=tenant_id, **values)
                        .returning(*t.mcp_servers.c)
                    )
                ).one()
        except IntegrityError as exc:
            raise DuplicateName() from exc
        return McpServerRecord.from_row(row)

    async def get(self, tenant_id: str, server_id: str) -> McpServerRecord | None:
        async with self._db.tenant_session(tenant_id) as conn:
            row = (await conn.execute(select(t.mcp_servers).where(t.mcp_servers.c.id == server_id))).first()
        return McpServerRecord.from_row(row) if row else None

    async def list(self, tenant_id: str) -> builtins.list[McpServerRecord]:
        async with self._db.tenant_session(tenant_id) as conn:
            rows = (await conn.execute(select(t.mcp_servers).order_by(t.mcp_servers.c.name))).all()
        return [McpServerRecord.from_row(r) for r in rows]

    async def record_sync(self, tenant_id: str, server_id: str, *, status: str, error: str | None) -> None:
        async with self._db.tenant_session(tenant_id) as conn:
            await conn.execute(
                update(t.mcp_servers)
                .where(t.mcp_servers.c.id == server_id)
                .values(last_synced_at=func.now(), last_sync_status=status, last_sync_error=error)
            )


class OpenApiImportStore:
    def __init__(self, db: Database) -> None:
        self._db = db

    async def upsert(self, tenant_id: str, values: dict[str, Any]) -> OpenApiImportRecord:
        async with self._db.tenant_session(tenant_id) as conn:
            insert = pg_insert(t.openapi_imports).values(id=new_id("oai"), tenant_id=tenant_id, **values)
            stmt = insert.on_conflict_do_update(
                index_elements=["tenant_id", "service"],
                set_={k: insert.excluded[k] for k in values},
            ).returning(*t.openapi_imports.c)
            return OpenApiImportRecord.from_row((await conn.execute(stmt)).one())


class ToolCredentialRepo:
    """Metadata reads never select ``secret_ciphertext`` (column grant, LLD 90)."""

    def __init__(self, db: Database) -> None:
        self._db = db

    async def put(
        self, tenant_id: str, *, name: str, kind: str, ciphertext: bytes, kek_id: str, actor: str
    ) -> CredentialMeta:
        async with self._db.tenant_session(tenant_id) as conn:
            insert = pg_insert(t.tool_credentials).values(
                id=new_id("crd"),
                tenant_id=tenant_id,
                name=name,
                kind=kind,
                secret_ciphertext=ciphertext,
                kek_id=kek_id,
                revision=1,
                created_by=actor,
            )
            stmt = insert.on_conflict_do_update(
                index_elements=["tenant_id", "name"],
                set_={
                    "kind": kind,
                    "secret_ciphertext": ciphertext,
                    "kek_id": kek_id,
                    "revision": t.tool_credentials.c.revision + 1,
                    "rotated_at": func.now(),
                },
            ).returning(*_CREDENTIAL_META_COLUMNS)
            return CredentialMeta.from_row((await conn.execute(stmt)).one())

    async def describe(self, tenant_id: str, names: Iterable[str] | None = None) -> dict[str, CredentialMeta]:
        stmt = select(*_CREDENTIAL_META_COLUMNS)
        if names is not None:
            stmt = stmt.where(t.tool_credentials.c.name.in_(list(names)))
        async with self._db.tenant_session(tenant_id) as conn:
            rows = (await conn.execute(stmt.order_by(t.tool_credentials.c.name))).all()
        return {r.name: CredentialMeta.from_row(r) for r in rows}

    async def describe_prefix(self, tenant_id: str, prefix: str) -> dict[str, CredentialMeta]:
        stmt = select(*_CREDENTIAL_META_COLUMNS).where(t.tool_credentials.c.name.startswith(prefix))
        async with self._db.tenant_session(tenant_id) as conn:
            rows = (await conn.execute(stmt)).all()
        return {r.name: CredentialMeta.from_row(r) for r in rows}

    async def get_ciphertext(self, tenant_id: str, name: str) -> tuple[bytes, CredentialMeta] | None:
        """Executor only: needs the ``hub_executor`` column grant."""
        stmt = select(t.tool_credentials.c.secret_ciphertext, *_CREDENTIAL_META_COLUMNS).where(
            t.tool_credentials.c.name == name
        )
        async with self._db.tenant_session(tenant_id) as conn:
            row = (await conn.execute(stmt)).first()
        return (bytes(row.secret_ciphertext), CredentialMeta.from_row(row)) if row else None

    async def delete(self, tenant_id: str, name: str) -> bool:
        async with self._db.tenant_session(tenant_id) as conn:
            result = await conn.execute(t.tool_credentials.delete().where(t.tool_credentials.c.name == name))
        return bool(result.rowcount)


class ToolGrantStore:
    def __init__(self, db: Database) -> None:
        self._db = db

    async def list_active(self, tenant_id: str) -> builtins.list[GrantRecord]:
        stmt = select(t.tool_grants).where(
            or_(t.tool_grants.c.expires_at.is_(None), t.tool_grants.c.expires_at > func.now())
        )
        async with self._db.tenant_session(tenant_id) as conn:
            rows = (await conn.execute(stmt.order_by(t.tool_grants.c.id))).all()
        return [GrantRecord.from_row(r) for r in rows]

    async def list(
        self, tenant_id: str, *, before_id: str | None = None, limit: int = 50
    ) -> builtins.list[GrantRecord]:
        stmt = select(t.tool_grants)
        if before_id:
            stmt = stmt.where(t.tool_grants.c.id < before_id)
        async with self._db.tenant_session(tenant_id) as conn:
            rows = (await conn.execute(stmt.order_by(t.tool_grants.c.id.desc()).limit(limit))).all()
        return [GrantRecord.from_row(r) for r in rows]

    async def create(self, tenant_id: str, values: dict[str, Any]) -> GrantRecord:
        async with self._db.tenant_session(tenant_id) as conn:
            row = (
                await conn.execute(
                    t.tool_grants.insert()
                    .values(id=new_id("grt"), tenant_id=tenant_id, **values)
                    .returning(*t.tool_grants.c)
                )
            ).one()
        return GrantRecord.from_row(row)

    async def delete(self, tenant_id: str, grant_id: str) -> bool:
        async with self._db.tenant_session(tenant_id) as conn:
            result = await conn.execute(t.tool_grants.delete().where(t.tool_grants.c.id == grant_id))
        return bool(result.rowcount)


@dataclass(frozen=True)
class StaleToolCall:
    tenant_id: str
    tool_call_id: str


class ToolCallStore:
    def __init__(self, db: Database) -> None:
        self._db = db

    async def insert(self, values: dict[str, Any]) -> tuple[ToolCallRecord, bool]:
        """Insert or return the existing row for ``(tenant_id, idempotency_key)``."""
        tenant_id = values["tenant_id"]
        async with self._db.tenant_session(tenant_id) as conn:
            stmt = (
                pg_insert(t.tool_calls)
                .values(**values)
                .on_conflict_do_nothing(index_elements=["tenant_id", "idempotency_key"])
                .returning(*t.tool_calls.c)
            )
            row = (await conn.execute(stmt)).first()
            if row is not None:
                return ToolCallRecord.from_row(row), True
            existing = (
                await conn.execute(
                    select(t.tool_calls).where(
                        t.tool_calls.c.tenant_id == tenant_id,
                        t.tool_calls.c.idempotency_key == values["idempotency_key"],
                    )
                )
            ).one()
        return ToolCallRecord.from_row(existing), False

    async def get(self, tenant_id: str, tool_call_id: str) -> ToolCallRecord | None:
        async with self._db.tenant_session(tenant_id) as conn:
            row = (await conn.execute(select(t.tool_calls).where(t.tool_calls.c.id == tool_call_id))).first()
        return ToolCallRecord.from_row(row) if row else None

    async def list(
        self,
        tenant_id: str,
        *,
        user_id: str | None = None,
        run_id: str | None = None,
        tool_name: str | None = None,
        status: str | None = None,
        before_id: str | None = None,
        limit: int = 50,
    ) -> builtins.list[ToolCallRecord]:
        stmt = select(t.tool_calls)
        for column, value in (
            (t.tool_calls.c.user_id, user_id),
            (t.tool_calls.c.run_id, run_id),
            (t.tool_calls.c.tool_name, tool_name),
            (t.tool_calls.c.status, status),
        ):
            if value is not None:
                stmt = stmt.where(column == value)
        if before_id is not None:
            stmt = stmt.where(t.tool_calls.c.id < before_id)
        async with self._db.tenant_session(tenant_id) as conn:
            rows = (await conn.execute(stmt.order_by(t.tool_calls.c.id.desc()).limit(limit))).all()
        return [ToolCallRecord.from_row(r) for r in rows]

    async def transition(
        self,
        tenant_id: str,
        tool_call_id: str,
        *,
        to: str,
        allowed_from: Sequence[str],
        values: dict[str, Any] | None = None,
        attempt: int | None = None,
        hook: Callable[[AsyncConnection, ToolCallRecord], Awaitable[None]] | None = None,
    ) -> ToolCallRecord | None:
        """Conditional update; ``None`` means another path already decided (LLD 12 section 4.1).

        ``hook`` runs in the same transaction when the update applies (webhook outbox).
        """
        stmt = update(t.tool_calls).where(
            t.tool_calls.c.id == tool_call_id, t.tool_calls.c.status.in_(list(allowed_from))
        )
        if attempt is not None:
            stmt = stmt.where(t.tool_calls.c.attempt == attempt)
        stmt = stmt.values(status=to, **(values or {})).returning(*t.tool_calls.c)
        async with self._db.tenant_session(tenant_id) as conn:
            row = (await conn.execute(stmt)).first()
            record = ToolCallRecord.from_row(row) if row else None
            if record is not None and hook is not None:
                await hook(conn, record)
        return record

    async def start_attempt(
        self, tenant_id: str, tool_call_id: str, expected_attempt: int
    ) -> ToolCallRecord | None:
        stmt = (
            update(t.tool_calls)
            .where(
                t.tool_calls.c.id == tool_call_id,
                t.tool_calls.c.status.in_(["queued", "running"]),
                t.tool_calls.c.attempt == expected_attempt,
            )
            .values(
                status="running",
                attempt=t.tool_calls.c.attempt + 1,
                started_at=func.coalesce(t.tool_calls.c.started_at, func.now()),
            )
            .returning(*t.tool_calls.c)
        )
        async with self._db.tenant_session(tenant_id) as conn:
            row = (await conn.execute(stmt)).first()
        return ToolCallRecord.from_row(row) if row else None

    async def update_fields(self, tenant_id: str, tool_call_id: str, values: dict[str, Any]) -> None:
        async with self._db.tenant_session(tenant_id) as conn:
            await conn.execute(update(t.tool_calls).where(t.tool_calls.c.id == tool_call_id).values(**values))

    async def find_stale_queued(self, older_than_s: int, max_rows: int = 500) -> builtins.list[StaleToolCall]:
        async with self._db.app_session() as conn:
            rows = (
                await conn.execute(
                    text(
                        "SELECT tenant_id, tool_call_id FROM hub.hub_find_stale_queued_tool_calls("
                        "make_interval(secs => :secs), :max_rows)"
                    ),
                    {"secs": older_than_s, "max_rows": max_rows},
                )
            ).all()
        return [StaleToolCall(r.tenant_id, r.tool_call_id) for r in rows]


@dataclass(frozen=True)
class DueArtifact:
    tenant_id: str
    artifact_id: str
    status: str


class ArtifactRepo:
    def __init__(self, db: Database) -> None:
        self._db = db

    async def insert_pending(self, tenant_id: str, values: dict[str, Any]) -> ArtifactRecord:
        async with self._db.tenant_session(tenant_id) as conn:
            insert = pg_insert(t.tool_artifacts).values(
                id=new_id("art"), tenant_id=tenant_id, status="pending", **values
            )
            stmt = insert.on_conflict_do_update(
                index_elements=["tenant_id", "tool_call_id", "name"],
                set_={
                    "status": "pending",
                    "doc_id": None,
                    "size_bytes": insert.excluded.size_bytes,
                    "sha256": insert.excluded.sha256,
                    "content_type": insert.excluded.content_type,
                },
            ).returning(*t.tool_artifacts.c)
            return ArtifactRecord.from_row((await conn.execute(stmt)).one())

    async def get(self, tenant_id: str, artifact_id: str) -> ArtifactRecord | None:
        async with self._db.tenant_session(tenant_id) as conn:
            row = (
                await conn.execute(select(t.tool_artifacts).where(t.tool_artifacts.c.id == artifact_id))
            ).first()
        return ArtifactRecord.from_row(row) if row else None

    async def get_by_name(self, tenant_id: str, tool_call_id: str, name: str) -> ArtifactRecord | None:
        async with self._db.tenant_session(tenant_id) as conn:
            row = (
                await conn.execute(
                    select(t.tool_artifacts).where(
                        t.tool_artifacts.c.tool_call_id == tool_call_id, t.tool_artifacts.c.name == name
                    )
                )
            ).first()
        return ArtifactRecord.from_row(row) if row else None

    async def list_for_call(self, tenant_id: str, tool_call_id: str) -> builtins.list[ArtifactRecord]:
        async with self._db.tenant_session(tenant_id) as conn:
            rows = (
                await conn.execute(
                    select(t.tool_artifacts)
                    .where(t.tool_artifacts.c.tool_call_id == tool_call_id)
                    .order_by(t.tool_artifacts.c.name)
                )
            ).all()
        return [ArtifactRecord.from_row(r) for r in rows]

    async def set_status(
        self, tenant_id: str, artifact_id: str, status: str, values: dict[str, Any] | None = None
    ) -> None:
        async with self._db.tenant_session(tenant_id) as conn:
            await conn.execute(
                update(t.tool_artifacts)
                .where(t.tool_artifacts.c.id == artifact_id)
                .values(status=status, **(values or {}))
            )

    async def find_due(self, pending_older_than_s: int, max_rows: int = 500) -> builtins.list[DueArtifact]:
        async with self._db.app_session() as conn:
            rows = (
                await conn.execute(
                    text(
                        "SELECT tenant_id, artifact_id, status FROM hub.hub_find_due_artifacts("
                        "make_interval(secs => :secs), :max_rows)"
                    ),
                    {"secs": pending_older_than_s, "max_rows": max_rows},
                )
            ).all()
        return [DueArtifact(r.tenant_id, r.artifact_id, r.status) for r in rows]
