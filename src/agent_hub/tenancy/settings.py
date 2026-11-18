"""Tenant settings read path with a 30 s cache and Redis invalidation (LLD 00 section 10)."""

from __future__ import annotations

import asyncio
from typing import Any, Protocol

from pydantic import ValidationError as PydanticValidationError
from redis.asyncio import Redis

from agent_hub.common.cache import TTLCache
from agent_hub.common.errors import ValidationError
from agent_hub.common.specs import TenantSettings, pydantic_errors
from agent_hub.observability.logging import get_logger

INVALIDATE_CHANNEL = "hub:config:invalidate"

log = get_logger(__name__)


class SettingsRepo(Protocol):
    async def get(self, tenant_id: str) -> tuple[dict[str, Any], int] | None: ...
    async def put(self, tenant_id: str, settings: dict[str, Any], actor: str) -> int: ...


def validate_settings(data: dict[str, Any]) -> TenantSettings:
    try:
        return TenantSettings.model_validate(data)
    except PydanticValidationError as exc:
        raise ValidationError(
            "Tenant settings are invalid.", details={"errors": pydantic_errors(exc)}
        ) from exc


class TenantSettingsService:
    def __init__(self, repo: SettingsRepo, redis: Redis | None = None, *, ttl_s: float = 30) -> None:
        self._repo = repo
        self._redis = redis
        self._cache: TTLCache[str, tuple[TenantSettings, int]] = TTLCache(10_000, ttl_s)

    async def get(self, tenant_id: str) -> TenantSettings:
        return (await self.get_versioned(tenant_id))[0]

    async def get_versioned(self, tenant_id: str) -> tuple[TenantSettings, int]:
        """Settings plus their stored version (0 when never written); the tool cache keys on it."""
        cached = self._cache.get(tenant_id)
        if cached is not None:
            return cached
        row = await self._repo.get(tenant_id)
        # Stored jsonb is merged with defaults at read time (LLD 91 section 9).
        entry = (TenantSettings.model_validate(row[0] if row else {}), row[1] if row else 0)
        self._cache.put(tenant_id, entry)
        return entry

    async def replace(self, tenant_id: str, data: dict[str, Any], actor: str) -> tuple[TenantSettings, int]:
        settings = validate_settings(data)
        version = await self._repo.put(tenant_id, settings.model_dump(mode="json"), actor)
        self._cache.pop(tenant_id)
        if self._redis is not None:
            await self._redis.publish(INVALIDATE_CHANNEL, tenant_id)
        return settings, version

    def invalidate(self, tenant_id: str) -> None:
        self._cache.pop(tenant_id)

    async def listen_for_invalidations(self) -> None:
        """Runs for the life of the process; drops cached settings when another replica changes them."""
        if self._redis is None:
            return
        while True:
            try:
                pubsub = self._redis.pubsub()
                await pubsub.subscribe(INVALIDATE_CHANNEL)
                async for message in pubsub.listen():
                    if message.get("type") == "message":
                        data = message["data"]
                        self.invalidate(data.decode() if isinstance(data, bytes) else str(data))
            except asyncio.CancelledError:
                raise
            except Exception:
                log.warning("settings_invalidation_listener_failed", exc_info=True)
                await asyncio.sleep(1)
