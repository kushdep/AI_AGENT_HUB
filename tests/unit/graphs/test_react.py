"""ReAct graph template (LLD 18)."""

from __future__ import annotations

import json
from pathlib import Path
from typing import Any

import pytest
import yaml
from langchain_core.messages import AIMessage, ToolMessage
from langgraph.checkpoint.memory import InMemorySaver

from agent_hub.common.ids import derived_id
from agent_hub.common.specs import AgentSpec
from agent_hub.common.tool_specs import SideEffect, ToolSource, ToolSpec
from agent_hub.graphs.context import GraphDeps, RunContext
from agent_hub.graphs.react.template import ReactTemplate
from agent_hub.llm.client import ModelResult
from agent_hub.policy.models import Decision
from agent_hub.tools.errors import ToolError
from agent_hub.tools.gateway import ToolCallResult
from agent_hub.tools.llm_format import to_llm_name
from fakes import AGENT, TENANT, RecordingPublisher, agent_spec

ROOT = Path(__file__).resolve().parents[3]


def echo_spec() -> ToolSpec:
    return ToolSpec(
        id="tsp_echo",
        tenant_id=None,
        name="hub.echo",
        title="Echo",
        description="echo",
        source=ToolSource.NATIVE,
        input_schema={
            "type": "object",
            "additionalProperties": False,
            "properties": {"text": {"type": "string", "minLength": 1}},
            "required": ["text"],
        },
        side_effect=SideEffect.READ,
        timeout_ms=5000,
        interruptible=True,
    )


REACT_SPEC = agent_spec(
    graph="react",
    tools=["hub.echo"],
    limits={
        "max_steps": 32,
        "max_tool_calls": 4,
        "max_tool_calls_per_step": 2,
        "max_parallel_tools": 2,
        "max_tool_errors": 3,
        "context_tokens": 8000,
        "tool_result_tokens": 500,
        "timeout_s": 60,
    },
).model_dump(mode="json")


class NullCancel:
    async def raise_if_cancelled(self) -> None:
        return None

    async def check_throttled(self) -> None:
        return None


class FakeRegistry:
    def __init__(self, *specs: ToolSpec) -> None:
        self._specs = {s.name: s for s in specs}

    async def get(self, tenant_id: str, name: str, version: int | None = None) -> ToolSpec:
        return self._specs[name]


class FakePolicy:
    def __init__(self, *, effect: str = "allow") -> None:
        self.effect = effect
        self.checked = 0
        self.invoked = False

    def classify(self, tool: ToolSpec, args: dict[str, Any]) -> SideEffect:
        return tool.side_effect

    async def check(self, *args: Any, **kwargs: Any) -> Decision:
        self.checked += 1
        if self.effect == "deny":
            return Decision(effect="deny", reason_code="NO_GRANT", message="denied")
        return Decision(effect="allow", reason_code="OK", message="ok", grant_token="grant-test")


class FakeGateway:
    def __init__(self, *, outcome: ToolCallResult | None = None) -> None:
        self.outcome = outcome
        self.invocations: list[dict[str, Any]] = []

    async def invoke(
        self, subject: Any, caller: Any, tool: Any, args: dict[str, Any], **kwargs: Any
    ) -> ToolCallResult:
        self.invocations.append({"args": args, **kwargs})
        if self.outcome is not None:
            return self.outcome
        tool_call_id = kwargs.get("tool_call_id", "tcl_x")
        return ToolCallResult(
            tool_call_id=tool_call_id,
            status="succeeded",
            result={"text": args.get("text", ""), "length": len(args.get("text", ""))},
        )

    async def cancel(self, *args: Any, **kwargs: Any) -> None:
        return None


class ScriptedReactModel:
    def __init__(self, replies: list[Any]) -> None:
        self._replies = replies
        self.index = 0

    async def stream(
        self, ctx: Any, alias: str, messages: list[Any], *, tools: Any = None, on_token: Any = None, **_: Any
    ) -> ModelResult:
        reply = self._replies[self.index]
        self.index += 1
        msg = AIMessage(content=reply) if isinstance(reply, str) else reply
        usage = {"input_tokens": 5, "output_tokens": 3, "llm_calls": 1, "cost_usd": 0.0}
        return ModelResult(message=msg, usage=usage, model="gpt-test", litellm_call_id="lc-1")


def run_context(
    *,
    model: ScriptedReactModel,
    policy: FakePolicy,
    gateway: FakeGateway,
    registry: FakeRegistry,
) -> RunContext:
    spec = AgentSpec.parse(REACT_SPEC)
    return RunContext(
        tenant_id=TENANT,
        run_id="run_01bbbbbbbbbbbbbbbbbbbbbbbb",
        request_id="req-1",
        session_id=None,
        user_id="user-1",
        roles=frozenset(["hub.user"]),
        scopes=frozenset(["tools:invoke"]),
        client_app="crm",
        agent_id=AGENT,
        agent_version=1,
        attempt=1,
        spec=spec,
        tenant_name="Acme",
        deps=GraphDeps(
            models=model,  # type: ignore[arg-type]
            events=RecordingPublisher(),
            cancel=NullCancel(),
            registry=registry,
            policy=policy,
            tools=gateway,
            approvals=None,
            guards=None,
        ),
        resolved_tools=({"name": "hub.echo", "version": 1},),
    )


