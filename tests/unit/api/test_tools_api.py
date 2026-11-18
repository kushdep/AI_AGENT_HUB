"""Direct tool API, tool calls, credentials, grants and tool specs (LLD 13, LLD 10, LLD 11)."""

from __future__ import annotations

import asyncio
import contextlib
import hashlib
from collections.abc import AsyncIterator
from typing import Any

import httpx
import pytest

from agent_hub.api.app import create_app
from agent_hub.api.idempotency import IdempotencyStore
from agent_hub.api.services import Services
from agent_hub.audit.models import AuditActor, NullAudit
from agent_hub.common.crypto import KeyRing
from agent_hub.common.ids import new_id
from agent_hub.common.pagination import CursorCodec
from agent_hub.common.settings import Settings
from agent_hub.common.specs import TenantSettings
from agent_hub.common.time import utcnow
from agent_hub.common.tool_specs import SideEffect, ToolSource, ToolSpec
from agent_hub.events.reader import EventReader
from agent_hub.identity.authenticator import Authenticator
from agent_hub.identity.roles import RoleMapping
from agent_hub.identity.verifiers import SharedSecretVerifier
from agent_hub.policy.engine import PolicyEngine
from agent_hub.policy.grant_token import GrantSigner
from agent_hub.policy.models import Caller, Decision, PolicySubject
from agent_hub.store.records import McpServerRecord, OpenApiImportRecord, ToolCallRecord
from agent_hub.tenancy.resolver import CachedTenantResolver
from agent_hub.tools.admin import ToolAdminService
from agent_hub.tools.context import ToolExecContext
from agent_hub.tools.credentials import ToolCredentialStore
from agent_hub.tools.direct import DirectToolService
from agent_hub.tools.executor.breaker import CircuitBreaker
from agent_hub.tools.executor.cache import CacheStore
from agent_hub.tools.executor.cancel import CancelRegistry
from agent_hub.tools.executor.limits import ToolLimits
from agent_hub.tools.executor.runner import RunnerConfig, RunnerDeps, ToolRunner
from agent_hub.tools.gateway import ToolGateway
from agent_hub.tools.queue import ToolQueue
from agent_hub.tools.registry import ToolRegistry
from fakes import (
    TENANT,
    FakeAgentStore,
    FakeEventSink,
    FakeRunStore,
    FakeSessionStore,
    FakeSettings,
    tenant_record,
)
from fakes_tools import (
    FakeApprovalStore,
    FakeCredentialRepo,
    FakeGrantStore,
    FakeSpecStore,
    FakeToolCallStore,
)
from llm_stubs import ALIASES

TOKEN = "gateway-token"
ROLES = RoleMapping.from_dict(
    {
        "ams_roles": {
            "crm.user": ["hub.user", "hub.tool_invoker"],
            "crm.viewer": ["hub.user"],
            "tenant.admin": ["hub.user", "hub.tool_invoker", "hub.admin"],
        },
        "role_scopes": {"hub.user": ["tools:read"]},
    }
)


def identity(*, user: str = "user-1", roles: str = "crm.user", **extra: str) -> dict[str, str]:
    return {
        "authorization": f"Bearer {TOKEN}",
        "x-tenant-id": "acme",
        "x-user-id": user,
        "x-roles": roles,
        "x-client-app": "crm",
        **extra,
    }


ADMIN = identity(user="admin-1", roles="tenant.admin")


def spec(name: str, effect: SideEffect = SideEffect.READ, **values: Any) -> ToolSpec:
    base: dict[str, Any] = {
        "name": name,
        "title": name,
        "description": f"{name} tool",
        "source": ToolSource.NATIVE,
        "input_schema": {
            "type": "object",
            "properties": {
                "text": {"type": "string"},
                "item": {"type": "object", "properties": {"n": {"type": "integer"}}},
            },
            "additionalProperties": False,
        },
        "side_effect": effect,
        "idempotent": True,
        "timeout_ms": 3000,
        "sync_timeout_ms": 2000,
        "tags": ["demo"],
    }
    return ToolSpec(**{**base, **values})


class Behaviour:
    def __init__(self) -> None:
        self.value: Any = None
        self.delay = 0.0

    async def run(self, s: ToolSpec, args: dict[str, Any], ctx: ToolExecContext) -> Any:
        if self.delay:
            await asyncio.sleep(self.delay)
        return self.value if self.value is not None else {"echo": args}


