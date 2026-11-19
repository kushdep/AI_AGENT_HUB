"""Approvals, audit and webhook repositories.

Methods taking ``conn`` receive a ``MongoTx`` and join the caller's transaction, so an audited state
change and its audit row (or an outbox delivery) commit together.
"""

from __future__ import annotations

import builtins
from collections.abc import Awaitable, Callable, Sequence
from dataclasses import dataclass
from datetime import datetime, timedelta
from typing import Any

from pymongo.errors import DuplicateKeyError

from agent_hub.common.ids import new_id
from agent_hub.common.time import utcnow
from agent_hub.store.db import MongoDatabase, MongoTx, row, rows
from agent_hub.store.records import (
    ApprovalRecord,
    AuditExportRecord,
    AuditRecord,
    ToolCallRecord,
    WebhookDeliveryRecord,
    WebhookSubscriptionRecord,
)


@dataclass(frozen=True)
class DueApproval:
    tenant_id: str
    approval_id: str


@dataclass(frozen=True)
class StaleDelivery:
    tenant_id: str
    delivery_id: str


TxHook = Callable[[MongoTx, Any], Awaitable[None]]


def exact_time(record: dict[str, Any]) -> dict[str, Any]:
    """Rows migrated from the former Postgres store keep their hashed time in ``occurred_at_us``."""
    exact = record.pop("occurred_at_us", None)
    if exact:
        record["occurred_at"] = datetime.fromisoformat(exact)
    return record


GENESIS = b"\x00" * 32


class ApprovalStore:
    def __init__(self, db: MongoDatabase) -> None:
        self._db = db

    async def create(
        self,
        tenant_id: str,
        *,
        call_values: dict[str, Any],
        approval_values: dict[str, Any],
        hook: TxHook | None = None,
    ) -> tuple[ApprovalRecord, ToolCallRecord, bool]:
        """Insert the tool call (``pending_approval``) and its approval; idempotent by tool call id."""

        async def work(tx: MongoTx) -> tuple[ApprovalRecord, ToolCallRecord, bool]:
            calls = tx.coll("tool_calls")
            existing_call = await calls.find_one({"idempotency_key": call_values["idempotency_key"]})
            call_doc = existing_call or await calls.insert_one(call_values)
            call = ToolCallRecord.from_row(row(call_doc))
            existing = await tx.coll("approvals").find_one({"tool_call_id": call.id})
            if existing is not None:
                return ApprovalRecord.from_row(row(existing)), call, False
            approval_id = new_id("apr")
            approval_doc = await tx.coll("approvals").insert_one(
                {"id": approval_id, "tenant_id": tenant_id, "tool_call_id": call.id, **approval_values}
            )
            updated_call = await calls.find_one_and_update(
                {"id": call.id}, {"$set": {"approval_id": approval_id}}
            )
            assert updated_call is not None
            call_doc = updated_call
            approval = ApprovalRecord.from_row(row(approval_doc))
            if hook is not None:
                await hook(tx, approval)
            return approval, ToolCallRecord.from_row(row(call_doc)), True

        try:
            return await self._db.run_tx(tenant_id, work)
        except DuplicateKeyError:  # a concurrent request inserted the same idempotency key: replay it
            return await self._db.run_tx(tenant_id, work)

    async def get(self, tenant_id: str, approval_id: str) -> ApprovalRecord | None:
        doc = await self._db.tenant(tenant_id).coll("approvals").find_one({"id": approval_id})
        return ApprovalRecord.from_row(row(doc)) if doc else None

    async def list(
        self,
        tenant_id: str,
        *,
        status: str | None = None,
        tool_name: str | None = None,
        run_id: str | None = None,
        requester: str | None = None,
        before_id: str | None = None,
        limit: int = 50,
    ) -> builtins.list[ApprovalRecord]:
        query: dict[str, Any] = {
            k: v
            for k, v in (("status", status), ("tool_name", tool_name), ("run_id", run_id))
            if v is not None
        }
        if requester is not None:
            query["requested_by.user_id"] = requester
        if before_id is not None:
            query["id"] = {"$lt": before_id}
        docs = await self._db.tenant(tenant_id).coll("approvals").find(query, sort=[("id", -1)], limit=limit)
        return [ApprovalRecord.from_row(r) for r in rows(docs)]

    async def resolve(
        self,
        tenant_id: str,
        approval_id: str,
        *,
        status: str,
        values: dict[str, Any],
        hook: TxHook | None = None,
    ) -> ApprovalRecord | None:
        """``pending -> status`` (conditional). ``hook`` runs in the same transaction."""

        async def work(tx: MongoTx) -> ApprovalRecord | None:
            doc = await tx.coll("approvals").find_one_and_update(
                {"id": approval_id, "status": "pending"},
                {"$set": {"status": status, "decided_at": utcnow(), **values}},
            )
            if doc is None:
                return None
            record = ApprovalRecord.from_row(row(doc))
            if hook is not None:
                await hook(tx, record)
            return record

        return await self._db.run_tx(tenant_id, work)

    @staticmethod
    async def pending_for_run(conn: MongoTx, run_id: str) -> int:
        return await conn.coll("approvals").count({"run_id": run_id, "status": "pending"})

    async def pending_ids_for_run(self, tenant_id: str, run_id: str) -> builtins.list[str]:
        docs = (
            await self._db.tenant(tenant_id)
            .coll("approvals")
            .find({"run_id": run_id, "status": "pending"}, projection={"id": 1})
        )
        return [d["id"] for d in docs]

    async def find_due(self, max_rows: int = 500) -> builtins.list[DueApproval]:
        docs = (
            await self._db.system()
            .coll("approvals")
            .find(
                {"status": "pending", "expires_at": {"$lte": utcnow()}},
                sort=[("expires_at", 1)],
                limit=max_rows,
                projection={"tenant_id": 1, "id": 1},
            )
        )
        return [DueApproval(d["tenant_id"], d["id"]) for d in docs]


