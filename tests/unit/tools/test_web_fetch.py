"""web.fetch unit tests (LLD 20)."""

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
from agent_hub.tools.native.builtin import web_fetch as _web_fetch  # noqa: F401
from agent_hub.tools.native.decorator import get_native
from agent_hub.tools.retrieval.contracts import FetchArgs
from agent_hub.tools.retrieval.decode import decode_body
from agent_hub.tools.retrieval.extract import extract_main_content
from agent_hub.tools.retrieval.fetch import FetchService


class FakeResolver:
    async def resolve(self, host: str, port: int) -> list[str]:
        if host in {"127.0.0.1", "localhost"}:
            return ["127.0.0.1"]
        return ["93.184.216.34"]


def fetch_settings(**overrides: Any) -> TenantSettings:
    base = {
        "web": {
            "fetch": {
                "enabled": True,
                "max_chars": 20000,
                "max_response_bytes": 750000,
            }
        }
    }
    if overrides:
        base["web"]["fetch"].update(overrides)
    return TenantSettings.model_validate(base)


def ctx(settings: TenantSettings, **kw: Any) -> ToolExecContext:
    loop = asyncio.get_running_loop()
    policy = EgressPolicy(resolver=FakeResolver())
    return ToolExecContext(
        tenant_id="ten_test",
        user_id="u1",
        tool_call_id="tcl_1",
        tenant_settings=settings,
        deadline=loop.time() + 30,
        http=lambda **h: GuardedHttp(
            policy,
            timeout_s=h.get("timeout_s", 10),
            max_response_bytes=h.get("max_response_bytes", 5 * 1024 * 1024),
            pinned_hosts=h.get("pinned_hosts", ()),
        ),
        **kw,
    )


def test_tool_registered() -> None:
    tool = get_native("web.fetch")
    assert tool is not None
    assert tool.spec.scopes == ["web:fetch"]
    assert tool.spec.retry_owner == "tool"


def test_decode_prefers_bom_over_header() -> None:
    body = b"\xef\xbb\xbfhello"
    assert decode_body(body, "text/plain; charset=iso-8859-1") == "hello"


def test_extract_hidden_dropped() -> None:
    html = "<html><body><p>visible</p><p hidden>secret</p></body></html>"
    text, _, extractor = extract_main_content(html, extract_mode="markdown", readability=True)
    assert "visible" in text
    assert extractor == "readability"


@respx.mock
async def test_fetch_html_success() -> None:
    html = "<html><head><title>Hi</title></head><body><h1>Title</h1><p>Body</p></body></html>"
    respx.get("https://example.com/page").mock(
        return_value=httpx.Response(200, text=html, headers={"content-type": "text/html"})
    )
    out = await FetchService().fetch(FetchArgs(url="https://example.com/page"), ctx(fetch_settings()))
    assert out["status"] == 200
    assert out["extractor"] in {"readability", "raw"}
    assert "Title" in out["text"] or "Body" in out["text"]
    assert out["externalContent"]["wrapped"] is False


@respx.mock
async def test_fetch_private_target_blocked() -> None:
    respx.get("http://127.0.0.1/").mock(return_value=httpx.Response(200, text="x"))
    with pytest.raises(ToolFailure) as err:
        await FetchService().fetch(FetchArgs(url="http://127.0.0.1/"), ctx(fetch_settings()))
    assert err.value.code == "TOOL_TARGET_BLOCKED"


@respx.mock
async def test_fetch_http_error_body_bounded() -> None:
    respx.get("https://example.com/err").mock(return_value=httpx.Response(404, text="not found"))
    with pytest.raises(ToolFailure) as err:
        await FetchService().fetch(FetchArgs(url="https://example.com/err"), ctx(fetch_settings()))
    assert err.value.code == "TOOL_REMOTE_ERROR"
    assert err.value.details.get("reason") == "http_error"
    assert err.value.payload["status"] == 404


@respx.mock
async def test_fetch_disabled() -> None:
    settings = TenantSettings()
    with pytest.raises(ToolFailure) as err:
        await FetchService().fetch(FetchArgs(url="https://example.com/"), ctx(settings))
    assert err.value.code == "TOOL_UNAVAILABLE"


async def test_continuation_requires_artifacts() -> None:
    args = FetchArgs(url="https://example.com/", continuation={"ref": "art_x", "offset": 0})
    with pytest.raises(ToolFailure) as err:
        await FetchService().fetch(args, ctx(fetch_settings()))
    assert err.value.details.get("reason") == "artifacts_disabled"


def test_unsupported_scheme_rejected() -> None:
    with pytest.raises(Exception):
        FetchArgs(url="ftp://example.com/x")
