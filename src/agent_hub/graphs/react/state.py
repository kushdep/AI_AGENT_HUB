"""ReAct graph state (LLD 18 section 3.1)."""

from __future__ import annotations

from typing import Literal, TypedDict

from agent_hub.graphs.state import RunState


class PlannedCall(TypedDict, total=False):
    llm_call_id: str
    tool_name: str
    args: dict
    tool_call_id: str
    decision: Literal["allow", "deny", "require_approval"]
    reason_code: str
    grant_token: str | None
    approval_id: str | None


class ReactState(RunState, total=False):
    citations: list[str]
    planned: list[PlannedCall]
    pending_approvals: list[dict]
    approval_decisions: dict[str, dict]
    tool_error_count: int
    tool_calls_total: int
    guard_findings: list[dict]
    blocked: bool
    max_tool_calls: int
    cancelled_tools: bool
