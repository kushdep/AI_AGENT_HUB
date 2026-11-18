"""Provider descriptors and lazy factories (LLD 19 section 7.2)."""

from __future__ import annotations

from collections.abc import Callable
from typing import TYPE_CHECKING, Protocol

from agent_hub.tools.search.contracts import ProviderDescriptor

if TYPE_CHECKING:
    from agent_hub.common.egress import GuardedHttp
    from agent_hub.tools.search.contracts import ProviderOutcome, ProviderRequest


class SearchProvider(Protocol):
    descriptor: ProviderDescriptor

    async def search(
        self,
        req: ProviderRequest,
        http: GuardedHttp,
        credential: dict | None,
        deadline: float,
    ) -> ProviderOutcome: ...


def _desc(
    id_: str,
    order: int,
    *,
    credential_mode: str = "tool",
    explicit_only: bool = False,
    capabilities: frozenset[str] = frozenset(),
    pinned_hosts: tuple[str, ...],
    cache_key_fields: tuple[str, ...],
) -> ProviderDescriptor:
    return ProviderDescriptor(
        id=id_,
        order=order,
        credential_mode=credential_mode,  # type: ignore[arg-type]
        explicit_only=explicit_only,
        capabilities=capabilities,
        pinned_hosts=pinned_hosts,
        cache_key_fields=cache_key_fields,
    )


DESCRIPTORS: dict[str, ProviderDescriptor] = {
    "brave": _desc(
        "brave",
        10,
        capabilities=frozenset(
            {"country", "language", "freshness", "date_after", "date_before", "search_lang", "ui_lang"}
        ),
        pinned_hosts=("api.search.brave.com",),
        cache_key_fields=(
            "mode",
            "base_url",
            "query",
            "count",
            "country",
            "search_lang",
            "ui_lang",
            "freshness",
            "date_after",
            "date_before",
        ),
    ),
    "minimax": _desc(
        "minimax",
        15,
        pinned_hosts=("api.minimax.io", "api.minimaxi.com"),
        cache_key_fields=("region", "query", "count"),
    ),
    "kimi": _desc(
        "kimi", 40, pinned_hosts=("api.moonshot.cn",), cache_key_fields=("base_url", "query", "count")
    ),
    "firecrawl": _desc(
        "firecrawl", 60, pinned_hosts=("api.firecrawl.dev",), cache_key_fields=("query", "count")
    ),
    "exa": _desc(
        "exa",
        65,
        capabilities=frozenset({"freshness", "date_after", "date_before"}),
        pinned_hosts=("api.exa.ai",),
        cache_key_fields=("base_url", "query", "count", "freshness", "date_after", "date_before"),
    ),
    "tavily": _desc(
        "tavily",
        70,
        capabilities=frozenset({"freshness"}),
        pinned_hosts=("api.tavily.com",),
        cache_key_fields=("query", "count", "freshness"),
    ),
    "parallel": _desc("parallel", 75, pinned_hosts=("api.parallel.ai",), cache_key_fields=("query", "count")),
    "deepseek": _desc(
        "deepseek", 80, pinned_hosts=("api.deepseek.com",), cache_key_fields=("query", "count")
    ),
    "duckduckgo": _desc(
        "duckduckgo",
        100,
        credential_mode="none",
        explicit_only=True,
        capabilities=frozenset({"country"}),
        pinned_hosts=("html.duckduckgo.com",),
        cache_key_fields=("query", "count", "country"),
    ),
    "searxng": _desc(
        "searxng",
        200,
        credential_mode="none",
        capabilities=frozenset({"language"}),
        pinned_hosts=(),
        cache_key_fields=("base_url", "query", "count", "language"),
    ),
}


_FACTORIES: dict[str, Callable[[], SearchProvider]] = {}


def _register(provider_id: str, factory: Callable[[], SearchProvider]) -> None:
    _FACTORIES[provider_id] = factory


def get_descriptor(provider_id: str) -> ProviderDescriptor | None:
    return DESCRIPTORS.get(provider_id)


def create_provider(provider_id: str) -> SearchProvider | None:
    factory = _FACTORIES.get(provider_id)
    return factory() if factory else None


def all_provider_ids() -> list[str]:
    return sorted(DESCRIPTORS, key=lambda pid: (DESCRIPTORS[pid].order, pid))


def _load_factories() -> None:
    if _FACTORIES:
        return
    from agent_hub.tools.search.providers import (
        brave,
        deepseek,
        duckduckgo,
        exa,
        firecrawl,
        kimi,
        minimax,
        parallel,
        searxng,
        tavily,
    )

    for module in (brave, minimax, kimi, firecrawl, exa, tavily, parallel, deepseek, duckduckgo, searxng):
        _register(module.PROVIDER_ID, module.create)


def provider_for(provider_id: str) -> SearchProvider | None:
    _load_factories()
    return create_provider(provider_id)
