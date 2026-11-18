"""Guarded GET fetch and ``web.fetch`` orchestration (LLD 20)."""

from __future__ import annotations

import json
import time
from typing import Any

from agent_hub.common.egress import EgressBlocked
from agent_hub.common.errors import NotFound
from agent_hub.common.time import utcnow
from agent_hub.tools.context import ToolExecContext
from agent_hub.tools.errors import ToolFailure
from agent_hub.tools.executor.adapters.http_errors import egress_errors, status_failure
from agent_hub.tools.providers.firecrawl import DEFAULT_BASE, FirecrawlClient
from agent_hub.tools.retrieval.budget import (
    SPILL_MAX_CHARS,
    budget_metadata_fields,
    budget_single_text,
    fit_inline,
)
from agent_hub.tools.retrieval.cache import cached_call
from agent_hub.tools.retrieval.contracts import (
    FetchArgs,
    FetchConfig,
    ProviderGroupConfig,
    external_content_stamp,
    resolve_max_chars,
)
from agent_hub.tools.retrieval.decode import decode_body
from agent_hub.tools.retrieval.extract import (
    UnsupportedContentType,
    extract_by_content_type,
    normalize_content_type,
)

ERROR_BODY_BYTES = 64_000
ERROR_BODY_CHARS = 4_000
FETCH_ACCEPT = "text/html, text/markdown, text/plain, application/json;q=0.9, */*;q=0.1"


