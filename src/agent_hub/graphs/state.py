"""Base run state (LLD 05 section 3.3). Values are plain dicts so checkpoints stay portable."""

from __future__ import annotations

from typing import Annotated, Any, TypedDict

from langchain_core.messages import AnyMessage
from langgraph.graph.message import add_messages

from agent_hub.common.run_types import RunOutput, Usage, add_usage


class RunState(TypedDict, total=False):
    messages: Annotated[list[AnyMessage], add_messages]  # short-term memory, persists per thread
    run_id: str  # run that last wrote this thread
    step: int  # nodes executed in the current run
    usage: Annotated[Usage, add_usage]  # tokens and cost of the current run
    final: RunOutput | None
    summary: dict[str, Any]  # versioned compaction summary, persisted with the graph
    context_start: int  # trim marker: first message index inside the context window


def last_ai_text(state: dict[str, Any]) -> str:
    for message in reversed(state.get("messages") or []):
        if getattr(message, "type", None) == "ai":
            content = message.content
            if isinstance(content, str):
                return content
            return "".join(p.get("text", "") for p in content if isinstance(p, dict))
    return ""
