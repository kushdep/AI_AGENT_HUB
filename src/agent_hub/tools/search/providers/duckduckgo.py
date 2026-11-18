"""DuckDuckGo HTML search provider (explicit opt-in)."""

from __future__ import annotations

import re
import time
from html import unescape

from agent_hub.common.egress import GuardedHttp
from agent_hub.tools.search.contracts import ProviderOutcome, ProviderRequest
from agent_hub.tools.search.providers._common import (
    reject_unsupported,
    site_name,
    success_payload,
    timed_search,
)
from agent_hub.tools.search.registry import DESCRIPTORS

PROVIDER_ID = "duckduckgo"
SEARCH_URL = "https://html.duckduckgo.com/html"

_ROW_RE = re.compile(
    r'<a[^>]+class="result__a"[^>]+href="([^"]+)"[^>]*>(.*?)</a>.*?'
    r'(?:class="result__snippet"[^>]*>(.*?)</(?:a|span|div)>)?',
    re.DOTALL | re.IGNORECASE,
)


def _strip_tags(text: str) -> str:
    return unescape(re.sub(r"<[^>]+>", " ", text)).strip()


class DuckDuckGoProvider:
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
        body = {"q": req.query}
        if req.country:
            body["kl"] = f"{req.country.lower()}-en"
        start = time.perf_counter()
        result = await http.request(
            "POST",
            SEARCH_URL,
            data=body,
            headers={"Content-Type": "application/x-www-form-urlencoded"},
            timeout_s=max(0.1, deadline - time.perf_counter()),
        )
        if result.status >= 400:
            return ProviderOutcome(
                kind="upstream",
                error_code=f"http_{result.status}",
                payload={"error": "provider_error", "message": f"DuckDuckGo returned {result.status}."},
            )
        html = result.content.decode("utf-8", errors="replace")
        if "result__a" not in html:
            return ProviderOutcome(
                kind="upstream",
                error_code="malformed_html",
                payload={
                    "error": "provider_error",
                    "message": "DuckDuckGo HTML response could not be parsed.",
                },
            )
        rows = []
        for match in _ROW_RE.finditer(html):
            url = match.group(1)
            title = _strip_tags(match.group(2))
            snippet = _strip_tags(match.group(3) or "")
            rows.append(
                {
                    "title": title,
                    "url": url,
                    "snippet": snippet or None,
                    "siteName": site_name(url),
                }
            )
            if len(rows) >= req.count:
                break
        return ProviderOutcome(
            kind="ok",
            payload=success_payload(PROVIDER_ID, req.query, rows, took_ms=timed_search(start)),
        )


def create() -> DuckDuckGoProvider:
    return DuckDuckGoProvider()
