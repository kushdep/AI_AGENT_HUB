"""DirectModelClient (HUB_LLM_BACKEND=direct): one OpenAI-compatible endpoint, such as a local Ollama."""

from __future__ import annotations

import json
from pathlib import Path
from types import SimpleNamespace
from typing import Any

import httpx
import pytest
import respx
import yaml
from langchain_core.messages import HumanMessage

from agent_hub.common.settings import Settings
from agent_hub.common.specs import AgentSpec, TenantSettings
from agent_hub.llm.aliases import AliasResolver
from agent_hub.llm.client import (
    PLACEHOLDER_API_KEY,
    DirectModelClient,
    LiteLLMModelClient,
    ModelCallCtx,
    StructuredOutputError,
)
from agent_hub.llm.errors import (
    LlmKeyInvalid,
    ModelAliasNotAllowed,
    ModelBadRequest,
    ModelContextExceeded,
    ModelUnavailable,
)
from agent_hub.llm.factory import build_model_client
from agent_hub.registry.service import validate_agent
from agent_hub.workflows.llm import LlmRequest, ModelLlmCaller, schema_model
from fakes import AGENT, TENANT, FakeSettings, principal
from llm_stubs import completion_response, error_response, stream_response

ROOT = Path(__file__).resolve().parents[3]
LOCAL_ALIASES = ROOT / "config/model_aliases.local.yaml"
BASE = "http://ollama:11434/v1"
CHAT = f"{BASE}/chat/completions"
QWEN = {"model": "hub-qwen", "max_tokens": 8192, "temperature": 0, "extra_body": {"reasoning_effort": "none"}}
ALIASES = AliasResolver.from_dict(
    {
        "aliases": {
            "default": QWEN,
            "fast": QWEN,
            "embed": {"model": "nomic-embed-text", "kind": "embedding"},
        }
    }
)
MESSAGES = [HumanMessage("Invoice INV-7, total 12.50")]
INVOICE = schema_model(
    {"type": "object", "properties": {"invoice_number": {"type": "string"}, "total": {"type": "number"}}},
    name="Invoice",
)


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
def client(sleeps: list[float]) -> DirectModelClient:
    async def fake_sleep(seconds: float) -> None:
        sleeps.append(seconds)

    return DirectModelClient(
        base_url=BASE,
        aliases=ALIASES,
        settings=FakeSettings(allowed_model_aliases=["default", "fast", "embed"]),
        http=httpx.AsyncClient(),
        sleep=fake_sleep,
    )


def body_of(route: respx.Route, call: int = 0) -> dict[str, Any]:
    body: dict[str, Any] = json.loads(route.calls[call].request.content)
    return body


