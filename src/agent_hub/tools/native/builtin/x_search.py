"""``web.x_search``: X (Twitter) search through xAI Responses (OpenClaw-compatible)."""

from __future__ import annotations

import re
import time
from datetime import date
from typing import Any

from pydantic import BaseModel, ConfigDict, Field, field_validator, model_validator

from agent_hub.common.specs import TenantSettings
from agent_hub.common.tool_specs import SideEffect
from agent_hub.store.records import CredentialMeta
from agent_hub.tools.context import ToolExecContext
from agent_hub.tools.errors import ToolFailure
from agent_hub.tools.executor.adapters.http_errors import egress_errors, status_failure
from agent_hub.tools.native.decorator import hub_tool
from agent_hub.tools.providers.xai import DEFAULT_BASE, DEFAULT_MODEL, XaiClient, extract_text_and_citations
from agent_hub.tools.retrieval.cache import cached_call

HANDLE_LIMIT = 20
_DATE = re.compile(r"^\d{4}-\d{2}-\d{2}$")


class XSearchArgs(BaseModel):
    model_config = ConfigDict(extra="forbid")
    query: str = Field(min_length=1, max_length=4000)
    allowed_x_handles: list[str] | None = Field(default=None, max_length=HANDLE_LIMIT)
    excluded_x_handles: list[str] | None = Field(default=None, max_length=HANDLE_LIMIT)
    from_date: str | None = None
    to_date: str | None = None
    enable_image_understanding: bool = False
    enable_video_understanding: bool = False

    @field_validator("query")
    @classmethod
    def _query(cls, value: str) -> str:
        trimmed = value.strip()
        if not trimmed:
            raise ValueError("query must be non-empty")
        return trimmed

    @field_validator("allowed_x_handles", "excluded_x_handles")
    @classmethod
    def _handles(cls, value: list[str] | None) -> list[str] | None:
        if value is None:
            return None
        cleaned = [item.strip().lstrip("@") for item in value if item and item.strip()]
        if not cleaned:
            return None
        if len(cleaned) > HANDLE_LIMIT:
            raise ValueError(f"at most {HANDLE_LIMIT} handles")
        return cleaned

    @field_validator("from_date", "to_date")
    @classmethod
    def _dates(cls, value: str | None) -> str | None:
        if value is None:
            return None
        trimmed = value.strip()
        if not trimmed:
            return None
        if not _DATE.match(trimmed):
            raise ValueError("must use YYYY-MM-DD")
        try:
            date.fromisoformat(trimmed)
        except ValueError as exc:
            raise ValueError("must be a valid calendar date") from exc
        return trimmed

    @model_validator(mode="after")
    def _exclusive_handles(self) -> XSearchArgs:
        if self.allowed_x_handles and self.excluded_x_handles:
            raise ValueError("allowed_x_handles and excluded_x_handles cannot be used together")
        return self


def _availability(settings: TenantSettings, described: dict[str, CredentialMeta]) -> str | None:
    cfg = settings.web.x_search
    if not cfg.enabled:
        return "X search is disabled for this tenant."
    ref = cfg.credential_ref
    if ref is None:
        return "X search is not configured for this tenant."
    if ref not in described:
        return f"Credential {ref} is not stored."
    return None


async def _api_key(ctx: ToolExecContext, ref: str) -> str:
    assert ctx.credentials is not None
    secret = await ctx.credentials.get(ref)
    value = secret.get("value") if isinstance(secret, dict) else None
    if not isinstance(value, str) or not value:
        raise ToolFailure("TOOL_CREDENTIAL_MISSING", f"Credential {ref} cannot be used.")
    return value


@hub_tool(
    "web.x_search",
    title="X search",
    description="Search X (formerly Twitter) using xAI, including targeted post or thread lookups.",
    side_effect=SideEffect.READ,
    scopes=["web:search"],
    timeout_ms=60000,
    sync_timeout_ms=28000,
    idempotent=True,
    retry_owner="tool",
    interruptible=True,
    credential_refs=["web_*"],
    max_response_bytes=5 * 1024 * 1024,
    availability=_availability,
    tags=["web", "search", "x"],
)
async def web_x_search(args: XSearchArgs, ctx: ToolExecContext) -> dict[str, Any]:
    cfg = ctx.tenant_settings.web.x_search
    ref = cfg.credential_ref
    assert ref is not None
    if ctx.http is None:
        raise ToolFailure("TOOL_UNAVAILABLE", "HTTP client is not available.")
    client = XaiClient(await _api_key(ctx, ref), base_url=cfg.base_url or DEFAULT_BASE)
    options = {
        "allowed_x_handles": args.allowed_x_handles,
        "excluded_x_handles": args.excluded_x_handles,
        "from_date": args.from_date,
        "to_date": args.to_date,
        "enable_image_understanding": args.enable_image_understanding,
        "enable_video_understanding": args.enable_video_understanding,
    }

    async def produce() -> dict[str, Any]:
        started = time.perf_counter()
        timeout_s = min(60.0, max(0.1, ctx.remaining()))
        assert ctx.http is not None
        http = ctx.http(pinned_hosts=(client.host,), max_response_bytes=5 * 1024 * 1024, timeout_s=timeout_s)
        async with egress_errors():
            result = await client.x_search(
                http,
                query=args.query,
                model=cfg.model or DEFAULT_MODEL,
                options={k: v for k, v in options.items() if v},
                timeout_s=timeout_s,
            )
        if result.status >= 400:
            raise status_failure(result.status, payload={"reason": "provider_error"})
        data = result.json() if result.content else {}
        content, citations = extract_text_and_citations(data if isinstance(data, dict) else {})
        took_ms = int((time.perf_counter() - started) * 1000)
        payload: dict[str, Any] = {
            "kind": "answer",
            "provider": "xai",
            "query": args.query,
            "content": content,
            "citations": citations,
            "tookMs": took_ms,
            "externalContent": {
                "untrusted": True,
                "source": "x_search",
                "wrapped": False,
                "provider": "xai",
            },
        }
        if args.allowed_x_handles:
            payload["allowedXHandles"] = args.allowed_x_handles
        if args.excluded_x_handles:
            payload["excludedXHandles"] = args.excluded_x_handles
        if args.from_date:
            payload["fromDate"] = args.from_date
        if args.to_date:
            payload["toDate"] = args.to_date
        if args.enable_image_understanding:
            payload["enableImageUnderstanding"] = True
        if args.enable_video_understanding:
            payload["enableVideoUnderstanding"] = True
        if len(content) >= 20_000:
            payload["truncated"] = True
        return payload

    out, hit = await cached_call(
        ctx,
        namespace="web.x_search",
        key_parts=["xai", args.model_dump(mode="json"), cfg.model, cfg.base_url],
        ttl_s=cfg.cache_ttl_minutes * 60,
        credential_names=(ref,),
        producer=produce,
    )
    if hit:
        out["cached"] = True
    return out
