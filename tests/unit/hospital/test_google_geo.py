"""Google wire contracts, tenant provider selection, and radius-bounded fallback."""

from __future__ import annotations

import asyncio
import json
from typing import Any

import httpx
import pytest

from agent_hub.common.egress import EgressBlocked, HttpResult
from agent_hub.common.specs import TenantSettings
from agent_hub.hospital.models import BranchCandidate, Landmark
from agent_hub.hospital.validate import filter_shortlist
from agent_hub.tools.context import ToolExecContext
from agent_hub.tools.errors import ToolFailure
from agent_hub.tools.native.builtin import geo_tools
from agent_hub.tools.native.decorator import get_native
from agent_hub.tools.providers.google_maps import GEOCODE_URL, PLACES_BASE

CENTRE = {"lat": 28.4429, "lon": 77.0403}


class Credentials:
    def __init__(self, *, kind: str = "api_key") -> None:
        self.kind = kind
        self.reads: list[str] = []

    def describe(self, name: str) -> Any:
        return object() if name == "geo_google" else None

    async def get(self, name: str) -> dict[str, str]:
        self.reads.append(name)
        return {"kind": self.kind, "value": "test-google-key"}


class Http:
    def __init__(self, *responses: Any) -> None:
        self.responses = list(responses)
        self.calls: list[tuple[str, str, dict[str, Any]]] = []
        self.options: list[dict[str, Any]] = []
        self.closed = 0

    def __call__(self, **kwargs: Any) -> Any:
        self.options.append(kwargs)
        return self

    async def __aenter__(self) -> Http:
        return self

    async def __aexit__(self, *exc: Any) -> None:
        self.closed += 1

    async def request(self, method: str, url: str, **kwargs: Any) -> HttpResult:
        self.calls.append((method, url, kwargs))
        response = self.responses.pop(0)
        if isinstance(response, Exception):
            raise response
        status, payload = response if isinstance(response, tuple) else (200, response)
        return HttpResult(
            status=status, headers=httpx.Headers(), url=url, content=json.dumps(payload).encode()
        )


def context(http: Http, *, key: bool = True, cache: Any = None, **geo: Any) -> ToolExecContext:
    return ToolExecContext(
        tenant_id="t1",
        user_id="u1",
        tool_call_id="tcl_google",
        deadline=1e18,
        http=http,
        credentials=Credentials() if key else None,
        cache=cache,
        tenant_settings=TenantSettings.model_validate({"geo": geo}),
    )


def geocode_response(**overrides: Any) -> dict[str, Any]:
    return {
        "status": "OK",
        "results": [
            {
                "formatted_address": "Mudit Square, Sector 32, Gurugram, India",
                "geometry": {
                    "location": {"lat": CENTRE["lat"], "lng": CENTRE["lon"]},
                    "location_type": "ROOFTOP",
                },
                "place_id": "landmark-1",
                "address_components": [{"types": ["country"], "short_name": "IN"}],
                **overrides,
            }
        ],
    }


def place(**overrides: Any) -> dict[str, Any]:
    return {
        "id": "hospital-1",
        "displayName": {"text": "Near Care"},
        "formattedAddress": "Plot 5, Sector 32, Gurugram",
        "location": {"latitude": 28.445, "longitude": 77.0403},
        "nationalPhoneNumber": "+91 124 000 0000",
        "websiteUri": "https://near.example",
        "googleMapsUri": "https://maps.google.com/?cid=1",
        "businessStatus": "OPERATIONAL",
        "types": ["hospital", "health", "establishment"],
        "attributions": [{"provider": "Example", "providerUri": "https://source.example"}],
        **overrides,
    }


async def test_google_geocodes_with_tenant_key_and_country_filter() -> None:
    http = Http(geocode_response())
    ctx = context(http)
    out = await geo_tools.geocode(geo_tools.GeocodeArgs(query="Mudit Square Gurugram", limit=1), ctx)
    method, url, kwargs = http.calls[0]
    assert method == "GET" and url == GEOCODE_URL
    assert kwargs["params"] == {
        "address": "Mudit Square Gurugram",
        "key": "test-google-key",
        "region": "in",
        "components": "country:in",
    }
    assert kwargs["follow_redirects"] is False
    assert http.closed == 1
    assert http.options[0]["pinned_hosts"] == ["maps.googleapis.com", "places.googleapis.com"]
    assert ctx.credentials.reads == ["geo_google"]  # type: ignore[union-attr]
    assert out.provider == out.provider_used == "google" and not out.fallback_used
    assert out.results[0].place_id == "landmark-1"
    assert out.results[0].location_type == "ROOFTOP"
    assert not out.approximate
    assert "test-google-key" not in json.dumps(ctx.audit_details)


