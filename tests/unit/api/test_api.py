from __future__ import annotations

import hashlib
import json
from collections.abc import AsyncIterator
from typing import Any

import httpx
import pytest

from agent_hub.api.app import create_app, create_internal_app
from agent_hub.api.idempotency import IdempotencyStore
from agent_hub.api.routers.common import MAX_MESSAGE_CHARS
from agent_hub.api.services import Services
from agent_hub.common.crypto import KeyRing
from agent_hub.common.ids import new_id
from agent_hub.common.pagination import CursorCodec
from agent_hub.common.run_types import RunMode
from agent_hub.common.settings import Settings
from agent_hub.common.time import utcnow
from agent_hub.events.archiver import EventArchiver
from agent_hub.events.envelope import EventType
from agent_hub.events.fanout import EventFanout
from agent_hub.events.publisher import RedisEventPublisher
from agent_hub.events.reader import EventReader
from agent_hub.identity.authenticator import Authenticator
from agent_hub.identity.roles import RoleMapping
from agent_hub.identity.verifiers import SharedSecretVerifier
from agent_hub.runs.manager import RunManager
from agent_hub.runs.queue import RunQueue
from agent_hub.store.records import TenantRecord
from agent_hub.tenancy.llm_keys import LlmKeyRef, LlmKeyService
from agent_hub.tenancy.resolver import CachedTenantResolver
from fakes import (
    AGENT,
    TENANT,
    FakeAgentStore,
    FakeEventSink,
    FakeRunStore,
    FakeSessionStore,
    FakeSettings,
    enabled_agent,
    tenant_record,
)
from llm_stubs import ALIASES

TOKEN = "gateway-token"
ROLES = RoleMapping.from_dict(
    {
        "ams_roles": {
            "crm.user": ["hub.user"],
            "tenant.admin": ["hub.user", "hub.admin"],
            "platform.operator": ["hub.platform_admin"],
        },
        "role_scopes": {"hub.user": ["runs:write", "runs:read"], "hub.admin": ["tenant:admin"]},
    }
)


def identity(
    *, user: str = "user-1", roles: str = "crm.user", tenant: str = "acme", **extra: str
) -> dict[str, str]:
    return {
        "authorization": f"Bearer {TOKEN}",
        "x-tenant-id": tenant,
        "x-user-id": user,
        "x-roles": roles,
        "x-client-app": "crm",
        **extra,
    }


ADMIN = identity(user="admin-1", roles="tenant.admin")
PLATFORM = identity(user="op-1", roles="platform.operator", tenant="platform")


class FakeTenantStore:
    def __init__(self, *tenants: TenantRecord) -> None:
        self.rows = {t.id: t for t in tenants}

    async def get(self, tenant_id: str) -> TenantRecord | None:
        return self.rows.get(tenant_id)

    async def get_by_external_ref(self, external_ref: str) -> TenantRecord | None:
        return next((t for t in self.rows.values() if t.external_ref == external_ref), None)

    async def create(self, external_ref: str, name: str) -> tuple[TenantRecord, bool]:
        existing = await self.get_by_external_ref(external_ref)
        if existing is not None:
            return existing, False
        record = tenant_record(new_id("ten"), status="provisioning", external_ref=external_ref)
        record = TenantRecord(**{**record.__dict__, "name": name, "litellm_team_id": None})
        self.rows[record.id] = record
        return record, True

    async def update(self, tenant_id: str, **values: Any) -> TenantRecord | None:
        current = self.rows.get(tenant_id)
        if current is None:
            return None
        clean = {k: v for k, v in values.items() if v is not None}
        self.rows[tenant_id] = TenantRecord(**{**current.__dict__, **clean, "updated_at": utcnow()})
        return self.rows[tenant_id]


