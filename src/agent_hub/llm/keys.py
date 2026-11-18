"""Per (tenant, agent) LiteLLM virtual key lookup for the Model Client (LLD 06 section 3.2)."""

from __future__ import annotations

from typing import Protocol


class KeySource(Protocol):
    async def get_secret(self, tenant_id: str, agent_id: str) -> tuple[str, str]: ...
    def drop_cached(self, tenant_id: str, agent_id: str) -> None: ...


class KeyCache:
    """Thin facade so the Model Client never sees ciphertexts or the key store."""

    def __init__(self, source: KeySource) -> None:
        self._source = source

    async def get(self, tenant_id: str, agent_id: str) -> tuple[str, str]:
        return await self._source.get_secret(tenant_id, agent_id)

    def drop(self, tenant_id: str, agent_id: str) -> None:
        self._source.drop_cached(tenant_id, agent_id)
