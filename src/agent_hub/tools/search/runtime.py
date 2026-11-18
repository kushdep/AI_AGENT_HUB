"""Provider selection, fallback, and deadline handling (LLD 19 section 3.5)."""

from __future__ import annotations

import asyncio
from typing import Any

from agent_hub.common.egress import EgressBlocked
from agent_hub.tools.context import ToolExecContext
from agent_hub.tools.errors import ToolFailure
from agent_hub.tools.search.cache import cached_provider_call
from agent_hub.tools.search.config import SearchConfig
from agent_hub.tools.search.contracts import ProviderConfig, ProviderOutcome, ProviderRequest, SearchArgs
from agent_hub.tools.search.credentials import SearchCredentials
from agent_hub.tools.search.registry import all_provider_ids, get_descriptor, provider_for


def select_candidates(
    config: SearchConfig,
    credentials: SearchCredentials,
    *,
    exec_provider: str | None,
) -> tuple[list[str], bool]:
    explicit = exec_provider or config.explicit_provider
    if explicit:
        return [explicit], True
    candidates: list[str] = []
    for pid in all_provider_ids():
        desc = get_descriptor(pid)
        if desc is None or desc.explicit_only:
            continue
        if pid not in config.providers:
            continue
        if credentials.describe_configured(pid):
            candidates.append(pid)
    return candidates, False


def _provider_request(args: SearchArgs, config: SearchConfig, provider_id: str) -> ProviderRequest:
    count = args.count if args.count is not None else config.max_results
    return ProviderRequest(
        provider_id=provider_id,
        query=args.query,
        count=count,
        country=args.country,
        language=args.language,
        freshness=args.freshness,
        date_after=args.date_after,
        date_before=args.date_before,
        search_lang=args.search_lang,
        ui_lang=args.ui_lang,
        provider_config=config.providers.get(provider_id) or ProviderConfig(),
    )


def _failure_from_outcome(outcome: ProviderOutcome, provider: str, query: str = "") -> ToolFailure:
    from agent_hub.tools.search.output import normalize_web_search_output

    payload = normalize_web_search_output(outcome.payload, provider=provider, query=query)
    if outcome.kind == "validation":
        code = "TOOL_ARGS_INVALID"
    elif outcome.kind == "missing_credential":
        code = "TOOL_CREDENTIAL_MISSING"
    elif outcome.kind == "unavailable":
        code = "TOOL_UNAVAILABLE"
    else:
        code = "TOOL_REMOTE_ERROR"
    message = str(payload.get("message", "Search failed."))
    return ToolFailure(
        code,
        message,
        retryable=code == "TOOL_REMOTE_ERROR",
        payload=payload,
        details={"provider": provider, "provider_code": outcome.error_code or payload.get("error")},
    )


async def _invoke_provider(
    provider_id: str,
    req: ProviderRequest,
    ctx: ToolExecContext,
    config: SearchConfig,
    credentials: SearchCredentials,
    *,
    explicit: bool,
    query: str,
) -> tuple[dict[str, Any], bool]:
    provider = provider_for(provider_id)
    desc = get_descriptor(provider_id)
    if provider is None or desc is None:
        raise ToolFailure("TOOL_UNAVAILABLE", f"Provider {provider_id} is not installed.")

    for host in desc.pinned_hosts:
        if not await ctx.upstream.allow(host):
            raise ToolFailure(
                "TOOL_UNAVAILABLE",
                f"Upstream circuit open for {host}.",
                payload={
                    "kind": "error",
                    "provider": provider_id,
                    "error": "provider_error",
                    "message": "Provider temporarily unavailable.",
                },
            )

    cred = await credentials.resolve(provider_id)
    if cred is None and desc.credential_mode == "tool":
        outcome = ProviderOutcome(
            kind="missing_credential",
            error_code=f"missing_{provider_id}_api_key",
            payload={"error": f"missing_{provider_id}_api_key", "message": "missing credential"},
        )
        raise _failure_from_outcome(outcome, provider_id, query)

    remaining = ctx.remaining()
    timeout_s = min(config.provider_timeout_ms / 1000.0, remaining)
    if ctx.http is None:
        raise ToolFailure("TOOL_UNAVAILABLE", "HTTP client is not available for search.")

    http = ctx.http(pinned_hosts=desc.pinned_hosts, timeout_s=timeout_s, max_response_bytes=5 * 1024 * 1024)
    credential_names: list[str] = []
    settings = config.providers.get(provider_id)
    if settings and settings.credential_ref:
        credential_names.append(settings.credential_ref)

    async def producer() -> dict[str, Any]:
        async with http:
            outcome = await provider.search(req, http, cred, asyncio.get_running_loop().time() + timeout_s)
        if outcome.kind == "ok":
            for host in desc.pinned_hosts:
                await ctx.upstream.record(host, ok=True)
            return outcome.payload
        if outcome.kind == "missing_credential" and not explicit:
            return outcome.payload
        for host in desc.pinned_hosts:
            await ctx.upstream.record(host, ok=outcome.kind == "ok")
        raise _failure_from_outcome(outcome, provider_id, query)

    try:
        return await cached_provider_call(
            ctx,
            config,
            req,
            key_fields=desc.cache_key_fields,
            credential_names=credential_names,
            producer=producer,
        )
    except ToolFailure:
        raise
    except EgressBlocked as exc:
        raise ToolFailure(
            "TOOL_TARGET_BLOCKED",
            "Egress to search provider was blocked.",
            payload={
                "kind": "error",
                "provider": provider_id,
                "error": "provider_error",
                "message": str(exc),
            },
            details={"provider": provider_id, "provider_code": exc.reason},
        ) from exc