class FakeLlmKeys:
    def __init__(self) -> None:
        self.calls: list[tuple[Any, ...]] = []

    def _ref(self, tenant_id: str, agent_id: str, status: str = "active") -> LlmKeyRef:
        return LlmKeyRef("key-1", tenant_id, agent_id, f"{tenant_id}:{agent_id}", "team-1", status)

    async def ensure_team(self, tenant_id: str, **kw: Any) -> str:
        self.calls.append(("ensure_team", tenant_id, kw))
        return "team-1"

    async def ensure_key(self, tenant_id: str, agent_id: str, *, models: list[str]) -> LlmKeyRef:
        self.calls.append(("ensure_key", tenant_id, agent_id, models))
        return self._ref(tenant_id, agent_id)

    async def revoke_key(self, tenant_id: str, agent_id: str) -> None:
        self.calls.append(("revoke_key", tenant_id, agent_id))

    async def rotate_key(self, tenant_id: str, agent_id: str) -> LlmKeyRef:
        self.calls.append(("rotate_key", tenant_id, agent_id))
        return self._ref(tenant_id, agent_id)


class Env:
    def __init__(self, redis: Any, **settings: Any) -> None:
        self.redis = redis
        self.settings = Settings(**{"max_body_bytes": 4096, "sse_heartbeat_s": 15, **settings})
        self.runs = FakeRunStore()
        self.sessions = FakeSessionStore()
        self.agents = FakeAgentStore(enabled_agent())
        self.tenant_settings = FakeSettings(allowed_model_aliases=["default", "fast"])
        self.tenants = FakeTenantStore(tenant_record())
        self.llm_keys = FakeLlmKeys()
        self.sink = FakeEventSink()
        self.queue = RunQueue(redis)
        self.publisher = RedisEventPublisher(redis, EventArchiver(self.sink, flush_interval_s=60), ttl_s=100)
        self.manager = RunManager(
            self.runs,
            self.sessions,
            self.agents,
            self.tenant_settings,
            self.queue,
            self.publisher,
            max_attempts=3,
        )
        reader = EventReader(redis, self.sink)
        self.ready = {"mongo": True, "redis": True}

        async def readiness() -> dict[str, bool]:
            return dict(self.ready)

        resolver = CachedTenantResolver(self.tenants)
        self.services = Services(
            settings=self.settings,
            authenticator=Authenticator(
                SharedSecretVerifier([hashlib.sha256(TOKEN.encode()).hexdigest()], "gw"), ROLES, resolver
            ),
            runs=self.manager,
            run_store=self.runs,  # type: ignore[arg-type]
            sessions=self.sessions,  # type: ignore[arg-type]
            agents=self.agents,  # type: ignore[arg-type]
            tenants=self.tenants,  # type: ignore[arg-type]
            tenant_resolver=resolver,
            tenant_settings=self.tenant_settings,  # type: ignore[arg-type]
            llm_keys=self.llm_keys,  # type: ignore[arg-type]
            aliases=ALIASES,
            events=reader,
            fanout=EventFanout(redis, reader, readers=1, block_ms=10),
            cursors=CursorCodec(b"k" * 32),
            idempotency=IdempotencyStore(redis),
            readiness=readiness,
        )


@pytest.fixture
async def env(redis: Any) -> Env:
    e = Env(redis)
    await e.queue.ensure_group()
    return e


@pytest.fixture
async def client(env: Env) -> AsyncIterator[httpx.AsyncClient]:
    transport = httpx.ASGITransport(app=create_app(env.services), raise_app_exceptions=False)
    async with httpx.AsyncClient(transport=transport, base_url="http://hub") as c:
        yield c


@pytest.fixture
async def internal(env: Env) -> AsyncIterator[httpx.AsyncClient]:
    transport = httpx.ASGITransport(app=create_internal_app(env.services))
    async with httpx.AsyncClient(transport=transport, base_url="http://hub") as c:
        yield c


def error_code(response: httpx.Response) -> str:
    code: str = response.json()["error"]["code"]
    return code


def parse_sse(body: str) -> list[dict[str, str]]:
    frames = []
    for block in body.replace("\r\n", "\n").split("\n\n"):
        fields: dict[str, str] = {}
        for line in block.splitlines():
            if line.startswith(":"):
                fields["comment"] = line[1:].strip()
            elif ":" in line:
                key, _, value = line.partition(":")
                fields[key] = value.lstrip()
        if fields:
            frames.append(fields)
    return frames


async def create_session(client: httpx.AsyncClient, headers: dict[str, str] | None = None) -> dict[str, Any]:
    response = await client.post("/v1/sessions", json={"agent_id": AGENT}, headers=headers or identity())
    assert response.status_code == 201, response.text
    body: dict[str, Any] = response.json()
    return body


