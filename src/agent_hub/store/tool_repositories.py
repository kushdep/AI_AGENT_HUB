"""Repositories for tool specs, MCP servers, OpenAPI imports, credentials, grants, calls and artifacts."""

from __future__ import annotations

import builtins
from collections.abc import Awaitable, Callable, Iterable, Sequence
from dataclasses import dataclass
from datetime import timedelta
from typing import Any

from pymongo.errors import DuplicateKeyError

from agent_hub.common.ids import new_id
from agent_hub.common.time import utcnow
from agent_hub.common.tool_specs import ToolSpec
from agent_hub.store.db import MongoDatabase, MongoTx, row, rows
from agent_hub.store.records import (
    ArtifactRecord,
    CredentialMeta,
    GrantRecord,
    McpServerRecord,
    OpenApiImportRecord,
    ToolCallRecord,
)
from agent_hub.store.repositories import literal

_SPEC_FIELDS = set(ToolSpec.model_fields)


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


@dataclass(frozen=True)
class StaleToolCall:
    tenant_id: str
    tool_call_id: str


@dataclass(frozen=True)
class DueArtifact:
    tenant_id: str
    artifact_id: str
    status: str


CREDENTIAL_META = {
    "id": 1,
    "tenant_id": 1,
    "name": 1,
    "kind": 1,
    "kek_id": 1,
    "revision": 1,
    "created_by": 1,
    "created_at": 1,
    "rotated_at": 1,
}


def _prefix(value: str) -> dict[str, str]:
    import re

    return {"$regex": "^" + re.escape(value)}


class ToolSpecStore:
    def __init__(self, db: MongoDatabase) -> None:
        self._db = db

    async def get(self, tenant_id: str, name: str, version: int | None = None) -> ToolSpec | None:
        query: dict[str, Any] = {"name": name}
        if version is not None:
            query["version"] = version
        else:
            query["status"] = {"$ne": "disabled"}
        doc = await self._db.tenant(tenant_id).coll("tool_specs").find_one(query, sort=[("version", -1)])
        return spec_from_row(row(doc)) if doc else None

    async def list_visible(self, tenant_id: str) -> builtins.list[ToolSpec]:
        docs = (
            await self._db.tenant(tenant_id)
            .coll("tool_specs")
            .find({"status": {"$ne": "disabled"}}, sort=[("name", 1), ("version", -1)])
        )
        latest: dict[str, ToolSpec] = {}
        for doc in docs:
            latest.setdefault(doc["name"], spec_from_row(row(doc)))
        return list(latest.values())

    async def list_by_prefix(self, tenant_id: str, prefix: str) -> builtins.list[ToolSpec]:
        docs = (
            await self._db.tenant(tenant_id)
            .coll("tool_specs")
            .find({"tenant_id": tenant_id, "name": _prefix(prefix)}, sort=[("name", 1), ("version", 1)])
        )
        return [spec_from_row(r) for r in rows(docs)]

    async def platform_name_exists(self, tenant_id: str, name: str) -> bool:
        return (
            await self._db.tenant(tenant_id).coll("tool_specs").count({"tenant_id": None, "name": name}) > 0
        )

    async def upsert_version(self, spec: ToolSpec) -> tuple[ToolSpec, bool]:
        """Insert a new version unless the newest one has the same schema hash."""
        spec = spec.with_hash()

        async def work(tx: MongoTx) -> tuple[ToolSpec, bool]:
            specs = tx.coll("tool_specs")
            latest = await specs.find_one(
                {"tenant_id": spec.tenant_id, "name": spec.name}, sort=[("version", -1)]
            )
            if latest is not None and latest["schema_hash"] == spec.schema_hash:
                current = spec_from_row(row(latest))
                if current.status != spec.status or current.tags != spec.tags:
                    doc = await specs.find_one_and_update(
                        {"id": current.id}, {"$set": {"status": spec.status, "tags": list(spec.tags)}}
                    )
                    return spec_from_row(row(doc)), True
                return current, False
            version = int(latest["version"]) + 1 if latest is not None else 1
            values = spec_to_values(spec.model_copy(update={"id": new_id("tsp"), "version": version}))
            doc = await specs.insert_one(values)
            return spec_from_row(row(doc)), True

        if spec.tenant_id:
            return await self._db.run_tx(spec.tenant_id, work)
        return await self._db.run_tx("_platform", work, platform=True)

    async def set_status(self, tenant_id: str | None, name: str, status: str) -> int:
        scope = self._db.tenant(tenant_id) if tenant_id else self._db.platform()
        return await scope.coll("tool_specs").update_many(
            {"tenant_id": tenant_id, "name": name}, {"$set": {"status": status}}
        )