class AuditStore:
    """Per-tenant hash chain. ``lock_head`` writes the head inside the transaction, so a concurrent
    appender for the same tenant hits a write conflict instead of reading the same ``seq``."""

    @staticmethod
    async def lock_head(conn: MongoTx, tenant_id: str) -> tuple[int, bytes]:
        head = await conn.coll("audit_heads").find_one_and_update(
            {"_id": tenant_id, "tenant_id": tenant_id},
            {"$inc": {"locks": 1}, "$setOnInsert": {"seq": 0, "hash": GENESIS}},
            upsert=True,
        )
        assert head is not None
        return int(head["seq"]), bytes(head["hash"])

    @staticmethod
    async def append(conn: MongoTx, values: dict[str, Any]) -> None:
        await conn.coll("audit_log").insert_one(values)
        matched = await conn.coll("audit_heads").update_one(
            {"tenant_id": values["tenant_id"], "seq": values["seq"] - 1},
            {"$set": {"seq": values["seq"], "hash": values["hash"]}},
        )
        if not matched:
            raise RuntimeError("audit head moved during append")

    def __init__(self, db: MongoDatabase) -> None:
        self._db = db

    async def list(
        self,
        tenant_id: str,
        *,
        action: str | None = None,
        target_type: str | None = None,
        target_id: str | None = None,
        actor_id: str | None = None,
        request_id: str | None = None,
        since: datetime | None = None,
        until: datetime | None = None,
        before_seq: int | None = None,
        after_seq: int | None = None,
        limit: int = 100,
    ) -> builtins.list[AuditRecord]:
        query: dict[str, Any] = {
            k: v
            for k, v in (
                ("action", action),
                ("target_type", target_type),
                ("target_id", target_id),
                ("request_id", request_id),
            )
            if v is not None
        }
        if actor_id is not None:
            query["actor.id"] = actor_id
        when: dict[str, Any] = {}
        if since is not None:
            when["$gte"] = since
        if until is not None:
            when["$lt"] = until
        if when:
            query["occurred_at"] = when
        seq: dict[str, Any] = {}
        if before_seq is not None:
            seq["$lt"] = before_seq
        if after_seq is not None:
            seq["$gt"] = after_seq
        if seq:
            query["seq"] = seq
        order = 1 if after_seq is not None else -1
        docs = (
            await self._db.tenant(tenant_id).coll("audit_log").find(query, sort=[("seq", order)], limit=limit)
        )
        return [AuditRecord.from_row(exact_time(r)) for r in rows(docs)]

    async def head(self, tenant_id: str) -> tuple[int, bytes] | None:
        doc = await self._db.tenant(tenant_id).coll("audit_heads").find_one({"tenant_id": tenant_id})
        return (int(doc["seq"]), bytes(doc["hash"])) if doc else None


class AuditExportStore:
    def __init__(self, db: MongoDatabase) -> None:
        self._db = db

    async def create(self, tenant_id: str, *, filters: dict[str, Any], created_by: str) -> AuditExportRecord:
        doc = (
            await self._db.tenant(tenant_id)
            .coll("audit_exports")
            .insert_one(
                {
                    "id": new_id("exp"),
                    "tenant_id": tenant_id,
                    "filters": filters,
                    "status": "queued",
                    "created_by": created_by,
                }
            )
        )
        return AuditExportRecord.from_row(row(doc))

    async def get(self, tenant_id: str, export_id: str) -> AuditExportRecord | None:
        doc = await self._db.tenant(tenant_id).coll("audit_exports").find_one({"id": export_id})
        return AuditExportRecord.from_row(row(doc)) if doc else None

    async def update(self, tenant_id: str, export_id: str, values: dict[str, Any]) -> None:
        await self._db.tenant(tenant_id).coll("audit_exports").update_one({"id": export_id}, {"$set": values})


