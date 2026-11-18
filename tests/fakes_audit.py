"""In-memory audit chain: per-tenant head lock and append-only rows (stands in for Postgres)."""

from __future__ import annotations

import asyncio
from collections.abc import AsyncIterator
from contextlib import asynccontextmanager
from typing import Any

from agent_hub.audit.chain import GENESIS
from agent_hub.store.records import AuditRecord


class FakeChain:
    def __init__(self) -> None:
        self.heads: dict[str, tuple[int, bytes]] = {}
        self.rows: list[AuditRecord] = []
        self.locks: dict[str, asyncio.Lock] = {}
        self.fail_next = 0

    async def lock_head(self, conn: Any, tenant_id: str) -> tuple[int, bytes]:
        lock = self.locks.setdefault(tenant_id, asyncio.Lock())
        await lock.acquire()
        conn.append(lock)
        return self.heads.get(tenant_id, (0, GENESIS))

    async def append(self, conn: Any, values: dict[str, Any]) -> None:
        if self.fail_next:
            self.fail_next -= 1
            raise RuntimeError("db down")
        await asyncio.sleep(0)
        self.rows.append(AuditRecord(**values))
        self.heads[values["tenant_id"]] = (values["seq"], values["hash"])

    @asynccontextmanager
    async def session(self, tenant_id: str) -> AsyncIterator[list[asyncio.Lock]]:
        held: list[asyncio.Lock] = []
        try:
            yield held
        finally:
            for lock in held:
                lock.release()

    async def list(
        self,
        tenant_id: str,
        *,
        action: str | None = None,
        before_seq: int | None = None,
        after_seq: int | None = None,
        since: Any = None,
        until: Any = None,
        limit: int = 100,
        **_: Any,
    ) -> list[AuditRecord]:
        rows = [
            r
            for r in self.rows
            if r.tenant_id == tenant_id
            and (action is None or r.action == action)
            and (before_seq is None or r.seq < before_seq)
            and (after_seq is None or r.seq > after_seq)
            and (since is None or r.occurred_at >= since)
            and (until is None or r.occurred_at < until)
        ]
        return sorted(rows, key=lambda r: r.seq, reverse=after_seq is None)[:limit]

    async def head(self, tenant_id: str) -> tuple[int, bytes] | None:
        return self.heads.get(tenant_id)
