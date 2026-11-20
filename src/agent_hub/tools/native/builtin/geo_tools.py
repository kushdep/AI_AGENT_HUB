"""``geo.geocode``, ``geo.nearby_places`` and ``geo.distance_km`` for radius-bounded discovery."""

from __future__ import annotations

from collections.abc import Sequence
from typing import Any, Literal
from urllib.parse import urlencode

import httpx
from pydantic import BaseModel, ConfigDict, Field

from agent_hub.common.egress import EgressBlocked, ResponseTooLarge, TooManyRedirects
from agent_hub.common.tool_specs import SideEffect
from agent_hub.hospital.geo import haversine_km
from agent_hub.hospital.models import BranchCandidate
from agent_hub.tools.context import ToolExecContext
from agent_hub.tools.errors import ToolFailure
from agent_hub.tools.native.decorator import hub_tool

NOMINATIM_BASE = "https://nominatim.openstreetmap.org"
OVERPASS_URL = "https://overpass-api.de/api/interpreter"
OSM_BASE = "https://www.openstreetmap.org"
USER_AGENT = "agent-hub-hospital-discovery/1.0 (research; contact=platform)"

FacilityType = Literal["hospital", "clinic", "nursing_home"]
# facility type -> (amenity values, healthcare values)
FACILITY_TAGS: dict[str, tuple[tuple[str, ...], tuple[str, ...]]] = {
    "hospital": (("hospital",), ("hospital",)),
    "clinic": (("clinic",), ("clinic",)),
    "nursing_home": ((), ("nursing_home",)),
}
# Overpass returns elements unordered, so the server cap must be well above max_results before sorting.
OVERPASS_ELEMENT_CAP = 1000


def _default_facility_types() -> list[FacilityType]:
    return ["hospital"]


class GeocodeArgs(BaseModel):
    model_config = ConfigDict(extra="forbid")

    query: str = Field(min_length=3, max_length=500, description="Place or address to resolve")
    country_codes: str | None = Field(
        default="in",
        max_length=32,
        description="Comma-separated ISO 3166-1 alpha-2 codes, or null for worldwide",
    )
    limit: int = Field(default=3, ge=1, le=5)


class GeocodeHit(BaseModel):
    model_config = ConfigDict(extra="forbid")

    display_name: str
    lat: float
    lon: float
    importance: float | None = None
    osm_type: str | None = None
    osm_id: int | None = None


class GeocodeOut(BaseModel):
    model_config = ConfigDict(extra="forbid")

    query: str
    results: list[GeocodeHit]
    provider: str = "nominatim"


class DistanceArgs(BaseModel):
    model_config = ConfigDict(extra="forbid")

    lat1: float = Field(ge=-90, le=90)
    lon1: float = Field(ge=-180, le=180)
    lat2: float = Field(ge=-90, le=90)
    lon2: float = Field(ge=-180, le=180)


class DistanceOut(BaseModel):
    model_config = ConfigDict(extra="forbid")

    distance_km: float


class NearbyArgs(BaseModel):
    model_config = ConfigDict(extra="forbid")

    lat: float = Field(ge=-90, le=90, description="Centre latitude (WGS84)")
    lon: float = Field(ge=-180, le=180, description="Centre longitude (WGS84)")
    radius_km: float = Field(default=10.0, gt=0, le=50)
    facility_types: list[FacilityType] = Field(
        default_factory=_default_facility_types, min_length=1, max_length=3
    )
    max_results: int = Field(default=100, ge=1, le=200)


class NearbyOut(BaseModel):
    model_config = ConfigDict(extra="forbid")

    places: list[BranchCandidate]
    count: int
    truncated: bool


