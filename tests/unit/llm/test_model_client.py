from __future__ import annotations

import json
from typing import Any

import httpx
import pytest
import respx
from langchain_core.messages import HumanMessage

from agent_hub.common.specs import TenantSettings
from agent_hub.llm.aliases import AliasResolver
from agent_hub.llm.client import LiteLLMModelClient, ModelCallCtx, StructuredOutputError
from agent_hub.llm.errors import (
    BudgetExceeded,
    LlmKeyInvalid,
    ModelAliasNotAllowed,
    ModelBadRequest,
    ModelContentFiltered,
    ModelRateLimited,
    ModelUnavailable,
)
from agent_hub.workflows.llm import schema_model
from fakes import AGENT, TENANT, FakeSettings, agent_spec
from llm_stubs import ALIASES, StaticKeys, completion_response, error_response, stream_response

BASE = "http://litellm:4000"
URL = f"{BASE}/chat/completions"


def ctx(**kw: Any) -> ModelCallCtx:
    values: dict[str, Any] = {
        "tenant_id": TENANT,
        "agent_id": AGENT,
        "run_id": "run_1",
        "request_id": "req-abc",
        "user_id_hash": "hash16",
        "trace_id": "trace-1",
    }
    values.update(kw)
    return ModelCallCtx(**values)


@pytest.fixture
def sleeps() -> list[float]:
    return []


@pytest.fixture
def keys() -> StaticKeys:
    return StaticKeys()


@pytest.fixture
def client(sleeps: list[float], keys: StaticKeys) -> LiteLLMModelClient:
    async def fake_sleep(seconds: float) -> None:
        sleeps.append(seconds)

    return LiteLLMModelClient(
        base_url=BASE,
        aliases=ALIASES,
        keys=keys,  # type: ignore[arg-type]
        settings=FakeSettings(allowed_model_aliases=["default", "fast"]),
        http=httpx.AsyncClient(),
        sleep=fake_sleep,
    )


MESSAGES = [HumanMessage("hello")]


class TestAliases:
    def test_merge_order(self) -> None:
        tenant = TenantSettings(allowed_model_aliases=["default", "fast"])
        spec = agent_spec(model={"alias": "default", "temperature": 0.4, "extra_aliases": ["fast"]})
        resolved = ALIASES.resolve("default", tenant=tenant, spec=spec, max_tokens=100)
        assert (resolved.model, resolved.temperature, resolved.max_tokens) == ("gpt-4o", 0.4, 100)
        assert ALIASES.resolve("fast", tenant=tenant, spec=spec).temperature == 0.4

    def test_alias_must_be_allowed_for_tenant_and_agent(self) -> None:
        tenant = TenantSettings(allowed_model_aliases=["default"])
        with pytest.raises(ModelAliasNotAllowed):
            ALIASES.resolve("smart", tenant=tenant)
        with pytest.raises(ModelAliasNotAllowed):
            ALIASES.resolve("default", tenant=TenantSettings(allowed_model_aliases=["fast"]))
        with pytest.raises(ModelAliasNotAllowed):
            ALIASES.resolve("fast", tenant=TenantSettings(), spec=agent_spec())

    def test_models_for_key_provisioning(self) -> None:
        assert ALIASES.models(["default", "fast", "missing"]) == ["gpt-4o", "gpt-4o-mini"]


