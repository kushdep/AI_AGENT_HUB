"""Idempotent MongoDB schema setup: collections, validators, indexes, roles (the Alembic equivalent).

``agent-hub migrate`` runs this when ``HUB_STORE_BACKEND=mongo``. Re-running is safe: collections get
their validator re-applied with ``collMod`` and indexes are created only when missing.
"""

from __future__ import annotations

from typing import Any

from pymongo.errors import OperationFailure

from agent_hub.common.time import utcnow
from agent_hub.store.db import MongoDatabase
from agent_hub.store.schema import SPECS, CollectionSpec, all_indexes, validator
from agent_hub.store.service_history import ensure_schema, schemas

SCHEMA_VERSION = "m002_key_indexes"
MIGRATIONS = "_migrations"
EVENT_TTL_COLLECTIONS = {"run_events": "ts", "webhook_deliveries": "created_at"}
RETIRED_INDEXES = {"run_events": ["run_events_run_idx"]}

# Database roles (Postgres GRANTs + the append-only/immutable triggers). Append-only collections get
# find+insert only, so even a bug that bypasses ScopedCollection cannot rewrite the audit chain.
READ_WRITE = ["find", "insert", "update", "remove"]
APPEND_ONLY = ["find", "insert"]


def role_privileges(database: str) -> list[dict[str, Any]]:
    privileges = []
    for name, collection in SPECS.items():
        actions = list(APPEND_ONLY if collection.append_only else READ_WRITE)
        if name == "kb_chunks":  # KnowledgeStore creates a vector index per new dimension size
            actions += ["createSearchIndexes", "listSearchIndexes"]
        privileges.append({"resource": {"db": database, "collection": name}, "actions": actions})
    return privileges


async def drop_retired_indexes(db: MongoDatabase) -> list[str]:
    changes: list[str] = []
    existing = set(await db.platform_db.list_collection_names())
    for name, retired in RETIRED_INDEXES.items():
        if name not in existing:
            continue
        present = {i["name"] for i in await (await db.platform_db[name].list_indexes()).to_list()}
        for index in retired:
            if index in present:
                await db.platform_db[name].drop_index(index)
                changes.append(f"drop index {name}.{index}")
    return changes


async def assert_no_duplicate_keys(database: Any, name: str, key: tuple[str, ...]) -> None:
    pipeline = [
        {"$group": {"_id": {k: f"${k}" for k in key}, "n": {"$sum": 1}}},
        {"$match": {"n": {"$gt": 1}}},
        {"$limit": 5},
    ]
    dupes = await (await database[name].aggregate(pipeline, allowDiskUse=True)).to_list()
    if dupes:
        raise RuntimeError(f"{name}: duplicate natural keys {dupes}; fix data before migrating")


async def ensure_collection(
    database: Any,
    name: str,
    collection: CollectionSpec,
    *,
    target: str | None = None,
    existing: set[str] | None = None,
) -> list[str]:
    """Create/refresh one collection's validator and indexes; ``target`` lets migrate-ids build ``<name>__new``."""
    changes: list[str] = []
    coll_name = target or name
    known = existing if existing is not None else set(await database.list_collection_names())
    rules = validator(collection)
    options: dict[str, Any] = {"validationLevel": "strict", "validationAction": "error"} if rules else {}
    if coll_name not in known:
        await database.create_collection(
            coll_name, validator=rules, **options
        ) if rules else await database.create_collection(coll_name)
        changes.append(f"collection {coll_name}")
    elif rules:
        await database.command("collMod", coll_name, validator=rules, **options)
    indexes = {i["name"] for i in await (await database[coll_name].list_indexes()).to_list()}
    for index in all_indexes(collection):
        if index.name in indexes:
            continue
        if index.name.endswith(("_key_uq", "_id_uq")):
            await assert_no_duplicate_keys(database, coll_name, tuple(k for k, _ in index.keys))
        kwargs: dict[str, Any] = {"name": index.name, "unique": index.unique}
        if index.partial:
            kwargs["partialFilterExpression"] = index.partial
        if index.ttl_s is not None:
            kwargs["expireAfterSeconds"] = index.ttl_s
        await database[coll_name].create_index(index.keys, **kwargs)
        changes.append(f"index {coll_name}.{index.name}")
    return changes


