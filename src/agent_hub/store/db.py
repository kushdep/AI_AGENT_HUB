"""MongoDB client, transactions and the tenant-scoped collection that enforces tenant isolation.

``MongoDatabase.tenant_session``, ``platform_session`` and ``app_session`` are async context managers
yielding a ``MongoTx`` that runs in one multi-document transaction. Repositories reach collections only
through ``MongoTx.coll``, which returns a ``ScopedCollection`` bound to the transaction's tenant:

* reads are filtered to the tenant (plus ``tenant_id = null`` rows for platform-visible collections);
* inserts get the tenant stamped on them, and an explicit different tenant is rejected;
* updates and deletes only match the tenant's own rows and may not change ``tenant_id``;
* append-only collections refuse updates and deletes.

``platform_session`` and ``system`` bypass the tenant filter: the first for ``/admin/v1`` handlers and
migrations (``hub_platform`` user), the second for the cross-tenant maintenance finders.
"""

from __future__ import annotations

import enum
from collections.abc import AsyncIterator, Awaitable, Callable, Mapping, Sequence
from contextlib import asynccontextmanager
from dataclasses import dataclass
from datetime import UTC
from decimal import Decimal
from typing import Any, TypeVar

from bson.codec_options import CodecOptions
from pymongo import ASCENDING, AsyncMongoClient, ReturnDocument
from pymongo.asynchronous.client_session import AsyncClientSession
from pymongo.asynchronous.collection import AsyncCollection
from pymongo.asynchronous.database import AsyncDatabase
from pymongo.errors import DuplicateKeyError, PyMongoError
from pymongo.read_concern import ReadConcern
from pymongo.write_concern import WriteConcern

from agent_hub.common.errors import DependencyUnavailable
from agent_hub.common.time import utcnow
from agent_hub.store.schema import CollectionSpec, apply_defaults, spec

T = TypeVar("T")
Sort = Sequence[tuple[str, int]]


class TenantViolation(RuntimeError):
    """A write tried to cross the transaction's tenant boundary (would be an RLS WITH CHECK failure)."""


class AppendOnlyViolation(RuntimeError):
    pass


def clean(value: Any) -> Any:
    """Normalise Python values BSON cannot encode (Decimal, tuples, sets, enums)."""
    if isinstance(value, dict):
        return {str(k): clean(v) for k, v in value.items()}
    if isinstance(value, (list, tuple)):
        return [clean(v) for v in value]
    if isinstance(value, (set, frozenset)):
        return sorted(clean(v) for v in value)
    if isinstance(value, Decimal):
        return float(value)
    if isinstance(value, enum.Enum):
        return clean(value.value)
    if isinstance(value, memoryview):
        return bytes(value)
    return value


# Internal fields: _id, the active-session uniqueness helper and the "lock" counters that transactions
# write to serialise concurrent writers (the FOR UPDATE replacement). Never part of a returned row.
INTERNAL_FIELDS = frozenset(
    {"_id", "active_session", "tree_lock", "publish_lock", "decide_lock", "ingest_lock", "locks"}
)


def row(doc: Mapping[str, Any] | None) -> dict[str, Any] | None:
    """Repository row: the stored document without internal fields."""
    if doc is None:
        return None
    return {k: v for k, v in doc.items() if k not in INTERNAL_FIELDS}


def rows(docs: Sequence[Mapping[str, Any]]) -> list[dict[str, Any]]:
    return [r for r in (row(d) for d in docs) if r is not None]