class TestStream:
    @respx.mock
    async def test_streams_tokens_and_reports_usage_and_correlation(self, client: LiteLLMModelClient) -> None:
        route = respx.post(URL).mock(return_value=stream_response(["Hel", "lo"]))
        tokens: list[str] = []

        async def on_token(text: str) -> None:
            tokens.append(text)

        result = await client.stream(ctx(), "default", MESSAGES, on_token=on_token)
        assert tokens == ["Hel", "lo"]
        assert result.message.content == "Hello"
        assert result.usage == {"input_tokens": 7, "output_tokens": 3, "llm_calls": 1, "cost_usd": 0.0025}
        assert result.litellm_call_id == "call-1"

        request = route.calls[0].request
        assert request.headers["authorization"] == "Bearer sk-agent-1"
        assert request.headers["x-request-id"] == "req-abc"
        body = json.loads(request.content)
        assert body["model"] == "gpt-4o" and body["stream"] is True
        assert body["max_completion_tokens"] == 4096
        assert body["stream_options"] == {"include_usage": True}
        assert body["user"] == "hash16"
        assert body["metadata"]["request_id"] == "req-abc"
        assert body["metadata"]["tenant_id"] == TENANT and body["metadata"]["run_id"] == "run_1"

    @respx.mock
    async def test_no_request_id_header_when_absent(self, client: LiteLLMModelClient) -> None:
        route = respx.post(URL).mock(return_value=stream_response(["x"]))
        await client.stream(ctx(request_id=None), "default", MESSAGES)
        assert "x-request-id" not in route.calls[0].request.headers

    @respx.mock
    async def test_5xx_retried_with_backoff(self, client: LiteLLMModelClient, sleeps: list[float]) -> None:
        respx.post(URL).mock(side_effect=[error_response(503), error_response(502), stream_response(["ok"])])
        result = await client.stream(ctx(), "default", MESSAGES)
        assert result.message.content == "ok"
        assert sleeps == [0.5, 1.5]

    @respx.mock
    async def test_5xx_exhausted(self, client: LiteLLMModelClient) -> None:
        respx.post(URL).mock(return_value=error_response(503))
        with pytest.raises(ModelUnavailable) as info:
            await client.stream(ctx(), "default", MESSAGES)
        assert info.value.retryable

    @respx.mock
    async def test_connection_error_is_unavailable(self, client: LiteLLMModelClient) -> None:
        respx.post(URL).mock(side_effect=httpx.ConnectError("refused"))
        with pytest.raises(ModelUnavailable):
            await client.stream(ctx(), "default", MESSAGES)

    @respx.mock
    async def test_401_reloads_key_once(self, client: LiteLLMModelClient, keys: StaticKeys) -> None:
        route = respx.post(URL).mock(side_effect=[error_response(401), stream_response(["ok"])])
        await client.stream(ctx(), "default", MESSAGES)
        assert keys.dropped == 1 and route.call_count == 2

    @respx.mock
    async def test_401_twice_is_key_invalid(self, client: LiteLLMModelClient) -> None:
        respx.post(URL).mock(return_value=error_response(401))
        with pytest.raises(LlmKeyInvalid):
            await client.stream(ctx(), "default", MESSAGES)

    @respx.mock
    async def test_429_retry_after_honoured_once(
        self, client: LiteLLMModelClient, sleeps: list[float]
    ) -> None:
        respx.post(URL).mock(
            side_effect=[error_response(429, "slow", {"retry-after": "30"}), error_response(429, "slow")]
        )
        with pytest.raises(ModelRateLimited):
            await client.stream(ctx(), "default", MESSAGES)
        assert sleeps == [10.0]

    @respx.mock
    async def test_budget_exceeded_not_retried(self, client: LiteLLMModelClient, sleeps: list[float]) -> None:
        respx.post(URL).mock(return_value=error_response(429, "ExceededBudget: team max_budget reached"))
        with pytest.raises(BudgetExceeded) as info:
            await client.stream(ctx(), "default", MESSAGES)
        assert info.value.code == "TENANT_BUDGET_EXCEEDED" and sleeps == []

    @respx.mock
    async def test_400_classification(self, client: LiteLLMModelClient) -> None:
        respx.post(URL).mock(return_value=error_response(400, "content_policy_violation"))
        with pytest.raises(ModelContentFiltered):
            await client.stream(ctx(), "default", MESSAGES)
        respx.post(URL).mock(return_value=error_response(400, "bad param"))
        with pytest.raises(ModelBadRequest):
            await client.stream(ctx(), "default", MESSAGES)

    async def test_disallowed_alias_never_calls_litellm(self, client: LiteLLMModelClient) -> None:
        with respx.mock(assert_all_called=False) as mock:
            route = mock.post(URL)
            with pytest.raises(ModelAliasNotAllowed):
                await client.stream(ctx(), "smart", MESSAGES)
            assert route.call_count == 0


