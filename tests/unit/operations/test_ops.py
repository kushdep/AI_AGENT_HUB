"""Operator utilities: partition SQL draft, KEK rewrap helpers, backup URL parsing."""

from __future__ import annotations

import pytest

from agent_hub.common.crypto import Encrypted, KeyRing
from agent_hub.operations.backup import pg_env
from agent_hub.operations.partition import partition_sql
from agent_hub.operations.rotation import associated_data, rewrap_row


def test_partition_sql_rejects_bad_counts() -> None:
    with pytest.raises(ValueError):
        partition_sql(10)


def test_partition_sql_includes_waiting_children_and_hash_parts() -> None:
    sql = partition_sql(8)
    assert "waiting_children" in sql
    assert "PARTITION BY HASH(tenant_id)" in sql
    assert "runs_hash_child_uq" in sql
    assert sql.count("CREATE TABLE hub.runs_partitioned_") == 8


def test_rewrap_row_rewrites_under_new_active_key() -> None:
    old = KeyRing.parse(KeyRing.generate_spec("v1"))
    new_material = KeyRing.parse(KeyRing.generate_spec("v2"))
    ring = KeyRing(keys={**old._keys, **new_material._keys}, active_id="v2")
    aad = associated_data(
        "tool_credentials", {"tenant_id": "ten_1", "name": "web_xai", "id": "crd_1"}
    )
    sealed = old.encrypt(b"secret", aad)
    row = {
        "id": "crd_1",
        "tenant_id": "ten_1",
        "name": "web_xai",
        "secret_ciphertext": sealed.blob,
        "kek_id": sealed.kek_id,
    }
    changes = rewrap_row("tool_credentials", row, ring)
    assert changes["kek_id"] == "v2"
    assert ring.decrypt(Encrypted(changes["kek_id"], changes["secret_ciphertext"]), aad) == b"secret"
    assert rewrap_row("tool_credentials", {**row, **changes}, ring) == {}


def test_pg_env_parses_async_url() -> None:
    env = pg_env("postgresql+asyncpg://hub:s3cret@db:5432/agent_hub")
    assert env["PGHOST"] == "db"
    assert env["PGDATABASE"] == "agent_hub"
    assert env["PGUSER"] == "hub"
    assert env["PGPASSWORD"] == "s3cret"
