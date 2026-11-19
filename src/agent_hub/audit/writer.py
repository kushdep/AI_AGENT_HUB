"""Append-only audit writer with a per-tenant hash chain (LLD 16 sections 3 and 4.1)."""

from __future__ import annotations

import asyncio
import json
import time
from collections.abc import Callable
from contextlib import AbstractAsyncContextManager
from typing import Any, Protocol

from agent_hub.audit.chain import chain_hash
from agent_hub.audit.models import FORBIDDEN_DETAIL_KEYS, MAX_DETAILS_BYTES, PLATFORM_SCOPE, AuditEvent
from agent_hub.common.ids import new_id
from agent_hub.common.jsonutil import canonical_json, sha256_hex
from agent_hub.common.time import utcnow_ms
from agent_hub.observability import metrics
from agent_hub.observability.logging import get_logger
from agent_hub.store import txops

log = get_logger(__name__)

WRITE_ATTEMPTS = 3
RETRY_DELAY_S = 0.05


class ChainStore(Protocol):
    async def lock_head(self, conn: Any, tenant_id: str) -> tuple[int, bytes]: ...
    async def append(self, conn: Any, values: dict[str, Any]) -> None: ...


SessionFactory = Callable[[str], AbstractAsyncContextManager[Any]]


def _scrub(value: Any) -> Any:
    if isinstance(value, dict):
        return {k: _scrub(v) for k, v in value.items() if k not in FORBIDDEN_DETAIL_KEYS}
    if isinstance(value, list):
        return [_scrub(v) for v in value]
    return value


def clean_details(details: dict[str, Any]) -> dict[str, Any]:
    """Drop forbidden keys at any depth and cap the size; values are normalised to their JSON form."""
    scrubbed: dict[str, Any] = json.loads(canonical_json(_scrub(details)))
    encoded = canonical_json(scrubbed)
    if len(encoded.encode()) <= MAX_DETAILS_BYTES:
        return scrubbed
    return {"truncated": True, "details_sha256": sha256_hex(encoded)}


def scope(tenant_id: str | None) -> str:
    return tenant_id or PLATFORM_SCOPE


class _BackendChain:
    """Chain store: concurrent appenders are serialised by a write conflict on the tenant's chain head."""

    lock_head = staticmethod(txops.lock_audit_head)
    append = staticmethod(txops.append_audit)


class AuditWriter:
    """``record`` joins the caller's transaction; ``emit`` uses its own short transaction with retries."""

    def __init__(self, session: SessionFactory, store: ChainStore | None = None) -> None:
        self._session = session
        self._store: ChainStore = store or _BackendChain()

    async def record(self, conn: Any, tenant_id: str | None, event: AuditEvent) -> str:
        started = time.monotonic()
        tenant = scope(tenant_id)
        seq, prev_hash = await self._store.lock_head(conn, tenant)
        values: dict[str, Any] = {
            "id": new_id("aud"),
            "tenant_id": tenant,
            "seq": seq + 1,
            "occurred_at": utcnow_ms(),
            "action": event.action,
            "actor": json.loads(event.actor.model_dump_json()),
            "target_type": event.target_type,
            "target_id": event.target_id,
            "outcome": event.outcome,
            "reason_code": event.reason_code,
            "request_id": event.request_id,
            "run_id": event.run_id,
            "details": clean_details(event.details),
            "prev_hash": prev_hash,
        }
        values["hash"] = chain_hash(prev_hash, values)
        await self._store.append(conn, values)
        metrics.audit_writes_total.labels(event.action, event.outcome).inc()
        metrics.audit_write_seconds.observe(time.monotonic() - started)
        return str(values["id"])

    async def emit(self, tenant_id: str | None, event: AuditEvent) -> None:
        # A database that can retry whole transactions (MongoDB: write conflicts on the chain head are
        # the expected way concurrent appenders are serialised) gets the work as a retryable callback.
        run_tx = getattr(getattr(self._session, "__self__", None), "run_tx", None)
        for attempt in range(1, WRITE_ATTEMPTS + 1):
            try:
                if run_tx is not None:
                    await run_tx(scope(tenant_id), lambda conn: self.record(conn, tenant_id, event))
                else:
                    async with self._session(scope(tenant_id)) as conn:
                        await self.record(conn, tenant_id, event)
                return
            except Exception as exc:
                if attempt == WRITE_ATTEMPTS:
                    metrics.audit_write_failures_total.inc()
                    log.critical(
                        "audit_write_failed",
                        tenant_id=scope(tenant_id),
                        audit_event=event.model_dump(mode="json"),
                        error=type(exc).__name__,
                    )
                    return
                await asyncio.sleep(RETRY_DELAY_S * attempt)
