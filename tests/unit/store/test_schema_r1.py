"""Migration 0002 and the SQLAlchemy tables agree; every R1 tenant table has row-level security."""

from __future__ import annotations

import importlib.util
import re
from pathlib import Path
from types import ModuleType

import pytest

from agent_hub.store import tables as t

ROOT = Path(__file__).resolve().parents[3]
R1_TABLES = [
    "tool_specs",
    "mcp_servers",
    "openapi_imports",
    "tool_credentials",
    "tool_grants",
    "tool_calls",
    "tool_artifacts",
    "approvals",
    "audit_heads",
    "audit_log",
    "audit_exports",
    "webhook_subscriptions",
    "webhook_deliveries",
]


def _migration() -> ModuleType:
    path = ROOT / "alembic" / "versions" / "0002_r1.py"
    spec = importlib.util.spec_from_file_location("migration_0002", path)
    assert spec is not None and spec.loader is not None
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


def _ddl_columns(sql: str) -> dict[str, list[str]]:
    tables: dict[str, list[str]] = {}
    for match in re.finditer(r"CREATE TABLE hub\.(\w+) \((.*?)\n\)", sql, re.S):
        name, body = match.group(1), match.group(2)
        columns = []
        for line in body.splitlines():
            token = line.strip().split(" ", 1)[0]
            if (
                token
                and token.upper() not in ("PRIMARY", "UNIQUE", "CHECK")
                and re.match(r"^[a-z_0-9]+$", token)
            ):
                columns.append(token)
        tables[name] = columns
    return tables


def test_migration_revises_r0() -> None:
    module = _migration()
    assert module.down_revision == "0001_r0_initial"
    with pytest.raises(RuntimeError):
        module.downgrade()


@pytest.mark.parametrize("table", R1_TABLES)
def test_table_columns_match_migration(table: str) -> None:
    """Every R1 migration column still exists; later releases may add columns."""
    ddl = _ddl_columns(_migration().TABLES_SQL)
    assert table in ddl
    meta = {c.name for c in t.metadata.tables[f"hub.{table}"].columns}
    assert set(ddl[table]) <= meta


def test_every_r1_table_has_rls() -> None:
    module = _migration()
    covered = set(module.TENANT_TABLES) | set(module.PLATFORM_VISIBLE_TABLES) | {"audit_log"}
    assert covered == set(R1_TABLES)
    assert "audit_log ENABLE ROW LEVEL SECURITY" in module.AUDIT_POLICY_SQL
    assert "FOR UPDATE" not in module.AUDIT_POLICY_SQL


def test_secret_column_hidden_from_app_role() -> None:
    grants = _migration().GRANTS_SQL
    assert "REVOKE SELECT ON hub.tool_credentials FROM hub_app" in grants
    column_grant = re.search(r"GRANT SELECT \((.*?)\)\s+ON hub.tool_credentials TO hub_app", grants, re.S)
    assert column_grant is not None and "secret_ciphertext" not in column_grant.group(1)
    assert "GRANT SELECT ON hub.tool_credentials TO hub_executor" in grants
    assert "GRANT EXECUTE ON FUNCTION hub.hub_find_due_artifacts(interval, int) TO hub_executor" in grants


def test_audit_log_is_append_only() -> None:
    module = _migration()
    assert "REVOKE UPDATE, DELETE, TRUNCATE ON hub.audit_log FROM hub_app" in module.GRANTS_SQL
    assert "BEFORE UPDATE OR DELETE ON hub.audit_log" in module.TABLES_SQL


def test_partitions_cover_r1_tables() -> None:
    functions = _migration().FUNCTIONS_SQL
    for parent in ("run_events", "audit_log", "webhook_deliveries"):
        assert f"'{parent}'" in functions