class FakeApprovals:
    def __init__(self, calls: FakeToolCallStore) -> None:
        self.store = FakeApprovalStore(calls)
        self.cancelled: list[str] = []

    async def request_tool_approval(
        self,
        subject: PolicySubject,
        caller: Caller,
        tool: ToolSpec,
        args: dict[str, Any],
        *,
        call_values: dict[str, Any],
        decision: Decision,
        note: str | None,
    ) -> ToolCallRecord:
        _, call, _ = await self.store.create(
            subject.tenant_id,
            call_values=call_values,
            approval_values={
                "kind": "tool_call",
                "tool_name": tool.name,
                "reason_code": decision.reason_code,
            },
        )
        return call

    async def cancel_for_tool_call(self, tenant_id: str, approval_id: str, actor: AuditActor) -> None:
        self.cancelled.append(approval_id)


class Servers:
    async def create(self, tenant_id: str, values: dict[str, Any]) -> McpServerRecord:
        raise AssertionError

    async def get(self, tenant_id: str, server_id: str) -> McpServerRecord | None:
        return None

    async def list(self, tenant_id: str) -> list[McpServerRecord]:
        return []


class Imports:
    async def upsert(self, tenant_id: str, values: dict[str, Any]) -> OpenApiImportRecord:
        now = utcnow()
        return OpenApiImportRecord(id=new_id("oai"), tenant_id=tenant_id, created_at=now, **values)


class Env:
    def __init__(self, redis: Any) -> None:
        self.redis = redis
        self.settings = Settings(max_body_bytes=65536)
        keyring = KeyRing.parse(KeyRing.generate_spec())
        signer = GrantSigner("g1:" + "k" * 32)
        self.specs = FakeSpecStore(
            spec("hub.echo"),
            spec("crm.update", SideEffect.WRITE),
            spec("crm.purge", SideEffect.DESTRUCTIVE),
            spec("crm.secret"),
            spec("crm.approve", SideEffect.WRITE, requires_approval="always"),
            spec("web.slow", interruptible=True),
            spec("hub.blocking"),
        )
        self.grants = FakeGrantStore({"tool_pattern": "hub.*"}, {"tool_pattern": "crm.update"})
        for name in ("crm.purge", "crm.approve", "web.slow"):
            self.grants.add(tool_pattern=name)
        self.tenant_settings = FakeSettings()
        self.calls = FakeToolCallStore()
        self.queue = ToolQueue(redis, keyring=keyring)
        self.audit = NullAudit()
        registry = ToolRegistry(self.specs)
        policy = PolicyEngine(
            grants=self.grants, settings=self.tenant_settings, signer=signer, quota=None, audit=self.audit
        )
        gateway = ToolGateway(self.calls, self.queue, audit=self.audit)
        self.approvals = FakeApprovals(self.calls)
        self.credential_repo = FakeCredentialRepo()
        self.behaviour = Behaviour()
        self.runner = ToolRunner(
            RunnerDeps(
                calls=self.calls,
                specs=self.specs,
                settings=self.tenant_settings,
                credentials=self.credential_repo,
                queue=self.queue,
                signer=signer,
                breaker=CircuitBreaker(redis),
                limits=ToolLimits(self.queue),
                cancels=CancelRegistry(self.queue),
                cache=CacheStore(max_entries=10, max_entry_bytes=10000),
                adapters={ToolSource.NATIVE: self.behaviour},
                keyring=keyring,
                audit=self.audit,
            ),
            RunnerConfig(executor_id="ex-1", cancel_grace_s=0.05),
        )
        resolver = CachedTenantResolver(_Tenants())
        self.services = Services(
            settings=self.settings,
            authenticator=Authenticator(
                SharedSecretVerifier([hashlib.sha256(TOKEN.encode()).hexdigest()], "gw"), ROLES, resolver
            ),
            runs=None,  # type: ignore[arg-type]
            run_store=FakeRunStore(),  # type: ignore[arg-type]
            sessions=FakeSessionStore(),  # type: ignore[arg-type]
            agents=FakeAgentStore(),  # type: ignore[arg-type]
            tenants=_Tenants(),  # type: ignore[arg-type]
            tenant_resolver=resolver,
            tenant_settings=self.tenant_settings,  # type: ignore[arg-type]
            llm_keys=None,  # type: ignore[arg-type]
            aliases=ALIASES,
            events=EventReader(redis, FakeEventSink()),
            fanout=None,  # type: ignore[arg-type]
            cursors=CursorCodec(b"k" * 32),
            idempotency=IdempotencyStore(redis),
            readiness=_ready,
            tools=DirectToolService(
                registry=registry,
                policy=policy,
                gateway=gateway,
                calls=self.calls,
                audit=self.audit,
                approvals=self.approvals,
                settings=self.tenant_settings,
            ),
            tool_admin=ToolAdminService(
                registry=registry,
                policy=policy,
                credentials=ToolCredentialStore(self.credential_repo, keyring),
                grants=self.grants,
                mcp_servers=Servers(),
                openapi_imports=Imports(),
                queue=self.queue,
                audit=self.audit,
            ),
        )

    async def executor(self, stop: asyncio.Event) -> None:
        tasks: set[asyncio.Task[bool]] = set()
        while not stop.is_set():
            for msg in await self.queue.read("ex-1", count=10, block_ms=0):
                task = asyncio.create_task(self.runner.handle(msg))
                tasks.add(task)
                task.add_done_callback(tasks.discard)
            await asyncio.sleep(0.005)
        for task in tasks:
            task.cancel()


