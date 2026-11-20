"""Structured records for hospital discovery."""

from __future__ import annotations

from typing import Any

from pydantic import BaseModel, ConfigDict, Field


class _Strict(BaseModel):
    model_config = ConfigDict(extra="forbid")


class Landmark(_Strict):
    label: str = Field(min_length=1, max_length=500)
    address: str | None = Field(default=None, max_length=1000)
    lat: float | None = Field(default=None, ge=-90, le=90)
    lon: float | None = Field(default=None, ge=-180, le=180)


class SearchBrief(_Strict):
    """Validated search parameters (serialized into run input.message for the prototype)."""

    landmark: Landmark
    radius_km: float = Field(default=10.0, gt=0, le=100)
    area: str | None = Field(default=None, max_length=200)
    city: str | None = Field(default=None, max_length=120)
    country: str | None = Field(default=None, max_length=120)
    max_results: int = Field(default=20, ge=1, le=50)


class BranchCandidate(_Strict):
    hospital_name: str | None = Field(default=None, max_length=300)
    branch_name: str | None = Field(default=None, max_length=300)
    address: str | None = Field(default=None, max_length=1000)
    city: str | None = Field(default=None, max_length=120)
    country: str | None = Field(default=None, max_length=120)
    lat: float | None = Field(default=None, ge=-90, le=90)
    lon: float | None = Field(default=None, ge=-180, le=180)
    distance_km: float | None = Field(default=None, ge=0)
    google_maps_url: str | None = Field(default=None, max_length=2000)
    phone: str | None = Field(default=None, max_length=80)
    email: str | None = Field(default=None, max_length=200)
    website: str | None = Field(default=None, max_length=500)
    contact_page_url: str | None = Field(default=None, max_length=500)
    source_urls: list[str] = Field(default_factory=list, max_length=16)
    attributions: list[dict[str, str]] = Field(default_factory=list, max_length=20)
    inclusion_reason: str | None = Field(default=None, max_length=2000)
    retrieved_at: str | None = Field(default=None, max_length=64)
    review_reason: str | None = Field(default=None, max_length=2000)

    def identity_key(self) -> str:
        parts = [
            (self.website or "").strip().lower(),
            (self.address or "").strip().lower(),
            (self.branch_name or self.hospital_name or "").strip().lower(),
        ]
        return "|".join(parts)


class FilterResult(_Strict):
    eligible: list[BranchCandidate] = Field(default_factory=list)
    review: list[BranchCandidate] = Field(default_factory=list)
    excluded: list[dict[str, Any]] = Field(default_factory=list)
    landmark: Landmark | None = None
    radius_km: float | None = None
    coverage_notes: list[str] = Field(default_factory=list)