async def test_google_geocode_honors_multiple_country_filters() -> None:
    http = Http(geocode_response(), geocode_response())
    out = await geo_tools.geocode(
        geo_tools.GeocodeArgs(query="Mudit Square", country_codes="in,np"), context(http)
    )
    assert out.results and "components" not in http.calls[0][2]["params"]
    with pytest.raises(ToolFailure) as exc:
        await geo_tools.geocode(
            geo_tools.GeocodeArgs(query="Mudit Square", country_codes="us,ca"), context(http, fallback="none")
        )
    assert exc.value.details["reason"] == "not_found"


@pytest.mark.parametrize(
    "google", [{"status": "ZERO_RESULTS", "results": []}, (403, {}), {"status": "REQUEST_DENIED"}]
)
async def test_geocode_falls_back_to_osm_on_empty_or_denied_google(google: Any) -> None:
    http = Http(google, [{"display_name": "Mudit Square", "lat": "28.4429", "lon": "77.0403"}])
    out = await geo_tools.geocode(geo_tools.GeocodeArgs(query="Mudit Square"), context(http))
    assert out.provider == "nominatim" and out.provider_used == "osm" and out.fallback_used
    assert http.calls[1][1].startswith(geo_tools.NOMINATIM_BASE)
    assert "test-google-key" not in str(http.calls[1])


async def test_geocode_retries_shorter_address_and_marks_it_approximate() -> None:
    http = Http({"status": "ZERO_RESULTS", "results": []}, [], geocode_response())
    query = "CGST Audit, Mudit Square, Sector 32, Gurugram"
    out = await geo_tools.geocode(geo_tools.GeocodeArgs(query=query), context(http))
    assert out.query == query and out.approximate and out.results[0].approximate
    assert http.calls[2][2]["params"]["address"] == "Mudit Square, Sector 32, Gurugram"
    assert out.provider_used == "google" and not out.fallback_used


async def test_google_approximate_location_is_exposed() -> None:
    response = geocode_response(
        geometry={"location": {"lat": 28.4, "lng": 77.0}, "location_type": "APPROXIMATE"}
    )
    out = await geo_tools.geocode(geo_tools.GeocodeArgs(query="Gurugram"), context(Http(response)))
    assert out.approximate


async def test_google_nearby_contract_filters_sorts_and_preserves_contact_data() -> None:
    http = Http(
        {
            "places": [
                place(
                    id="far",
                    displayName={"text": "Far Care"},
                    location={"latitude": 28.46, "longitude": 77.04},
                ),
                place(),
                place(id="closed", businessStatus="CLOSED_TEMPORARILY"),
                place(id="distant", location={"latitude": 29.5, "longitude": 77.04}),
                place(id="restaurant", types=["restaurant"]),
                {"id": "malformed"},
            ]
        }
    )
    out = await geo_tools.nearby_places(geo_tools.NearbyArgs(**CENTRE), context(http))
    method, url, kwargs = http.calls[0]
    assert method == "POST" and url == PLACES_BASE + "searchNearby"
    assert kwargs["json"] == {
        "includedTypes": ["hospital"],
        "locationRestriction": {
            "circle": {
                "center": {"latitude": CENTRE["lat"], "longitude": CENTRE["lon"]},
                "radius": 10000.0,
            }
        },
        "maxResultCount": 20,
        "rankPreference": "DISTANCE",
        "regionCode": "IN",
    }
    assert kwargs["headers"]["X-Goog-Api-Key"] == "test-google-key"
    fields = kwargs["headers"]["X-Goog-FieldMask"].split(",")
    assert "places.displayName" in fields and "places.nationalPhoneNumber" in fields
    assert "places.websiteUri" in fields and "places.attributions" in fields
    assert "nextPageToken" not in fields and "*" not in fields
    assert [p.hospital_name for p in out.places] == ["Near Care", "Far Care"]
    candidate = out.places[0]
    assert candidate.phone == "+91 124 000 0000" and candidate.website == "https://near.example"
    assert candidate.source_urls == [candidate.google_maps_url]
    assert candidate.distance_km == pytest.approx(0.234, abs=0.001)
    assert candidate.attributions == place()["attributions"]
    assert out.provider_used == "google" and not out.fallback_used and not out.truncated


async def test_nearby_cap_is_reported_without_claiming_complete_coverage() -> None:
    http = Http({"places": [place(id=str(n)) for n in range(20)]})
    out = await geo_tools.nearby_places(geo_tools.NearbyArgs(**CENTRE, max_results=100), context(http))
    assert out.count == 20 and out.truncated and len(http.calls) == 1


