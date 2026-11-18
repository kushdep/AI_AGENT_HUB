"""ToolSpec to OpenAI tool definitions (LLD 10 section 3.8).

Hub names never contain ``__``, so replacing ``.`` with ``__`` is reversible.
"""

from __future__ import annotations

from collections.abc import Iterable
from typing import Any

from agent_hub.common.tool_specs import ToolSpec


def to_llm_name(name: str) -> str:
    return name.replace(".", "__")


def from_llm_name(llm_name: str) -> str:
    return llm_name.replace("__", ".")


def to_llm_tool(spec: ToolSpec) -> dict[str, Any]:
    return {
        "type": "function",
        "function": {
            "name": to_llm_name(spec.name),
            "description": f"[{spec.side_effect.value}] {spec.description}"[:1024],
            "parameters": spec.input_schema,
        },
    }


def to_llm_tools(specs: Iterable[ToolSpec]) -> list[dict[str, Any]]:
    return [to_llm_tool(s) for s in specs]
