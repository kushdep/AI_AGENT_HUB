"""Tool registry (LLD 10): spec validation, name mapping, native tools, credentials, sources."""

from __future__ import annotations

from typing import Any

import pytest

from agent_hub.common.crypto import KeyRing
from agent_hub.common.errors import (
    AgentSpecInvalid,
    NotFound,
    ToolArgsInvalid,
    ToolNameConflict,
    ToolSpecInvalid,
)
from agent_hub.common.errors import ValidationError as HubValidationError
from agent_hub.common.tool_specs import (
    ExecContext,
    SideEffect,
    ToolRef,
    ToolSource,
    ToolSpec,
    tool_pattern_matches,
)
from agent_hub.tools.credentials import ToolCredentialStore
from agent_hub.tools.llm_format import from_llm_name, to_llm_name, to_llm_tools
from agent_hub.tools.native.decorator import get_native
from agent_hub.tools.native.loader import load_native_tools, sync_native_tools
from agent_hub.tools.registry import ToolRegistry
from agent_hub.tools.sources.mcp_source import McpCallResult, McpToolInfo, hub_tool_name, sync_server
from agent_hub.tools.sources.openapi_source import specs_from_document
from agent_hub.tools.spec import redact, validate_args, validate_spec
from fakes import OTHER_TENANT, TENANT
from fakes_tools import FakeCredentialRepo, FakeSpecStore, mcp_server

SCHEMA = {"type": "object", "properties": {"id": {"type": "string"}}, "additionalProperties": False}


def make_spec(name: str = "crm.get_account", tenant_id: str | None = TENANT, **values: Any) -> ToolSpec:
    base: dict[str, Any] = {
        "tenant_id": tenant_id,
        "name": name,
        "title": name,
        "description": "d",
        "source": ToolSource.OPENAPI,
        "input_schema": SCHEMA,
        "side_effect": SideEffect.READ,
    }
    return ToolSpec(**{**base, **values})


class TestSpecValidation:
    @pytest.mark.parametrize(
        ("schema", "message"),
        [
            ({"type": "array"}, "type object"),
            ({"type": "object", "properties": {}}, "additionalProperties"),
            (
                {
                    "type": "object",
                    "additionalProperties": False,
                    "properties": {"a": {"$ref": "http://x/s.json"}},
                },
                "remote",
            ),
            (
                {
                    "type": "object",
                    "additionalProperties": False,
                    "properties": {f"p{i}": {} for i in range(65)},
                },
                "more than 64",
            ),
        ],
    )
    def test_schema_rules(self, schema: dict[str, Any], message: str) -> None:
        with pytest.raises(ToolSpecInvalid) as info:
            validate_spec(make_spec(input_schema=schema), "admin")
        assert any(message in e for e in info.value.details["errors"])

    def test_deep_nesting_rejected(self) -> None:
        node: dict[str, Any] = {"type": "string"}
        for _ in range(10):
            node = {"type": "object", "properties": {"x": node}}
        schema = {"type": "object", "additionalProperties": False, "properties": {"root": node}}
        with pytest.raises(ToolSpecInvalid, match="invalid"):
            validate_spec(make_spec(input_schema=schema), "admin")

    @pytest.mark.parametrize("name", ["crm", "crm__x.y", "CRM.get", "crm.get-account", "a." + "b" * 70])
    def test_bad_names(self, name: str) -> None:
        with pytest.raises(ToolSpecInvalid):
            validate_spec(make_spec(name=name), "admin")

    @pytest.mark.parametrize(
        "field",
        [
            {"retry_owner": "tool"},
            {"interruptible": True},
            {"max_response_bytes": 2048},
            {"effect_classifier": "x:y"},
        ],
    )
    @pytest.mark.parametrize("origin", ["admin", "mcp", "openapi"])
    def test_capabilities_only_from_native(self, field: dict[str, Any], origin: Any) -> None:
        with pytest.raises(ToolSpecInvalid, match="invalid") as info:
            validate_spec(make_spec(**field), origin)
        assert "capabilities" in info.value.details["errors"][0]

    def test_isolated_runtime_requires_installed_native_handler(self) -> None:
        validate_spec(make_spec(source=ToolSource.NATIVE, runtime="isolated"), "native")
        with pytest.raises(ToolSpecInvalid):
            validate_spec(make_spec(runtime="isolated"), "openapi")

    def test_credential_patterns_native_only(self) -> None:
        validate_spec(make_spec(source=ToolSource.NATIVE, credential_refs=["web_*"]), "native")
        with pytest.raises(ToolSpecInvalid):
            validate_spec(make_spec(credential_refs=["web_*"]), "openapi")
        with pytest.raises(ToolSpecInvalid):
            validate_spec(make_spec(credential_refs=["a", "b"]), "mcp")

    def test_capabilities_change_hash(self) -> None:
        base = make_spec(source=ToolSource.NATIVE)
        assert (
            base.compute_schema_hash()
            != base.model_copy(update={"interruptible": True}).compute_schema_hash()
        )
        assert (
            base.compute_schema_hash()
            == base.model_copy(update={"tags": ["x"], "status": "deprecated"}).compute_schema_hash()
        )

    def test_credential_ref_matching(self) -> None:
        spec = make_spec(credential_refs=["web_*", "crm_api"])
        assert spec.allows_credential("web_brave") and spec.allows_credential("crm_api")
        assert not spec.allows_credential("crm_other")


