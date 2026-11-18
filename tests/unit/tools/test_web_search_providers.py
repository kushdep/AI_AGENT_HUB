"""Provider adapter unit tests (respx)."""

from __future__ import annotations

import httpx
import respx

from agent_hub.common.egress import EgressPolicy, GuardedHttp
from agent_hub.tools.search.contracts import ProviderConfig, ProviderRequest
from agent_hub.tools.search.providers.brave import BraveProvider
from agent_hub.tools.search.providers.tavily import TavilyProvider


class FakeResolver:
    def __init__(self, answers: dict[str, list[str]]) -> None:
        self.answers = answers

    async def resolve(self, host: str, port: int) -> list[str]:
        return self.answers.get(host, ["93.184.216.34"])


def policy() -> EgressPolicy:
    return EgressPolicy(
        resolver=FakeResolver(
            {
                "api.search.brave.com": ["93.184.216.34"],
                "api.tavily.com": ["93.184.216.34"],
            }
        )
    )


@respx.mock
async def test_brave_maps_web_results() -> None:
    respx.get(url__regex=r"https://api\.search\.brave\.com/.*").mock(
        return_value=httpx.Response(
            200,
            json={"web": {"results": [{"title": "A", "url": "https://a.test", "description": "snip"}]}},
        )
    )
    async with GuardedHttp(policy()) as http:
        req = ProviderRequest(provider_id="brave", query="hub", count=3, provider_config=ProviderConfig())
        outcome = await BraveProvider().search(req, http, {"kind": "api_key", "value": "k"}, deadline=1e12)
    assert outcome.kind == "ok"
    assert outcome.payload["results"][0]["title"] == "A"


async def test_tavily_rejects_country() -> None:
    async with GuardedHttp(policy()) as http:
        req = ProviderRequest(
            provider_id="tavily",
            query="hub",
            count=3,
            country="US",
            provider_config=ProviderConfig(),
        )
        outcome = await TavilyProvider().search(req, http, {"kind": "api_key", "value": "k"}, deadline=1e12)
    assert outcome.kind == "validation"