class _Tenants:
    async def get(self, tenant_id: str) -> Any:
        return tenant_record()

    async def get_by_external_ref(self, external_ref: str) -> Any:
        return tenant_record() if external_ref == "acme" else None


async def _ready() -> dict[str, bool]:
    return {}


@pytest.fixture
async def env(redis: Any) -> AsyncIterator[Env]:
    e = Env(redis)
    await e.queue.ensure_group()
    stop = asyncio.Event()
    task = asyncio.create_task(e.executor(stop))
    yield e
    stop.set()
    with contextlib.suppress(asyncio.CancelledError):
        await task


@pytest.fixture
async def client(env: Env) -> AsyncIterator[httpx.AsyncClient]:
    transport = httpx.ASGITransport(app=create_app(env.services), raise_app_exceptions=False)
    async with httpx.AsyncClient(transport=transport, base_url="http://hub") as c:
        yield c


def code(response: httpx.Response) -> str:
    value: str = response.json()["error"]["code"]
    return value


async def invoke(
    client: httpx.AsyncClient, name: str, body: dict[str, Any], key: str | None = None, **h: str
) -> httpx.Response:
    headers = {**identity(**h), **({"Idempotency-Key": key} if key else {})}
    return await client.post(f"/v1/tools/{name}/invoke", json=body, headers=headers)


# --- catalog ------------------------------------------------------------------------------


async def test_catalog_shows_only_granted_tools_with_hints(client: httpx.AsyncClient) -> None:
    response = await client.get("/v1/tools", headers=identity())
    assert response.status_code == 200
    names = [t["name"] for t in response.json()["data"]]
    assert names == ["crm.approve", "crm.purge", "crm.update", "hub.blocking", "hub.echo", "web.slow"]
    by_name = {t["name"]: t for t in response.json()["data"]}
    assert by_name["crm.purge"]["invocation"]["confirm_required"] is True
    assert by_name["crm.approve"]["invocation"]["approval"] == "always"
    assert by_name["hub.echo"]["input_schema"]["type"] == "object"


async def test_catalog_pagination(client: httpx.AsyncClient) -> None:
    first = (await client.get("/v1/tools?limit=4", headers=identity())).json()
    second = (await client.get(f"/v1/tools?limit=4&cursor={first['next_cursor']}", headers=identity())).json()
    assert len(first["data"]) == 4 and [t["name"] for t in second["data"]] == ["hub.echo", "web.slow"]
    assert second["next_cursor"] is None


async def test_describe_and_hidden_tools(client: httpx.AsyncClient) -> None:
    assert (await client.get("/v1/tools/hub.echo", headers=identity())).json()["version"] == 1
    hidden = await client.get("/v1/tools/crm.secret", headers=identity())
    assert hidden.status_code == 404 and code(hidden) == "TOOL_NOT_FOUND"
    assert code(await client.get("/v1/tools/nope.nope", headers=identity())) == "TOOL_NOT_FOUND"


# --- invoke -------------------------------------------------------------------------------


