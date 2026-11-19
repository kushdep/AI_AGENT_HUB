"""MongoDB version of ``agent_hub.store.knowledge`` with ``$vectorSearch`` instead of pgvector.

pgvector columns accept any dimension; a MongoDB vector index fixes ``numDimensions``. Chunks therefore
store their embedding under ``vec_<dimensions>`` with one vector index per dimension size in use
(``kb_chunks_vec_<dimensions>``), created when a collection with a new size is created.

Postgres hides stale chunks by joining on the document's status and generation. Here chunks carry
``collection_id`` and a ``ready`` flag maintained in the same transactions, and both are filter fields
of the vector index, so the search needs no join.
"""

from __future__ import annotations

from datetime import timedelta
from typing import Any

from pymongo.errors import OperationFailure

from agent_hub.common.errors import DependencyUnavailable, NotFound
from agent_hub.common.ids import new_id
from agent_hub.common.time import utcnow
from agent_hub.store.mongo.db import MongoDatabase, MongoTx, row, rows


def vector_field(dimensions: int) -> str:
    return f"vec_{int(dimensions)}"


def vector_index(dimensions: int) -> str:
    return f"kb_chunks_vec_{int(dimensions)}"


async def ensure_vector_index(db: MongoDatabase, dimensions: int) -> None:
    """Create the cosine vector index for one dimension size (idempotent; built asynchronously)."""
    from pymongo.errors import OperationFailure
    from pymongo.operations import SearchIndexModel

    collection = db.db["kb_chunks"]
    name = vector_index(dimensions)
    existing = await (await collection.list_search_indexes(name)).to_list()
    if existing:
        return
    model = SearchIndexModel(
        name=name,
        type="vectorSearch",
        definition={
            "fields": [
                {
                    "type": "vector",
                    "path": vector_field(dimensions),
                    "numDimensions": int(dimensions),
                    "similarity": "cosine",
                },
                {"type": "filter", "path": "tenant_id"},
                {"type": "filter", "path": "collection_id"},
                {"type": "filter", "path": "ready"},
            ]
        },
    )
    try:
        await collection.create_search_index(model)
    except OperationFailure as exc:
        raise DependencyUnavailable("MongoDB vector search is not available on this deployment.") from exc


