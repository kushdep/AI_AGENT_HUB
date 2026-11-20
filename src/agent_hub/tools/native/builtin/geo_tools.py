"""``geo.geocode``, ``geo.nearby_places`` and ``geo.distance_km`` for radius-bounded discovery."""

from __future__ import annotations

import asyncio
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
from agent_hub.tools.providers.google_maps import GoogleMapsClient

NOMINATIM_BASE = "https://nominatim.openstreetmap.org"
OVERPASS_URL = "https://overpass-api.de/api/interpreter"
OSM_BASE = "https://www.openstreetmap.org"
USER_AGENT = "agent-hub-hospital-discovery/1.0 (research; contact=platform)"

FacilityType = Literal["hospital", "clinic", "nursing_home"]
GeoProvider = Literal["google", "osm"]
GOOGLE_TYPES = {"hospital": ("hospital",), "clinic": ("doctor", "medical_clinic")}
# facility type -> (amenity values, healthcare values)
FACILITY_TAGS: dict[str, tuple[tuple[str, ...], tuple[str, ...]]] = {
    "hospital": (("hospital",), ("hospital",)),
    "clinic": (("clinic",), ("clinic",)),
    "nursing_home": ((), ("nursing_home",)),
}
# Overpass returns elements unordered, so the server cap must be well above max_results before sorting.
OVERPASS_ELEMENT_CAP = 1000
# Nominatim's usage policy is about one request per second.
OSM_GEOCODE_GAP_S = 1.1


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
    provider: GeoProvider | None = None


class GeocodeHit(BaseModel):
    model_config = ConfigDict(extra="forbid")

    display_name: str
    lat: float = Field(ge=-90, le=90)
    lon: float = Field(ge=-180, le=180)
    importance: float | None = None
    osm_type: str | None = None
    osm_id: int | None = None
    place_id: str | None = None
    location_type: str | None = None
    approximate: bool = False


class GeocodeOut(BaseModel):
    model_config = ConfigDict(extra="forbid")

    query: str
    results: list[GeocodeHit]
    provider: str = "nominatim"
    provider_used: GeoProvider = "osm"
    fallback_used: bool = False
    approximate: bool = False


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
    query: str | None = Field(default=None, max_length=200)
    provider: GeoProvider | None = None


class NearbyOut(BaseModel):
    model_config = ConfigDict(extra="forbid")

    places: list[BranchCandidate]
    count: int
    truncated: bool
    provider_used: GeoProvider = "osm"
    fallback_used: bool = False


def _provider(ctx: ToolExecContext, override: GeoProvider | None) -> GeoProvider:
    settings = ctx.tenant_settings.geo
    if override is not None:
        return override
    if settings.provider is not None:
        return settings.provider
    configured = ctx.credentials is not None and ctx.credentials.describe(settings.credential_ref) is not None
    return "google" if configured else "osm"


def _can_fallback(ctx: ToolExecContext, provider: GeoProvider, exc: ToolFailure | None = None) -> bool:
    return (
        provider == "google"
        and ctx.tenant_settings.geo.fallback == "osm"
        and (exc is None or exc.code not in ("TOOL_CANCELLED", "TOOL_TARGET_BLOCKED"))
    )


