"""MongoDB version of ``agent_hub.store.run_tree``.

Postgres serialises tree mutations with ``SELECT ... FOR UPDATE`` on the root run. Here every mutation
runs in a transaction that first *writes* the root document (``tree_lock`` counter); a concurrent
transaction touching the same root hits a write conflict and is retried by ``run_tx``, which gives the
same one-writer-per-tree guarantee.
"""

from __future__ import annotations

from collections.abc import Awaitable, Callable
from typing import Any

from agent_hub.common.errors import Conflict, InvalidStateTransition, NotFound
from agent_hub.common.run_types import ACTIVE_STATUSES, TERMINAL_STATUSES, add_usage, empty_usage
from agent_hub.common.specs import BoundsSpec
from agent_hub.common.time import utcnow
from agent_hub.store.mongo.db import MongoDatabase, MongoTx, row, rows
from agent_hub.store.mongo.repositories import RunStore, children_allocation
from agent_hub.store.records import RunRecord


async def lock_root(tx: MongoTx, root_id: str) -> dict[str, Any]:
    root = await tx.coll("runs").find_one_and_update({"id": root_id}, {"$inc": {"tree_lock": 1}})
    if root is None:
        raise NotFound("run", root_id)
    return root


async def subtree_ids(tx: MongoTx, run_id: str, root_id: str) -> list[str]:
    """Descendants of ``run_id`` (inclusive) using the tree's ``root_run_id`` index; depth is bounded."""
    members = await tx.coll("runs").find(
        {"$or": [{"root_run_id": root_id}, {"id": root_id}]}, projection={"id": 1, "parent_run_id": 1}
    )
    children: dict[str, list[str]] = {}
    for member in members:
        if member.get("parent_run_id"):
            children.setdefault(member["parent_run_id"], []).append(member["id"])
    found, stack = [], [run_id]
    while stack:
        current = stack.pop()
        found.append(current)
        stack.extend(children.get(current, []))
    return found


