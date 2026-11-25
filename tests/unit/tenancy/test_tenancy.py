from __future__ import annotations

import asyncio
import contextlib
import dataclasses
import json
from typing import Any

import httpx
import pytest
import respx

from agent_hub.common.crypto import KeyRing
from agent_hub.common.errors import LlmProvisioningFailed, NotFound, TenantNotProvisioned, ValidationError
from agent_hub.common.time import utcnow
from agent_hub.store.records import LlmKeyRecord, TenantRecord
from agent_hub.tenancy.litellm_admin import LiteLLMAdmin
from agent_hub.tenancy.llm_keys import LlmKeyService, key_alias
from agent_hub.tenancy.resolver import CachedTenantResolver
from agent_hub.tenancy.settings import INVALIDATE_CHANNEL, TenantSettingsService
from fakes import AGENT, TENANT, tenant_record

BASE = "http://litellm:4000"


class FakeTenants:
    def __init__(self, *records: TenantRecord) -> None:
        self.rows = {r.id: r for r in records}
        self.lookups = 0

    async def get(self, tenant_id: str) -> TenantRecord | None:
        return self.rows.get(tenant_id)

    async def get_by_external_ref(self, external_ref: str) -> TenantRecord | None:
        self.lookups += 1
        return next((r for r in self.rows.values() if r.external_ref == external_ref), None)

    async def update(self, tenant_id: str, **values: Any) -> TenantRecord | None:
        self.rows[tenant_id] = dataclasses.replace(self.rows[tenant_id], **values)
        return self.rows[tenant_id]


class FakeKeys:
    def __init__(self) -> None:
        self.rows: dict[tuple[str, str], LlmKeyRecord] = {}

    async def get(self, tenant_id: str, agent_id: str) -> LlmKeyRecord | None:
        return self.rows.get((tenant_id, agent_id))

    async def upsert(self, **values: Any) -> LlmKeyRecord:
        values.pop("rotated")
        record = LlmKeyRecord(id="key_1", status="active", created_at=utcnow(), rotated_at=None, **values)
        self.rows[(values["tenant_id"], values["agent_id"])] = record
        return record

    async def set_status(self, tenant_id: str, agent_id: str, status: str) -> None:
        self.rows[(tenant_id, agent_id)] = dataclasses.replace(
            self.rows[(tenant_id, agent_id)], status=status
        )


class FakeSettingsRepo:
    def __init__(self) -> None:
        self.stored: dict[str, tuple[dict[str, Any], int]] = {}
        self.reads = 0

    async def get(self, tenant_id: str) -> tuple[dict[str, Any], int] | None:
        self.reads += 1
        return self.stored.get(tenant_id)

    async def put(self, tenant_id: str, settings: dict[str, Any], actor: str) -> int:
        version = self.stored.get(tenant_id, ({}, 0))[1] + 1
        self.stored[tenant_id] = (settings, version)
        return version


class TestResolver:
    async def test_caches_active_tenant(self) -> None:
        store = FakeTenants(tenant_record())
        resolver = CachedTenantResolver(store)
        assert (await resolver.resolve("acme")).tenant_id == TENANT
        await resolver.resolve("acme")
        assert store.lookups == 1
        resolver.invalidate("acme")
        await resolver.resolve("acme")
        assert store.lookups == 2

    @pytest.mark.parametrize("status", ["provisioning", "deleted"])
    async def test_not_provisioned(self, status: str) -> None:
        resolver = CachedTenantResolver(FakeTenants(tenant_record(status=status)))
        with pytest.raises(TenantNotProvisioned):
            await resolver.resolve("acme")

    async def test_suspended_is_returned_for_authenticator(self) -> None:
        resolver = CachedTenantResolver(FakeTenants(tenant_record(status="suspended")))
        assert (await resolver.resolve("acme")).status == "suspended"


