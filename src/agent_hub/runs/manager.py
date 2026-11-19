"""Run Manager: the only code that changes ``runs.status`` (LLD 03).

Ordering rule: commit to the database first, then publish to Redis (LLD 00 section 11). A crash between
the two is repaired by the maintenance sweep that re-enqueues stale ``queued`` runs.
"""

from __future__ import annotations

import contextlib
import random
from dataclasses import dataclass, replace
from datetime import timedelta
from typing import Any, Literal, Protocol

from agent_hub.common.errors import (
    Conflict,
    IdempotencyKeyReused,
    InvalidStateTransition,
    NotFound,
    RateLimited,
)
from agent_hub.common.ids import new_id
from agent_hub.common.run_types import RunMode, RunStatus, add_usage, empty_usage
from agent_hub.common.specs import AgentSpec, BoundsSpec, TenantSettings
from agent_hub.common.time import now_ms, utcnow
from agent_hub.events.envelope import EventType
from agent_hub.events.publisher import EventPublisher
from agent_hub.identity.principal import Principal
from agent_hub.observability.logging import get_logger
from agent_hub.observability.metrics import (
    admission_rejected_total,
    run_duration_seconds,
    run_queue_wait_seconds,
    runs_created_total,
    runs_deferred_total,
    runs_finished_total,
    runs_recovered_total,
)
from agent_hub.observability.tracing import inject_trace
from agent_hub.runs.models import Claimed, ClaimResult, Deferred, Duplicate, NotRunnable, RunError, RunMessage
from agent_hub.runs.queue import RunQueue
from agent_hub.store.records import EnabledAgent, RunRecord, SessionRecord
from agent_hub.store.repositories import ActiveRunExists, IdempotencyKeyTaken
from agent_hub.store.run_tree import RunTreeStore
from agent_hub.webhooks.outbox import RunTerminalHook, WebhookOutbox

log = get_logger(__name__)

DEFER_BASE_MS = 500
DEFER_MAX_MS = 10_000


def root_bounds(agent: EnabledAgent, settings: TenantSettings) -> BoundsSpec:
    requested = AgentSpec.parse(agent.spec).spec.bounds or settings.bounds
    return BoundsSpec.model_validate(
        {
            name: min(getattr(requested, name), getattr(settings.bounds, name))
            for name in BoundsSpec.model_fields
        }
    )


class RunRepo(Protocol):
    async def insert(self, values: dict[str, Any]) -> RunRecord: ...
    async def get(self, tenant_id: str, run_id: str) -> RunRecord | None: ...
    async def get_by_idempotency(self, tenant_id: str, key: str) -> RunRecord | None: ...
    async def active_for_session(self, tenant_id: str, session_id: str) -> RunRecord | None: ...
    async def transition(
        self,
        tenant_id: str,
        run_id: str,
        *,
        to: str,
        allowed_from: Any,
        values: dict[str, Any],
        hook: Any = None,
    ) -> RunRecord | None: ...
    async def claim(self, tenant_id: str, run_id: str, worker_id: str) -> RunRecord | None: ...
    async def touch_enqueued(self, tenant_id: str, run_id: str) -> None: ...
    async def update_fields(
        self, tenant_id: str, run_id: str, values: dict[str, Any], *, only_status: Any = None
    ) -> RunRecord | None: ...
    async def allowance(self, tenant_id: str, run_id: str) -> tuple[int, float]: ...
    async def add_usage(self, tenant_id: str, run_id: str, usage: dict[str, Any]) -> RunRecord | None: ...
    async def bump_event_seq(self, tenant_id: str, run_id: str, seq: int) -> None: ...


class SessionRepo(Protocol):
    async def get(self, tenant_id: str, session_id: str) -> SessionRecord | None: ...
    async def touch(self, tenant_id: str, session_id: str) -> None: ...


class AgentRepo(Protocol):
    async def get_enabled(self, tenant_id: str, agent_id: str) -> EnabledAgent | None: ...
    async def list_enabled(self, tenant_id: str) -> list[EnabledAgent]: ...


class SettingsProvider(Protocol):
    async def get(self, tenant_id: str) -> TenantSettings: ...


@dataclass(frozen=True)
class CreateResult:
    run: RunRecord
    replayed: bool


@dataclass(frozen=True)
class CancelResult:
    run: RunRecord
    cancel_requested: bool


RecoveryAction = Literal["claim", "skip", "ack"]