class TestRequestContext:
    async def test_request_id_is_echoed(self, client: httpx.AsyncClient) -> None:
        response = await client.get("/v1/agents", headers=identity(**{"x-request-id": "abc-123"}))
        assert response.status_code == 200
        assert response.headers["x-request-id"] == "abc-123"

    async def test_malformed_request_id_is_replaced(self, client: httpx.AsyncClient) -> None:
        response = await client.get("/v1/agents", headers=identity(**{"x-request-id": "bad id with spaces"}))
        assert response.headers["x-request-id"].startswith("req_")

    async def test_error_envelope_carries_request_id(self, client: httpx.AsyncClient) -> None:
        response = await client.get("/v1/agents", headers={"x-request-id": "r-1"})
        assert response.status_code == 401
        assert response.json()["error"] == {
            "code": "UNAUTHENTICATED",
            "message": response.json()["error"]["message"],
            "request_id": "r-1",
            "details": {},
        }

    async def test_body_limit(self, client: httpx.AsyncClient) -> None:
        big = {"agent_id": AGENT, "input": {"message": "x" * 5000}}
        response = await client.post("/v1/runs", json=big, headers=identity())
        assert response.status_code == 413
        assert error_code(response) == "PAYLOAD_TOO_LARGE"

    async def test_unknown_route_and_method(self, client: httpx.AsyncClient) -> None:
        assert error_code(await client.get("/v1/nope", headers=identity())) == "NOT_FOUND"
        assert error_code(await client.put("/v1/agents", headers=identity())) == "METHOD_NOT_ALLOWED"

    async def test_unexpected_error_is_500_envelope(self, client: httpx.AsyncClient, env: Env) -> None:
        async def boom(tenant_id: str) -> Any:
            raise RuntimeError("kaput")

        env.agents.list_enabled = boom  # type: ignore[method-assign]
        response = await client.get("/v1/agents", headers=identity())
        assert response.status_code == 500
        assert error_code(response) == "INTERNAL_ERROR"
        assert "kaput" not in response.text

    async def test_partner_api_is_reserved(self, client: httpx.AsyncClient) -> None:
        response = await client.post("/partner/v1/anything", headers=identity())
        assert response.status_code == 501
        assert error_code(response) == "NOT_IMPLEMENTED"


class TestAuth:
    async def test_bad_token(self, client: httpx.AsyncClient) -> None:
        response = await client.get("/v1/agents", headers={**identity(), "authorization": "Bearer nope"})
        assert response.status_code == 401

    async def test_unknown_tenant(self, client: httpx.AsyncClient) -> None:
        response = await client.get("/v1/agents", headers=identity(tenant="globex"))
        assert response.status_code == 403
        assert error_code(response) == "TENANT_NOT_PROVISIONED"

    async def test_settings_requires_admin(self, client: httpx.AsyncClient) -> None:
        assert (await client.get("/v1/settings", headers=identity())).status_code == 403
        response = await client.get("/v1/settings", headers=ADMIN)
        assert response.status_code == 200
        assert response.json()["settings"]["allowed_model_aliases"] == ["default", "fast"]

    async def test_admin_routes_require_platform(self, client: httpx.AsyncClient) -> None:
        response = await client.get(f"/admin/v1/tenants/{TENANT}", headers=ADMIN)
        assert response.status_code == 403


class TestAgents:
    async def test_list_and_get(self, client: httpx.AsyncClient) -> None:
        listed = (await client.get("/v1/agents", headers=identity())).json()
        assert [a["id"] for a in listed["data"]] == [AGENT]
        assert listed["data"][0]["scope"] == "platform"
        assert (await client.get(f"/v1/agents/{AGENT}", headers=identity())).json()["graph"] == "chat"
        assert (await client.get("/v1/agents/agt_missing", headers=identity())).status_code == 404


