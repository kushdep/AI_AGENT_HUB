"""Repositories for approvals, audit and webhooks (LLD 14, 16, 17; DDL in alembic 0002).

Methods taking ``conn`` run inside the caller's transaction, so an audited state change and its
audit row (or an outbox delivery) commit together.
"""

from __future__ import annotations

import builtins
from collections.abc import Awaitable, Callable, Sequence
from dataclasses import dataclass
from datetime import datetime
from typing import Any

from sqlalchemy import func, select, text, update
from sqlalchemy.dialects.postgresql import insert as pg_insert
from sqlalchemy.ext.asyncio import AsyncConnection

from agent_hub.common.ids import new_id
from agent_hub.store import tables as t
from agent_hub.store.db import Database
from agent_hub.store.records import (
    ApprovalRecord,
    AuditExportRecord,
    AuditRecord,
    ToolCallRecord,
    WebhookDeliveryRecord,
    WebhookSubscriptionRecord,
)

TxHook = Callable[[AsyncConnection, Any], Awaitable[None]]


@dataclass(frozen=True)
class DueApproval:
    tenant_id: str
    approval_id: str


class ApprovalStore:
    def __init__(self, db: Database) -> None:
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
        async with self._db.tenant_session(tenant_id) as conn:
            call_row = (
                await conn.execute(
                    pg_insert(t.tool_calls)
                    .values(**call_values)
                    .on_conflict_do_nothing(index_elements=["tenant_id", "idempotency_key"])
                    .returning(*t.tool_calls.c)
                )
            ).first()
            if call_row is None:
                call_row = (
                    await conn.execute(
                        select(t.tool_calls).where(
                            t.tool_calls.c.idempotency_key == call_values["idempotency_key"]
                        )
                    )
                ).one()
            call = ToolCallRecord.from_row(call_row)
            existing = (
                await conn.execute(select(t.approvals).where(t.approvals.c.tool_call_id == call.id))
            ).first()
            if existing is not None:
                return ApprovalRecord.from_row(existing), call, False
            approval_id = new_id("apr")
            row = (
                await conn.execute(
                    t.approvals.insert()
                    .values(id=approval_id, tenant_id=tenant_id, tool_call_id=call.id, **approval_values)
                    .returning(*t.approvals.c)
                )
            ).one()
            call_row = (
                await conn.execute(
                    update(t.tool_calls)
                    .where(t.tool_calls.c.id == call.id)
                    .values(approval_id=approval_id)
                    .returning(*t.tool_calls.c)
                )
            ).one()
            approval = ApprovalRecord.from_row(row)
            if hook is not None:
                await hook(conn, approval)
        return approval, ToolCallRecord.from_row(call_row), True

    async def get(self, tenant_id: str, approval_id: str) -> ApprovalRecord | None:
        async with self._db.tenant_session(tenant_id) as conn:
            row = (await conn.execute(select(t.approvals).where(t.approvals.c.id == approval_id))).first()
        return ApprovalRecord.from_row(row) if row else None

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
        stmt = select(t.approvals)
        for column, value in (
            (t.approvals.c.status, status),
            (t.approvals.c.tool_name, tool_name),
            (t.approvals.c.run_id, run_id),
        ):
            if value is not None:
                stmt = stmt.where(column == value)
        if requester is not None:
            stmt = stmt.where(t.approvals.c.requested_by["user_id"].astext == requester)
        if before_id is not None:
            stmt = stmt.where(t.approvals.c.id < before_id)
        async with self._db.tenant_session(tenant_id) as conn:
            rows = (await conn.execute(stmt.order_by(t.approvals.c.id.desc()).limit(limit))).all()
        return [ApprovalRecord.from_row(r) for r in rows]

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
        async with self._db.tenant_session(tenant_id) as conn:
            row = (
                await conn.execute(
                    update(t.approvals)
                    .where(t.approvals.c.id == approval_id, t.approvals.c.status == "pending")
                    .values(status=status, decided_at=func.now(), **values)
                    .returning(*t.approvals.c)
                )
            ).first()
            if row is None:
                return None
            record = ApprovalRecord.from_row(row)
            if hook is not None:
                await hook(conn, record)
        return record

    @staticmethod
    async def pending_for_run(conn: AsyncConnection, run_id: str) -> int:
        stmt = select(func.count()).where(t.approvals.c.run_id == run_id, t.approvals.c.status == "pending")
        return int((await conn.execute(stmt)).scalar_one())

    async def pending_ids_for_run(self, tenant_id: str, run_id: str) -> builtins.list[str]:
        async with self._db.tenant_session(tenant_id) as conn:
            rows = (
                await conn.execute(
                    select(t.approvals.c.id).where(
                        t.approvals.c.run_id == run_id, t.approvals.c.status == "pending"
                    )
                )
            ).all()
        return [r.id for r in rows]

    async def find_due(self, max_rows: int = 500) -> builtins.list[DueApproval]:
        async with self._db.app_session() as conn:
            rows = (
                await conn.execute(
                    text("SELECT tenant_id, approval_id FROM hub.hub_find_due_approvals(:max_rows)"),
                    {"max_rows": max_rows},
                )
            ).all()
        return [DueApproval(r.tenant_id, r.approval_id) for r in rows]