class FetchService:
    async def fetch(self, args: FetchArgs, ctx: ToolExecContext) -> dict[str, Any]:
        config = FetchConfig.from_settings(ctx.tenant_settings)
        if args.continuation is not None:
            return await self._continuation(args, ctx, config)
        if not config.enabled:
            raise ToolFailure(
                "TOOL_UNAVAILABLE",
                "Web fetch is disabled for this tenant.",
                details={"reason": "disabled"},
            )
        max_chars = resolve_max_chars(args.maxChars, ctx.tenant_settings.web.fetch)
        firecrawl = ProviderGroupConfig.from_settings(ctx.tenant_settings.web.firecrawl)

        async def produce() -> dict[str, Any]:
            return await self._fetch_http(args, ctx, config, max_chars, firecrawl)

        key = [
            args.url,
            args.extractMode,
            max_chars,
            config.readability,
            config.fallback,
            config.max_response_bytes,
            config.user_agent,
        ]
        result, hit = await cached_call(
            ctx,
            namespace="web.fetch",
            key_parts=key,
            ttl_s=config.cache_ttl_s,
            credential_names=(),
            producer=produce,
        )
        if hit:
            result["cached"] = True
        return result

    async def _continuation(
        self, args: FetchArgs, ctx: ToolExecContext, config: FetchConfig
    ) -> dict[str, Any]:
        if ctx.artifacts is None:
            raise ToolFailure(
                "TOOL_UNAVAILABLE",
                "Artifacts are not enabled.",
                details={"reason": "artifacts_disabled"},
            )
        assert args.continuation is not None
        max_chars = resolve_max_chars(args.maxChars, ctx.tenant_settings.web.fetch)
        try:
            text, stored_url, final_url = await ctx.artifacts.read_spill(
                args.continuation.ref,
                offset=args.continuation.offset,
                limit=max_chars,
            )
        except NotFound as exc:
            raise ToolFailure(
                "TOOL_ARGS_INVALID",
                "Unknown continuation reference.",
                details={"reason": "unknown_continuation"},
            ) from exc
        if args.url != stored_url:
            raise ToolFailure(
                "TOOL_ARGS_INVALID",
                "Continuation URL does not match the spill.",
                details={"reason": "unknown_continuation"},
            )
        raw_length = len(text) + args.continuation.offset
        trimmed, truncated, _ = budget_single_text(text, max_chars)
        payload: dict[str, Any] = {
            "url": stored_url,
            "finalUrl": final_url,
            "status": 200,
            "extractMode": args.extractMode,
            "extractor": "continuation",
            "externalContent": external_content_stamp("web_fetch"),
            "truncated": truncated,
            "length": len(trimmed),
            "rawLength": raw_length,
            "fetchedAt": utcnow().isoformat().replace("+00:00", "Z"),
            "tookMs": 0,
            "text": trimmed,
        }
        return fit_inline(payload, shrink=_shrink_fetch)

    async def _fetch_http(
        self,
        args: FetchArgs,
        ctx: ToolExecContext,
        config: FetchConfig,
        max_chars: int,
        firecrawl: ProviderGroupConfig,
    ) -> dict[str, Any]:
        if ctx.http is None:
            raise ToolFailure("TOOL_UNAVAILABLE", "HTTP client is not available.")
        if ctx.cancel.is_set():
            raise ToolFailure("TOOL_CANCELLED", "Fetch was cancelled.")
        started = time.perf_counter()
        timeout_s = min(config.timeout_ms / 1000, max(0.1, ctx.remaining()))
        client = ctx.http(
            max_response_bytes=config.max_response_bytes,
            timeout_s=timeout_s,
            user_agent=config.user_agent,
        )
        warning: str | None = None
        try:
            async with egress_errors():
                await client.policy.check_url(args.url)
                result = await client.get(
                    args.url,
                    headers={"Accept": FETCH_ACCEPT},
                    timeout_s=timeout_s,
                    allow_truncate=True,
                    max_redirects=config.max_redirects,
                )
        except ToolFailure as exc:
            if exc.details.get("reason") == "redirect" or exc.code == "TOOL_TARGET_BLOCKED":
                raise
            if "too many" in exc.message.lower():
                raise ToolFailure(
                    "TOOL_REMOTE_ERROR",
                    exc.message,
                    details={"reason": "too_many_redirects"},
                ) from exc
            raise
        if result.status >= 400:
            body_text = decode_body(result.content[:ERROR_BODY_BYTES], result.headers.get("content-type"))
            from agent_hub.common.text import truncate_utf16

            snippet = truncate_utf16(body_text, ERROR_BODY_CHARS)
            failure = status_failure(
                result.status,
                payload={
                    "url": args.url,
                    "finalUrl": result.url,
                    "status": result.status,
                    "body": snippet,
                },
            )
            failure.details["reason"] = "http_error"
            raise failure
        if result.truncated:
            warning = "response_truncated"
        content_type = result.headers.get("content-type", "")
        decoded = decode_body(result.content, content_type)
        try:
            text, title, extractor = extract_by_content_type(
                decoded,
                content_type,
                extract_mode=args.extractMode,
                readability=config.readability,
            )
        except UnsupportedContentType as exc:
            raise ToolFailure(
                "TOOL_REMOTE_ERROR",
                f"Unsupported content type: {exc.content_type}",
                details={"reason": "unsupported_content_type", "contentType": exc.content_type},
            ) from exc

        if not text and config.fallback == "firecrawl":
            text, title, extractor = await self._firecrawl_fallback(args, ctx, firecrawl, timeout_s, title)
        if not text:
            raise ToolFailure(
                "TOOL_REMOTE_ERROR",
                "No readable content could be extracted.",
                details={"reason": "no_readable_content"},
            )

        raw_length = len(text)
        title, warning, text_budget = budget_metadata_fields(title, warning, max_chars)
        trimmed, truncated, _ = budget_single_text(text, text_budget)
        spill: dict[str, Any] | None = None
        if truncated and ctx.artifacts is not None:
            spill_text = truncate_utf16_full(text, SPILL_MAX_CHARS)
            spill_truncated = len(spill_text) < len(text)
            await ctx.artifacts.put(
                "page.meta.json",
                json.dumps({"url": args.url, "finalUrl": result.url}).encode(),
                "application/json",
            )
            ref = await ctx.artifacts.put("page.txt", spill_text.encode("utf-8"), "text/plain; charset=utf-8")
            spill = {"ref": ref, "chars": len(spill_text)}
            if spill_truncated:
                spill["truncated"] = True

        took_ms = int((time.perf_counter() - started) * 1000)
        payload: dict[str, Any] = {
            "url": args.url,
            "finalUrl": result.url,
            "status": result.status,
            "contentType": normalize_content_type(content_type) or None,
            "title": title,
            "extractMode": args.extractMode,
            "extractor": extractor,
            "externalContent": external_content_stamp("web_fetch"),
            "truncated": truncated,
            "length": len(trimmed),
            "rawLength": raw_length,
            "fetchedAt": utcnow().isoformat().replace("+00:00", "Z"),
            "tookMs": took_ms,
            "text": trimmed,
        }
        if warning:
            payload["warning"] = warning
        if spill:
            payload["spill"] = spill
        ctx.report(extractor=extractor, bytes=len(result.content), hops=result.hops)
        return fit_inline(payload, shrink=_shrink_fetch)

    async def _firecrawl_fallback(
        self,
        args: FetchArgs,
        ctx: ToolExecContext,
        firecrawl: ProviderGroupConfig,
        timeout_s: float,
        title: str | None,
    ) -> tuple[str, str | None, str]:
        if ctx.cancel.is_set():
            raise ToolFailure("TOOL_CANCELLED", "Fetch was cancelled.")
        ref = firecrawl.credential_ref
        if ref is None or ctx.credentials is None or ctx.credentials.describe(ref) is None:
            return "", title, "readability"
        secret = await ctx.credentials.get(ref)
        api_key = secret.get("value") if isinstance(secret, dict) else None
        if not isinstance(api_key, str) or not api_key:
            return "", title, "readability"
        base = firecrawl.base_url or DEFAULT_BASE
        fc = FirecrawlClient(api_key, base_url=base)
        if ctx.http is None:
            raise ToolFailure("TOOL_UNAVAILABLE", "HTTP client is not available.")
        provider_http = ctx.http(
            pinned_hosts=(fc.host,),
            max_response_bytes=10 * 1024 * 1024,
            timeout_s=timeout_s,
        )
        try:
            scraped = await fc.scrape(
                provider_http,
                url=args.url,
                timeout_s=timeout_s,
                extract_mode=args.extractMode,
            )
        except ToolFailure:
            raise
        except EgressBlocked as exc:
            raise ToolFailure(
                "TOOL_TARGET_BLOCKED",
                "The target address is not allowed.",
                details={"reason": exc.reason, "hop": exc.hop},
            ) from exc
        if scraped.status >= 400:
            raise status_failure(scraped.status, payload={"reason": "provider_error"})
        text = scraped.markdown or ""
        if args.extractMode == "text":
            from agent_hub.tools.retrieval.extract import markdown_to_text

            text = markdown_to_text(text)
        page_title = title or scraped.title
        return text, page_title, "firecrawl"


def truncate_utf16_full(text: str, limit: int) -> str:
    from agent_hub.common.text import truncate_utf16

    return truncate_utf16(text, limit)


def _shrink_fetch(payload: dict[str, Any], prose_budget: int) -> dict[str, Any]:
    text = payload.get("text")
    if isinstance(text, str):
        payload = {**payload, "text": truncate_utf16_full(text, prose_budget)}
    return payload
