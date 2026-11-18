"""``web.fetch``: governed single-URL retrieval (LLD 20)."""

from __future__ import annotations

from typing import Any

from agent_hub.common.specs import TenantSettings
from agent_hub.common.tool_specs import SideEffect
from agent_hub.store.records import CredentialMeta
from agent_hub.tools.context import ToolExecContext
from agent_hub.tools.native.decorator import hub_tool
from agent_hub.tools.retrieval.contracts import FetchArgs
from agent_hub.tools.retrieval.fetch import FetchService

_SERVICE = FetchService()


def _availability(settings: TenantSettings, described: dict[str, CredentialMeta]) -> str | None:
    del described
    if not settings.web.fetch.enabled:
        return "Web fetch is disabled for this tenant."
    return None


@hub_tool(
    "web.fetch",
    title="Web fetch",
    description="Fetch one URL and return readable text.",
    side_effect=SideEffect.READ,
    scopes=["web:fetch"],
    timeout_ms=35000,
    sync_timeout_ms=28000,
    idempotent=True,
    retry_owner="tool",
    interruptible=True,
    credential_refs=["web_*"],
    max_response_bytes=10_000_000,
    availability=_availability,
    tags=["web", "fetch"],
)
async def web_fetch(args: FetchArgs, ctx: ToolExecContext) -> dict[str, Any]:
    return await _SERVICE.fetch(args, ctx)
