"""Knowledge wiring shared by API, ingestion and governed native tools."""

from __future__ import annotations

from typing import Any

from agent_hub.common.crypto import KeyRing
from agent_hub.common.settings import Settings
from agent_hub.knowledge.service import KnowledgeService
from agent_hub.llm.factory import build_model_client
from agent_hub.store.backend import store_classes
from agent_hub.tenancy.llm_keys import LlmKeyService
from agent_hub.tools.executor.artifacts import DocServiceClient


def build_knowledge(settings: Settings, db: Any, redis: Any, tenant_settings: Any) -> KnowledgeService:
    """Also owns the api process's Model Client, which workflow ``llm:`` steps share."""
    assert settings.kek
    S = store_classes(db)
    keys = LlmKeyService(
        S.LlmKeyStore(db),
        S.TenantStore(db),
        KeyRing.parse(settings.kek),
        cache_ttl_s=settings.llm_key_cache_ttl_s,
    )
    models = build_model_client(settings, tenant_settings, keys=keys)
    documents = (
        DocServiceClient(settings.doc_service_url, settings.doc_service_api_key)
        if settings.doc_service_url and settings.doc_service_api_key
        else None
    )
    return KnowledgeService(S.KnowledgeStore(db), S.AgentStore(db), models, redis, documents, S.RunStore(db))
