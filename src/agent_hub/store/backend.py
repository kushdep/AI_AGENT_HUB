"""Storage handles for the process factories.

``open_database(settings, role)`` returns the MongoDB handle for a process role, ``store_classes(db)``
the repository classes, and ``open_checkpointer`` the LangGraph checkpoint store.
"""

from __future__ import annotations

from functools import cache
from types import SimpleNamespace
from typing import Any, Literal

from agent_hub.common.settings import Settings
from agent_hub.store.db import MongoDatabase

Role = Literal["app", "platform", "executor", "migrate"]

CLASS_NAMES = (
    "TenantStore",
    "SettingsStore",
    "AgentStore",
    "LlmKeyStore",
    "SessionStore",
    "RunStore",
    "EventStore",
    "RunTreeStore",
    "AgentRegistryStore",
    "ExtensionStore",
    "ApprovalStore",
    "AuditStore",
    "AuditExportStore",
    "WebhookStore",
    "KnowledgeStore",
    "ToolSpecStore",
    "McpServerStore",
    "OpenApiImportStore",
    "ToolCredentialRepo",
    "ToolGrantStore",
    "ToolCallStore",
    "ArtifactRepo",
    "FileStore",
    "FormatProfileStore",
    "ServiceHistoryStore",
)


@cache
def _classes() -> SimpleNamespace:
    from agent_hub.store import (
        agent_registry,
        extensions,
        files,
        format_profiles,
        governance_repositories,
        knowledge,
        repositories,
        run_tree,
        service_history,
        tool_repositories,
    )

    modules = (
        repositories,
        run_tree,
        agent_registry,
        extensions,
        governance_repositories,
        knowledge,
        tool_repositories,
        files,
        format_profiles,
        service_history,
    )
    found: dict[str, Any] = {}
    for name in CLASS_NAMES:
        for module in modules:
            if hasattr(module, name):
                found[name] = getattr(module, name)
                break
        else:  # pragma: no cover - guarded by tests
            raise ImportError(f"storage is missing {name}")
    return SimpleNamespace(**found)


def store_classes(db: Any) -> Any:
    """Repository classes: ``S = store_classes(db); S.RunStore(db)``."""
    return _classes()


def _url(settings: Settings, role: Role) -> str | None:
    return {
        "app": settings.mongo_url,
        "platform": settings.mongo_platform_url or settings.mongo_url,
        "executor": settings.mongo_executor_url or settings.mongo_url,
        "migrate": settings.mongo_migrate_url or settings.mongo_platform_url or settings.mongo_url,
    }[role]


def open_database(
    settings: Settings, role: Role = "app", *, pool_size: int | None = None, with_platform: bool = False
) -> MongoDatabase:
    """The MongoDB handle for ``role``; ``with_platform`` adds the privileged (platform user) client."""
    url = _url(settings, role)
    if not url:
        raise RuntimeError("HUB_MONGO_URL is not configured")
    platform_url = _url(settings, "platform") if with_platform else None
    if role in ("platform", "migrate"):
        platform_url = url
    return MongoDatabase(
        url,
        database=settings.mongo_database,
        platform_url=platform_url,
        pool_size=pool_size or settings.db_pool_size,
    )


class MongoCheckpointer:
    """LangGraph checkpoints in ``HUB_MONGO_LG_DATABASE``. The saver's async API runs its sync client in a
    thread pool (``langgraph-checkpoint-mongodb``)."""

    def __init__(self, settings: Settings) -> None:
        from langgraph.checkpoint.mongodb import MongoDBSaver
        from pymongo import MongoClient

        assert settings.mongo_url
        self.client: Any = MongoClient(settings.mongo_url, maxPoolSize=settings.lg_pool_size, tz_aware=True)
        self.saver = MongoDBSaver(self.client, db_name=settings.mongo_lg_database)

    async def close(self) -> None:
        self.client.close()


async def open_checkpointer(settings: Settings) -> MongoCheckpointer:
    return MongoCheckpointer(settings)