class RunTreeStore:
    def __init__(self, db: MongoDatabase) -> None:
        self._db = db

    async def spawn(
        self,
        tenant_id: str,
        parent_id: str,
        batch: list[dict[str, Any]],
        reserve: Callable[[], Awaitable[None]],
    ) -> list[RunRecord]:
        reserved = False

        async def work(tx: MongoTx) -> list[RunRecord]:
            nonlocal reserved
            runs = tx.coll("runs")
            parent = await runs.find_one({"id": parent_id})
            if parent is None:
                raise NotFound("run", parent_id)
            root = await lock_root(tx, parent["root_run_id"] or parent["id"])
            parent = await runs.find_one({"id": parent_id})
            assert parent is not None
            previous = await runs.find(
                {"parent_run_id": parent_id, "child_key": {"$in": [v["child_key"] for v in batch]}}
            )
            if previous:
                if len(previous) != len(batch):
                    raise Conflict("Child batch key was reused with a different batch.")
                by_key = {r["child_key"]: r for r in previous}
                for values in batch:
                    old = by_key[values["child_key"]]
                    if old["agent_id"] != values["agent_id"] or dict(old["input"]) != values["input"]:
                        raise Conflict("Child batch key was reused with different input.")
                return [RunRecord.from_row(row(by_key[v["child_key"]])) for v in batch]
            if (
                root.get("cancel_requested_at")
                or parent.get("cancel_requested_at")
                or parent["status"] != "running"
            ):
                raise InvalidStateTransition("Parent is not running or cancellation was requested.")
            if root["status"] not in [str(s) for s in ACTIVE_STATUSES]:
                raise InvalidStateTransition("Root run is terminal.")
            bounds = BoundsSpec.model_validate(root.get("tree_bounds") or {})
            if len(batch) > bounds.max_fanout or parent["depth"] >= bounds.max_depth:
                raise Conflict("Run tree fan-out or depth limit exceeded.")
            allocated_tokens, allocated_cost = await children_allocation(tx, parent_id)
            own = dict(parent.get("usage") or {})
            used_tokens = int(own.get("input_tokens", 0)) + int(own.get("output_tokens", 0))
            remaining_tokens = parent["budget_tokens"] - allocated_tokens - used_tokens
            remaining_cost = float(parent["budget_cost_usd"]) - allocated_cost - float(own.get("cost_usd", 0))
            planned = [dict(v) for v in batch]
            explicit_tokens = sum(v["budget_tokens"] for v in planned)
            explicit_cost = sum(v["budget_cost_usd"] for v in planned)
            auto_tokens = sum(v["budget_tokens"] == 0 for v in planned)
            auto_cost = sum(v["budget_cost_usd"] == 0 for v in planned)
            for values in planned:
                if values["budget_tokens"] == 0:
                    values["budget_tokens"] = max(
                        256, (remaining_tokens - explicit_tokens) // (2 * auto_tokens)
                    )
                if values["budget_cost_usd"] == 0:
                    values["budget_cost_usd"] = max(
                        0.000001, (remaining_cost - explicit_cost) / (2 * auto_cost)
                    )
            if (
                sum(v["budget_tokens"] for v in planned) + allocated_tokens + used_tokens
                > parent["budget_tokens"]
                or sum(v["budget_cost_usd"] for v in planned) + allocated_cost + float(own.get("cost_usd", 0))
                > float(parent["budget_cost_usd"]) + 1e-8
            ):
                raise Conflict("Child allocations exceed the parent's remaining budget.")
            if not reserved:
                await reserve()
                reserved = True
            created = []
            for values in planned:
                doc = await runs.insert_one(
                    {
                        **values,
                        "parent_run_id": parent_id,
                        "root_run_id": root["id"],
                        "depth": parent["depth"] + 1,
                        "tree_bounds": dict(root.get("tree_bounds") or {}),
                        "session_id": None,
                        "principal": dict(parent["principal"]),
                        "user_id": parent["user_id"],
                        "request_id": parent.get("request_id"),
                    }
                )
                created.append(RunRecord.from_row(row(doc)))
            for values, planned_values in zip(batch, planned, strict=True):
                values.update(
                    budget_tokens=planned_values["budget_tokens"],
                    budget_cost_usd=planned_values["budget_cost_usd"],
                )
            return created

        return await self._db.run_tx(tenant_id, work)

    async def children(self, tenant_id: str, parent_id: str) -> list[RunRecord]:
        docs = (
            await self._db.tenant(tenant_id)
            .coll("runs")
            .find({"parent_run_id": parent_id}, sort=[("child_key", 1)])
        )
        return [RunRecord.from_row(r) for r in rows(docs)]

    async def wait(
        self, tenant_id: str, run_id: str, children: list[str], usage: dict[str, Any], hook: Any = None
    ) -> RunRecord | None:
        async def work(tx: MongoTx) -> RunRecord | None:
            runs = tx.coll("runs")
            parent = await runs.find_one({"id": run_id})
            if parent is None:
                raise NotFound("run", run_id)
            await lock_root(tx, parent["root_run_id"] or parent["id"])
            known = {
                d["id"]
                for d in await runs.find(
                    {"parent_run_id": run_id, "id": {"$in": children}}, projection={"id": 1}
                )
            }
            if not children or known != set(children):
                raise Conflict("Pending children do not belong to this run.")
            doc = await runs.find_one_and_update(
                {"id": run_id, "status": "running"},
                RunStore._status_update(
                    "waiting_children", {"worker_id": None, "pending_children": children, "usage": usage}
                ),
            )
            record = RunRecord.from_row(row(doc)) if doc else None
            if record is not None and hook is not None:
                await hook(tx, record)
            return record

        return await self._db.run_tx(tenant_id, work)

    async def resume_ready(self, tenant_id: str, parent_id: str) -> RunRecord | None:
        async def work(tx: MongoTx) -> RunRecord | None:
            runs = tx.coll("runs")
            parent = await runs.find_one({"id": parent_id})
            if parent is None:
                return None
            await lock_root(tx, parent["root_run_id"] or parent["id"])
            parent = await runs.find_one({"id": parent_id})
            if parent is None or parent["status"] != "waiting_children" or not parent.get("pending_children"):
                return None
            active = await runs.count(
                {
                    "parent_run_id": parent_id,
                    "id": {"$in": list(parent["pending_children"])},
                    "status": {"$nin": [str(s) for s in TERMINAL_STATUSES]},
                }
            )
            if active:
                return None
            now = utcnow()
            doc = await runs.find_one_and_update(
                {"id": parent_id, "status": "waiting_children"},
                RunStore._status_update("queued", {"enqueued_at": now, "available_at": now}),
            )
            return RunRecord.from_row(row(doc)) if doc else None

        return await self._db.run_tx(tenant_id, work)

    async def subtree(self, tenant_id: str, run_id: str) -> list[RunRecord]:
        tx = self._db.tenant(tenant_id)
        run = await tx.coll("runs").find_one({"id": run_id})
        if run is None:
            return []
        ids = await subtree_ids(tx, run_id, run["root_run_id"] or run["id"])
        docs = await tx.coll("runs").find({"id": {"$in": ids}})
        return [RunRecord.from_row(r) for r in rows(docs)]

    async def cancel(self, tenant_id: str, run_id: str) -> list[RunRecord]:
        async def work(tx: MongoTx) -> list[RunRecord]:
            runs = tx.coll("runs")
            run = await runs.find_one({"id": run_id})
            if run is None:
                raise NotFound("run", run_id)
            root_id = run["root_run_id"] or run["id"]
            await lock_root(tx, root_id)
            ids = await subtree_ids(tx, run_id, root_id)
            query = {"id": {"$in": ids}, "status": {"$in": [str(s) for s in ACTIVE_STATUSES]}}
            targets = [d["id"] for d in await runs.find(query, projection={"id": 1})]
            if not targets:
                return []
            await runs.update_many({"id": {"$in": targets}}, {"$set": {"cancel_requested_at": utcnow()}})
            return [RunRecord.from_row(r) for r in rows(await runs.find({"id": {"$in": targets}}))]

        return await self._db.run_tx(tenant_id, work)

    async def usage(self, tenant_id: str, run_id: str) -> dict[str, Any]:
        usage = empty_usage()
        for run in await self.subtree(tenant_id, run_id):
            usage = add_usage(usage, run.usage)
        return dict(usage)

    async def waiting(self, limit: int = 500) -> list[tuple[str, str]]:
        """Parents in ``waiting_children`` whose pending children are all terminal (cross-tenant)."""
        runs = self._db.system().coll("runs")
        parents = await runs.find(
            {"status": "waiting_children", "pending_children.0": {"$exists": True}}, sort=[("updated_at", 1)]
        )
        ready: list[tuple[str, str]] = []
        terminal = [str(s) for s in TERMINAL_STATUSES]
        for parent in parents:
            active = await runs.count(
                {
                    "tenant_id": parent["tenant_id"],
                    "parent_run_id": parent["id"],
                    "id": {"$in": list(parent["pending_children"])},
                    "status": {"$nin": terminal},
                }
            )
            if not active:
                ready.append((parent["tenant_id"], parent["id"]))
                if len(ready) >= limit:
                    break
        return ready
