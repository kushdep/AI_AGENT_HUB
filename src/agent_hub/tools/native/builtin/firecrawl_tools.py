"""Firecrawl dedicated tools (LLD 20 section 3.4-3.5)."""

from __future__ import annotations

import json
import time
from typing import Any

from agent_hub.common.specs import TenantSettings
from agent_hub.common.text import truncate_utf16, utf16_len
from agent_hub.common.time import utcnow
from agent_hub.common.tool_specs import SideEffect
from agent_hub.store.records import CredentialMeta
from agent_hub.tools.context import ToolExecContext
from agent_hub.tools.errors import ToolFailure
from agent_hub.tools.executor.adapters.http_errors import egress_errors, status_failure
from agent_hub.tools.native.decorator import hub_tool
from agent_hub.tools.providers.firecrawl import DEFAULT_BASE, FirecrawlClient
from agent_hub.tools.retrieval.budget import (
    METADATA_TOTAL_BUDGET,
    MULTI_SOURCE_PROSE_BUDGET,
    allocate_multi_source,
    budget_metadata_fields,
    budget_single_text,
    fit_inline,
)
from agent_hub.tools.retrieval.cache import cached_call
from agent_hub.tools.retrieval.contracts import (
    FirecrawlScrapeArgs,
    FirecrawlSearchArgs,
    ProviderGroupConfig,
    external_content_stamp,
    resolve_max_chars,
    validate_http_url,
)
from agent_hub.tools.retrieval.credentials import require_provider


def _availability(settings: TenantSettings, described: dict[str, CredentialMeta]) -> str | None:
    ref = settings.web.firecrawl.credential_ref
    if ref is None:
        return "Firecrawl is not configured for this tenant."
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


async def _firecrawl_search_impl(args: FirecrawlSearchArgs, ctx: ToolExecContext) -> dict[str, Any]:
    config = ProviderGroupConfig.from_settings(ctx.tenant_settings.web.firecrawl)
    ref, base = require_provider(ctx, config, label="Firecrawl")
    if ctx.http is None:
        raise ToolFailure("TOOL_UNAVAILABLE", "HTTP client is not available.")
    count = args.count or 5
    client = FirecrawlClient(await _api_key(ctx, ref), base_url=base or DEFAULT_BASE)

    async def produce() -> dict[str, Any]:
        started = time.perf_counter()
        timeout_s = min(args.timeoutSeconds or 30, max(0.1, ctx.remaining()))
        assert ctx.http is not None
        http = ctx.http(pinned_hosts=(client.host,), max_response_bytes=5 * 1024 * 1024, timeout_s=timeout_s)
        async with egress_errors():
            result = await client.search(
                http,
                query=args.query,
                count=count,
                timeout_s=timeout_s,
                sources=args.sources,
                categories=args.categories,
                include_domains=args.includeDomains,
                exclude_domains=args.excludeDomains,
                tbs=args.tbs,
                location=args.location,
                country=args.country,
                scrape_results=bool(args.scrapeResults),
            )
        if result.status >= 400:
            raise status_failure(result.status, payload={"reason": "provider_error"})
        data = result.json() if result.content else {}
        rows = _normalize_firecrawl_rows(data, count, scrape=bool(args.scrapeResults))
        payload = {
            "query": args.query,
            "provider": "firecrawl",
            "count": len(rows),
            "results": rows,
            "externalContent": external_content_stamp("firecrawl_search", provider="firecrawl"),
            "tookMs": int((time.perf_counter() - started) * 1000),
        }
        if any(row.get("truncated") for row in rows):
            payload["truncated"] = True
        return fit_inline(payload, shrink=_shrink_rows)

    key = [args.model_dump(mode="json"), base, ref]
    out, hit = await cached_call(
        ctx,
        namespace="web.firecrawl_search",
        key_parts=key,
        ttl_s=config.cache_ttl_s,
        credential_names=(ref,),
        producer=produce,
    )
    if hit:
        out["cached"] = True
    return out


