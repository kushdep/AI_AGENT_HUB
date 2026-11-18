from __future__ import annotations

from typing import Any

import pytest
from langchain_core.messages import AIMessage
from langgraph.checkpoint.memory import InMemorySaver

from agent_hub.common.errors import AgentSpecInvalid, HubError, RateLimited
from agent_hub.common.jsonutil import canonical_json, sha256_hex
from agent_hub.common.run_types import RunMode, empty_usage
from agent_hub.common.specs import R2_FIELDS, AgentSpec
from agent_hub.context.engine import count_tokens, task_brief, window
from agent_hub.graphs.registry import GraphRegistry
from agent_hub.graphs.templates.chat import ChatTemplate
from agent_hub.graphs.templates.multi import (
    OrchestratorTemplate,
    PlanExecuteTemplate,
    RouterTemplate,
    WorkflowTemplate,
)
from agent_hub.llm.client import ModelResult
from agent_hub.runs.manager import RunManager
from agent_hub.runs.models import Claimed
from agent_hub.runs.queue import RunQueue, inflight_key
from agent_hub.worker.executor import RunExecutor
from fakes import (
    AGENT,
    OTHER_TENANT,
    SPEC,
    TENANT,
    FakeAgentStore,
    FakeRunStore,
    FakeSessionStore,
    FakeSettings,
    RecordingPublisher,
    enabled_agent,
    principal,
    tenant_record,
)
from fakes_tree import FakeTree

SPECIALIST = "agt_01cccccccccccccccccccccccc"


def spec(graph: str = "workflow", **parts: Any) -> dict[str, Any]:
    return {
        **SPEC,
        "spec": {
            **SPEC["spec"],
            "graph": graph,
            "model": {"alias": "default", "extra_aliases": ["fast"]},
            **parts,
        },
    }


class Models:
    def __init__(self) -> None:
        self.calls = []
        self.judgments: list[bool] = []

    async def stream(self, ctx: Any, alias: str, messages: Any, **params: Any) -> ModelResult:
        self.calls.append((ctx.agent_id, alias, params))
        return ModelResult(
            message=AIMessage("answer"),
            model="fake",
            litellm_call_id=None,
            usage={"input_tokens": 8, "output_tokens": 2, "llm_calls": 1, "cost_usd": 0.001},
        )

    async def structured(self, ctx: Any, alias: str, messages: Any, schema: Any, **params: Any) -> Any:
        self.calls.append((ctx.agent_id, alias, params))
        if schema.__name__ == "Plan":
            data = {"steps": [{"id": "first", "agent_id": SPECIALIST, "instruction": "answer"}]}
        elif schema.__name__ == "Classification":
            data = {"domain": "unknown", "mode": "react", "confidence": 0.2}
        else:
            data = {"accepted": self.judgments.pop(0) if self.judgments else True, "reason": "checked"}
        return schema.model_validate(data), {
            "input_tokens": 8,
            "output_tokens": 2,
            "llm_calls": 1,
            "cost_usd": 0.001,
        }


class Env:
    def __init__(self, redis: Any, data: dict, **settings: Any) -> None:
        self.runs = FakeRunStore()
        self.sessions = FakeSessionStore()
        self.agents = FakeAgentStore(enabled_agent(spec=data), enabled_agent(SPECIALIST))
        self.settings = FakeSettings(**settings)
        self.queue = RunQueue(redis)
        self.events = RecordingPublisher()
        self.tree = FakeTree(self.runs)
        self.manager = RunManager(
            self.runs, self.sessions, self.agents, self.settings, self.queue, self.events, tree=self.tree
        )
        self.registry = GraphRegistry(InMemorySaver())
        for template in [
            ChatTemplate(),
            WorkflowTemplate(),
            OrchestratorTemplate(),
            PlanExecuteTemplate(),
            RouterTemplate(),
        ]:
            self.registry.register(template)
        self.models = Models()
        self.executor = RunExecutor(
            manager=self.manager,
            queue=self.queue,
            registry=self.registry,
            models=self.models,
            events=self.events,
            specs=self.agents,
            tenants=self,
            sessions=self.sessions,
            settings=self.settings,
            worker_id="w1",
        )

    async def get(self, tenant: str) -> Any:
        return tenant_record(tenant)

    async def create(self, message: str = "hello") -> Any:
        await self.queue.ensure_group()
        return (
            await self.manager.create_run(
                principal(),
                agent_id=AGENT,
                session_id=None,
                input={"message": message},
                mode=RunMode.STREAM,
                metadata={},
                idempotency_key=None,
                request_hash=None,
            )
        ).run

    async def tick(self) -> Any:
        messages = await self.queue.read("w1", count=1, block_ms=0)
        assert messages
        msg = messages[0]
        claimed = await self.manager.claim(msg, "w1")
        assert isinstance(claimed, Claimed)
        await self.executor.execute(claimed.run, msg)
        await self.queue.ack(msg.msg_id)
        return self.runs.rows[msg.run_id]


