"""Shared Firecrawl HTTP client (LLD 19 section 7.2, LLD 20)."""

from __future__ import annotations

from dataclasses import dataclass
from typing import Any, Literal
from urllib.parse import urlparse

from agent_hub.common.egress import GuardedHttp, HttpResult

DEFAULT_BASE = "https://api.firecrawl.dev"
DEFAULT_MAX_AGE_MS = 172_800_000


@dataclass(frozen=True)
class FirecrawlScrapeResult:
    url: str
    final_url: str
    status: int
    title: str | None
    markdown: str
    metadata: dict[str, Any]


class FirecrawlClient:
    def __init__(self, api_key: str, *, base_url: str = DEFAULT_BASE) -> None:
        self._api_key = api_key
        self._base = base_url.rstrip("/")
        self._host = urlparse(self._base).hostname or "api.firecrawl.dev"

    @property
    def host(self) -> str:
        return self._host

    async def search(
        self,
        http: GuardedHttp,
        *,
        query: str,
        count: int,
        timeout_s: float,
        sources: list[str] | None = None,
        categories: list[str] | None = None,
        include_domains: list[str] | None = None,
        exclude_domains: list[str] | None = None,
        tbs: str | None = None,
        location: str | None = None,
        country: str | None = None,
        scrape_results: bool = False,
    ) -> HttpResult:
        body: dict[str, Any] = {"query": query, "limit": count}
        if sources:
            body["sources"] = sources
        if categories:
            body["categories"] = categories
        if include_domains:
            body["includeDomains"] = include_domains
        if exclude_domains:
            body["excludeDomains"] = exclude_domains
        if tbs:
            body["tbs"] = tbs
        if location:
            body["location"] = location
        if country:
            body["country"] = country
        if scrape_results:
            body["scrapeOptions"] = {"formats": ["markdown"]}
        return await http.request(
            "POST",
            f"{self._base}/v2/search",
            json=body,
            headers={"Authorization": f"Bearer {self._api_key}", "Content-Type": "application/json"},
            timeout_s=timeout_s,
        )

    async def scrape(
        self,
        http: GuardedHttp,
        *,
        url: str,
        timeout_s: float,
        extract_mode: Literal["markdown", "text"] = "markdown",
        only_main_content: bool | None = None,
        max_age_ms: int | None = None,
        proxy: Literal["auto", "basic", "stealth"] | None = None,
        store_in_cache: bool | None = None,
    ) -> FirecrawlScrapeResult:
        body: dict[str, Any] = {
            "url": url,
            "formats": ["markdown"],
            "onlyMainContent": True if only_main_content is None else only_main_content,
            "timeout": int(timeout_s * 1000),
            "maxAge": max_age_ms if max_age_ms is not None else DEFAULT_MAX_AGE_MS,
        }
        if proxy is not None:
            body["proxy"] = proxy
        if store_in_cache is not None:
            body["storeInCache"] = store_in_cache
        result = await http.request(
            "POST",
            f"{self._base}/v2/scrape",
            json=body,
            headers={"Authorization": f"Bearer {self._api_key}", "Content-Type": "application/json"},
            timeout_s=timeout_s,
            max_bytes=10 * 1024 * 1024,
            allow_truncate=False,
        )
        data = result.json() if result.content else {}
        payload = data.get("data", data) if isinstance(data, dict) else {}
        if not isinstance(payload, dict):
            payload = {}
        markdown = ""
        if isinstance(payload.get("markdown"), str):
            markdown = payload["markdown"]
        raw_metadata = payload.get("metadata")
        metadata: dict[str, Any] = raw_metadata if isinstance(raw_metadata, dict) else {}
        title = metadata.get("title") if isinstance(metadata.get("title"), str) else None
        if extract_mode == "text":
            from agent_hub.tools.retrieval.extract import markdown_to_text

            markdown = markdown_to_text(markdown)
        final_url = metadata.get("sourceURL") if isinstance(metadata.get("sourceURL"), str) else result.url
        return FirecrawlScrapeResult(
            url=url,
            final_url=str(final_url),
            status=result.status,
            title=title,
            markdown=markdown,
            metadata=metadata,
        )
