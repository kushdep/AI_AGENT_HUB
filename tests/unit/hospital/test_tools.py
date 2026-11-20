"""Native geo and hospital tool behaviour."""

from __future__ import annotations

import json
from typing import Any

import pytest
from pydantic import ValidationError

from agent_hub.common.egress import EgressBlocked, HttpResult
from agent_hub.hospital.models import FilterResult
from agent_hub.tools.context import CacheResult, ToolExecContext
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


CENTRE = (28.4429, 77.0403)
ELEMENTS: list[dict[str, Any]] = [
    {
        "type": "way",
        "id": 22,
        "center": {"lat": 28.4600, "lon": 77.0403},
        "tags": {
            "amenity": "hospital",
            "name": "Far General",
            "addr:housenumber": "12",
            "addr:street": "MG Road",
            "addr:city": "Gurugram",
            "addr:postcode": "122001",
            "contact:phone": "+91 124 000 0000; +91 124 111 1111",
            "website": "https://far.example",
        },
    },
    {
        "type": "node",
        "id": 11,
        "lat": 28.4450,
        "lon": 77.0403,
        "tags": {"healthcare": "clinic", "name": "Near Clinic", "addr:full": "Plot 5, Sector 32, Gurugram"},
    },
    {"type": "node", "id": 33, "lat": 28.4431, "lon": 77.0404, "tags": {"amenity": "hospital"}},
    {"type": "relation", "id": 44, "tags": {"amenity": "hospital", "name": "No Position"}},
]


class _OverpassHttp:
    def __init__(self, payload: Any = None, status: int = 200, error: Exception | None = None) -> None:
        self.payload = {"elements": ELEMENTS} if payload is None else payload
        self.status = status
        self.error = error
        self.requests: list[tuple[str, str, dict[str, Any]]] = []

    def __call__(self, **kwargs: Any) -> Any:
        return self

    async def request(self, method: str, url: str, **kwargs: Any) -> HttpResult:
        self.requests.append((method, url, kwargs))
        if self.error is not None:
            raise self.error
        return HttpResult(status=self.status, headers={}, url=url, content=json.dumps(self.payload).encode())


class _Cache:
    def __init__(self) -> None:
        self.values: dict[str, Any] = {}
        self.calls: list[tuple[str, list[Any], float, str]] = []

    async def get_or_set(self, namespace: str, key_parts: Any, ttl_s: float, producer: Any, **kw: Any) -> Any:
        self.calls.append((namespace, list(key_parts), ttl_s, kw["scope"]))
        key = json.dumps([namespace, key_parts])
        status = "hit" if key in self.values else "miss"
        if status == "miss":
            self.values[key] = await producer()
        return CacheResult(value=self.values[key], status=status)


async def _nearby(http: Any, cache: Any = None, **args: Any) -> geo_tools.NearbyOut:
    tool = get_native("geo.nearby_places")
    assert tool is not None
    ctx = ToolExecContext(
        tenant_id="t1", user_id="u1", tool_call_id="tcl_n", deadline=1e18, http=http, cache=cache
    )
    out = await tool.func(geo_tools.NearbyArgs(lat=CENTRE[0], lon=CENTRE[1], **args), ctx)
    assert isinstance(out, geo_tools.NearbyOut)
    return out


@pytest.mark.parametrize(
    ("types", "amenity", "healthcare"),
    [
        (["hospital"], '"amenity"~"^(hospital)$"', '"healthcare"~"^(hospital)$"'),
        (["clinic", "hospital"], '"amenity"~"^(clinic|hospital)$"', '"healthcare"~"^(clinic|hospital)$"'),
        (["nursing_home"], None, '"healthcare"~"^(nursing_home)$"'),
    ],
)
def test_overpass_query_maps_facility_types_to_osm_tags(
    types: list[str], amenity: str | None, healthcare: str
) -> None:
    query = geo_tools.overpass_query(28.4, 77.0, 2.5, types)
    assert query.startswith("[out:json]") and query.endswith("out center tags 1000;")
    assert f"nwr[{healthcare}](around:2500,28.4,77.0);" in query
    assert (f"nwr[{amenity}]" in query) if amenity else ('"amenity"' not in query)


