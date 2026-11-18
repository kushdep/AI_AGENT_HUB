"""Straight-line geographic helpers and Google Maps link builders."""

from __future__ import annotations

import math
from urllib.parse import quote_plus

_MAPS_SEARCH = "https://www.google.com/maps/search/?api=1&query="


def haversine_km(lat1: float, lon1: float, lat2: float, lon2: float) -> float:
    """Great-circle distance in kilometres between two WGS84 points."""
    r = 6371.0
    p1, p2 = math.radians(lat1), math.radians(lat2)
    dphi = math.radians(lat2 - lat1)
    dlmb = math.radians(lon2 - lon1)
    a = math.sin(dphi / 2) ** 2 + math.cos(p1) * math.cos(p2) * math.sin(dlmb / 2) ** 2
    return 2 * r * math.asin(min(1.0, math.sqrt(a)))


def google_maps_url(
    *,
    lat: float | None = None,
    lon: float | None = None,
    hospital_name: str | None = None,
    address: str | None = None,
) -> str | None:
    """Build a Google Maps search URL from coordinates, or from name+address when coords are missing."""
    if lat is not None and lon is not None:
        return f"{_MAPS_SEARCH}{lat},{lon}"
    name = (hospital_name or "").strip()
    full_address = (address or "").strip()
    if not name or not full_address:
        return None
    return f"{_MAPS_SEARCH}{quote_plus(f'{name}, {full_address}')}"


def open_in_google_maps_markdown(url: str | None) -> str | None:
    """Readable label for consolidator / table output."""
    if not url:
        return None
    return f"[Open in Google Maps]({url})"
