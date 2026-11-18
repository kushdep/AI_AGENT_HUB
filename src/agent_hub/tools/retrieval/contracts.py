"""Fetch and provider tool arguments and config (LLD 20 section 3)."""

from __future__ import annotations

from typing import Any, Literal
from urllib.parse import urlparse

from pydantic import BaseModel, ConfigDict, Field, field_validator, model_validator

from agent_hub.common.specs import TenantSettings, WebFetchSettings, WebProviderSettings
from agent_hub.common.text import utf16_len

EXTRACT_MODE = Literal["markdown", "text"]
DEFAULT_USER_AGENT = (
    "Mozilla/5.0 (Macintosh; Intel Mac OS X 14_7_2) AppleWebKit/537.36 "
    "(KHTML, like Gecko) Chrome/122.0.0.0 Safari/537.36"
)


class ContinuationArgs(BaseModel):
    model_config = ConfigDict(extra="forbid")

    ref: str = Field(min_length=1)
    offset: int = Field(ge=0)


class FetchArgs(BaseModel):
    model_config = ConfigDict(extra="forbid", strict=False)

    url: str
    extractMode: EXTRACT_MODE = "markdown"
    maxChars: int | None = Field(default=None, ge=100)
    continuation: ContinuationArgs | None = None

    @field_validator("url")
    @classmethod
    def _url(cls, value: str) -> str:
        return validate_http_url(value)


class FirecrawlSearchArgs(BaseModel):
    model_config = ConfigDict(extra="forbid", strict=False, populate_by_name=True)

    query: str = Field(min_length=1)
    count: int | None = Field(default=None, ge=1, le=100)
    sources: list[str] | None = None
    categories: list[str] | None = None
    includeDomains: list[str] | None = None
    excludeDomains: list[str] | None = None
    tbs: str | None = None
    location: str | None = None
    country: str | None = None
    scrapeResults: bool | None = None
    timeoutSeconds: int | None = Field(default=None, ge=1)

    @field_validator("query")
    @classmethod
    def _trim(cls, value: str) -> str:
        trimmed = value.strip()
        if not trimmed:
            raise ValueError("query must be non-empty")
        return trimmed

    @model_validator(mode="after")
    def _domains(self) -> FirecrawlSearchArgs:
        if self.includeDomains and self.excludeDomains:
            raise ValueError("includeDomains and excludeDomains are mutually exclusive")
        return self


class FirecrawlScrapeArgs(BaseModel):
    model_config = ConfigDict(extra="forbid", strict=False)

    url: str
    extractMode: EXTRACT_MODE = "markdown"
    maxChars: int | None = Field(default=None, ge=100)
    onlyMainContent: bool | None = None
    maxAgeMs: int | None = Field(default=None, ge=0)
    proxy: Literal["auto", "basic", "stealth"] | None = None
    storeInCache: bool | None = None
    timeoutSeconds: int | None = Field(default=None, ge=1)

    @field_validator("url")
    @classmethod
    def _url(cls, value: str) -> str:
        return validate_http_url(value)


class TavilySearchArgs(BaseModel):
    model_config = ConfigDict(extra="forbid", strict=False)

    query: str = Field(min_length=1)
    search_depth: Literal["basic", "advanced"] = "basic"
    topic: Literal["general", "news", "finance"] = "general"
    max_results: int | None = Field(default=None, ge=1, le=20)
    include_answer: bool = False
    time_range: Literal["day", "week", "month", "year"] | None = None
    include_domains: list[str] | None = None
    exclude_domains: list[str] | None = None

    @field_validator("query")
    @classmethod
    def _trim(cls, value: str) -> str:
        trimmed = value.strip()
        if not trimmed:
            raise ValueError("query must be non-empty")
        return trimmed


class TavilyExtractArgs(BaseModel):
    model_config = ConfigDict(extra="forbid", strict=False)

    urls: list[str] = Field(min_length=1, max_length=20)
    query: str | None = None
    extract_depth: Literal["basic", "advanced"] = "basic"
    chunks_per_source: int | None = Field(default=None, ge=1, le=5)
    include_images: bool = False

    @field_validator("urls")
    @classmethod
    def _urls(cls, value: list[str]) -> list[str]:
        return [validate_http_url(url) for url in value]

    @model_validator(mode="after")
    def _chunks(self) -> TavilyExtractArgs:
        if self.chunks_per_source is not None and not self.query:
            raise ValueError("chunks_per_source requires query")
        return self


class FetchConfig(BaseModel):
    model_config = ConfigDict(extra="forbid")

    enabled: bool
    max_chars: int
    max_chars_cap: int
    max_response_bytes: int
    max_redirects: int
    timeout_ms: int
    cache_ttl_s: float
    readability: bool
    fallback: Literal["none", "firecrawl"]
    user_agent: str

    @classmethod
    def from_settings(cls, settings: TenantSettings) -> FetchConfig:
        fetch = settings.web.fetch
        ua = fetch.user_agent or DEFAULT_USER_AGENT
        max_chars = min(fetch.max_chars, fetch.max_chars_cap)
        return cls(
            enabled=fetch.enabled,
            max_chars=max_chars,
            max_chars_cap=fetch.max_chars_cap,
            max_response_bytes=fetch.max_response_bytes,
            max_redirects=fetch.max_redirects,
            timeout_ms=fetch.timeout_ms,
            cache_ttl_s=fetch.cache_ttl_minutes * 60,
            readability=fetch.readability,
            fallback=fetch.fallback,
            user_agent=ua,
        )


class ProviderGroupConfig(BaseModel):
    model_config = ConfigDict(extra="forbid")

    credential_ref: str | None
    base_url: str | None
    cache_ttl_s: float

    @classmethod
    def from_settings(cls, block: WebProviderSettings) -> ProviderGroupConfig:
        return cls(
            credential_ref=block.credential_ref,
            base_url=block.base_url,
            cache_ttl_s=block.cache_ttl_minutes * 60,
        )


def validate_http_url(value: str) -> str:
    if utf16_len(value) > 2048:
        raise ValueError("url exceeds 2048 UTF-16 units")
    parsed = urlparse(value.strip())
    if parsed.scheme not in ("http", "https"):
        raise ValueError("url must use http or https")
    if parsed.username or parsed.password:
        raise ValueError("url must not contain userinfo")
    if not parsed.hostname:
        raise ValueError("url must have a host")
    canonical = parsed.geturl()
    if utf16_len(canonical) > 2048:
        raise ValueError("url exceeds 2048 UTF-16 units")
    return canonical


def external_content_stamp(source: str, *, provider: str | None = None) -> dict[str, Any]:
    stamp: dict[str, Any] = {"untrusted": True, "source": source, "wrapped": False}
    if provider:
        stamp["provider"] = provider
    return stamp


def resolve_max_chars(requested: int | None, fetch: WebFetchSettings) -> int:
    default = min(fetch.max_chars, fetch.max_chars_cap)
    if requested is None:
        return default
    return min(requested, fetch.max_chars_cap)
