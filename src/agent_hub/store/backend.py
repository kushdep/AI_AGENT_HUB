"""Storage backend selection (``HUB_STORE_BACKEND=postgres|mongo``).

Process factories call ``open_database`` for a handle and ``store_classes(db)`` for the repository
classes that match it, so no factory imports a backend's repositories directly. Both backends expose
the same class names, constructor (``Cls(db)``) and methods.
"""

from __future__ import annotations

from functools import cache
from types import SimpleNamespace
from typing import Any, Literal

from agent_hub.common.settings import Settings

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
)


def backend_of(db: Any) -> str:
    return str(getattr(db, "backend", "postgres"))


@cache
def _postgres() -> SimpleNamespace:
    from agent_hub.store import (
        agent_registry,
        extensions,
        governance_repositories,
        knowledge,
        repositories,
        run_tree,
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
    )
    return _namespace(modules)


@cache
def _mongo() -> SimpleNamespace:
    from agent_hub.store.mongo import (
        agent_registry,
        extensions,
        governance_repositories,
        knowledge,
        repositories,
        run_tree,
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
    )
    return _namespace(modules)


def _namespace(modules: tuple[Any, ...]) -> SimpleNamespace:
    found: dict[str, Any] = {}
    for name in CLASS_NAMES:
        for module in modules:
            if hasattr(module, name):
                found[name] = getattr(module, name)
                break
        else:  # pragma: no cover - guarded by tests
            raise ImportError(f"storage backend is missing {name}")
    return SimpleNamespace(**found)


def store_classes(db: Any) -> Any:
    """Repository classes for ``db``'s backend: ``S = store_classes(db); S.RunStore(db)``."""
    return _mongo() if backend_of(db) == "mongo" else _postgres()


def _postgres_url(settings: Settings, role: Role) -> str | None:
    return {
        "app": settings.database_url,
        "platform": settings.platform_database_url,
        "executor": settings.executor_database_url,
        "migrate": settings.migrate_database_url,
    }[role]


def _mongo_url(settings: Settings, role: Role) -> str | None:
    return {
        "app": settings.mongo_url,
        "platform": settings.mongo_platform_url or settings.mongo_url,
        "executor": settings.mongo_executor_url or settings.mongo_url,
        "migrate": settings.mongo_migrate_url or settings.mongo_platform_url or settings.mongo_url,
    }[role]


def open_database(
    settings: Settings, role: Role = "app", *, pool_size: int | None = None, with_platform: bool = False
) -> Any:
    """A Postgres ``Database`` or a ``MongoDatabase`` for ``role``.

    ``with_platform`` adds the privileged (BYPASSRLS / platform user) connection.
    """
    size = pool_size or settings.db_pool_size
    if settings.store_backend == "mongo":
        from agent_hub.store.mongo.db import MongoDatabase

        url = _mongo_url(settings, role)
        if not url:
            raise RuntimeError("HUB_MONGO_URL is required when HUB_STORE_BACKEND=mongo")
        platform_url = (
            _mongo_url(settings, "platform") if (with_platform or role in ("platform", "migrate")) else None
        )
        if role in ("platform", "migrate"):
            platform_url = url
        return MongoDatabase(url, database=settings.mongo_database, platform_url=platform_url, pool_size=size)
    from agent_hub.store.db import Database

    url = _postgres_url(settings, role)
    if not url:
        raise RuntimeError(f"database URL for role {role!r} is not configured")
    platform_url = settings.platform_database_url if with_platform else None
    if role in ("platform", "migrate"):
        platform_url = url
    return Database(url, platform_url=platform_url, pool_size=size)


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


class PostgresCheckpointer:
    """LangGraph checkpoints in the Postgres ``lg`` schema (``AsyncPostgresSaver`` on a psycopg pool)."""

    def __init__(self, settings: Settings) -> None:
        from langgraph.checkpoint.postgres.aio import AsyncPostgresSaver
        from psycopg.rows import dict_row
        from psycopg_pool import AsyncConnectionPool

        from agent_hub.store.db import with_driver

        assert settings.lg_database_url
        self.pool: Any = AsyncConnectionPool(
            with_driver(settings.lg_database_url, None),
            max_size=settings.lg_pool_size,
            kwargs={
                "autocommit": True,
                "prepare_threshold": 0,
                "row_factory": dict_row,
                "options": "-c search_path=lg",
            },
            open=False,
        )
        self.saver: Any = AsyncPostgresSaver(self.pool)

    async def close(self) -> None:
        await self.pool.close()


async def open_checkpointer(settings: Settings) -> PostgresCheckpointer | MongoCheckpointer:
    if settings.store_backend == "mongo":
        return MongoCheckpointer(settings)
    checkpointer = PostgresCheckpointer(settings)
    await checkpointer.pool.open()
    return checkpointer
