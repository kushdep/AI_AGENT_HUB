"""In-memory stand-ins for Postgres-backed stores, shared by unit tests."""

from __future__ import annotations

import dataclasses
from collections.abc import Sequence
from datetime import datetime
from typing import Any

from agent_hub.common.ids import new_id
from agent_hub.common.run_types import ACTIVE_STATUSES, RunStatus, add_usage, empty_usage
from agent_hub.common.specs import AgentSpec, TenantSettings
from agent_hub.common.time import utcnow
from agent_hub.identity.principal import HubRole, Principal
from agent_hub.store.records import (
    AgentRecord,
    EnabledAgent,
    EventRecord,
    RunRecord,
    SessionRecord,
    TenantRecord,
)
from agent_hub.store.repositories import ActiveRunExists, IdempotencyKeyTaken

TENANT = "ten_01aaaaaaaaaaaaaaaaaaaaaaaa"
OTHER_TENANT = "ten_01bbbbbbbbbbbbbbbbbbbbbbbb"
AGENT = "agt_01aaaaaaaaaaaaaaaaaaaaaaaa"

SPEC: dict[str, Any] = {
    "apiVersion": "hub/v1",
    "kind": "Agent",
    "metadata": {"name": "general-assistant", "title": "General Assistant"},
    "spec": {
        "graph": "chat",
        "model": {"alias": "default"},
        "prompt": {"system": "You help {{ tenant_name }}.", "variables": ["tenant_name"]},
    },
}


def principal(
    *roles: HubRole, user_id: str = "user-1", tenant_id: str = TENANT, request_id: str = "req-1"
) -> Principal:
    return Principal(
        tenant_id=tenant_id,
        tenant_external_id="acme",
        user_id=user_id,
        roles=frozenset(roles or (HubRole.USER,)),
        scopes=frozenset(),
        client_app="crm",
        request_id=request_id,
        gateway_id="gw",
    )


def agent_spec(**spec_overrides: Any) -> AgentSpec:
    data = {**SPEC, "spec": {**SPEC["spec"], **spec_overrides}}
    return AgentSpec.parse(data)


def enabled_agent(agent_id: str = AGENT, spec: dict[str, Any] | None = None) -> EnabledAgent:
    now = utcnow()
    record = AgentRecord(
        id=agent_id,
        tenant_id=None,
        name="general-assistant",
        title="General Assistant",
        description="",
        status="active",
        current_version=1,
        created_at=now,
        updated_at=now,
    )
    return EnabledAgent(agent=record, version=1, spec=spec or SPEC)


def tenant_record(
    tenant_id: str = TENANT, status: str = "active", external_ref: str = "acme"
) -> TenantRecord:
    now = utcnow()
    return TenantRecord(
        id=tenant_id,
        external_ref=external_ref,
        name="Acme",
        status=status,
        litellm_team_id="team-1",
        created_at=now,
        updated_at=now,
    )


def _defaults(cls: type, values: dict[str, Any]) -> dict[str, Any]:
    now = utcnow()
    out: dict[str, Any] = {}
    for f in dataclasses.fields(cls):
        if f.name in values:
            out[f.name] = values[f.name]
        elif f.default is not dataclasses.MISSING:
            out[f.name] = f.default
        elif f.default_factory is not dataclasses.MISSING:
            out[f.name] = f.default_factory()
        elif f.type in ("datetime", datetime) or f.name.endswith("_at"):
            out[f.name] = (
                now if f.name in ("created_at", "updated_at", "enqueued_at", "available_at") else None
            )
        else:
            out[f.name] = None
    return out