class TestArgsAndRedaction:
    def test_errors_use_json_pointers(self) -> None:
        spec = make_spec(
            input_schema={
                "type": "object",
                "additionalProperties": False,
                "properties": {
                    "items": {
                        "type": "array",
                        "items": {"type": "object", "properties": {"n": {"type": "integer"}}},
                    }
                },
            }
        )
        with pytest.raises(ToolArgsInvalid) as info:
            validate_args(spec, {"items": [{"n": 1}, {"n": "x"}]})
        assert info.value.details["errors"][0]["pointer"] == "/items/1/n"

    def test_redact(self) -> None:
        args = {"card": {"number": "4111"}, "list": ["a", "b"], "keep": 1}
        out = redact(args, ["/card/number", "/list/1", "/missing/x"])
        assert out == {"card": {"number": "[REDACTED]"}, "list": ["a", "[REDACTED]"], "keep": 1}
        assert args["card"]["number"] == "4111"


class TestNamesAndRefs:
    @pytest.mark.parametrize("name", ["web.search", "crm.get_account", "mcp.files.read_file"])
    def test_llm_name_round_trip(self, name: str) -> None:
        assert from_llm_name(to_llm_name(name)) == name

    def test_llm_tools_prefix_side_effect(self) -> None:
        tool = to_llm_tools([make_spec(side_effect=SideEffect.WRITE)])[0]
        assert tool["function"]["name"] == "crm__get_account"
        assert tool["function"]["description"].startswith("[write] ")

    def test_patterns(self) -> None:
        assert tool_pattern_matches("crm.*", "crm.get_account")
        assert tool_pattern_matches("*", "web.search")
        assert not tool_pattern_matches("crm.*", "crmx.get")
        assert ToolRef.parse("web.search@2") == ToolRef(name="web.search", version=2)

    def test_exec_context_hash(self) -> None:
        assert ExecContext().wire() == {}
        assert ExecContext().hash() != ExecContext(cache="bypass").hash()


