"""LiteLLM team and virtual key provisioning per (tenant, agent) (LLD 01 section 4.6, D-028).

Keys are stored AES-256-GCM encrypted in ``llm_keys`` with the ``(tenant_id, agent_id)`` pair as
associated data, so a ciphertext cannot be moved to another row. Keys never go to Redis or logs.

With ``HUB_LLM_BACKEND=direct`` there is no LiteLLM to hold teams or keys (D-056): the service is built
with ``provisioning=False`` and team/key provisioning, rotation and revocation become no-ops.
"""

from __future__ import annotations

from dataclasses import dataclass
from typing import Any, Protocol

from agent_hub.common.cache import TTLCache
from agent_hub.common.crypto import Encrypted, KeyRing
from agent_hub.common.errors import HubError, LlmProvisioningFailed, NotFound
from agent_hub.observability.logging import get_logger
from agent_hub.observability.metrics import llm_key_provision_total
from agent_hub.store.records import LlmKeyRecord, TenantRecord
from agent_hub.tenancy.litellm_admin import LiteLLMAdmin

log = get_logger(__name__)


@dataclass(frozen=True)
class LlmKeyRef:
    key_id: str
    tenant_id: str
    agent_id: str
    key_alias: str
    litellm_team_id: str
    status: str


class KeyRepo(Protocol):
    async def get(self, tenant_id: str, agent_id: str) -> LlmKeyRecord | None: ...
    async def upsert(
        self,
        *,
        tenant_id: str,
        agent_id: str,
        litellm_team_id: str,
        key_alias: str,
        key_ciphertext: bytes,
        kek_id: str,
        rotated: bool,
    ) -> LlmKeyRecord: ...
    async def set_status(self, tenant_id: str, agent_id: str, status: str) -> None: ...


class TenantRepo(Protocol):
    async def get(self, tenant_id: str) -> TenantRecord | None: ...
    async def update(self, tenant_id: str, **values: Any) -> TenantRecord | None: ...


def key_alias(tenant_id: str, agent_id: str) -> str:
    return f"{tenant_id}:{agent_id}"


def _aad(tenant_id: str, agent_id: str) -> bytes:
    return key_alias(tenant_id, agent_id).encode()


def _ref(record: LlmKeyRecord) -> LlmKeyRef:
    return LlmKeyRef(
        key_id=record.id,
        tenant_id=record.tenant_id,
        agent_id=record.agent_id,
        key_alias=record.key_alias,
        litellm_team_id=record.litellm_team_id,
        status=record.status,
    )


