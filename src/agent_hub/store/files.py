"""Tenant-scoped file storage in MongoDB (uploads for workflows, OCR page images).

A file is one ``files`` row plus ``file_chunks`` rows of at most ``CHUNK_BYTES`` each, so files may exceed
the 16 MB BSON document limit. Both collections carry ``expires_at`` with a TTL index, so a file and its
chunks disappear together. Reads go through ``ScopedCollection``: another tenant's file ID resolves to
``None``.
"""

from __future__ import annotations

import hashlib
from dataclasses import dataclass
from datetime import datetime, timedelta
from typing import Any

from agent_hub.common.ids import new_id
from agent_hub.common.time import utcnow
from agent_hub.store.db import MongoDatabase

CHUNK_BYTES = 4 * 1024 * 1024
DEFAULT_TTL_S = 24 * 3600


@dataclass(frozen=True)
class StoredFile:
    id: str
    tenant_id: str
    name: str
    content_type: str
    size: int
    sha256: str
    expires_at: datetime

    def ref(self) -> dict[str, Any]:
        """What a workflow input or tool result carries: never the bytes."""
        return {"file_id": self.id, "name": self.name, "content_type": self.content_type, "size": self.size}

    @classmethod
    def from_doc(cls, doc: dict[str, Any]) -> StoredFile:
        return cls(
            id=doc["id"],
            tenant_id=doc["tenant_id"],
            name=doc["name"],
            content_type=doc["content_type"],
            size=doc["size"],
            sha256=doc["sha256"],
            expires_at=doc["expires_at"],
        )


class FileStore:
    def __init__(self, db: MongoDatabase) -> None:
        self._db = db

    async def put(
        self,
        tenant_id: str,
        name: str,
        content_type: str,
        data: bytes,
        *,
        ttl_s: int = DEFAULT_TTL_S,
        meta: dict[str, Any] | None = None,
    ) -> StoredFile:
        file_id = new_id("fil")
        expires_at = utcnow() + timedelta(seconds=ttl_s)
        tx = self._db.tenant(tenant_id)
        chunks = [data[i : i + CHUNK_BYTES] for i in range(0, len(data), CHUNK_BYTES)] or [b""]
        # Chunks first: a reader only finds the file once every chunk is there.
        await tx.coll("file_chunks").insert_many(
            [
                {"tenant_id": tenant_id, "file_id": file_id, "n": n, "data": chunk, "expires_at": expires_at}
                for n, chunk in enumerate(chunks)
            ]
        )
        doc = await tx.coll("files").insert_one(
            {
                "id": file_id,
                "tenant_id": tenant_id,
                "name": name[:255],
                "content_type": content_type,
                "size": len(data),
                "sha256": hashlib.sha256(data).hexdigest(),
                "chunks": len(chunks),
                "expires_at": expires_at,
                "meta": meta or {},
            }
        )
        return StoredFile.from_doc(doc)

    async def get(self, tenant_id: str, file_id: str) -> StoredFile | None:
        doc = await self._db.tenant(tenant_id).coll("files").find_one({"id": file_id})
        if doc is None or doc["expires_at"] <= utcnow():
            return None
        return StoredFile.from_doc(doc)

    async def read(self, tenant_id: str, file_id: str, *, max_bytes: int | None = None) -> bytes | None:
        """The file's bytes, or ``None`` when it does not exist for this tenant (or has expired)."""
        stored = await self.get(tenant_id, file_id)
        if stored is None:
            return None
        if max_bytes is not None and stored.size > max_bytes:
            raise ValueError(f"file {file_id} is {stored.size} bytes; the limit is {max_bytes}")
        chunks = self._db.tenant(tenant_id).coll("file_chunks")
        docs = await chunks.find({"file_id": file_id}, sort=[("n", 1)])
        data = b"".join(bytes(d["data"]) for d in docs)
        if len(data) != stored.size:
            return None  # partially expired or still being written
        return data

    async def delete(self, tenant_id: str, file_id: str) -> bool:
        tx = self._db.tenant(tenant_id)
        await tx.coll("file_chunks").delete_many({"file_id": file_id})
        return await tx.coll("files").delete_one({"id": file_id}) > 0
