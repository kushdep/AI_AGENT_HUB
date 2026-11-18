from __future__ import annotations

import asyncio
import hashlib
import hmac
from datetime import UTC, datetime, timedelta
from typing import Any

import pytest

from agent_hub.common.crypto import KeyRing
from agent_hub.common.errors import Forbidden, HubError, NotFound
from agent_hub.common.time import utcnow
from agent_hub.knowledge.sql import build_select
from agent_hub.memory.service import MemoryService
from agent_hub.prompts.service import PromptService
from agent_hub.protocols.auth import PartnerAuth
from agent_hub.runs.manager import RunManager
from agent_hub.runs.queue import RunQueue
from agent_hub.triggers.cron import due_ticks, matches, parse_cron
from agent_hub.triggers.service import TriggerService, map_input
from fakes import (
    AGENT,
    OTHER_TENANT,
    TENANT,
    FakeAgentStore,
    FakeRunStore,
    FakeSessionStore,
    FakeSettings,
    RecordingPublisher,
    enabled_agent,
    principal,
)
from fakes_extensions import FakeExtensions


@pytest.mark.parametrize(
    "table,columns",
    [("public.orders;DROP TABLE x", ["id"]), ("public.orders", ["id;select"]), ("public.missing", ["id"])],
)
def test_sql_rejects_non_allowlisted_identifiers(table: str, columns: list[str]) -> None:
    with pytest.raises(HubError):
        build_select({"tables": {"public.orders": ["id", "name"]}, "row_limit": 100}, table, columns, {}, 10)


def test_sql_values_are_bound_and_result_limit_is_capped() -> None:
    sql, values = build_select(
        {"tables": {"public.orders": ["id", "name"]}, "row_limit": 10},
        "public.orders",
        ["id"],
        {"name": "x' OR 1=1 --"},
        100,
    )
    assert "x'" not in sql and values["p0"] == "x' OR 1=1 --" and values["row_limit"] == 10
    assert '"public"."orders"' in sql


@pytest.mark.parametrize(
    "expression", ["* * *", "*/0 * * * *", "61 * * * *", "* 24 * * *", "* * 0 * *", "* * * 13 *"]
)
def test_cron_rejects_invalid_fields(expression: str) -> None:
    with pytest.raises(ValueError):
        parse_cron(expression)


def test_cron_timezones_misfires_and_dom_dow_or() -> None:
    now = datetime(2026, 11, 17, 5, 30, tzinfo=UTC)
    assert matches("0 11 * * *", now, "Asia/Kolkata")
    assert matches("30 5 1 * 2", now, "UTC")
    latest = due_ticks("* * * * *", "UTC", now - timedelta(minutes=10), now, "latest")
    assert latest == [now]
    assert len(due_ticks("* * * * *", "UTC", now - timedelta(minutes=10), now, "catch_up", 3)) == 3
    assert due_ticks("0 0 * * *", "UTC", now - timedelta(hours=12), now, "skip") == []


async def test_memory_deduplicates_expires_and_never_crosses_scope() -> None:
    store = FakeExtensions()
    service = MemoryService(store)
    first = await service.remember(TENANT, "alice", AGENT, "Likes concise answers")
    second = await service.remember(TENANT, "alice", AGENT, "Likes concise answers")
    assert first["id"] == second["id"]
    assert len(await service.recall(TENANT, "alice", AGENT, "answers")) == 1
    assert await service.recall(TENANT, "bob", AGENT, "answers") == []
    assert await service.recall(OTHER_TENANT, "alice", AGENT, "answers") == []
    with pytest.raises(NotFound):
        await service.forget(TENANT, "bob", first["id"])
    await store.update("memory_records", TENANT, first["id"], {"expires_at": utcnow() - timedelta(seconds=1)})
    assert await service.recall(TENANT, "alice", AGENT, "answers") == []
    assert await service.purge() == 1


def event_env(redis: Any) -> tuple[Any, Any, Any]:
    store = FakeExtensions()
    runs = FakeRunStore()
    manager = RunManager(
        runs,
        FakeSessionStore(),
        FakeAgentStore(enabled_agent()),
        FakeSettings(),
        RunQueue(redis),
        RecordingPublisher(),
    )
    return store, TriggerService(store, manager, redis), runs


