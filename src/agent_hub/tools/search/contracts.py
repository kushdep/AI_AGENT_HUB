"""SearchArgs, provider contracts, and normalized output shapes (LLD 19 section 3)."""

from __future__ import annotations

import re
from datetime import date
from typing import Any, Literal

from pydantic import BaseModel, ConfigDict, Field, field_validator

FRESHNESS = Literal["day", "week", "month", "year"]
DATE_RE = re.compile(r"^\d{4}-\d{2}-\d{2}$")


class SearchArgs(BaseModel):
    model_config = ConfigDict(extra="forbid", strict=False)

    query: str = Field(min_length=1)
    count: int | None = Field(default=None, ge=1, le=10)
    country: str | None = Field(default=None, min_length=2, max_length=2)
    language: str | None = Field(default=None, min_length=2, max_length=16)
    freshness: FRESHNESS | None = None
    date_after: str | None = None
    date_before: str | None = None
    search_lang: str | None = Field(default=None, max_length=16)
    ui_lang: str | None = Field(default=None, max_length=16)

    @field_validator("query")
    @classmethod
    def _trim_query(cls, value: str) -> str:
        trimmed = value.strip()
        if not trimmed:
            raise ValueError("query must be non-empty after trim")
        return trimmed

    @field_validator("date_after", "date_before")
    @classmethod
    def _calendar_date(cls, value: str | None) -> str | None:
        if value is None:
            return None
        if not DATE_RE.match(value):
            raise ValueError("must be YYYY-MM-DD")
        date.fromisoformat(value)
        return value


class ProviderConfig(BaseModel):
    model_config = ConfigDict(extra="forbid")

    credential_ref: str | None = None
    base_url: str | None = None
    mode: Literal["web", "llm_context"] | None = None
    region: Literal["global", "cn"] | None = None


class ProviderDescriptor(BaseModel):
    model_config = ConfigDict(extra="forbid", frozen=True)

    id: str
    order: int
    credential_mode: Literal["tool", "none"]
    explicit_only: bool = False
    capabilities: frozenset[str]
    pinned_hosts: tuple[str, ...]
    cache_key_fields: tuple[str, ...]


class ProviderRequest(BaseModel):
    model_config = ConfigDict(extra="forbid")

    provider_id: str
    query: str
    count: int
    country: str | None = None
    language: str | None = None
    freshness: FRESHNESS | None = None
    date_after: str | None = None
    date_before: str | None = None
    search_lang: str | None = None
    ui_lang: str | None = None
    provider_config: ProviderConfig = Field(default_factory=ProviderConfig)


class ProviderOutcome(BaseModel):
    model_config = ConfigDict(extra="forbid")

    payload: dict[str, Any]
    error_code: str | None = None
    kind: Literal["ok", "missing_credential", "validation", "upstream", "unavailable"] = "ok"


def external_content_stamp(provider: str) -> dict[str, Any]:
    return {
        "untrusted": True,
        "source": "web_search",
        "wrapped": False,
        "provider": provider,
    }
