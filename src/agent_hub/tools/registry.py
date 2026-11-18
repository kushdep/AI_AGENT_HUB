"""ToolRegistry: visible tool specs with a short in-process cache (LLD 10 section 3.2)."""

from __future__ import annotations

import asyncio
import builtins
import json
from collections.abc import Sequence
from typing import Any, Protocol

from redis.asyncio import Redis

from agent_hub.common.cache import TTLCache
from agent_hub.common.errors import AgentSpecInvalid, NotFound, ToolNameConflict, ToolSpecInvalid
from agent_hub.common.tool_specs import ToolRef, ToolSource, ToolSpec, tool_pattern_matches
from agent_hub.observability.logging import get_logger
from agent_hub.tools.spec import SpecOrigin, validate_spec

INVALIDATE_CHANNEL = "hub:registry:invalidate"
log = get_logger(__name__)


class SpecStore(Protocol):
    async def get(self, tenant_id: str, name: str, version: int | None = None) -> ToolSpec | None: ...
    async def list_visible(self, tenant_id: str) -> list[ToolSpec]: ...
    async def platform_name_exists(self, tenant_id: str, name: str) -> bool: ...
    async def upsert_version(self, spec: ToolSpec) -> tuple[ToolSpec, bool]: ...
    async def set_status(self, tenant_id: str | None, name: str, status: str) -> int: ...
    async def list_by_prefix(self, tenant_id: str, prefix: str) -> list[ToolSpec]: ...


class ToolRegistry:
    def __init__(self, store: SpecStore, *, ttl_s: float = 30, redis: Redis | None = None) -> None:
        self._store = store
        self._redis = redis
        self._specs: TTLCache[tuple[str, str, int | None], ToolSpec] = TTLCache(4096, ttl_s)
        self._lists: TTLCache[str, list[ToolSpec]] = TTLCache(1024, ttl_s)

    async def find(self, tenant_id: str, name: str, version: int | None = None) -> ToolSpec | None:
        key = (tenant_id, name, version)
        cached = self._specs.get(key)
        if cached is not None:
            return cached
        spec = await self._store.get(tenant_id, name, version)
        if spec is None or spec.status == "disabled":
            return None
        self._specs.put(key, spec)
        return spec

    async def get(self, tenant_id: str, name: str, version: int | None = None) -> ToolSpec:
        spec = await self.find(tenant_id, name, version)
        if spec is None:
            raise NotFound("tool", name)
        return spec

    async def visible(self, tenant_id: str) -> list[ToolSpec]:
        cached = self._lists.get(tenant_id)
        if cached is None:
            cached = await self._store.list_visible(tenant_id)
            self._lists.put(tenant_id, cached)
        return cached

    async def list(
        self, tenant_id: str, *, tags: Sequence[str] | None = None, q: str | None = None
    ) -> builtins.list[ToolSpec]:
        needle = (q or "").lower()
        return [
            s
            for s in await self.visible(tenant_id)
            if s.status == "active"
            and (not tags or set(tags) & set(s.tags))
            and (
                not needle or needle in s.name or needle in s.title.lower() or needle in s.description.lower()
            )
        ]

    async def resolve_offered(self, tenant_id: str, refs: Sequence[str]) -> builtins.list[ToolSpec]:
        """Resolve agent ``tools`` refs to concrete versions at publish time (LLD 10 section 3.7)."""
        resolved: dict[str, ToolSpec] = {}
        missing: list[str] = []
        for raw in refs:
            ref = ToolRef.parse(raw)
            if ref.is_pattern:
                matches = [
                    s for s in await self.visible(tenant_id) if s.status == "active" and ref.matches(s.name)
                ]
                if not matches:
                    missing.append(raw)
                for spec in matches:
                    resolved.setdefault(spec.name, spec)
                continue
            found = await self.find(tenant_id, ref.name, ref.version)
            if found is None or (ref.version is None and found.status != "active"):
                missing.append(raw)
            else:
                resolved[found.name] = found
        if missing:
            raise AgentSpecInvalid(
                "Some tools could not be resolved.",
                details={"errors": [f"unknown tool {m}" for m in missing]},
            )
        return [resolved[name] for name in sorted(resolved)]

    async def upsert_tenant(
        self, tenant_id: str, spec: ToolSpec, origin: SpecOrigin = "admin"
    ) -> tuple[ToolSpec, bool]:
        if spec.source == ToolSource.NATIVE:
            raise ToolSpecInvalid("Tenants cannot register native tools.", details={"errors": ["source"]})
        spec = validate_spec(spec.model_copy(update={"tenant_id": tenant_id}), origin)
        if await self._store.platform_name_exists(tenant_id, spec.name):
            raise ToolNameConflict(f"{spec.name} is a platform tool name.")
        stored, changed = await self._store.upsert_version(spec)
        if changed:
            await self.invalidate(tenant_id, spec.name)
        return stored, changed

    async def set_status(self, tenant_id: str | None, name: str, status: str) -> None:
        if not await self._store.set_status(tenant_id, name, status):
            raise NotFound("tool", name)
        await self.invalidate(tenant_id, name)

    async def deprecate_missing(self, tenant_id: str, prefix: str, keep: set[str]) -> builtins.list[str]:
        deprecated = []
        for spec in await self._store.list_by_prefix(tenant_id, prefix):
            if spec.name not in keep and spec.status == "active" and spec.name not in deprecated:
                await self._store.set_status(tenant_id, spec.name, "deprecated")
                deprecated.append(spec.name)
        if deprecated:
            await self.invalidate(tenant_id, prefix)
        return deprecated

    def drop_local(self, tenant_id: str | None, name: str | None = None) -> None:
        # Platform changes affect every tenant, so they clear everything.
        if tenant_id is None:
            self._specs.clear()
            self._lists.clear()
            return
        self._lists.pop(tenant_id)
        self._specs.clear()

    async def invalidate(self, tenant_id: str | None, name: str) -> None:
        self.drop_local(tenant_id, name)
        if self._redis is not None:
            try:
                await self._redis.publish(
                    INVALIDATE_CHANNEL, json.dumps({"tenant_id": tenant_id, "name": name})
                )
            except Exception:
                log.warning("registry_invalidate_publish_failed", tool=name)

    async def listen(self, stop: asyncio.Event) -> None:
        """Apply invalidations from other processes until ``stop`` is set."""
        if self._redis is None:
            return
        pubsub = self._redis.pubsub()
        await pubsub.subscribe(INVALIDATE_CHANNEL)
        try:
            while not stop.is_set():
                message = await pubsub.get_message(ignore_subscribe_messages=True, timeout=1.0)
                if message is None:
                    continue
                try:
                    body: dict[str, Any] = json.loads(message["data"])
                except (ValueError, TypeError):
                    continue
                self.drop_local(body.get("tenant_id"), body.get("name"))
        finally:
            await pubsub.unsubscribe(INVALIDATE_CHANNEL)
            await pubsub.aclose()


def offered_names(resolved_tools: Sequence[dict[str, Any]]) -> frozenset[str]:
    return frozenset(str(t["name"]) for t in resolved_tools)


def matches_any(patterns: Sequence[str], name: str) -> bool:
    return any(tool_pattern_matches(p, name) for p in patterns)