class TestSessions:
    async def test_create_get_list_archive(self, client: httpx.AsyncClient) -> None:
        session = await create_session(client)
        assert session["status"] == "active" and session["active_run_id"] is None
        fetched = await client.get(f"/v1/sessions/{session['id']}", headers=identity())
        assert fetched.json()["id"] == session["id"]
        listed = await client.get("/v1/sessions", headers=identity())
        assert [s["id"] for s in listed.json()["data"]] == [session["id"]]
        archived = await client.delete(f"/v1/sessions/{session['id']}", headers=identity())
        assert archived.json()["status"] == "archived"

    async def test_other_users_session_is_not_found(self, client: httpx.AsyncClient) -> None:
        session = await create_session(client)
        other = await client.get(f"/v1/sessions/{session['id']}", headers=identity(user="user-2"))
        assert other.status_code == 404
        admin = await client.get(f"/v1/sessions/{session['id']}", headers=ADMIN)
        assert admin.status_code == 200

    async def test_listing_other_users_requires_admin(self, client: httpx.AsyncClient) -> None:
        await create_session(client)
        assert (
            await client.get("/v1/sessions?user_id=user-1", headers=identity(user="user-2"))
        ).status_code == 403
        response = await client.get("/v1/sessions?user_id=user-1", headers=ADMIN)
        assert len(response.json()["data"]) == 1

    async def test_unknown_agent(self, client: httpx.AsyncClient) -> None:
        response = await client.post("/v1/sessions", json={"agent_id": "agt_missing"}, headers=identity())
        assert response.status_code == 404

    async def test_idempotent_create(self, client: httpx.AsyncClient, env: Env) -> None:
        headers = identity(**{"idempotency-key": "s-1"})
        first = await client.post("/v1/sessions", json={"agent_id": AGENT, "title": "a"}, headers=headers)
        again = await client.post("/v1/sessions", json={"agent_id": AGENT, "title": "a"}, headers=headers)
        assert first.status_code == again.status_code == 201
        assert first.json()["id"] == again.json()["id"]
        assert len(env.sessions.rows) == 1
        reused = await client.post("/v1/sessions", json={"agent_id": AGENT, "title": "b"}, headers=headers)
        assert reused.status_code == 409
        assert error_code(reused) == "IDEMPOTENCY_KEY_REUSED"

    async def test_validation_error_shape(self, client: httpx.AsyncClient) -> None:
        response = await client.post("/v1/sessions", json={"agent_id": AGENT, "bogus": 1}, headers=identity())
        assert response.status_code == 400
        assert error_code(response) == "VALIDATION_ERROR"
        assert response.json()["error"]["details"]["errors"][0]["path"] == "/bogus"

    async def test_session_run_and_messages(self, client: httpx.AsyncClient, env: Env) -> None:
        session = await create_session(client)
        created = await client.post(
            f"/v1/sessions/{session['id']}/runs", json={"input": {"message": "hello"}}, headers=identity()
        )
        assert created.status_code == 201
        run_id = created.json()["id"]
        assert (await client.get(f"/v1/sessions/{session['id']}", headers=identity())).json()[
            "active_run_id"
        ] == run_id
        busy = await client.post(
            f"/v1/sessions/{session['id']}/runs", json={"input": {"message": "again"}}, headers=identity()
        )
        assert busy.status_code == 409
        await env.runs.update_fields(
            TENANT, run_id, {"status": "completed", "output": {"message": "hi there"}}
        )
        messages = (await client.get(f"/v1/sessions/{session['id']}/messages", headers=identity())).json()
        assert [(m["role"], m["content"]) for m in messages["data"]] == [
            ("user", "hello"),
            ("assistant", "hi there"),
        ]


