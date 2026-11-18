from __future__ import annotations

from typing import Any

from pydantic import BaseModel, ConfigDict, Field

from agent_hub.common.errors import HubError
from agent_hub.common.tool_specs import SideEffect
from agent_hub.tools.context import ToolExecContext
from agent_hub.tools.errors import ToolFailure, unavailable
from agent_hub.tools.native.decorator import hub_tool


class Search(BaseModel):
    model_config = ConfigDict(extra="forbid")
    query: str = Field(default="", max_length=1000)
    limit: int = Field(default=5, ge=1, le=20)


class Read(BaseModel):
    model_config = ConfigDict(extra="forbid")
    id: str
    version: int | None = Field(default=None, ge=1)


class Research(BaseModel):
    model_config = ConfigDict(extra="forbid")
    question: str = Field(min_length=1, max_length=12000)
    agent_id: str = "platform:research-assistant"
    budget_tokens: int = Field(default=8000, ge=256, le=64000)


class SqlQuery(BaseModel):
    model_config = ConfigDict(extra="forbid")
    source_id: str
    table: str
    columns: list[str] = Field(min_length=1, max_length=30)
    filters: dict[str, Any] = Field(default_factory=dict, max_length=20)
    limit: int = Field(default=100, ge=1, le=1000)


def stack(ctx: ToolExecContext) -> Any:
    if ctx.extensions is None:
        raise unavailable("Extension services are unavailable.")
    return ctx.extensions


@hub_tool(
    "skills.search", side_effect=SideEffect.READ, scopes=["skills:read"], idempotent=True, tags=["skills"]
)
async def search(args: Search, ctx: ToolExecContext) -> dict[str, Any]:
    return await stack(ctx).catalog.search(ctx.tenant_id, args.query, args.limit)


@hub_tool(
    "skills.read", side_effect=SideEffect.READ, scopes=["skills:read"], idempotent=True, tags=["skills"]
)
async def read(args: Read, ctx: ToolExecContext) -> dict[str, Any]:
    return await stack(ctx).catalog.read(ctx.tenant_id, args.id, args.version)


@hub_tool(
    "research.deep",
    side_effect=SideEffect.READ,
    scopes=["research:deep"],
    idempotent=True,
    interruptible=True,
    tags=["research"],
    retry_owner="tool",
)
async def research(args: Research, ctx: ToolExecContext) -> dict[str, Any]:
    try:
        return await stack(ctx).catalog.research(ctx, args.agent_id, args.question, args.budget_tokens)
    except HubError as exc:
        raise ToolFailure(exc.code, exc.message, retryable=exc.retryable) from exc


@hub_tool(
    "kb.sql_query",
    side_effect=SideEffect.READ,
    scopes=["kb:sql"],
    idempotent=True,
    interruptible=True,
    timeout_ms=15000,
    tags=["knowledge"],
    credential_refs=["sql_*"],
)
async def sql_query(args: SqlQuery, ctx: ToolExecContext) -> dict[str, Any]:
    try:
        return await stack(ctx).sql.query(
            ctx.tenant_id,
            args.source_id,
            args.table,
            args.columns,
            args.filters,
            args.limit,
            credentials=ctx.credentials,
        )
    except HubError as exc:
        raise ToolFailure(exc.code, exc.message, retryable=exc.retryable) from exc
