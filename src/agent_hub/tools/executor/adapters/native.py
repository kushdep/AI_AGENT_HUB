"""In-process native tools (LLD 12 section 3.3)."""

from __future__ import annotations

from collections.abc import Callable
from typing import Any

from pydantic import BaseModel, ValidationError

from agent_hub.common.tool_specs import ToolSpec
from agent_hub.tools.context import ToolExecContext
from agent_hub.tools.errors import ToolFailure, unavailable
from agent_hub.tools.native.decorator import NativeTool, get_native


class NativeAdapter:
    def __init__(self, lookup: Callable[[str], NativeTool | None] = get_native) -> None:
        self._lookup = lookup

    async def run(self, spec: ToolSpec, args: dict[str, Any], ctx: ToolExecContext) -> Any:
        tool = self._lookup(spec.name)
        if tool is None:
            raise unavailable(f"Native tool {spec.name} is not installed in this executor.")
        try:
            parsed = tool.args_model.model_validate(args)
        except ValidationError as exc:
            first = exc.errors()[0]
            raise ToolFailure(
                "TOOL_ARGS_INVALID",
                "Arguments failed validation.",
                details={"pointer": "/" + "/".join(str(p) for p in first["loc"]), "message": first["msg"]},
            ) from exc
        if spec.runtime == "isolated":
            if ctx.extensions is None or ctx.extensions.sandbox is None:
                raise unavailable("Isolated execution is not configured.")
            return await ctx.extensions.sandbox.execute(spec.name, parsed.model_dump(mode="json"), ctx)
        value = await tool.func(parsed, ctx)
        if tool.output_adapter is not None:
            return tool.output_adapter.dump_python(value, mode="json")
        if isinstance(value, BaseModel):
            return value.model_dump(mode="json")
        return value
