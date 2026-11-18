from __future__ import annotations

from typing import Any

import pytest

from agent_hub.common.errors import InvalidStateTransition, RunCancelled
from agent_hub.common.run_types import RunStatus
from agent_hub.common.time import now_ms
from agent_hub.runs.cancel import RedisCancelToken
from agent_hub.runs.models import RunMessage
from agent_hub.runs.queue import DELAYED_KEY, RUNS_STREAM, RunQueue, inflight_key, running_key
from agent_hub.runs.state_machine import allowed_from, can_transition, check_transition
from fakes import TENANT

RUN = "run_01aaaaaaaaaaaaaaaaaaaaaaaa"


def message(run_id: str = RUN, **kw: Any) -> RunMessage:
    return RunMessage(run_id=run_id, tenant_id=TENANT, kind="start", attempt=1, enqueued_at=now_ms(), **kw)


@pytest.fixture
async def queue(redis: Any) -> RunQueue:
    q = RunQueue(redis, lease_ttl_s=30)
    await q.ensure_group()
    return q


class TestStateMachine:
    @pytest.mark.parametrize(
        ("src", "dst"),
        [
            ("queued", "running"),
            ("queued", "cancelled"),
            ("running", "succeeded"),
            ("running", "queued"),
            ("waiting_approval", "queued"),
        ],
    )
    def test_allowed(self, src: str, dst: str) -> None:
        assert can_transition(src, dst)

    @pytest.mark.parametrize(
        ("src", "dst"), [("succeeded", "running"), ("queued", "succeeded"), ("cancelled", "queued")]
    )
    def test_rejected(self, src: str, dst: str) -> None:
        with pytest.raises(InvalidStateTransition):
            check_transition(src, dst)

    def test_allowed_from(self) -> None:
        assert allowed_from(RunStatus.CANCELLED) == {
            RunStatus.QUEUED,
            RunStatus.RUNNING,
            RunStatus.WAITING_APPROVAL,
            RunStatus.WAITING_CHILDREN,
        }


class TestMessage:
    def test_round_trip_through_stream_fields(self) -> None:
        msg = message(request_id="req-1", deferrals=2)
        assert RunMessage.from_fields(msg.fields()) == msg
        assert "approval_id" not in msg.fields()


class TestAdmission:
    async def test_rate_limit(self, queue: RunQueue) -> None:
        results = [await queue.admit(TENANT, f"run_{i}", max_per_min=2, max_inflight=100) for i in range(3)]
        assert [r.admitted for r in results] == [True, True, False]
        assert results[2].reason == "rate" and 1 <= results[2].retry_after_s <= 60

    async def test_inflight_depth(self, queue: RunQueue, redis: Any) -> None:
        assert (await queue.admit(TENANT, "run_a", max_per_min=100, max_inflight=1)).admitted
        rejected = await queue.admit(TENANT, "run_b", max_per_min=100, max_inflight=1)
        assert not rejected.admitted and rejected.reason == "depth"
        await queue.remove_inflight(TENANT, "run_a")
        assert (await queue.admit(TENANT, "run_b", max_per_min=100, max_inflight=1)).admitted
        assert await redis.zcard(inflight_key(TENANT)) == 1


class TestStream:
    async def test_enqueue_read_ack(self, queue: RunQueue, redis: Any) -> None:
        await queue.enqueue(message())
        [msg] = await queue.read("w1", count=10, block_ms=10)
        assert msg.run_id == RUN and msg.msg_id
        assert await queue.pending_count() == 1
        await queue.ack(msg.msg_id)
        assert await queue.pending_count() == 0

    async def test_autoclaim_after_idle(self, queue: RunQueue) -> None:
        await queue.enqueue(message())
        await queue.read("w1", count=10, block_ms=10)
        assert await queue.autoclaim("w2", min_idle_ms=60_000) == []
        [reclaimed] = await queue.autoclaim("w2", min_idle_ms=0)
        assert reclaimed.run_id == RUN

    async def test_delayed_messages_move_when_due(self, queue: RunQueue, redis: Any) -> None:
        await queue.enqueue_delayed(message(deferrals=1), now_ms() - 1)
        await queue.enqueue_delayed(message("run_later"), now_ms() + 60_000)
        assert await queue.move_due() == 1
        assert await redis.zcard(DELAYED_KEY) == 1
        [msg] = await queue.read("w1", count=10, block_ms=10)
        assert msg.run_id == RUN and msg.deferrals == 1 and msg.tenant_id == TENANT
        assert await redis.xlen(RUNS_STREAM) == 1


class TestSlotsAndLeases:
    async def test_tenant_slots(self, queue: RunQueue, redis: Any) -> None:
        assert await queue.acquire_slot(TENANT, "run_a", 1)
        assert await queue.acquire_slot(TENANT, "run_a", 1)  # re-entrant
        assert not await queue.acquire_slot(TENANT, "run_b", 1)
        await queue.release_slot(TENANT, "run_a")
        assert await queue.acquire_slot(TENANT, "run_b", 1)

    async def test_expired_slots_reclaimed(self, queue: RunQueue, redis: Any) -> None:
        await redis.zadd(running_key(TENANT), {"run_dead": now_ms() - 1})
        assert await queue.acquire_slot(TENANT, "run_new", 1)

    async def test_lease_is_exclusive_and_owner_checked(self, queue: RunQueue) -> None:
        assert await queue.acquire_lease(RUN, "w1")
        assert not await queue.acquire_lease(RUN, "w2")
        assert not await queue.refresh_lease(RUN, "w2")
        assert await queue.refresh_lease(RUN, "w1")
        await queue.release_lease(RUN, "w2")  # not the owner: no-op
        assert await queue.lease_exists(RUN)
        await queue.release_lease(RUN, "w1")
        assert not await queue.lease_exists(RUN)

    async def test_leader_lock(self, queue: RunQueue) -> None:
        assert await queue.try_lead("w1")
        assert not await queue.try_lead("w2")
        assert await queue.try_lead("w1")


class TestCancelToken:
    async def test_raises_with_reason(self, queue: RunQueue) -> None:
        token = RedisCancelToken(queue, RUN, min_interval_s=0)
        await token.raise_if_cancelled()
        await queue.set_cancel_flag(RUN, "user asked")
        with pytest.raises(RunCancelled) as info:
            await token.check_throttled()
        assert info.value.reason == "user asked"

    async def test_throttled_check_skips_redis(self, queue: RunQueue) -> None:
        token = RedisCancelToken(queue, RUN, min_interval_s=60)
        await token.raise_if_cancelled()
        await queue.set_cancel_flag(RUN, None)
        await token.check_throttled()  # within the interval: not checked yet
        with pytest.raises(RunCancelled):
            await token.raise_if_cancelled()