@hub_tool(
    "geo.geocode",
    title="Geocode place",
    description="Resolve an address to WGS84 coordinates using tenant-configured Google or OpenStreetMap.",
    side_effect=SideEffect.READ,
    scopes=["geo:read"],
    timeout_ms=30000,
    idempotent=True,
    interruptible=True,
    tags=["geo", "location"],
    credential_refs=["geo_*"],
)
async def geocode(args: GeocodeArgs, ctx: ToolExecContext) -> GeocodeOut:
    selected = _provider(ctx, args.provider)
    providers: list[GeoProvider] = [selected]
    if _can_fallback(ctx, selected):
        providers.append("osm")
    # Try the full address on both providers before dropping at most two leading components.
    parts = [p.strip() for p in args.query.replace("\n", ",").split(",") if p.strip()]
    queries = [args.query, *(", ".join(parts[n:]) for n in range(1, min(3, len(parts) - 1)))]
    failed: set[GeoProvider] = set()
    last_error: ToolFailure | None = None
    osm_attempts = 0
    for index, query in enumerate(queries):
        for provider in providers:
            if provider in failed:
                continue
            if ctx.cancel.is_set():
                raise ToolFailure("TOOL_CANCELLED", "Geocode cancelled.")
            if ctx.remaining() <= 0:
                raise ToolFailure("TOOL_TIMEOUT", "Geocode deadline exceeded.", retryable=True)
            try:
                current = args.model_copy(update={"query": query})
                if provider == "google":
                    out = await _google_geocode(current, ctx)
                else:
                    if osm_attempts:
                        await asyncio.sleep(OSM_GEOCODE_GAP_S)
                    osm_attempts += 1
                    out = await _osm_geocode(current, ctx)
            except ToolFailure as exc:
                if not _can_fallback(ctx, provider, exc):
                    raise
                failed.add(provider)
                last_error = exc
                continue
            if out.results:
                if index:
                    for hit in out.results:
                        hit.approximate = True
                out.query = args.query
                out.provider_used = provider
                out.fallback_used = provider != selected
                out.approximate = out.results[0].approximate
                ctx.report(
                    provider=out.provider,
                    provider_used=provider,
                    fallback_used=out.fallback_used,
                    approximate=out.approximate,
                )
                return out
    if last_error is not None:
        raise last_error
    raise ToolFailure(
        "TOOL_REMOTE_ERROR",
        "No geocode results for that query. Provide coordinates or a more specific address.",
        payload={"query": args.query, "results": []},
        details={"reason": "not_found"},
    )


async def _google_geocode(args: GeocodeArgs, ctx: ToolExecContext) -> GeocodeOut:
    client = await GoogleMapsClient.for_context(ctx)
    rows = await client.geocode(args.query, args.country_codes)
    hits: list[GeocodeHit] = []
    countries = {c.strip().lower() for c in (args.country_codes or "").split(",") if c.strip()}
    for row in rows:
        try:
            if len(countries) > 1 and not any(
                "country" in c.get("types", []) and c.get("short_name", "").lower() in countries
                for c in row.get("address_components", [])
            ):
                continue
            geometry = row["geometry"]
            location = geometry["location"]
            location_type = geometry.get("location_type")
            hits.append(
                GeocodeHit(
                    display_name=row["formatted_address"],
                    lat=location["lat"],
                    lon=location["lng"],
                    place_id=row.get("place_id"),
                    location_type=location_type,
                    approximate=bool(row.get("partial_match")) or location_type != "ROOFTOP",
                )
            )
        except (KeyError, TypeError, ValueError, AttributeError):
            continue
    ctx.report(cache="off", provider="google")
    return GeocodeOut(query=args.query, results=hits[: args.limit], provider="google", provider_used="google")


async def _osm_geocode(args: GeocodeArgs, ctx: ToolExecContext) -> GeocodeOut:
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
        except (TimeoutError, httpx.TimeoutException) as exc:
            raise ToolFailure("TOOL_TIMEOUT", "Nominatim timed out.", retryable=True) from exc
        except httpx.TransportError as exc:
            raise ToolFailure("TOOL_REMOTE_ERROR", "Nominatim unreachable.", retryable=True) from exc
        if result.status == 429 or result.status >= 500:
            raise ToolFailure("TOOL_REMOTE_ERROR", f"Nominatim HTTP {result.status}", retryable=True)
        if result.status >= 400:
            raise ToolFailure("TOOL_REMOTE_ERROR", f"Nominatim HTTP {result.status}", retryable=False)
        try:
            body = result.json()
        except ValueError as exc:
            raise ToolFailure("TOOL_REMOTE_ERROR", "Invalid Nominatim JSON.", retryable=True) from exc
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
        "List hospitals, clinics or nursing homes within a radius using Google Places or OpenStreetMap, "
        "nearest first, with address, phone, website and distance. Optional query focuses Google Text Search."
    ),
    side_effect=SideEffect.READ,
    scopes=["geo:read"],
    timeout_ms=30000,
    idempotent=True,
    interruptible=True,
    tags=["geo", "location", "hospital"],
    credential_refs=["geo_*"],
)
async def nearby_places(args: NearbyArgs, ctx: ToolExecContext) -> NearbyOut:
    selected = _provider(ctx, args.provider)
    if selected == "google":
        try:
            out = await _google_nearby(args, ctx)
            if out.places or not _can_fallback(ctx, selected):
                return out
        except ToolFailure as exc:
            if not _can_fallback(ctx, selected, exc):
                raise
    out = await _osm_nearby(args, ctx)
    out.fallback_used = selected == "google"
    ctx.report(provider_used="osm", fallback_used=out.fallback_used)
    return out


