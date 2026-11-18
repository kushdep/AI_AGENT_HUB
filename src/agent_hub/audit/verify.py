"""Chain verification job and CLI (LLD 16 section 4.1)."""

from __future__ import annotations

from typing import Protocol

from agent_hub.audit.chain import GENESIS, ChainBreak, ChainCheck, verify_records
from agent_hub.observability import metrics
from agent_hub.observability.logging import get_logger
from agent_hub.store.records import AuditRecord

log = get_logger(__name__)
PAGE = 1000


class ChainSource(Protocol):
    async def list(
        self, tenant_id: str, *, after_seq: int | None = None, limit: int = 100
    ) -> list[AuditRecord]: ...
    async def head(self, tenant_id: str) -> tuple[int, bytes] | None: ...


async def verify_tenant(store: ChainSource, tenant_id: str, *, page: int = PAGE) -> ChainCheck:
    """Walk the whole chain in pages and compare the end with ``audit_heads``."""
    prev_seq, prev_hash = 0, GENESIS
    checked, breaks = 0, []
    while True:
        rows = await store.list(tenant_id, after_seq=prev_seq, limit=page)
        if not rows:
            break
        result = verify_records(rows, prev_seq=prev_seq, prev_hash=prev_hash)
        checked += result.checked
        breaks.extend(result.breaks)
        prev_seq, prev_hash = result.last_seq, result.last_hash
        if len(rows) < page:
            break
    head = await store.head(tenant_id)
    if head is not None and head != (prev_seq, prev_hash):
        breaks.append(ChainBreak(head[0], "head"))
    check = ChainCheck(checked=checked, last_seq=prev_seq, last_hash=prev_hash, breaks=breaks)
    if check.ok:
        # Daily head hashes go to the log pipeline until an external WORM anchor exists.
        log.info("audit_chain_verified", tenant_id=tenant_id, seq=prev_seq, head_hash=prev_hash.hex())
    else:
        metrics.audit_chain_verify_failures_total.inc(len(breaks))
        log.error(
            "audit_chain_broken",
            tenant_id=tenant_id,
            breaks=[{"seq": b.seq, "reason": b.reason} for b in breaks[:20]],
        )
    return check