async def test_single_slot_parent_does_not_deadlock_and_rolls_usage(redis: Any) -> None:
    env = Env(
        redis,
        spec(workflow={"steps": [{"id": "one", "agent_id": SPECIALIST, "instruction": "help"}]}),
        max_concurrent_runs=1,
    )
    root = await env.create()
    waiting = await env.tick()
    assert waiting.status == "waiting_children" and not waiting.finished_at
    assert await env.queue.running_count(TENANT) == 0
    child = await env.tick()
    assert child.status == "succeeded" and child.session_id is None
    assert child.principal == root.principal and child.root_run_id == root.id and child.depth == 1
    final = await env.tick()
    assert final.status == "succeeded" and final.tree_usage["llm_calls"] == 2
    assert final.usage["llm_calls"] == 1
    assert env.models.calls[0][0] == SPECIALIST
    assert "child.started" in env.events.types(root.id) and "child.completed" in env.events.types(root.id)
    assert await redis.zcard(inflight_key(TENANT)) == 0


async def test_child_completion_before_parent_wait_and_duplicate_resume(redis: Any) -> None:
    env = Env(redis, spec(workflow={"steps": [{"id": "one", "agent_id": SPECIALIST, "instruction": "help"}]}))
    root = await env.create()
    [msg] = await env.queue.read("w1", 1, 0)
    claimed = await env.manager.claim(msg, "w1")
    tasks = [{"id": "one", "agent_id": SPECIALIST, "input": {"message": "help"}}]
    children = await env.manager.spawn_children(TENANT, root.id, "wave0", tasks)
    assert children == await env.manager.spawn_children(TENANT, root.id, "wave0", tasks)
    child = await env.tick()
    await env.manager.wait_children(claimed.run, "w1", [child.id], dict(empty_usage()))
    assert env.runs.rows[root.id].status == "queued"
    assert not await env.manager.resume_children(TENANT, root.id)


async def test_cancel_reaches_grandchildren_and_prevents_spawn(redis: Any) -> None:
    env = Env(redis, spec(workflow={"steps": [{"id": "one", "agent_id": SPECIALIST, "instruction": "help"}]}))
    root = await env.create()
    await env.tick()
    child = (await env.tree.children(TENANT, root.id))[0]
    await env.runs.claim(TENANT, child.id, "w2")
    grandchildren = await env.manager.spawn_children(
        TENANT, child.id, "nested", [{"id": "nested", "agent_id": SPECIALIST, "input": {"message": "nested"}}]
    )
    await env.manager.cancel_run(principal(), root.id, "stop")
    assert env.runs.rows[root.id].status == "cancelled"
    assert env.runs.rows[grandchildren[0]["id"]].status == "cancelled"
    assert await env.queue.cancel_reason(child.id) == "stop"
    with pytest.raises(HubError):
        await env.manager.spawn_children(
            TENANT,
            child.id,
            "later",
            [{"id": "later", "agent_id": SPECIALIST, "input": {"message": "later"}}],
        )


async def test_spawn_batch_reservation_is_atomic(redis: Any) -> None:
    queue = RunQueue(redis)
    with pytest.raises(RateLimited):
        await queue.admit_batch(TENANT, ["a", "b", "c"], max_per_min=10, max_inflight=2)
    assert await redis.zcard(inflight_key(TENANT)) == 0
    await queue.admit_batch(TENANT, ["a", "b"], max_per_min=10, max_inflight=2)
    assert await redis.zcard(inflight_key(TENANT)) == 2


