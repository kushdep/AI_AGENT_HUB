from __future__ import annotations

from types import SimpleNamespace
from typing import Any

import httpx
import pytest
import respx
from langchain_core.messages import HumanMessage

from agent_hub.common.errors import AgentSpecInvalid, HubError
from agent_hub.common.specs import TenantSettings
from agent_hub.graphs.context import GraphDeps, RunContext
from agent_hub.graphs.nodes.compact import prepare_context
from agent_hub.knowledge.citations import validate_citations
from agent_hub.knowledge.service import KnowledgeService, chunk_text, validate_vectors
from agent_hub.llm.aliases import AliasResolver
from agent_hub.llm.client import LiteLLMModelClient, ModelCallCtx, ModelResult
from agent_hub.registry.service import validate_agent
from fakes import AGENT, TENANT, FakeSettings, RecordingPublisher, agent_spec
from llm_stubs import StaticKeys


@pytest.mark.parametrize("vectors", [[[1]], [[float("nan"), 1]], [[0, 0]], [], [[True, 1]]])
def test_rejects_invalid_embeddings(vectors: Any) -> None:
    with pytest.raises(HubError):
        validate_vectors(vectors, 1, 2)


def test_chunking_handles_unicode_and_overlap() -> None:
    text = "こんにちは🙂中文café " * 100
    chunks = chunk_text(text, size=40, overlap=8)
    assert len(chunks) > 1 and all("\ufffd" not in c for c in chunks)
    assert chunks[0] in text and chunks[-1] in text
    with pytest.raises(ValueError):
        chunk_text(text, size=10, overlap=10)


def test_citations_require_real_receipts() -> None:
    citation = "[kb:kbd_123:kch_456]"
    validate_citations("Evidence " + citation, [citation])
    validate_citations("There is no evidence.", [])
    with pytest.raises(HubError, match="not retrieved"):
        validate_citations("Made up [kb:kbd_fake:kch_fake]", [citation])
    with pytest.raises(HubError, match="must cite"):
        validate_citations("Unsupported claim", [citation])


def test_publish_enforces_tenant_bounds_and_aliases() -> None:
    aliases = AliasResolver.from_dict({"aliases": {"default": {"model": "fake"}, "fast": {"model": "fake"}}})
    too_wide = agent_spec(bounds={"max_fanout": 8})
    with pytest.raises(AgentSpecInvalid) as exc:
        validate_agent(too_wide, TenantSettings(), aliases, ["chat"])
    assert exc.value.details["errors"][0]["path"] == "/spec/bounds/max_fanout"
    compact = agent_spec(context={"compact": True})
    with pytest.raises(AgentSpecInvalid):
        validate_agent(compact, TenantSettings(), aliases, ["chat"])


async def test_compaction_summary_is_versioned_and_not_repeated() -> None:
    class Models:
        calls = 0

        async def stream(self, *args: Any, **kw: Any) -> ModelResult:
            self.calls += 1
            return ModelResult(
                message=__import__("langchain_core.messages", fromlist=["AIMessage"]).AIMessage(
                    "Earlier decisions retained."
                ),
                model="fake",
                litellm_call_id=None,
                usage={"input_tokens": 100, "output_tokens": 5, "cost_usd": 0.001, "llm_calls": 1},
            )

    models = Models()
    ctx = RunContext(
        tenant_id=TENANT,
        run_id="run_a",
        request_id="",
        session_id=None,
        user_id="u",
        roles=frozenset(),
        client_app=None,
        agent_id=AGENT,
        agent_version=1,
        attempt=1,
        spec=agent_spec(
            model={"alias": "default", "extra_aliases": ["fast"], "max_output_tokens": 64},
            limits={"context_tokens": 1000},
            context={"compact": True, "summary_tokens": 64},
        ),
        deps=GraphDeps(models=models, events=RecordingPublisher(), cancel=SimpleNamespace()),
    )
    history = [HumanMessage("Earlier details. " * 285), HumanMessage("Recent question")]
    state = {"messages": history}
    first = await prepare_context(ctx, state, "Be useful.")
    assert first["summary"]["version"] == 1 and first["context_start"] == 1
    second = await prepare_context(ctx, {**state, **first}, "Be useful.")
    assert second["summary"] == first["summary"] and models.calls == 1


