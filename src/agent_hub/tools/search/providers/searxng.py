"""SearXNG provider."""

from __future__ import annotations

import time
from urllib.parse import urlencode

from agent_hub.common.egress import GuardedHttp
from agent_hub.tools.search.contracts import ProviderOutcome, ProviderRequest
from agent_hub.tools.search.providers._common import (
    json_body,
    reject_unsupported,
    site_name,
    success_payload,
    timed_search,
)
from agent_hub.tools.search.registry import DESCRIPTORS

PROVIDER_ID = "searxng"


class SearxngProvider:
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
        base = req.provider_config.base_url
        if not base:
            return ProviderOutcome(
                kind="missing_credential",
                error_code="missing_searxng_base_url",
                payload={"error": "missing_searxng_base_url", "message": "SearXNG base_url is required."},
            )
        params = {"q": req.query, "format": "json", "pageno": "1"}
        if req.language:
            params["language"] = req.language
        start = time.perf_counter()
        result = await http.request(
            "GET",
            f"{base.rstrip('/')}/search?{urlencode(params)}",
            timeout_s=max(0.1, deadline - time.perf_counter()),
        )
        if result.status >= 400:
            return ProviderOutcome(
                kind="upstream",
                error_code=f"http_{result.status}",
                payload={"error": "provider_error", "message": f"SearXNG returned {result.status}."},
            )
        data = json_body(result)
        rows = []
        for entry in (data.get("results") or [])[: req.count]:
            if not isinstance(entry, dict):
                continue
            rows.append(
                {
                    "title": entry.get("title") or "",
                    "url": entry.get("url") or "",
                    "snippet": entry.get("content"),
                    "siteName": site_name(str(entry.get("url") or "")),
                }
            )
        return ProviderOutcome(
            kind="ok",
            payload=success_payload(PROVIDER_ID, req.query, rows, took_ms=timed_search(start)),
        )


def create() -> SearxngProvider:
    return SearxngProvider()
