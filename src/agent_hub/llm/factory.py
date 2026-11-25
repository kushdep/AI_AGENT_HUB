"""Builds the Model Client for ``HUB_LLM_BACKEND``: LiteLLM (default) or one direct OpenAI-compatible URL."""

from __future__ import annotations

from agent_hub.common.settings import Settings
from agent_hub.llm.aliases import AliasResolver
from agent_hub.llm.client import (
    DirectModelClient,
    LiteLLMModelClient,
    OpenAICompatibleModelClient,
    SettingsProvider,
)
from agent_hub.llm.keys import KeyCache, KeySource


def build_model_client(
    settings: Settings, tenant_settings: SettingsProvider, *, keys: KeySource
) -> OpenAICompatibleModelClient:
    """``keys`` supplies the per-agent LiteLLM keys; the direct backend never reads it."""
    if settings.llm_backend == "direct" and not settings.llm_base_url:
        raise RuntimeError("HUB_LLM_BASE_URL is required when HUB_LLM_BACKEND=direct")
    aliases = AliasResolver.load(settings.model_aliases_path)
    if settings.llm_backend == "direct":
        assert settings.llm_base_url
        return DirectModelClient(
            base_url=settings.llm_base_url,
            api_key=settings.llm_api_key,
            aliases=aliases,
            settings=tenant_settings,
            read_timeout_s=settings.llm_read_timeout_s,
            stream_idle_timeout_s=settings.llm_stream_idle_timeout_s,
        )
    return LiteLLMModelClient(
        base_url=settings.litellm_base_url,
        aliases=aliases,
        keys=KeyCache(keys),
        settings=tenant_settings,
        read_timeout_s=settings.llm_read_timeout_s,
        stream_idle_timeout_s=settings.llm_stream_idle_timeout_s,
    )
