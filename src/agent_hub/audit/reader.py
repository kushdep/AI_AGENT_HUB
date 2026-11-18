"""Audit queries for tenant and platform admins (LLD 16 section 7)."""

from __future__ import annotations

from dataclasses import dataclass
from datetime import datetime, timedelta
from typing import Protocol

from agent_hub.common.errors import ValidationError
from agent_hub.common.time import utcnow
from agent_hub.store.records import AuditRecord

MAX_RANGE = timedelta(days=31)


class AuditQuery(Protocol):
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
    ) -> list[AuditRecord]: ...


@dataclass(frozen=True)
class AuditFilters:
    action: str | None = None
    target_type: str | None = None
    target_id: str | None = None
    actor_id: str | None = None
    request_id: str | None = None
    since: datetime | None = None
    until: datetime | None = None


def bounded_range(since: datetime | None, until: datetime | None) -> tuple[datetime, datetime]:
    """Default to the last 31 days; reject wider windows (``400 VALIDATION_ERROR``)."""
    end = until or utcnow()
    start = since or end - MAX_RANGE
    if start >= end:
        raise ValidationError("'from' must be before 'to'.")
    if end - start > MAX_RANGE:
        raise ValidationError("Audit queries are limited to 31 days per request.")
    return start, end


class AuditReader:
    def __init__(self, store: AuditQuery) -> None:
        self._store = store

    async def query(
        self, tenant_id: str, filters: AuditFilters, *, before_seq: int | None = None, limit: int = 100
    ) -> list[AuditRecord]:
        since, until = bounded_range(filters.since, filters.until)
        return await self._store.list(
            tenant_id,
            action=filters.action,
            target_type=filters.target_type,
            target_id=filters.target_id,
            actor_id=filters.actor_id,
            request_id=filters.request_id,
            since=since,
            until=until,
            before_seq=before_seq,
            limit=limit,
        )