class McpServerStore:
    def __init__(self, db: MongoDatabase) -> None:
        self._db = db

    async def create(self, tenant_id: str, values: dict[str, Any]) -> McpServerRecord:
        try:
            doc = (
                await self._db.tenant(tenant_id)
                .coll("mcp_servers")
                .insert_one({"id": new_id("mcp"), "tenant_id": tenant_id, **values})
            )
        except DuplicateKeyError as exc:
            raise DuplicateName() from exc
        return McpServerRecord.from_row(row(doc))

    async def get(self, tenant_id: str, server_id: str) -> McpServerRecord | None:
        doc = await self._db.tenant(tenant_id).coll("mcp_servers").find_one({"id": server_id})
        return McpServerRecord.from_row(row(doc)) if doc else None

    async def list(self, tenant_id: str) -> builtins.list[McpServerRecord]:
        docs = await self._db.tenant(tenant_id).coll("mcp_servers").find({}, sort=[("name", 1)])
        return [McpServerRecord.from_row(r) for r in rows(docs)]

    async def record_sync(self, tenant_id: str, server_id: str, *, status: str, error: str | None) -> None:
        await (
            self._db.tenant(tenant_id)
            .coll("mcp_servers")
            .update_one(
                {"id": server_id},
                {"$set": {"last_synced_at": utcnow(), "last_sync_status": status, "last_sync_error": error}},
            )
        )


class OpenApiImportStore:
    def __init__(self, db: MongoDatabase) -> None:
        self._db = db

    async def upsert(self, tenant_id: str, values: dict[str, Any]) -> OpenApiImportRecord:
        imports = self._db.tenant(tenant_id).coll("openapi_imports")
        doc = await imports.find_one_and_update({"service": values["service"]}, {"$set": values})
        if doc is None:
            try:
                doc = await imports.insert_one({"id": new_id("oai"), "tenant_id": tenant_id, **values})
            except DuplicateKeyError:
                doc = await imports.find_one_and_update({"service": values["service"]}, {"$set": values})
        assert doc is not None
        return OpenApiImportRecord.from_row(row(doc))


class ToolCredentialRepo:
    """Metadata reads never return ``secret_ciphertext``; only ``get_ciphertext`` (executor) does."""

    def __init__(self, db: MongoDatabase) -> None:
        self._db = db

    async def put(
        self, tenant_id: str, *, name: str, kind: str, ciphertext: bytes, kek_id: str, actor: str
    ) -> CredentialMeta:
        creds = self._db.tenant(tenant_id).coll("tool_credentials")
        update = {
            "$set": {"kind": kind, "secret_ciphertext": ciphertext, "kek_id": kek_id, "rotated_at": utcnow()},
            "$inc": {"revision": 1},
        }
        doc = await creds.find_one_and_update({"name": name}, update)
        if doc is None:
            try:
                doc = await creds.insert_one(
                    {
                        "id": new_id("crd"),
                        "tenant_id": tenant_id,
                        "name": name,
                        "kind": kind,
                        "secret_ciphertext": ciphertext,
                        "kek_id": kek_id,
                        "revision": 1,
                        "created_by": actor,
                    }
                )
            except DuplicateKeyError:
                doc = await creds.find_one_and_update({"name": name}, update)
        assert doc is not None
        return CredentialMeta.from_row({k: v for k, v in doc.items() if k in CREDENTIAL_META})

    async def describe(self, tenant_id: str, names: Iterable[str] | None = None) -> dict[str, CredentialMeta]:
        query: dict[str, Any] = {} if names is None else {"name": {"$in": list(names)}}
        docs = (
            await self._db.tenant(tenant_id)
            .coll("tool_credentials")
            .find(query, sort=[("name", 1)], projection=CREDENTIAL_META)
        )
        return {d["name"]: CredentialMeta.from_row(row(d)) for d in docs}

    async def describe_prefix(self, tenant_id: str, prefix: str) -> dict[str, CredentialMeta]:
        docs = (
            await self._db.tenant(tenant_id)
            .coll("tool_credentials")
            .find({"name": _prefix(prefix)}, projection=CREDENTIAL_META)
        )
        return {d["name"]: CredentialMeta.from_row(row(d)) for d in docs}

    async def get_ciphertext(self, tenant_id: str, name: str) -> tuple[bytes, CredentialMeta] | None:
        """Executor only: the MongoDB executor role is the one granted ``find`` on this collection."""
        doc = await self._db.tenant(tenant_id).coll("tool_credentials").find_one({"name": name})
        if doc is None:
            return None
        return bytes(doc["secret_ciphertext"]), CredentialMeta.from_row(
            {k: v for k, v in doc.items() if k in CREDENTIAL_META}
        )

    async def delete(self, tenant_id: str, name: str) -> bool:
        return bool(await self._db.tenant(tenant_id).coll("tool_credentials").delete_one({"name": name}))


