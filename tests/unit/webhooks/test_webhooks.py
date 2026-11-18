from __future__ import annotations

import time

import pytest

from agent_hub.common.jsonutil import canonical_json
from agent_hub.webhooks.models import BACKOFF_S, matches
from agent_hub.webhooks.outbox import WebhookOutbox, backoff_seconds
from agent_hub.webhooks.signing import new_secret, sign, verify
from fakes import AGENT, TENANT, FakeRunStore, enabled_agent
from fakes_tools import FakeWebhookStore


def test_signature_roundtrip() -> None:
    secret = new_secret()
    body = b'{"event":"webhook.test"}'
    ts = int(time.time())
    header = f"v1={sign(secret, ts, body)}"
    assert verify(secret, str(ts), body, header)


def test_matches_filters() -> None:
    ctx = {"agent_id": AGENT, "mode": "async", "labels": {"batch": "2026-11-16"}}
    assert matches({"agent_ids": [AGENT], "modes": ["async"], "labels": {"batch": "*"}}, ctx)
    assert not matches({"agent_ids": [AGENT], "modes": ["stream"]}, ctx)


def test_backoff_schedule() -> None:
    assert backoff_seconds(1, BACKOFF_S) >= 54
    assert backoff_seconds(6, BACKOFF_S) >= 77760


@pytest.mark.asyncio
async def test_outbox_atomic_on_rollback() -> None:
    store = FakeWebhookStore()
    await store.create(
        TENANT,
        {
            "url": "https://hooks.example.com/hub",
            "events": ["run.completed"],
            "filters": {},
            "secret_enc": b"x",
            "kek_id": "k1",
            "enabled": True,
            "created_by": "admin",
        },
    )
    runs = FakeRunStore()
    run = await runs.insert(
        {
            "tenant_id": TENANT,
            "agent_id": enabled_agent().agent.id,
            "agent_version": 1,
            "user_id": "u1",
            "mode": "async",
            "input": {"message": "hi"},
        }
    )

    class TxnConn:
        def __init__(self, backing: FakeWebhookStore) -> None:
            self.subs = backing.subs
            self._backing = backing
            self._pending: list[dict[str, object]] = []

        async def insert_deliveries_rows(self, rows: list[dict[str, object]]) -> None:
            self._pending.extend(rows)

        def commit(self) -> None:
            self._backing.deliveries.update(
                {str(row["id"]): row for row in self._pending}  # type: ignore[index]
            )

    outbox = WebhookOutbox(None)  # type: ignore[arg-type]
    conn = TxnConn(store)
    try:
        await outbox.enqueue_run(conn, TENANT, run, "run.completed")
        raise RuntimeError("rollback")
    except RuntimeError:
        pass
    assert not store.deliveries
    conn.commit()
    assert store.deliveries


@pytest.mark.asyncio
async def test_outbox_inserts_on_commit() -> None:
    store = FakeWebhookStore()
    await store.create(
        TENANT,
        {
            "url": "https://hooks.example.com/hub",
            "events": ["run.completed"],
            "filters": {"modes": ["async"]},
            "secret_enc": b"x",
            "kek_id": "k1",
            "enabled": True,
            "created_by": "admin",
        },
    )
    runs = FakeRunStore()
    run = await runs.insert(
        {
            "tenant_id": TENANT,
            "agent_id": enabled_agent().agent.id,
            "agent_version": 1,
            "user_id": "u1",
            "mode": "async",
            "input": {"message": "hi"},
        }
    )
    outbox = WebhookOutbox(None)  # type: ignore[arg-type]
    ids = await outbox.enqueue_run(store, TENANT, run, "run.completed")
    assert len(ids) == 1
    delivery = store.deliveries[ids[0]]
    assert delivery.event == "run.completed"
    assert canonical_json(delivery.payload["data"]["input"])