async def test_text_search_pages_with_field_mask_and_a_sixty_result_ceiling() -> None:
    http = Http(
        *(
            {"places": [place(id=str(page * 20 + n)) for n in range(20)], "nextPageToken": f"page-{page + 1}"}
            for page in range(3)
        )
    )
    out = await geo_tools.nearby_places(
        geo_tools.NearbyArgs(**CENTRE, query="cardiology", max_results=200),
        context(http),
    )
    assert out.count == 60 and out.truncated and len(http.calls) == 3
    for method, url, kwargs in http.calls:
        assert method == "POST" and url == PLACES_BASE + "searchText"
        assert kwargs["json"]["textQuery"] == "cardiology hospital"
        assert kwargs["json"]["includedType"] == "hospital" and kwargs["json"]["strictTypeFiltering"]
        assert kwargs["json"]["pageSize"] == 20
        assert "locationBias" in kwargs["json"] and "locationRestriction" not in kwargs["json"]
        assert "nextPageToken" in kwargs["headers"]["X-Goog-FieldMask"]
    assert http.calls[1][2]["json"]["pageToken"] == "page-1"
    assert http.calls[2][2]["json"]["pageToken"] == "page-2"


async def test_text_search_stops_at_requested_count_and_deduplicates() -> None:
    http = Http(
        {"places": [place(id=str(n)) for n in range(20)], "nextPageToken": "next"},
        {"places": [place(id="0"), place(id="20"), place(id="21"), place(id="22"), place(id="23")]},
    )
    out = await geo_tools.nearby_places(
        geo_tools.NearbyArgs(**CENTRE, query="cardiology", max_results=25),
        context(http),
    )
    assert out.count == 24 and len(http.calls) == 2
    assert http.calls[1][2]["json"]["pageSize"] == 5


@pytest.mark.parametrize(
    ("facilities", "types", "text"),
    [
        (["hospital"], ["hospital"], False),
        (["clinic"], ["doctor", "medical_clinic"], False),
        (["hospital", "clinic"], ["doctor", "hospital", "medical_clinic"], False),
        (["nursing_home"], None, True),
    ],
)
async def test_google_facility_types(facilities: list[Any], types: Any, text: bool) -> None:
    http = Http({"places": []})
    await geo_tools.nearby_places(
        geo_tools.NearbyArgs(**CENTRE, facility_types=facilities), context(http, fallback="none")
    )
    assert http.calls[0][1].endswith("searchText" if text else "searchNearby")
    body = http.calls[0][2]["json"]
    if text:
        assert body["textQuery"] == "nursing home" and "includedType" not in body
    else:
        assert body["includedTypes"] == types


@pytest.mark.parametrize("response", [{"places": []}, (403, {}), (429, {}), (503, {})])
async def test_nearby_falls_back_to_osm(response: Any) -> None:
    http = Http(response, {"elements": []})
    out = await geo_tools.nearby_places(geo_tools.NearbyArgs(**CENTRE), context(http))
    assert out.provider_used == "osm" and out.fallback_used
    assert http.calls[1][1] == geo_tools.OVERPASS_URL
    assert "test-google-key" not in str(http.calls[1])


@pytest.mark.parametrize(
    ("response", "code", "retryable"),
    [
        ((403, {}), "TOOL_CREDENTIAL_MISSING", False),
        ((429, {}), "TOOL_REMOTE_ERROR", True),
        ((500, {}), "TOOL_REMOTE_ERROR", True),
        ({"status": "REQUEST_DENIED"}, "TOOL_CREDENTIAL_MISSING", False),
        ({"status": "OVER_QUERY_LIMIT"}, "TOOL_REMOTE_ERROR", True),
        ({"error": {"status": "PERMISSION_DENIED"}}, "TOOL_CREDENTIAL_MISSING", False),
        ((400, {}), "TOOL_REMOTE_ERROR", False),
        ((302, {}), "TOOL_REMOTE_ERROR", False),
        ([], "TOOL_REMOTE_ERROR", True),
        ({"places": "bad"}, "TOOL_REMOTE_ERROR", True),
        (httpx.ReadTimeout("contains test-google-key"), "TOOL_TIMEOUT", True),
        (httpx.ConnectError("contains test-google-key"), "TOOL_REMOTE_ERROR", True),
        (EgressBlocked("private_address", "places.googleapis.com"), "TOOL_TARGET_BLOCKED", False),
    ],
)
async def test_google_errors_are_mapped_without_leaking_keys(
    response: Any, code: str, retryable: bool
) -> None:
    with pytest.raises(ToolFailure) as exc:
        await geo_tools.nearby_places(
            geo_tools.NearbyArgs(**CENTRE), context(Http(response), fallback="none")
        )
    assert exc.value.code == code and exc.value.retryable is retryable
    assert "test-google-key" not in str(exc.value)


