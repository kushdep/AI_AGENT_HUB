"""Shared helpers for search provider adapters."""

from __future__ import annotations

import json
import time
from typing import Any
from urllib.parse import urlparse

from agent_hub.common.egress import HttpResult
from agent_hub.tools.search.contracts import (
    ProviderOutcome,
    ProviderRequest,
    external_content_stamp,
)

FILTER_FIELDS = (
    "country",
    "language",
    "freshness",
    "date_after",
    "date_before",
    "search_lang",
    "ui_lang",
)


def reject_unsupported(req: ProviderRequest, allowed: frozenset[str]) -> ProviderOutcome | None:
    for name in FILTER_FIELDS:
        if getattr(req, name) is not None and name not in allowed:
            return ProviderOutcome(
                kind="validation",
                error_code="unsupported_filter",
                payload={
                    "error": "unsupported_filter",
                    "message": f"{req.provider_id} does not support the {name} parameter.",
                },
            )
    return None


def missing_api_key(provider: str) -> ProviderOutcome:
    code = f"missing_{provider}_api_key"
    return ProviderOutcome(
        kind="missing_credential",
        error_code=code,
        payload={
            "error": code,
            "message": f"Search provider {provider} is not configured with an API key.",
            "docs": "https://docs.openclaw.ai/tools/web",
        },
    )


def api_key_from_credential(credential: dict[str, Any] | None) -> str | None:
    if not credential:
        return None
    for key in ("value", "token", "api_key"):
        raw = credential.get(key)
        if isinstance(raw, str) and raw.strip():
            return raw.strip()
    return None


def bearer_header(credential: dict[str, Any] | None) -> dict[str, str]:
    token = api_key_from_credential(credential)
    return {"Authorization": f"Bearer {token}"} if token else {}


def json_body(result: HttpResult) -> dict[str, Any]:
    return json.loads(result.content.decode("utf-8", errors="replace"))


def site_name(url: str) -> str | None:
    try:
        host = urlparse(url).hostname
        return host.removeprefix("www.") if host else None
    except Exception:
        return None


def success_payload(
    provider: str,
    query: str,
    results: list[dict[str, Any]],
    *,
    took_ms: int | None = None,
    cached: bool = False,
) -> dict[str, Any]:
    payload: dict[str, Any] = {
        "query": query,
        "provider": provider,
        "count": len(results),
        "results": results,
        "externalContent": external_content_stamp(provider),
    }
    if took_ms is not None:
        payload["tookMs"] = took_ms
    if cached:
        payload["cached"] = True
    return payload


def timed_search(start: float) -> int:
    return int((time.perf_counter() - start) * 1000)
