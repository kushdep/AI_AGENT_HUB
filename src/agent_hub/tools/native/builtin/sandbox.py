"""Isolated tools are dispatched by NativeAdapter, never by these Python bodies."""

from __future__ import annotations

from typing import Any

from pydantic import BaseModel, ConfigDict, Field

from agent_hub.common.tool_specs import SideEffect
from agent_hub.tools.context import ToolExecContext
from agent_hub.tools.errors import unavailable
from agent_hub.tools.native.decorator import hub_tool


class Code(BaseModel):
    model_config = ConfigDict(extra="forbid")
    code: str = Field(min_length=1, max_length=100000)
    files: dict[str, str] = Field(default_factory=dict, max_length=20)
    timeout_s: int = Field(default=30, ge=1, le=120)


class Browser(BaseModel):
    model_config = ConfigDict(extra="forbid")
    url: str = Field(min_length=1, max_length=4096)
    screenshot: bool = False
    timeout_s: int = Field(default=30, ge=1, le=120)


class McpCall(BaseModel):
    model_config = ConfigDict(extra="forbid")
    server_id: str
    tool: str = Field(min_length=1, max_length=128)
    arguments: dict[str, Any] = Field(default_factory=dict, max_length=64)
    timeout_s: int = Field(default=30, ge=1, le=120)


@hub_tool(
    "code.exec",
    side_effect=SideEffect.WRITE,
    scopes=["sandbox:exec"],
    runtime="isolated",
    interruptible=True,
    idempotent=False,
    timeout_ms=150000,
    tags=["sandbox"],
)
async def code(args: Code, ctx: ToolExecContext) -> dict[str, Any]:
    raise unavailable("Code execution requires the isolated adapter.")


@hub_tool(
    "web.browser",
    side_effect=SideEffect.READ,
    scopes=["web:browser"],
    runtime="isolated",
    interruptible=True,
    idempotent=True,
    timeout_ms=150000,
    tags=["sandbox", "web"],
)
async def browser(args: Browser, ctx: ToolExecContext) -> dict[str, Any]:
    raise unavailable("Browser execution requires the isolated adapter.")


@hub_tool(
    "sandbox.mcp_call",
    side_effect=SideEffect.DESTRUCTIVE,
    scopes=["sandbox:mcp"],
    runtime="isolated",
    interruptible=True,
    idempotent=False,
    timeout_ms=150000,
    tags=["sandbox", "mcp"],
)
async def mcp(args: McpCall, ctx: ToolExecContext) -> dict[str, Any]:
    raise unavailable("Local MCP execution requires the isolated adapter.")
