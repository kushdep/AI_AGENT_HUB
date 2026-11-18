"""Knowledge wiring shared by API, ingestion and governed native tools."""

from __future__ import annotations

from typing import Any

from agent_hub.common.crypto import KeyRing
from agent_hub.common.settings import Settings
from agent_hub.knowledge.service import KnowledgeService
from agent_hub.llm.aliases import AliasResolver
from agent_hub.llm.client import LiteLLMModelClient
from agent_hub.llm.keys import KeyCache
from agent_hub.store.db import Database
from agent_hub.store.knowledge import KnowledgeStore
from agent_hub.store.repositories import AgentStore, LlmKeyStore, RunStore, TenantStore
from agent_hub.tenancy.llm_keys import LlmKeyService
from agent_hub.tools.executor.artifacts import DocServiceClient


def build_knowledge(settings: Settings, db: Database, redis: Any, tenant_settings: Any) -> KnowledgeService:
    assert settings.kek
    keys = LlmKeyService(LlmKeyStore(db), TenantStore(db), KeyRing.parse(settings.kek))
    models = LiteLLMModelClient(
        base_url=settings.litellm_base_url,
        aliases=AliasResolver.load(settings.model_aliases_path),
        keys=KeyCache(keys),
        settings=tenant_settings,
    )
    documents = (
        DocServiceClient(settings.doc_service_url, settings.doc_service_api_key)
        if settings.doc_service_url and settings.doc_service_api_key
        else None
    )
    return KnowledgeService(KnowledgeStore(db), AgentStore(db), models, redis, documents, RunStore(db))
