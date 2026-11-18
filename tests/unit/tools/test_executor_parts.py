"""Executor building blocks: breaker, cache, credentials, adapters, MCP sync (LLD 12, LLD 11)."""

from __future__ import annotations

import asyncio
import json
from typing import Any

import fakeredis
import httpx
import pytest

from agent_hub.common.crypto import KeyRing
from agent_hub.common.egress import EgressPolicy
from agent_hub.common.errors import McpSyncFailed
from agent_hub.common.tool_specs import SideEffect, ToolSource, ToolSpec
from agent_hub.store.records import McpServerRecord
from agent_hub.tools.context import ToolExecContext
from agent_hub.tools.credentials import ToolCredentialStore
from agent_hub.tools.errors import ToolFailure
from agent_hub.tools.executor.adapters.mcp import McpAdapter
from agent_hub.tools.executor.adapters.native import NativeAdapter
from agent_hub.tools.executor.adapters.openapi import OpenApiAdapter, build_request
from agent_hub.tools.executor.breaker import CircuitBreaker
from agent_hub.tools.executor.cache import CacheStore, CallCache
from agent_hub.tools.executor.credentials import CallCredentials, auth_headers
from agent_hub.tools.executor.egress import EgressFactory
from agent_hub.tools.executor.mcp_sync import McpSyncHandler
from agent_hub.tools.executor.results import store_result
from agent_hub.tools.gateway import request_mcp_sync
from agent_hub.tools.queue import ToolQueue
from agent_hub.tools.registry import ToolRegistry
from agent_hub.tools.sources.mcp_source import McpCallResult, McpToolInfo, McpTransportError
from fakes import TENANT
from fakes_tools import FakeCredentialRepo, FakeSpecStore, mcp_server

OTHER = "ten_01bbbbbbbbbbbbbbbbbbbbbbbb"


class Clock:
    def __init__(self) -> None:
        self.now = 1_000_000.0

    def __call__(self) -> float:
        return self.now


# --- breaker ------------------------------------------------------------------------------


async def test_breaker_opens_after_five_consecutive_failures(redis: fakeredis.FakeAsyncRedis) -> None:
    clock = Clock()
    cb = CircuitBreaker(redis, clock)
    for _ in range(4):
        await cb.record("k", ok=False)
    assert await cb.allow("k")
    await cb.record("k", ok=False)
    assert not await cb.allow("k")


async def test_breaker_ignores_non_transient_failures(redis: fakeredis.FakeAsyncRedis) -> None:
    cb = CircuitBreaker(redis, Clock())
    for _ in range(10):
        await cb.record("k", ok=False, transient=False)
    assert await cb.state("k") == "closed"


async def test_breaker_opens_on_failure_ratio(redis: fakeredis.FakeAsyncRedis) -> None:
    cb = CircuitBreaker(redis, Clock())
    for i in range(20):
        await cb.record("k", ok=i % 2 == 0)
    assert await cb.state("k") == "open"


async def test_breaker_ratio_needs_twenty_calls(redis: fakeredis.FakeAsyncRedis) -> None:
    cb = CircuitBreaker(redis, Clock())
    for i in range(18):
        await cb.record("k", ok=i % 2 == 0)
    assert await cb.state("k") == "closed"


async def test_breaker_half_open_probes_then_closes(redis: fakeredis.FakeAsyncRedis) -> None:
    clock = Clock()
    cb = CircuitBreaker(redis, clock)
    for _ in range(5):
        await cb.record("k", ok=False)
    clock.now += 30
    assert await cb.state("k") == "half_open"
    assert [await cb.allow("k") for _ in range(4)] == [True, True, True, False]
    for _ in range(3):
        await cb.record("k", ok=True)
    assert await cb.state("k") == "closed" and await cb.allow("k")


async def test_breaker_failed_probe_reopens_with_doubled_time(redis: fakeredis.FakeAsyncRedis) -> None:
    clock = Clock()
    cb = CircuitBreaker(redis, clock)
    for _ in range(5):
        await cb.record("k", ok=False)
    clock.now += 30
    assert await cb.allow("k")
    await cb.record("k", ok=False)
    clock.now += 59
    assert not await cb.allow("k")
    clock.now += 1
    assert await cb.allow("k")