class WebhookStore:
    def __init__(self, db: MongoDatabase) -> None:
        self._db = db

    async def count(self, tenant_id: str) -> int:
        return await self._db.tenant(tenant_id).coll("webhook_subscriptions").count()

    async def create(self, tenant_id: str, values: dict[str, Any]) -> WebhookSubscriptionRecord:
        doc = (
            await self._db.tenant(tenant_id)
            .coll("webhook_subscriptions")
            .insert_one({"id": new_id("whk"), "tenant_id": tenant_id, **values})
        )
        return WebhookSubscriptionRecord.from_row(row(doc))

    async def get(self, tenant_id: str, webhook_id: str) -> WebhookSubscriptionRecord | None:
        doc = await self._db.tenant(tenant_id).coll("webhook_subscriptions").find_one({"id": webhook_id})
        return WebhookSubscriptionRecord.from_row(row(doc)) if doc else None

    async def list(self, tenant_id: str) -> builtins.list[WebhookSubscriptionRecord]:
        docs = await self._db.tenant(tenant_id).coll("webhook_subscriptions").find({}, sort=[("id", -1)])
        return [WebhookSubscriptionRecord.from_row(r) for r in rows(docs)]

    async def update(
        self, tenant_id: str, webhook_id: str, values: dict[str, Any]
    ) -> WebhookSubscriptionRecord | None:
        doc = (
            await self._db.tenant(tenant_id)
            .coll("webhook_subscriptions")
            .find_one_and_update({"id": webhook_id}, {"$set": values})
        )
        return WebhookSubscriptionRecord.from_row(row(doc)) if doc else None

    async def delete(self, tenant_id: str, webhook_id: str) -> bool:
        return bool(
            await self._db.tenant(tenant_id).coll("webhook_subscriptions").delete_one({"id": webhook_id})
        )

    @staticmethod
    async def enabled_for_event(conn: MongoTx, event: str) -> builtins.list[WebhookSubscriptionRecord]:
        docs = await conn.coll("webhook_subscriptions").find({"enabled": True, "events": event})
        return [WebhookSubscriptionRecord.from_row(r) for r in rows(docs)]

    @staticmethod
    async def insert_deliveries(conn: MongoTx, values: Sequence[dict[str, Any]]) -> None:
        if values:
            await conn.coll("webhook_deliveries").insert_many(list(values))

    async def get_delivery(self, tenant_id: str, delivery_id: str) -> WebhookDeliveryRecord | None:
        doc = await self._db.tenant(tenant_id).coll("webhook_deliveries").find_one({"id": delivery_id})
        return WebhookDeliveryRecord.from_row(row(doc)) if doc else None

    async def list_deliveries(
        self, tenant_id: str, webhook_id: str, *, status: str | None = None, limit: int = 50
    ) -> builtins.list[WebhookDeliveryRecord]:
        query: dict[str, Any] = {"subscription_id": webhook_id}
        if status is not None:
            query["status"] = status
        docs = (
            await self._db.tenant(tenant_id)
            .coll("webhook_deliveries")
            .find(query, sort=[("id", -1)], limit=limit)
        )
        return [WebhookDeliveryRecord.from_row(r) for r in rows(docs)]

    async def transition_delivery(
        self,
        tenant_id: str,
        delivery_id: str,
        *,
        to: str,
        allowed_from: Sequence[str],
        values: dict[str, Any] | None = None,
    ) -> WebhookDeliveryRecord | None:
        doc = (
            await self._db.tenant(tenant_id)
            .coll("webhook_deliveries")
            .find_one_and_update(
                {"id": delivery_id, "status": {"$in": list(allowed_from)}},
                {"$set": {"status": to, **(values or {})}},
            )
        )
        return WebhookDeliveryRecord.from_row(row(doc)) if doc else None

    async def record_outcome(self, tenant_id: str, webhook_id: str, *, success: bool) -> int:
        """Reset or increment ``consecutive_failures``; returns the new value."""
        update = {"$set": {"consecutive_failures": 0}} if success else {"$inc": {"consecutive_failures": 1}}
        doc = (
            await self._db.tenant(tenant_id)
            .coll("webhook_subscriptions")
            .find_one_and_update({"id": webhook_id}, update)
        )
        return int((doc or {}).get("consecutive_failures") or 0)

    async def find_stale(self, older_than_s: int, max_rows: int = 1000) -> builtins.list[StaleDelivery]:
        docs = (
            await self._db.system()
            .coll("webhook_deliveries")
            .find(
                {"status": "pending", "created_at": {"$lt": utcnow() - timedelta(seconds=older_than_s)}},
                sort=[("created_at", 1)],
                limit=max_rows,
                projection={"tenant_id": 1, "id": 1},
            )
        )
        return [StaleDelivery(d["tenant_id"], d["id"]) for d in docs]
