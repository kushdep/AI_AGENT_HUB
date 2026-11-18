"""MiniMax search provider."""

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

PROVIDER_ID = "minimax"
ENDPOINTS = {
    "global": "https://api.minimax.io/v1/coding_plan/search",
    "cn": "https://api.minimaxi.com/v1/coding_plan/search",
}


class MiniMaxProvider:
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
        region = req.provider_config.region or "global"
        start = time.perf_counter()
        result = await http.request(
            "POST",
            ENDPOINTS.get(region, ENDPOINTS["global"]),
            json={"q": req.query},
            headers={**bearer_header(credential), "Content-Type": "application/json"},
            timeout_s=max(0.1, deadline - time.perf_counter()),
        )
        if result.status >= 400:
            return ProviderOutcome(
                kind="upstream",
                error_code=f"http_{result.status}",
                payload={"error": "provider_error", "message": f"MiniMax API returned {result.status}."},
            )
        data = json_body(result)
        rows = []
        for entry in (data.get("results") or data.get("data") or [])[: req.count]:
            if not isinstance(entry, dict):
                continue
            rows.append(
                {
                    "title": entry.get("title") or entry.get("name") or "",
                    "url": entry.get("url") or entry.get("link") or "",
                    "snippet": entry.get("snippet") or entry.get("content"),
                    "siteName": site_name(str(entry.get("url") or entry.get("link") or "")),
                }
            )
        return ProviderOutcome(
            kind="ok",
            payload=success_payload(PROVIDER_ID, req.query, rows, took_ms=timed_search(start)),
        )


def create() -> MiniMaxProvider:
    return MiniMaxProvider()