@pytest.mark.parametrize("rule", [True, False])
async def test_router_rule_or_low_confidence_fallback(redis: Any, rule: bool) -> None:
    env = Env(
        redis,
        spec(
            "router",
            router={
                "routes": [
                    {"domain": "general", "agent_id": SPECIALIST, "contains": ["hello"] if rule else []}
                ],
                "fallback_agent_id": SPECIALIST,
            },
        ),
    )
    await env.create()
    await env.tick()
    await env.tick()
    final = await env.tick()
    assert final.status == "succeeded"
    assert final.output["structured"]["route"]["fallback"] is (not rule)
    assert len(env.models.calls) == (1 if rule else 2)


async def test_plan_evaluates_and_finishes(redis: Any) -> None:
    env = Env(redis, spec("plan_execute", planner={"agent_ids": [SPECIALIST]}))
    await env.create()
    await env.tick()
    await env.tick()
    final = await env.tick()
    assert final.status == "succeeded"
    assert final.tree_usage["llm_calls"] == 5


async def test_rejected_plan_stops_at_replan_cap(redis: Any) -> None:
    env = Env(redis, spec("plan_execute", planner={"agent_ids": [SPECIALIST], "max_replans": 1}))
    env.models.judgments = [False, False, False]
    await env.create()
    final = await env.tick()
    assert final.status == "failed" and final.error["code"] == "REPLAN_LIMIT"
    assert await env.tree.children(TENANT, final.id) == []


async def test_cross_tenant_child_read_is_hidden(redis: Any) -> None:
    env = Env(redis, spec(workflow={"steps": [{"id": "one", "agent_id": SPECIALIST, "instruction": "help"}]}))
    root = await env.create()
    await env.tick()
    child = (await env.tree.children(TENANT, root.id))[0]
    with pytest.raises(HubError):
        await env.manager.child_results(OTHER_TENANT, root.id, [child.id])


def test_legacy_hash_survives_serialization() -> None:
    parsed = AgentSpec.parse(SPEC)
    old = parsed.model_dump(mode="json")
    for key in R2_FIELDS:
        old["spec"].pop(key)
    assert parsed.spec_hash() == sha256_hex(canonical_json(old))
    assert AgentSpec.parse(parsed.model_dump(mode="json")).spec_hash() == parsed.spec_hash()


@pytest.mark.parametrize(
    "steps",
    [
        [{"id": "a", "agent_id": SPECIALIST, "instruction": "x", "depends_on": ["a"]}],
        [{"id": "a", "agent_id": SPECIALIST, "instruction": "x", "depends_on": ["missing"]}],
        [{"id": "a", "agent_id": SPECIALIST, "instruction": "x"}] * 2,
    ],
)
def test_workflow_rejects_invalid_dag(steps: list[Any]) -> None:
    with pytest.raises(AgentSpecInvalid):
        AgentSpec.parse(spec(workflow={"steps": steps}))


def test_real_token_window_rejects_oversized_latest_turn() -> None:
    from langchain_core.messages import HumanMessage

    assert count_tokens("こんにちは") > 4
    with pytest.raises(HubError):
        window([HumanMessage("long " * 100)], 10)
    with pytest.raises(HubError):
        task_brief("a" * 100, "b", {}, budget=5)


async def test_duplicate_claim_preserves_the_live_workers_slot(redis: Any) -> None:
    from agent_hub.runs.models import Duplicate

    env = Env(
        redis,
        spec(workflow={"steps": [{"id": "one", "agent_id": SPECIALIST, "instruction": "help"}]}),
        max_concurrent_runs=1,
    )
    await env.create()
    [message] = await env.queue.read("w1", 1, 0)
    assert isinstance(await env.manager.claim(message, "w1"), Claimed)
    assert isinstance(await env.manager.claim(message, "w2"), Duplicate)
    assert await env.queue.running_count(TENANT) == 1


async def test_fanin_sweep_repairs_a_missed_completion_signal(redis: Any) -> None:
    env = Env(redis, spec(workflow={"steps": [{"id": "one", "agent_id": SPECIALIST, "instruction": "help"}]}))
    root = await env.create()
    await env.tick()
    child = (await env.tree.children(TENANT, root.id))[0]
    await env.runs.transition(
        TENANT, child.id, to="succeeded", allowed_from=["queued"], values={"output": {"message": "done"}}
    )
    assert await env.manager.reconcile_children() == 1
    assert env.runs.rows[root.id].status == "queued"
    assert await env.manager.reconcile_children() == 0