@respx.mock
async def test_embeddings_use_agent_key_metadata_cost_and_retry() -> None:
    sleeps = []

    async def sleep(value: float) -> None:
        sleeps.append(value)

    http = httpx.AsyncClient()
    client = LiteLLMModelClient(
        base_url="http://litellm:4000",
        aliases=AliasResolver.from_dict(
            {"aliases": {"embed": {"model": "embed-model", "kind": "embedding"}}}
        ),
        keys=StaticKeys(),
        settings=FakeSettings(allowed_model_aliases=["embed"]),
        http=http,
        sleep=sleep,
    )
    route = respx.post("http://litellm:4000/embeddings").mock(
        side_effect=[
            httpx.Response(503, json={"error": {"message": "unavailable"}}),
            httpx.Response(
                200,
                json={"data": [{"index": 0, "embedding": [0.1, 0.2]}], "usage": {"prompt_tokens": 3}},
                headers={"x-litellm-response-cost": "0.0002"},
            ),
        ]
    )
    ctx = ModelCallCtx(
        tenant_id=TENANT,
        agent_id=AGENT,
        run_id=None,
        request_id="req_a",
        user_id_hash="user-hash",
        trace_id=None,
    )
    vectors, usage = await client.embed(ctx, "embed", ["hello"])
    assert vectors == [[0.1, 0.2]] and usage["cost_usd"] == 0.0002
    assert sleeps == [0.5] and route.call_count == 2
    assert route.calls[-1].request.headers["authorization"] == "Bearer sk-agent-1"
    await client.aclose()


@respx.mock
async def test_embeddings_reject_wrong_cardinality() -> None:
    client = LiteLLMModelClient(
        base_url="http://litellm:4000",
        aliases=AliasResolver.from_dict({"aliases": {"embed": {"model": "embed-model"}}}),
        keys=StaticKeys(),
        settings=FakeSettings(allowed_model_aliases=["embed"]),
        http=httpx.AsyncClient(),
    )
    respx.post("http://litellm:4000/embeddings").mock(
        return_value=httpx.Response(200, json={"data": [], "usage": {"prompt_tokens": 0}})
    )
    ctx = ModelCallCtx(
        tenant_id=TENANT, agent_id=AGENT, run_id=None, request_id=None, user_id_hash="user", trace_id=None
    )
    with pytest.raises(HubError):
        await client.embed(ctx, "embed", ["hello"])
    await client.aclose()


async def test_deleted_document_job_does_not_call_provider() -> None:
    class Store:
        async def document(self, *args: Any) -> dict:
            return {"generation": 2, "status": "deleted"}

    service = KnowledgeService(Store(), None, None, None, None)
    await service.ingest(TENANT, "kbd_a", 1)
    await service.ingest(TENANT, "kbd_a", 2)


@pytest.mark.parametrize("blocked", [False, True])
async def test_control_graphs_apply_guardrail_results(blocked: bool) -> None:
    from agent_hub.graphs.templates.multi import guarded
    from agent_hub.guardrails.models import GuardResult, GuardStage

    class Guards:
        async def run(self, *args: Any) -> GuardResult:
            return GuardResult(action="block" if blocked else "redact", text="redacted")

    ctx = SimpleNamespace(
        tenant_id=TENANT,
        run_id="run_a",
        user_id="user",
        agent_id=AGENT,
        deps=SimpleNamespace(guards=Guards()),
    )
    if blocked:
        with pytest.raises(HubError) as exc:
            await guarded(ctx, "private", GuardStage.input)
        assert exc.value.code == "INPUT_BLOCKED"
    else:
        assert await guarded(ctx, "private", GuardStage.output) == "redacted"