# --- cache --------------------------------------------------------------------------------


def meta(name: str, revision: int) -> Any:
    from datetime import UTC, datetime

    from agent_hub.store.records import CredentialMeta

    return CredentialMeta(
        id="crd_x",
        tenant_id=TENANT,
        name=name,
        kind="api_key",
        kek_id="k1",
        revision=revision,
        created_by="a",
        created_at=datetime.now(UTC),
        rotated_at=None,
    )


def call_cache(store: CacheStore, **kw: Any) -> CallCache:
    base: dict[str, Any] = {
        "tool": "web.search",
        "version": 1,
        "tenant_id": TENANT,
        "user_id": "u1",
        "settings_version": 1,
        "credentials": {"web_brave": meta("web_brave", 1)},
        "bypass": False,
    }
    return CallCache(store, **{**base, **kw})


def counter() -> tuple[dict[str, int], Any]:
    state = {"n": 0}

    async def produce() -> dict[str, int]:
        state["n"] += 1
        return {"n": state["n"]}

    return state, produce


async def test_cache_hits_and_copies() -> None:
    store = CacheStore(max_entries=10, max_entry_bytes=1000)
    state, produce = counter()
    first = await call_cache(store).get_or_set("q", ["a"], 60, produce)
    second = await call_cache(store).get_or_set("q", ["a"], 60, produce)
    assert (first.status, second.status, state["n"]) == ("miss", "hit", 1)
    second.value["n"] = 99
    assert (await call_cache(store).get_or_set("q", ["a"], 60, produce)).value == {"n": 1}


@pytest.mark.parametrize(
    "change",
    [
        {"credentials": {"web_brave": meta("web_brave", 2)}},
        {"settings_version": 2},
        {"tenant_id": OTHER},
        {"user_id": "u2"},
        {"version": 2},
    ],
)
async def test_cache_key_changes(change: dict[str, Any]) -> None:
    store = CacheStore(max_entries=10, max_entry_bytes=1000)
    state, produce = counter()
    await call_cache(store).get_or_set("q", ["a"], 60, produce)
    result = await call_cache(store, **change).get_or_set("q", ["a"], 60, produce)
    assert result.status == "miss" and state["n"] == 2


async def test_cache_tenant_scope_is_shared_across_users_only() -> None:
    store = CacheStore(max_entries=10, max_entry_bytes=1000)
    _, produce = counter()
    await call_cache(store).get_or_set("q", ["a"], 60, produce, scope="tenant")
    hit = await call_cache(store, user_id="u2").get_or_set("q", ["a"], 60, produce, scope="tenant")
    miss = await call_cache(store, tenant_id=OTHER).get_or_set("q", ["a"], 60, produce, scope="tenant")
    assert (hit.status, miss.status) == ("hit", "miss")


async def test_cache_ttl_rules() -> None:
    clock = Clock()
    store = CacheStore(max_entries=10, max_entry_bytes=1000, clock=clock)
    state, produce = counter()
    await call_cache(store).get_or_set("q", ["a"], 60, produce)
    clock.now += 30
    # A shorter TTL rejects the older entry and rewrites it with its own expiry.
    assert (await call_cache(store).get_or_set("q", ["a"], 10, produce)).status == "miss"
    clock.now += 5
    assert (await call_cache(store).get_or_set("q", ["a"], 600, produce)).status == "hit"
    clock.now += 10
    assert (await call_cache(store).get_or_set("q", ["a"], 600, produce)).status == "miss"
    assert (await call_cache(store).get_or_set("q", ["a"], 0, produce)).status == "off"
    assert state["n"] == 4


async def test_cache_bypass_refreshes() -> None:
    store = CacheStore(max_entries=10, max_entry_bytes=1000)
    _, produce = counter()
    await call_cache(store).get_or_set("q", ["a"], 60, produce)
    assert (await call_cache(store, bypass=True).get_or_set("q", ["a"], 60, produce)).status == "bypass"
    assert (await call_cache(store).get_or_set("q", ["a"], 60, produce)).value == {"n": 2}