class TestRuns:
    async def test_create_get_list(self, client: httpx.AsyncClient) -> None:
        created = await client.post(
            "/v1/runs",
            json={"agent_id": AGENT, "input": {"message": "hi"}},
            headers=identity(**{"x-request-id": "req-77"}),
        )
        assert created.status_code == 201
        run = created.json()
        assert run["status"] == "queued" and run["request_id"] == "req-77"
        assert run["usage"] == {"input_tokens": 0, "output_tokens": 0, "llm_calls": 0, "cost_usd": 0.0}
        assert run["links"]["events"] == f"/v1/runs/{run['id']}/events"
        assert (await client.get(f"/v1/runs/{run['id']}", headers=identity())).json()["id"] == run["id"]
        listed = (await client.get("/v1/runs?status=queued", headers=identity())).json()
        assert [r["id"] for r in listed["data"]] == [run["id"]]
        assert (await client.get(f"/v1/runs/{run['id']}", headers=identity(user="user-2"))).status_code == 404

    async def test_idempotent_replay_returns_200(self, client: httpx.AsyncClient) -> None:
        headers = identity(**{"idempotency-key": "r-1"})
        body = {"agent_id": AGENT, "input": {"message": "hi"}}
        first = await client.post("/v1/runs", json=body, headers=headers)
        again = await client.post("/v1/runs", json=body, headers=headers)
        assert (first.status_code, again.status_code) == (201, 200)
        assert first.json()["id"] == again.json()["id"]
        changed = await client.post("/v1/runs", json={**body, "metadata": {"a": "b"}}, headers=headers)
        assert error_code(changed) == "IDEMPOTENCY_KEY_REUSED"

    async def test_invalid_idempotency_key(self, client: httpx.AsyncClient) -> None:
        headers = identity(**{"idempotency-key": "x" * 200})
        response = await client.post(
            "/v1/runs", json={"agent_id": AGENT, "input": {"message": "hi"}}, headers=headers
        )
        assert response.status_code == 400

    async def test_input_too_large(self, redis: Any) -> None:
        env = Env(redis, max_body_bytes=1_048_576)
        transport = httpx.ASGITransport(app=create_app(env.services))
        async with httpx.AsyncClient(transport=transport, base_url="http://hub") as client:
            body = {"agent_id": AGENT, "input": {"message": "x" * (MAX_MESSAGE_CHARS + 1)}}
            response = await client.post("/v1/runs", json=body, headers=identity())
        assert response.status_code == 422
        assert error_code(response) == "INPUT_TOO_LARGE"

    async def test_cancel_queued_is_200_and_running_is_202(self, client: httpx.AsyncClient, env: Env) -> None:
        body = {"agent_id": AGENT, "input": {"message": "hi"}}
        queued = (await client.post("/v1/runs", json=body, headers=identity())).json()
        response = await client.post(
            f"/v1/runs/{queued['id']}/cancel", json={"reason": "nope"}, headers=identity()
        )
        assert response.status_code == 200 and response.json()["status"] == "cancelled"

        running = (await client.post("/v1/runs", json=body, headers=identity())).json()
        await env.runs.claim(TENANT, running["id"], "w1")
        response = await client.post(f"/v1/runs/{running['id']}/cancel", headers=identity())
        assert response.status_code == 202
        assert response.json()["cancel_requested"] is True


class TestEvents:
    async def finished_run(self, client: httpx.AsyncClient, env: Env) -> str:
        run = (
            await client.post(
                "/v1/runs", json={"agent_id": AGENT, "input": {"message": "hi"}}, headers=identity()
            )
        ).json()
        await env.publisher.publish(
            TENANT, run["id"], EventType.ASSISTANT_DELTA, {"message_id": "m1", "text": "Hel"}
        )
        await client.post(f"/v1/runs/{run['id']}/cancel", headers=identity())
        run_id: str = run["id"]
        return run_id

    async def test_json_events(self, client: httpx.AsyncClient, env: Env) -> None:
        run_id = await self.finished_run(client, env)
        page = (await client.get(f"/v1/runs/{run_id}/events", headers=identity())).json()
        assert [e["type"] for e in page["data"]] == ["run.queued", "assistant.delta", "run.cancelled"]
        assert page["terminal"] is True and page["next_after_seq"] == 3
        later = (await client.get(f"/v1/runs/{run_id}/events?after_seq=1&limit=1", headers=identity())).json()
        assert [e["seq"] for e in later["data"]] == [2]
        assert later["terminal"] is False

    async def test_sse_stream_and_resume(self, client: httpx.AsyncClient, env: Env) -> None:
        run_id = await self.finished_run(client, env)
        sse = {**identity(), "accept": "text/event-stream"}
        response = await client.get(f"/v1/runs/{run_id}/events", headers=sse)
        assert response.status_code == 200
        assert response.headers["content-type"].startswith("text/event-stream")
        assert response.headers["x-accel-buffering"] == "no"
        frames = parse_sse(response.text)
        assert [(f["id"], f["event"]) for f in frames] == [
            ("1", "run.queued"),
            ("2", "assistant.delta"),
            ("3", "run.cancelled"),
        ]
        assert json.loads(frames[1]["data"])["payload"]["text"] == "Hel"

        resumed = await client.get(f"/v1/runs/{run_id}/events", headers={**sse, "last-event-id": "2"})
        assert [f["id"] for f in parse_sse(resumed.text)] == ["3"]
        bad = await client.get(f"/v1/runs/{run_id}/events", headers={**sse, "last-event-id": "abc"})
        assert bad.status_code == 400

    async def test_replayed_create_streams_original_run(self, client: httpx.AsyncClient) -> None:
        headers = identity(**{"idempotency-key": "sse-1"})
        body = {"agent_id": AGENT, "input": {"message": "hi"}}
        run = (await client.post("/v1/runs", json=body, headers=headers)).json()
        await client.post(f"/v1/runs/{run['id']}/cancel", headers=identity())
        response = await client.post(
            "/v1/runs", json=body, headers={**headers, "accept": "text/event-stream"}
        )
        assert [f["event"] for f in parse_sse(response.text)] == ["run.queued", "run.cancelled"]

    async def test_sse_connection_limit(self, redis: Any) -> None:
        env = Env(redis, sse_max_connections=0)
        transport = httpx.ASGITransport(app=create_app(env.services))
        async with httpx.AsyncClient(transport=transport, base_url="http://hub") as client:
            run = (
                await client.post(
                    "/v1/runs", json={"agent_id": AGENT, "input": {"message": "hi"}}, headers=identity()
                )
            ).json()
            response = await client.get(
                f"/v1/runs/{run['id']}/events", headers={**identity(), "accept": "text/event-stream"}
            )
        assert response.status_code == 503


