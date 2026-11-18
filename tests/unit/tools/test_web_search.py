"""web.search integration-style unit tests."""

from __future__ import annotations

import asyncio
from typing import Any

import httpx
import pytest
import respx

from agent_hub.common.egress import EgressPolicy, GuardedHttp
from agent_hub.common.specs import TenantSettings
from agent_hub.tools.context import ToolExecContext
from agent_hub.tools.errors import ToolFailure
from agent_hub.tools.llm_format import from_llm_name, to_llm_name
from agent_hub.tools.native.builtin import web_search as _web_search  # noqa: F401
from agent_hub.tools.native.decorator import get_native
from agent_hub.tools.search.config import SearchConfig
from agent_hub.tools.search.contracts import SearchArgs
from agent_hub.tools.search.credentials import SearchCredentials
from agent_hub.tools.search.runtime import select_candidates
from agent_hub.tools.search.service import SearchService

TENANT = "ten_test"


class FakeResolver:
    def __init__(self, answers: dict[str, list[str]]) -> None:
        self.answers = answers

    async def resolve(self, host: str, port: int) -> list[str]:
        return self.answers.get(host, ["93.184.216.34"])


def egress_policy() -> EgressPolicy:
    return EgressPolicy(resolver=FakeResolver({"api.search.brave.com": ["93.184.216.34"]}))


class FakeCredentials:
    def describe(self, name: str) -> Any:
        return object() if name == "web_brave" else None

    def configured(self, prefix: str = "") -> list[str]:
        return ["web_brave"] if prefix == "web_" else []

    async def get(self, name: str) -> dict[str, Any]:
        return {"kind": "api_key", "value": "BSA-test"}


def search_settings(**providers: Any) -> TenantSettings:
    return TenantSettings.model_validate(
        {
            "web": {
                "search": {
                    "enabled": True,
                    "max_results": 5,
                    "providers": providers,
                }
            }
        }
    )


def ctx(settings: TenantSettings, **kw: Any) -> ToolExecContext:
    loop = asyncio.get_running_loop()
    return ToolExecContext(
        tenant_id=TENANT,
        user_id="u1",
        tool_call_id="tcl_1",
        tenant_settings=settings,
        credentials=FakeCredentials(),  # type: ignore[arg-type]
        deadline=loop.time() + 30,
        http=lambda **h: GuardedHttp(egress_policy(), timeout_s=h.get("timeout_s", 10)),
        **kw,
    )


def test_llm_name_round_trip() -> None:
    assert to_llm_name("web.search") == "web__search"
    assert from_llm_name("web__search") == "web.search"


def test_native_tool_registered() -> None:
    tool = get_native("web.search")
    assert tool is not None
    assert tool.spec.scopes == ["web:search"]
    assert tool.spec.retry_owner == "tool"


async def test_disabled_is_unavailable() -> None:
    settings = TenantSettings()
    with pytest.raises(ToolFailure) as err:
        await SearchService().search(SearchArgs(query="q"), ctx(settings))
    assert err.value.code == "TOOL_UNAVAILABLE"


def test_duckduckgo_not_auto_selected() -> None:
    settings = search_settings(
        brave={"credential_ref": "web_brave"},
        duckduckgo={},
    )
    config = SearchConfig.from_settings(settings)
    creds = SearchCredentials(
        ToolExecContext(
            tenant_id=TENANT,
            user_id="u",
            tool_call_id="t",
            tenant_settings=settings,
            credentials=FakeCredentials(),  # type: ignore[arg-type]
        ),
        config,
    )
    candidates, _ = select_candidates(config, creds, exec_provider=None)
    assert candidates == ["brave"]


@respx.mock
async def test_brave_success_path() -> None:
    respx.get(url__regex=r"https://api\.search\.brave\.com/.*").mock(
        return_value=httpx.Response(
            200,
            json={"web": {"results": [{"title": "Hit", "url": "https://hit.test", "description": "body"}]}},
        )
    )
    settings = search_settings(brave={"credential_ref": "web_brave"})
    out = await SearchService().search(SearchArgs(query="openclaw"), ctx(settings))
    assert out["kind"] == "results"
    assert out["provider"] == "brave"
    assert out["results"][0]["url"].startswith("https://hit.test")