async def test_cache_limits() -> None:
    store = CacheStore(max_entries=3, max_entry_bytes=20)
    _, produce = counter()
    for i in range(5):
        await call_cache(store).get_or_set("q", [i], 60, produce, max_entries=2)
    assert len(store) == 2

    async def big() -> str:
        return "x" * 100

    await call_cache(store).get_or_set("big", [1], 60, big)
    assert (await call_cache(store).get_or_set("big", [1], 60, big)).status == "miss"


# --- results ------------------------------------------------------------------------------


async def test_store_result_over_artifact_limit() -> None:
    class Store:
        async def put(self, name: str, data: bytes, content_type: str) -> str:
            raise AssertionError("must not upload")

        async def read(self, artifact_id: str, offset: int = 0, limit: int | None = None) -> bytes:
            return b""

    with pytest.raises(ToolFailure) as err:
        await store_result("a" * 200, inline_max=10, artifacts=Store(), artifact_max=100)
    assert err.value.code == "TOOL_RESULT_TOO_LARGE" and err.value.details["limit_bytes"] == 100


# --- credentials --------------------------------------------------------------------------


def tool(**values: Any) -> ToolSpec:
    base: dict[str, Any] = {
        "name": "web.search",
        "title": "t",
        "description": "d",
        "source": ToolSource.NATIVE,
        "input_schema": {"type": "object"},
        "side_effect": SideEffect.READ,
    }
    return ToolSpec(**{**base, **values})


async def test_credentials_limited_to_declared_refs_and_decrypted_lazily() -> None:
    repo = FakeCredentialRepo()
    keyring = KeyRing.parse(KeyRing.generate_spec())
    store = ToolCredentialStore(repo, keyring)
    await store.put(TENANT, "web_brave", "api_key", {"value": "BSA-1"}, actor="admin")
    await store.put(TENANT, "crm_token", "bearer", {"token": "t"}, actor="admin")
    described = await repo.describe(TENANT)
    creds = CallCredentials(
        repo, keyring, tenant_id=TENANT, spec=tool(credential_refs=["web_*"]), described=described
    )
    assert creds.configured() == ["web_brave"] and creds.describe("crm_token") is None
    assert repo.ciphertext_reads == 0
    secret = await creds.get("web_brave")
    assert secret["value"] == "BSA-1" and repo.ciphertext_reads == 1
    await creds.get("web_brave")
    assert repo.ciphertext_reads == 1
    with pytest.raises(ToolFailure) as err:
        await creds.get("crm_token")
    assert err.value.code == "TOOL_CREDENTIAL_MISSING"


def test_auth_headers() -> None:
    assert auth_headers({"kind": "bearer", "token": "t"}) == {"Authorization": "Bearer t"}
    assert auth_headers({"kind": "api_key", "value": "v", "header": "X-Key"}) == {"X-Key": "v"}
    assert auth_headers({"kind": "basic", "username": "a", "password": "b"}) == {
        "Authorization": "Basic YTpi"
    }


# --- adapters -----------------------------------------------------------------------------


class Resolver:
    def __init__(self, answers: dict[str, list[str]]) -> None:
        self.answers = answers

    async def resolve(self, host: str, port: int) -> list[str]:
        return self.answers[host]


def ctx_with(handler: Any, answers: dict[str, list[str]] | None = None, **kw: Any) -> ToolExecContext:
    policy = EgressPolicy(resolver=Resolver(answers or {"api.example.com": ["93.184.216.34"]}))
    factory = EgressFactory(policy, default_max_bytes=1_000_000, transport=httpx.MockTransport(handler))
    loop = asyncio.get_running_loop()
    return ToolExecContext(
        tenant_id=TENANT, user_id="u1", tool_call_id="tcl_1", deadline=loop.time() + 5, http=factory, **kw
    )


def openapi_tool() -> ToolSpec:
    return tool(
        name="api.crm.update_contact",
        source=ToolSource.OPENAPI,
        side_effect=SideEffect.WRITE,
        source_config={
            "method": "PATCH",
            "path": "/contacts/{id}",
            "base_url": "https://api.example.com/v1",
            "locations": {"id": "path", "fields": "query", "name": "body", "X-Trace": "header"},
            "body": "merge",
            "content_type": "application/json",
        },
    )


