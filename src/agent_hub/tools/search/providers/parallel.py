"""Parallel search provider."""

from __future__ import annotations

import time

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

PROVIDER_ID = "parallel"
DEFAULT_BASE = "https://api.parallel.ai"


class ParallelProvider:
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
        start = time.perf_counter()
        result = await http.request(
            "POST",
            f"{base}/v1/search",
            json={"query": req.query, "limit": req.count},
            headers={**bearer_header(credential), "Content-Type": "application/json"},
            timeout_s=max(0.1, deadline - time.perf_counter()),
        )
        if result.status >= 400:
            return ProviderOutcome(
                kind="upstream",
                error_code=f"http_{result.status}",
                payload={"error": "provider_error", "message": f"Parallel API returned {result.status}."},
            )
        data = json_body(result)
        data.pop("session_id", None)
        data.pop("sessionId", None)
        rows = []
        for entry in (data.get("results") or data.get("data") or [])[: req.count]:
            if not isinstance(entry, dict):
                continue
            rows.append(
                {
                    "title": entry.get("title") or "",
                    "url": entry.get("url") or "",
                    "snippet": entry.get("snippet") or entry.get("content"),
                    "siteName": site_name(str(entry.get("url") or "")),
                }
            )
        return ProviderOutcome(
            kind="ok",
            payload=success_payload(PROVIDER_ID, req.query, rows, took_ms=timed_search(start)),
        )


def create() -> ParallelProvider:
    return ParallelProvider()
