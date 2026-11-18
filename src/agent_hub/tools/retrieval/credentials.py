"""Credential resolution for web provider tools (LLD 20 section 7)."""

from __future__ import annotations

from agent_hub.tools.context import ToolExecContext
from agent_hub.tools.errors import ToolFailure, credential_missing
from agent_hub.tools.retrieval.contracts import ProviderGroupConfig


def require_provider(ctx: ToolExecContext, config: ProviderGroupConfig, *, label: str) -> tuple[str, str]:
    ref = config.credential_ref
    if ref is None:
        raise ToolFailure(
            "TOOL_UNAVAILABLE",
            f"{label} is not configured for this tenant.",
            details={"reason": "disabled"},
        )
    resolver = ctx.credentials
    if resolver is None or resolver.describe(ref) is None:
        raise credential_missing(ref)
    return ref, config.base_url or ""