def test_build_request_places_parameters() -> None:
    request = build_request(openapi_tool(), {"id": "a/b", "fields": ["x"], "name": "Ann", "X-Trace": "1"})
    assert request["url"] == "https://api.example.com/v1/contacts/a%2Fb"
    assert request["params"] == {"fields": '["x"]'} and request["json"] == {"name": "Ann"}
    assert request["headers"] == {"X-Trace": "1"} and request["method"] == "PATCH"


async def test_openapi_adapter_success_and_status_errors() -> None:
    seen: list[httpx.Request] = []

    def handler(request: httpx.Request) -> httpx.Response:
        seen.append(request)
        if request.url.path.endswith("/missing"):
            return httpx.Response(404, json={"detail": "no"})
        if request.url.path.endswith("/busy"):
            return httpx.Response(503)
        return httpx.Response(200, json={"ok": True})

    adapter = OpenApiAdapter()
    ctx = ctx_with(handler)
    assert await adapter.run(openapi_tool(), {"id": "1", "name": "Ann"}, ctx) == {"ok": True}
    assert json.loads(seen[0].content) == {"name": "Ann"}
    with pytest.raises(ToolFailure) as err:
        await adapter.run(openapi_tool(), {"id": "missing"}, ctx)
    assert err.value.code == "TOOL_REMOTE_ERROR" and not err.value.retryable
    assert err.value.payload == {"status": 404, "body": {"detail": "no"}}
    with pytest.raises(ToolFailure) as err:
        await adapter.run(openapi_tool(), {"id": "busy"}, ctx)
    assert err.value.retryable


async def test_openapi_redirect_to_metadata_is_blocked() -> None:
    def handler(request: httpx.Request) -> httpx.Response:
        return httpx.Response(302, headers={"Location": "http://169.254.169.254/latest/meta-data"})

    ctx = ctx_with(handler, {"api.example.com": ["93.184.216.34"], "169.254.169.254": ["169.254.169.254"]})
    with pytest.raises(ToolFailure) as err:
        await OpenApiAdapter().run(openapi_tool(), {"id": "1"}, ctx)
    assert err.value.code == "TOOL_TARGET_BLOCKED" and err.value.details["reason"] == "redirect"


async def test_openapi_private_target_is_blocked() -> None:
    ctx = ctx_with(lambda r: httpx.Response(200), {"api.example.com": ["10.0.0.5"]})
    with pytest.raises(ToolFailure) as err:
        await OpenApiAdapter().run(openapi_tool(), {"id": "1"}, ctx)
    assert err.value.code == "TOOL_TARGET_BLOCKED"


class FakeConnector:
    def __init__(
        self, result: McpCallResult | Exception | None = None, tools: list[McpToolInfo] | None = None
    ) -> None:
        self.result = result
        self.tools = tools or []
        self.headers: list[dict[str, str]] = []

    async def list_tools(self, server: McpServerRecord, headers: Any) -> list[McpToolInfo]:
        self.headers.append(dict(headers))
        return self.tools

    async def call_tool(
        self, server: McpServerRecord, headers: Any, tool_name: str, args: dict[str, Any], timeout_s: float
    ) -> McpCallResult:
        self.headers.append(dict(headers))
        if isinstance(self.result, Exception):
            raise self.result
        assert self.result is not None
        return self.result


class Servers:
    def __init__(self, *servers: McpServerRecord) -> None:
        self.rows = {s.id: s for s in servers}
        self.syncs: list[tuple[str, str | None]] = []

    async def get(self, tenant_id: str, server_id: str) -> McpServerRecord | None:
        row = self.rows.get(server_id)
        return row if row is not None and row.tenant_id == tenant_id else None

    async def record_sync(self, tenant_id: str, server_id: str, *, status: str, error: str | None) -> None:
        self.syncs.append((status, error))


def mcp_tool(server: McpServerRecord) -> ToolSpec:
    return tool(
        name="mcp.files.read",
        source=ToolSource.MCP,
        source_config={"server_id": server.id, "tool_name": "read"},
    )