async def test_sync_invoke_and_idempotent_replay(client: httpx.AsyncClient) -> None:
    first = await invoke(client, "crm.update", {"args": {"text": "a"}}, key="k-1")
    assert first.status_code == 200, first.text
    body = first.json()
    assert body["status"] == "succeeded" and body["result"] == {"echo": {"text": "a"}}
    again = await invoke(client, "crm.update", {"args": {"text": "a"}}, key="k-1")
    assert again.json()["tool_call_id"] == body["tool_call_id"]
    reused = await invoke(client, "crm.update", {"args": {"text": "b"}}, key="k-1")
    assert reused.status_code == 409 and code(reused) == "IDEMPOTENCY_KEY_REUSED"
    other_user = await invoke(client, "crm.update", {"args": {"text": "b"}}, key="k-1", user="user-2")
    assert other_user.status_code == 200 and other_user.json()["tool_call_id"] != body["tool_call_id"]


async def test_read_tools_do_not_need_a_key(client: httpx.AsyncClient) -> None:
    response = await invoke(client, "hub.echo", {"args": {"text": "x"}})
    assert response.status_code == 200 and response.json()["status"] == "succeeded"


async def test_schema_errors_use_json_pointers(client: httpx.AsyncClient) -> None:
    response = await invoke(client, "hub.echo", {"args": {"item": {"n": "x"}, "extra": 1}})
    assert response.status_code == 400 and code(response) == "TOOL_ARGS_INVALID"
    pointers = {e["pointer"] for e in response.json()["error"]["details"]["errors"]}
    assert pointers == {"", "/item/n"}


async def test_write_without_key_is_428(client: httpx.AsyncClient) -> None:
    response = await invoke(client, "crm.update", {"args": {}})
    assert response.status_code == 428 and code(response) == "IDEMPOTENCY_KEY_REQUIRED"


async def test_destructive_needs_confirm(client: httpx.AsyncClient) -> None:
    response = await invoke(client, "crm.purge", {"args": {}}, key="p-1")
    assert response.status_code == 409 and code(response) == "CONFIRMATION_REQUIRED"


async def test_policy_deny_is_403_with_reason(client: httpx.AsyncClient) -> None:
    response = await invoke(client, "crm.secret", {"args": {}})
    assert response.status_code == 403 and code(response) == "TOOL_FORBIDDEN"
    assert response.json()["error"]["details"]["reason_code"] == "NO_GRANT"


async def test_invoke_requires_tool_invoker_role(client: httpx.AsyncClient) -> None:
    response = await invoke(client, "hub.echo", {"args": {}}, roles="crm.viewer")
    assert response.status_code == 403


async def test_async_mode_returns_202(client: httpx.AsyncClient, env: Env) -> None:
    env.behaviour.delay = 0.2
    response = await invoke(client, "hub.echo", {"args": {"text": "x"}, "mode": "async"})
    assert response.status_code == 202
    body = response.json()
    assert body["status"] == "running"
    assert body["links"]["self"] == f"/v1/tool-calls/{body['tool_call_id']}"


async def test_sync_window_exceeded_returns_202(client: httpx.AsyncClient, env: Env) -> None:
    env.specs.rows = [
        s.model_copy(update={"sync_timeout_ms": 50}) if s.name == "hub.blocking" else s
        for s in env.specs.rows
    ]
    env.behaviour.delay = 0.5
    response = await invoke(client, "hub.blocking", {"args": {}})
    assert response.status_code == 202 and response.json()["status"] == "running"


async def test_approval_required_returns_202_pending(client: httpx.AsyncClient, env: Env) -> None:
    response = await invoke(client, "crm.approve", {"args": {"text": "x"}}, key="a-1")
    assert response.status_code == 202, response.text
    body = response.json()
    assert body["status"] == "pending_approval" and body["approval_id"].startswith("apr_")
    row = await env.calls.get(TENANT, body["tool_call_id"])
    assert row is not None and row.status == "pending_approval" and row.deadline_at is None


async def test_large_result_fails_inline_when_artifacts_disabled(client: httpx.AsyncClient, env: Env) -> None:
    env.behaviour.value = "a" * 70000
    response = await invoke(client, "hub.echo", {"args": {}})
    body = response.json()
    assert response.status_code == 200 and body["status"] == "failed"
    assert body["error"]["code"] == "TOOL_RESULT_TOO_LARGE"
    assert body["error"]["details"] == {"size_bytes": 70002, "limit_bytes": 65536}


