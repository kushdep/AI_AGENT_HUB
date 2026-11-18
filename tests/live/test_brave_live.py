"""Opt-in live Brave search (skipped without BRAVE_API_KEY)."""

from __future__ import annotations

import os

import pytest

pytestmark = pytest.mark.skipif(not os.getenv("BRAVE_API_KEY"), reason="BRAVE_API_KEY not set")

from agent_hub.common.egress import EgressPolicy, GuardedHttp  # noqa: E402
from agent_hub.common.specs import TenantSettings  # noqa: E402
from agent_hub.tools.context import ToolExecContext  # noqa: E402
from agent_hub.tools.search.contracts import SearchArgs  # noqa: E402
from agent_hub.tools.search.service import SearchService  # noqa: E402


@pytest.mark.asyncio
async def test_brave_live_query() -> None:
    settings = TenantSettings.model_validate(
        {
            "web": {
                "search": {
                    "enabled": True,
                    "provider": "brave",
                    "providers": {"brave": {"credential_ref": "web_brave"}},
                }
            }
        }
    )

    class EnvCreds:
        def describe(self, name: str):
            return object() if name == "web_brave" else None

        def configured(self, prefix: str = "") -> list[str]:
            return ["web_brave"]

        async def get(self, name: str):
            return {"kind": "api_key", "value": os.environ["BRAVE_API_KEY"]}

    import asyncio

    loop = asyncio.get_running_loop()
    ctx = ToolExecContext(
        tenant_id="ten_live",
        user_id="u",
        tool_call_id="tcl",
        tenant_settings=settings,
        credentials=EnvCreds(),  # type: ignore[arg-type]
        deadline=loop.time() + 60,
        http=lambda **kw: GuardedHttp(EgressPolicy(), timeout_s=kw.get("timeout_s", 30)),
    )
    out = await SearchService().search(SearchArgs(query="agent hub", count=3), ctx)
    assert out["kind"] == "results"
    assert out["count"] >= 1
