"""``hub.echo``: proves the tool path end to end without any provider (r1-plan M19)."""

from __future__ import annotations

from pydantic import BaseModel, ConfigDict, Field

from agent_hub.common.tool_specs import SideEffect
from agent_hub.tools.context import ToolExecContext
from agent_hub.tools.native.decorator import hub_tool


class EchoArgs(BaseModel):
    model_config = ConfigDict(extra="forbid")

    text: str = Field(min_length=1, max_length=4000, description="Text to return unchanged")


class EchoOut(BaseModel):
    text: str
    length: int


@hub_tool(
    "hub.echo",
    title="Echo",
    description="Returns the given text unchanged. Use it to test tool calling.",
    side_effect=SideEffect.READ,
    timeout_ms=5000,
    idempotent=True,
    tags=["hub", "diagnostics"],
)
async def echo(args: EchoArgs, ctx: ToolExecContext) -> EchoOut:
    return EchoOut(text=args.text, length=len(args.text))