async def _firecrawl_scrape_impl(args: FirecrawlScrapeArgs, ctx: ToolExecContext) -> dict[str, Any]:
    config = ProviderGroupConfig.from_settings(ctx.tenant_settings.web.firecrawl)
    ref, base = require_provider(ctx, config, label="Firecrawl")
    if ctx.http is None:
        raise ToolFailure("TOOL_UNAVAILABLE", "HTTP client is not available.")
    url = validate_http_url(args.url)
    max_chars = resolve_max_chars(args.maxChars, ctx.tenant_settings.web.fetch)
    client = FirecrawlClient(await _api_key(ctx, ref), base_url=base or DEFAULT_BASE)

    async def produce() -> dict[str, Any]:
        started = time.perf_counter()
        timeout_s = min(args.timeoutSeconds or 60, max(0.1, ctx.remaining()))
        assert ctx.http is not None
        http = ctx.http(pinned_hosts=(client.host,), max_response_bytes=10 * 1024 * 1024, timeout_s=timeout_s)
        async with egress_errors():
            await http.policy.check_url(url)
            scraped = await client.scrape(
                http,
                url=url,
                timeout_s=timeout_s,
                extract_mode=args.extractMode,
                only_main_content=args.onlyMainContent,
                max_age_ms=args.maxAgeMs,
                proxy=args.proxy,
                store_in_cache=args.storeInCache,
            )
        if scraped.status >= 400:
            raise status_failure(scraped.status, payload={"reason": "provider_error"})
        warning = None
        title, warning, text_budget = budget_metadata_fields(scraped.title, warning, max_chars)
        text, truncated, raw_len = budget_single_text(scraped.markdown, text_budget)
        meta = truncate_utf16(json.dumps(scraped.metadata, ensure_ascii=False), METADATA_TOTAL_BUDGET)
        payload: dict[str, Any] = {
            "url": args.url,
            "finalUrl": scraped.final_url,
            "status": scraped.status if scraped.status else 200,
            "title": title,
            "extractMode": args.extractMode,
            "extractor": "firecrawl",
            "externalContent": external_content_stamp("firecrawl_scrape", provider="firecrawl"),
            "truncated": truncated,
            "length": utf16_len(text),
            "rawLength": raw_len,
            "fetchedAt": utcnow().isoformat().replace("+00:00", "Z"),
            "tookMs": int((time.perf_counter() - started) * 1000),
            "text": text,
            "metadata": meta,
        }
        if warning:
            payload["warning"] = warning
        return fit_inline(payload, shrink=_shrink_fetch)

    key = [args.model_dump(mode="json"), base, ref]
    out, hit = await cached_call(
        ctx,
        namespace="web.firecrawl_scrape",
        key_parts=key,
        ttl_s=config.cache_ttl_s,
        credential_names=(ref,),
        producer=produce,
    )
    if hit:
        out["cached"] = True
    return out


def _normalize_firecrawl_rows(data: Any, count: int, *, scrape: bool) -> list[dict[str, Any]]:
    items: list[Any] = []
    if isinstance(data, dict):
        raw = data.get("data")
        if isinstance(raw, dict):
            for key in ("web", "news", "images", "results"):
                block = raw.get(key)
                if isinstance(block, list):
                    items.extend(block)
        elif isinstance(raw, list):
            items = raw
    rows: list[dict[str, Any]] = []
    contents: list[str] = []
    for entry in items[:count]:
        if not isinstance(entry, dict):
            continue
        url = entry.get("url") or ""
        if not isinstance(url, str):
            continue
        try:
            url = validate_http_url(url)
        except ValueError:
            continue
        row: dict[str, Any] = {
            "title": str(entry.get("title") or entry.get("metadata", {}).get("title", "")),
            "url": url,
            "description": str(entry.get("description") or entry.get("snippet") or ""),
        }
        if isinstance(entry.get("published"), str):
            row["published"] = entry["published"]
        if scrape:
            content = entry.get("markdown") or entry.get("content") or ""
            if isinstance(content, str) and content:
                row["_content"] = content
                contents.append(content)
        rows.append(row)
    if contents:
        budgeted = allocate_multi_source(contents, MULTI_SOURCE_PROSE_BUDGET)
        idx = 0
        for row in rows:
            if "_content" not in row:
                continue
            text, truncated, returned, raw = budgeted[idx]
            idx += 1
            row["content"] = text
            row["contentLength"] = raw
            row["returnedLength"] = returned
            row["truncated"] = truncated
            del row["_content"]
    for row in rows:
        row.pop("_content", None)
    return rows


def _shrink_rows(payload: dict[str, Any], prose_budget: int) -> dict[str, Any]:
    rows = payload.get("results", [])
    share = max(80, prose_budget // max(1, len(rows)))
    for row in rows:
        if isinstance(row.get("description"), str):
            row["description"] = truncate_utf16(row["description"], share)
        if isinstance(row.get("content"), str):
            row["content"] = truncate_utf16(row["content"], share)
    return payload


def _shrink_fetch(payload: dict[str, Any], prose_budget: int) -> dict[str, Any]:
    text = payload.get("text")
    if isinstance(text, str):
        payload = {**payload, "text": truncate_utf16(text, prose_budget)}
    return payload


@hub_tool(
    "web.firecrawl_search",
    title="Firecrawl search",
    description="Search the web using Firecrawl.",
    side_effect=SideEffect.READ,
    scopes=["web:search"],
    timeout_ms=35000,
    sync_timeout_ms=28000,
    idempotent=True,
    retry_owner="tool",
    interruptible=True,
    credential_refs=["web_*"],
    max_response_bytes=5 * 1024 * 1024,
    availability=_availability,
    tags=["web", "firecrawl", "search"],
)
async def firecrawl_search(args: FirecrawlSearchArgs, ctx: ToolExecContext) -> dict[str, Any]:
    return await _firecrawl_search_impl(args, ctx)


@hub_tool(
    "web.firecrawl_scrape",
    title="Firecrawl scrape",
    description="Scrape a page using Firecrawl.",
    side_effect=SideEffect.READ,
    scopes=["web:fetch"],
    timeout_ms=65000,
    sync_timeout_ms=28000,
    idempotent=True,
    retry_owner="tool",
    interruptible=True,
    credential_refs=["web_*"],
    max_response_bytes=10 * 1024 * 1024,
    availability=_availability,
    tags=["web", "firecrawl", "fetch"],
)
async def firecrawl_scrape(args: FirecrawlScrapeArgs, ctx: ToolExecContext) -> dict[str, Any]:
    return await _firecrawl_scrape_impl(args, ctx)
