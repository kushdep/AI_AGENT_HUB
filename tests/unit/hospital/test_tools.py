"""Native geo and hospital tool behaviour."""

from __future__ import annotations

import json
from typing import Any

import pytest

from agent_hub.common.egress import HttpResult
from agent_hub.tools.context import ToolExecContext
from agent_hub.tools.errors import ToolFailure
from agent_hub.tools.native.builtin import geo_tools, hospital_tools
from agent_hub.tools.native.decorator import get_native


class _FakeHttp:
    def __init__(self, payload: list[dict[str, Any]], status: int = 200) -> None:
        self.payload = payload
        self.status = status
        self.calls = 0

    def __call__(self, **kwargs: Any) -> Any:
        return self

    async def request(self, method: str, url: str, **kwargs: Any) -> HttpResult:
        self.calls += 1
        body = json.dumps(self.payload).encode()
        return HttpResult(status=self.status, headers={}, url=url, content=body)


@pytest.mark.asyncio
async def test_distance_km_tool() -> None:
    tool = get_native("geo.distance_km")
    assert tool is not None
    out = await tool.func(
        geo_tools.DistanceArgs(lat1=28.4429, lon1=77.0403, lat2=28.45, lon2=77.05),
        ToolExecContext(tenant_id="t1", user_id="u1", tool_call_id="tcl_1", deadline=1e18),
    )
    assert out.distance_km < 5


@pytest.mark.asyncio
async def test_geocode_tool_parses_nominatim() -> None:
    http = _FakeHttp(
        [
            {
                "display_name": "Mudit Square, Sector 32, Gurugram",
                "lat": "28.4429",
                "lon": "77.0403",
                "importance": 0.5,
                "osm_type": "way",
                "osm_id": 1,
            }
        ]
    )
    tool = get_native("geo.geocode")
    assert tool is not None
    out = await tool.func(
        geo_tools.GeocodeArgs(query="Mudit Square Sector 32 Gurugram"),
        ToolExecContext(tenant_id="t1", user_id="u1", tool_call_id="tcl_2", deadline=1e18, http=http),
    )
    assert out.results[0].lat == pytest.approx(28.4429)
    assert http.calls == 1


@pytest.mark.asyncio
async def test_filter_shortlist_tool() -> None:
    tool = get_native("hospital.filter_shortlist")
    assert tool is not None
    out = await tool.func(
        hospital_tools.FilterArgs(
            landmark_label="Mudit Square",
            landmark_lat=28.4429,
            landmark_lon=77.0403,
            radius_km=10,
            candidates=[
                {
                    "hospital_name": "Near Care",
                    "branch_name": "S31",
                    "lat": 28.45,
                    "lon": 77.05,
                    "source_urls": ["https://near.example/location"],
                }
            ],
        ),
        ToolExecContext(tenant_id="t1", user_id="u1", tool_call_id="tcl_3", deadline=1e18),
    )
    assert len(out.eligible) == 1
    assert out.eligible[0].google_maps_url == "https://www.google.com/maps/search/?api=1&query=28.45,77.05"


@pytest.mark.asyncio
async def test_geocode_requires_http() -> None:
    tool = get_native("geo.geocode")
    assert tool is not None
    with pytest.raises(ToolFailure) as exc:
        await tool.func(
            geo_tools.GeocodeArgs(query="Somewhere"),
            ToolExecContext(tenant_id="t1", user_id="u1", tool_call_id="tcl_4", deadline=1e18),
        )
    assert exc.value.code == "TOOL_UNAVAILABLE"
