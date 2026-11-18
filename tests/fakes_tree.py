"""In-memory run-tree repository for graph/manager integration tests."""

from __future__ import annotations

import asyncio
from dataclasses import replace
from typing import Any

from agent_hub.common.errors import Conflict, InvalidStateTransition
from agent_hub.common.run_types import ACTIVE_STATUSES, TERMINAL_STATUSES
from agent_hub.common.specs import BoundsSpec
from agent_hub.common.time import utcnow


class FakeTree:
    def __init__(self, runs: Any) -> None:
        self.runs = runs
        self.lock = asyncio.Lock()

    async def children(self, tenant: str, parent: str) -> list[Any]:
        return [r for r in self.runs.rows.values() if r.tenant_id == tenant and r.parent_run_id == parent]

    async def spawn(self, tenant: str, parent_id: str, batch: list[Any], reserve: Any) -> list[Any]:
        async with self.lock:
            parent = await self.runs.get(tenant, parent_id)
            root = await self.runs.get(tenant, parent.root_run_id)
            children = await self.children(tenant, parent_id)
            old = {c.child_key: c for c in children}
            if all(v["child_key"] in old for v in batch):
                return [old[v["child_key"]] for v in batch]
            bounds = BoundsSpec.model_validate(root.tree_bounds)
            if parent.status != "running" or parent.cancel_requested_at or root.cancel_requested_at:
                raise InvalidStateTransition("parent not running")
            if parent.depth >= bounds.max_depth or len(batch) > bounds.max_fanout:
                raise Conflict("bounds")
            tokens = parent.budget_tokens - sum(c.budget_tokens for c in children)
            cost = parent.budget_cost_usd - sum(c.budget_cost_usd for c in children)
            for values in batch:
                values["budget_tokens"] = values["budget_tokens"] or max(256, tokens // (2 * len(batch)))
                values["budget_cost_usd"] = values["budget_cost_usd"] or cost / (2 * len(batch))
            if sum(v["budget_tokens"] for v in batch) > tokens:
                raise Conflict("budget")
            await reserve()
            return [
                await self.runs.insert(
                    dict(
                        v,
                        parent_run_id=parent_id,
                        root_run_id=root.id,
                        depth=parent.depth + 1,
                        tree_bounds=root.tree_bounds,
                        principal=parent.principal,
                        user_id=parent.user_id,
                        request_id=parent.request_id,
                        session_id=None,
                    )
                )
                for v in batch
            ]

    async def wait(self, tenant: str, id_: str, children: list[str], usage: dict, hook: Any = None) -> Any:
        return await self.runs.transition(
            tenant,
            id_,
            to="waiting_children",
            allowed_from=["running"],
            values={"pending_children": children, "worker_id": None, "usage": usage},
        )

    async def resume_ready(self, tenant: str, id_: str) -> Any:
        async with self.lock:
            parent = await self.runs.get(tenant, id_)
            if not parent or parent.status != "waiting_children":
                return None
            children = await self.children(tenant, id_)
            if any(c.status not in TERMINAL_STATUSES for c in children if c.id in parent.pending_children):
                return None
            return await self.runs.transition(
                tenant, id_, to="queued", allowed_from=["waiting_children"], values={"enqueued_at": utcnow()}
            )

    async def subtree(self, tenant: str, id_: str) -> list[Any]:
        run = await self.runs.get(tenant, id_)
        if not run:
            return []
        out = [run]
        for child in await self.children(tenant, id_):
            out += await self.subtree(tenant, child.id)
        return out

    async def cancel(self, tenant: str, id_: str) -> list[Any]:
        out = []
        for run in await self.subtree(tenant, id_):
            if run.status in ACTIVE_STATUSES:
                updated = replace(run, cancel_requested_at=utcnow())
                self.runs.rows[run.id] = updated
                out.append(updated)
        return out

    async def waiting(self) -> list[tuple[str, str]]:
        return [(r.tenant_id, r.id) for r in self.runs.rows.values() if r.status == "waiting_children"]
