"""Firecrawl and Tavily dedicated tool tests (LLD 20)."""

from __future__ import annotations

import asyncio
from typing import Any

import httpx
import pytest
import respx

from agent_hub.common.egress import EgressPolicy, GuardedHttp
from agent_hub.common.specs import TenantSettings
from agent_hub.tools.context import ToolExecContext
from agent_hub.tools.native.builtin import firecrawl_tools as _fc  # noqa: F401
from agent_hub.tools.native.builtin import tavily_tools as _tv  # noqa: F401
from agent_hub.tools.native.builtin.firecrawl_tools import _firecrawl_scrape_impl, _firecrawl_search_impl
from agent_hub.tools.native.builtin.tavily_tools import _tavily_extract_impl, _tavily_search_impl
from agent_hub.tools.native.decorator import get_native
from agent_hub.tools.retrieval.contracts import (
    FirecrawlScrapeArgs,
    FirecrawlSearchArgs,
    TavilyExtractArgs,
    TavilySearchArgs,
)


class FakeCredentials:
    def describe(self, name: str) -> object | None:
        return object() if name == "web_firecrawl" or name == "web_tavily" else None

    def configured(self, prefix: str = "") -> list[str]:
        return ["web_firecrawl", "web_tavily"] if prefix == "web_" else []

    async def get(self, name: str) -> dict[str, Any]:
        return {"kind": "api_key", "value": "test-key"}


class FakeResolver:
    async def resolve(self, host: str, port: int) -> list[str]:
        return ["93.184.216.34"]


def tavily_settings() -> TenantSettings:
    return TenantSettings.model_validate(
        {
            "web": {
                "tavily": {"credential_ref": "web_tavily"},
                "firecrawl": {"credential_ref": "web_firecrawl"},
            }
        }
    )


def ctx(settings: TenantSettings) -> ToolExecContext:
    loop = asyncio.get_running_loop()
    policy = EgressPolicy(resolver=FakeResolver())
    return ToolExecContext(
        tenant_id="ten_test",
        user_id="u1",
        tool_call_id="tcl_1",
        tenant_settings=settings,
        credentials=FakeCredentials(),  # type: ignore[arg-type]
        deadline=loop.time() + 30,
        http=lambda **h: GuardedHttp(
            policy,
            timeout_s=h.get("timeout_s", 10),
            max_response_bytes=h.get("max_response_bytes", 5 * 1024 * 1024),
            pinned_hosts=h.get("pinned_hosts", ()),
        ),
    )


def test_tools_registered() -> None:
    for name in (
        "web.firecrawl_search",
        "web.firecrawl_scrape",
        "web.tavily_search",
        "web.tavily_extract",
    ):
        tool = get_native(name)
        assert tool is not None
        assert tool.spec.retry_owner == "tool"


def test_firecrawl_domains_mutual_exclusion() -> None:
    with pytest.raises(Exception):
        FirecrawlSearchArgs(
            query="q",
            includeDomains=["a.com"],
            excludeDomains=["b.com"],
        )


def test_tavily_chunks_require_query() -> None:
    with pytest.raises(Exception):
        TavilyExtractArgs(urls=["https://example.com"], chunks_per_source=2)


@respx.mock
async def test_firecrawl_search() -> None:
    payload = {
        "data": {
            "web": [
                {"title": "A", "url": "https://example.com/a", "description": "da"},
            ]
        }
    }
    respx.post("https://api.firecrawl.dev/v2/search").mock(
        return_value=httpx.Response(200, json=payload),
    )
    out = await _firecrawl_search_impl(FirecrawlSearchArgs(query="hello"), ctx(tavily_settings()))
    assert out["provider"] == "firecrawl"
    assert out["results"][0]["url"] == "https://example.com/a"
    assert out["externalContent"]["wrapped"] is False


@respx.mock
async def test_firecrawl_scrape() -> None:
    payload = {
        "success": True,
        "data": {"markdown": "# Hello", "metadata": {"title": "Hello", "sourceURL": "https://example.com"}},
    }
    respx.post("https://api.firecrawl.dev/v2/scrape").mock(return_value=httpx.Response(200, json=payload))
    out = await _firecrawl_scrape_impl(
        FirecrawlScrapeArgs(url="https://example.com"),
        ctx(tavily_settings()),
    )
    assert out["extractor"] == "firecrawl"
    assert "Hello" in out["text"]


@respx.mock
async def test_tavily_search() -> None:
    respx.post("https://api.tavily.com/search").mock(
        return_value=httpx.Response(
            200,
            json={"results": [{"title": "T", "url": "https://example.com", "content": "snippet"}]},
        ),
    )
    out = await _tavily_search_impl(TavilySearchArgs(query="news"), ctx(tavily_settings()))
    assert out["provider"] == "tavily"
    assert out["results"][0]["content"] == "snippet"


@respx.mock
async def test_tavily_extract_partial_failure() -> None:
    respx.post("https://api.tavily.com/extract").mock(
        return_value=httpx.Response(
            200,
            json={"results": [{"url": "https://example.com", "raw_content": "body"}]},
        ),
    )
    args = TavilyExtractArgs(urls=["https://example.com", "http://127.0.0.1/private"])
    out = await _tavily_extract_impl(args, ctx(tavily_settings()))
    assert out["results"]
    assert out["failedResults"]
    assert out["failedResults"][0]["error"] == "blocked"
