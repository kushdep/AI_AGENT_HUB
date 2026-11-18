"""R0 ``chat`` template: prepare -> call_model -> finalize (LLD 05 section 6)."""

from __future__ import annotations

from typing import Any, ClassVar

from langchain_core.messages import HumanMessage
from langgraph.graph import END, START, StateGraph
from langgraph.runtime import Runtime

from agent_hub.common.run_types import USAGE_RESET, RunOutput
from agent_hub.common.specs import AgentSpec
from agent_hub.graphs.context import RunContext
from agent_hub.graphs.nodes.compact import prepare_context
from agent_hub.graphs.nodes.model_call import (
    build_prompt,
    render_system_prompt,
    stream_reply,
)
from agent_hub.graphs.state import RunState, last_ai_text
from agent_hub.graphs.wrapper import hub_node

OUTPUT_RESERVE_TOKENS = 1024


@hub_node("prepare")
async def prepare(state: dict[str, Any], runtime: Runtime[RunContext]) -> dict[str, Any]:
    ctx = runtime.context
    return await prepare_context(ctx, state, render_system_prompt(ctx, ctx.deps.clock()))


@hub_node("call_model")
async def call_model(state: dict[str, Any], runtime: Runtime[RunContext]) -> dict[str, Any]:
    ctx = runtime.context
    prompt = build_prompt(ctx, state, ctx.deps.clock())
    return await stream_reply(ctx, prompt, int(state.get("step") or 0) + 1)


@hub_node("finalize")
async def finalize(state: dict[str, Any], runtime: Runtime[RunContext]) -> dict[str, Any]:
    return {"final": {"message": last_ai_text(state), "structured": None}}


class ChatTemplate:
    graph_type: ClassVar[str] = "chat"
    state_schema: ClassVar[type] = RunState

    def build(self, spec: AgentSpec) -> StateGraph[Any, Any, Any, Any]:
        graph: StateGraph[Any, Any, Any, Any] = StateGraph(RunState, context_schema=RunContext)
        graph.add_node("prepare", prepare)
        graph.add_node("call_model", call_model)
        graph.add_node("finalize", finalize)
        graph.add_edge(START, "prepare")
        graph.add_edge("prepare", "call_model")
        graph.add_edge("call_model", "finalize")
        graph.add_edge("finalize", END)
        return graph

    def initial_state(self, run_id: str, run_input: dict[str, Any], spec: AgentSpec) -> dict[str, Any]:
        # The run id as message id makes the append idempotent if the start is replayed.
        return {
            "messages": [HumanMessage(run_input["message"], id=run_id)],
            "run_id": run_id,
            "step": 0,
            "usage": USAGE_RESET,
            "final": None,
            "context_start": 0,
        }

    def extract_output(self, state: dict[str, Any]) -> RunOutput:
        final = state.get("final")
        if final:
            return {"message": final["message"], "structured": final.get("structured")}
        return {"message": last_ai_text(state), "structured": None}
