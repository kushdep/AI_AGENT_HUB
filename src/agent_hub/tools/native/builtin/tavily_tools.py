"""Tavily dedicated tools (LLD 20 section 3.6-3.7)."""

from __future__ import annotations

import time
from typing import Any

from agent_hub.common.specs import TenantSettings
from agent_hub.common.text import truncate_utf16
from agent_hub.common.tool_specs import SideEffect
from agent_hub.store.records import CredentialMeta
from agent_hub.tools.context import ToolExecContext
from agent_hub.tools.errors import ToolFailure
from agent_hub.tools.executor.adapters.http_errors import egress_errors, status_failure
from agent_hub.tools.native.decorator import hub_tool
from agent_hub.tools.providers.tavily import DEFAULT_BASE, TavilyClient
from agent_hub.tools.retrieval.budget import (
    MULTI_SOURCE_PROSE_BUDGET,
    TAVILY_SEARCH_PROSE_BUDGET,
    allocate_multi_source,
    fit_inline,
)
from agent_hub.tools.retrieval.cache import cached_call
from agent_hub.tools.retrieval.contracts import (
    ProviderGroupConfig,
    TavilyExtractArgs,
    TavilySearchArgs,
    external_content_stamp,
    validate_http_url,
)
from agent_hub.tools.retrieval.credentials import require_provider

_ERROR_CHARS = 4_000


def _availability(settings: TenantSettings, described: dict[str, CredentialMeta]) -> str | None:
    ref = settings.web.tavily.credential_ref
    if ref is None:
        return "Tavily is not configured for this tenant."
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


async def _tavily_search_impl(args: TavilySearchArgs, ctx: ToolExecContext) -> dict[str, Any]:
    config = ProviderGroupConfig.from_settings(ctx.tenant_settings.web.tavily)
    ref, base = require_provider(ctx, config, label="Tavily")
    if ctx.http is None:
        raise ToolFailure("TOOL_UNAVAILABLE", "HTTP client is not available.")
    count = args.max_results or 5
    client = TavilyClient(await _api_key(ctx, ref), base_url=base or DEFAULT_BASE)

    async def produce() -> dict[str, Any]:
        started = time.perf_counter()
        timeout_s = min(30.0, max(0.1, ctx.remaining()))
        assert ctx.http is not None
        http = ctx.http(pinned_hosts=(client.host,), max_response_bytes=5 * 1024 * 1024, timeout_s=timeout_s)
        async with egress_errors():
            result = await client.search(
                http,
                query=args.query,
                count=count,
                freshness=args.time_range,
                timeout_s=timeout_s,
                search_depth=args.search_depth,
                topic=args.topic,
                include_answer=args.include_answer,
                include_domains=args.include_domains,
                exclude_domains=args.exclude_domains,
            )
        if result.status >= 400:
            raise status_failure(result.status, payload={"reason": "provider_error"})
        data = result.json() if result.content else {}
        rows, answer = _normalize_tavily_search(data, count, include_answer=args.include_answer)
        payload: dict[str, Any] = {
            "query": args.query,
            "provider": "tavily",
            "results": rows,
            "externalContent": external_content_stamp("tavily_search", provider="tavily"),
            "tookMs": int((time.perf_counter() - started) * 1000),
        }
        if answer:
            payload["answer"] = answer
        if any(row.get("truncated") for row in rows):
            payload["truncated"] = True
        return fit_inline(payload, shrink=_shrink_tavily_search)

    key = [args.model_dump(mode="json"), base, ref]
    out, hit = await cached_call(
        ctx,
        namespace="web.tavily_search",
        key_parts=key,
        ttl_s=config.cache_ttl_s,
        credential_names=(ref,),
        producer=produce,
    )
    if hit:
        out["cached"] = True
    return out


async def _tavily_extract_impl(args: TavilyExtractArgs, ctx: ToolExecContext) -> dict[str, Any]:
    config = ProviderGroupConfig.from_settings(ctx.tenant_settings.web.tavily)
    ref, base = require_provider(ctx, config, label="Tavily")
    if ctx.http is None:
        raise ToolFailure("TOOL_UNAVAILABLE", "HTTP client is not available.")
    client = TavilyClient(await _api_key(ctx, ref), base_url=base or DEFAULT_BASE)

    async def produce() -> dict[str, Any]:
        started = time.perf_counter()
        timeout_s = min(60.0, max(0.1, ctx.remaining()))
        assert ctx.http is not None
        http = ctx.http(pinned_hosts=(client.host,), max_response_bytes=10 * 1024 * 1024, timeout_s=timeout_s)
        allowed: list[str] = []
        failed: list[dict[str, str]] = []
        for raw in args.urls:
            try:
                allowed.append(validate_http_url(raw))
            except ValueError as exc:
                failed.append({"url": raw, "error": str(exc)})
                continue
            try:
                async with egress_errors():
                    await http.policy.check_url(allowed[-1])
            except ToolFailure as exc:
                if exc.code != "TOOL_TARGET_BLOCKED":
                    raise
                failed.append({"url": allowed.pop(), "error": "blocked"})
        if not allowed and failed:
            raise ToolFailure(
                "TOOL_REMOTE_ERROR",
                "Every URL failed to extract.",
                payload={"failedResults": failed},
                details={"reason": "provider_error"},
            )
        async with egress_errors():
            result = await client.extract(
                http,
                urls=allowed,
                timeout_s=timeout_s,
                query=args.query,
                extract_depth=args.extract_depth,
                chunks_per_source=args.chunks_per_source,
                include_images=args.include_images,
            )
        if result.status >= 400:
            raise status_failure(result.status, payload={"reason": "provider_error"})
        data = result.json() if result.content else {}
        rows = _normalize_tavily_extract(data)
        payload: dict[str, Any] = {
            "results": rows,
            "failedResults": failed,
            "externalContent": external_content_stamp("tavily_extract", provider="tavily"),
            "tookMs": int((time.perf_counter() - started) * 1000),
        }
        if failed:
            payload["truncated"] = True
        return fit_inline(payload, shrink=_shrink_rows)

    key = [args.model_dump(mode="json"), base, ref]
    out, hit = await cached_call(
        ctx,
        namespace="web.tavily_extract",
        key_parts=key,
        ttl_s=config.cache_ttl_s,
        credential_names=(ref,),
        producer=produce,
    )
    if hit:
        out["cached"] = True
    return out


