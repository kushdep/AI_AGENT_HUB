"""Runs the real graph with recorded model/tool/child results and no provider I/O."""

from __future__ import annotations

from datetime import UTC, datetime
from typing import Any

from langchain_core.runnables import RunnableConfig
from langgraph.checkpoint.memory import InMemorySaver
from langgraph.types import Command

from agent_hub.common.errors import HubError
from agent_hub.common.ids import derived_id
from agent_hub.common.jsonutil import canonical_json
from agent_hub.common.tool_specs import ToolRef, ToolSpec
from agent_hub.graphs.context import GraphDeps, RunContext
from agent_hub.graphs.registry import GraphRegistry
from agent_hub.policy.models import Decision
from agent_hub.tools.native.loader import load_native_tools


class NoCancel:
    async def raise_if_cancelled(self) -> None:
        return None

    async def check_throttled(self) -> None:
        return None


class NoEvents:
    async def publish(self, *args: Any, **kwargs: Any) -> int:
        return 1

    def delta_writer(self, *args: Any, **kwargs: Any) -> Any:
        return self

    async def write(self, *args: Any) -> None:
        return None

    async def flush(self) -> None:
        return None


class ReplayRegistry:
    def __init__(self, case: dict[str, Any]) -> None:
        self.specs = {name: tool.spec for name, tool in load_native_tools().items()}
        for raw in case.get("tool_specs", []):
            spec = ToolSpec.model_validate(raw)
            self.specs[spec.name] = spec

    async def get(self, tenant: str, name: str, version: int | None = None) -> ToolSpec:
        spec = self.specs.get(name)
        if spec is None or (version is not None and version != spec.version):
            raise HubError("Replay tool version is missing.", code="REPLAY_MISMATCH")
        return spec


class ReplayPolicy:
    def __init__(self, receipts: list[dict[str, Any]]) -> None:
        self.receipts = receipts

    def classify(self, spec: ToolSpec, args: dict[str, Any]) -> Any:
        return spec.side_effect

    async def check(
        self, subject: Any, caller: Any, spec: ToolSpec, args: dict[str, Any], **kw: Any
    ) -> Decision:
        match = any(
            r["tool"] == spec.name and canonical_json(r["args"]) == canonical_json(args)
            for r in self.receipts
        )
        return Decision(
            effect="allow" if match else "deny",
            reason_code="REPLAY_RECEIPT" if match else "NO_RECORDING",
            message="Recorded authorization only",
            grant_token="recorded",
        )


class ReplayChildren:
    def __init__(self, case: dict[str, Any]) -> None:
        self.case = case
        self.results: dict[str, Any] = {}

    async def discover(self, tenant: str, capabilities: list[str]) -> list[dict[str, Any]]:
        return self.case.get("available_agents", [])

    async def spawn_children(
        self, tenant: str, parent: str, batch: str, tasks: list[dict[str, Any]]
    ) -> list[dict[str, Any]]:
        out = []
        for task in tasks:
            receipt = next(
                (
                    r
                    for r in self.case.get("child_results", [])
                    if r.get("task_id") == task["id"]
                    and r.get("agent_id", task["agent_id"]) == task["agent_id"]
                ),
                None,
            )
            if receipt is None:
                raise HubError("Replay child receipt is missing.", code="REPLAY_MISMATCH")
            id_ = derived_id("run", parent, batch, task["id"])
            result = {
                "id": id_,
                "key": batch + ":" + task["id"],
                "agent_id": task["agent_id"],
                "status": receipt.get("status", "succeeded"),
                "output": receipt.get("output"),
                "error": receipt.get("error"),
            }
            self.results[id_] = result
            out.append(result)
        return out

    async def child_results(self, tenant: str, parent: str, ids: list[str]) -> list[dict[str, Any]]:
        return [self.results[id_] for id_ in ids]


async def replay_graph(spec: Any, case: dict[str, Any], models: Any, tools: Any) -> dict[str, Any]:
    registry = GraphRegistry(InMemorySaver())
    registry.load_plugins()
    tool_registry = ReplayRegistry(case)
    offered = []
    for raw in spec.spec.tools:
        ref = ToolRef.parse(raw)
        for name, tool in tool_registry.specs.items():
            if ref.matches(name):
                offered.append({"name": name, "version": tool.version})
    run_id = derived_id("run", case["id"], spec.spec_hash())
    ctx = RunContext(
        tenant_id="replay",
        run_id=run_id,
        request_id="replay",
        session_id=None,
        user_id="replay",
        roles=frozenset(),
        client_app=None,
        agent_id="replay",
        agent_version=1,
        attempt=1,
        spec=spec,
        resolved_tools=tuple(offered),
        deps=GraphDeps(
            models=models,
            events=NoEvents(),
            cancel=NoCancel(),
            registry=tool_registry,
            policy=ReplayPolicy(case.get("tool_results", [])),
            tools=tools,
            children=ReplayChildren(case),
            clock=lambda: datetime(2020, 1, 1, tzinfo=UTC),
        ),
    )
    graph = registry.compiled("replay", 1, spec)
    template = registry.template(spec.spec.graph)
    config: RunnableConfig = {
        "configurable": {"thread_id": run_id},
        "recursion_limit": spec.spec.limits.max_steps * 3 + 10,
    }
    state = await graph.ainvoke(template.initial_state(run_id, case["input"], spec), config, context=ctx)
    for _ in range(128):
        if not state.get("__interrupt__"):
            if models.index != len(models.recordings):
                raise HubError("Replay left model responses unused.", code="REPLAY_MISMATCH")
            return dict(template.extract_output(state))
        payload = state["__interrupt__"][0].value
        if payload.get("kind") != "children":
            raise HubError("Replay requires recorded approval decisions.", code="REPLAY_MISMATCH")
        state = await graph.ainvoke(Command(resume={"children_done": True}), config, context=ctx)
    raise HubError("Replay exceeded its resume bound.", code="REPLAY_LIMIT")