class TestStream:
    @respx.mock
    async def test_fixed_key_alias_fields_and_no_litellm_fields(self, client: DirectModelClient) -> None:
        # The LiteLLM cost and call-id headers are ignored: direct calls always cost 0.
        route = respx.post(CHAT).mock(return_value=stream_response(["Hel", "lo"], model="hub-qwen"))
        result = await client.stream(ctx(), "default", MESSAGES)
        assert result.message.content == "Hello"
        assert result.usage == {"input_tokens": 7, "output_tokens": 3, "llm_calls": 1, "cost_usd": 0.0}
        assert result.model == "hub-qwen" and result.litellm_call_id is None

        request = route.calls[0].request
        assert request.headers["authorization"] == f"Bearer {PLACEHOLDER_API_KEY}"
        assert request.headers["x-request-id"] == "req-abc"
        body = body_of(route)
        assert body["model"] == "hub-qwen" and body["stream"] is True
        assert body["max_tokens"] == 8192 and "max_completion_tokens" not in body
        assert body["temperature"] == 0 and body["reasoning_effort"] == "none"
        assert body["stream_options"] == {"include_usage": True}
        assert "metadata" not in body and "user" not in body

    @respx.mock
    async def test_configured_api_key_is_sent(self) -> None:
        route = respx.post(CHAT).mock(return_value=stream_response(["ok"]))
        client = DirectModelClient(
            base_url=BASE,
            api_key="sk-local",
            aliases=ALIASES,
            settings=FakeSettings(allowed_model_aliases=["default"]),
            http=httpx.AsyncClient(),
        )
        await client.stream(ctx(request_id=None), "default", MESSAGES)
        assert route.calls[0].request.headers["authorization"] == "Bearer sk-local"
        assert "x-request-id" not in route.calls[0].request.headers
        await client.aclose()

    @respx.mock
    async def test_an_alias_with_its_own_base_url_goes_there(self) -> None:
        # Text on the GPU server, images on a vision model elsewhere (LM Studio on the Mac).
        server = respx.post(CHAT).mock(return_value=stream_response(["text"]))
        mac = respx.post("http://mac:1234/v1/chat/completions").mock(return_value=stream_response(["image"]))
        aliases = AliasResolver.from_dict(
            {"aliases": {"default": QWEN, "vision": {"model": "vl", "base_url": "http://mac:1234/v1/"}}}
        )
        client = DirectModelClient(
            base_url=BASE,
            aliases=aliases,
            settings=FakeSettings(allowed_model_aliases=["default", "vision"]),
            http=httpx.AsyncClient(),
        )
        assert (await client.stream(ctx(), "vision", MESSAGES)).message.content == "image"
        assert (await client.stream(ctx(), "default", MESSAGES)).message.content == "text"
        assert body_of(mac)["model"] == "vl" and body_of(server)["model"] == "hub-qwen"
        await client.aclose()

    @respx.mock
    async def test_rejected_key_is_not_retried(self, client: DirectModelClient) -> None:
        route = respx.post(CHAT).mock(return_value=error_response(401))
        with pytest.raises(LlmKeyInvalid, match="rejected the API key"):
            await client.stream(ctx(), "default", MESSAGES)
        assert route.call_count == 1

    @respx.mock
    async def test_unavailable_endpoint_is_retried_then_fails(
        self, client: DirectModelClient, sleeps: list[float]
    ) -> None:
        respx.post(CHAT).mock(
            side_effect=[error_response(503), httpx.ConnectError("refused"), error_response(503)]
        )
        with pytest.raises(ModelUnavailable, match="Model endpoint is unavailable") as info:
            await client.stream(ctx(), "default", MESSAGES)
        assert info.value.retryable and sleeps == [0.5, 1.5]

    @respx.mock
    async def test_context_overflow_is_named_and_not_retried(
        self, client: DirectModelClient, sleeps: list[float]
    ) -> None:
        lm_studio = (
            "The number of tokens to keep from the initial prompt is greater than the context length. "
            "Try to load the model with a larger context length, or provide a shorter input"
        )
        route = respx.post(CHAT).mock(return_value=httpx.Response(400, json={"error": lm_studio}))
        with pytest.raises(ModelContextExceeded) as info:
            await client.stream(ctx(), "default", MESSAGES)
        error = info.value
        assert error.code == "MODEL_CONTEXT_EXCEEDED" and error.status == 400 and not error.retryable
        assert "longer than the default model's context window (hub-qwen)" in error.message
        assert lm_studio in error.message and error.details["reason"] == lm_studio
        assert route.call_count == 1 and sleeps == []

    @respx.mock
    async def test_context_overflow_inside_a_stream_is_named(
        self, client: DirectModelClient, sleeps: list[float]
    ) -> None:
        # LM Studio answers a streamed call with HTTP 200 and an error event instead of a 400.
        event = {"error": {"message": "The number of tokens to keep ... is greater than the context length."}}
        route = respx.post(CHAT).mock(
            return_value=httpx.Response(
                200, headers={"content-type": "text/event-stream"}, content=f"data: {json.dumps(event)}\n\n"
            )
        )
        with pytest.raises(ModelContextExceeded, match="context window"):
            await client.stream(ctx(), "default", MESSAGES)
        assert route.call_count == 1 and sleeps == []

    @respx.mock
    async def test_other_rejections_carry_the_server_reason(self, client: DirectModelClient) -> None:
        respx.post(CHAT).mock(return_value=error_response(400, "Unsupported value: 'response_format'"))
        with pytest.raises(ModelBadRequest) as info:
            await client.stream(ctx(), "default", MESSAGES)
        assert info.value.code == "MODEL_BAD_REQUEST"
        assert info.value.message == "Model rejected the request: Unsupported value: 'response_format'"

    @respx.mock
    async def test_unavailable_says_why(self, client: DirectModelClient) -> None:
        respx.post(CHAT).mock(side_effect=httpx.ConnectError("refused"))
        with pytest.raises(ModelUnavailable) as info:
            await client.stream(ctx(), "default", MESSAGES)
        assert "cannot connect to the model server" in info.value.message
        assert info.value.details["base_url"] == BASE
        respx.post(CHAT).mock(return_value=error_response(503, "Model is loading"))
        with pytest.raises(ModelUnavailable) as busy:
            await client.stream(ctx(), "default", MESSAGES)
        assert "HTTP 503: Model is loading" in busy.value.message

    async def test_disallowed_alias_never_calls_the_endpoint(self, client: DirectModelClient) -> None:
        with respx.mock(assert_all_called=False) as mock:
            route = mock.post(CHAT)
            with pytest.raises(ModelAliasNotAllowed):
                await client.stream(ctx(), "vision", MESSAGES)
            assert route.call_count == 0