class TestRegistry:
    async def test_visibility_between_tenants(self) -> None:
        store = FakeSpecStore(
            make_spec("hub.echo", tenant_id=None, source=ToolSource.NATIVE),
            make_spec("crm.a", tenant_id=TENANT),
            make_spec("crm.b", tenant_id=OTHER_TENANT),
        )
        registry = ToolRegistry(store)
        assert {s.name for s in await registry.list(TENANT)} == {"hub.echo", "crm.a"}
        assert {s.name for s in await registry.list(OTHER_TENANT)} == {"hub.echo", "crm.b"}
        with pytest.raises(NotFound):
            await registry.get(TENANT, "crm.b")

    async def test_upsert_versions_and_shadowing(self) -> None:
        store = FakeSpecStore(make_spec("hub.echo", tenant_id=None, source=ToolSource.NATIVE))
        registry = ToolRegistry(store)
        first, changed = await registry.upsert_tenant(TENANT, make_spec("crm.a"))
        assert changed and first.version == 1
        again, changed = await registry.upsert_tenant(TENANT, make_spec("crm.a"))
        assert not changed and again.version == 1
        second, changed = await registry.upsert_tenant(TENANT, make_spec("crm.a", description="new"))
        assert changed and second.version == 2
        with pytest.raises(ToolNameConflict):
            await registry.upsert_tenant(TENANT, make_spec("hub.echo"))

    async def test_resolve_offered(self) -> None:
        store = FakeSpecStore(make_spec("crm.a"), make_spec("crm.b"), make_spec("web.search", tenant_id=None))
        registry = ToolRegistry(store)
        names = [s.name for s in await registry.resolve_offered(TENANT, ["crm.*", "web.search@1"])]
        assert names == ["crm.a", "crm.b", "web.search"]
        with pytest.raises(AgentSpecInvalid):
            await registry.resolve_offered(TENANT, ["nope.tool"])

    async def test_disabled_invisible_deprecated_callable_by_version(self) -> None:
        store = FakeSpecStore(make_spec("crm.a"))
        registry = ToolRegistry(store, ttl_s=0)
        await registry.set_status(TENANT, "crm.a", "deprecated")
        assert (await registry.get(TENANT, "crm.a", 1)).status == "deprecated"
        await registry.set_status(TENANT, "crm.a", "disabled")
        assert await registry.find(TENANT, "crm.a") is None


class TestNativeTools:
    async def test_builtins_registered_and_synced(self) -> None:
        tools = load_native_tools(entry_points=False)
        assert {"hub.echo", "hub.time_now"} <= set(tools)
        echo = get_native("hub.echo")
        assert echo is not None and echo.spec.input_schema["additionalProperties"] is False
        assert echo.spec.output_schema is not None
        store = FakeSpecStore()
        synced = await sync_native_tools(store, tools)
        assert all(s.changed and s.version == 1 for s in synced)
        assert not any(s.changed for s in await sync_native_tools(store, tools))


class TestCredentials:
    async def test_put_increments_revision_and_describe_reads_no_secret(self) -> None:
        repo = FakeCredentialRepo()
        store = ToolCredentialStore(repo, KeyRing.parse(KeyRing.generate_spec()))
        first = await store.put(
            TENANT, "web_brave", "api_key", {"value": "k", "header": "X-Subscription-Token"}, "admin"
        )
        second = await store.put(TENANT, "web_brave", "api_key", {"value": "k2"}, "admin")
        assert (first.revision, second.revision) == (1, 2)
        described = await store.describe(TENANT, ["web_*", "crm"])
        assert set(described) == {"web_brave"} and described["web_brave"].kind == "api_key"
        assert repo.ciphertext_reads == 0
        assert b"k2" not in repo.rows[(TENANT, "web_brave")][0]

    async def test_secret_shape_checked(self) -> None:
        store = ToolCredentialStore(FakeCredentialRepo(), KeyRing.parse(KeyRing.generate_spec()))
        with pytest.raises(HubValidationError):
            await store.put(TENANT, "crm", "basic", {"token": "x"}, "admin")
        with pytest.raises(HubValidationError):
            await store.put(TENANT, "Bad-Name", "bearer", {"token": "x"}, "admin")