async def ensure_collections(db: MongoDatabase) -> list[str]:
    changes: list[str] = []
    database = db.platform_db
    existing = set(await database.list_collection_names())
    for name, collection in SPECS.items():
        changes += await ensure_collection(database, name, collection, existing=existing)
        existing.add(name)
    return changes


async def ensure_ttl(db: MongoDatabase, days: int | None, *, target_suffix: str = "") -> list[str]:
    """Optional retention for high-volume collections (replaces dropping monthly partitions)."""
    if not days:
        return []
    changes = []
    for name, field in EVENT_TTL_COLLECTIONS.items():
        coll_name = f"{name}{target_suffix}" if target_suffix else name
        index = f"{name}_ttl"
        current = {i["name"]: i for i in await (await db.platform_db[coll_name].list_indexes()).to_list()}
        seconds = int(days) * 86400
        if index in current:
            if current[index].get("expireAfterSeconds") != seconds:
                await db.platform_db.command(
                    "collMod", coll_name, index={"name": index, "expireAfterSeconds": seconds}
                )
                changes.append(f"ttl {coll_name} -> {days}d")
            continue
        await db.platform_db[coll_name].create_index([(field, 1)], name=index, expireAfterSeconds=seconds)
        changes.append(f"ttl {coll_name} {days}d")
    return changes


VSH_ROLE = "vsh_app"


async def ensure_service_history(db: MongoDatabase, name: str) -> list[str]:
    """The service-history database: collections, validators, indexes and the ``vsh_app`` role that
    ``ensure_roles`` grants to the hub users (a role on another database can only live in that database)."""
    database = db.platform_client.get_database(name)
    changes = await ensure_schema(database)
    privileges = [{"resource": {"db": name, "collection": c}, "actions": READ_WRITE} for c in schemas()]
    try:
        info = await database.command("rolesInfo", VSH_ROLE)
        if info.get("roles"):
            await database.command("updateRole", VSH_ROLE, privileges=privileges, roles=[])
        else:
            await database.command("createRole", VSH_ROLE, privileges=privileges, roles=[])
            changes.append(f"role {name}.{VSH_ROLE}")
    except OperationFailure as exc:
        if exc.code not in (13, 18):
            raise
        changes.append(f"{name} role skipped (code {exc.code})")
    return changes


async def ensure_roles(
    db: MongoDatabase, users: dict[str, str] | None = None, *, service_history: str | None = None
) -> list[str]:
    """Create/refresh ``hub_app`` and ``hub_platform`` roles; create users when passwords are given.

    Needs a user with ``userAdmin`` on the database (the migrate URL). Skipped when not permitted.
    """
    changes: list[str] = []
    database = db.platform_db
    privileges = role_privileges(db.name)
    extra = [{"role": VSH_ROLE, "db": service_history}] if service_history else []
    try:
        for role in ("hub_app", "hub_platform"):
            info = await database.command("rolesInfo", role)
            if info.get("roles"):
                await database.command("updateRole", role, privileges=privileges, roles=[])
            else:
                await database.command("createRole", role, privileges=privileges, roles=[])
                changes.append(f"role {role}")
        for user, password in (users or {}).items():
            role = "hub_platform" if user == "hub_platform" else "hub_app"
            info = await database.command("usersInfo", user)
            if info.get("users"):
                await database.command("updateUser", user, pwd=password, roles=[role, *extra])
            else:
                await database.command("createUser", user, pwd=password, roles=[role, *extra])
                changes.append(f"user {user}")
    except OperationFailure as exc:
        if exc.code in (13, 18):  # Unauthorized / AuthenticationFailed: not an admin connection
            return [f"roles skipped (code {exc.code})"]
        raise
    return changes


async def migrate(
    db: MongoDatabase,
    *,
    event_ttl_days: int | None = None,
    users: dict[str, str] | None = None,
    service_history: str | None = None,
) -> list[str]:
    changes = await drop_retired_indexes(db)
    changes += await ensure_collections(db)
    changes += await ensure_ttl(db, event_ttl_days)
    if service_history:
        changes += await ensure_service_history(db, service_history)
    changes += await ensure_roles(db, users, service_history=service_history)
    await db.platform_db[MIGRATIONS].update_one(
        {"_id": SCHEMA_VERSION}, {"$setOnInsert": {"applied_at": utcnow()}}, upsert=True
    )
    return changes
