"""Exa search provider."""

from __future__ import annotations

import time
from typing import Any

from agent_hub.common.egress import GuardedHttp
from agent_hub.tools.search.contracts import ProviderOutcome, ProviderRequest
from agent_hub.tools.search.providers._common import (
    api_key_from_credential,
    bearer_header,
    json_body,
    missing_api_key,
    reject_unsupported,
    site_name,
    success_payload,
    timed_search,
)
from agent_hub.tools.search.registry import DESCRIPTORS

PROVIDER_ID = "exa"
DEFAULT_BASE = "https://api.exa.ai"


class ExaProvider:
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
        base = (req.provider_config.base_url or DEFAULT_BASE).rstrip("/")
        body: dict[str, Any] = {"query": req.query, "numResults": req.count, "type": "auto"}
        if req.freshness:
            body["startPublishedDate"] = req.freshness
        if req.date_after:
            body["startPublishedDate"] = req.date_after
        if req.date_before:
            body["endPublishedDate"] = req.date_before
        start = time.perf_counter()
        result = await http.request(
            "POST",
            f"{base}/search",
            json=body,
            headers={**bearer_header(credential), "Content-Type": "application/json", "x-api-key": api_key},
            timeout_s=max(0.1, deadline - time.perf_counter()),
        )
        if result.status >= 400:
            return ProviderOutcome(
                kind="upstream",
                error_code=f"http_{result.status}",
                payload={"error": "provider_error", "message": f"Exa API returned {result.status}."},
            )
        data = json_body(result)
        rows = []
        for entry in (data.get("results") or [])[: req.count]:
            if not isinstance(entry, dict):
                continue
            snippet = entry.get("text") or (entry.get("highlights") or [None])[0]
            rows.append(
                {
                    "title": entry.get("title") or "",
                    "url": entry.get("url") or "",
                    "snippet": snippet,
                    "published": entry.get("publishedDate"),
                    "siteName": site_name(str(entry.get("url") or "")),
                }
            )
        return ProviderOutcome(
            kind="ok",
            payload=success_payload(PROVIDER_ID, req.query, rows, took_ms=timed_search(start)),
        )


def create() -> ExaProvider:
    return ExaProvider()
