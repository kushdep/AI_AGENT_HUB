"""Brave Search provider (LLD 19 section 7.2)."""

from __future__ import annotations

import time
from datetime import date
from typing import Any
from urllib.parse import urlencode

from agent_hub.common.egress import GuardedHttp
from agent_hub.tools.search.contracts import ProviderOutcome, ProviderRequest
from agent_hub.tools.search.providers._common import (
    api_key_from_credential,
    json_body,
    missing_api_key,
    reject_unsupported,
    site_name,
    success_payload,
    timed_search,
)
from agent_hub.tools.search.registry import DESCRIPTORS

PROVIDER_ID = "brave"
DEFAULT_BASE = "https://api.search.brave.com"

_BRAVE_COUNTRIES = frozenset(
    {
        "AR",
        "AU",
        "AT",
        "BE",
        "BR",
        "CA",
        "CL",
        "DK",
        "FI",
        "FR",
        "DE",
        "GR",
        "HK",
        "IN",
        "ID",
        "IT",
        "JP",
        "KR",
        "MY",
        "MX",
        "NL",
        "NZ",
        "NO",
        "CN",
        "PL",
        "PT",
        "PH",
        "RU",
        "SA",
        "ZA",
        "ES",
        "SE",
        "CH",
        "TW",
        "TR",
        "GB",
        "US",
        "ALL",
    }
)


class BraveProvider:
    descriptor = DESCRIPTORS[PROVIDER_ID]

    async def search(
        self,
        req: ProviderRequest,
        http: GuardedHttp,
        credential: dict | None,
        deadline: float,
    ) -> ProviderOutcome:
        blocked = reject_unsupported(req, self.descriptor.capabilities)
        if blocked is not None:
            return blocked
        api_key = api_key_from_credential(credential)
        if not api_key:
            return missing_api_key(PROVIDER_ID)

        mode = req.provider_config.mode or "web"
        base = (req.provider_config.base_url or DEFAULT_BASE).rstrip("/")
        if mode == "llm_context" and req.ui_lang:
            return ProviderOutcome(
                kind="validation",
                error_code="unsupported_ui_lang",
                payload={
                    "error": "unsupported_ui_lang",
                    "message": "ui_lang is not supported in Brave llm_context mode.",
                },
            )
        if mode == "llm_context" and req.date_before and not req.date_after:
            return ProviderOutcome(
                kind="validation",
                error_code="unsupported_date_filter",
                payload={
                    "error": "unsupported_date_filter",
                    "message": "Brave llm-context mode requires date_after when date_before is set.",
                },
            )

        country = req.country.upper() if req.country else None
        if country and country not in _BRAVE_COUNTRIES:
            country = "ALL"

        path = "/res/v1/llm/context" if mode == "llm_context" else "/res/v1/web/search"
        params: dict[str, Any] = {"q": req.query, "count": req.count}
        if country:
            params["country"] = country
        if req.search_lang or req.language:
            params["search_lang"] = (req.search_lang or req.language or "").lower()
        if req.ui_lang and mode == "web":
            params["ui_lang"] = req.ui_lang
        if req.freshness:
            params["freshness"] = req.freshness
        elif req.date_after and req.date_before:
            params["freshness"] = f"{req.date_after}to{req.date_before}"
        elif req.date_after:
            params["freshness"] = f"{req.date_after}to{date.today().isoformat()}"
        elif mode == "web" and req.date_before:
            params["freshness"] = f"1970-01-01to{req.date_before}"

        start = time.perf_counter()
        result = await http.request(
            "GET",
            f"{base}{path}?{urlencode(params)}",
            headers={"Accept": "application/json", "X-Subscription-Token": api_key},
            timeout_s=max(0.1, deadline - time.perf_counter()),
        )
        if result.status >= 400:
            return ProviderOutcome(
                kind="upstream",
                error_code=f"http_{result.status}",
                payload={"error": "provider_error", "message": f"Brave API returned {result.status}."},
            )
        data = json_body(result)
        rows: list[dict[str, Any]] = []
        if mode == "llm_context":
            generic = data.get("grounding", {}).get("generic", [])
            if isinstance(generic, list):
                for entry in generic[: req.count]:
                    if not isinstance(entry, dict):
                        continue
                    snippet = None
                    snippets = entry.get("snippets")
                    if isinstance(snippets, list) and snippets:
                        snippet = " ".join(s for s in snippets if isinstance(s, str))
                    rows.append(
                        {
                            "title": entry.get("title") or "",
                            "url": entry.get("url") or "",
                            "snippet": snippet,
                            "siteName": site_name(str(entry.get("url") or "")),
                        }
                    )
        else:
            web = data.get("web", {})
            results = web.get("results", []) if isinstance(web, dict) else []
            for entry in results[: req.count]:
                if not isinstance(entry, dict):
                    continue
                rows.append(
                    {
                        "title": entry.get("title") or "",
                        "url": entry.get("url") or "",
                        "snippet": entry.get("description") or entry.get("snippet"),
                        "published": entry.get("age"),
                        "siteName": site_name(str(entry.get("url") or "")),
                    }
                )
        return ProviderOutcome(
            kind="ok",
            payload=success_payload(PROVIDER_ID, req.query, rows, took_ms=timed_search(start)),
        )


def create() -> BraveProvider:
    return BraveProvider()