class TestStructured:
    @respx.mock
    async def test_sends_correlation_alias_fields_and_reads_cost(self) -> None:
        aliases = AliasResolver.from_dict(
            {
                "aliases": {
                    "default": {
                        "model": "gpt-4o",
                        "max_tokens": 512,
                        "extra_body": {"top_k": 20, "metadata": {"spoofed": True}},
                    }
                }
            }
        )
        client = LiteLLMModelClient(
            base_url=BASE,
            aliases=aliases,
            keys=StaticKeys(),  # type: ignore[arg-type]
            settings=FakeSettings(allowed_model_aliases=["default"]),
            http=httpx.AsyncClient(),
        )
        route = respx.post(URL).mock(
            return_value=completion_response(
                '{"answer": "yes"}', headers={"x-litellm-response-cost": "0.002"}
            )
        )
        schema = schema_model({"type": "object", "properties": {"answer": {"type": "string"}}})
        parsed, usage = await client.structured(ctx(), "default", MESSAGES, schema)
        assert parsed.model_dump() == {"answer": "yes"} and usage["cost_usd"] == 0.002

        request = route.calls[0].request
        assert request.headers["authorization"] == "Bearer sk-agent-1"
        assert request.headers["x-request-id"] == "req-abc"
        body = json.loads(request.content)
        assert body["user"] == "hash16" and body["top_k"] == 20
        # Hub correlation metadata wins over an alias field of the same name.
        assert body["metadata"]["tenant_id"] == TENANT and "spoofed" not in body["metadata"]
        assert body["max_completion_tokens"] == 512 and body["response_format"]["type"] == "json_schema"
        await client.aclose()

    @respx.mock
    async def test_not_strict_lets_the_model_leave_out_fields(self, client: LiteLLMModelClient) -> None:
        route = respx.post(URL).mock(return_value=completion_response('{"items": [{"a": "x"}]}'))
        schema = schema_model(
            {
                "type": "object",
                "properties": {
                    "items": {
                        "type": "array",
                        "items": {
                            "type": "object",
                            "properties": {"a": {"type": "string"}, "b": {"type": "integer"}},
                        },
                    },
                    "note": {"type": "string"},
                },
            },
            optional=True,
        )
        parsed, _ = await client.structured(ctx(), "default", MESSAGES, schema, strict=False)
        # Left-out fields read as null, so the answer has the same shape as a strict one.
        assert parsed.model_dump() == {"items": [{"a": "x", "b": None}], "note": None}
        sent = json.loads(route.calls[0].request.content)["response_format"]["json_schema"]
        assert sent["strict"] is False and sent["schema"]["required"] == ["items"]  # only the array
        assert "strict" not in json.loads(route.calls[0].request.content)

    @respx.mock
    async def test_not_strict_retries_invalid_json_and_stops_at_max_tokens(
        self, client: LiteLLMModelClient
    ) -> None:
        schema = schema_model({"type": "object", "properties": {"n": {"type": "integer"}}}, optional=True)
        route = respx.post(URL).mock(
            side_effect=[completion_response('{"n": "many"}'), completion_response('{"n": 3}')]
        )
        parsed, _ = await client.structured(ctx(), "default", MESSAGES, schema, strict=False)
        assert parsed.model_dump() == {"n": 3} and route.call_count == 2

        route.reset()
        route.mock(side_effect=None, return_value=completion_response('{"n": ', finish_reason="length"))
        with pytest.raises(StructuredOutputError, match="max_tokens"):
            await client.structured(ctx(), "default", MESSAGES, schema, strict=False)
        assert route.call_count == 1  # a second attempt would stop at the same limit