async def invoke_graph(ctx: RunContext, message: str = "find echo") -> dict[str, Any]:
    template = ReactTemplate()
    graph = template.build(ctx.spec).compile(checkpointer=InMemorySaver())
    initial = template.initial_state(ctx.run_id, {"message": message}, ctx.spec)
    config = {"configurable": {"thread_id": f"{ctx.tenant_id}:thread-1"}, "recursion_limit": 80}
    return await graph.ainvoke(initial, config, context=ctx)


@pytest.mark.asyncio
async def test_echo_success_path() -> None:
    call_id = "call_echo_1"
    model = ScriptedReactModel(
        [
            AIMessage(
                content="",
                tool_calls=[
                    {
                        "id": call_id,
                        "name": to_llm_name("hub.echo"),
                        "args": {"text": "ping"},
                        "type": "tool_call",
                    }
                ],
            ),
            AIMessage(content="The echo said ping."),
        ]
    )
    gateway = FakeGateway()
    ctx = run_context(model=model, policy=FakePolicy(), gateway=gateway, registry=FakeRegistry(echo_spec()))
    state = await invoke_graph(ctx)
    assert gateway.invocations, "policy allow should invoke the gateway"
    tool_msgs = [m for m in state["messages"] if isinstance(m, ToolMessage)]
    assert len(tool_msgs) == 1
    assert "ping" in str(tool_msgs[0].content)
    assert state["final"]["message"] == "The echo said ping."
    assert derived_id("tcl", ctx.run_id, call_id) == gateway.invocations[0]["tool_call_id"]


@pytest.mark.asyncio
async def test_policy_deny_skips_gateway() -> None:
    model = ScriptedReactModel(
        [
            AIMessage(
                content="",
                tool_calls=[
                    {
                        "id": "c1",
                        "name": to_llm_name("hub.echo"),
                        "args": {"text": "x"},
                        "type": "tool_call",
                    }
                ],
            ),
            AIMessage(content="done"),
        ]
    )
    gateway = FakeGateway()
    ctx = run_context(
        model=model, policy=FakePolicy(effect="deny"), gateway=gateway, registry=FakeRegistry(echo_spec())
    )
    state = await invoke_graph(ctx)
    assert not gateway.invocations
    tool_msgs = [m for m in state["messages"] if isinstance(m, ToolMessage)]
    assert len(tool_msgs) == 1
    body = json.loads(tool_msgs[0].content)
    assert body["error"]["code"] == "NOT_PERMITTED"


@pytest.mark.asyncio
async def test_failure_with_payload_shape() -> None:
    outcome = ToolCallResult(
        tool_call_id="tcl_x",
        status="failed",
        result={"setup": "add API key"},
        error=ToolError(code="TOOL_UNAVAILABLE", message="missing key", retryable=False),
    )
    model = ScriptedReactModel(
        [
            AIMessage(
                content="",
                tool_calls=[
                    {"id": "c2", "name": to_llm_name("hub.echo"), "args": {"text": "z"}, "type": "tool_call"}
                ],
            ),
            AIMessage(content="sorry"),
        ]
    )
    ctx = run_context(
        model=model,
        policy=FakePolicy(),
        gateway=FakeGateway(outcome=outcome),
        registry=FakeRegistry(echo_spec()),
    )
    state = await invoke_graph(ctx)
    content = next(m for m in state["messages"] if isinstance(m, ToolMessage)).content
    assert "<tool_result" in content
    assert "TOOL_UNAVAILABLE" in content
    assert state["tool_error_count"] >= 1


@pytest.mark.asyncio
async def test_tool_result_too_large_shape() -> None:
    outcome = ToolCallResult(
        tool_call_id="tcl_big",
        status="failed",
        error=ToolError(code="TOOL_RESULT_TOO_LARGE", message="too big", retryable=False),
    )
    model = ScriptedReactModel(
        [
            AIMessage(
                content="",
                tool_calls=[
                    {
                        "id": "c3",
                        "name": to_llm_name("hub.echo"),
                        "args": {"text": "big"},
                        "type": "tool_call",
                    }
                ],
            ),
            AIMessage(content="trimmed"),
        ]
    )
    ctx = run_context(
        model=model,
        policy=FakePolicy(),
        gateway=FakeGateway(outcome=outcome),
        registry=FakeRegistry(echo_spec()),
    )
    state = await invoke_graph(ctx)
    payload = json.loads(next(m for m in state["messages"] if isinstance(m, ToolMessage)).content)
    assert payload["error"]["code"] == "TOOL_RESULT_TOO_LARGE"
    assert state["tool_error_count"] == 1


@pytest.mark.asyncio
async def test_research_assistant_yaml_parses() -> None:
    data = yaml.safe_load((ROOT / "config/agents/research-assistant.yaml").read_text())
    spec = AgentSpec.parse(data)
    assert spec.spec.graph == "react"
    assert len(spec.spec.tools) == 6
    assert spec.spec.limits.tool_result_tokens == 4000