@hub_tool(
    "geo.geocode",
    title="Geocode place",
    description="Resolve a place or address to WGS84 coordinates via OpenStreetMap Nominatim.",
    side_effect=SideEffect.READ,
    scopes=["geo:read"],
    timeout_ms=15000,
    idempotent=True,
    interruptible=True,
    tags=["geo", "location"],
)
async def geocode(args: GeocodeArgs, ctx: ToolExecContext) -> GeocodeOut:
    http_factory = ctx.http
    if http_factory is None:
        raise ToolFailure("TOOL_UNAVAILABLE", "HTTP client is not configured for geocoding.")
    if ctx.cancel.is_set():
        raise ToolFailure("TOOL_CANCELLED", "Geocode cancelled.", retryable=False)

    params: dict[str, Any] = {
        "q": args.query,
        "format": "json",
        "limit": args.limit,
        "addressdetails": 0,
    }
    if args.country_codes:
        params["countrycodes"] = args.country_codes
    url = f"{NOMINATIM_BASE}/search?{urlencode(params)}"

    async def producer() -> list[dict[str, Any]]:
        http = http_factory(timeout_s=min(12.0, max(1.0, ctx.remaining())), user_agent=USER_AGENT)
        try:
            result = await http.request("GET", url, headers={"Accept": "application/json"})
        except EgressBlocked as exc:
            raise ToolFailure(
                "TOOL_TARGET_BLOCKED", f"Geocode egress blocked: {exc.reason}", details={"reason": exc.reason}
            ) from exc
        except TooManyRedirects as exc:
            raise ToolFailure("TOOL_REMOTE_ERROR", str(exc), retryable=True) from exc
        except ResponseTooLarge as exc:
            raise ToolFailure("TOOL_REMOTE_ERROR", str(exc), retryable=True) from exc
        except TimeoutError as exc:
            raise ToolFailure("TOOL_TIMEOUT", "Nominatim timed out.", retryable=True) from exc
        if result.status >= 500:
            raise ToolFailure("TOOL_REMOTE_ERROR", f"Nominatim HTTP {result.status}", retryable=True)
        if result.status >= 400:
            raise ToolFailure("TOOL_REMOTE_ERROR", f"Nominatim HTTP {result.status}", retryable=False)
        body = result.json()
        if not isinstance(body, list):
            raise ToolFailure("TOOL_REMOTE_ERROR", "Unexpected Nominatim payload.", retryable=True)
        return body

    if ctx.cache is not None:
        cached = await ctx.cache.get_or_set(
            "geo.geocode",
            [args.query, args.country_codes, args.limit],
            ttl_s=86400,
            producer=producer,
            max_entries=200,
            scope="tenant",
        )
        raw = cached.value
        ctx.report(cache=cached.status, provider="nominatim")
    else:
        raw = await producer()
        ctx.report(cache="off", provider="nominatim")

    hits: list[GeocodeHit] = []
    for row in raw:
        try:
            hits.append(
                GeocodeHit(
                    display_name=str(row.get("display_name") or args.query),
                    lat=float(row["lat"]),
                    lon=float(row["lon"]),
                    importance=float(row["importance"]) if row.get("importance") is not None else None,
                    osm_type=str(row["osm_type"]) if row.get("osm_type") else None,
                    osm_id=int(row["osm_id"]) if row.get("osm_id") is not None else None,
                )
            )
        except (KeyError, TypeError, ValueError):
            continue
    if not hits:
        raise ToolFailure(
            "TOOL_REMOTE_ERROR",
            "No geocode results for that query. Provide a more specific address.",
            retryable=False,
            payload={"query": args.query, "results": []},
            details={"reason": "not_found"},
        )
    return GeocodeOut(query=args.query, results=hits)


def overpass_query(lat: float, lon: float, radius_km: float, facility_types: Sequence[str]) -> str:
    amenity = sorted({v for t in facility_types for v in FACILITY_TAGS[t][0]})
    healthcare = sorted({v for t in facility_types for v in FACILITY_TAGS[t][1]})
    around = f"(around:{round(radius_km * 1000)},{lat},{lon})"
    parts = [
        f'nwr["{key}"~"^({"|".join(values)})$"]{around};'
        for key, values in (("amenity", amenity), ("healthcare", healthcare))
        if values
    ]
    return f"[out:json][timeout:25];({''.join(parts)});out center tags {OVERPASS_ELEMENT_CAP};"


def _first(tags: dict[str, Any], *keys: str, limit: int) -> str | None:
    for key in keys:
        value = str(tags.get(key) or "").split(";")[0].strip()
        if value and len(value) <= limit:
            return value
    return None


def _address(tags: dict[str, Any]) -> str | None:
    if tags.get("addr:full"):
        return str(tags["addr:full"])[:1000]
    street = " ".join(str(tags[k]) for k in ("addr:housenumber", "addr:street") if tags.get(k))
    parts = [
        tags.get("addr:housename"),
        street,
        tags.get("addr:place"),
        tags.get("addr:suburb"),
        tags.get("addr:city"),
        tags.get("addr:state"),
        tags.get("addr:postcode"),
    ]
    return ", ".join(str(p) for p in parts if p)[:1000] or None


def osm_place(element: dict[str, Any], lat: float, lon: float) -> dict[str, Any] | None:
    """One Overpass element as a ``BranchCandidate`` dict, or None when it has no name or position."""
    tags = element.get("tags") or {}
    name = _first(tags, "name", "name:en", limit=300)
    centre = element.get("center") or {}
    plat, plon = element.get("lat", centre.get("lat")), element.get("lon", centre.get("lon"))
    if not name or plat is None or plon is None:
        return None
    kind = next(
        (f"{key}={tags[key]}" for key in ("amenity", "healthcare") if tags.get(key)), "healthcare facility"
    )
    return BranchCandidate(
        hospital_name=name,
        branch_name=_first(tags, "branch", limit=300),
        address=_address(tags),
        city=_first(tags, "addr:city", limit=120),
        country=_first(tags, "addr:country", limit=120),
        lat=float(plat),
        lon=float(plon),
        distance_km=round(haversine_km(lat, lon, float(plat), float(plon)), 3),
        phone=_first(tags, "phone", "contact:phone", limit=80),
        email=_first(tags, "email", "contact:email", limit=200),
        website=_first(tags, "website", "contact:website", "url", limit=500),
        source_urls=[f"{OSM_BASE}/{element.get('type', 'node')}/{element.get('id')}"],
        inclusion_reason=f"OpenStreetMap {kind}",
    ).model_dump(exclude_none=True)