async def test_mcp_adapter_results() -> None:
    server = mcp_server(TENANT)
    loop = asyncio.get_running_loop()
    ctx = ToolExecContext(tenant_id=TENANT, user_id="u1", tool_call_id="tcl_1", deadline=loop.time() + 5)
    ok = McpAdapter(Servers(server), FakeConnector(McpCallResult(False, [{"type": "text", "text": "hi"}])))
    assert await ok.run(mcp_tool(server), {}, ctx) == {"content": [{"type": "text", "text": "hi"}]}
    structured = McpAdapter(Servers(server), FakeConnector(McpCallResult(False, [], {"n": 1})))
    assert await structured.run(mcp_tool(server), {}, ctx) == {"n": 1}
    error = McpAdapter(Servers(server), FakeConnector(McpCallResult(True, [{"type": "text", "text": "bad"}])))
    with pytest.raises(ToolFailure) as err:
        await error.run(mcp_tool(server), {}, ctx)
    assert not err.value.retryable and err.value.payload == {"content": [{"type": "text", "text": "bad"}]}
    down = McpAdapter(Servers(server), FakeConnector(McpTransportError("down")))
    with pytest.raises(ToolFailure) as err:
        await down.run(mcp_tool(server), {}, ctx)
    assert err.value.retryable and err.value.code == "TOOL_REMOTE_ERROR"
    with pytest.raises(ToolFailure) as err:
        await ok.run(mcp_tool(mcp_server(OTHER)), {}, ctx)
    assert err.value.code == "TOOL_UNAVAILABLE"


async def test_native_adapter_validates_args() -> None:
    from agent_hub.tools.native.loader import load_native_tools

    load_native_tools(entry_points=False)
    loop = asyncio.get_running_loop()
    ctx = ToolExecContext(tenant_id=TENANT, user_id="u1", tool_call_id="tcl_1", deadline=loop.time() + 5)
    echo = tool(name="hub.echo")
    assert await NativeAdapter().run(echo, {"text": "héllo"}, ctx) == {"text": "héllo", "length": 5}
    with pytest.raises(ToolFailure) as err:
        await NativeAdapter().run(echo, {}, ctx)
    assert err.value.code == "TOOL_ARGS_INVALID"
    with pytest.raises(ToolFailure) as err:
        await NativeAdapter().run(tool(name="hub.nope"), {}, ctx)
    assert err.value.code == "TOOL_UNAVAILABLE"


# --- MCP sync through the queue -------------------------------------------------------------


async def test_mcp_sync_round_trip(redis: fakeredis.FakeAsyncRedis) -> None:
    keyring = KeyRing.parse(KeyRing.generate_spec())
    repo = FakeCredentialRepo()
    await ToolCredentialStore(repo, keyring).put(
        TENANT, "files_token", "bearer", {"token": "tok"}, actor="admin"
    )
    server = mcp_server(TENANT, credential_ref="files_token")
    servers = Servers(server)
    connector = FakeConnector(
        tools=[McpToolInfo("read", "Read a file", {"type": "object", "properties": {}})]
    )
    queue = ToolQueue(redis, keyring=keyring)
    await queue.ensure_group()
    registry = ToolRegistry(FakeSpecStore())
    handler = McpSyncHandler(
        servers=servers,
        registry=registry,
        connector=connector,
        credentials=repo,
        keyring=keyring,
        queue=queue,
    )

    async def executor() -> None:
        while True:
            messages = await queue.read("ex-1", count=1, block_ms=0)
            if messages:
                assert messages[0].kind == "mcp_sync"
                await handler.handle(messages[0])
                return
            await asyncio.sleep(0.01)

    task = asyncio.create_task(executor())
    summary = await request_mcp_sync(queue, TENANT, server.id, timeout_s=2)
    await task
    assert summary["added"] == ["mcp.files.read"]
    assert connector.headers == [{"Authorization": "Bearer tok"}]
    assert servers.syncs == [("ok", None)]


async def test_mcp_sync_timeout(redis: fakeredis.FakeAsyncRedis) -> None:
    queue = ToolQueue(redis)
    await queue.ensure_group()
    with pytest.raises(McpSyncFailed):
        await request_mcp_sync(queue, TENANT, "mcp_x", timeout_s=0.05)