class KnowledgeStore:
    def __init__(self, db: MongoDatabase) -> None:
        self._db = db

    async def create_collection(
        self, tenant_id: str, name: str, dimensions: int, agent_id: str, alias: str
    ) -> dict[str, Any]:
        await ensure_vector_index(self._db, dimensions)
        doc = (
            await self._db.tenant(tenant_id)
            .coll("kb_collections")
            .insert_one(
                {
                    "id": new_id("kbc"),
                    "tenant_id": tenant_id,
                    "name": name,
                    "dimensions": dimensions,
                    "embedding_agent_id": agent_id,
                    "embedding_alias": alias,
                }
            )
        )
        return row(doc) or {}

    async def collection(self, tenant_id: str, id_: str) -> dict[str, Any]:
        doc = await self._db.tenant(tenant_id).coll("kb_collections").find_one({"id": id_})
        if doc is None:
            raise NotFound("collection", id_)
        return row(doc) or {}

    async def document(self, tenant_id: str, id_: str) -> dict[str, Any]:
        doc = await self._db.tenant(tenant_id).coll("kb_documents").find_one({"id": id_})
        if doc is None:
            raise NotFound("document", id_)
        return row(doc) or {}

    async def create_document(
        self, tenant_id: str, collection_id: str, name: str, doc_id: str, content_type: str
    ) -> dict[str, Any]:
        await self.collection(tenant_id, collection_id)
        doc = (
            await self._db.tenant(tenant_id)
            .coll("kb_documents")
            .insert_one(
                {
                    "id": new_id("kbd"),
                    "tenant_id": tenant_id,
                    "collection_id": collection_id,
                    "name": name,
                    "doc_id": doc_id,
                    "content_type": content_type,
                }
            )
        )
        return row(doc) or {}

    async def reindex(self, tenant_id: str, id_: str) -> dict[str, Any]:
        async def work(tx: MongoTx) -> dict[str, Any] | None:
            doc = await tx.coll("kb_documents").find_one_and_update(
                {"id": id_, "status": {"$ne": "deleted"}},
                {"$inc": {"generation": 1}, "$set": {"status": "queued", "error": None}},
            )
            if doc is not None:
                await tx.coll("kb_chunks").update_many({"document_id": id_}, {"$set": {"ready": False}})
            return row(doc)

        result = await self._db.run_tx(tenant_id, work)
        if result is None:
            raise NotFound("document", id_)
        return result

    async def replace_chunks(
        self, tenant_id: str, document_id: str, generation: int, chunks: list[dict[str, Any]]
    ) -> bool:
        async def work(tx: MongoTx) -> bool:
            documents = tx.coll("kb_documents")
            doc = await documents.find_one_and_update(
                {"id": document_id, "generation": generation, "status": {"$nin": ["deleted", "ready"]}},
                {"$inc": {"ingest_lock": 1}},
            )
            if doc is None:
                return False
            collection = await tx.coll("kb_collections").find_one({"id": doc["collection_id"]})
            if collection is None:
                raise NotFound("collection", doc["collection_id"])
            field = vector_field(collection["dimensions"])
            await tx.coll("kb_chunks").delete_many({"document_id": document_id})
            await tx.coll("kb_chunks").insert_many(
                [
                    {
                        "id": new_id("kch"),
                        "tenant_id": tenant_id,
                        "document_id": document_id,
                        "collection_id": doc["collection_id"],
                        "generation": generation,
                        "ordinal": i,
                        "content": chunk["content"],
                        field: [float(x) for x in chunk["embedding"]],
                        "dimensions": int(collection["dimensions"]),
                        "source": chunk.get("source", {}),
                        "ready": True,
                    }
                    for i, chunk in enumerate(chunks)
                ]
            )
            await documents.update_one({"id": document_id}, {"$set": {"status": "ready", "error": None}})
            return True

        return await self._db.run_tx(tenant_id, work)

    async def fail(self, tenant_id: str, id_: str, generation: int, error: str) -> None:
        await (
            self._db.tenant(tenant_id)
            .coll("kb_documents")
            .update_one(
                {"id": id_, "generation": generation, "status": {"$nin": ["ready", "deleted"]}},
                {"$set": {"status": "failed", "error": error[:200]}},
            )
        )

    async def delete(self, tenant_id: str, id_: str) -> dict[str, Any]:
        async def work(tx: MongoTx) -> dict[str, Any] | None:
            doc = await tx.coll("kb_documents").find_one_and_update(
                {"id": id_}, {"$set": {"status": "deleted"}, "$inc": {"generation": 1}}
            )
            if doc is not None:
                await tx.coll("kb_chunks").delete_many({"document_id": id_})
            return row(doc)

        result = await self._db.run_tx(tenant_id, work)
        if result is None:
            raise NotFound("document", id_)
        return result

    async def search(self, tenant_id: str, collection_id: str, vector: list[float], limit: int) -> list[dict]:
        tx = self._db.tenant(tenant_id)
        collection = await tx.coll("kb_collections").find_one({"id": collection_id})
        if collection is None:
            return []
        try:
            hits = await tx.coll("kb_chunks").vector_search(
                index=vector_index(collection["dimensions"]),
                path=vector_field(collection["dimensions"]),
                vector=vector,
                limit=limit,
                filter_={"collection_id": collection_id, "ready": True},
                project={
                    "_id": 0,
                    "chunk_id": "$id",
                    "document_id": 1,
                    "content": 1,
                    "source": 1,
                    "generation": 1,
                    "score": {"$meta": "vectorSearchScore"},
                },
            )
        except OperationFailure as exc:
            # A vector index for a new dimension size builds asynchronously; until it is queryable
            # nothing has been indexed for it, which is the same answer as "no matches".
            if "not initialized" in str(exc) or "INITIAL_SYNC" in str(exc):
                return []
            raise
        if not hits:
            return []
        documents = {
            d["id"]: d
            for d in await tx.coll("kb_documents").find(
                {"id": {"$in": list({h["document_id"] for h in hits})}, "status": "ready"}
            )
        }
        results = []
        for hit in hits:
            document = documents.get(hit["document_id"])
            if document is None or document["generation"] != hit["generation"]:
                continue
            results.append(
                {
                    "chunk_id": hit["chunk_id"],
                    "document_id": hit["document_id"],
                    "content": hit["content"],
                    "source": hit.get("source", {}),
                    "name": document["name"],
                    # vectorSearchScore for cosine is (1 + cos) / 2; pgvector returned 1 - distance = cos.
                    "score": 2 * float(hit["score"]) - 1,
                }
            )
        return results

    async def pending(self, tenant_id: str) -> list[dict[str, Any]]:
        docs = await self._db.tenant(tenant_id).coll("kb_documents").find({"status": "queued"}, limit=100)
        return rows(docs)

    async def pending_jobs(self) -> list[dict[str, Any]]:
        docs = (
            await self._db.system()
            .coll("kb_documents")
            .find(
                {"status": "queued", "updated_at": {"$lt": utcnow() - timedelta(seconds=60)}},
                sort=[("updated_at", 1)],
                limit=100,
                projection={"tenant_id": 1, "id": 1, "generation": 1, "_id": 0},
            )
        )
        return [dict(d) for d in docs]


__all__ = ["KnowledgeStore", "ensure_vector_index", "vector_field", "vector_index"]