async def test_orchestrator_aggregates_partial_failures(redis: Any) -> None:
    other = "agt_01dddddddddddddddddddddddd"
    env = Env(redis, spec("orchestrator", orchestrator={"capabilities": ["research"]}))
    for id_ in [SPECIALIST, other]:
        data = spec("chat", capabilities=["research"])
        env.agents.enabled[(TENANT, id_)] = enabled_agent(id_, data)
    root = await env.create()
    await env.tick()
    first = await env.tick()
    second = (await env.tree.children(TENANT, root.id))[1]
    await env.runs.transition(
        TENANT, second.id, to="failed", allowed_from=["queued"], values={"error": {"code": "PROVIDER_DOWN"}}
    )
    await env.manager.resume_children(TENANT, root.id)
    # The failed child's old start message is still in the queue; ignore it just as Consumer does.
    while (await env.queue.read("skip", 1, 0))[0].run_id != root.id:
        pass
    # Re-add the durable resume for the compact test executor.
    await env.queue.enqueue(env.manager._message(env.runs.rows[root.id], kind="resume"))
    final = await env.tick()
    assert first.status == "succeeded" and final.status == "succeeded"
    statuses = [v["status"] for v in final.output["structured"]["results"].values()]
    assert sorted(statuses) == ["failed", "succeeded"]


async def test_workflow_conditions_skip_unselected_branches(redis: Any) -> None:
    steps = [
        {"id": "start", "agent_id": SPECIALIST, "instruction": "start"},
        {"id": "good", "agent_id": SPECIALIST, "instruction": "good", "depends_on": ["start"]},
        {
            "id": "bad",
            "agent_id": SPECIALIST,
            "instruction": "bad",
            "depends_on": ["start"],
            "when": "any_failed",
        },
    ]
    env = Env(redis, spec(workflow={"steps": steps}))
    await env.create()
    await env.tick()
    await env.tick()
    await env.tick()
    await env.tick()
    final = await env.tick()
    assert final.status == "succeeded"
    assert final.output["structured"]["results"]["bad"]["status"] == "skipped"
    assert len(await env.tree.children(TENANT, final.id)) == 2


async def test_query_embeddings_share_the_calling_runs_budget(redis: Any) -> None:
    from agent_hub.knowledge.service import KnowledgeService
    from agent_hub.webhooks.resources import run_resource

    env = Env(redis, spec(workflow={"steps": [{"id": "one", "agent_id": SPECIALIST, "instruction": "help"}]}))
    root = await env.create()

    class Store:
        async def collection(self, *args: Any) -> dict:
            return {"embedding_agent_id": AGENT, "embedding_alias": "embed", "dimensions": 2}

        async def search(self, *args: Any) -> list:
            return []

    class Embeddings:
        async def embed(self, *args: Any) -> Any:
            return [[1.0, 0.0]], {"input_tokens": 2, "output_tokens": 0, "llm_calls": 1, "cost_usd": 0.001}

    service = KnowledgeService(Store(), env.agents, Embeddings(), redis, None, env.runs)
    await service.search(TENANT, "user-1", "collection", "hello", agent_id=AGENT, run_id=root.id)
    assert env.runs.rows[root.id].usage["llm_calls"] == 1
    await env.tick()
    await env.tick()
    final = await env.tick()
    assert final.tree_usage["llm_calls"] == 3
    assert run_resource(final)["usage"]["llm_calls"] == 3


async def test_multi_agent_session_passes_prior_answers_in_child_briefs(redis: Any) -> None:
    import json

    env = Env(redis, spec(workflow={"steps": [{"id": "one", "agent_id": SPECIALIST, "instruction": "help"}]}))
    await env.queue.ensure_group()
    session = await env.sessions.create(
        tenant_id=TENANT, agent_id=AGENT, user_id="user-1", title=None, metadata={}
    )
    for message in ["Remember this decision", "What did we decide?"]:
        root = (
            await env.manager.create_run(
                principal(),
                agent_id=None,
                session_id=session.id,
                input={"message": message},
                mode=RunMode.STREAM,
                metadata={},
                idempotency_key=None,
                request_hash=None,
            )
        ).run
        await env.tick()
        child = (await env.tree.children(TENANT, root.id))[0]
        if message.startswith("What"):
            brief = json.loads(child.input["message"])
            assert [m["role"] for m in brief["conversation"]] == ["human", "ai"]
            assert brief["conversation"][0]["content"] == "Remember this decision"
            assert brief["conversation"][1]["content"] == "answer"
        await env.tick()
        final = await env.tick()
        assert final.status == "succeeded"
