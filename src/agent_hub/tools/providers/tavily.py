"""Shared Tavily HTTP client (LLD 19 section 7.2, LLD 20)."""

from __future__ import annotations

from typing import Any, Literal
from urllib.parse import urlparse

from agent_hub.common.egress import GuardedHttp, HttpResult

DEFAULT_BASE = "https://api.tavily.com"


class TavilyClient:
    def __init__(self, api_key: str, *, base_url: str = DEFAULT_BASE) -> None:
        self._api_key = api_key
        self._base = base_url.rstrip("/")
        self._host = urlparse(self._base).hostname or "api.tavily.com"

    @property
    def host(self) -> str:
        return self._host

    async def search(
        self,
        http: GuardedHttp,
        *,
        query: str,
        count: int,
        freshness: str | None = None,
        timeout_s: float,
        search_depth: Literal["basic", "advanced"] = "basic",
        topic: Literal["general", "news", "finance"] = "general",
        include_answer: bool = False,
        include_domains: list[str] | None = None,
        exclude_domains: list[str] | None = None,
    ) -> HttpResult:
        body: dict[str, Any] = {
            "api_key": self._api_key,
            "query": query,
            "max_results": count,
            "include_answer": include_answer,
            "search_depth": search_depth,
            "topic": topic,
        }
        if freshness:
            body["time_range"] = freshness
        if include_domains:
            body["include_domains"] = include_domains
        if exclude_domains:
            body["exclude_domains"] = exclude_domains
        return await http.request(
            "POST",
            f"{self._base}/search",
            json=body,
            headers={"Content-Type": "application/json"},
            timeout_s=timeout_s,
        )

    async def extract(
        self,
        http: GuardedHttp,
        *,
        urls: list[str],
        timeout_s: float,
        query: str | None = None,
        extract_depth: Literal["basic", "advanced"] = "basic",
        chunks_per_source: int | None = None,
        include_images: bool = False,
    ) -> HttpResult:
        body: dict[str, Any] = {
            "api_key": self._api_key,
            "urls": urls,
            "extract_depth": extract_depth,
            "include_images": include_images,
        }
        if query:
            body["query"] = query
        if chunks_per_source is not None:
            body["chunks_per_source"] = chunks_per_source
        return await http.request(
            "POST",
            f"{self._base}/extract",
            json=body,
            headers={"Content-Type": "application/json"},
            timeout_s=timeout_s,
            max_bytes=10 * 1024 * 1024,
            allow_truncate=False,
        )