async def test_reason_is_checked_by_baseline_input_guards(client: httpx.AsyncClient, env: Env) -> None:
    env.tenant_settings.value = TenantSettings(
        guardrails_baseline={"input": [{"topic": {"blocked": ["legal_advice"]}}]}
    )
    blocked = await invoke(client, "hub.echo", {"args": {}, "reason": "I need legal advice on this lawsuit"})
    assert blocked.status_code == 422 and code(blocked) == "INPUT_BLOCKED"
    assert blocked.json()["error"]["details"]["findings"][0]["category"] == "legal_advice"
    assert "guardrail.blocked" in env.audit.actions()
    allowed = await invoke(client, "hub.echo", {"args": {}, "reason": "weekly report"})
    assert allowed.status_code == 200


async def test_invoke_is_audited(client: httpx.AsyncClient, env: Env) -> None:
    await invoke(client, "hub.echo", {"args": {"text": "secret query"}, "reason": "checking"})
    requested = [e for _, e in env.audit.events if e.action == "tool.invoke_requested"]
    assert requested and requested[0].details["reason"] == "checking"
    assert "secret query" not in str([e.model_dump() for _, e in env.audit.events])


# --- tool calls ---------------------------------------------------------------------------


async def test_tool_call_visibility(client: httpx.AsyncClient) -> None:
    call_id = (await invoke(client, "hub.echo", {"args": {"text": "x"}})).json()["tool_call_id"]
    own = await client.get(f"/v1/tool-calls/{call_id}", headers=identity())
    assert own.status_code == 200 and own.json()["caller"]["kind"] == "direct"
    assert own.json()["args"] == {"text": "x"}
    other = await client.get(f"/v1/tool-calls/{call_id}", headers=identity(user="user-2"))
    assert other.status_code == 404 and code(other) == "TOOL_CALL_NOT_FOUND"
    assert (await client.get(f"/v1/tool-calls/{call_id}", headers=ADMIN)).status_code == 200
    assert (await client.get("/v1/tool-calls", headers=identity())).status_code == 403
    listed = await client.get("/v1/tool-calls?tool=hub.echo", headers=ADMIN)
    assert [c["id"] for c in listed.json()["data"]] == [call_id]


async def test_cancel_pending_approval_is_200(client: httpx.AsyncClient, env: Env) -> None:
    call_id = (await invoke(client, "crm.approve", {"args": {}}, key="a-2")).json()["tool_call_id"]
    response = await client.post(f"/v1/tool-calls/{call_id}/cancel", headers=identity())
    assert response.status_code == 200 and response.json()["status"] == "cancelled"
    assert len(env.approvals.cancelled) == 1


async def test_cancel_finished_is_422(client: httpx.AsyncClient) -> None:
    call_id = (await invoke(client, "hub.echo", {"args": {}})).json()["tool_call_id"]
    response = await client.post(f"/v1/tool-calls/{call_id}/cancel", headers=identity())
    assert response.status_code == 422 and code(response) == "INVALID_STATE_TRANSITION"


async def test_cancel_running_interruptible_is_202(client: httpx.AsyncClient, env: Env) -> None:
    env.behaviour.delay = 1.0
    call_id = (await invoke(client, "web.slow", {"args": {}, "mode": "async"})).json()["tool_call_id"]
    for _ in range(100):
        row = await env.calls.get(TENANT, call_id)
        if row is not None and row.status == "running":
            break
        await asyncio.sleep(0.01)
    response = await client.post(f"/v1/tool-calls/{call_id}/cancel", headers=identity())
    assert response.status_code == 202
    env.runner.deps.cancels.signal(call_id, "user")
    for _ in range(100):
        row = await env.calls.get(TENANT, call_id)
        if row is not None and row.status == "cancelled":
            break
        await asyncio.sleep(0.01)
    assert row is not None and row.status == "cancelled"


async def test_cancel_running_non_interruptible_is_422(client: httpx.AsyncClient, env: Env) -> None:
    env.behaviour.delay = 0.5
    call_id = (await invoke(client, "hub.blocking", {"args": {}, "mode": "async"})).json()["tool_call_id"]
    for _ in range(100):
        row = await env.calls.get(TENANT, call_id)
        if row is not None and row.status == "running":
            break
        await asyncio.sleep(0.01)
    response = await client.post(f"/v1/tool-calls/{call_id}/cancel", headers=identity())
    assert response.status_code == 422