class ToolGrantStore:
    def __init__(self, db: MongoDatabase) -> None:
        self._db = db

    async def list_active(self, tenant_id: str) -> builtins.list[GrantRecord]:
        docs = (
            await self._db.tenant(tenant_id)
            .coll("tool_grants")
            .find({"$or": [{"expires_at": None}, {"expires_at": {"$gt": utcnow()}}]}, sort=[("id", 1)])
        )
        return [GrantRecord.from_row(r) for r in rows(docs)]

    async def list(
        self, tenant_id: str, *, before_id: str | None = None, limit: int = 50
    ) -> builtins.list[GrantRecord]:
        query = {"id": {"$lt": before_id}} if before_id else {}
        docs = (
            await self._db.tenant(tenant_id).coll("tool_grants").find(query, sort=[("id", -1)], limit=limit)
        )
        return [GrantRecord.from_row(r) for r in rows(docs)]

    async def create(self, tenant_id: str, values: dict[str, Any]) -> GrantRecord:
        doc = (
            await self._db.tenant(tenant_id)
            .coll("tool_grants")
            .insert_one({"id": new_id("grt"), "tenant_id": tenant_id, **values})
        )
        return GrantRecord.from_row(row(doc))

    async def delete(self, tenant_id: str, grant_id: str) -> bool:
        return bool(await self._db.tenant(tenant_id).coll("tool_grants").delete_one({"id": grant_id}))


CALL_HOOK = Callable[[MongoTx, ToolCallRecord], Awaitable[None]]


class ToolCallStore:
    def __init__(self, db: MongoDatabase) -> None:
        self._db = db

    async def insert(self, values: dict[str, Any]) -> tuple[ToolCallRecord, bool]:
        """Insert or return the existing row for ``(tenant_id, idempotency_key)``."""
        calls = self._db.tenant(values["tenant_id"]).coll("tool_calls")
        try:
            doc = await calls.insert_one(values)
            return ToolCallRecord.from_row(row(doc)), True
        except DuplicateKeyError:
            existing = await calls.find_one({"idempotency_key": values["idempotency_key"]})
            if existing is None:
                raise
            return ToolCallRecord.from_row(row(existing)), False

    async def get(self, tenant_id: str, tool_call_id: str) -> ToolCallRecord | None:
        doc = await self._db.tenant(tenant_id).coll("tool_calls").find_one({"id": tool_call_id})
        return ToolCallRecord.from_row(row(doc)) if doc else None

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
        query: dict[str, Any] = {
            k: v
            for k, v in (
                ("user_id", user_id),
                ("run_id", run_id),
                ("tool_name", tool_name),
                ("status", status),
            )
            if v is not None
        }
        if before_id is not None:
            query["id"] = {"$lt": before_id}
        docs = await self._db.tenant(tenant_id).coll("tool_calls").find(query, sort=[("id", -1)], limit=limit)
        return [ToolCallRecord.from_row(r) for r in rows(docs)]

    async def transition(
        self,
        tenant_id: str,
        tool_call_id: str,
        *,
        to: str,
        allowed_from: Sequence[str],
        values: dict[str, Any] | None = None,
        attempt: int | None = None,
        hook: CALL_HOOK | None = None,
    ) -> ToolCallRecord | None:
        query: dict[str, Any] = {"id": tool_call_id, "status": {"$in": list(allowed_from)}}
        if attempt is not None:
            query["attempt"] = attempt
        update = {"$set": {"status": to, **(values or {})}}
        if hook is None:
            doc = await self._db.tenant(tenant_id).coll("tool_calls").find_one_and_update(query, update)
            return ToolCallRecord.from_row(row(doc)) if doc else None

        async def work(tx: MongoTx) -> ToolCallRecord | None:
            doc = await tx.coll("tool_calls").find_one_and_update(query, update)
            if doc is None:
                return None
            record = ToolCallRecord.from_row(row(doc))
            await hook(tx, record)
            return record

        return await self._db.run_tx(tenant_id, work)

    async def start_attempt(
        self, tenant_id: str, tool_call_id: str, expected_attempt: int
    ) -> ToolCallRecord | None:
        doc = (
            await self._db.tenant(tenant_id)
            .coll("tool_calls")
            .find_one_and_update(
                {"id": tool_call_id, "status": {"$in": ["queued", "running"]}, "attempt": expected_attempt},
                [
                    {
                        "$set": {
                            **literal({"status": "running"}),
                            "attempt": {"$add": ["$attempt", 1]},
                            "started_at": {"$ifNull": ["$started_at", "$$NOW"]},
                        }
                    }
                ],
            )
        )
        return ToolCallRecord.from_row(row(doc)) if doc else None

    async def update_fields(self, tenant_id: str, tool_call_id: str, values: dict[str, Any]) -> None:
        await self._db.tenant(tenant_id).coll("tool_calls").update_one({"id": tool_call_id}, {"$set": values})

    async def find_stale_queued(self, older_than_s: int, max_rows: int = 500) -> builtins.list[StaleToolCall]:
        docs = (
            await self._db.system()
            .coll("tool_calls")
            .find(
                {"status": "queued", "created_at": {"$lt": utcnow() - timedelta(seconds=older_than_s)}},
                sort=[("created_at", 1)],
                limit=max_rows,
                projection={"tenant_id": 1, "id": 1},
            )
        )
        return [StaleToolCall(d["tenant_id"], d["id"]) for d in docs]


