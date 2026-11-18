from __future__ import annotations

import asyncio
import contextlib
from collections.abc import Callable
from typing import Any

import pytest
from langchain_core.messages import AIMessage, AnyMessage
from langgraph.checkpoint.memory import InMemorySaver
from redis.exceptions import ConnectionError as RedisConnectionError

from agent_hub.common.run_types import RunMode
from agent_hub.graphs.registry import GraphRegistry
from agent_hub.graphs.templates.chat import ChatTemplate
from agent_hub.llm.client import ModelCallCtx, ModelResult
from agent_hub.llm.errors import ModelUnavailable
from agent_hub.runs.manager import RunManager
from agent_hub.runs.models import Claimed
from agent_hub.runs.queue import DELAYED_KEY, RunQueue, lease_key
from agent_hub.worker.consumer import Consumer
from agent_hub.worker.executor import RunExecutor, thread_id
from agent_hub.worker.heartbeat import heartbeat
from fakes import (
    AGENT,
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


class ScriptedModel:
    """Model client double: replies are produced by ``reply(call_index, messages)``."""

    def __init__(self, reply: Callable[[int, list[AnyMessage]], Any] | None = None) -> None:
        self.calls: list[tuple[ModelCallCtx, list[AnyMessage]]] = []
        self._reply = reply or (lambda i, _: f"answer {i}")

    async def stream(
        self, ctx: ModelCallCtx, alias: str, messages: list[AnyMessage], *, on_token: Any = None, **_: Any
    ) -> ModelResult:
        self.calls.append((ctx, list(messages)))
        outcome = self._reply(len(self.calls), messages)
        if asyncio.iscoroutine(outcome):
            outcome = await outcome
        if isinstance(outcome, BaseException):
            raise outcome
        for word in outcome.split(" "):
            if on_token is not None:
                await on_token(word + " ")
        usage = {"input_tokens": 10, "output_tokens": 2, "llm_calls": 1, "cost_usd": 0.01}
        return ModelResult(
            message=AIMessage(content=outcome),
            usage=usage,
            model="gpt-4o",
            litellm_call_id="call-1",  # type: ignore[arg-type]
        )


class Tenants:
    async def get(self, tenant_id: str) -> Any:
        return tenant_record()


class Env:
    def __init__(self, redis: Any, model: ScriptedModel | None = None) -> None:
        self.redis = redis
        self.runs = FakeRunStore()
        self.sessions = FakeSessionStore()
        self.agents = FakeAgentStore(enabled_agent())
        self.settings = FakeSettings()
        self.queue = RunQueue(redis)
        self.events = RecordingPublisher()
        self.manager = RunManager(
            self.runs, self.sessions, self.agents, self.settings, self.queue, self.events
        )
        self.model = model or ScriptedModel()
        self.registry = GraphRegistry(InMemorySaver())
        self.registry.register(ChatTemplate())
        self.executor = RunExecutor(
            manager=self.manager,
            queue=self.queue,
            registry=self.registry,
            models=self.model,  # type: ignore[arg-type]
            events=self.events,
            specs=self.agents,
            tenants=Tenants(),
            sessions=self.sessions,
            settings=self.settings,
            worker_id="w1",
        )

    async def create(self, message: str = "hi", session_id: str | None = None) -> Any:
        result = await self.manager.create_run(
            principal(),
            agent_id=None if session_id else AGENT,
            session_id=session_id,
            input={"message": message},
            mode=RunMode.STREAM,
            metadata={},
            idempotency_key=None,
            request_hash=None,
        )
        return result.run

    async def run_once(self, message: str = "hi", session_id: str | None = None) -> Any:
        run = await self.create(message, session_id)
        [msg] = await self.queue.read("w1", count=1, block_ms=10)
        claimed = await self.manager.claim(msg, "w1")
        assert isinstance(claimed, Claimed)
        await self.executor.execute(claimed.run, msg)
        return self.runs.rows[run.id]


@pytest.fixture
async def env(redis: Any) -> Env:
    e = Env(redis)
    await e.queue.ensure_group()
    return e


class TestExecutor:
    async def test_chat_run_succeeds_with_events_in_order(self, env: Env) -> None:
        run = await env.run_once("hello there")
        assert run.status == "succeeded"
        assert run.output == {"message": "answer 1", "structured": None}
        assert run.usage == {"input_tokens": 10, "output_tokens": 2, "llm_calls": 1, "cost_usd": 0.01}
        types = env.events.types(run.id)
        assert types[:2] == ["run.queued", "run.started"]
        assert types[-3:] == ["assistant.message", "usage", "run.completed"]
        assert "assistant.delta" in types
        deltas = [p["text"] for _, r, t, p in env.events.events if r == run.id and t == "assistant.delta"]
        assert "".join(deltas).strip() == "answer 1"
        message_ids = {p.get("message_id") for _, r, t, p in env.events.events if t.startswith("assistant")}
        assert message_ids == {f"{run.id}:s2:a1"}

    async def test_model_ctx_carries_request_id_and_prompt(self, env: Env) -> None:
        await env.run_once("hello")
        ctx, messages = env.model.calls[0]
        assert ctx.request_id == "req-1" and ctx.tenant_id == TENANT and ctx.agent_id == AGENT
        assert messages[0].type == "system" and "Acme" in str(messages[0].content)
        assert messages[-1].content == "hello"

    async def test_session_history_and_per_run_usage(self, env: Env) -> None:
        session = await env.sessions.create(
            tenant_id=TENANT, agent_id=AGENT, user_id="user-1", title=None, metadata={}
        )
        first = await env.run_once("first question", session.id)
        second = await env.run_once("second question", session.id)
        _, prompt = env.model.calls[1]
        assert [m.content for m in prompt[1:]] == ["first question", "answer 1", "second question"]
        assert first.usage["llm_calls"] == 1 and second.usage["llm_calls"] == 1
        assert thread_id(second) == f"{TENANT}:{session.id}"

    async def test_cancel_flag_before_first_node(self, env: Env) -> None:
        run = await env.create()
        [msg] = await env.queue.read("w1", count=1, block_ms=10)
        claimed = await env.manager.claim(msg, "w1")
        assert isinstance(claimed, Claimed)
        await env.manager.cancel_run(principal(), run.id, "stop")
        await env.executor.execute(claimed.run, msg)
        assert env.runs.rows[run.id].status == "cancelled"
        assert env.model.calls == []
        assert env.events.events[-1][3] == {"reason": "stop"}

    async def test_retryable_model_error_requeues(self, redis: Any) -> None:
        env = Env(redis, ScriptedModel(lambda i, _: ModelUnavailable("down")))
        await env.queue.ensure_group()
        run = await env.run_once()
        assert run.status == "queued" and run.attempt == 2
        assert run.error["code"] == "MODEL_UNAVAILABLE"
        assert await redis.zcard(DELAYED_KEY) == 1

    async def test_dependency_error_is_retryable(self, redis: Any) -> None:
        env = Env(redis, ScriptedModel(lambda i, _: RedisConnectionError("gone")))
        await env.queue.ensure_group()
        run = await env.run_once()
        assert run.status == "queued" and run.error["code"] == "DEPENDENCY_UNAVAILABLE"

    async def test_unexpected_error_fails_run(self, redis: Any) -> None:
        env = Env(redis, ScriptedModel(lambda i, _: ValueError("bug")))
        await env.queue.ensure_group()
        run = await env.run_once()
        assert run.status == "failed" and run.error["code"] == "INTERNAL_ERROR"

    async def test_crash_after_graph_finished_completes_without_model_call(self, env: Env) -> None:
        run = await env.create()
        [msg] = await env.queue.read("w1", count=1, block_ms=10)
        claimed = await env.manager.claim(msg, "w1")
        assert isinstance(claimed, Claimed)
        graph = env.registry.compiled(AGENT, 1, __import__("fakes").agent_spec())
        state = ChatTemplate().initial_state(run.id, run.input, __import__("fakes").agent_spec())
        config = {"configurable": {"thread_id": thread_id(run)}}
        await graph.aupdate_state(
            config,
            {
                **state,
                "messages": [*state["messages"], AIMessage("done")],
                "final": {"message": "done", "structured": None},
            },
            as_node="finalize",
        )
        await env.executor.execute(claimed.run, msg)
        stored = env.runs.rows[run.id]
        assert stored.status == "succeeded" and stored.output["message"] == "done"
        assert env.model.calls == []

    async def test_missing_agent_version_fails(self, env: Env) -> None:
        run = await env.create()
        [msg] = await env.queue.read("w1", count=1, block_ms=10)
        claimed = await env.manager.claim(msg, "w1")
        assert isinstance(claimed, Claimed)
        env.agents.enabled.clear()
        await env.executor.execute(claimed.run, msg)
        assert env.runs.rows[run.id].error["code"] == "AGENT_NOT_FOUND"


class TestMaxSteps:
    async def test_step_limit_fails_run(self, redis: Any) -> None:
        env = Env(redis)
        await env.queue.ensure_group()
        env.agents.enabled[(TENANT, AGENT)] = enabled_agent(
            spec={**SPEC, "spec": {**SPEC["spec"], "limits": {"max_steps": 1}}}
        )
        run = await env.run_once()
        assert run.status == "failed" and run.error["code"] == "MAX_STEPS_EXCEEDED"


class TestConsumer:
    def consumer(self, env: Env, **kw: Any) -> Consumer:
        # fakeredis implements XREADGROUP BLOCK by stalling the event loop; poll instead.
        original = env.queue.read

        async def polling_read(consumer: str, count: int, block_ms: int) -> Any:
            messages = await original(consumer, count, 0)
            if not messages:
                await asyncio.sleep(0.01)
            return messages

        env.queue.read = polling_read  # type: ignore[method-assign]
        args: dict[str, Any] = {"concurrency": 2, "heartbeat_s": 0.05, "block_ms": 0, "reclaim_idle_ms": 0}
        args.update(kw)
        return Consumer(queue=env.queue, manager=env.manager, executor=env.executor, worker_id="w1", **args)

    async def wait_for(self, predicate: Callable[[], bool], timeout: float = 3) -> None:
        async def loop() -> None:
            while not predicate():
                await asyncio.sleep(0.01)

        await asyncio.wait_for(loop(), timeout)

    async def test_consume_executes_and_acks(self, env: Env) -> None:
        run = await env.create()
        consumer = self.consumer(env)
        stop = asyncio.Event()
        task = asyncio.create_task(consumer.consume(stop))
        await self.wait_for(lambda: env.runs.rows[run.id].status == "succeeded")
        await self.wait_for(lambda: consumer.active == 0)
        stop.set()
        await asyncio.wait_for(task, 2)
        assert await env.queue.pending_count() == 0
        assert not await env.redis.exists(lease_key(run.id))

    async def test_drain_cancels_without_ack_and_releases_lease(self, redis: Any) -> None:
        blocker = asyncio.Event()

        async def hang(i: int, _: Any) -> str:
            await blocker.wait()
            return "never"

        env = Env(redis, ScriptedModel(hang))
        await env.queue.ensure_group()
        run = await env.create()
        consumer = self.consumer(env)
        stop = asyncio.Event()
        task = asyncio.create_task(consumer.consume(stop))
        await self.wait_for(lambda: len(env.model.calls) == 1)
        stop.set()
        task.cancel()
        with contextlib.suppress(asyncio.CancelledError):
            await task
        await consumer.drain(0.05)
        assert env.runs.rows[run.id].status == "running"
        assert await env.queue.pending_count() == 1
        assert not await redis.exists(lease_key(run.id))

    async def test_recovery_resumes_dead_workers_message(self, env: Env) -> None:
        run = await env.create()
        [msg] = await env.queue.read("dead-worker", count=1, block_ms=10)
        assert isinstance(await env.manager.claim(msg, "dead-worker"), Claimed)
        await env.redis.delete(lease_key(run.id))  # lease expired with the worker
        consumer = self.consumer(env)
        assert await consumer.recover_once() == 1
        await self.wait_for(lambda: env.runs.rows[run.id].status == "succeeded")
        stored = env.runs.rows[run.id]
        assert stored.attempt == 2
        assert "run.recovered" in env.events.types(run.id)
        await self.wait_for(lambda: consumer.active == 0)
        assert await env.queue.pending_count() == 0

    async def test_heartbeat_refreshes_lease(self, env: Env) -> None:
        await env.queue.acquire_lease("run_x", "w1")
        await env.redis.expire(lease_key("run_x"), 1)
        beat = asyncio.create_task(
            heartbeat(env.queue, tenant_id=TENANT, run_id="run_x", msg_id="", worker_id="w1", interval_s=0.01)
        )
        await asyncio.sleep(0.05)
        beat.cancel()
        with contextlib.suppress(asyncio.CancelledError):
            await beat
        assert await env.redis.ttl(lease_key("run_x")) > 1
