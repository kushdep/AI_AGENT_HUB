"""ReAct prompts and tool-result shaping for the model (LLD 18 section 3.4)."""

from __future__ import annotations

import json
from typing import Any

from agent_hub.graphs.nodes.model_call import approx_tokens
from agent_hub.guardrails.wrapper import UNTRUSTED_INSTRUCTION, wrap_tool_result

BUDGET_EXHAUSTED_NOTE = (
    "You have used all allowed tool calls for this run. Answer with the information you already have."
)
TRUNCATION_NOTE = "Some tool calls were dropped because max_tool_calls_per_step was exceeded."


def safety_preamble() -> str:
    return UNTRUSTED_INSTRUCTION


def truncate_tool_content(content: str, token_budget: int) -> str:
    if approx_tokens(content) <= token_budget:
        return content
    # Rough character cap from token budget.
    cap = max(token_budget * 4, 1)
    return content[:cap] + "…"


def success_tool_message(tool: str, result: Any, *, token_budget: int, flags: list[str] | None = None) -> str:
    body = result if isinstance(result, str) else json.dumps(result, ensure_ascii=False, default=str)
    wrapped = wrap_tool_result(tool, truncate_tool_content(body, token_budget), flags=flags)
    return wrapped


def failure_with_payload(tool: str, payload: Any, error: dict[str, Any], *, token_budget: int) -> str:
    body = payload if isinstance(payload, str) else json.dumps(payload, ensure_ascii=False, default=str)
    wrapped = wrap_tool_result(tool, truncate_tool_content(body, token_budget))
    return f"{wrapped}\n{json.dumps({'error': error}, ensure_ascii=False)}"


def error_tool_message(payload: dict[str, Any]) -> str:
    return json.dumps(payload, ensure_ascii=False)