class ArtifactRepo:
    def __init__(self, db: MongoDatabase) -> None:
        self._db = db

    async def insert_pending(self, tenant_id: str, values: dict[str, Any]) -> ArtifactRecord:
        artifacts = self._db.tenant(tenant_id).coll("tool_artifacts")
        key = {"tool_call_id": values["tool_call_id"], "name": values["name"]}
        reset = {
            "$set": {
                "status": "pending",
                "doc_id": None,
                "size_bytes": values["size_bytes"],
                "sha256": values["sha256"],
                "content_type": values["content_type"],
            }
        }
        doc = await artifacts.find_one_and_update(key, reset)
        if doc is None:
            try:
                doc = await artifacts.insert_one(
                    {"id": new_id("art"), "tenant_id": tenant_id, "status": "pending", **values}
                )
            except DuplicateKeyError:
                doc = await artifacts.find_one_and_update(key, reset)
        assert doc is not None
        return ArtifactRecord.from_row(row(doc))

    async def get(self, tenant_id: str, artifact_id: str) -> ArtifactRecord | None:
        doc = await self._db.tenant(tenant_id).coll("tool_artifacts").find_one({"id": artifact_id})
        return ArtifactRecord.from_row(row(doc)) if doc else None

    async def get_by_name(self, tenant_id: str, tool_call_id: str, name: str) -> ArtifactRecord | None:
        doc = (
            await self._db.tenant(tenant_id)
            .coll("tool_artifacts")
            .find_one({"tool_call_id": tool_call_id, "name": name})
        )
        return ArtifactRecord.from_row(row(doc)) if doc else None

    async def list_for_call(self, tenant_id: str, tool_call_id: str) -> builtins.list[ArtifactRecord]:
        docs = (
            await self._db.tenant(tenant_id)
            .coll("tool_artifacts")
            .find({"tool_call_id": tool_call_id}, sort=[("name", 1)])
        )
        return [ArtifactRecord.from_row(r) for r in rows(docs)]

    async def set_status(
        self, tenant_id: str, artifact_id: str, status: str, values: dict[str, Any] | None = None
    ) -> None:
        await (
            self._db.tenant(tenant_id)
            .coll("tool_artifacts")
            .update_one({"id": artifact_id}, {"$set": {"status": status, **(values or {})}})
        )

    async def find_due(self, pending_older_than_s: int, max_rows: int = 500) -> builtins.list[DueArtifact]:
        now = utcnow()
        docs = (
            await self._db.system()
            .coll("tool_artifacts")
            .find(
                {
                    "$or": [
                        {"status": "stored", "expires_at": {"$lte": now}},
                        {
                            "status": "pending",
                            "created_at": {"$lt": now - timedelta(seconds=pending_older_than_s)},
                        },
                    ]
                },
                sort=[("created_at", 1)],
                limit=max_rows,
                projection={"tenant_id": 1, "id": 1, "status": 1},
            )
        )
        return [DueArtifact(d["tenant_id"], d["id"], d["status"]) for d in docs]
