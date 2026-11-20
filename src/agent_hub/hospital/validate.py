"""Deterministic validation, dedupe, and geographic filtering for discovery results."""

from __future__ import annotations

import json
import re
from typing import Any

from agent_hub.hospital.geo import google_maps_url, haversine_km
from agent_hub.hospital.models import (
    BranchCandidate,
    FilterResult,
    Landmark,
    SearchBrief,
)

_SPACE = re.compile(r"\s+")


def parse_search_brief(payload: dict[str, Any] | str) -> SearchBrief:
    data: dict[str, Any] = json.loads(payload) if isinstance(payload, str) else payload
    allowed = set(SearchBrief.model_fields) | {"landmark"}
    cleaned = {key: value for key, value in data.items() if key in allowed}
    return SearchBrief.model_validate(cleaned)


def _norm(text: str | None) -> str:
    return _SPACE.sub(" ", (text or "").strip().lower())


def _same_branch(a: BranchCandidate, b: BranchCandidate) -> bool:
    if (
        a.website
        and b.website
        and _norm(a.website) == _norm(b.website)
        and _norm(a.branch_name or a.hospital_name) == _norm(b.branch_name or b.hospital_name)
    ):
        return True
    if a.address and b.address and _norm(a.address) == _norm(b.address):
        return True
    return bool(
        a.lat is not None
        and a.lon is not None
        and b.lat is not None
        and b.lon is not None
        and haversine_km(a.lat, a.lon, b.lat, b.lon) < 0.15
        and _norm(a.hospital_name) == _norm(b.hospital_name)
    )


def _merge(primary: BranchCandidate, secondary: BranchCandidate) -> BranchCandidate:
    data = primary.model_dump()
    other = secondary.model_dump()
    for key, value in other.items():
        if data.get(key) in (None, "", []) and value not in (None, "", []):
            data[key] = value
    data["source_urls"] = list(dict.fromkeys(primary.source_urls + secondary.source_urls))[:16]
    data["attributions"] = list(primary.attributions)
    for attribution in secondary.attributions:
        if attribution not in data["attributions"]:
            data["attributions"].append(attribution)
    data["attributions"] = data["attributions"][:20]
    return BranchCandidate.model_validate(data)


def dedupe_branches(candidates: list[BranchCandidate]) -> list[BranchCandidate]:
    merged: list[BranchCandidate] = []
    for candidate in candidates:
        matched = False
        for idx, existing in enumerate(merged):
            if _same_branch(existing, candidate):
                merged[idx] = _merge(existing, candidate)
                matched = True
                break
        if not matched:
            merged.append(candidate)
    return merged


def _with_maps_url(candidate: BranchCandidate) -> BranchCandidate:
    url = candidate.google_maps_url or google_maps_url(
        lat=candidate.lat,
        lon=candidate.lon,
        hospital_name=candidate.hospital_name or candidate.branch_name,
        address=candidate.address,
    )
    return candidate.model_copy(update={"google_maps_url": url})


def filter_shortlist(
    candidates: list[BranchCandidate] | list[dict[str, Any]],
    *,
    landmark: Landmark,
    radius_km: float,
    max_results: int = 20,
) -> FilterResult:
    if landmark.lat is None or landmark.lon is None:
        raise ValueError("landmark coordinates are required for radius filtering")
    if radius_km <= 0:
        raise ValueError("radius_km must be positive")

    parsed = [BranchCandidate.model_validate(c) if isinstance(c, dict) else c for c in candidates]
    parsed = dedupe_branches(parsed)

    eligible: list[BranchCandidate] = []
    review: list[BranchCandidate] = []
    excluded: list[dict[str, Any]] = []
    notes: list[str] = []

    for candidate in parsed:
        if candidate.lat is None or candidate.lon is None:
            review.append(
                _with_maps_url(
                    candidate.model_copy(
                        update={"review_reason": candidate.review_reason or "coordinates unresolved"}
                    )
                )
            )
            continue
        distance = haversine_km(landmark.lat, landmark.lon, candidate.lat, candidate.lon)
        with_distance = _with_maps_url(candidate.model_copy(update={"distance_km": round(distance, 3)}))
        if distance > radius_km:
            excluded.append(
                {
                    "hospital_name": with_distance.hospital_name,
                    "branch_name": with_distance.branch_name,
                    "distance_km": with_distance.distance_km,
                    "google_maps_url": with_distance.google_maps_url,
                    "reason": f"outside {radius_km} km radius",
                }
            )
            continue
        inclusion = with_distance.inclusion_reason or f"Within {radius_km} km of landmark."
        eligible.append(with_distance.model_copy(update={"inclusion_reason": inclusion}))

    eligible.sort(key=lambda c: (c.distance_km is None, c.distance_km or 0.0, c.hospital_name or ""))
    if len(eligible) > max_results:
        notes.append(f"Truncated eligible shortlist from {len(eligible)} to max_results={max_results}.")
        eligible = eligible[:max_results]
    if review:
        notes.append(f"{len(review)} candidate(s) held for review (coordinates unresolved).")
    if excluded:
        notes.append(f"{len(excluded)} candidate(s) excluded by radius filter.")

    return FilterResult(
        eligible=eligible,
        review=review,
        excluded=excluded,
        landmark=landmark,
        radius_km=radius_km,
        coverage_notes=notes,
    )
