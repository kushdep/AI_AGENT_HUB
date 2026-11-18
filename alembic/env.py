"""Alembic environment. Runs as ``hub_owner`` via ``HUB_MIGRATE_DATABASE_URL`` (LLD 90 section 1)."""

from __future__ import annotations

from alembic import context
from sqlalchemy import create_engine, pool, text

from agent_hub.common.settings import get_settings
from agent_hub.store.db import with_driver


def run_migrations_online() -> None:
    url = context.config.get_main_option("sqlalchemy.url") or get_settings().migrate_database_url
    if not url:
        raise RuntimeError("HUB_MIGRATE_DATABASE_URL is required for migrations")
    engine = create_engine(with_driver(url, "psycopg"), poolclass=pool.NullPool)
    with engine.connect() as connection:
        connection.execute(text("CREATE SCHEMA IF NOT EXISTS hub"))
        connection.commit()
        context.configure(connection=connection, version_table_schema="hub", transaction_per_migration=True)
        with context.begin_transaction():
            context.run_migrations()


if context.is_offline_mode():
    raise RuntimeError("offline migrations are not supported")
run_migrations_online()
