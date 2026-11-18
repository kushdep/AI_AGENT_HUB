"""Unit tests for ``web.x_search`` and the xAI Responses client helpers."""

from __future__ import annotations

import pytest
from pydantic import ValidationError

from agent_hub.common.specs import TenantSettings, WebXSearchSettings
from agent_hub.tools.native.builtin.x_search import XSearchArgs, _availability
from agent_hub.tools.providers.xai import (
    build_x_search_tool,
    exclusive_to_date,
    extract_text_and_citations,
)


def test_exclusive_to_date_advances_one_day() -> None:
    assert exclusive_to_date("2026-11-16") == "2026-11-17"


def test_build_tool_maps_options() -> None:
    tool = build_x_search_tool(
        {
            "allowed_x_handles": ["openai"],
            "from_date": "2026-01-01",
            "to_date": "2026-01-31",
            "enable_image_understanding": True,
        }
    )
    assert tool == {
        "type": "x_search",
        "allowed_x_handles": ["openai"],
        "from_date": "2026-01-01",
        "to_date": "2026-02-01",
        "enable_image_understanding": True,
    }


def test_extract_text_and_citations() -> None:
    content, citations = extract_text_and_citations(
        {
            "output": [
                {
                    "type": "message",
                    "content": [
                        {
                            "type": "output_text",
                            "text": "Hello",
                            "annotations": [{"url": "https://x.com/a/status/1"}],
                        }
                    ],
                }
            ]
        }
    )
    assert content == "Hello"
    assert citations == ["https://x.com/a/status/1"]


def test_args_reject_both_handle_lists() -> None:
    with pytest.raises(ValidationError):
        XSearchArgs(query="hi", allowed_x_handles=["a"], excluded_x_handles=["b"])


def test_availability_requires_enabled_credential() -> None:
    settings = TenantSettings(web={"x_search": WebXSearchSettings(enabled=False)})
    assert _availability(settings, {}) == "X search is disabled for this tenant."
    settings = TenantSettings(web={"x_search": WebXSearchSettings(enabled=True)})
    assert _availability(settings, {}) == "X search is not configured for this tenant."
    settings = TenantSettings(
        web={"x_search": WebXSearchSettings(enabled=True, credential_ref="web_xai_key")}
    )
    assert _availability(settings, {}) == "Credential web_xai_key is not stored."