async def seed_principal(store: Any) -> None:
    await store.insert(
        "service_principals",
        TENANT,
        {
            "id": "spr_test",
            "name": "automation",
            "roles": ["hub.user"],
            "scopes": ["runs:write"],
            "enabled": True,
            "created_by": "human-creator",
        },
    )


async def test_event_dedupe_recovery_and_service_identity(redis: Any) -> None:
    store, service, runs = event_env(redis)
    await seed_principal(store)
    await store.insert(
        "triggers",
        TENANT,
        {
            "id": "trg_test",
            "name": "order",
            "event_type": "order.created",
            "agent_id": AGENT,
            "principal_id": "spr_test",
            "conditions": {"status": "new"},
            "input_mapping": {"message": "$message"},
            "enabled": True,
        },
    )
    receipts = await service.event(
        TENANT, "event-1", "order.created", {"status": "new", "message": "Process order"}
    )
    assert len(receipts) == 1
    assert (
        await service.event(TENANT, "event-1", "order.created", {"status": "new", "message": "Process order"})
        == []
    )
    id_ = await service.dispatch(TENANT, receipts[0]["id"])
    assert await service.dispatch(TENANT, receipts[0]["id"]) == id_
    assert len(runs.rows) == 1 and runs.rows[id_].user_id == "service:spr_test"
    assert runs.rows[id_].user_id != "human-creator"


async def test_two_schedulers_create_one_receipt_and_revocation_blocks_dispatch(redis: Any) -> None:
    store, service, runs = event_env(redis)
    await seed_principal(store)
    now = datetime(2026, 11, 17, 5, 30, tzinfo=UTC)
    await store.insert(
        "schedules",
        TENANT,
        {
            "id": "sch_test",
            "name": "minute",
            "cron": "* * * * *",
            "timezone": "UTC",
            "agent_id": AGENT,
            "principal_id": "spr_test",
            "input": {"message": "tick"},
            "misfire": "latest",
            "enabled": True,
            "last_tick": now - timedelta(minutes=1),
        },
    )
    await asyncio.gather(service.tick(now), TriggerService(store, service.manager, redis).tick(now))
    receipts = await store.list("trigger_receipts", TENANT)
    assert len(receipts) == 1
    await store.update("service_principals", TENANT, "spr_test", {"enabled": False})
    with pytest.raises(Forbidden):
        await service.dispatch(TENANT, receipts[0]["id"])
    assert not runs.rows


async def test_partner_tokens_and_signed_events_are_separate_from_gateway_tokens(redis: Any) -> None:
    store, triggers, _ = event_env(redis)
    await seed_principal(store)
    auth = PartnerAuth(store, triggers, redis, KeyRing.parse(KeyRing.generate_spec()))
    created = await auth.create(TENANT, "partner", "spr_test")
    p, row = await auth.authenticate("Bearer " + created["token"])
    assert p.user_id == "service:spr_test"
    with pytest.raises(HubError):
        await auth.authenticate("Bearer a-gateway-service-token")
    body = b'{"message":"event"}'
    stamp = "1000"
    event = "evt-1"
    signature = (
        "sha256="
        + hmac.new(
            created["webhook_signing_secret"].encode(),
            stamp.encode() + b"." + event.encode() + b"." + body,
            hashlib.sha256,
        ).hexdigest()
    )
    auth.verify_webhook(row, body, stamp, event, signature, now=1000)
    with pytest.raises(HubError):
        auth.verify_webhook(row, body + b" ", stamp, event, signature, now=1000)
    with pytest.raises(HubError):
        auth.verify_webhook(row, body, stamp, event, signature, now=2000)


async def test_procedural_self_approval_and_service_approval_are_rejected() -> None:
    from agent_hub.identity.principal import HubRole

    store = FakeExtensions()
    await store.insert("prompt_proposals", TENANT, {"id": "ppr_test", "requested_by": "alice"})
    service = PromptService(store, None, None, None)
    with pytest.raises(Forbidden):
        await service.decide(principal(HubRole.APPROVER, user_id="alice"), "ppr_test", "approve")
    with pytest.raises(Forbidden):
        await service.decide(principal(HubRole.APPROVER, user_id="service:bot"), "ppr_test", "approve")


def test_event_mapping_is_explicit_and_bounded() -> None:
    assert map_input({"message": "$order.text"}, {"order": {"text": "hello"}}) == {"message": "hello"}
    with pytest.raises(ValueError):
        map_input({"message": "$missing"}, {})