class FakeConnector:
    def __init__(self, tools: list[McpToolInfo]) -> None:
        self.tools = tools

    async def list_tools(self, server: Any, headers: Any) -> list[McpToolInfo]:
        return self.tools

    async def call_tool(self, *args: Any, **kwargs: Any) -> McpCallResult:
        return McpCallResult(is_error=False, content=[])


class TestMcpSource:
    async def test_sync_add_change_remove(self) -> None:
        registry = ToolRegistry(FakeSpecStore(), ttl_s=0)
        server = mcp_server(
            TENANT,
            tool_overrides={"delete_file": {"side_effect": "destructive"}, "secret": {"enabled": False}},
        )
        tools = [
            McpToolInfo("read_file", "Read", {"type": "object", "properties": {"path": {"type": "string"}}}),
            McpToolInfo("delete_file", "Delete", {"type": "object", "properties": {}}),
            McpToolInfo("secret", "x", {"type": "object"}),
        ]
        summary = await sync_server(registry, server, FakeConnector(tools), {})
        assert sorted(summary.added) == ["mcp.files.delete_file", "mcp.files.read_file"]
        assert "secret" in summary.skipped
        read = await registry.get(TENANT, "mcp.files.read_file")
        assert read.side_effect == SideEffect.WRITE and read.source_config["tool_name"] == "read_file"
        assert (await registry.get(TENANT, "mcp.files.delete_file")).side_effect == SideEffect.DESTRUCTIVE

        tools[0] = McpToolInfo("read_file", "Read v2", tools[0].input_schema)
        summary = await sync_server(registry, server, FakeConnector(tools[:1]), {})
        assert summary.updated == ["mcp.files.read_file"] and summary.deprecated == ["mcp.files.delete_file"]

    def test_name_mapping(self) -> None:
        assert hub_tool_name("files", "Read-File") == "mcp.files.read_file"
        assert hub_tool_name("files", "9lives") is None


class TestOpenApiSource:
    DOC: dict[str, Any] = {
        "openapi": "3.0.3",
        "paths": {
            "/accounts/{accountId}": {
                "parameters": [
                    {"name": "accountId", "in": "path", "required": True, "schema": {"type": "string"}}
                ],
                "get": {"operationId": "getAccount", "summary": "Get account"},
                "patch": {
                    "operationId": "updateAccount",
                    "requestBody": {
                        "required": True,
                        "content": {"application/json": {"schema": {"$ref": "#/components/schemas/Patch"}}},
                    },
                },
                "delete": {"operationId": "deleteAccount"},
            }
        },
        "components": {
            "schemas": {
                "Patch": {"type": "object", "properties": {"name": {"type": "string"}}, "required": ["name"]}
            }
        },
    }

    def test_operations_become_tools(self) -> None:
        specs = specs_from_document(
            tenant_id=TENANT,
            service="crm",
            base_url="https://crm.example.com/api/",
            document=self.DOC,
            allowlist=["getAccount", "updateAccount", "deleteAccount"],
            side_effects={"deleteAccount": "destructive"},
            credential_ref="crm_api",
        )
        by_name = {s.name: s for s in specs}
        get, update, delete = (
            by_name["api.crm.get_account"],
            by_name["api.crm.update_account"],
            by_name["api.crm.delete_account"],
        )
        assert get.side_effect == SideEffect.READ and update.side_effect == SideEffect.WRITE
        assert delete.side_effect == SideEffect.DESTRUCTIVE
        assert update.input_schema["required"] == ["accountId", "name"]
        assert update.source_config["locations"] == {"accountId": "path", "name": "body"}
        for spec in specs:
            validate_spec(spec, "openapi")

    def test_unknown_operation_rejected(self) -> None:
        with pytest.raises(ToolSpecInvalid):
            specs_from_document(
                tenant_id=TENANT, service="crm", base_url="https://x", document=self.DOC, allowlist=["nope"]
            )
