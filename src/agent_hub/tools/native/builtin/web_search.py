"""``web.search``: governed multi-provider web search (LLD 19)."""

from __future__ import annotations

from typing import Any

from agent_hub.common.specs import TenantSettings
from agent_hub.common.tool_specs import SideEffect
from agent_hub.store.records import CredentialMeta
from agent_hub.tools.context import ToolExecContext
from agent_hub.tools.native.decorator import hub_tool
from agent_hub.tools.search.config import SearchConfig
from agent_hub.tools.search.contracts import SearchArgs
from agent_hub.tools.search.service import SearchService


def _provider_configured(
    config: SearchConfig, provider_id: str, described: dict[str, CredentialMeta]
) -> bool:
    settings = config.providers.get(provider_id)
    if settings is None:
        return False
    if provider_id == "searxng":
        return bool(settings.base_url)
    if provider_id == "duckduckgo":
        return True
    ref = settings.credential_ref
    return ref is not None and ref in described


def _availability(settings: TenantSettings, described: dict[str, CredentialMeta]) -> str | None:
    config = SearchConfig.from_settings(settings)
    if not config.enabled:
        return "Web search is disabled for this tenant."
    configured = any(_provider_configured(config, pid, described) for pid in config.providers)
    if not config.explicit_provider and not configured:
        return "No search provider is configured."
    return None


_SERVICE = SearchService()


@hub_tool(
    "web.search",
    title="Web search",
    description="Search the web using the tenant's configured provider.",
    side_effect=SideEffect.READ,
    scopes=["web:search"],
    timeout_ms=30000,
    sync_timeout_ms=25000,
    idempotent=True,
    retry_owner="tool",
    interruptible=True,
    credential_refs=["web_*"],
    max_response_bytes=5 * 1024 * 1024,
    availability=_availability,
    tags=["web", "search"],
)
async def web_search(args: SearchArgs, ctx: ToolExecContext) -> dict[str, Any]:
    return await _SERVICE.search(args, ctx)