async def test_missing_key_falls_back_when_enabled_and_fails_when_disabled() -> None:
    http = Http({"elements": []})
    out = await geo_tools.nearby_places(
        geo_tools.NearbyArgs(**CENTRE), context(http, key=False, provider="google")
    )
    assert out.provider_used == "osm" and out.fallback_used
    with pytest.raises(ToolFailure) as exc:
        await geo_tools.nearby_places(
            geo_tools.NearbyArgs(**CENTRE, provider="google"), context(http, key=False, fallback="none")
        )
    assert exc.value.code == "TOOL_CREDENTIAL_MISSING" and len(http.calls) == 1


async def test_explicit_osm_override_does_not_read_google_key() -> None:
    http = Http({"elements": []})
    ctx = context(http, provider="google")
    out = await geo_tools.nearby_places(geo_tools.NearbyArgs(**CENTRE, provider="osm"), ctx)
    assert out.provider_used == "osm" and not out.fallback_used
    assert ctx.credentials.reads == []  # type: ignore[union-attr]
    assert http.calls[0][1] == geo_tools.OVERPASS_URL


async def test_google_content_is_not_put_in_tool_cache() -> None:
    class NoGoogleCache:
        async def get_or_set(self, *args: Any, **kwargs: Any) -> Any:
            pytest.fail("Google content must not be cached")

    ctx = context(Http(geocode_response(), {"places": [place()]}), cache=NoGoogleCache())
    await geo_tools.geocode(geo_tools.GeocodeArgs(query="Mudit Square"), ctx)
    await geo_tools.nearby_places(geo_tools.NearbyArgs(**CENTRE), ctx)


async def test_google_requests_stop_on_cancellation_and_expired_deadline() -> None:
    ctx = context(Http())
    ctx.cancel = asyncio.Event()  # type: ignore[assignment]
    ctx.cancel.set()  # type: ignore[attr-defined]
    with pytest.raises(ToolFailure, match="cancelled"):
        await geo_tools.nearby_places(geo_tools.NearbyArgs(**CENTRE), ctx)
    ctx = context(Http(), fallback="none")
    ctx.deadline = 0
    with pytest.raises(ToolFailure) as exc:
        await geo_tools.nearby_places(geo_tools.NearbyArgs(**CENTRE), ctx)
    assert exc.value.code == "TOOL_TIMEOUT"


async def test_fallback_does_not_send_osm_requests_after_google_exhausts_deadline() -> None:
    class ExpiredHttp(Http):
        async def request(self, method: str, url: str, **kwargs: Any) -> HttpResult:
            ctx.deadline = 0
            return await super().request(method, url, **kwargs)

    http = ExpiredHttp((503, {}))
    ctx = context(http)
    with pytest.raises(ToolFailure) as exc:
        await geo_tools.nearby_places(geo_tools.NearbyArgs(**CENTRE), ctx)
    assert exc.value.code == "TOOL_TIMEOUT" and len(http.calls) == 1


async def test_geocode_skips_invalid_coordinates() -> None:
    response = geocode_response(geometry={"location": {"lat": 999, "lng": 77}, "location_type": "ROOFTOP"})
    with pytest.raises(ToolFailure) as exc:
        await geo_tools.geocode(
            geo_tools.GeocodeArgs(query="Mudit Square"), context(Http(response), fallback="none")
        )
    assert exc.value.details["reason"] == "not_found"


def test_geo_tools_only_declare_geo_credentials() -> None:
    for name in ("geo.geocode", "geo.nearby_places"):
        tool = get_native(name)
        assert tool is not None
        assert tool.spec.allows_credential("geo_google")
        assert not tool.spec.allows_credential("web_google")


def test_shortlist_preserves_google_links_and_attributions_after_merging() -> None:
    first = BranchCandidate(
        hospital_name="Near Care", lat=28.445, lon=77.0403, attributions=[{"provider": "First"}]
    )
    second = BranchCandidate.model_validate(
        {
            **first.model_dump(),
            "google_maps_url": "https://maps.google.com/?cid=1",
            "attributions": [{"provider": "Second"}],
        }
    )
    out = filter_shortlist([first, second], landmark=Landmark(label="Centre", **CENTRE), radius_km=10)
    assert out.eligible[0].google_maps_url == "https://maps.google.com/?cid=1"
    assert out.eligible[0].attributions == [{"provider": "First"}, {"provider": "Second"}]
