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
    if getattr(db, "backend", "postgres") == "mongo":
        return await rotate_mongo(db, keys, apply=apply)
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


async def rotate_mongo(db: Any, keys: KeyRing, *, apply: bool = False) -> dict[str, int]:
    """MongoDB: rewrap each document in a platform transaction together with its audit row."""
    counts = dict.fromkeys(FIELDS, 0)
    audit = AuditWriter(db.tenant_session)
    for table in FIELDS:
        cursor = ""
        while True:
            batch = await db.platform().coll(table).find({"id": {"$gt": cursor}}, sort=[("id", 1)], limit=100)
            for doc in batch:
                changes = rewrap_row(table, doc, keys)
                if not changes:
                    continue
                counts[table] += 1
                if apply:

                    async def work(
                        tx: Any,
                        doc: dict[str, Any] = doc,
                        changes: dict[str, Any] = changes,
                        table: str = table,
                    ) -> None:
                        await tx.coll(table).update_one(
                            {"_id": doc["_id"], "tenant_id": doc["tenant_id"]}, {"$set": changes}
                        )
                        await audit.record(
                            tx,
                            doc["tenant_id"],
                            AuditEvent(
                                action="key.rewrapped",
                                actor=system_actor("kek-rotation"),
                                target_type=table,
                                target_id=doc["id"],
                                outcome="success",
                                details={"active_kek_id": keys.active_id},
                            ),
                        )

                    await db.run_tx(doc["tenant_id"], work, platform=True)
            if len(batch) < 100:
                break
            cursor = batch[-1]["id"]
    return counts
