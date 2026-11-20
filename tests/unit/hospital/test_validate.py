"""Deterministic hospital shortlist filtering."""

from __future__ import annotations

import json
from pathlib import Path

import pytest
import yaml

from agent_hub.common.specs import AgentSpec
from agent_hub.hospital.geo import google_maps_url, haversine_km, open_in_google_maps_markdown
from agent_hub.hospital.models import BranchCandidate, Landmark
from agent_hub.hospital.validate import filter_shortlist, parse_search_brief
from agent_hub.tools.native.builtin import geo_tools, hospital_tools  # noqa: F401
from agent_hub.tools.native.decorator import get_native

ROOT = Path(__file__).resolve().parents[3]
LANDMARK = Landmark(
    label="Mudit Square Sector 32 Gurugram",
    lat=28.4429,
    lon=77.0403,
)


def test_haversine_nearby_and_far() -> None:
    near = haversine_km(28.4429, 77.0403, 28.45, 77.05)
    far = haversine_km(28.4429, 77.0403, 28.61, 77.23)
    assert near < 5
    assert far > 20


def test_google_maps_url_from_coordinates() -> None:
    url = google_maps_url(lat=28.4505, lon=77.051)
    assert url == "https://www.google.com/maps/search/?api=1&query=28.4505,77.051"
    assert open_in_google_maps_markdown(url) == f"[Open in Google Maps]({url})"


def test_google_maps_url_from_name_and_address() -> None:
    url = google_maps_url(
        hospital_name="MockMed Hospital",
        address="Sector 32, Gurugram, Haryana",
    )
    assert url is not None
    assert url.startswith("https://www.google.com/maps/search/?api=1&query=")
    assert "MockMed+Hospital" in url
    assert "Sector+32" in url
    assert "Gurugram" in url


def test_google_maps_url_null_without_location() -> None:
    assert google_maps_url() is None
    assert google_maps_url(hospital_name="  ", address=None) is None
    assert google_maps_url(hospital_name="Only Name", address=None) is None
    assert google_maps_url(hospital_name=None, address="Only Address") is None
    assert open_in_google_maps_markdown(None) is None


def test_filter_keeps_hospitals_inside_radius_without_specialty_requirements() -> None:
    inside = BranchCandidate(
        hospital_name="Near Care",
        branch_name="Sector 31",
        address="Sector 31, Gurugram",
        lat=28.45,
        lon=77.05,
        website="https://near.example/sector-31",
        source_urls=["https://near.example/sector-31"],
    )
    outside = BranchCandidate(
        hospital_name="Far Care",
        branch_name="Delhi",
        lat=28.61,
        lon=77.23,
    )
    general = BranchCandidate(
        hospital_name="General Hospital",
        branch_name="Sector 32",
        lat=28.443,
        lon=77.041,
    )
    unresolved = BranchCandidate(hospital_name="Unresolved Hospital")
    address_only = BranchCandidate(
        hospital_name="Address Only Hospital",
        address="Plot 24, Sector 32, Gurugram, Haryana",
    )
    result = filter_shortlist(
        [inside, outside, general, unresolved, address_only],
        landmark=LANDMARK,
        radius_km=10,
    )
    assert [row.hospital_name for row in result.eligible] == ["General Hospital", "Near Care"]
    assert result.eligible[0].distance_km is not None
    assert result.eligible[0].google_maps_url == (
        f"https://www.google.com/maps/search/?api=1&query={result.eligible[0].lat},{result.eligible[0].lon}"
    )
    assert result.eligible[1].google_maps_url and "28.45" in result.eligible[1].google_maps_url
    assert any(row["reason"].startswith("outside") for row in result.excluded)
    assert all("google_maps_url" in row for row in result.excluded)
    assert len(result.review) == 2
    by_name = {row.hospital_name: row for row in result.review}
    assert by_name["Unresolved Hospital"].google_maps_url is None
    assert by_name["Address Only Hospital"].google_maps_url is not None
    assert "Address+Only+Hospital" in by_name["Address Only Hospital"].google_maps_url
    assert "Sector+32" in by_name["Address Only Hospital"].google_maps_url


def test_dedupe_merges_same_branch() -> None:
    a = BranchCandidate(
        hospital_name="City Hospital",
        branch_name="Sector 32",
        address="Plot 1, Sector 32, Gurugram",
        website="https://city.example",
        lat=28.443,
        lon=77.041,
        phone=None,
        source_urls=["https://city.example/location"],
    )
    b = BranchCandidate(
        hospital_name="City Hospital",
        branch_name="Sector 32",
        address="Plot 1, Sector 32, Gurugram",
        website="https://city.example",
        lat=28.4431,
        lon=77.0411,
        phone="+91-100",
        source_urls=["https://city.example/contact"],
    )
    result = filter_shortlist([a, b], landmark=LANDMARK, radius_km=10)
    assert len(result.eligible) == 1
    assert result.eligible[0].phone == "+91-100"
    assert result.eligible[0].source_urls == [
        "https://city.example/location",
        "https://city.example/contact",
    ]


def test_landmark_fixture_and_brief_parse() -> None:
    data = json.loads((ROOT / "config/fixtures/hospital_landmark_gurgaon.json").read_text())
    brief = parse_search_brief(data)
    assert brief.radius_km == 10
    assert "existing_chemotherapy_required" not in brief.model_dump()
    assert brief.landmark.lat is not None


@pytest.mark.parametrize(
    "name",
    [
        "hospital-research-assistant",
        "hospital-consolidator",
        "hospital-discovery-workflow",
        "hub-router",
    ],
)
def test_hospital_agent_specs_parse(name: str) -> None:
    AgentSpec.parse(yaml.safe_load((ROOT / f"config/agents/{name}.yaml").read_text()))


def test_native_geo_and_hospital_tools_register() -> None:
    assert get_native("geo.geocode") is not None
    assert get_native("geo.nearby_places") is not None
    assert get_native("geo.distance_km") is not None
    assert get_native("hospital.filter_shortlist") is not None
    assert list(get_native("geo.geocode").spec.scopes) == ["geo:read"]
    assert list(get_native("geo.nearby_places").spec.scopes) == ["geo:read"]