class TestAdmin:
    async def test_create_tenant_provisions_and_is_idempotent(
        self, client: httpx.AsyncClient, env: Env
    ) -> None:
        headers = {**PLATFORM, "idempotency-key": "t-1"}
        body = {"external_ref": "globex", "name": "Globex", "litellm": {"max_budget_usd": 50}}
        first = await client.post("/admin/v1/tenants", json=body, headers=headers)
        assert first.status_code == 201, first.text
        tenant = first.json()
        assert tenant["status"] == "active" and tenant["external_ref"] == "globex"
        assert env.llm_keys.calls[0][0] == "ensure_team"
        assert env.tenant_settings.replaced[0][0] == tenant["id"]
        again = await client.post("/admin/v1/tenants", json=body, headers=headers)
        assert again.json()["id"] == tenant["id"]
        duplicate = await client.post("/admin/v1/tenants", json=body, headers=PLATFORM)
        assert duplicate.status_code == 409
        usable = await client.get("/v1/agents", headers=identity(tenant="globex"))
        assert usable.status_code == 200

    async def test_get_update_and_settings(self, client: httpx.AsyncClient) -> None:
        assert (await client.get(f"/admin/v1/tenants/{TENANT}", headers=PLATFORM)).json()["name"] == "Acme"
        assert (await client.get("/admin/v1/tenants/ten_missing", headers=PLATFORM)).status_code == 404
        updated = await client.patch(
            f"/admin/v1/tenants/{TENANT}", json={"status": "suspended"}, headers=PLATFORM
        )
        assert updated.json()["status"] == "suspended"
        suspended = await client.get("/v1/agents", headers=identity())
        assert error_code(suspended) == "TENANT_SUSPENDED"
        settings = await client.put(
            f"/admin/v1/tenants/{TENANT}/settings", json={"max_runs_per_minute": 5}, headers=PLATFORM
        )
        assert settings.json()["settings"]["max_runs_per_minute"] == 5

    async def test_enable_disable_rotate(self, client: httpx.AsyncClient, env: Env) -> None:
        enabled = await client.post(f"/admin/v1/tenants/{TENANT}/agents/{AGENT}/enable", headers=PLATFORM)
        assert enabled.status_code == 200
        assert enabled.json()["llm_key"]["status"] == "active"
        assert env.llm_keys.calls[-1] == ("ensure_key", TENANT, AGENT, ["gpt-4o", "gpt-4o-mini"])
        disabled = await client.post(f"/admin/v1/tenants/{TENANT}/agents/{AGENT}/disable", headers=PLATFORM)
        assert disabled.json()["enabled"] is False
        assert env.agents.changes == [(TENANT, AGENT, True), (TENANT, AGENT, False)]
        rotated = await client.post(
            f"/admin/v1/tenants/{TENANT}/agents/{AGENT}/keys/rotate", headers=PLATFORM
        )
        assert rotated.json()["llm_key"]["id"] == "key-1"
        missing = await client.post(f"/admin/v1/tenants/{TENANT}/agents/agt_missing/enable", headers=PLATFORM)
        assert missing.status_code == 404

    async def test_direct_mode_skips_litellm_provisioning(self, client: httpx.AsyncClient, env: Env) -> None:
        class UntouchedKeyStore:
            def __getattr__(self, name: str) -> Any:
                raise AssertionError(f"direct mode must not read or write llm_keys ({name})")

        env.services.llm_keys = LlmKeyService(
            UntouchedKeyStore(),  # type: ignore[arg-type]
            env.tenants,  # type: ignore[arg-type]
            KeyRing.parse(KeyRing.generate_spec()),
            provisioning=False,
        )
        created = await client.post(
            "/admin/v1/tenants", json={"external_ref": "globex", "name": "Globex"}, headers=PLATFORM
        )
        assert created.status_code == 201, created.text
        assert created.json()["status"] == "active" and created.json()["litellm_team_id"] is None
        enabled = await client.post(f"/admin/v1/tenants/{TENANT}/agents/{AGENT}/enable", headers=PLATFORM)
        assert enabled.status_code == 200 and enabled.json()["llm_key"] is None
        rotated = await client.post(
            f"/admin/v1/tenants/{TENANT}/agents/{AGENT}/keys/rotate", headers=PLATFORM
        )
        assert rotated.status_code == 200 and rotated.json()["llm_key"] is None
        disabled = await client.post(f"/admin/v1/tenants/{TENANT}/agents/{AGENT}/disable", headers=PLATFORM)
        assert disabled.status_code == 200 and disabled.json()["enabled"] is False


