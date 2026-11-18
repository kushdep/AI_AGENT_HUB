"""SearchConfig snapshot from tenant ``web.search`` settings (LLD 19 section 3.5)."""

from __future__ import annotations

from dataclasses import dataclass

from agent_hub.common.specs import TenantSettings
from agent_hub.tools.search.contracts import ProviderConfig


@dataclass(frozen=True)
class SearchConfig:
    enabled: bool
    explicit_provider: str | None
    max_results: int
    provider_timeout_ms: int
    cache_ttl_minutes: int
    providers: dict[str, ProviderConfig]

    @classmethod
    def from_settings(cls, settings: TenantSettings) -> SearchConfig:
        web = settings.web.search
        providers: dict[str, ProviderConfig] = {
            pid: ProviderConfig(
                credential_ref=cfg.credential_ref,
                base_url=cfg.base_url,
                mode=cfg.mode,
                region=cfg.region,
            )
            for pid, cfg in web.providers.items()
        }
        return cls(
            enabled=web.enabled,
            explicit_provider=web.provider,
            max_results=web.max_results,
            provider_timeout_ms=web.provider_timeout_ms,
            cache_ttl_minutes=web.cache_ttl_minutes,
            providers=providers,
        )

    @property
    def cache_ttl_s(self) -> float:
        return self.cache_ttl_minutes * 60.0