class TestStructured:
    @respx.mock
    async def test_json_schema_request_and_cost_zero(self, client: DirectModelClient) -> None:
        route = respx.post(CHAT).mock(
            return_value=completion_response(
                '{"invoice_number": "INV-7", "total": 12.5}',
                model="hub-qwen",
                headers={"x-litellm-response-cost": "0.9"},
            )
        )
        parsed, usage = await client.structured(ctx(), "fast", MESSAGES, INVOICE)
        assert parsed.model_dump() == {"invoice_number": "INV-7", "total": 12.5}
        assert usage == {"input_tokens": 11, "output_tokens": 5, "llm_calls": 1, "cost_usd": 0.0}

        body = body_of(route)
        response_format = body["response_format"]
        assert response_format["type"] == "json_schema" and response_format["json_schema"]["strict"] is True
        assert set(response_format["json_schema"]["schema"]["properties"]) == {"invoice_number", "total"}
        # Alias fields and the request id reach structured calls too.
        assert body["reasoning_effort"] == "none" and body["max_tokens"] == 8192
        assert "max_completion_tokens" not in body and "metadata" not in body and "user" not in body
        assert route.calls[0].request.headers["x-request-id"] == "req-abc"

    @respx.mock
    async def test_invalid_json_is_repaired_once(self, client: DirectModelClient) -> None:
        route = respx.post(CHAT).mock(
            side_effect=[
                completion_response('{"invoice_number": "INV-7"'),
                completion_response('{"invoice_number": "INV-7", "total": null}'),
            ]
        )
        parsed, usage = await client.structured(ctx(), "fast", MESSAGES, INVOICE)
        assert parsed.model_dump() == {"invoice_number": "INV-7", "total": None}
        assert usage["llm_calls"] == 2
        repair = body_of(route, 1)["messages"][-1]
        assert repair["role"] == "user" and repair["content"].startswith("The output was invalid")

    @respx.mock
    async def test_invalid_twice_is_structured_output_invalid(self, client: DirectModelClient) -> None:
        route = respx.post(CHAT).mock(return_value=completion_response('{"invoice_number": 7}'))
        with pytest.raises(StructuredOutputError) as info:
            await client.structured(ctx(), "fast", MESSAGES, INVOICE)
        assert info.value.code == "STRUCTURED_OUTPUT_INVALID" and route.call_count == 2

    @respx.mock
    async def test_output_cut_at_max_tokens_is_not_retried(self, client: DirectModelClient) -> None:
        route = respx.post(CHAT).mock(
            return_value=completion_response(
                '{"invoice_number": "IN', finish_reason="length", completion=8192
            )
        )
        with pytest.raises(StructuredOutputError, match="max_tokens") as info:
            await client.structured(ctx(), "fast", MESSAGES, INVOICE)
        assert route.call_count == 1
        assert info.value.details["usage"]["output_tokens"] == 8192


class TestEmbedAndProbe:
    @respx.mock
    async def test_embeddings_send_no_litellm_fields(self, client: DirectModelClient) -> None:
        route = respx.post(f"{BASE}/embeddings").mock(
            return_value=httpx.Response(
                200,
                json={"data": [{"index": 0, "embedding": [0.1, 0.2]}], "usage": {"prompt_tokens": 3}},
                headers={"x-litellm-response-cost": "0.5"},
            )
        )
        vectors, usage = await client.embed(ctx(), "embed", ["hello"])
        assert vectors == [[0.1, 0.2]] and usage["cost_usd"] == 0.0 and usage["input_tokens"] == 3
        assert body_of(route) == {"model": "nomic-embed-text", "input": ["hello"]}
        assert route.calls[0].request.headers["authorization"] == f"Bearer {PLACEHOLDER_API_KEY}"

    def test_readiness_probe_lists_models(self, client: DirectModelClient) -> None:
        probe = client.readiness_probe()
        assert probe.name == "llm" and probe.url == f"{BASE}/models"
        assert probe.headers == {"Authorization": f"Bearer {PLACEHOLDER_API_KEY}"}


