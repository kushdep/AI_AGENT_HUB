from __future__ import annotations

from typing import Any

import pytest

from agent_hub.common.errors import (
    Conflict,
    IdempotencyKeyReused,
    InvalidStateTransition,
    NotFound,
    RateLimited,
)
from agent_hub.common.run_types import RunMode, RunStatus
from agent_hub.identity.principal import HubRole
from agent_hub.runs.maintenance import RunMaintenance
from agent_hub.runs.manager import RunManager, defer_delay_ms
from agent_hub.runs.models import Claimed, Deferred, Duplicate, NotRunnable, RunError, RunMessage
from agent_hub.runs.queue import DELAYED_KEY, RunQueue, cancel_key, inflight_key, lease_key, running_key
from agent_hub.store.repositories import StaleRun
from fakes import (
    AGENT,
    TENANT,
    FakeAgentStore,
    FakeRunStore,
    FakeSessionStore,
    FakeSettings,
    RecordingPublisher,
    enabled_agent,
    principal,
)


class Env:
    def __init__(self, redis: Any, **settings: Any) -> None:
        self.runs = FakeRunStore()
        self.sessions = FakeSessionStore()
        self.agents = FakeAgentStore(enabled_agent())
        self.settings = FakeSettings(**settings)
        self.queue = RunQueue(redis)
        self.events = RecordingPublisher()
        self.redis = redis
        self.manager = RunManager(
            self.runs, self.sessions, self.agents, self.settings, self.queue, self.events, max_attempts=3
        )

    async def create(self, p: Any = None, **kw: Any) -> Any:
        args: dict[str, Any] = {
            "agent_id": AGENT,
            "session_id": None,
            "input": {"message": "hi"},
            "mode": RunMode.STREAM,
            "metadata": {},
            "idempotency_key": None,
            "request_hash": "h1",
        }
        args.update(kw)
        return await self.manager.create_run(p or principal(), **args)

    async def message(self) -> RunMessage:
        [msg] = await self.queue.read("w1", count=10, block_ms=10)
        return msg


@pytest.fixture
async def env(redis: Any) -> Env:
    e = Env(redis)
    await e.queue.ensure_group()
    return e


class TestCreate:
    async def test_create_publishes_queued_then_enqueues(self, env: Env) -> None:
        result = await env.create()
        run = result.run
        assert not result.replayed
        assert run.status == "queued" and run.request_id == "req-1" and run.last_event_seq == 1
        assert run.principal["client_app"] == "crm"
        assert env.events.types() == ["run.queued"]
        msg = await env.message()
        assert msg.run_id == run.id and msg.request_id == "req-1"
        assert await env.redis.zscore(inflight_key(TENANT), run.id) is not None

    async def test_idempotent_replay(self, env: Env) -> None:
        first = await env.create(idempotency_key="k1")
        again = await env.create(idempotency_key="k1")
        assert again.replayed and again.run.id == first.run.id
        with pytest.raises(IdempotencyKeyReused):
            await env.create(idempotency_key="k1", request_hash="different")

    async def test_unknown_agent(self, env: Env) -> None:
        with pytest.raises(NotFound):
            await env.create(agent_id="agt_missing")

    async def test_session_rules(self, env: Env) -> None:
        session = await env.sessions.create(
            tenant_id=TENANT, agent_id=AGENT, user_id="user-1", title=None, metadata={}
        )
        first = await env.create(agent_id=None, session_id=session.id)
        assert session.id in env.sessions.touched
        with pytest.raises(Conflict) as info:
            await env.create(agent_id=None, session_id=session.id)
        assert info.value.details["active_run_id"] == first.run.id
        with pytest.raises(NotFound):
            await env.create(principal(user_id="someone-else"), agent_id=None, session_id=session.id)
        await env.sessions.archive(TENANT, session.id)
        with pytest.raises(InvalidStateTransition):
            await env.create(agent_id=None, session_id=session.id)

    async def test_rate_limited(self, redis: Any) -> None:
        env = Env(redis, max_runs_per_minute=1)
        await env.create()
        with pytest.raises(RateLimited) as info:
            await env.create()
        assert info.value.headers["Retry-After"]
        assert len(env.runs.rows) == 1

    async def test_failed_insert_releases_inflight(self, env: Env) -> None:
        async def broken(values: dict[str, Any]) -> Any:
            raise RuntimeError("db down")

        env.runs.insert = broken  # type: ignore[method-assign]
        with pytest.raises(RuntimeError):
            await env.create()
        assert await env.redis.zcard(inflight_key(TENANT)) == 0