class TestSettingsService:
    async def test_defaults_merged_and_cached(self) -> None:
        repo = FakeSettingsRepo()
        repo.stored[TENANT] = ({"max_concurrent_runs": 5}, 1)
        service = TenantSettingsService(repo)
        settings = await service.get(TENANT)
        assert settings.max_concurrent_runs == 5 and settings.max_queued_runs == 200
        await service.get(TENANT)
        assert repo.reads == 1

    async def test_replace_validates_and_publishes(self, redis: Any) -> None:
        repo = FakeSettingsRepo()
        service = TenantSettingsService(repo, redis)
        pubsub = redis.pubsub()
        await pubsub.subscribe(INVALIDATE_CHANNEL)
        await pubsub.get_message(timeout=0.1)
        settings, version = await service.replace(TENANT, {"max_runs_per_minute": 10}, "admin")
        assert settings.max_runs_per_minute == 10 and version == 1
        message = await pubsub.get_message(timeout=1)
        assert message is not None and message["data"] == TENANT.encode()
        with pytest.raises(ValidationError):
            await service.replace(TENANT, {"max_concurrent_runs": 0}, "admin")
        await pubsub.aclose()

    async def test_listener_drops_cache(self, redis: Any) -> None:
        repo = FakeSettingsRepo()
        service = TenantSettingsService(repo, redis)
        await service.get(TENANT)
        listener = asyncio.create_task(service.listen_for_invalidations())
        await asyncio.sleep(0.05)
        await redis.publish(INVALIDATE_CHANNEL, TENANT)
        await asyncio.sleep(0.1)
        await service.get(TENANT)
        assert repo.reads == 2
        listener.cancel()
        with contextlib.suppress(asyncio.CancelledError):
            await listener


class TestLiteLLMAdmin:
    @respx.mock
    async def test_retries_5xx_then_succeeds(self) -> None:
        route = respx.post(f"{BASE}/team/new").mock(
            side_effect=[httpx.Response(503), httpx.Response(200, json={"team_id": "team-1"})]
        )
        admin = LiteLLMAdmin(BASE, "sk-master", retry_delays=(0, 0))
        team = await admin.create_team("ten_x", max_budget=10, budget_duration="30d", metadata={})
        assert team == "team-1" and route.call_count == 2
        assert route.calls[0].request.headers["authorization"] == "Bearer sk-master"
        assert json.loads(route.calls[1].request.content)["max_budget"] == 10

    @respx.mock
    async def test_4xx_is_not_retried(self) -> None:
        route = respx.post(f"{BASE}/key/generate").mock(return_value=httpx.Response(400))
        admin = LiteLLMAdmin(BASE, "sk-master", retry_delays=(0, 0))
        with pytest.raises(LlmProvisioningFailed):
            await admin.generate_key(team_id="t", key_alias="a", models=[], metadata={})
        assert route.call_count == 1

    async def test_missing_admin_key(self) -> None:
        with pytest.raises(LlmProvisioningFailed):
            await LiteLLMAdmin(BASE, None).find_team("x")