class TestLocalSetup:
    def test_local_alias_file(self) -> None:
        local = AliasResolver.load(LOCAL_ALIASES)
        assert sorted(local.names) == ["default", "fast", "vision"]
        tenant = TenantSettings(allowed_model_aliases=["default", "fast", "vision"])
        for alias in local.names:
            resolved = local.resolve(alias, tenant=tenant)
            assert resolved.model == "hub-qwen" and resolved.temperature == 0
            assert resolved.extra_body == {"reasoning_effort": "none"}
            assert local.tokenizer(alias) == "cl100k_base"  # the vocabulary baked into the image

    def test_document_extractor_publishes_against_local_aliases(self) -> None:
        spec = AgentSpec.parse(yaml.safe_load((ROOT / "config/agents/document-extractor.yaml").read_text()))
        tenant = TenantSettings(allowed_model_aliases=["default", "fast", "vision"])
        validate_agent(spec, tenant, AliasResolver.load(LOCAL_ALIASES), ["chat"])

    def test_extra_body_must_be_a_mapping(self) -> None:
        with pytest.raises(ValueError, match="extra_body"):
            AliasResolver.from_dict({"aliases": {"x": {"model": "m", "extra_body": ["think", False]}}})

    @respx.mock
    async def test_document_extractor_answers_structured_request(self) -> None:
        """Phase 1 acceptance shape, with the HTTP server faked: no LiteLLM, no agent key."""
        spec = AgentSpec.parse(yaml.safe_load((ROOT / "config/agents/document-extractor.yaml").read_text()))

        class Agents:
            async def get_enabled(self, tenant_id: str, agent_id: str) -> Any:
                assert agent_id == "platform:document-extractor"
                return SimpleNamespace(agent=SimpleNamespace(id="agt_doc"), version=1, spec=spec.document())

        route = respx.post(CHAT).mock(
            return_value=completion_response(
                '{"invoice_number": "INV-7", "total_amount": 12.5}', model="hub-qwen"
            )
        )
        models = DirectModelClient(
            base_url=BASE,
            aliases=AliasResolver.load(LOCAL_ALIASES),
            settings=FakeSettings(allowed_model_aliases=["default", "fast", "vision"]),
            http=httpx.AsyncClient(),
        )
        answer = await ModelLlmCaller(models, Agents()).call(
            principal(),
            LlmRequest(
                agent="platform:document-extractor",
                model="fast",
                system="Extract the fields.",
                prompt="Invoice INV-7. Total 12.50",
                output_schema={
                    "type": "object",
                    "properties": {"invoice_number": {"type": "string"}, "total_amount": {"type": "number"}},
                },
            ),
        )
        await models.aclose()
        assert answer.result == {"invoice_number": "INV-7", "total_amount": 12.5}
        assert answer.usage["cost_usd"] == 0.0
        body = body_of(route)
        assert body["model"] == "hub-qwen" and body["temperature"] == 0
        assert body["reasoning_effort"] == "none" and body["response_format"]["type"] == "json_schema"
        assert [m["role"] for m in body["messages"]] == ["system", "user"]


class StaticKeySource:
    async def get_secret(self, tenant_id: str, agent_id: str) -> tuple[str, str]:
        return "key_1", "sk-agent-1"

    def drop_cached(self, tenant_id: str, agent_id: str) -> None:
        return None


class TestFactory:
    @pytest.fixture(autouse=True)
    def clean_env(self, monkeypatch: pytest.MonkeyPatch) -> None:
        for name in (
            "HUB_LLM_BACKEND",
            "HUB_LLM_BASE_URL",
            "HUB_LLM_API_KEY",
            "HUB_LLM_READ_TIMEOUT_S",
            "HUB_LLM_STREAM_IDLE_TIMEOUT_S",
        ):
            monkeypatch.delenv(name, raising=False)

    async def test_direct_backend_builds_direct_client(self) -> None:
        settings = Settings(llm_backend="direct", llm_base_url=BASE + "/", model_aliases_path=LOCAL_ALIASES)
        models = build_model_client(settings, FakeSettings(), keys=StaticKeySource())
        assert isinstance(models, DirectModelClient)
        assert models.readiness_probe().url == f"{BASE}/models"
        assert models._timeout.read == 300 and models._idle_timeout == 120
        await models.aclose()

    async def test_litellm_backend_is_the_default(self) -> None:
        settings = Settings(model_aliases_path=ROOT / "config/model_aliases.yaml")
        models = build_model_client(settings, FakeSettings(), keys=StaticKeySource())
        assert isinstance(models, LiteLLMModelClient)
        assert models.readiness_probe().url == "http://litellm:4000/health/liveliness"
        assert models._timeout.read == 120 and models._idle_timeout == 60
        await models.aclose()

    def test_direct_backend_needs_a_base_url(self) -> None:
        with pytest.raises(RuntimeError, match="HUB_LLM_BASE_URL"):
            build_model_client(Settings(llm_backend="direct"), FakeSettings(), keys=StaticKeySource())