class LlmKeyService:
    def __init__(
        self,
        keys: KeyRepo,
        tenants: TenantRepo,
        keyring: KeyRing,
        admin: LiteLLMAdmin | None = None,
        *,
        cache_ttl_s: float = 300,
        provisioning: bool = True,
    ) -> None:
        self._keys = keys
        self._tenants = tenants
        self._keyring = keyring
        self._admin = admin
        self._provisioning = provisioning
        self._cache: TTLCache[tuple[str, str], tuple[str, str]] = TTLCache(10_000, cache_ttl_s)

    @property
    def provisioning(self) -> bool:
        """False when models are called directly: provisioning, rotation and revocation do nothing."""
        return self._provisioning

    def _require_admin(self) -> LiteLLMAdmin:
        if self._admin is None:
            raise LlmProvisioningFailed("LiteLLM admin client is not available in this process.")
        return self._admin

    async def ensure_team(
        self, tenant_id: str, *, max_budget: float | None = None, budget_duration: str | None = None
    ) -> str | None:
        """The tenant's LiteLLM team id; ``None`` in direct mode."""
        if not self._provisioning:
            return None
        return await self._ensure_team(tenant_id, max_budget=max_budget, budget_duration=budget_duration)

    async def _ensure_team(
        self, tenant_id: str, *, max_budget: float | None = None, budget_duration: str | None = None
    ) -> str:
        tenant = await self._tenants.get(tenant_id)
        if tenant is None:
            raise NotFound("tenant", tenant_id)
        if tenant.litellm_team_id:
            return tenant.litellm_team_id
        admin = self._require_admin()
        team_id = await admin.find_team(tenant_id)
        if team_id is None:
            team_id = await admin.create_team(
                tenant_id,
                max_budget=max_budget,
                budget_duration=budget_duration,
                metadata={"tenant_id": tenant_id},
            )
        await self._tenants.update(tenant_id, litellm_team_id=team_id)
        return team_id

    async def _store(
        self, tenant_id: str, agent_id: str, team_id: str, secret: str, rotated: bool
    ) -> LlmKeyRef:
        sealed = self._keyring.encrypt(secret.encode(), _aad(tenant_id, agent_id))
        record = await self._keys.upsert(
            tenant_id=tenant_id,
            agent_id=agent_id,
            litellm_team_id=team_id,
            key_alias=key_alias(tenant_id, agent_id),
            key_ciphertext=sealed.blob,
            kek_id=sealed.kek_id,
            rotated=rotated,
        )
        self._cache.pop((tenant_id, agent_id))
        return _ref(record)

    async def ensure_key(self, tenant_id: str, agent_id: str, *, models: list[str]) -> LlmKeyRef | None:
        """Idempotent by alias. Adopts a key that LiteLLM created before a failed insert.

        Returns ``None`` in direct mode, where no key exists.
        """
        if not self._provisioning:
            return None
        existing = await self._keys.get(tenant_id, agent_id)
        if existing is not None and existing.status == "active":
            return _ref(existing)
        admin = self._require_admin()
        alias = key_alias(tenant_id, agent_id)
        try:
            team_id = await self._ensure_team(tenant_id)
            orphan = await admin.find_key_by_alias(alias)
            if orphan is not None:
                # The original secret was never stored; regenerate to obtain a usable one.
                secret = await admin.regenerate_key(orphan, grace_period=None)
            else:
                secret = await admin.generate_key(
                    team_id=team_id,
                    key_alias=alias,
                    models=models,
                    metadata={"tenant_id": tenant_id, "agent_id": agent_id},
                )
            ref = await self._store(tenant_id, agent_id, team_id, secret, rotated=orphan is not None)
        except HubError:
            llm_key_provision_total.labels(result="error").inc()
            raise
        llm_key_provision_total.labels(result="created").inc()
        log.info("llm_key_provisioned", tenant_id=tenant_id, agent_id=agent_id, adopted=orphan is not None)
        return ref

    async def rotate_key(self, tenant_id: str, agent_id: str) -> LlmKeyRef | None:
        """The rotated key; ``None`` in direct mode."""
        if not self._provisioning:
            return None
        existing = await self._keys.get(tenant_id, agent_id)
        if existing is None or existing.status != "active":
            raise NotFound("llm_key", key_alias(tenant_id, agent_id))
        old_secret = self._decrypt(existing)
        secret = await self._require_admin().regenerate_key(old_secret)
        llm_key_provision_total.labels(result="rotated").inc()
        return await self._store(tenant_id, agent_id, existing.litellm_team_id, secret, rotated=True)

    async def revoke_key(self, tenant_id: str, agent_id: str) -> None:
        if not self._provisioning:
            return
        existing = await self._keys.get(tenant_id, agent_id)
        if existing is None or existing.status != "active":
            return
        await self._require_admin().delete_key(self._decrypt(existing))
        await self._keys.set_status(tenant_id, agent_id, "revoked")
        self._cache.pop((tenant_id, agent_id))
        llm_key_provision_total.labels(result="revoked").inc()

    def _decrypt(self, record: LlmKeyRecord) -> str:
        sealed = Encrypted(record.kek_id, bytes(record.key_ciphertext))
        return self._keyring.decrypt(sealed, _aad(record.tenant_id, record.agent_id)).decode()

    async def get_secret(self, tenant_id: str, agent_id: str) -> tuple[str, str]:
        """Returns ``(key_id, secret)``; decrypted secrets are cached in memory only."""
        cached = self._cache.get((tenant_id, agent_id))
        if cached is not None:
            return cached
        record = await self._keys.get(tenant_id, agent_id)
        if record is None or record.status != "active":
            raise HubError("No active LiteLLM key for this agent.", code="LLM_KEY_INVALID", status=500)
        value = (record.id, self._decrypt(record))
        self._cache.put((tenant_id, agent_id), value)
        return value

    def drop_cached(self, tenant_id: str, agent_id: str) -> None:
        self._cache.pop((tenant_id, agent_id))