def _normalize_tavily_search(
    data: Any, count: int, *, include_answer: bool
) -> tuple[list[dict[str, Any]], str | None]:
    items = data.get("results", []) if isinstance(data, dict) else []
    prose: list[str] = []
    rows: list[dict[str, Any]] = []
    for entry in items[:count]:
        if not isinstance(entry, dict):
            continue
        url = entry.get("url")
        if not isinstance(url, str):
            continue
        try:
            url = validate_http_url(url)
        except ValueError:
            continue
        content = entry.get("content") if isinstance(entry.get("content"), str) else ""
        row: dict[str, Any] = {"title": str(entry.get("title") or ""), "url": url, "content": content}
        if isinstance(entry.get("score"), (int, float)):
            row["score"] = entry["score"]
        if isinstance(entry.get("published_date"), str):
            row["published"] = entry["published_date"]
        prose.append(str(content or ""))
        rows.append(row)
    texts = list(prose)
    answer = None
    if include_answer and isinstance(data, dict) and isinstance(data.get("answer"), str):
        answer = data["answer"]
        texts.append(answer)
    budget = TAVILY_SEARCH_PROSE_BUDGET
    if texts:
        parts = allocate_multi_source(texts, budget)
        cursor = 0
        for row in rows:
            if not row.get("content"):
                continue
            text, truncated, returned, raw = parts[cursor]
            cursor += 1
            row["content"] = text
            row["contentLength"] = raw
            row["returnedLength"] = returned
            row["truncated"] = truncated
        if answer is not None and cursor < len(parts):
            answer, _, _, _ = parts[cursor]
    return rows, answer


def _normalize_tavily_extract(data: Any) -> list[dict[str, Any]]:
    items = data.get("results", []) if isinstance(data, dict) else []
    raw_texts: list[str] = []
    rows: list[dict[str, Any]] = []
    for entry in items:
        if not isinstance(entry, dict):
            continue
        url = entry.get("url")
        if not isinstance(url, str):
            continue
        try:
            url = validate_http_url(url)
        except ValueError:
            continue
        raw = entry.get("raw_content") or entry.get("rawContent") or ""
        if not isinstance(raw, str):
            raw = ""
        row: dict[str, Any] = {"url": url, "rawContent": raw}
        images = entry.get("images")
        if isinstance(images, list):
            row["images"] = images
        raw_texts.append(raw)
        rows.append(row)
    if raw_texts:
        budgeted = allocate_multi_source(raw_texts, MULTI_SOURCE_PROSE_BUDGET)
        for idx, row in enumerate(rows):
            text, truncated, returned, raw = budgeted[idx]
            row["rawContent"] = text
            row["contentLength"] = raw
            row["returnedLength"] = returned
            row["truncated"] = truncated
    return rows


def _shrink_tavily_search(payload: dict[str, Any], budget: int) -> dict[str, Any]:
    share = max(80, budget // max(1, len(payload.get("results", [])) + (1 if payload.get("answer") else 0)))
    for row in payload.get("results", []):
        if isinstance(row.get("content"), str):
            row["content"] = truncate_utf16(row["content"], share)
    if isinstance(payload.get("answer"), str):
        payload["answer"] = truncate_utf16(payload["answer"], share)
    return payload


def _shrink_rows(payload: dict[str, Any], budget: int) -> dict[str, Any]:
    share = max(80, budget // max(1, len(payload.get("results", []))))
    for row in payload.get("results", []):
        if isinstance(row.get("rawContent"), str):
            row["rawContent"] = truncate_utf16(row["rawContent"], share)
    return payload


@hub_tool(
    "web.tavily_search",
    title="Tavily search",
    description="Search the web using Tavily.",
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
    tags=["web", "tavily", "search"],
)
async def tavily_search(args: TavilySearchArgs, ctx: ToolExecContext) -> dict[str, Any]:
    return await _tavily_search_impl(args, ctx)


@hub_tool(
    "web.tavily_extract",
    title="Tavily extract",
    description="Extract content from URLs using Tavily.",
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
    tags=["web", "tavily", "fetch"],
)
async def tavily_extract(args: TavilyExtractArgs, ctx: ToolExecContext) -> dict[str, Any]:
    return await _tavily_extract_impl(args, ctx)