class TestLlmKeyService:
    @pytest.fixture
    def service(self) -> tuple[LlmKeyService, FakeKeys, FakeTenants]:
        keys = FakeKeys()
        tenants = FakeTenants(dataclasses.replace(tenant_record(), litellm_team_id=None))
        admin = LiteLLMAdmin(BASE, "sk-master", retry_delays=())
        return LlmKeyService(keys, tenants, KeyRing.parse(KeyRing.generate_spec()), admin), keys, tenants

    @respx.mock
    async def test_ensure_key_creates_team_and_key_encrypted(
        self, service: tuple[LlmKeyService, FakeKeys, FakeTenants]
    ) -> None:
        svc, keys, tenants = service
        respx.get(f"{BASE}/team/list").mock(return_value=httpx.Response(200, json=[]))
        respx.post(f"{BASE}/team/new").mock(return_value=httpx.Response(200, json={"team_id": "team-9"}))
        respx.get(f"{BASE}/key/list").mock(return_value=httpx.Response(200, json={"keys": []}))
        gen = respx.post(f"{BASE}/key/generate").mock(
            return_value=httpx.Response(200, json={"key": "sk-agent"})
        )
        ref = await svc.ensure_key(TENANT, AGENT, models=["gpt-4o"])
        assert ref.key_alias == key_alias(TENANT, AGENT) and ref.litellm_team_id == "team-9"
        assert tenants.rows[TENANT].litellm_team_id == "team-9"
        body = json.loads(gen.calls[0].request.content)
        assert body["models"] == ["gpt-4o"] and body["team_id"] == "team-9"
        stored = keys.rows[(TENANT, AGENT)]
        assert b"sk-agent" not in stored.key_ciphertext
        assert await svc.get_secret(TENANT, AGENT) == ("key_1", "sk-agent")
        # Second call is a no-op: no further LiteLLM calls.
        assert (await svc.ensure_key(TENANT, AGENT, models=["gpt-4o"])).key_id == "key_1"
        assert gen.call_count == 1

    @respx.mock
    async def test_orphan_key_is_adopted(self, service: tuple[LlmKeyService, FakeKeys, FakeTenants]) -> None:
        svc, _, _ = service
        respx.get(f"{BASE}/team/list").mock(
            return_value=httpx.Response(200, json=[{"team_alias": TENANT, "team_id": "team-1"}])
        )
        alias = key_alias(TENANT, AGENT)
        respx.get(f"{BASE}/key/list").mock(
            return_value=httpx.Response(200, json={"keys": [{"key_alias": alias, "token": "hash-1"}]})
        )
        regen = respx.post(f"{BASE}/key/hash-1/regenerate").mock(
            return_value=httpx.Response(200, json={"key": "sk-new"})
        )
        await svc.ensure_key(TENANT, AGENT, models=[])
        assert json.loads(regen.calls[0].request.content) == {}
        assert (await svc.get_secret(TENANT, AGENT))[1] == "sk-new"

    @respx.mock
    async def test_rotate_and_revoke(self, service: tuple[LlmKeyService, FakeKeys, FakeTenants]) -> None:
        svc, keys, tenants = service
        await tenants.update(TENANT, litellm_team_id="team-1")
        respx.get(f"{BASE}/key/list").mock(return_value=httpx.Response(200, json={"keys": []}))
        respx.post(f"{BASE}/key/generate").mock(return_value=httpx.Response(200, json={"key": "sk-1"}))
        await svc.ensure_key(TENANT, AGENT, models=[])
        assert (await svc.get_secret(TENANT, AGENT))[1] == "sk-1"
        regen = respx.post(f"{BASE}/key/sk-1/regenerate").mock(
            return_value=httpx.Response(200, json={"key": "sk-2"})
        )
        await svc.rotate_key(TENANT, AGENT)
        assert json.loads(regen.calls[0].request.content) == {"grace_period": "10m"}
        assert (await svc.get_secret(TENANT, AGENT))[1] == "sk-2"
        delete = respx.post(f"{BASE}/key/delete").mock(return_value=httpx.Response(200, json={}))
        await svc.revoke_key(TENANT, AGENT)
        assert json.loads(delete.calls[0].request.content) == {"keys": ["sk-2"]}
        assert keys.rows[(TENANT, AGENT)].status == "revoked"
        with pytest.raises(NotFound):
            await svc.rotate_key(TENANT, AGENT)

    async def test_worker_without_admin_cannot_provision(self) -> None:
        svc = LlmKeyService(FakeKeys(), FakeTenants(tenant_record()), KeyRing.parse(KeyRing.generate_spec()))
        with pytest.raises(LlmProvisioningFailed):
            await svc.ensure_key(TENANT, AGENT, models=[])

    async def test_direct_mode_skips_provisioning(self) -> None:
        keys = FakeKeys()
        tenants = FakeTenants(dataclasses.replace(tenant_record(), litellm_team_id=None))
        admin = LiteLLMAdmin(BASE, "sk-master", retry_delays=())
        svc = LlmKeyService(keys, tenants, KeyRing.parse(KeyRing.generate_spec()), admin, provisioning=False)
        assert svc.provisioning is False
        with respx.mock:  # no routes: any LiteLLM request would fail the test
            assert await svc.ensure_team(TENANT, max_budget=50) is None
            assert await svc.ensure_key(TENANT, AGENT, models=["hub-qwen"]) is None
            assert await svc.rotate_key(TENANT, AGENT) is None
            await svc.revoke_key(TENANT, AGENT)
        assert keys.rows == {} and tenants.rows[TENANT].litellm_team_id is None
