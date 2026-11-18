"""AMS tenant id to internal tenant, behind an LRU (LLD 01 section 4.5)."""

from __future__ import annotations

from dataclasses import dataclass
from typing import Literal, Protocol

from agent_hub.common.cache import TTLCache
from agent_hub.common.errors import TenantNotProvisioned
from agent_hub.observability.metrics import tenant_resolve_cache_hits_total
from agent_hub.store.records import TenantRecord


@dataclass(frozen=True)
class TenantRef:
    tenant_id: str
    status: Literal["provisioning", "active", "suspended", "deleted"]


class TenantLookup(Protocol):
    async def get_by_external_ref(self, external_ref: str) -> TenantRecord | None: ...


class TenantResolver(Protocol):
    async def resolve(self, external_id: str) -> TenantRef: ...


class CachedTenantResolver:
    def __init__(self, store: TenantLookup, *, ttl_s: float = 60, maxsize: int = 10_000) -> None:
        self._store = store
        self._cache: TTLCache[str, TenantRef] = TTLCache(maxsize, ttl_s)

    async def resolve(self, external_id: str) -> TenantRef:
        cached = self._cache.get(external_id)
        if cached is not None:
            tenant_resolve_cache_hits_total.inc()
            return cached
        record = await self._store.get_by_external_ref(external_id)
        if record is None or record.status in ("provisioning", "deleted"):
            raise TenantNotProvisioned("Tenant is not provisioned.")
        ref = TenantRef(tenant_id=record.id, status=record.status)  # type: ignore[arg-type]
        self._cache.put(external_id, ref)
        return ref

    def invalidate(self, external_id: str | None = None) -> None:
        if external_id is None:
            self._cache.clear()
        else:
            self._cache.pop(external_id)