def defer_delay_ms(deferrals: int) -> int:
    base = min(DEFER_BASE_MS * (2**deferrals), DEFER_MAX_MS)
    return int(base * random.uniform(0.8, 1.2))  # noqa: S311 - jitter, not security


class RunManager:
    def __init__(
        self,
        runs: RunRepo,
        sessions: SessionRepo,
        agents: AgentRepo,
        settings: SettingsProvider,
        queue: RunQueue,
        events: EventPublisher,
        *,
        max_attempts: int = 3,
        webhook_outbox: WebhookOutbox | None = None,
        tree: RunTreeStore | None = None,
    ) -> None:
        self._runs = runs
        self._sessions = sessions
        self._agents = agents
        self._settings = settings
        self._queue = queue
        self._events = events
        self._max_attempts = max_attempts
        self._webhook_outbox = webhook_outbox
        self._tree = tree

    # ------------------------------------------------------------------ api side
    async def get_owned(self, p: Principal, run_id: str) -> RunRecord:
        """Other users' runs return 404, not 403, to avoid disclosing existence."""
        run = await self._runs.get(p.tenant_id, run_id)
        if run is None or (not p.is_admin and run.user_id != p.user_id):
            raise NotFound("run", run_id)
        return run

    async def create_run(
        self,
        p: Principal,
        *,
        agent_id: str | None,
        session_id: str | None,
        input: dict[str, Any],
        mode: RunMode,
        metadata: dict[str, str],
        idempotency_key: str | None,
        request_hash: str | None,
    ) -> CreateResult:
        if idempotency_key:
            existing = await self._runs.get_by_idempotency(p.tenant_id, idempotency_key)
            if existing is not None:
                return self._replay(existing, request_hash)

        session: SessionRecord | None = None
        if session_id is not None:
            session = await self._sessions.get(p.tenant_id, session_id)
            if session is None or (not p.is_admin and session.user_id != p.user_id):
                raise NotFound("session", session_id)
            if session.status != "active":
                raise InvalidStateTransition("Session is archived.")
            agent_id = session.agent_id
            active = await self._runs.active_for_session(p.tenant_id, session_id)
            if active is not None:
                raise Conflict(
                    "An active run already exists in this session.", details={"active_run_id": active.id}
                )
        if agent_id is None:
            raise NotFound("agent")
        agent = await self._agents.get_enabled(p.tenant_id, agent_id)
        if agent is None:
            raise NotFound("agent", agent_id)

        settings = await self._settings.get(p.tenant_id)
        run_id = new_id("run")
        admission = await self._queue.admit(
            p.tenant_id,
            run_id,
            max_per_min=settings.max_runs_per_minute,
            max_inflight=settings.max_concurrent_runs + settings.max_queued_runs,
        )
        if not admission.admitted:
            admission_rejected_total.labels(tenant_id=p.tenant_id, reason=admission.reason).inc()
            raise RateLimited(
                "Tenant run rate limit reached."
                if admission.reason == "rate"
                else "Tenant run queue is full.",
                retry_after_s=admission.retry_after_s,
                details={"reason": admission.reason},
            )

        values = {
            "id": run_id,
            "root_run_id": run_id,
            "tree_bounds": root_bounds(agent, settings).model_dump(),
            "budget_tokens": root_bounds(agent, settings).max_tokens,
            "budget_cost_usd": root_bounds(agent, settings).max_cost_usd,
            "tenant_id": p.tenant_id,
            "session_id": session_id,
            "agent_id": agent.agent.id,
            "agent_version": agent.version,
            "user_id": p.user_id,
            "principal": p.snapshot(),
            "request_id": p.request_id,
            "mode": mode.value,
            "status": RunStatus.QUEUED.value,
            "priority": "normal",
            "input": input,
            "usage": empty_usage(),
            "metadata": metadata,
            "labels": {},
            "idempotency_key": idempotency_key,
            "request_hash": request_hash,
            "attempt": 1,
            "max_attempts": self._max_attempts,
            "last_event_seq": 0,
        }
        try:
            run = await self._runs.insert(values)
        except ActiveRunExists as exc:
            await self._queue.remove_inflight(p.tenant_id, run_id)
            raise Conflict(
                "An active run already exists in this session.", details={"active_run_id": exc.active_run_id}
            ) from exc
        except IdempotencyKeyTaken:
            await self._queue.remove_inflight(p.tenant_id, run_id)
            existing = await self._runs.get_by_idempotency(p.tenant_id, idempotency_key or "")
            if existing is None:
                raise
            return self._replay(existing, request_hash)
        except Exception:
            await self._queue.remove_inflight(p.tenant_id, run_id)
            raise

        runs_created_total.labels(tenant_id=p.tenant_id, mode=mode.value).inc()
        try:
            seq = await self._events.publish(
                p.tenant_id, run.id, EventType.RUN_QUEUED, {"mode": mode.value, "attempt": 1}
            )
            await self._queue.enqueue(self._message(run))
            run = replace(run, last_event_seq=seq)
            await self._runs.bump_event_seq(p.tenant_id, run.id, seq)
        except Exception:
            # The row is committed; the orphan sweep re-enqueues it within about 60 s.
            log.warning("run_enqueue_failed", run_id=run.id, tenant_id=p.tenant_id, exc_info=True)
        if session_id is not None:
            await self._sessions.touch(p.tenant_id, session_id)
        log.info(
            "run_transition",
            run_id=run.id,
            tenant_id=p.tenant_id,
            **{"from": None, "to": "queued"},
            attempt=1,
        )
        return CreateResult(run=run, replayed=False)

    async def create_job(
        self,
        p: Principal,
        *,
        agent_id: str,
        session_id: str | None,
        input: dict[str, Any],
        labels: dict[str, str],
        priority: Literal["normal", "low"],
        deadline_s: int | None,
        metadata: dict[str, str],
        idempotency_key: str | None,
        request_hash: str | None,
    ) -> CreateResult:
        settings = await self._settings.get(p.tenant_id)
        if priority == "low":
            running = await self._queue.running_count(p.tenant_id)
            if running >= settings.max_concurrent_runs // 2:
                raise RateLimited(
                    "Low-priority jobs are deferred while the tenant is busy.",
                    retry_after_s=30,
                    details={"reason": "low_priority_backpressure"},
                )
        cap = min(deadline_s or settings.max_run_duration_s, settings.max_job_duration_s)
        if idempotency_key:
            existing = await self._runs.get_by_idempotency(p.tenant_id, idempotency_key)
            if existing is not None:
                return self._replay(existing, request_hash)
        if session_id is not None:
            session = await self._sessions.get(p.tenant_id, session_id)
            if session is None or (not p.is_admin and session.user_id != p.user_id):
                raise NotFound("session", session_id)
            if session.status != "active":
                raise InvalidStateTransition("Session is archived.")
            agent_id = session.agent_id
        agent = await self._agents.get_enabled(p.tenant_id, agent_id)
        if agent is None:
            raise NotFound("agent", agent_id)

        run_id = new_id("run")
        admission = await self._queue.admit(
            p.tenant_id,
            run_id,
            max_per_min=settings.max_runs_per_minute,
            max_inflight=settings.max_concurrent_runs + settings.max_queued_runs,
        )
        if not admission.admitted:
            admission_rejected_total.labels(tenant_id=p.tenant_id, reason=admission.reason).inc()
            raise RateLimited(
                "Tenant run rate limit reached."
                if admission.reason == "rate"
                else "Tenant run queue is full.",
                retry_after_s=admission.retry_after_s,
                details={"reason": admission.reason},
            )

        values = {
            "id": run_id,
            "root_run_id": run_id,
            "tree_bounds": root_bounds(agent, settings).model_dump(),
            "budget_tokens": root_bounds(agent, settings).max_tokens,
            "budget_cost_usd": root_bounds(agent, settings).max_cost_usd,
            "tenant_id": p.tenant_id,
            "session_id": session_id,
            "agent_id": agent.agent.id,
            "agent_version": agent.version,
            "user_id": p.user_id,
            "principal": p.snapshot(),
            "request_id": p.request_id,
            "mode": RunMode.ASYNC.value,
            "status": RunStatus.QUEUED.value,
            "priority": priority,
            "input": input,
            "usage": empty_usage(),
            "metadata": metadata,
            "labels": labels,
            "deadline_s": cap,
            "idempotency_key": idempotency_key,
            "request_hash": request_hash,
            "attempt": 1,
            "max_attempts": self._max_attempts,
            "last_event_seq": 0,
        }
        try:
            run = await self._runs.insert(values)
        except IdempotencyKeyTaken:
            await self._queue.remove_inflight(p.tenant_id, run_id)
            existing = await self._runs.get_by_idempotency(p.tenant_id, idempotency_key or "")
            if existing is None:
                raise
            return self._replay(existing, request_hash)
        except Exception:
            await self._queue.remove_inflight(p.tenant_id, run_id)
            raise

        runs_created_total.labels(tenant_id=p.tenant_id, mode=RunMode.ASYNC.value).inc()
        try:
            seq = await self._events.publish(
                p.tenant_id, run.id, EventType.RUN_QUEUED, {"mode": RunMode.ASYNC.value, "attempt": 1}
            )
            await self._queue.enqueue(self._message(run))
            run = replace(run, last_event_seq=seq)
            await self._runs.bump_event_seq(p.tenant_id, run.id, seq)
        except Exception:
            log.warning("run_enqueue_failed", run_id=run.id, tenant_id=p.tenant_id, exc_info=True)
        if session_id is not None:
            await self._sessions.touch(p.tenant_id, session_id)
        return CreateResult(run=run, replayed=False)

    @staticmethod
    def _replay(existing: RunRecord, request_hash: str | None) -> CreateResult:
        if existing.request_hash and request_hash and existing.request_hash != request_hash:
            raise IdempotencyKeyReused("Idempotency-Key was used with a different request body.")
        return CreateResult(run=existing, replayed=True)

    def _message(
        self, run: RunRecord, *, kind: Literal["start", "resume"] = "start", deferrals: int = 0
    ) -> RunMessage:
        fields: dict[str, str] = {}
        inject_trace(fields)
        return RunMessage(
            run_id=run.id,
            tenant_id=run.tenant_id,
            kind=kind,
            attempt=run.attempt,
            enqueued_at=now_ms(),
            request_id=run.request_id or "",
            traceparent=fields.get("traceparent", ""),
            tracestate=fields.get("tracestate", ""),
            deferrals=deferrals,
        )

    async def cancel_run(self, p: Principal, run_id: str, reason: str | None) -> CancelResult:
        run = await self.get_owned(p, run_id)
        if self._tree and RunStatus(run.status) not in {
            RunStatus.SUCCEEDED,
            RunStatus.FAILED,
            RunStatus.CANCELLED,
        }:
            affected = await self._tree.cancel(p.tenant_id, run_id)
            for child in affected:
                if child.id != run_id:
                    with contextlib.suppress(InvalidStateTransition):
                        await self._cancel_one(p, child.id, reason)
        return await self._cancel_one(p, run_id, reason)

    async def _cancel_one(self, p: Principal, run_id: str, reason: str | None) -> CancelResult:
        run = await self.get_owned(p, run_id)
        for _ in range(3):
            status = RunStatus(run.status)
            if status in (RunStatus.QUEUED, RunStatus.WAITING_APPROVAL, RunStatus.WAITING_CHILDREN):
                pending: list[str] = []
                hook = (
                    RunTerminalHook(self._webhook_outbox, "run.cancelled", pending)
                    if self._webhook_outbox
                    else None
                )
                updated = await self._runs.transition(
                    p.tenant_id,
                    run_id,
                    to=RunStatus.CANCELLED.value,
                    allowed_from=[
                        RunStatus.QUEUED.value,
                        RunStatus.WAITING_APPROVAL.value,
                        RunStatus.WAITING_CHILDREN.value,
                    ],
                    values={"finished_at": utcnow()},
                    hook=hook,
                )
                if updated is None:
                    run = await self.get_owned(p, run_id)
                    continue
                await self._queue.set_cancel_flag(run_id, reason)
                await self._finish(updated, EventType.RUN_CANCELLED, {"reason": reason})
                if pending and self._webhook_outbox:
                    await self._webhook_outbox.publish(updated.tenant_id, pending)
                return CancelResult(run=updated, cancel_requested=False)
            if status == RunStatus.RUNNING:
                await self._queue.set_cancel_flag(run_id, reason)
                updated = await self._runs.update_fields(
                    p.tenant_id,
                    run_id,
                    {"cancel_requested_at": utcnow()},
                    only_status=[RunStatus.RUNNING.value],
                )
                return CancelResult(run=updated or run, cancel_requested=True)
            raise InvalidStateTransition(f"Run is already {status.value}.")
        raise Conflict("Run changed state concurrently; retry the cancel.")

    async def model_allowance(self, run: RunRecord) -> tuple[int, float]:
        return await self._runs.allowance(run.tenant_id, run.id)

    async def record_usage(self, run: RunRecord, usage: dict[str, Any]) -> None:
        await self._runs.add_usage(run.tenant_id, run.id, usage)

    async def _recorded_usage(self, run: RunRecord, usage: dict[str, Any]) -> dict[str, Any]:
        current = await self._runs.get(run.tenant_id, run.id)
        return (
            dict(current.usage)
            if current and current.usage.get("llm_calls", 0) >= usage.get("llm_calls", 0)
            else usage
        )

    async def discover(self, tenant_id: str, capabilities: list[str]) -> list[dict[str, Any]]:
        enabled = await self._agents.list_enabled(tenant_id)
        return [
            {"id": a.agent.id, "capabilities": a.spec.get("spec", {}).get("capabilities", [])}
            for a in enabled
            if set(capabilities) & set(a.spec.get("spec", {}).get("capabilities") or [])
        ]

    async def wait_approval(
        self, run: RunRecord, worker_id: str, ids: list[str], usage: dict[str, Any]
    ) -> None:
        usage = await self._recorded_usage(run, usage)
        pending: list[str] = []
        hook = (
            RunTerminalHook(self._webhook_outbox, "run.waiting_approval", pending)
            if self._webhook_outbox
            else None
        )
        updated = await self._runs.transition(
            run.tenant_id,
            run.id,
            to="waiting_approval",
            allowed_from=["running"],
            values={"worker_id": None, "usage": usage},
            hook=hook,
        )
        await self._release(run, worker_id)
        if updated:
            await self._events.publish(run.tenant_id, run.id, EventType.RUN_WAITING_APPROVAL, {"ids": ids})

        if pending and self._webhook_outbox:
            await self._webhook_outbox.publish(run.tenant_id, pending)

    async def resume_approval(self, run: RunRecord) -> None:
        updated = await self._runs.transition(
            run.tenant_id,
            run.id,
            to="queued",
            allowed_from=["waiting_approval"],
            values={"enqueued_at": utcnow(), "available_at": utcnow()},
        )
        if updated:
            await self._queue.enqueue(replace(self._message(updated, kind="resume"), reason="approval"))

    async def spawn_children(
        self,
        tenant_id: str,
        parent_id: str,
        batch_key: str,
        tasks: list[dict[str, Any]],
    ) -> list[dict[str, Any]]:
        if self._tree is None:
            raise InvalidStateTransition("Child runs are not configured.")
        if not tasks or len({t["id"] for t in tasks}) != len(tasks):
            raise Conflict("A child batch needs unique task IDs.")
        parent = await self._runs.get(tenant_id, parent_id)
        if parent is None:
            raise NotFound("run", parent_id)
        settings = await self._settings.get(tenant_id)
        bounds = BoundsSpec.model_validate(parent.tree_bounds or {})
        batch = []
        for task in tasks:
            agent = await self._agents.get_enabled(tenant_id, task["agent_id"])
            if agent is None:
                raise NotFound("agent", task["agent_id"])
            tokens = int(task.get("budget_tokens", 0))
            cost = float(task.get("budget_cost_usd", 0))
            if tokens < 0 or cost < 0 or tokens > bounds.max_tokens or cost > bounds.max_cost_usd:
                raise Conflict("Invalid child budget allocation.")
            batch.append(
                {
                    "id": new_id("run"),
                    "tenant_id": tenant_id,
                    "child_key": f"{batch_key}:{task['id']}",
                    "agent_id": agent.agent.id,
                    "agent_version": agent.version,
                    "mode": "async",
                    "status": "queued",
                    "priority": "normal",
                    "input": task["input"],
                    "usage": empty_usage(),
                    "metadata": {},
                    "labels": {},
                    "attempt": 1,
                    "max_attempts": self._max_attempts,
                    "last_event_seq": 0,
                    "budget_tokens": tokens,
                    "budget_cost_usd": cost,
                }
            )
        reserved = False

        async def reserve() -> None:
            nonlocal reserved
            await self._queue.admit_batch(
                tenant_id,
                [v["id"] for v in batch],
                max_per_min=settings.max_runs_per_minute,
                max_inflight=settings.max_concurrent_runs + settings.max_queued_runs,
            )
            reserved = True

        try:
            children = await self._tree.spawn(tenant_id, parent_id, batch, reserve)
        except BaseException:
            if reserved:
                for values in batch:
                    await self._queue.remove_inflight(tenant_id, values["id"])
            raise
        for child in children:
            if child.status == "queued":
                try:
                    await self._queue.enqueue(self._message(child))
                except Exception:
                    log.warning("child_enqueue_failed", run_id=child.id, exc_info=True)
        return [self._child_result(c) for c in children]

    @staticmethod
    def _child_result(child: RunRecord) -> dict[str, Any]:
        return {
            "id": child.id,
            "key": child.child_key,
            "agent_id": child.agent_id,
            "status": child.status,
            "output": child.output,
            "error": child.error,
        }

    async def child_results(self, tenant_id: str, parent_id: str, ids: list[str]) -> list[dict[str, Any]]:
        if self._tree is None:
            raise InvalidStateTransition("Child runs are not configured.")
        known = {c.id: c for c in await self._tree.children(tenant_id, parent_id)}
        if set(ids) - known.keys():
            raise NotFound("child run")
        return [self._child_result(known[id_]) for id_ in ids]

    async def wait_children(
        self, run: RunRecord, worker_id: str, ids: list[str], usage: dict[str, Any]
    ) -> None:
        if self._tree is None:
            raise InvalidStateTransition("Child runs are not configured.")
        usage = await self._recorded_usage(run, usage)
        pending: list[str] = []
        hook = (
            RunTerminalHook(self._webhook_outbox, "run.waiting_children", pending)
            if self._webhook_outbox
            else None
        )
        updated = await self._tree.wait(run.tenant_id, run.id, ids, usage, hook=hook)
        await self._release(run, worker_id)
        if updated:
            await self._events.publish(run.tenant_id, run.id, EventType.RUN_WAITING_CHILDREN, {"ids": ids})
            await self.resume_children(run.tenant_id, run.id)
        if pending and self._webhook_outbox:
            await self._webhook_outbox.publish(run.tenant_id, pending)

    async def resume_children(self, tenant_id: str, parent_id: str) -> bool:
        if self._tree is None:
            return False
        updated = await self._tree.resume_ready(tenant_id, parent_id)
        if updated:
            await self._queue.enqueue(replace(self._message(updated, kind="resume"), reason="children_done"))
        return updated is not None

    async def reconcile_children(self) -> int:
        if self._tree is None:
            return 0
        resumed = 0
        for tenant_id, parent_id in await self._tree.waiting():
            resumed += await self.resume_children(tenant_id, parent_id)
        return resumed

    # --------------------------------------------------------------- worker side
    async def claim(self, msg: RunMessage, worker_id: str) -> ClaimResult:
        settings = await self._settings.get(msg.tenant_id)
        if not await self._queue.acquire_lease(msg.run_id, worker_id):
            return Duplicate()
        if not await self._queue.acquire_slot(msg.tenant_id, msg.run_id, settings.max_concurrent_runs):
            await self._queue.release_lease(msg.run_id, worker_id)
            runs_deferred_total.inc()
            return Deferred(due_ms=now_ms() + defer_delay_ms(msg.deferrals))
        run = await self._runs.claim(msg.tenant_id, msg.run_id, worker_id)
        if run is None:
            current = await self._runs.get(msg.tenant_id, msg.run_id)
            await self._queue.release_lease(msg.run_id, worker_id)
            await self._queue.release_slot(msg.tenant_id, msg.run_id)
            if current is None:
                # Tenant scoping hides rows of other tenants: a tenant mismatch looks like a missing row.
                log.warning("run_message_tenant_mismatch", run_id=msg.run_id, tenant_id=msg.tenant_id)
                return NotRunnable(status="missing")
            return NotRunnable(status=current.status)
        if msg.enqueued_at:
            run_queue_wait_seconds.observe(max(0.0, (now_ms() - msg.enqueued_at) / 1000))
        if run.parent_run_id:
            await self._publish_parent(
                run.tenant_id,
                run.parent_run_id,
                EventType.CHILD_STARTED,
                {"child_run_id": run.id, "agent_id": run.agent_id, "status": "running"},
            )
        seq = await self._events.publish(
            run.tenant_id,
            run.id,
            EventType.RUN_STARTED,
            {"attempt": run.attempt, "agent_version": run.agent_version},
        )
        log.info(
            "run_transition",
            run_id=run.id,
            tenant_id=run.tenant_id,
            attempt=run.attempt,
            worker_id=worker_id,
            **{"from": "queued", "to": "running"},
        )
        return Claimed(run=replace(run, last_event_seq=seq))

    async def defer(self, msg: RunMessage, due_ms: int) -> None:
        await self._queue.enqueue_delayed(replace(msg, deferrals=msg.deferrals + 1, msg_id=""), due_ms)
        await self._runs.touch_enqueued(msg.tenant_id, msg.run_id)

    async def complete(
        self, run: RunRecord, worker_id: str, output: dict[str, Any], usage: dict[str, Any]
    ) -> bool:
        usage = await self._recorded_usage(run, usage)
        total = add_usage(empty_usage(), usage)
        if self._tree:
            for child in await self._tree.subtree(run.tenant_id, run.id):
                if child.id != run.id:
                    total = add_usage(total, child.usage)
        pending: list[str] = []
        hook = (
            RunTerminalHook(self._webhook_outbox, "run.completed", pending) if self._webhook_outbox else None
        )
        updated = await self._runs.transition(
            run.tenant_id,
            run.id,
            to=RunStatus.SUCCEEDED.value,
            allowed_from=[RunStatus.RUNNING.value],
            values={"output": output, "usage": usage, "tree_usage": total, "finished_at": utcnow()},
            hook=hook,
        )
        if updated is None:
            await self._release(run, worker_id)
            return False
        await self._finish(updated, EventType.RUN_COMPLETED, {"output": output, "usage": total}, worker_id)
        if pending and self._webhook_outbox:
            await self._webhook_outbox.publish(updated.tenant_id, pending)
        return True

    async def fail(
        self, run: RunRecord, worker_id: str, error: RunError, usage: dict[str, Any] | None = None
    ) -> str:
        """Retryable errors re-queue with backoff until attempts are exhausted; returns the new status."""
        if error.retryable and run.attempt < run.max_attempts:
            attempt = run.attempt + 1
            available = utcnow() + timedelta(seconds=2**run.attempt)
            updated = await self._runs.transition(
                run.tenant_id,
                run.id,
                to=RunStatus.QUEUED.value,
                allowed_from=[RunStatus.RUNNING.value],
                values={
                    "attempt": attempt,
                    "worker_id": None,
                    "error": error.as_dict(),
                    "available_at": available,
                    "enqueued_at": utcnow(),
                },
            )
            if updated is None:
                await self._release(run, worker_id)
                return (await self._current_status(run)) or RunStatus.FAILED.value
            runs_recovered_total.labels(reason="retryable_error").inc()
            await self._events.publish(
                run.tenant_id,
                run.id,
                EventType.RUN_RECOVERED,
                {"attempt": attempt, "reason": "retryable_error", "error_code": error.code},
            )
            await self._queue.enqueue_delayed(self._message(updated), int(available.timestamp() * 1000))
            await self._release(run, worker_id)
            log.info(
                "run_transition",
                run_id=run.id,
                tenant_id=run.tenant_id,
                attempt=attempt,
                **{"from": "running", "to": "queued"},
            )
            return RunStatus.QUEUED.value
        values: dict[str, Any] = {"error": error.as_dict(), "finished_at": utcnow()}
        if usage is not None:
            values["usage"] = usage
        pending: list[str] = []
        hook = RunTerminalHook(self._webhook_outbox, "run.failed", pending) if self._webhook_outbox else None
        updated = await self._runs.transition(
            run.tenant_id,
            run.id,
            to=RunStatus.FAILED.value,
            allowed_from=[RunStatus.RUNNING.value],
            values=values,
            hook=hook,
        )
        if updated is None:
            await self._release(run, worker_id)
            return (await self._current_status(run)) or RunStatus.FAILED.value
        await self._finish(updated, EventType.RUN_FAILED, {"error": error.as_dict()}, worker_id)
        if pending and self._webhook_outbox:
            await self._webhook_outbox.publish(updated.tenant_id, pending)
        return RunStatus.FAILED.value

    async def mark_cancelled(
        self, run: RunRecord, worker_id: str, reason: str | None, usage: dict[str, Any] | None = None
    ) -> None:
        values: dict[str, Any] = {"finished_at": utcnow()}
        if usage is not None:
            values["usage"] = usage
        pending: list[str] = []
        hook = (
            RunTerminalHook(self._webhook_outbox, "run.cancelled", pending) if self._webhook_outbox else None
        )
        updated = await self._runs.transition(
            run.tenant_id,
            run.id,
            to=RunStatus.CANCELLED.value,
            allowed_from=[RunStatus.RUNNING.value],
            values=values,
            hook=hook,
        )
        if updated is None:
            await self._release(run, worker_id)
            return
        await self._finish(updated, EventType.RUN_CANCELLED, {"reason": reason}, worker_id)
        if pending and self._webhook_outbox:
            await self._webhook_outbox.publish(updated.tenant_id, pending)

    async def recover(self, msg: RunMessage, worker_id: str) -> tuple[RecoveryAction, RunMessage]:
        """Handles a message reclaimed with XAUTOCLAIM (LLD 03 section 5.3)."""
        if await self._queue.lease_exists(msg.run_id):
            return "skip", msg
        run = await self._runs.get(msg.tenant_id, msg.run_id)
        if run is None:
            return "ack", msg
        status = RunStatus(run.status)
        if status == RunStatus.QUEUED:
            return "claim", msg
        if status != RunStatus.RUNNING:
            return "ack", msg
        if run.attempt < run.max_attempts:
            attempt = run.attempt + 1
            updated = await self._runs.transition(
                run.tenant_id,
                run.id,
                to=RunStatus.QUEUED.value,
                allowed_from=[RunStatus.RUNNING.value],
                values={
                    "attempt": attempt,
                    "worker_id": None,
                    "enqueued_at": utcnow(),
                    "available_at": utcnow(),
                },
            )
            if updated is None:
                return "ack", msg
            await self._queue.release_slot(run.tenant_id, run.id)
            runs_recovered_total.labels(reason="worker_lost").inc()
            await self._events.publish(
                run.tenant_id, run.id, EventType.RUN_RECOVERED, {"attempt": attempt, "reason": "worker_lost"}
            )
            log.info(
                "run_transition",
                run_id=run.id,
                tenant_id=run.tenant_id,
                attempt=attempt,
                **{"from": "running", "to": "queued"},
                reason="worker_lost",
            )
            return "claim", replace(msg, attempt=attempt)
        error = RunError("WORKER_LOST", "The worker executing this run was lost.", retryable=False)
        updated = await self._runs.transition(
            run.tenant_id,
            run.id,
            to=RunStatus.FAILED.value,
            allowed_from=[RunStatus.RUNNING.value],
            values={"error": error.as_dict(), "finished_at": utcnow()},
        )
        if updated is not None:
            await self._finish(updated, EventType.RUN_FAILED, {"error": error.as_dict()}, run.worker_id)
        return "ack", msg

    async def _publish_parent(
        self, tenant_id: str, run_id: str, type_: EventType, payload: dict[str, Any]
    ) -> int:
        seq = await self._events.publish(tenant_id, run_id, type_, payload)
        await self._runs.bump_event_seq(tenant_id, run_id, seq)
        return seq

    # ----------------------------------------------------------------- internals
    async def _current_status(self, run: RunRecord) -> str | None:
        current = await self._runs.get(run.tenant_id, run.id)
        return current.status if current else None

    async def _release(self, run: RunRecord, worker_id: str | None) -> None:
        if worker_id:
            await self._queue.release_lease(run.id, worker_id)
        await self._queue.release_slot(run.tenant_id, run.id)

    async def _finish(
        self, run: RunRecord, type_: EventType, payload: dict[str, Any], worker_id: str | None = None
    ) -> None:
        if self._tree and run.status in ("failed", "cancelled"):
            actor = Principal(
                tenant_id=run.tenant_id,
                tenant_external_id="",
                user_id=run.user_id,
                roles=frozenset(),
                scopes=frozenset(run.principal.get("scopes", [])),
                client_app=run.principal.get("client_app"),
                request_id=run.request_id or "",
                gateway_id=run.principal.get("gateway_id", "worker"),
            )
            for child in await self._tree.cancel(run.tenant_id, run.id):
                if child.id != run.id:
                    with contextlib.suppress(InvalidStateTransition):
                        await self._cancel_one(actor, child.id, payload.get("reason") or "parent_terminated")
        seq = await self._events.publish(run.tenant_id, run.id, type_, payload)
        await self._runs.bump_event_seq(run.tenant_id, run.id, seq)
        await self._release(run, worker_id)
        await self._queue.remove_inflight(run.tenant_id, run.id)
        runs_finished_total.labels(tenant_id=run.tenant_id, status=run.status, agent=run.agent_id).inc()
        if run.started_at is not None and run.finished_at is not None:
            run_duration_seconds.labels(agent=run.agent_id).observe(
                (run.finished_at - run.started_at).total_seconds()
            )
        if run.parent_run_id and self._tree:
            await self._publish_parent(
                run.tenant_id,
                run.parent_run_id,
                EventType.CHILD_COMPLETED,
                {
                    "child_run_id": run.id,
                    "agent_id": run.agent_id,
                    "status": run.status,
                    "output": run.output,
                    "error": run.error,
                },
            )
            await self.resume_children(run.tenant_id, run.parent_run_id)
        log.info(
            "run_transition",
            run_id=run.id,
            tenant_id=run.tenant_id,
            attempt=run.attempt,
            to=run.status,
            worker_id=worker_id,
        )
