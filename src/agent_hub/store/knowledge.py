"""Knowledge persistence; every operation uses tenant RLS."""

from __future__ import annotations

import json
from typing import Any

from sqlalchemy import text

from agent_hub.common.errors import NotFound
from agent_hub.common.ids import new_id
from agent_hub.store.db import Database


class KnowledgeStore:
    def __init__(self, db: Database) -> None:
        self._db = db

    async def create_collection(
        self, tenant_id: str, name: str, dimensions: int, agent_id: str, alias: str
    ) -> dict[str, Any]:
        async with self._db.tenant_session(tenant_id) as conn:
            row = (
                (
                    await conn.execute(
                        text("""INSERT INTO hub.kb_collections
                (id,tenant_id,name,dimensions,embedding_agent_id,embedding_alias)
                VALUES(:id,:tenant,:name,:dimensions,:agent,:alias) RETURNING *"""),
                        dict(
                            id=new_id("kbc"),
                            tenant=tenant_id,
                            name=name,
                            dimensions=dimensions,
                            agent=agent_id,
                            alias=alias,
                        ),
                    )
                )
                .mappings()
                .one()
            )
        return dict(row)

    async def collection(self, tenant_id: str, id_: str) -> dict[str, Any]:
        async with self._db.tenant_session(tenant_id) as conn:
            row = (
                (await conn.execute(text("SELECT * FROM hub.kb_collections WHERE id=:id"), {"id": id_}))
                .mappings()
                .first()
            )
        if row is None:
            raise NotFound("collection", id_)
        return dict(row)

    async def document(self, tenant_id: str, id_: str) -> dict[str, Any]:
        async with self._db.tenant_session(tenant_id) as conn:
            row = (
                (await conn.execute(text("SELECT * FROM hub.kb_documents WHERE id=:id"), {"id": id_}))
                .mappings()
                .first()
            )
        if row is None:
            raise NotFound("document", id_)
        return dict(row)

    async def create_document(
        self, tenant_id: str, collection_id: str, name: str, doc_id: str, content_type: str
    ) -> dict[str, Any]:
        await self.collection(tenant_id, collection_id)
        async with self._db.tenant_session(tenant_id) as conn:
            row = (
                (
                    await conn.execute(
                        text("""INSERT INTO hub.kb_documents
              (id,tenant_id,collection_id,name,doc_id,content_type)
              VALUES(:id,:tenant,:collection,:name,:doc,:content_type) RETURNING *"""),
                        dict(
                            id=new_id("kbd"),
                            tenant=tenant_id,
                            collection=collection_id,
                            name=name,
                            doc=doc_id,
                            content_type=content_type,
                        ),
                    )
                )
                .mappings()
                .one()
            )
        return dict(row)

    async def reindex(self, tenant_id: str, id_: str) -> dict[str, Any]:
        async with self._db.tenant_session(tenant_id) as conn:
            row = (
                (
                    await conn.execute(
                        text("""UPDATE hub.kb_documents SET generation=generation+1,
              status='queued',error=NULL,updated_at=now() WHERE id=:id AND status<>'deleted' RETURNING *"""),
                        {"id": id_},
                    )
                )
                .mappings()
                .first()
            )
        if row is None:
            raise NotFound("document", id_)
        return dict(row)

    async def replace_chunks(
        self, tenant_id: str, document_id: str, generation: int, chunks: list[dict[str, Any]]
    ) -> bool:
        async with self._db.tenant_session(tenant_id) as conn:
            row = (
                await conn.execute(
                    text("""SELECT * FROM hub.kb_documents WHERE id=:id
                AND generation=:gen AND status NOT IN ('deleted','ready') FOR UPDATE"""),
                    {"id": document_id, "gen": generation},
                )
            ).first()
            if row is None:
                return False
            await conn.execute(text("DELETE FROM hub.kb_chunks WHERE document_id=:id"), {"id": document_id})
            for i, chunk in enumerate(chunks):
                await conn.execute(
                    text("""INSERT INTO hub.kb_chunks
                  (id,tenant_id,document_id,generation,ordinal,content,embedding,source)
                  VALUES(:id,:tenant,:doc,:gen,:ordinal,:content,
                         CAST(:vector AS public.vector),CAST(:source AS jsonb))"""),
                    dict(
                        id=new_id("kch"),
                        tenant=tenant_id,
                        doc=document_id,
                        gen=generation,
                        ordinal=i,
                        content=chunk["content"],
                        vector=json.dumps(chunk["embedding"]),
                        source=json.dumps(chunk.get("source", {})),
                    ),
                )
            await conn.execute(
                text("UPDATE hub.kb_documents SET status='ready',error=NULL,updated_at=now() WHERE id=:id"),
                {"id": document_id},
            )
        return True

    async def fail(self, tenant_id: str, id_: str, generation: int, error: str) -> None:
        async with self._db.tenant_session(tenant_id) as conn:
            await conn.execute(
                text("""UPDATE hub.kb_documents SET status='failed',error=:error,
                updated_at=now() WHERE id=:id AND generation=:gen AND status NOT IN ('ready','deleted')"""),
                {"id": id_, "gen": generation, "error": error[:200]},
            )

    async def delete(self, tenant_id: str, id_: str) -> dict[str, Any]:
        async with self._db.tenant_session(tenant_id) as conn:
            row = (
                (
                    await conn.execute(
                        text("""UPDATE hub.kb_documents SET status='deleted',
                generation=generation+1,updated_at=now() WHERE id=:id RETURNING *"""),
                        {"id": id_},
                    )
                )
                .mappings()
                .first()
            )
            if row is None:
                raise NotFound("document", id_)
            await conn.execute(text("DELETE FROM hub.kb_chunks WHERE document_id=:id"), {"id": id_})
        return dict(row)

    async def search(self, tenant_id: str, collection_id: str, vector: list[float], limit: int) -> list[dict]:
        async with self._db.tenant_session(tenant_id) as conn:
            rows = (
                (
                    await conn.execute(
                        text("""SELECT c.id AS chunk_id,c.document_id,c.content,c.source,
                d.name,1-(c.embedding OPERATOR(public.<=>) CAST(:vector AS public.vector)) AS score
                FROM hub.kb_chunks c JOIN hub.kb_documents d ON d.id=c.document_id AND d.tenant_id=c.tenant_id
                WHERE c.tenant_id=:tenant AND d.collection_id=:collection AND d.status='ready'
                  AND c.generation=d.generation
                ORDER BY c.embedding OPERATOR(public.<=>) CAST(:vector AS public.vector),c.id
                LIMIT :limit"""),
                        dict(
                            tenant=tenant_id, collection=collection_id, vector=json.dumps(vector), limit=limit
                        ),
                    )
                )
                .mappings()
                .all()
            )
        return [dict(r) for r in rows]

    async def pending(self, tenant_id: str) -> list[dict[str, Any]]:
        async with self._db.tenant_session(tenant_id) as conn:
            rows = (
                (await conn.execute(text("SELECT * FROM hub.kb_documents WHERE status='queued' LIMIT 100")))
                .mappings()
                .all()
            )
        return [dict(r) for r in rows]

    async def pending_jobs(self) -> list[dict[str, Any]]:
        async with self._db.app_session() as conn:
            rows = (
                (await conn.execute(text("SELECT * FROM hub.hub_find_pending_ingestion()"))).mappings().all()
            )
        return [dict(r) for r in rows]