async def test_artifact_routes_are_501_while_disabled(client: httpx.AsyncClient) -> None:
    call_id = (await invoke(client, "hub.echo", {"args": {}})).json()["tool_call_id"]
    for path in (f"/v1/tool-calls/{call_id}/artifacts", f"/v1/tool-calls/{call_id}/artifacts/result.json"):
        response = await client.get(path, headers=identity())
        assert response.status_code == 501 and code(response) == "ARTIFACTS_DISABLED"


# --- admin --------------------------------------------------------------------------------


async def test_credentials_are_write_only(client: httpx.AsyncClient, env: Env) -> None:
    put = await client.put(
        "/v1/tool-credentials/web_brave",
        json={"kind": "api_key", "secret": {"value": "BSA-secret"}},
        headers=ADMIN,
    )
    assert put.status_code == 200, put.text
    assert put.json()["revision"] == 1 and "BSA-secret" not in put.text
    again = await client.put(
        "/v1/tool-credentials/web_brave",
        json={"kind": "api_key", "secret": {"value": "BSA-2"}},
        headers=ADMIN,
    )
    assert again.json()["revision"] == 2
    listed = await client.get("/v1/tool-credentials", headers=ADMIN)
    assert [c["name"] for c in listed.json()["data"]] == ["web_brave"] and "BSA" not in listed.text
    assert env.credential_repo.ciphertext_reads == 0
    assert (
        await client.put(
            "/v1/tool-credentials/x", json={"kind": "bearer", "secret": {"token": "t"}}, headers=identity()
        )
    ).status_code == 403
    assert (await client.delete("/v1/tool-credentials/web_brave", headers=ADMIN)).status_code == 204
    assert (await client.delete("/v1/tool-credentials/web_brave", headers=ADMIN)).status_code == 404
    assert "credential.put" in env.audit.actions() and "BSA" not in str(env.audit.events)


async def test_grant_management_changes_policy(client: httpx.AsyncClient) -> None:
    assert (await invoke(client, "crm.secret", {"args": {}})).status_code == 403
    created = await client.post(
        "/v1/tool-grants",
        json={
            "subject_type": "role",
            "subject": "hub.user",
            "tool_pattern": "crm.secret",
            "callers": ["direct"],
        },
        headers=ADMIN,
    )
    assert created.status_code == 201, created.text
    assert (await invoke(client, "crm.secret", {"args": {}})).status_code == 200
    bad = await client.post(
        "/v1/tool-grants",
        json={"subject_type": "role", "subject": "x", "tool_pattern": "Bad Pattern"},
        headers=ADMIN,
    )
    assert bad.status_code == 400
    grant_id = created.json()["id"]
    assert (await client.delete(f"/v1/tool-grants/{grant_id}", headers=ADMIN)).status_code == 204
    assert (await invoke(client, "crm.secret", {"args": {}})).status_code == 403


async def test_tool_spec_admin_rejects_capabilities(client: httpx.AsyncClient) -> None:
    body = {
        "name": "api.billing.get_invoice",
        "title": "Get invoice",
        "description": "d",
        "source": "openapi",
        "input_schema": {"type": "object", "properties": {}, "additionalProperties": False},
        "side_effect": "read",
        "source_config": {
            "method": "GET",
            "path": "/i",
            "base_url": "https://billing.example.com",
            "locations": {},
        },
    }
    created = await client.post("/v1/tool-specs", json=body, headers=ADMIN)
    assert created.status_code == 201, created.text
    same = await client.post("/v1/tool-specs", json=body, headers=ADMIN)
    assert same.status_code == 200 and same.json()["version"] == 1
    capability = await client.post("/v1/tool-specs", json={**body, "interruptible": True}, headers=ADMIN)
    assert capability.status_code == 400 and code(capability) == "TOOL_SPEC_INVALID"
    shadow = await client.post("/v1/tool-specs", json={**body, "name": "hub.echo"}, headers=ADMIN)
    assert shadow.status_code in (400, 409)
    patched = await client.patch(
        "/v1/tool-specs/api.billing.get_invoice", json={"status": "disabled"}, headers=ADMIN
    )
    assert patched.status_code == 200 and patched.json()["status"] == "disabled"