async def test_nearby_places_parses_sorts_and_builds_addresses() -> None:
    http = _OverpassHttp()
    out = await _nearby(http, facility_types=["hospital", "clinic"])
    [(method, url, kwargs)] = http.requests
    assert method == "POST" and url == geo_tools.OVERPASS_URL
    assert '"amenity"~"^(clinic|hospital)$"' in kwargs["data"]["data"]
    assert out.count == 2 and out.truncated is False
    near, far = out.places
    assert near.hospital_name == "Near Clinic" and near.address == "Plot 5, Sector 32, Gurugram"
    assert near.distance_km == pytest.approx(0.234, abs=0.001)
    assert near.source_urls == ["https://www.openstreetmap.org/node/11"]
    assert near.inclusion_reason == "OpenStreetMap healthcare=clinic"
    assert far.address == "12 MG Road, Gurugram, 122001" and far.city == "Gurugram"
    assert (far.lat, far.lon) == (28.46, 77.0403)
    assert far.phone == "+91 124 000 0000" and far.website == "https://far.example"
    assert far.source_urls == ["https://www.openstreetmap.org/way/22"]
    assert far.distance_km is not None and far.distance_km > near.distance_km


async def test_nearby_places_truncates_to_max_results_and_caches_per_tenant() -> None:
    http, cache = _OverpassHttp(), _Cache()
    first = await _nearby(http, cache, max_results=1)
    again = await _nearby(http, cache, max_results=2)
    assert [p.hospital_name for p in first.places] == ["Near Clinic"] and first.truncated is True
    assert again.count == 2 and again.truncated is False
    assert len(http.requests) == 1
    assert cache.calls[0] == ("geo.nearby_places", [28.4429, 77.0403, 10.0, ["hospital"]], 3600, "tenant")


@pytest.mark.parametrize(
    ("http", "code", "retryable"),
    [
        (_OverpassHttp(status=429), "TOOL_REMOTE_ERROR", True),
        (_OverpassHttp(status=504), "TOOL_REMOTE_ERROR", True),
        (_OverpassHttp(status=400), "TOOL_REMOTE_ERROR", False),
        (_OverpassHttp(payload=["not", "an", "object"]), "TOOL_REMOTE_ERROR", True),
        (
            _OverpassHttp(error=EgressBlocked("private_address", "overpass-api.de")),
            "TOOL_TARGET_BLOCKED",
            False,
        ),
        (_OverpassHttp(error=TimeoutError()), "TOOL_TIMEOUT", True),
        (None, "TOOL_UNAVAILABLE", False),
    ],
)
async def test_nearby_places_errors(http: Any, code: str, retryable: bool) -> None:
    with pytest.raises(ToolFailure) as exc:
        await _nearby(http)
    assert exc.value.code == code and exc.value.retryable is retryable


def test_nearby_places_args_are_bounded() -> None:
    with pytest.raises(ValidationError):
        geo_tools.NearbyArgs(lat=1, lon=1, radius_km=51)
    with pytest.raises(ValidationError):
        geo_tools.NearbyArgs(lat=1, lon=1, max_results=201)
    with pytest.raises(ValidationError):
        geo_tools.NearbyArgs(lat=1, lon=1, facility_types=["pharmacy"])  # type: ignore[list-item]


async def test_filter_shortlist_merges_candidate_sets_and_ignores_null_sets() -> None:
    tool = get_native("hospital.filter_shortlist")
    assert tool is not None
    osm = [
        {"hospital_name": "Near Care", "lat": 28.45, "lon": 77.05, "source_urls": ["https://osm.example/1"]}
    ]
    web = [
        {
            "hospital_name": "Near Care",
            "lat": 28.4501,
            "lon": 77.0501,
            "phone": "+91 1",
            "source_urls": None,
            "email": None,
        },
        {"hospital_name": "Unplaced", "lat": None, "lon": None, "address": "Somewhere"},
    ]
    out = await tool.func(
        hospital_tools.FilterArgs(
            landmark_lat=28.4429,
            landmark_lon=77.0403,
            candidates=[{"hospital_name": "Far Away", "lat": 29.5, "lon": 77.0}],
            candidate_sets=[osm, None, web],
        ),
        ToolExecContext(tenant_id="t1", user_id="u1", tool_call_id="tcl_5", deadline=1e18),
    )
    assert isinstance(out, FilterResult)
    [merged] = out.eligible
    assert merged.phone == "+91 1" and merged.source_urls == ["https://osm.example/1"]
    assert [c.hospital_name for c in out.review] == ["Unplaced"]
    assert [c["hospital_name"] for c in out.excluded] == ["Far Away"]
    assert out.landmark is not None and out.landmark.label == "28.4429,77.0403"


def test_filter_shortlist_limits_candidate_sets() -> None:
    with pytest.raises(ValidationError):
        hospital_tools.FilterArgs(landmark_lat=0, landmark_lon=0, candidate_sets=[[]] * 6)
    with pytest.raises(ValidationError, match="at most 200"):
        hospital_tools.FilterArgs(landmark_lat=0, landmark_lon=0, candidate_sets=[[{}] * 201])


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
