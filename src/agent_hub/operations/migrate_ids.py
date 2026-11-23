"""Copy each Hub collection so every document gets an ObjectId ``_id``.

Writers must be stopped. Uses ``HUB_MONGO_MIGRATE_URL`` (owner/admin), not ``hub_platform``.
"""

from __future__ import annotations

from typing import Any

from agent_hub.common.time import utcnow
from agent_hub.store.db import MongoDatabase
from agent_hub.store.knowledge import ensure_vector_index
from agent_hub.store.migrate import MIGRATIONS, ensure_collection, ensure_ttl
from agent_hub.store.schema import SPECS

MARKER_PREFIX = "m003_objectid:"


def _old_make_id(key: tuple[str, ...], doc: dict[str, Any]) -> str:
    """Local copy of the pre-ObjectId natural-key ``_id`` for seeding/tests."""
    if key == ("id",):
        return str(doc["id"])
    return "\x1f".join("" if doc.get(k) is None else str(doc[k]) for k in key)


async def _marker_done(db: MongoDatabase, name: str) -> bool:
    return await db.platform_db[MIGRATIONS].find_one({"_id": f"{MARKER_PREFIX}{name}"}) is not None


async def _mark_done(db: MongoDatabase, name: str, count: int) -> None:
    await db.platform_db[MIGRATIONS].update_one(
        {"_id": f"{MARKER_PREFIX}{name}"},
        {"$set": {"at": utcnow(), "count": count}},
        upsert=True,
    )


async def _has_string_ids(database: Any, name: str) -> bool:
    return await database[name].find_one({"_id": {"$type": "string"}}, projection={"_id": 1}) is not None


async def _copy_collection(db: MongoDatabase, name: str, *, batch: int) -> int:
    database = db.platform_db
    collection = SPECS[name]
    new_name = f"{name}__new"
    old_name = f"{name}__old"

    if new_name in await database.list_collection_names():
        await database.drop_collection(new_name)

    # Validator only first; indexes after the copy (faster, and unique key fails loudly if dupes).
    from agent_hub.store.schema import validator

    rules = validator(collection)
    options: dict[str, Any] = {"validationLevel": "strict", "validationAction": "error"} if rules else {}
    if rules:
        await database.create_collection(new_name, validator=rules, **options)
    else:
        await database.create_collection(new_name)

    source = database[name]
    dest = database[new_name]
    total = 0
    batch_docs: list[dict[str, Any]] = []
    async for doc in source.find({}, sort=[("_id", 1)]):
        doc.pop("_id", None)
        batch_docs.append(doc)
        if len(batch_docs) >= batch:
            await dest.insert_many(batch_docs, ordered=True)
            total += len(batch_docs)
            batch_docs = []
    if batch_docs:
        await dest.insert_many(batch_docs, ordered=True)
        total += len(batch_docs)

    await ensure_collection(database, name, collection, target=new_name)

    src_count = await source.count_documents({})
    dst_count = await dest.count_documents({})
    if src_count != dst_count:
        raise RuntimeError(f"{name}: count mismatch after copy ({src_count} -> {dst_count})")

    if old_name in await database.list_collection_names():
        await database.drop_collection(old_name)
    await database[name].rename(old_name)
    await database[new_name].rename(name)
    return total


async def _recreate_kb_vector_indexes(db: MongoDatabase) -> list[str]:
    """Atlas Search indexes belong to the collection; recreate after kb_chunks rename."""
    import asyncio

    notes: list[str] = []
    if "kb_chunks" not in await db.platform_db.list_collection_names():
        return notes
    dims: set[int] = set()
    if "kb_collections" in await db.platform_db.list_collection_names():
        async for doc in db.platform_db["kb_collections"].find({}, projection={"dimensions": 1}):
            if doc.get("dimensions"):
                dims.add(int(doc["dimensions"]))
    sample = await db.platform_db["kb_chunks"].find_one({})
    if sample:
        for key in sample:
            if key.startswith("vec_"):
                try:
                    dims.add(int(key.removeprefix("vec_")))
                except ValueError:
                    pass
    for dim in sorted(dims):
        try:
            await ensure_vector_index(db, dim)
        except Exception as exc:  # noqa: BLE001 — local mongo may lack search indexes
            notes.append(f"vector index kb_chunks_vec_{dim} skipped ({exc})")
            continue
        notes.append(f"vector index kb_chunks_vec_{dim}")
        collection = db.db["kb_chunks"]
        for _ in range(120):
            try:
                indexes = await (await collection.list_search_indexes()).to_list()
            except Exception:
                break
            match = next((i for i in indexes if i.get("name") == f"kb_chunks_vec_{dim}"), None)
            if match is None:
                break
            if match.get("queryable") is True or str(match.get("status", "")).lower() == "ready":
                break
            if str(match.get("status", "")).lower() in ("failed", "doesnotexist"):
                raise RuntimeError(f"vector index kb_chunks_vec_{dim} failed: {match}")
            await asyncio.sleep(1)
    return notes


async def migrate_ids(
    db: MongoDatabase,
    *,
    collections: list[str] | None = None,
    keep_old: bool = True,
    batch: int = 1000,
    event_ttl_days: int | None = None,
) -> list[str]:
    """Copy each collection so every document gets an ObjectId ``_id``. Writers must be stopped."""
    changes: list[str] = []
    names = list(collections) if collections else list(SPECS)
    # Small collections first; high-volume last.
    priority = {
        "run_events": 90,
        "audit_log": 91,
        "kb_chunks": 92,
        "webhook_deliveries": 93,
        "tool_calls": 94,
    }
    names.sort(key=lambda n: (priority.get(n, 0), n))

    for name in names:
        if name not in SPECS:
            raise ValueError(f"unknown collection {name!r}")
        if await _marker_done(db, name):
            changes.append(f"{name}: skipped (already migrated)")
            continue
        if name not in await db.platform_db.list_collection_names():
            await _mark_done(db, name, 0)
            changes.append(f"{name}: skipped (missing)")
            continue
        if not await _has_string_ids(db.platform_db, name):
            await _mark_done(db, name, await db.platform_db[name].count_documents({}))
            changes.append(f"{name}: skipped (no string _id)")
            continue
        count = await _copy_collection(db, name, batch=batch)
        if name in ("run_events", "webhook_deliveries") and event_ttl_days:
            await ensure_ttl(db, event_ttl_days)
        if name == "kb_chunks":
            changes += await _recreate_kb_vector_indexes(db)
        await _mark_done(db, name, count)
        changes.append(f"{name}: copied {count}")
        if not keep_old:
            old = f"{name}__old"
            if old in await db.platform_db.list_collection_names():
                await db.platform_db.drop_collection(old)
                changes.append(f"dropped {old}")
    return changes


async def drop_old_collections(db: MongoDatabase, *, collections: list[str] | None = None) -> list[str]:
    changes: list[str] = []
    names = list(collections) if collections else list(SPECS)
    existing = set(await db.platform_db.list_collection_names())
    for name in names:
        old = f"{name}__old"
        if old in existing:
            await db.platform_db.drop_collection(old)
            changes.append(f"dropped {old}")
    return changes


__all__ = ["migrate_ids", "drop_old_collections", "_old_make_id"]