@hub_tool(
    "geo.nearby_places",
    title="Nearby healthcare places",
    description=(
        "List hospitals, clinics or nursing homes mapped in OpenStreetMap within a radius of a point "
        "(Overpass API), nearest first, with address, phone, website and distance."
    ),
    side_effect=SideEffect.READ,
    scopes=["geo:read"],
    timeout_ms=30000,
    idempotent=True,
    interruptible=True,
    tags=["geo", "location", "hospital"],
)
async def nearby_places(args: NearbyArgs, ctx: ToolExecContext) -> NearbyOut:
    http_factory = ctx.http
    if http_factory is None:
        raise ToolFailure("TOOL_UNAVAILABLE", "HTTP client is not configured for place search.")
    if ctx.cancel.is_set():
        raise ToolFailure("TOOL_CANCELLED", "Place search cancelled.", retryable=False)
    types = sorted(set(args.facility_types))
    query = overpass_query(args.lat, args.lon, args.radius_km, types)

    async def producer() -> dict[str, Any]:
        http = http_factory(timeout_s=min(28.0, max(1.0, ctx.remaining())), user_agent=USER_AGENT)
        try:
            result = await http.request(
                "POST", OVERPASS_URL, data={"data": query}, headers={"Accept": "application/json"}
            )
        except EgressBlocked as exc:
            raise ToolFailure(
                "TOOL_TARGET_BLOCKED",
                f"Overpass egress blocked: {exc.reason}",
                details={"reason": exc.reason},
            ) from exc
        except (TooManyRedirects, ResponseTooLarge) as exc:
            raise ToolFailure("TOOL_REMOTE_ERROR", str(exc), retryable=True) from exc
        except (TimeoutError, httpx.TimeoutException) as exc:
            raise ToolFailure("TOOL_TIMEOUT", "Overpass timed out.", retryable=True) from exc
        except httpx.TransportError as exc:
            raise ToolFailure("TOOL_REMOTE_ERROR", f"Overpass unreachable: {exc}", retryable=True) from exc
        if result.status == 429 or result.status >= 500:
            raise ToolFailure("TOOL_REMOTE_ERROR", f"Overpass HTTP {result.status}", retryable=True)
        if result.status >= 400:
            raise ToolFailure("TOOL_REMOTE_ERROR", f"Overpass HTTP {result.status}", retryable=False)
        try:
            elements = result.json().get("elements")
        except (ValueError, AttributeError) as exc:
            raise ToolFailure("TOOL_REMOTE_ERROR", "Unexpected Overpass payload.", retryable=True) from exc
        if not isinstance(elements, list):
            raise ToolFailure("TOOL_REMOTE_ERROR", "Unexpected Overpass payload.", retryable=True)
        places = [p for e in elements if isinstance(e, dict) and (p := osm_place(e, args.lat, args.lon))]
        places.sort(key=lambda p: (p["distance_km"], p["hospital_name"]))
        return {"places": places, "capped": len(elements) >= OVERPASS_ELEMENT_CAP}

    if ctx.cache is not None:
        cached = await ctx.cache.get_or_set(
            "geo.nearby_places",
            [round(args.lat, 5), round(args.lon, 5), args.radius_km, types],
            ttl_s=3600,
            producer=producer,
            max_entries=200,
            scope="tenant",
        )
        raw = cached.value
        ctx.report(cache=cached.status, provider="overpass")
    else:
        raw = await producer()
        ctx.report(cache="off", provider="overpass")

    found = raw["places"]
    places = [BranchCandidate.model_validate(p) for p in found[: args.max_results]]
    ctx.report(found=len(found), returned=len(places))
    return NearbyOut(places=places, count=len(places), truncated=raw["capped"] or len(found) > len(places))


@hub_tool(
    "geo.distance_km",
    title="Distance between coordinates",
    description="Compute straight-line (haversine) distance in kilometres between two WGS84 points.",
    side_effect=SideEffect.READ,
    scopes=["geo:read"],
    timeout_ms=2000,
    idempotent=True,
    tags=["geo", "location"],
)
async def distance_km(args: DistanceArgs, ctx: ToolExecContext) -> DistanceOut:
    return DistanceOut(distance_km=round(haversine_km(args.lat1, args.lon1, args.lat2, args.lon2), 3))