class AuditStore:
    @staticmethod
    async def lock_head(conn: AsyncConnection, tenant_id: str) -> tuple[int, bytes]:
        await conn.execute(
            pg_insert(t.audit_heads)
            .values(tenant_id=tenant_id, seq=0, hash=b"\x00" * 32)
            .on_conflict_do_nothing(index_elements=["tenant_id"])
        )
        row = (
            await conn.execute(
                select(t.audit_heads.c.seq, t.audit_heads.c.hash)
                .where(t.audit_heads.c.tenant_id == tenant_id)
                .with_for_update()
            )
        ).one()
        return int(row.seq), bytes(row.hash)

    @staticmethod
    async def append(conn: AsyncConnection, values: dict[str, Any]) -> None:
        await conn.execute(t.audit_log.insert().values(**values))
        await conn.execute(
            update(t.audit_heads)
            .where(t.audit_heads.c.tenant_id == values["tenant_id"])
            .values(seq=values["seq"], hash=values["hash"])
        )

    def __init__(self, db: Database) -> None:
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
        stmt = select(t.audit_log).where(t.audit_log.c.tenant_id == tenant_id)
        for column, value in (
            (t.audit_log.c.action, action),
            (t.audit_log.c.target_type, target_type),
            (t.audit_log.c.target_id, target_id),
            (t.audit_log.c.request_id, request_id),
        ):
            if value is not None:
                stmt = stmt.where(column == value)
        if actor_id is not None:
            stmt = stmt.where(t.audit_log.c.actor["id"].astext == actor_id)
        if since is not None:
            stmt = stmt.where(t.audit_log.c.occurred_at >= since)
        if until is not None:
            stmt = stmt.where(t.audit_log.c.occurred_at < until)
        if before_seq is not None:
            stmt = stmt.where(t.audit_log.c.seq < before_seq)
        if after_seq is not None:
            stmt = stmt.where(t.audit_log.c.seq > after_seq)
        order = t.audit_log.c.seq.asc() if after_seq is not None else t.audit_log.c.seq.desc()
        async with self._db.tenant_session(tenant_id) as conn:
            rows = (await conn.execute(stmt.order_by(order).limit(limit))).all()
        return [AuditRecord.from_row(r) for r in rows]

    async def head(self, tenant_id: str) -> tuple[int, bytes] | None:
        async with self._db.tenant_session(tenant_id) as conn:
            row = (
                await conn.execute(
                    select(t.audit_heads.c.seq, t.audit_heads.c.hash).where(
                        t.audit_heads.c.tenant_id == tenant_id
                    )
                )
            ).first()
        return (int(row.seq), bytes(row.hash)) if row else None


class AuditExportStore:
    def __init__(self, db: Database) -> None:
        self._db = db

    async def create(self, tenant_id: str, *, filters: dict[str, Any], created_by: str) -> AuditExportRecord:
        async with self._db.tenant_session(tenant_id) as conn:
            row = (
                await conn.execute(
                    t.audit_exports.insert()
                    .values(
                        id=new_id("exp"),
                        tenant_id=tenant_id,
                        filters=filters,
                        status="queued",
                        created_by=created_by,
                    )
                    .returning(*t.audit_exports.c)
                )
            ).one()
        return AuditExportRecord.from_row(row)

    async def get(self, tenant_id: str, export_id: str) -> AuditExportRecord | None:
        async with self._db.tenant_session(tenant_id) as conn:
            row = (
                await conn.execute(select(t.audit_exports).where(t.audit_exports.c.id == export_id))
            ).first()
        return AuditExportRecord.from_row(row) if row else None

    async def update(self, tenant_id: str, export_id: str, values: dict[str, Any]) -> None:
        async with self._db.tenant_session(tenant_id) as conn:
            await conn.execute(
                update(t.audit_exports).where(t.audit_exports.c.id == export_id).values(**values)
            )


@dataclass(frozen=True)
class StaleDelivery:
    tenant_id: str
    delivery_id: str


