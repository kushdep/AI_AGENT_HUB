"""Google Geocoding and Places (New), through the guarded tool HTTP client."""

from __future__ import annotations

from typing import Any

import httpx

from agent_hub.common.egress import EgressBlocked, ResponseTooLarge, TooManyRedirects
from agent_hub.tools.context import ToolExecContext
from agent_hub.tools.errors import ToolFailure, credential_missing

GEOCODE_URL = "https://maps.googleapis.com/maps/api/geocode/json"
PLACES_BASE = "https://places.googleapis.com/v1/places:"
PLACE_FIELDS = ",".join(
    f"places.{name}"
    for name in (
        "id",
        "displayName",
        "formattedAddress",
        "location",
        "nationalPhoneNumber",
        "websiteUri",
        "googleMapsUri",
        "businessStatus",
        "types",
        "attributions",
    )
)


class GoogleMapsClient:
    def __init__(self, ctx: ToolExecContext, api_key: str) -> None:
        self._ctx = ctx
        self._key = api_key

    @classmethod
    async def for_context(cls, ctx: ToolExecContext) -> GoogleMapsClient:
        ref = ctx.tenant_settings.geo.credential_ref
        resolver = ctx.credentials
        if resolver is None or resolver.describe(ref) is None:
            raise credential_missing(ref)
        secret = await resolver.get(ref)
        if secret.get("kind") != "api_key" or not secret.get("value"):
            raise credential_missing(ref)
        return cls(ctx, str(secret["value"]))

    async def _request(self, method: str, url: str, **kwargs: Any) -> dict[str, Any]:
        ctx = self._ctx
        if ctx.cancel.is_set():
            raise ToolFailure("TOOL_CANCELLED", "Google Maps request cancelled.")
        if ctx.remaining() <= 0:
            raise ToolFailure("TOOL_TIMEOUT", "Google Maps deadline exceeded.", retryable=True)
        if ctx.http is None:
            raise ToolFailure("TOOL_UNAVAILABLE", "HTTP client is not configured for Google Maps.")
        try:
            async with ctx.http(
                pinned_hosts=["maps.googleapis.com", "places.googleapis.com"],
                timeout_s=min(12.0, ctx.remaining()),
            ) as http:
                # Never follow a redirect with the key header or geocoding key query parameter.
                result = await http.request(method, url, follow_redirects=False, **kwargs)
        except EgressBlocked as exc:
            raise ToolFailure(
                "TOOL_TARGET_BLOCKED", "Google Maps egress blocked.", details={"reason": exc.reason}
            ) from exc
        except (TimeoutError, httpx.TimeoutException) as exc:
            raise ToolFailure("TOOL_TIMEOUT", "Google Maps timed out.", retryable=True) from exc
        except (httpx.TransportError, ResponseTooLarge, TooManyRedirects) as exc:
            raise ToolFailure("TOOL_REMOTE_ERROR", "Google Maps request failed.", retryable=True) from exc
        if result.status in (401, 403):
            raise ToolFailure("TOOL_CREDENTIAL_MISSING", "Google Maps denied the API key or API access.")
        if result.status == 429 or result.status >= 500:
            raise ToolFailure("TOOL_REMOTE_ERROR", f"Google Maps HTTP {result.status}.", retryable=True)
        if result.status >= 300:
            raise ToolFailure("TOOL_REMOTE_ERROR", f"Google Maps HTTP {result.status}.")
        try:
            body = result.json()
        except ValueError as exc:
            raise ToolFailure("TOOL_REMOTE_ERROR", "Invalid Google Maps JSON.", retryable=True) from exc
        if not isinstance(body, dict):
            raise ToolFailure("TOOL_REMOTE_ERROR", "Unexpected Google Maps payload.", retryable=True)
        status = body.get("status", "OK")
        error = body.get("error")
        if isinstance(error, dict):
            status = error.get("status", "UNKNOWN_ERROR")
        if status in ("REQUEST_DENIED", "PERMISSION_DENIED", "UNAUTHENTICATED", "OVER_DAILY_LIMIT"):
            raise ToolFailure(
                "TOOL_CREDENTIAL_MISSING", "Google Maps denied the API key, billing or API access."
            )
        if status not in ("OK", "ZERO_RESULTS"):
            raise ToolFailure(
                "TOOL_REMOTE_ERROR",
                "Google Maps rejected the request.",
                retryable=status
                in ("OVER_QUERY_LIMIT", "RESOURCE_EXHAUSTED", "UNKNOWN_ERROR", "INTERNAL", "UNAVAILABLE"),
            )
        return body

    async def geocode(self, query: str, country_codes: str | None) -> list[dict[str, Any]]:
        params = {"address": query, "key": self._key, "region": self._ctx.tenant_settings.geo.region.lower()}
        if country_codes and "," not in country_codes:
            params["components"] = f"country:{country_codes.strip()}"
        body = await self._request("GET", GEOCODE_URL, params=params)
        rows = body.get("results")
        if not isinstance(rows, list):
            raise ToolFailure("TOOL_REMOTE_ERROR", "Unexpected Google geocoding results.", retryable=True)
        return rows

    async def places(self, body: dict[str, Any], *, text: bool) -> dict[str, Any]:
        mask = PLACE_FIELDS + (",nextPageToken" if text else "")
        return await self._request(
            "POST",
            PLACES_BASE + ("searchText" if text else "searchNearby"),
            headers={"X-Goog-Api-Key": self._key, "X-Goog-FieldMask": mask},
            json={**body, "regionCode": self._ctx.tenant_settings.geo.region.upper()},
        )
