"""Private source files, bounded ingestion, validated embeddings and citations."""

from __future__ import annotations

import math
from typing import Any

from agent_hub.common.errors import HubError, NotFound, StorageUnavailable
from agent_hub.common.specs import AgentSpec
from agent_hub.context.engine import encoding
from agent_hub.llm.budget import BudgetedModels
from agent_hub.llm.client import ModelCallCtx, ModelClient
from agent_hub.observability.logging import get_logger, hash_user_id
from agent_hub.store.knowledge import KnowledgeStore
from agent_hub.store.repositories import AgentStore, RunStore
from agent_hub.tools.executor.artifacts import DocServiceClient

log = get_logger(__name__)

INGEST_STREAM = "hub:ingest"
MAX_DOCUMENT_BYTES = 2 * 1024 * 1024


def chunk_text(content: str, size: int = 512, overlap: int = 64) -> list[str]:
    if not 0 <= overlap < size:
        raise ValueError("overlap must be smaller than chunk size")
    tokenizer = encoding()
    tokens = tokenizer.encode(content, disallowed_special=())
    if len(tokens) > 200000:
        raise HubError("Document exceeds the ingestion token limit.", code="DOCUMENT_TOO_LARGE")
    _, offsets = tokenizer.decode_with_offsets(tokens)
    offsets.append(len(content))
    return [
        content[offsets[i] : offsets[min(i + size, len(tokens))]]
        for i in range(0, len(tokens), size - overlap)
    ]


def validate_vectors(vectors: Any, count: int, dimensions: int) -> list[list[float]]:
    if (
        not isinstance(vectors, list)
        or len(vectors) != count
        or any(
            not isinstance(v, list)
            or len(v) != dimensions
            or any(not isinstance(n, (int, float)) or isinstance(n, bool) or not math.isfinite(n) for n in v)
            or not any(n != 0 for n in v)
            for v in vectors
        )
    ):
        raise HubError("Embedding gateway returned invalid vectors.", code="EMBEDDING_INVALID")
    return [[float(n) for n in v] for v in vectors]


class KnowledgeService:
    def __init__(
        self,
        store: KnowledgeStore,
        agents: AgentStore,
        models: ModelClient,
        redis: Any,
        documents: DocServiceClient | None,
        runs: RunStore | None = None,
    ) -> None:
        self.store, self.agents, self.models = store, agents, models
        self.redis, self.documents = redis, documents
        self.runs = runs

    async def model_context(
        self, tenant: str, agent_id: str, user: str, run_id: str | None = None
    ) -> ModelCallCtx:
        agent = await self.agents.get_enabled(tenant, agent_id)
        if agent is None:
            raise NotFound("agent", agent_id)
        return ModelCallCtx(
            tenant_id=tenant,
            agent_id=agent_id,
            run_id=run_id,
            request_id=None,
            user_id_hash=hash_user_id(user),
            trace_id=None,
            spec=AgentSpec.parse(agent.spec),
        )

    async def upload(self, tenant: str, collection_id: str, name: str, content: str) -> dict[str, Any]:
        await self.store.collection(tenant, collection_id)
        if self.documents is None:
            raise StorageUnavailable("Document service is not configured.")
        data = content.encode("utf-8")
        if not data or len(data) > MAX_DOCUMENT_BYTES:
            raise HubError("Document must contain 1 byte to 2 MiB of UTF-8 text.", code="DOCUMENT_TOO_LARGE")
        receipt = await self.documents.upload(name, data, "text/plain", category="agent_hub_knowledge")
        doc_id = receipt.get("id")
        if (
            not isinstance(doc_id, str)
            or not doc_id
            or receipt.get("visibility") != "private"
            or receipt.get("category") != "agent_hub_knowledge"
            or receipt.get("size_bytes") != len(data)
        ):
            raise StorageUnavailable("Invalid private document-service receipt.")
        try:
            document = await self.store.create_document(tenant, collection_id, name, doc_id, "text/plain")
        except BaseException:
            await self.documents.delete(doc_id)
            raise
        try:
            await self.enqueue(tenant, document)
        except Exception:
            log.warning("knowledge_enqueue_failed", document_id=document["id"], exc_info=True)
        return document

    async def enqueue(self, tenant: str, document: dict[str, Any]) -> None:
        await self.redis.xadd(
            INGEST_STREAM,
            {"tenant_id": tenant, "document_id": document["id"], "generation": str(document["generation"])},
            maxlen=1000000,
            approximate=True,
        )

    async def ingest(self, tenant: str, id_: str, generation: int) -> None:
        document = await self.store.document(tenant, id_)
        if document["generation"] != generation or document["status"] in ("ready", "deleted"):
            return
        if self.documents is None:
            raise StorageUnavailable("Document service is not configured.")
        collection = await self.store.collection(tenant, document["collection_id"])
        ctx = await self.model_context(tenant, collection["embedding_agent_id"], "knowledge-ingestor")
        url = await self.documents.signed_url(document["doc_id"])
        content = (await self.documents.download(url, max_bytes=MAX_DOCUMENT_BYTES)).decode("utf-8")
        chunks = chunk_text(content)
        if not chunks:
            raise HubError("Document has no searchable text.", code="DOCUMENT_EMPTY")
        indexed = []
        for offset in range(0, len(chunks), 32):
            batch = chunks[offset : offset + 32]
            vectors, _ = await self.models.embed(ctx, collection["embedding_alias"], batch)
            vectors = validate_vectors(vectors, len(batch), collection["dimensions"])
            indexed += [
                {"content": text, "embedding": vector, "source": {"name": document["name"]}}
                for text, vector in zip(batch, vectors, strict=True)
            ]
        await self.store.replace_chunks(tenant, id_, generation, indexed)

    async def search(
        self,
        tenant: str,
        user: str,
        collection_id: str,
        query: str,
        limit: int = 5,
        agent_id: str | None = None,
        run_id: str | None = None,
    ) -> dict[str, Any]:
        if not query.strip() or len(query) > 8000 or not 1 <= limit <= 10:
            raise HubError("Invalid retrieval query or limit.", code="INVALID_ARGUMENTS")
        collection = await self.store.collection(tenant, collection_id)
        ctx = await self.model_context(tenant, agent_id or collection["embedding_agent_id"], user, run_id)
        if agent_id:
            spec = ctx.spec
            if (
                spec
                and spec.spec.knowledge
                and spec.spec.knowledge.collections is not None
                and collection_id not in spec.spec.knowledge.collections
            ):
                raise NotFound("collection", collection_id)
        models = self.models
        if run_id and self.runs:
            runs = self.runs

            async def allowance() -> tuple[int, float]:
                return await runs.allowance(tenant, run_id)

            async def record(usage: dict[str, Any]) -> None:
                await runs.add_usage(tenant, run_id, usage)

            models = BudgetedModels(self.models, usage={}, allowance=allowance, record=record)
        vectors, _ = await models.embed(ctx, collection["embedding_alias"], [query])
        vector = validate_vectors(vectors, 1, collection["dimensions"])[0]
        rows = await self.store.search(tenant, collection_id, vector, limit)
        for row in rows:
            row["citation"] = f"[kb:{row['document_id']}:{row['chunk_id']}]"
        return {"results": rows, "collection_id": collection_id}

    async def delete(self, tenant: str, id_: str) -> None:
        row = await self.store.delete(tenant, id_)
        if self.documents:
            await self.documents.delete(row["doc_id"])