class WebhookStore:
    def __init__(self, db: Database) -> None:
        self._db = db

    async def count(self, tenant_id: str) -> int:
        async with self._db.tenant_session(tenant_id) as conn:
            return int(
                (await conn.execute(select(func.count()).select_from(t.webhook_subscriptions))).scalar_one()
            )

    async def create(self, tenant_id: str, values: dict[str, Any]) -> WebhookSubscriptionRecord:
        async with self._db.tenant_session(tenant_id) as conn:
            row = (
                await conn.execute(
                    t.webhook_subscriptions.insert()
                    .values(id=new_id("whk"), tenant_id=tenant_id, **values)
                    .returning(*t.webhook_subscriptions.c)
                )
            ).one()
        return WebhookSubscriptionRecord.from_row(row)

    async def get(self, tenant_id: str, webhook_id: str) -> WebhookSubscriptionRecord | None:
        async with self._db.tenant_session(tenant_id) as conn:
            row = (
                await conn.execute(
                    select(t.webhook_subscriptions).where(t.webhook_subscriptions.c.id == webhook_id)
                )
            ).first()
        return WebhookSubscriptionRecord.from_row(row) if row else None

    async def list(self, tenant_id: str) -> builtins.list[WebhookSubscriptionRecord]:
        async with self._db.tenant_session(tenant_id) as conn:
            rows = (
                await conn.execute(
                    select(t.webhook_subscriptions).order_by(t.webhook_subscriptions.c.id.desc())
                )
            ).all()
        return [WebhookSubscriptionRecord.from_row(r) for r in rows]

    async def update(
        self, tenant_id: str, webhook_id: str, values: dict[str, Any]
    ) -> WebhookSubscriptionRecord | None:
        async with self._db.tenant_session(tenant_id) as conn:
            row = (
                await conn.execute(
                    update(t.webhook_subscriptions)
                    .where(t.webhook_subscriptions.c.id == webhook_id)
                    .values(**values)
                    .returning(*t.webhook_subscriptions.c)
                )
            ).first()
        return WebhookSubscriptionRecord.from_row(row) if row else None

    async def delete(self, tenant_id: str, webhook_id: str) -> bool:
        async with self._db.tenant_session(tenant_id) as conn:
            result = await conn.execute(
                t.webhook_subscriptions.delete().where(t.webhook_subscriptions.c.id == webhook_id)
            )
        return bool(result.rowcount)

    @staticmethod
    async def enabled_for_event(
        conn: AsyncConnection, event: str
    ) -> builtins.list[WebhookSubscriptionRecord]:
        stmt = select(t.webhook_subscriptions).where(
            t.webhook_subscriptions.c.enabled.is_(True), t.webhook_subscriptions.c.events.any_() == event
        )
        return [WebhookSubscriptionRecord.from_row(r) for r in (await conn.execute(stmt)).all()]

    @staticmethod
    async def insert_deliveries(conn: AsyncConnection, rows: Sequence[dict[str, Any]]) -> None:
        if rows:
            await conn.execute(t.webhook_deliveries.insert().values(list(rows)))

    async def get_delivery(self, tenant_id: str, delivery_id: str) -> WebhookDeliveryRecord | None:
        async with self._db.tenant_session(tenant_id) as conn:
            row = (
                await conn.execute(
                    select(t.webhook_deliveries).where(t.webhook_deliveries.c.id == delivery_id)
                )
            ).first()
        return WebhookDeliveryRecord.from_row(row) if row else None

    async def list_deliveries(
        self, tenant_id: str, webhook_id: str, *, status: str | None = None, limit: int = 50
    ) -> builtins.list[WebhookDeliveryRecord]:
        stmt = select(t.webhook_deliveries).where(t.webhook_deliveries.c.subscription_id == webhook_id)
        if status is not None:
            stmt = stmt.where(t.webhook_deliveries.c.status == status)
        async with self._db.tenant_session(tenant_id) as conn:
            rows = (await conn.execute(stmt.order_by(t.webhook_deliveries.c.id.desc()).limit(limit))).all()
        return [WebhookDeliveryRecord.from_row(r) for r in rows]

    async def transition_delivery(
        self,
        tenant_id: str,
        delivery_id: str,
        *,
        to: str,
        allowed_from: Sequence[str],
        values: dict[str, Any] | None = None,
    ) -> WebhookDeliveryRecord | None:
        async with self._db.tenant_session(tenant_id) as conn:
            row = (
                await conn.execute(
                    update(t.webhook_deliveries)
                    .where(
                        t.webhook_deliveries.c.id == delivery_id,
                        t.webhook_deliveries.c.status.in_(list(allowed_from)),
                    )
                    .values(status=to, **(values or {}))
                    .returning(*t.webhook_deliveries.c)
                )
            ).first()
        return WebhookDeliveryRecord.from_row(row) if row else None

    async def record_outcome(self, tenant_id: str, webhook_id: str, *, success: bool) -> int:
        """Reset or increment ``consecutive_failures``; returns the new value."""
        column = t.webhook_subscriptions.c.consecutive_failures
        async with self._db.tenant_session(tenant_id) as conn:
            value = (
                await conn.execute(
                    update(t.webhook_subscriptions)
                    .where(t.webhook_subscriptions.c.id == webhook_id)
                    .values(consecutive_failures=0 if success else column + 1)
                    .returning(column)
                )
            ).scalar_one_or_none()
        return int(value or 0)

    async def find_stale(self, older_than_s: int, max_rows: int = 1000) -> builtins.list[StaleDelivery]:
        async with self._db.app_session() as conn:
            rows = (
                await conn.execute(
                    text(
                        "SELECT tenant_id, delivery_id FROM hub.hub_find_stale_webhook_deliveries("
                        "make_interval(secs => :secs), :max_rows)"
                    ),
                    {"secs": older_than_s, "max_rows": max_rows},
                )
            ).all()
        return [StaleDelivery(r.tenant_id, r.delivery_id) for r in rows]
