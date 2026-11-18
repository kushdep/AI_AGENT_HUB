"""Rewrap encrypted rows under the active KEK, preserving row-bound associated data."""

from __future__ import annotations

from typing import Any

from sqlalchemy import select, update

from agent_hub.audit.models import AuditEvent, system_actor
from agent_hub.audit.writer import AuditWriter
from agent_hub.common.crypto import Encrypted, KeyRing
from agent_hub.store import tables as core_tables
from agent_hub.store.extensions import TABLES as extension_tables

FIELDS = {
    "llm_keys": [("key_ciphertext", "kek_id")],
    "tool_credentials": [("secret_ciphertext", "kek_id")],
    "webhook_subscriptions": [("secret_enc", "kek_id"), ("secret_prev_enc", "secret_prev_kek_id")],
    "partners": [("webhook_secret", "kek_id")],
}


def associated_data(table: str, row: dict[str, Any]) -> bytes:
    if table == "llm_keys":
        return f"{row['tenant_id']}:{row['agent_id']}".encode()
    if table == "tool_credentials":
        return f"tool_credential:{row['tenant_id']}:{row['name']}".encode()
    return row["id"].encode()


def rewrap_row(table: str, row: dict[str, Any], keys: KeyRing) -> dict[str, Any]:
    changes: dict[str, Any] = {}
    for blob_field, kid_field in FIELDS[table]:
        if row.get(blob_field) is None:
            continue
        kid = row.get(kid_field) or row["kek_id"]
        plain = keys.decrypt(Encrypted(kid, bytes(row[blob_field])), associated_data(table, row))
        if kid != keys.active_id:
            sealed = keys.encrypt(plain, associated_data(table, row))
            assert keys.decrypt(sealed, associated_data(table, row)) == plain
            changes.update({blob_field: sealed.blob, kid_field: sealed.kek_id})
    return changes


async def rotate(db: Any, keys: KeyRing, *, apply: bool = False) -> dict[str, int]:
    counts = dict.fromkeys(FIELDS, 0)
    audit = AuditWriter(db.tenant_session)
    for table in FIELDS:
        target = extension_tables[table] if table == "partners" else getattr(core_tables, table)
        cursor = ""
        while True:
            async with db.platform_session() as conn:
                rows = (
                    (
                        await conn.execute(
                            select(target)
                            .where(target.c.id > cursor)
                            .order_by(target.c.id)
                            .limit(100)
                            .with_for_update()
                        )
                    )
                    .mappings()
                    .all()
                )
                for value in rows:
                    row = dict(value)
                    changes = rewrap_row(table, row, keys)
                    if not changes:
                        continue
                    counts[table] += 1
                    if apply:
                        await conn.execute(
                            update(target)
                            .where(target.c.tenant_id == row["tenant_id"], target.c.id == row["id"])
                            .values(**changes)
                        )
                        await audit.record(
                            conn,
                            row["tenant_id"],
                            AuditEvent(
                                action="key.rewrapped",
                                actor=system_actor("kek-rotation"),
                                target_type=table,
                                target_id=row["id"],
                                outcome="success",
                                details={"active_kek_id": keys.active_id},
                            ),
                        )
            if len(rows) < 100:
                break
            cursor = rows[-1]["id"]
    return counts