class ScopedCollection:
    def __init__(
        self,
        raw: AsyncCollection[dict[str, Any]],
        collection: CollectionSpec,
        *,
        tenant_id: str | None,
        session: AsyncClientSession | None,
        bypass: bool,
    ) -> None:
        self.raw = raw
        self.spec = collection
        self.tenant_id = tenant_id
        self.session = session
        self.bypass = bypass or collection.isolation == "global"
        if not self.bypass and not tenant_id:
            raise TenantViolation(f"{collection.name} requires a tenant transaction")

    # ------------------------------------------------------------------------------- filters
    @staticmethod
    def _already_scoped(base: Mapping[str, Any], allowed: list[str | None]) -> bool:
        """An equality on an allowed tenant is already the scope; repeating the path breaks upserts."""
        value = base.get("tenant_id", ...)
        return not isinstance(value, dict) and value in allowed

    def _read(self, filter_: Mapping[str, Any] | None) -> dict[str, Any]:
        base = dict(filter_ or {})
        if self.bypass:
            return base
        allowed: list[str | None] = [self.tenant_id]
        if self.spec.isolation == "platform_visible":
            allowed.append(None)
        if self._already_scoped(base, allowed):
            return base
        scope: dict[str, Any] = (
            {"tenant_id": {"$in": allowed}} if len(allowed) > 1 else {"tenant_id": self.tenant_id}
        )
        return {"$and": [base, scope]} if base else scope

    def _write(self, filter_: Mapping[str, Any] | None) -> dict[str, Any]:
        base = dict(filter_ or {})
        if self.bypass:
            return base
        if self._already_scoped(base, [self.tenant_id]):
            return base
        scope = {"tenant_id": self.tenant_id}
        return {"$and": [base, scope]} if base else scope

    def _guard_mutation(self) -> None:
        if self.spec.append_only:
            raise AppendOnlyViolation(f"{self.spec.name} is append-only")

    def _update(self, update: Mapping[str, Any] | Sequence[Mapping[str, Any]]) -> Any:
        if isinstance(update, Sequence) and not isinstance(update, Mapping):
            stages = [clean(dict(stage)) for stage in update]
            for stage in stages:
                fields = stage.get("$set", {}) | stage.get("$addFields", {})
                if "tenant_id" in fields and not self.bypass:
                    raise TenantViolation("updates may not change tenant_id")
            if self.spec.touch:
                stages.append({"$set": {"updated_at": "$$NOW"}})
            return stages
        doc = clean(dict(update))
        for op in ("$set", "$setOnInsert"):
            if not self.bypass and "tenant_id" in doc.get(op, {}) and doc[op]["tenant_id"] != self.tenant_id:
                raise TenantViolation("updates may not change tenant_id")
        if self.spec.touch:
            doc.setdefault("$set", {})
            doc["$set"].setdefault("updated_at", utcnow())
        return doc

    def prepare(self, values: Mapping[str, Any]) -> dict[str, Any]:
        """Defaults, tenant stamp and ``_id`` for a new document."""
        doc = apply_defaults(self.spec, clean(dict(values)))
        if self.spec.isolation != "global" and not self.bypass:
            stamped = doc.get("tenant_id", self.tenant_id)
            if stamped != self.tenant_id:
                raise TenantViolation(
                    f"{self.spec.name}: row tenant {stamped!r} outside the transaction tenant"
                )
            doc["tenant_id"] = self.tenant_id
        return doc

    # ------------------------------------------------------------------------------- reads
    async def find_one(
        self, filter_: Mapping[str, Any] | None = None, *, sort: Sort | None = None, projection: Any = None
    ) -> dict[str, Any] | None:
        return await self.raw.find_one(self._read(filter_), projection, sort=sort, session=self.session)

    async def find(
        self,
        filter_: Mapping[str, Any] | None = None,
        *,
        sort: Sort | None = None,
        limit: int = 0,
        projection: Any = None,
    ) -> list[dict[str, Any]]:
        cursor = self.raw.find(self._read(filter_), projection, session=self.session)
        if sort:
            cursor = cursor.sort(list(sort))
        if limit:
            cursor = cursor.limit(limit)
        return await cursor.to_list()

    async def count(self, filter_: Mapping[str, Any] | None = None) -> int:
        return await self.raw.count_documents(self._read(filter_), session=self.session)

    async def aggregate(self, pipeline: Sequence[Mapping[str, Any]]) -> list[dict[str, Any]]:
        stages = [{"$match": self._read(None)}, *pipeline] if not self.bypass else list(pipeline)
        cursor = await self.raw.aggregate(stages, session=self.session)
        return await cursor.to_list()

    async def vector_search(
        self,
        *,
        index: str,
        path: str,
        vector: Sequence[float],
        limit: int,
        filter_: Mapping[str, Any],
        project: Mapping[str, Any],
    ) -> list[dict[str, Any]]:
        """``$vectorSearch`` must be the first stage, so the tenant filter goes into its ``filter``."""
        scoped = dict(filter_)
        if not self.bypass:
            scoped["tenant_id"] = self.tenant_id
        stage = {
            "$vectorSearch": {
                "index": index,
                "path": path,
                "queryVector": list(vector),
                "numCandidates": min(max(limit * 20, 100), 10_000),
                "limit": limit,
                "filter": scoped,
            }
        }
        cursor = await self.raw.aggregate([stage, {"$project": dict(project)}], session=self.session)
        return await cursor.to_list()

    # ------------------------------------------------------------------------------- writes
    async def insert_one(self, values: Mapping[str, Any]) -> dict[str, Any]:
        doc = self.prepare(values)
        await self.raw.insert_one(doc, session=self.session)
        return doc

    async def insert_many(
        self, values: Sequence[Mapping[str, Any]], *, ordered: bool = True
    ) -> list[dict[str, Any]]:
        docs = [self.prepare(v) for v in values]
        if docs:
            await self.raw.insert_many(docs, ordered=ordered, session=self.session)
        return docs

    async def update_one(self, filter_: Mapping[str, Any], update: Any) -> int:
        self._guard_mutation()
        result = await self.raw.update_one(self._write(filter_), self._update(update), session=self.session)
        return result.matched_count

    async def update_many(self, filter_: Mapping[str, Any], update: Any) -> int:
        self._guard_mutation()
        result = await self.raw.update_many(self._write(filter_), self._update(update), session=self.session)
        return result.modified_count

    async def find_one_and_update(
        self,
        filter_: Mapping[str, Any],
        update: Any,
        *,
        sort: Sort | None = None,
        upsert: bool = False,
        after: bool = True,
    ) -> dict[str, Any] | None:
        self._guard_mutation()
        return await self.raw.find_one_and_update(
            self._write(filter_),
            self._update(update),
            sort=sort,
            upsert=upsert,
            return_document=ReturnDocument.AFTER if after else ReturnDocument.BEFORE,
            session=self.session,
        )

    async def upsert(
        self,
        key_values: Mapping[str, Any],
        set_: Mapping[str, Any],
        *,
        on_insert: Mapping[str, Any] | None = None,
    ) -> dict[str, Any]:
        """Insert defaults + ``key_values`` + ``set_`` or apply ``set_`` to the row with the same key."""
        self._guard_mutation()
        fresh = self.prepare({**key_values, **(on_insert or {}), **set_})
        key_filter = {k: fresh.get(k) for k in self.spec.key}
        update = self._update({"$set": dict(set_)})
        if not update["$set"]:
            del update["$set"]
        assigned = set(update.get("$set", {})) | {k for op, v in update.items() if op != "$set" for k in v}
        # Exclude key fields (copied from the filter on insert) and `_id` (server ObjectId).
        update["$setOnInsert"] = {
            k: v for k, v in fresh.items() if k not in assigned and k not in key_filter and k != "_id"
        }
        doc: dict[str, Any] | None = None
        for attempt in (1, 2):
            try:
                doc = await self.raw.find_one_and_update(
                    self._write(key_filter),
                    update,
                    upsert=True,
                    return_document=ReturnDocument.AFTER,
                    session=self.session,
                )
                break
            except DuplicateKeyError:
                if attempt == 2 or self.session is not None:
                    raise  # inside a transaction, run_tx's retry handles the conflict
        assert doc is not None
        return doc

    async def delete_one(self, filter_: Mapping[str, Any]) -> int:
        self._guard_mutation()
        return (await self.raw.delete_one(self._write(filter_), session=self.session)).deleted_count

    async def delete_many(self, filter_: Mapping[str, Any]) -> int:
        self._guard_mutation()
        return (await self.raw.delete_many(self._write(filter_), session=self.session)).deleted_count

    async def find_one_and_delete(self, filter_: Mapping[str, Any]) -> dict[str, Any] | None:
        self._guard_mutation()
        return await self.raw.find_one_and_delete(self._write(filter_), session=self.session)


