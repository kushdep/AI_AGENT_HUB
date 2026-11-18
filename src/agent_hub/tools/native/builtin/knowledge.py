"""Retrieval uses the normal tool policy, grant, executor and audit path."""

from __future__ import annotations

from typing import Any

from pydantic import BaseModel, ConfigDict, Field

from agent_hub.common.errors import HubError
from agent_hub.common.tool_specs import SideEffect
from agent_hub.tools.context import ToolExecContext
from agent_hub.tools.errors import ToolFailure, unavailable
from agent_hub.tools.native.decorator import hub_tool


class SearchArgs(BaseModel):
    model_config = ConfigDict(extra="forbid")
    collection_id: str
    query: str = Field(min_length=1, max_length=8000)
    limit: int = Field(default=5, ge=1, le=10)


@hub_tool(
    "kb.search",
    title="Search tenant knowledge",
    description="Search a tenant knowledge collection. Preserve citation markers in the answer.",
    side_effect=SideEffect.READ,
    scopes=["kb:read"],
    timeout_ms=30000,
    idempotent=True,
    interruptible=True,
    tags=["knowledge"],
)
async def search(args: SearchArgs, ctx: ToolExecContext) -> dict[str, Any]:
    if ctx.knowledge is None:
        raise unavailable("Knowledge retrieval is not configured.")
    try:
        return await ctx.knowledge.search(
            ctx.tenant_id,
            ctx.user_id,
            args.collection_id,
            args.query,
            args.limit,
            agent_id=ctx.agent_id,
            run_id=ctx.run_id,
        )
    except HubError as exc:
        raise ToolFailure(exc.code, exc.message, retryable=exc.retryable) from exc