async def run_web_search(
    args: SearchArgs,
    ctx: ToolExecContext,
    config: SearchConfig,
    credentials: SearchCredentials,
) -> tuple[dict[str, Any], str, bool]:
    if not config.enabled:
        raise ToolFailure(
            "TOOL_UNAVAILABLE",
            "Web search is not enabled for this tenant.",
            payload={
                "kind": "error",
                "provider": "web.search",
                "error": "provider_error",
                "message": "Enable web.search in tenant settings and configure at least one provider.",
            },
        )

    candidates, explicit = select_candidates(config, credentials, exec_provider=ctx.exec_context.provider)
    if not candidates:
        raise ToolFailure(
            "TOOL_UNAVAILABLE",
            "No search provider is configured.",
            payload={
                "kind": "error",
                "provider": "web.search",
                "error": "provider_error",
                "message": "Configure web.search.providers and credentials for this tenant.",
            },
        )

    first_missing: dict[str, Any] | None = None
    first_failure: ToolFailure | None = None

    for index, provider_id in enumerate(candidates):
        if ctx.cancel.is_set():
            raise ToolFailure("TOOL_CANCELLED", "Search was cancelled.")
        if ctx.remaining() <= 0:
            raise ToolFailure("TOOL_TIMEOUT", "Search deadline exceeded.", retryable=True)

        req = _provider_request(args, config, provider_id)
        try:
            payload, cached = await _invoke_provider(
                provider_id, req, ctx, config, credentials, explicit=explicit, query=args.query
            )
        except ToolFailure as failure:
            if explicit or failure.code in {"TOOL_ARGS_INVALID", "TOOL_TARGET_BLOCKED", "TOOL_CANCELLED"}:
                raise
            first_failure = first_failure or failure
            continue

        if payload.get("error"):
            if explicit:
                raise _failure_from_outcome(
                    ProviderOutcome(
                        kind="missing_credential",
                        payload=payload,
                        error_code=str(payload.get("error")),
                    ),
                    provider_id,
                    args.query,
                )
            first_missing = first_missing or payload
            continue

        if index > 0:
            ctx.report(fallback=True, provider=provider_id)
        return payload, provider_id, cached

    if first_failure:
        raise first_failure
    if first_missing:
        raise _failure_from_outcome(
            ProviderOutcome(
                kind="missing_credential",
                payload=first_missing,
                error_code=str(first_missing.get("error")),
            ),
            candidates[0],
            args.query,
        )
    raise ToolFailure(
        "TOOL_REMOTE_ERROR",
        "Every configured search provider failed.",
        retryable=True,
        payload={
            "kind": "error",
            "provider": candidates[-1],
            "error": "provider_error",
            "message": "All providers failed.",
        },
        details={"provider": candidates[-1]},
    )
