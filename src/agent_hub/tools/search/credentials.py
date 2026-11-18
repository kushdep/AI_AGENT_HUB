"""Resolve search credentials through ``ctx.credentials`` (LLD 19 section 7.1)."""

from __future__ import annotations

from typing import Any

from agent_hub.tools.context import ToolExecContext
from agent_hub.tools.search.config import SearchConfig
from agent_hub.tools.search.contracts import ProviderConfig


class SearchCredentials:
    def __init__(self, ctx: ToolExecContext, config: SearchConfig) -> None:
        self._ctx = ctx
        self._config = config

    def provider_settings(self, provider_id: str) -> ProviderConfig | None:
        return self._config.providers.get(provider_id)

    def describe_configured(self, provider_id: str) -> bool:
        settings = self._config.providers.get(provider_id)
        if settings is None:
            return False
        if provider_id == "searxng":
            return bool(settings.base_url)
        if provider_id == "duckduckgo":
            return True
        ref = settings.credential_ref
        if ref is None:
            return False
        resolver = self._ctx.credentials
        if resolver is None:
            return False
        return resolver.describe(ref) is not None

    async def resolve(self, provider_id: str) -> dict[str, Any] | None:
        settings = self._config.providers.get(provider_id)
        if settings is None:
            return None
        if provider_id in {"duckduckgo"}:
            return {}
        if provider_id == "searxng":
            if not settings.base_url:
                return None
            return {"base_url": settings.base_url}
        ref = settings.credential_ref
        if ref is None:
            return None
        resolver = self._ctx.credentials
        if resolver is None:
            return None
        if resolver.describe(ref) is None:
            return None
        return await resolver.get(ref)