def _google_place(row: dict[str, Any], args: NearbyArgs) -> BranchCandidate | None:
    if row.get("businessStatus") != "OPERATIONAL":
        return None
    try:
        location = row["location"]
        lat, lon = float(location["latitude"]), float(location["longitude"])
        distance = haversine_km(args.lat, args.lon, lat, lon)
        if distance > args.radius_km:
            return None
        name = row["displayName"]["text"]
        if not name:
            return None
        # Text Search has only one includedType filter; enforce multi-type searches locally.
        allowed = {t for facility in args.facility_types for t in GOOGLE_TYPES.get(facility, ())}
        if "nursing_home" not in args.facility_types and not allowed.intersection(row.get("types", [])):
            return None
        maps_url = row.get("googleMapsUri")
        return BranchCandidate(
            hospital_name=name,
            address=row.get("formattedAddress"),
            lat=lat,
            lon=lon,
            distance_km=round(distance, 3),
            phone=row.get("nationalPhoneNumber"),
            website=row.get("websiteUri"),
            google_maps_url=maps_url,
            source_urls=[maps_url] if maps_url else [],
            inclusion_reason="Google Maps healthcare place",
            attributions=row.get("attributions", []),
        )
    except (KeyError, TypeError, ValueError):
        return None


async def _google_nearby(args: NearbyArgs, ctx: ToolExecContext) -> NearbyOut:
    client = await GoogleMapsClient.for_context(ctx)
    types = sorted({t for facility in args.facility_types for t in GOOGLE_TYPES.get(facility, ())})
    circle = {"center": {"latitude": args.lat, "longitude": args.lon}, "radius": args.radius_km * 1000}
    # Google has no nursing_home type; use its natural-language search instead of an invalid filter.
    text = bool(args.query and args.query.strip()) or "nursing_home" in args.facility_types
    limit = min(args.max_results, 60 if text else 20)
    if text:
        labels = " ".join(t.replace("_", " ") for t in dict.fromkeys(args.facility_types))
        body: dict[str, Any] = {
            "textQuery": f"{args.query or ''} {labels}".strip(),
            "locationBias": {"circle": circle},
            "pageSize": min(20, limit),
        }
        if len(types) == 1 and "nursing_home" not in args.facility_types:
            body.update(includedType=types[0], strictTypeFiltering=True)
    else:
        body = {
            "includedTypes": types,
            "locationRestriction": {"circle": circle},
            "maxResultCount": limit,
            "rankPreference": "DISTANCE",
        }
    places: list[BranchCandidate] = []
    seen: set[str] = set()
    fetched = 0
    truncated = False
    for _ in range(3 if text else 1):
        response = await client.places(body, text=text)
        rows = response.get("places", [])
        if not isinstance(rows, list):
            raise ToolFailure("TOOL_REMOTE_ERROR", "Unexpected Google Places results.", retryable=True)
        fetched += len(rows)
        for row in rows:
            if not isinstance(row, dict):
                continue
            candidate = _google_place(row, args)
            if candidate is None:
                continue
            identity = str(row.get("id") or candidate.identity_key())
            if identity not in seen:
                seen.add(identity)
                places.append(candidate)
        token = response.get("nextPageToken") if text else None
        truncated = bool(token) or (not text and len(rows) >= limit) or (text and fetched >= 60)
        if not token or fetched >= limit:
            break
        body = {**body, "pageToken": token, "pageSize": min(20, limit - fetched)}
    places.sort(key=lambda p: (p.distance_km or 0, p.hospital_name or ""))
    ctx.report(
        cache="off",
        provider="google",
        provider_used="google",
        fallback_used=False,
        found=len(places),
        returned=min(len(places), limit),
    )
    return NearbyOut(
        places=places[:limit],
        count=min(len(places), limit),
        truncated=truncated or len(places) > limit,
        provider_used="google",
    )


async def _osm_nearby(args: NearbyArgs, ctx: ToolExecContext) -> NearbyOut:
    http_factory = ctx.http
    if http_factory is None:
        raise ToolFailure("TOOL_UNAVAILABLE", "HTTP client is not configured for place search.")
    if ctx.cancel.is_set():
        raise ToolFailure("TOOL_CANCELLED", "Place search cancelled.", retryable=False)
    if ctx.remaining() <= 0:
        raise ToolFailure("TOOL_TIMEOUT", "Place search deadline exceeded.", retryable=True)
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
