"""Audit writer, hash chain and verification (LLD 16)."""

from __future__ import annotations

import asyncio
import dataclasses
from typing import Any

import pytest

from agent_hub.audit import writer as writer_module
from agent_hub.audit.chain import GENESIS, verify_records
from agent_hub.audit.models import MAX_DETAILS_BYTES, AuditActor, AuditEvent
from agent_hub.audit.reader import AuditFilters, AuditReader
from agent_hub.audit.verify import verify_tenant
from agent_hub.audit.writer import AuditWriter, clean_details
from agent_hub.common.errors import ValidationError
from agent_hub.common.time import utcnow
from fakes_audit import FakeChain

TENANT = "ten_01aaaaaaaaaaaaaaaaaaaaaaaa"


def event(action: str = "tool.executed", **details: Any) -> AuditEvent:
    return AuditEvent(
        action=action,
        actor=AuditActor(type="user", id="u1", roles=["hub.user"]),
        target_type="tool_call",
        target_id="tcl_1",
        outcome="success",
        details=details,
    )


@pytest.fixture
def chain() -> FakeChain:
    return FakeChain()


@pytest.fixture
def writer(chain: FakeChain) -> AuditWriter:
    return AuditWriter(chain.session, chain)


async def test_concurrent_writes_form_one_verifiable_chain(chain: FakeChain, writer: AuditWriter) -> None:
    await asyncio.gather(*(writer.emit(TENANT, event(n=i)) for i in range(25)))
    await writer.emit(None, event("auth.failed"))
    check = await verify_tenant(chain, TENANT, page=7)
    assert check.ok and check.checked == 25 and check.last_seq == 25
    assert [r.seq for r in await chain.list(TENANT, after_seq=0)] == list(range(1, 26))
    platform = await chain.list("_platform", after_seq=0)
    assert len(platform) == 1 and platform[0].prev_hash == GENESIS


async def test_altered_row_is_detected(chain: FakeChain, writer: AuditWriter) -> None:
    for i in range(3):
        await writer.emit(TENANT, event(n=i))
    chain.rows[1] = dataclasses.replace(chain.rows[1], outcome="failure")
    check = await verify_tenant(chain, TENANT)
    assert [(b.seq, b.reason) for b in check.breaks] == [(2, "hash")]


async def test_deleted_row_is_a_gap(chain: FakeChain, writer: AuditWriter) -> None:
    for i in range(4):
        await writer.emit(TENANT, event(n=i))
    del chain.rows[2]
    check = await verify_tenant(chain, TENANT)
    assert ("gap" in {b.reason for b in check.breaks}) and not check.ok


async def test_truncated_tail_is_caught_by_the_head(chain: FakeChain, writer: AuditWriter) -> None:
    for i in range(3):
        await writer.emit(TENANT, event(n=i))
    chain.rows.pop()
    check = await verify_tenant(chain, TENANT)
    assert [b.reason for b in check.breaks] == ["head"]


async def test_details_survive_a_json_round_trip(writer: AuditWriter, chain: FakeChain) -> None:
    await writer.emit(TENANT, event(when=utcnow(), ratio=0.5, nested={"b": 1, "a": [1, 2]}))
    assert verify_records(chain.rows).ok
    assert isinstance(chain.rows[0].details["when"], str)


def test_forbidden_keys_are_dropped_at_any_depth() -> None:
    cleaned = clean_details(
        {
            "args_hash": "h",
            "query": "q",
            "nested": {"url": "https://x", "provider": "brave"},
            "list": [{"token": "t"}],
        }
    )
    assert cleaned == {"args_hash": "h", "nested": {"provider": "brave"}, "list": [{}]}


def test_oversized_details_are_replaced_by_a_hash() -> None:
    cleaned = clean_details({"blob": "x" * (MAX_DETAILS_BYTES + 1)})
    assert cleaned["truncated"] is True and len(cleaned["details_sha256"]) == 64


async def test_emit_retries_then_logs_critical(
    chain: FakeChain, writer: AuditWriter, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(writer_module, "RETRY_DELAY_S", 0)
    chain.fail_next = 2
    await writer.emit(TENANT, event())
    assert len(chain.rows) == 1
    chain.fail_next = 3
    logged: list[dict[str, Any]] = []
    monkeypatch.setattr(writer_module.log, "critical", lambda msg, **kw: logged.append({"msg": msg, **kw}))
    await writer.emit(TENANT, event("tool.executed", args_hash="h"))
    assert len(chain.rows) == 1
    assert (
        logged
        and logged[0]["msg"] == "audit_write_failed"
        and logged[0]["audit_event"]["action"] == "tool.executed"
    )


async def test_reader_limits_the_range(chain: FakeChain) -> None:
    reader = AuditReader(chain)  # type: ignore[arg-type]
    now = utcnow()
    with pytest.raises(ValidationError):
        await reader.query(TENANT, AuditFilters(since=now.replace(year=now.year - 1), until=now))
    assert await reader.query(TENANT, AuditFilters()) == []
