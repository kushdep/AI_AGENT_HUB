from __future__ import annotations

from typing import Any

from pydantic import BaseModel, ConfigDict, Field

from agent_hub.common.tool_specs import SideEffect
from agent_hub.plugins import discover
from agent_hub.tools.context import ToolExecContext
from agent_hub.tools.errors import unavailable
from agent_hub.tools.native.decorator import hub_tool


class ImportArgs(BaseModel):
    model_config = ConfigDict(extra="forbid")
    collection_id: str
    connector: str = Field(pattern=r"^[a-z][a-z0-9_-]{0,63}$")
    name: str = Field(min_length=1, max_length=200)
    config: dict[str, Any] = Field(default_factory=dict, max_length=32)


@hub_tool(
    "kb.import",
    side_effect=SideEffect.WRITE,
    scopes=["kb:write"],
    credential_refs=["knowledge_*"],
    interruptible=True,
    timeout_ms=120000,
    tags=["knowledge"],
)
async def import_connector(args: ImportArgs, ctx: ToolExecContext) -> dict[str, Any]:
    factory = discover("knowledge").get(args.connector)
    if factory is None or ctx.knowledge is None:
        raise unavailable("The knowledge connector is not installed")
    # Connector code is operator-installed; it receives only the ordinary scoped tool context.
    content = await factory().fetch(args.config, ctx)
    if not isinstance(content, str):
        raise ValueError("Knowledge connectors must return UTF-8 text")
    row = await ctx.knowledge.upload(ctx.tenant_id, args.collection_id, args.name, content)
    return {k: v for k, v in row.items() if k != "doc_id"}
