"""Durable run-tree mutations, serialized by the root row (LLD 32)."""

from __future__ import annotations

from collections.abc import Awaitable, Callable
from typing import Any

from sqlalchemy import func, select, text, update

from agent_hub.common.errors import Conflict, InvalidStateTransition, NotFound
from agent_hub.common.run_types import ACTIVE_STATUSES, TERMINAL_STATUSES, add_usage, empty_usage
from agent_hub.common.specs import BoundsSpec
from agent_hub.common.time import utcnow
from agent_hub.store import tables as t
from agent_hub.store.db import Database
from agent_hub.store.records import RunRecord


class RunTreeStore:
    def __init__(self, db: Database) -> None:
        self._db = db

    async def spawn(
        self,
        tenant_id: str,
        parent_id: str,
        batch: list[dict[str, Any]],
        reserve: Callable[[], Awaitable[None]],
    ) -> list[RunRecord]:
        async with self._db.tenant_session(tenant_id) as conn:
            parent = (await conn.execute(select(t.runs).where(t.runs.c.id == parent_id))).first()
            if parent is None:
                raise NotFound("run", parent_id)
            root = (
                await conn.execute(select(t.runs).where(t.runs.c.id == parent.root_run_id).with_for_update())
            ).one()
            parent = (
                await conn.execute(select(t.runs).where(t.runs.c.id == parent_id).with_for_update())
            ).one()
            previous = (
                await conn.execute(
                    select(t.runs).where(
                        t.runs.c.parent_run_id == parent_id,
                        t.runs.c.child_key.in_([v["child_key"] for v in batch]),
                    )
                )
            ).all()
            if previous:
                if len(previous) != len(batch):
                    raise Conflict("Child batch key was reused with a different batch.")
                by_key = {r.child_key: r for r in previous}
                for values in batch:
                    old = by_key[values["child_key"]]
                    if old.agent_id != values["agent_id"] or dict(old.input) != values["input"]:
                        raise Conflict("Child batch key was reused with different input.")
                return [RunRecord.from_row(by_key[v["child_key"]]) for v in batch]
            if root.cancel_requested_at or parent.cancel_requested_at or parent.status != "running":
                raise InvalidStateTransition("Parent is not running or cancellation was requested.")
            if root.status not in ACTIVE_STATUSES:
                raise InvalidStateTransition("Root run is terminal.")
            bounds = BoundsSpec.model_validate(root.tree_bounds or {})
            if len(batch) > bounds.max_fanout or parent.depth >= bounds.max_depth:
                raise Conflict("Run tree fan-out or depth limit exceeded.")
            allocations = (
                await conn.execute(
                    select(
                        func.coalesce(func.sum(t.runs.c.budget_tokens), 0),
                        func.coalesce(func.sum(t.runs.c.budget_cost_usd), 0),
                    ).where(t.runs.c.parent_run_id == parent_id)
                )
            ).one()
            own = dict(parent.usage or {})
            used_tokens = int(own.get("input_tokens", 0)) + int(own.get("output_tokens", 0))
            remaining_tokens = parent.budget_tokens - int(allocations[0]) - used_tokens
            remaining_cost = (
                float(parent.budget_cost_usd) - float(allocations[1]) - float(own.get("cost_usd", 0))
            )
            explicit_tokens = sum(v["budget_tokens"] for v in batch)
            explicit_cost = sum(v["budget_cost_usd"] for v in batch)
            auto_tokens = sum(v["budget_tokens"] == 0 for v in batch)
            auto_cost = sum(v["budget_cost_usd"] == 0 for v in batch)
            for values in batch:
                if values["budget_tokens"] == 0:
                    values["budget_tokens"] = max(
                        256, (remaining_tokens - explicit_tokens) // (2 * auto_tokens)
                    )
                if values["budget_cost_usd"] == 0:
                    values["budget_cost_usd"] = max(
                        0.000001, (remaining_cost - explicit_cost) / (2 * auto_cost)
                    )
            if (
                sum(v["budget_tokens"] for v in batch) + allocations[0] + used_tokens > parent.budget_tokens
                or sum(v["budget_cost_usd"] for v in batch)
                + float(allocations[1])
                + float(own.get("cost_usd", 0))
                > float(parent.budget_cost_usd) + 1e-8
            ):
                raise Conflict("Child allocations exceed the parent's remaining budget.")
            await reserve()
            rows = []
            for values in batch:
                row = (
                    await conn.execute(
                        t.runs.insert()
                        .values(
                            **values,
                            parent_run_id=parent_id,
                            root_run_id=root.id,
                            depth=parent.depth + 1,
                            tree_bounds=dict(root.tree_bounds),
                            session_id=None,
                            principal=dict(parent.principal),
                            user_id=parent.user_id,
                            request_id=parent.request_id,
                        )
                        .returning(*t.runs.c)
                    )
                ).one()
                rows.append(RunRecord.from_row(row))
            return rows

    async def children(self, tenant_id: str, parent_id: str) -> list[RunRecord]:
        async with self._db.tenant_session(tenant_id) as conn:
            rows = (
                await conn.execute(
                    select(t.runs).where(t.runs.c.parent_run_id == parent_id).order_by(t.runs.c.child_key)
                )
            ).all()
        return [RunRecord.from_row(r) for r in rows]

    async def wait(
        self, tenant_id: str, run_id: str, children: list[str], usage: dict[str, Any], hook: Any = None
    ) -> RunRecord | None:
        async with self._db.tenant_session(tenant_id) as conn:
            parent = (await conn.execute(select(t.runs).where(t.runs.c.id == run_id))).one()
            await conn.execute(select(t.runs.c.id).where(t.runs.c.id == parent.root_run_id).with_for_update())
            known = set(
                (
                    await conn.execute(
                        select(t.runs.c.id).where(t.runs.c.parent_run_id == run_id, t.runs.c.id.in_(children))
                    )
                ).scalars()
            )
            if not children or known != set(children):
                raise Conflict("Pending children do not belong to this run.")
            row = (
                await conn.execute(
                    update(t.runs)
                    .where(
                        t.runs.c.id == run_id,
                        t.runs.c.status == "running",
                    )
                    .values(status="waiting_children", worker_id=None, pending_children=children, usage=usage)
                    .returning(*t.runs.c)
                )
            ).first()
            record = RunRecord.from_row(row) if row else None
            if record is not None and hook is not None:
                await hook(conn, record)
        return record

    async def resume_ready(self, tenant_id: str, parent_id: str) -> RunRecord | None:
        async with self._db.tenant_session(tenant_id) as conn:
            parent = (await conn.execute(select(t.runs).where(t.runs.c.id == parent_id))).first()
            if parent is None:
                return None
            await conn.execute(select(t.runs.c.id).where(t.runs.c.id == parent.root_run_id).with_for_update())
            parent = (await conn.execute(select(t.runs).where(t.runs.c.id == parent_id))).one()
            if parent.status != "waiting_children" or not parent.pending_children:
                return None
            active = (
                await conn.execute(
                    select(func.count())
                    .select_from(t.runs)
                    .where(
                        t.runs.c.parent_run_id == parent_id,
                        t.runs.c.id.in_(parent.pending_children),
                        t.runs.c.status.not_in([str(s) for s in TERMINAL_STATUSES]),
                    )
                )
            ).scalar_one()
            if active:
                return None
            row = (
                await conn.execute(
                    update(t.runs)
                    .where(
                        t.runs.c.id == parent_id,
                        t.runs.c.status == "waiting_children",
                    )
                    .values(status="queued", enqueued_at=utcnow(), available_at=utcnow())
                    .returning(*t.runs.c)
                )
            ).first()
        return RunRecord.from_row(row) if row else None

    async def subtree(self, tenant_id: str, run_id: str) -> list[RunRecord]:
        tree = select(t.runs).where(t.runs.c.id == run_id).cte("tree", recursive=True)
        tree = tree.union_all(select(t.runs).join(tree, t.runs.c.parent_run_id == tree.c.id))
        async with self._db.tenant_session(tenant_id) as conn:
            rows = (await conn.execute(select(tree))).all()
        return [RunRecord.from_row(r) for r in rows]

    async def cancel(self, tenant_id: str, run_id: str) -> list[RunRecord]:
        async with self._db.tenant_session(tenant_id) as conn:
            run = (await conn.execute(select(t.runs).where(t.runs.c.id == run_id))).one()
            await conn.execute(select(t.runs.c.id).where(t.runs.c.id == run.root_run_id).with_for_update())
            tree = select(t.runs.c.id).where(t.runs.c.id == run_id).cte("tree", recursive=True)
            tree = tree.union_all(select(t.runs.c.id).join(tree, t.runs.c.parent_run_id == tree.c.id))
            # Mark first to exclude any new spawn under this subtree, including running children.
            rows = (
                await conn.execute(
                    update(t.runs)
                    .where(
                        t.runs.c.id.in_(select(tree.c.id)),
                        t.runs.c.status.in_([str(s) for s in ACTIVE_STATUSES]),
                    )
                    .values(cancel_requested_at=utcnow())
                    .returning(*t.runs.c)
                )
            ).all()
        return [RunRecord.from_row(r) for r in rows]

    async def usage(self, tenant_id: str, run_id: str) -> dict[str, Any]:
        usage = empty_usage()
        for run in await self.subtree(tenant_id, run_id):
            usage = add_usage(usage, run.usage)
        return dict(usage)

    async def waiting(self, limit: int = 500) -> list[tuple[str, str]]:
        async with self._db.app_session() as conn:
            rows = (
                await conn.execute(
                    text("SELECT tenant_id,run_id FROM hub.hub_find_waiting_parents(:n)"), {"n": limit}
                )
            ).all()
        return [(r.tenant_id, r.run_id) for r in rows]
