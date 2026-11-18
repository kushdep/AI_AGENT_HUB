"""Engines and session factories with tenant context (LLD 00 section 9, LLD 01 section 5.1)."""

from __future__ import annotations

from collections.abc import AsyncIterator
from contextlib import asynccontextmanager

from sqlalchemy import text
from sqlalchemy.ext.asyncio import AsyncConnection, AsyncEngine, create_async_engine

from agent_hub.common.errors import DependencyUnavailable

_SET_TENANT = text("SELECT set_config('app.tenant_id', :tenant_id, true)")


def with_driver(url: str, driver: str | None) -> str:
    """Rewrite ``postgresql://`` (or any ``postgresql+x://``) to the given SQLAlchemy driver."""
    scheme, sep, rest = url.partition("://")
    if not sep or not scheme.startswith("postgres"):
        raise ValueError("expected a postgresql:// URL")
    return f"postgresql+{driver}://{rest}" if driver else f"postgresql://{rest}"


def _engine(url: str, pool_size: int) -> AsyncEngine:
    return create_async_engine(
        with_driver(url, "asyncpg"), pool_size=pool_size, max_overflow=0, pool_pre_ping=True
    )


class Database:
    """``hub_app`` pool (RLS enforced) plus an optional ``hub_platform`` pool (BYPASSRLS)."""

    def __init__(self, app_url: str, *, platform_url: str | None = None, pool_size: int = 20) -> None:
        self.app_engine = _engine(app_url, pool_size)
        self.platform_engine = _engine(platform_url, max(2, pool_size // 4)) if platform_url else None

    @asynccontextmanager
    async def tenant_session(self, tenant_id: str) -> AsyncIterator[AsyncConnection]:
        """Transaction with ``app.tenant_id`` set transaction-locally; RLS fails closed without it."""
        if not tenant_id:
            raise ValueError("tenant_session requires a tenant id")
        async with self.app_engine.begin() as conn:
            await conn.execute(_SET_TENANT, {"tenant_id": tenant_id})
            yield conn

    @asynccontextmanager
    async def app_session(self) -> AsyncIterator[AsyncConnection]:
        """Transaction without a tenant: only non-tenant tables (``tenants``) are visible."""
        async with self.app_engine.begin() as conn:
            yield conn

    @asynccontextmanager
    async def platform_session(self, tenant_id: str | None = None) -> AsyncIterator[AsyncConnection]:
        """``hub_platform`` transaction for ``/admin/v1`` handlers and migrations."""
        if self.platform_engine is None:
            raise DependencyUnavailable("Platform database pool is not configured.")
        async with self.platform_engine.begin() as conn:
            if tenant_id:
                await conn.execute(_SET_TENANT, {"tenant_id": tenant_id})
            yield conn

    async def ping(self) -> None:
        async with self.app_engine.connect() as conn:
            await conn.execute(text("SELECT 1"))

    async def close(self) -> None:
        await self.app_engine.dispose()
        if self.platform_engine is not None:
            await self.platform_engine.dispose()
