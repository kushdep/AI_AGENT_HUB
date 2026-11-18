"""Execution adapters per tool source (LLD 12 section 3.3)."""

from __future__ import annotations

from typing import Any, Protocol

from agent_hub.common.tool_specs import ToolSpec
from agent_hub.tools.context import ToolExecContext


class ToolAdapter(Protocol):
    async def run(self, spec: ToolSpec, args: dict[str, Any], ctx: ToolExecContext) -> Any: ...