class TestOwnership:
    async def test_other_users_get_404_admins_see_all(self, env: Env) -> None:
        run = (await env.create()).run
        with pytest.raises(NotFound):
            await env.manager.get_owned(principal(user_id="other"), run.id)
        admin = principal(HubRole.USER, HubRole.ADMIN, user_id="admin")
        assert (await env.manager.get_owned(admin, run.id)).id == run.id


class TestCancel:
    async def test_cancel_queued_is_immediate(self, env: Env) -> None:
        run = (await env.create()).run
        result = await env.manager.cancel_run(principal(), run.id, "changed my mind")
        assert result.run.status == "cancelled" and not result.cancel_requested
        assert env.events.types(run.id)[-1] == "run.cancelled"
        assert await env.redis.get(cancel_key(run.id)) == b"changed my mind"
        assert await env.redis.zcard(inflight_key(TENANT)) == 0

    async def test_cancel_running_sets_flag(self, env: Env) -> None:
        run = (await env.create()).run
        await env.manager.claim(await env.message(), "w1")
        result = await env.manager.cancel_run(principal(), run.id, None)
        assert result.cancel_requested and result.run.status == "running"
        assert result.run.cancel_requested_at is not None
        assert await env.redis.exists(cancel_key(run.id))

    async def test_cancel_terminal_rejected(self, env: Env) -> None:
        run = (await env.create()).run
        await env.manager.cancel_run(principal(), run.id, None)
        with pytest.raises(InvalidStateTransition):
            await env.manager.cancel_run(principal(), run.id, None)


class TestClaim:
    async def test_claim_takes_slot_and_lease(self, env: Env) -> None:
        run = (await env.create()).run
        result = await env.manager.claim(await env.message(), "w1")
        assert isinstance(result, Claimed) and result.run.status == "running"
        assert result.run.last_event_seq == 2
        assert env.events.types(run.id) == ["run.queued", "run.started"]
        assert await env.redis.get(lease_key(run.id)) == b"w1"
        assert await env.redis.zscore(running_key(TENANT), run.id) is not None

    async def test_duplicate_delivery(self, env: Env) -> None:
        await env.create()
        msg = await env.message()
        assert isinstance(await env.manager.claim(msg, "w1"), Claimed)
        assert isinstance(await env.manager.claim(msg, "w2"), Duplicate)

    async def test_not_runnable_after_cancel(self, env: Env) -> None:
        run = (await env.create()).run
        msg = await env.message()
        await env.manager.cancel_run(principal(), run.id, None)
        result = await env.manager.claim(msg, "w1")
        assert result == NotRunnable(status="cancelled")
        assert not await env.redis.exists(lease_key(run.id))

    async def test_tenant_mismatch_treated_as_missing(self, env: Env) -> None:
        run = (await env.create()).run
        msg = await env.message()
        forged = RunMessage(run_id=run.id, tenant_id="ten_other", kind="start", attempt=1, enqueued_at=0)
        assert await env.manager.claim(forged, "w1") == NotRunnable(status="missing")
        assert isinstance(await env.manager.claim(msg, "w1"), Claimed)

    async def test_defer_at_concurrency_limit(self, redis: Any) -> None:
        env = Env(redis, max_concurrent_runs=1)
        await env.queue.ensure_group()
        await env.create()
        session_less_second = (await env.create()).run
        first_msg, second_msg = await env.queue.read("w1", count=10, block_ms=10)
        assert isinstance(await env.manager.claim(first_msg, "w1"), Claimed)
        result = await env.manager.claim(second_msg, "w1")
        assert isinstance(result, Deferred)
        await env.manager.defer(second_msg, result.due_ms)
        [(member, _)] = await redis.zrange(DELAYED_KEY, 0, -1, withscores=True)
        assert session_less_second.id in member.decode() and '"deferrals":"1"' in member.decode()

    def test_defer_delay_backoff(self) -> None:
        assert 400 <= defer_delay_ms(0) <= 600
        assert 8000 <= defer_delay_ms(10) <= 12000