class FakeRunStore:
    def __init__(self) -> None:
        self.rows: dict[str, RunRecord] = {}

    async def insert(self, values: dict[str, Any]) -> RunRecord:
        tenant_id = values["tenant_id"]
        if values.get("idempotency_key"):
            for run in self.rows.values():
                if run.tenant_id == tenant_id and run.idempotency_key == values["idempotency_key"]:
                    raise IdempotencyKeyTaken()
        if values.get("session_id"):
            active = await self.active_for_session(tenant_id, values["session_id"])
            if active is not None:
                raise ActiveRunExists(active.id)
        base = {
            "status": RunStatus.QUEUED.value,
            "priority": "interactive",
            "usage": {},
            "metadata": {},
            "labels": {},
            "attempt": 1,
            "max_attempts": 3,
            "last_event_seq": 0,
            "principal": {},
        }
        record = RunRecord(**_defaults(RunRecord, {**base, **values}))
        self.rows[record.id] = record
        return record

    async def get(self, tenant_id: str, run_id: str) -> RunRecord | None:
        run = self.rows.get(run_id)
        return run if run is not None and run.tenant_id == tenant_id else None

    async def get_by_idempotency(self, tenant_id: str, key: str) -> RunRecord | None:
        for run in self.rows.values():
            if run.tenant_id == tenant_id and run.idempotency_key == key:
                return run
        return None

    async def active_for_session(self, tenant_id: str, session_id: str) -> RunRecord | None:
        for run in self.rows.values():
            if run.tenant_id == tenant_id and run.session_id == session_id and run.status in ACTIVE_STATUSES:
                return run
        return None

    async def list(
        self,
        tenant_id: str,
        *,
        user_id: str | None = None,
        session_id: str | None = None,
        status: str | None = None,
        agent_id: str | None = None,
        mode: str | None = None,
        label: str | None = None,
        before_id: str | None = None,
        after_id: str | None = None,
        ascending: bool = False,
        limit: int = 50,
    ) -> list[RunRecord]:
        label_key = label_value = None
        if label is not None:
            label_key, _, label_value = label.partition(":")
        rows = [
            r
            for r in self.rows.values()
            if r.tenant_id == tenant_id
            and (user_id is None or r.user_id == user_id)
            and (session_id is None or r.session_id == session_id)
            and (status is None or r.status == status)
            and (agent_id is None or r.agent_id == agent_id)
            and (mode is None or r.mode == mode)
            and (
                label_key is None
                or (
                    label_key in (r.labels or {})
                    and (not label_value or (r.labels or {}).get(label_key) == label_value)
                )
            )
            and (before_id is None or r.id < before_id)
            and (after_id is None or r.id > after_id)
        ]
        rows.sort(key=lambda r: r.id, reverse=not ascending)
        return rows[:limit]

    def _replace(self, run: RunRecord, values: dict[str, Any]) -> RunRecord:
        updated = dataclasses.replace(run, **values, updated_at=utcnow())
        self.rows[run.id] = updated
        return updated

    async def transition(
        self,
        tenant_id: str,
        run_id: str,
        *,
        to: str,
        allowed_from: Any,
        values: dict[str, Any],
        hook: Any = None,
    ) -> RunRecord | None:
        run = await self.get(tenant_id, run_id)
        if run is None or run.status not in {str(s) for s in allowed_from}:
            return None
        updated = self._replace(run, {**values, "status": to})
        if hook is not None:
            await hook(None, updated)
        return updated

    async def claim(self, tenant_id: str, run_id: str, worker_id: str) -> RunRecord | None:
        run = await self.get(tenant_id, run_id)
        if run is None or run.status != RunStatus.QUEUED.value:
            return None
        return self._replace(
            run,
            {
                "status": RunStatus.RUNNING.value,
                "worker_id": worker_id,
                "started_at": run.started_at or utcnow(),
            },
        )

    async def touch_enqueued(self, tenant_id: str, run_id: str) -> None:
        run = await self.get(tenant_id, run_id)
        if run is not None:
            self._replace(run, {"enqueued_at": utcnow()})

    async def update_fields(
        self, tenant_id: str, run_id: str, values: dict[str, Any], *, only_status: Sequence[str] | None = None
    ) -> RunRecord | None:
        run = await self.get(tenant_id, run_id)
        if run is None or (only_status is not None and run.status not in only_status):
            return None
        return self._replace(run, values)

    async def allowance(self, tenant_id: str, run_id: str) -> tuple[int, float]:
        run = await self.get(tenant_id, run_id)
        assert run is not None
        children = [r for r in self.rows.values() if r.tenant_id == tenant_id and r.parent_run_id == run_id]
        used = run.usage or {}
        return (
            run.budget_tokens
            - sum(c.budget_tokens for c in children)
            - int(used.get("input_tokens", 0))
            - int(used.get("output_tokens", 0)),
            float(run.budget_cost_usd)
            - sum(float(c.budget_cost_usd) for c in children)
            - float(used.get("cost_usd", 0)),
        )

    async def add_usage(self, tenant_id: str, run_id: str, usage: dict[str, Any]) -> RunRecord | None:
        current = await self.get(tenant_id, run_id)
        if current is None:
            return None
        updated = dataclasses.replace(
            current, usage=dict(add_usage(add_usage(empty_usage(), current.usage), usage))
        )
        self.rows[run_id] = updated
        return updated

    async def bump_event_seq(self, tenant_id: str, run_id: str, seq: int) -> None:
        run = await self.get(tenant_id, run_id)
        if run is not None:
            self._replace(run, {"last_event_seq": max(run.last_event_seq, seq)})


