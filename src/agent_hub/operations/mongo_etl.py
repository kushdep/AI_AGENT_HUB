"""Postgres -> MongoDB copy for the cutover (``agent-hub migrate-to-mongo``).

Reads every ``hub`` table through the platform role (BYPASSRLS) and upserts each row by ``_id``, so the
copy is idempotent and can be re-run or resumed. LangGraph checkpoints are not copied: drain waiting
runs before cutover (see the runbook in docs/implementation/nosql-migration-plan.md).
"""

from __future__ import annotations

import json
from collections.abc import AsyncIterator
from typing import Any

from pymongo import ReplaceOne
from sqlalchemy import func, select, text

from agent_hub.store import tables as core
from agent_hub.store.extensions import TABLES as extension_tables
from agent_hub.store.mongo.db import MongoDatabase, clean
from agent_hub.store.mongo.knowledge import ensure_vector_index, vector_field
from agent_hub.store.mongo.schema import ACTIVE_SESSION_STATUSES, SPECS, make_id

BATCH = 500
CHUNKS_SQL = text(
    """SELECT c.id, c.tenant_id, c.document_id, c.generation, c.ordinal, c.content, c.source,
              c.embedding::text AS embedding_text, d.collection_id, d.status AS doc_status,
              d.generation AS doc_generation, k.dimensions
       FROM hub.kb_chunks c
       JOIN hub.kb_documents d ON d.id = c.document_id AND d.tenant_id = c.tenant_id
       JOIN hub.kb_collections k ON k.id = d.collection_id AND k.tenant_id = d.tenant_id
       ORDER BY c.id"""
)


def tables() -> dict[str, Any]:
    found = {table.name: table for table in core.metadata.sorted_tables if table.name != "kb_chunks"}
    found.update(extension_tables)
    return found


def to_document(name: str, values: dict[str, Any]) -> dict[str, Any]:
    doc = clean(values)
    if name == "audit_log" and doc.get("occurred_at") is not None:
        # The chain hash covers microseconds; MongoDB dates keep milliseconds. Keep the exact value.
        doc["occurred_at_us"] = doc["occurred_at"].isoformat(timespec="microseconds")
    if name == "runs" and doc.get("session_id") and doc.get("status") in ACTIVE_SESSION_STATUSES:
        doc["active_session"] = doc["session_id"]
    doc["_id"] = make_id(SPECS[name], doc)
    return doc


def chunk_document(values: dict[str, Any]) -> dict[str, Any]:
    dims = int(values["dimensions"])
    return {
        "_id": values["id"],
        "id": values["id"],
        "tenant_id": values["tenant_id"],
        "document_id": values["document_id"],
        "collection_id": values["collection_id"],
        "generation": values["generation"],
        "ordinal": values["ordinal"],
        "content": values["content"],
        "source": clean(values["source"] or {}),
        "dimensions": dims,
        vector_field(dims): [float(x) for x in json.loads(values["embedding_text"])],
        "ready": values["doc_status"] == "ready" and values["generation"] == values["doc_generation"],
    }


async def _stream(pg: Any, statement: Any) -> AsyncIterator[list[dict[str, Any]]]:
    async with pg.platform_engine.connect() as conn:
        result = await conn.stream(statement)
        async for partition in result.mappings().partitions(BATCH):
            yield [dict(r) for r in partition]


async def copy_all(pg: Any, mongo: MongoDatabase, *, only: set[str] | None = None) -> dict[str, int]:
    """Copy every table (or ``only``); returns documents written per collection."""
    written: dict[str, int] = {}
    target = mongo.platform_db
    for name, table in tables().items():
        if only and name not in only:
            continue
        count = 0
        async for batch in _stream(pg, select(table)):
            operations = [
                ReplaceOne({"_id": d["_id"]}, d, upsert=True) for d in (to_document(name, r) for r in batch)
            ]
            if operations:
                await target[name].bulk_write(operations, ordered=False)
            count += len(operations)
        written[name] = count
    if not only or "kb_chunks" in only:
        count, dims_seen = 0, set()
        async for batch in _stream(pg, CHUNKS_SQL):
            docs = [chunk_document(r) for r in batch]
            for doc in docs:
                if doc["dimensions"] not in dims_seen:
                    dims_seen.add(doc["dimensions"])
                    await ensure_vector_index(mongo, doc["dimensions"])
            await target["kb_chunks"].bulk_write(
                [ReplaceOne({"_id": d["_id"]}, d, upsert=True) for d in docs], ordered=False
            )
            count += len(docs)
        written["kb_chunks"] = count
    return written


async def compare_counts(pg: Any, mongo: MongoDatabase) -> list[dict[str, Any]]:
    """Per collection and tenant: Postgres rows vs MongoDB documents. Empty list means they match."""
    mismatches: list[dict[str, Any]] = []
    all_tables = tables()
    all_tables["kb_chunks"] = core.kb_chunks
    for name, table in all_tables.items():
        tenant_col = table.c.get("tenant_id")
        async with pg.platform_engine.connect() as conn:
            if tenant_col is None:
                pg_counts = {
                    None: int((await conn.execute(select(func.count()).select_from(table))).scalar_one())
                }
            else:
                result = await conn.execute(select(tenant_col, func.count()).group_by(tenant_col))
                pg_counts = {r[0]: int(r[1]) for r in result.all()}
        group_key = "$tenant_id" if tenant_col is not None else None
        cursor = await mongo.platform_db[name].aggregate([{"$group": {"_id": group_key, "n": {"$sum": 1}}}])
        mongo_counts = {d["_id"]: int(d["n"]) for d in await cursor.to_list()}
        for tenant in set(pg_counts) | set(mongo_counts):
            if pg_counts.get(tenant, 0) != mongo_counts.get(tenant, 0):
                mismatches.append(
                    {
                        "collection": name,
                        "tenant_id": tenant,
                        "postgres": pg_counts.get(tenant, 0),
                        "mongo": mongo_counts.get(tenant, 0),
                    }
                )
    return mismatches