class TestFinish:
    async def claimed(self, env: Env) -> Any:
        await env.create()
        result = await env.manager.claim(await env.message(), "w1")
        assert isinstance(result, Claimed)
        return result.run

    async def test_complete(self, env: Env) -> None:
        run = await self.claimed(env)
        usage = {"input_tokens": 3, "output_tokens": 2, "llm_calls": 1, "cost_usd": 0.1}
        assert await env.manager.complete(run, "w1", {"message": "hello", "structured": None}, usage)
        stored = env.runs.rows[run.id]
        assert stored.status == "succeeded" and stored.output == {"message": "hello", "structured": None}
        assert stored.last_event_seq == 3
        assert not await env.redis.exists(lease_key(run.id))
        assert await env.redis.zcard(running_key(TENANT)) == 0
        assert await env.redis.zcard(inflight_key(TENANT)) == 0

    async def test_complete_after_cancel_is_noop(self, env: Env) -> None:
        run = await self.claimed(env)
        await env.runs.transition(TENANT, run.id, to="cancelled", allowed_from=["running"], values={})
        assert not await env.manager.complete(run, "w1", {"message": "x", "structured": None}, {})
        assert env.events.types(run.id)[-1] == "run.started"
        assert not await env.redis.exists(lease_key(run.id))

    async def test_retryable_failure_requeues_with_backoff(self, env: Env) -> None:
        run = await self.claimed(env)
        status = await env.manager.fail(run, "w1", RunError("DEPENDENCY_UNAVAILABLE", "db", retryable=True))
        stored = env.runs.rows[run.id]
        assert status == "queued" and stored.attempt == 2 and stored.worker_id is None
        assert env.events.types(run.id)[-1] == "run.recovered"
        assert await env.redis.zcard(DELAYED_KEY) == 1
        assert await env.redis.zcard(inflight_key(TENANT)) == 1

    async def test_retryable_failure_exhausted(self, env: Env) -> None:
        run = await self.claimed(env)
        run = env.runs._replace(run, {"attempt": 3})
        status = await env.manager.fail(run, "w1", RunError("DEPENDENCY_UNAVAILABLE", "db", retryable=True))
        assert status == "failed"
        assert env.events.events[-1][3]["error"]["code"] == "DEPENDENCY_UNAVAILABLE"

    async def test_mark_cancelled(self, env: Env) -> None:
        run = await self.claimed(env)
        await env.manager.mark_cancelled(run, "w1", "user")
        assert env.runs.rows[run.id].status == "cancelled"
        assert env.events.events[-1][3] == {"reason": "user"}


class TestRecover:
    async def test_skip_when_lease_alive(self, env: Env) -> None:
        await env.create()
        msg = await env.message()
        await env.manager.claim(msg, "w1")
        action, _ = await env.manager.recover(msg, "w2")
        assert action == "skip"

    async def test_worker_lost_requeues(self, env: Env) -> None:
        run = (await env.create()).run
        msg = await env.message()
        await env.manager.claim(msg, "w1")
        await env.redis.delete(lease_key(run.id))
        action, new_msg = await env.manager.recover(msg, "w2")
        assert action == "claim" and new_msg.attempt == 2
        assert env.runs.rows[run.id].status == "queued"
        assert env.events.events[-1][3] == {"attempt": 2, "reason": "worker_lost", "error_code": None}
        assert isinstance(await env.manager.claim(new_msg, "w2"), Claimed)

    async def test_worker_lost_exhausted_fails(self, env: Env) -> None:
        run = (await env.create()).run
        msg = await env.message()
        await env.manager.claim(msg, "w1")
        env.runs._replace(env.runs.rows[run.id], {"attempt": 3})
        await env.redis.delete(lease_key(run.id))
        action, _ = await env.manager.recover(msg, "w2")
        assert action == "ack"
        assert env.runs.rows[run.id].error["code"] == "WORKER_LOST"

    async def test_terminal_run_acked(self, env: Env) -> None:
        run = (await env.create()).run
        msg = await env.message()
        await env.manager.cancel_run(principal(), run.id, None)
        assert (await env.manager.recover(msg, "w2"))[0] == "ack"


class TestMaintenance:
    async def test_requeue_orphans(self, env: Env) -> None:
        run = (await env.create()).run
        await env.message()

        async def stale(older_than_s: int, max_rows: int = 500) -> list[StaleRun]:
            return [StaleRun(TENANT, run.id, 1)]

        env.runs.find_stale_queued = stale  # type: ignore[attr-defined]
        maintenance = RunMaintenance(env.runs, env.queue)  # type: ignore[arg-type]
        assert await maintenance.requeue_orphans() == 1
        assert (await env.message()).run_id == run.id

    async def test_clean_inflight_removes_terminal(self, env: Env) -> None:
        run = (await env.create()).run
        env.runs._replace(env.runs.rows[run.id], {"status": RunStatus.SUCCEEDED.value})
        await env.redis.zadd(inflight_key(TENANT), {run.id: 1})

        class Durations:
            async def max_run_duration_s(self, tenant_id: str) -> int:
                return 10

        maintenance = RunMaintenance(env.runs, env.queue)  # type: ignore[arg-type]
        assert await maintenance.clean_inflight(Durations()) == 1
        assert await env.redis.zcard(inflight_key(TENANT)) == 0