class TestJobs:
    async def test_create_job_returns_202(self, client: httpx.AsyncClient) -> None:
        response = await client.post(
            "/v1/jobs",
            json={"agent_id": AGENT, "input": {"message": "batch enrich"}, "labels": {"batch": "t1"}},
            headers=identity(),
        )
        assert response.status_code == 202, response.text
        body = response.json()
        assert body["mode"] == RunMode.ASYNC.value
        assert body["labels"]["batch"] == "t1"
        assert response.headers["Location"] == f"/v1/jobs/{body['id']}"

    async def test_list_jobs_filters_mode(self, client: httpx.AsyncClient) -> None:
        await client.post(
            "/v1/jobs",
            json={"agent_id": AGENT, "input": {"message": "async only"}},
            headers=identity(),
        )
        await client.post(
            "/v1/runs",
            json={"agent_id": AGENT, "input": {"message": "stream"}},
            headers=identity(),
        )
        listed = await client.get("/v1/jobs", headers=identity())
        assert listed.status_code == 200
        data = listed.json()["data"]
        assert data
        assert all(item["mode"] == RunMode.ASYNC.value for item in data)

    async def test_get_and_cancel_job(self, client: httpx.AsyncClient) -> None:
        created = await client.post(
            "/v1/jobs",
            json={"agent_id": AGENT, "input": {"message": "cancel me"}},
            headers=identity(),
        )
        run_id = created.json()["id"]
        got = await client.get(f"/v1/jobs/{run_id}", headers=identity())
        assert got.status_code == 200
        cancelled = await client.post(f"/v1/jobs/{run_id}/cancel", headers=identity())
        assert cancelled.status_code == 200
        assert cancelled.json()["status"] == "cancelled"


class TestInternal:
    async def test_health_ready_metrics(self, internal: httpx.AsyncClient, env: Env) -> None:
        assert (await internal.get("/healthz")).text == "ok"
        assert (await internal.get("/readyz")).status_code == 200
        env.ready["redis"] = False
        not_ready = await internal.get("/readyz")
        assert not_ready.status_code == 503
        assert not_ready.json()["checks"]["redis"] is False
        metrics = await internal.get("/metrics")
        assert metrics.status_code == 200
        assert "hub_http_request_duration_seconds" in metrics.text
