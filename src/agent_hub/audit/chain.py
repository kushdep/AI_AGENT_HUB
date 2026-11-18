"""Canonical form and per-tenant hash chain (LLD 16 section 4.1)."""

from __future__ import annotations

import hashlib
from collections.abc import Iterable
from dataclasses import dataclass
from datetime import UTC, datetime
from typing import Any

from agent_hub.common.jsonutil import canonical_json
from agent_hub.store.records import AuditRecord

GENESIS = b"\x00" * 32
CHAINED_FIELDS = (
    "tenant_id",
    "seq",
    "occurred_at",
    "action",
    "actor",
    "target_type",
    "target_id",
    "outcome",
    "reason_code",
    "request_id",
    "run_id",
    "details",
)


def _timestamp(value: datetime) -> str:
    return value.astimezone(UTC).isoformat(timespec="microseconds")


def canonical(values: dict[str, Any]) -> bytes:
    body = {name: values.get(name) for name in CHAINED_FIELDS}
    body["occurred_at"] = _timestamp(values["occurred_at"])
    return canonical_json(body).encode()


def chain_hash(prev_hash: bytes, values: dict[str, Any]) -> bytes:
    return hashlib.sha256(prev_hash + canonical(values)).digest()


@dataclass(frozen=True)
class ChainBreak:
    seq: int
    reason: str  # "gap", "prev_hash", "hash"


@dataclass(frozen=True)
class ChainCheck:
    checked: int
    last_seq: int
    last_hash: bytes
    breaks: list[ChainBreak]

    @property
    def ok(self) -> bool:
        return not self.breaks


def verify_records(
    records: Iterable[AuditRecord], *, prev_seq: int = 0, prev_hash: bytes = GENESIS
) -> ChainCheck:
    """Recompute the chain over rows in ascending ``seq``; reports gaps (deleted rows) and altered rows."""
    breaks: list[ChainBreak] = []
    checked = 0
    for record in records:
        checked += 1
        if record.seq != prev_seq + 1:
            breaks.append(ChainBreak(record.seq, "gap"))
        elif record.prev_hash != prev_hash:
            breaks.append(ChainBreak(record.seq, "prev_hash"))
        if chain_hash(record.prev_hash, record.__dict__) != record.hash:
            breaks.append(ChainBreak(record.seq, "hash"))
        prev_seq, prev_hash = record.seq, record.hash
    return ChainCheck(checked=checked, last_seq=prev_seq, last_hash=prev_hash, breaks=breaks)