class FakeSessionStore:
    def __init__(self) -> None:
        self.rows: dict[str, SessionRecord] = {}
        self.touched: list[str] = []

    async def create(
        self, *, tenant_id: str, agent_id: str, user_id: str, title: str | None, metadata: dict[str, str]
    ) -> SessionRecord:
        now = utcnow()
        record = SessionRecord(
            id=new_id("ses"),
            tenant_id=tenant_id,
            agent_id=agent_id,
            user_id=user_id,
            title=title,
            status="active",
            metadata=dict(metadata),
            last_run_at=None,
            created_at=now,
            updated_at=now,
        )
        self.rows[record.id] = record
        return record

    async def get(self, tenant_id: str, session_id: str) -> SessionRecord | None:
        session = self.rows.get(session_id)
        return session if session is not None and session.tenant_id == tenant_id else None

    async def list(
        self, tenant_id: str, *, user_id: str | None, before_id: str | None, limit: int
    ) -> list[SessionRecord]:
        rows = [
            s
            for s in self.rows.values()
            if s.tenant_id == tenant_id
            and (user_id is None or s.user_id == user_id)
            and (before_id is None or s.id < before_id)
        ]
        return sorted(rows, key=lambda s: s.id, reverse=True)[:limit]

    async def archive(self, tenant_id: str, session_id: str) -> SessionRecord | None:
        session = await self.get(tenant_id, session_id)
        if session is None:
            return None
        self.rows[session_id] = dataclasses.replace(session, status="archived")
        return self.rows[session_id]

    async def touch(self, tenant_id: str, session_id: str) -> None:
        self.touched.append(session_id)


class FakeAgentStore:
    def __init__(self, *agents: EnabledAgent) -> None:
        self.enabled: dict[tuple[str, str], EnabledAgent] = {(TENANT, a.agent.id): a for a in agents}
        self.visible: dict[str, AgentRecord] = {a.agent.id: a.agent for a in agents}
        self.changes: list[tuple[str, str, bool]] = []
        self.resolved_tools: dict[tuple[str, str, int], list[dict[str, Any]]] = {}

    async def get_enabled(self, tenant_id: str, agent_id: str) -> EnabledAgent | None:
        return self.enabled.get((tenant_id, agent_id))

    async def list_enabled(self, tenant_id: str) -> list[EnabledAgent]:
        return [a for (t, _), a in self.enabled.items() if t == tenant_id]

    async def get_version_spec(self, tenant_id: str, agent_id: str, version: int) -> dict[str, Any] | None:
        agent = self.enabled.get((tenant_id, agent_id))
        return agent.spec if agent is not None and agent.version == version else None

    async def get_resolved_tools(self, tenant_id: str, agent_id: str, version: int) -> list[dict[str, Any]]:
        return list(self.resolved_tools.get((tenant_id, agent_id, version), []))

    async def get_visible(self, tenant_id: str, agent_id: str) -> AgentRecord | None:
        return self.visible.get(agent_id)

    async def set_enabled(self, tenant_id: str, agent_id: str, *, enabled: bool, actor: str) -> None:
        self.changes.append((tenant_id, agent_id, enabled))


class FakeSettings:
    def __init__(self, **overrides: Any) -> None:
        self.value = TenantSettings(**overrides)
        self.replaced: list[tuple[str, dict[str, Any]]] = []

    async def get(self, tenant_id: str) -> TenantSettings:
        return self.value

    async def get_versioned(self, tenant_id: str) -> tuple[TenantSettings, int]:
        return self.value, len(self.replaced)

    async def replace(self, tenant_id: str, data: dict[str, Any], actor: str) -> tuple[TenantSettings, int]:
        self.replaced.append((tenant_id, data))
        self.value = TenantSettings(**data)
        return self.value, len(self.replaced)


class FakeEventSink:
    def __init__(self) -> None:
        self.records: list[EventRecord] = []
        self.fail_times = 0

    async def insert_many(self, events: Sequence[EventRecord]) -> None:
        if self.fail_times:
            self.fail_times -= 1
            raise RuntimeError("db down")
        known = {(e.run_id, e.seq) for e in self.records}
        self.records.extend(e for e in events if (e.run_id, e.seq) not in known)

    async def list_after(self, tenant_id: str, run_id: str, after_seq: int, limit: int) -> list[EventRecord]:
        rows = [
            e for e in self.records if e.tenant_id == tenant_id and e.run_id == run_id and e.seq > after_seq
        ]
        return sorted(rows, key=lambda e: e.seq)[:limit]


class RecordingPublisher:
    """Event publisher that records events in memory, with the same seq semantics as Redis."""

    def __init__(self) -> None:
        self.events: list[tuple[str, str, str, dict[str, Any]]] = []
        self._seq: dict[str, int] = {}

    async def publish(self, tenant_id: str, run_id: str, type_: Any, payload: Any) -> int:
        from agent_hub.events.envelope import validate_payload

        body = validate_payload(type_, payload)
        self._seq[run_id] = self._seq.get(run_id, 0) + 1
        self.events.append((tenant_id, run_id, str(type_), body))
        return self._seq[run_id]

    def delta_writer(self, tenant_id: str, run_id: str, message_id: str) -> Any:
        from agent_hub.events.publisher import DeltaWriter

        return DeltaWriter(self, tenant_id, run_id, message_id, flush_ms=0)

    def types(self, run_id: str | None = None) -> list[str]:
        return [t for _, r, t, _ in self.events if run_id is None or r == run_id]
