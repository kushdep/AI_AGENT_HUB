"""ReAct graph template (LLD 18 section 3.2)."""

from __future__ import annotations

from typing import Any, ClassVar

from langchain_core.messages import HumanMessage
from langgraph.graph import END, START, StateGraph

from agent_hub.common.run_types import USAGE_RESET, RunOutput
from agent_hub.common.specs import AgentSpec
from agent_hub.graphs.context import RunContext
from agent_hub.graphs.react import nodes
from agent_hub.graphs.react.state import ReactState
from agent_hub.graphs.state import last_ai_text


def _route_after_input(state: dict[str, Any]) -> str:
    return "finalize" if state.get("blocked") else "agent"


def _route_after_agent(state: dict[str, Any]) -> str:
    if state.get("force_final"):
        return "output_guard"
    messages = state.get("messages") or []
    ai = None
    for message in reversed(messages):
        if getattr(message, "type", None) == "ai":
            ai = message
            break
    tool_calls = getattr(ai, "tool_calls", None) if ai is not None else None
    if tool_calls and int(state.get("tool_calls_total") or 0) < int(state.get("max_tool_calls") or 0):
        return "policy_gate"
    return "output_guard"


def _route_after_execute(state: dict[str, Any]) -> str:
    if state.get("cancelled_tools") or state.get("force_final"):
        return "output_guard"
    return "agent"


def _route_after_policy(state: dict[str, Any]) -> str:
    planned = state.get("planned") or []
    if any(p.get("decision") == "require_approval" for p in planned):
        return "approval_interrupt"
    return "execute_tools"


class ReactTemplate:
    graph_type: ClassVar[str] = "react"
    state_schema: ClassVar[type] = ReactState

    def build(self, spec: AgentSpec) -> StateGraph[Any, Any, Any, Any]:
        graph: StateGraph[Any, Any, Any, Any] = StateGraph(ReactState, context_schema=RunContext)
        graph.add_node("input_guard", nodes.input_guard)
        graph.add_node("agent", nodes.agent)
        graph.add_node("policy_gate", nodes.policy_gate)
        graph.add_node("approval_interrupt", nodes.approval_interrupt)
        graph.add_node("execute_tools", nodes.execute_tools)
        graph.add_node("output_guard", nodes.output_guard)
        graph.add_node("finalize", nodes.finalize)
        graph.add_edge(START, "input_guard")
        graph.add_conditional_edges("input_guard", _route_after_input, ["finalize", "agent"])
        graph.add_conditional_edges("agent", _route_after_agent, ["policy_gate", "output_guard"])
        graph.add_conditional_edges(
            "policy_gate", _route_after_policy, ["approval_interrupt", "execute_tools"]
        )
        graph.add_edge("approval_interrupt", "execute_tools")
        graph.add_conditional_edges("execute_tools", _route_after_execute, ["agent", "output_guard"])
        graph.add_edge("output_guard", "finalize")
        graph.add_edge("finalize", END)
        return graph

    def initial_state(self, run_id: str, run_input: dict[str, Any], spec: AgentSpec) -> dict[str, Any]:
        return {
            "messages": [HumanMessage(run_input["message"], id=run_id)],
            "run_id": run_id,
            "step": 0,
            "usage": USAGE_RESET,
            "final": None,
            "context_start": 0,
            "planned": [],
            "citations": [],
            "pending_approvals": [],
            "approval_decisions": {},
            "tool_error_count": 0,
            "tool_calls_total": 0,
            "guard_findings": [],
            "blocked": False,
            "max_tool_calls": spec.spec.limits.max_tool_calls,
            "cancelled_tools": False,
        }

    def extract_output(self, state: dict[str, Any]) -> RunOutput:
        final = state.get("final")
        if final:
            return {"message": final["message"], "structured": final.get("structured")}
        return {"message": last_ai_text(state), "structured": None}