@dataclass
class MongoTx:
    """What Postgres code calls ``conn``: one tenant scope, optionally inside a transaction."""

    database: AsyncDatabase[dict[str, Any]]
    tenant_id: str | None
    session: AsyncClientSession | None
    bypass: bool = False

    def coll(self, name: str) -> ScopedCollection:
        return ScopedCollection(
            self.database[name],
            spec(name),
            tenant_id=self.tenant_id,
            session=self.session,
            bypass=self.bypass,
        )


_CODECS: CodecOptions[dict[str, Any]] = CodecOptions(tz_aware=True, tzinfo=UTC)
TX_WRITE = WriteConcern("majority")
TX_READ = ReadConcern("snapshot")


class MongoDatabase:
    """``hub`` database handle; ``platform_client`` is the privileged user (Postgres ``hub_platform``)."""

    backend = "mongo"

    def __init__(
        self, url: str, *, database: str = "hub", platform_url: str | None = None, pool_size: int = 20
    ) -> None:
        self.client: AsyncMongoClient[dict[str, Any]] = AsyncMongoClient(
            url,
            maxPoolSize=pool_size,
            tz_aware=True,
            tzinfo=UTC,
            retryWrites=True,
            uuidRepresentation="standard",
        )
        self.platform_client = (
            AsyncMongoClient(platform_url, maxPoolSize=max(2, pool_size // 4), tz_aware=True, tzinfo=UTC)
            if platform_url and platform_url != url
            else self.client
        )
        self.has_platform = platform_url is not None
        self.name = database
        self.db = self.client.get_database(database, codec_options=_CODECS)
        self.platform_db = self.platform_client.get_database(database, codec_options=_CODECS)

    # ------------------------------------------------------------------------------- scopes
    @asynccontextmanager
    async def _transaction(
        self,
        client: AsyncMongoClient[dict[str, Any]],
        database: AsyncDatabase[dict[str, Any]],
        tenant: str | None,
        bypass: bool,
    ) -> AsyncIterator[MongoTx]:
        async with client.start_session() as session:
            await session.start_transaction(read_concern=TX_READ, write_concern=TX_WRITE)
            try:
                yield MongoTx(database, tenant, session, bypass)
            except BaseException:
                if session.in_transaction:
                    await session.abort_transaction()
                raise
            else:
                await session.commit_transaction()

    @asynccontextmanager
    async def tenant_session(self, tenant_id: str) -> AsyncIterator[MongoTx]:
        """Transaction bound to ``tenant_id``; every collection access is filtered to it."""
        if not tenant_id:
            raise ValueError("tenant_session requires a tenant id")
        async with self._transaction(self.client, self.db, tenant_id, bypass=False) as tx:
            yield tx

    @asynccontextmanager
    async def app_session(self) -> AsyncIterator[MongoTx]:
        """No tenant: only global collections (``tenants``) are reachable."""
        async with self._transaction(self.client, self.db, None, bypass=False) as tx:
            yield tx

    @asynccontextmanager
    async def platform_session(self, tenant_id: str | None = None) -> AsyncIterator[MongoTx]:
        """Privileged transaction for ``/admin/v1`` handlers and migrations (bypasses the tenant filter)."""
        if not self.has_platform:
            raise DependencyUnavailable("Platform database pool is not configured.")
        async with self._transaction(self.platform_client, self.platform_db, tenant_id, bypass=True) as tx:
            yield tx

    def tenant(self, tenant_id: str) -> MongoTx:
        """Single-statement scope without a transaction (each document write is atomic on its own)."""
        if not tenant_id:
            raise ValueError("tenant scope requires a tenant id")
        return MongoTx(self.db, tenant_id, None)

    def system(self) -> MongoTx:
        """Cross-tenant maintenance reads (the SECURITY DEFINER finder functions)."""
        return MongoTx(self.db, None, None, bypass=True)

    def platform(self) -> MongoTx:
        if not self.has_platform:
            raise DependencyUnavailable("Platform database pool is not configured.")
        return MongoTx(self.platform_db, None, None, bypass=True)

    async def run_tx(
        self, tenant_id: str, work: Callable[[MongoTx], Awaitable[T]], *, platform: bool = False
    ) -> T:
        """Run ``work`` in a transaction, retried on transient errors (write conflicts, failovers)."""
        client = self.platform_client if platform else self.client
        database = self.platform_db if platform else self.db
        async with client.start_session() as session:

            async def callback(s: AsyncClientSession) -> T:
                return await work(MongoTx(database, tenant_id, s, bypass=platform))

            return await session.with_transaction(callback, read_concern=TX_READ, write_concern=TX_WRITE)

    async def ping(self) -> None:
        try:
            await self.client.admin.command("ping")
        except PyMongoError as exc:
            raise DependencyUnavailable("MongoDB is not reachable.") from exc

    async def close(self) -> None:
        await self.client.close()
        if self.platform_client is not self.client:
            await self.platform_client.close()


__all__ = [
    "ASCENDING",
    "AppendOnlyViolation",
    "MongoDatabase",
    "MongoTx",
    "ScopedCollection",
    "TenantViolation",
    "clean",
    "row",
    "rows",
]


# Factories and services annotate the handle as ``Database``.
Database = MongoDatabase
