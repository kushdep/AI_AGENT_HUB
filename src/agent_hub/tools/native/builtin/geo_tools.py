"""``geo.geocode`` and ``geo.distance_km`` for radius-bounded discovery."""

from __future__ import annotations

from typing import Any
from urllib.parse import urlencode

from pydantic import BaseModel, ConfigDict, Field

from agent_hub.common.egress import EgressBlocked, ResponseTooLarge, TooManyRedirects
from agent_hub.common.tool_specs import SideEffect
from agent_hub.hospital.geo import haversine_km
from agent_hub.tools.context import ToolExecContext
from agent_hub.tools.errors import ToolFailure
from agent_hub.tools.native.decorator import hub_tool

NOMINATIM_BASE = "https://nominatim.openstreetmap.org"
USER_AGENT = "agent-hub-hospital-discovery/1.0 (research; contact=platform)"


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
