"""Tool executor and gateway (LLD 12 section 10)."""

from __future__ import annotations

import asyncio
from collections.abc import Awaitable, Callable
from datetime import timedelta
from typing import Any

import fakeredis
import pytest

from agent_hub.audit.models import NullAudit
from agent_hub.common.crypto import KeyRing
from agent_hub.common.errors import IdempotencyKeyReused, InvalidStateTransition
from agent_hub.common.time import utcnow
from agent_hub.common.tool_specs import ExecContext, SideEffect, ToolSource, ToolSpec, args_hash
from agent_hub.policy.grant_token import GrantSigner
from agent_hub.policy.models import Caller, PolicySubject
from agent_hub.store.records import ToolCallRecord
from agent_hub.tools.context import ToolExecContext
from agent_hub.tools.errors import ToolFailure
from agent_hub.tools.executor.breaker import CircuitBreaker, tool_key
from agent_hub.tools.executor.cache import CacheStore
from agent_hub.tools.executor.cancel import CancelRegistry
from agent_hub.tools.executor.limits import ToolLimits
from agent_hub.tools.executor.runner import RunnerConfig, RunnerDeps, ToolRunner
from agent_hub.tools.gateway import ToolGateway, call_values
from agent_hub.tools.queue import DELAYED_KEY, ToolMessage, ToolQueue, lease_key, reply_key, tenant_sem_key
from fakes import TENANT, FakeSettings
from fakes_tools import FakeCredentialRepo, FakeSpecStore, FakeToolCallStore

KEY = "g1:" + "k" * 32
Behaviour = Callable[[ToolSpec, dict[str, Any], ToolExecContext], Awaitable[Any]]


def spec(name: str = "hub.echo", **values: Any) -> ToolSpec:
    base: dict[str, Any] = {
        "name": name,
        "title": name,
        "description": "d",
        "source": ToolSource.NATIVE,
        "input_schema": {"type": "object", "additionalProperties": True},
        "side_effect": SideEffect.READ,
        "idempotent": True,
        "timeout_ms": 5000,
    }
    return ToolSpec(**{**base, **values})


async def echo(_spec: ToolSpec, args: dict[str, Any], _ctx: ToolExecContext) -> Any:
    return {"echo": args}


class ScriptedAdapter:
    def __init__(self, behaviour: Behaviour = echo) -> None:
        self.behaviour = behaviour
        self.calls = 0
        self.started = asyncio.Event()

    async def run(self, s: ToolSpec, args: dict[str, Any], ctx: ToolExecContext) -> Any:
        self.calls += 1
        self.started.set()
        return await self.behaviour(s, args, ctx)


class Harness:
    def __init__(
        self, redis: fakeredis.FakeAsyncRedis, *specs: ToolSpec, behaviour: Behaviour = echo, **cfg: Any
    ):
        self.redis = redis
        self.calls = FakeToolCallStore()
        self.specs = FakeSpecStore(*(specs or (spec(),)))
        self.keyring = KeyRing.parse(KeyRing.generate_spec())
        self.queue = ToolQueue(redis, keyring=self.keyring)
        self.signer = GrantSigner(KEY)
        self.audit = NullAudit()
        self.cancels = CancelRegistry(self.queue)
        self.adapter = ScriptedAdapter(behaviour)
        self.settings = FakeSettings(**cfg.pop("tenant", {}))
        self.breaker = CircuitBreaker(redis)
        self.deps = RunnerDeps(
            calls=self.calls,
            specs=self.specs,
            settings=self.settings,
            credentials=FakeCredentialRepo(),
            queue=self.queue,
            signer=self.signer,
            breaker=self.breaker,
            limits=ToolLimits(self.queue),
            cancels=self.cancels,
            cache=CacheStore(max_entries=100, max_entry_bytes=262144),
            adapters={ToolSource.NATIVE: self.adapter},
            keyring=self.keyring,
            audit=self.audit,
            classify=cfg.pop("classify", lambda s, _a: s.side_effect),
            artifacts=cfg.pop("artifacts", None),
        )
        config = {
            "retry_backoff_s": (0.01, 0.02),
            "retry_min_remaining_s": 0.05,
            "cancel_grace_s": 0.05,
            **cfg,
        }
        self.runner = ToolRunner(self.deps, RunnerConfig(executor_id="ex-1", **config))
        self.gateway = ToolGateway(self.calls, self.queue, audit=self.audit)

    async def start(self) -> Harness:
        await self.queue.ensure_group()
        return self

    def tool(self, name: str = "hub.echo") -> ToolSpec:
        return next(s for s in self.specs.rows if s.name == name)

    def values(
        self, args: dict[str, Any], *, name: str = "hub.echo", key: str = "k1", **kw: Any
    ) -> dict[str, Any]:
        subject = PolicySubject(
            tenant_id=TENANT, user_id="u1", roles=frozenset({"hub.user"}), scopes=frozenset()
        )
        t = self.tool(name)
        return call_values(
            subject,
            Caller(kind="direct"),
            t,
            args,
            idempotency_key=key,
            effect=kw.pop("effect", t.side_effect),
            exec_context=kw.pop("exec_context", ExecContext()),
            request_id="req-1",
            **kw,
        )

    def token(self, record: ToolCallRecord, **override: Any) -> str:
        claims = {
            "tenant_id": record.tenant_id,
            "tool_call_id": record.id,
            "tool": record.tool_name,
            "version": record.tool_version,
            "args_hash": record.args_hash,
            "exec_context_hash": record.exec_context_hash,
            "effect": record.effect_class,
            "ttl_s": 60,
            **override,
        }
        return self.signer.sign(**claims)

    async def submit(self, args: dict[str, Any] | None = None, **kw: Any) -> ToolCallRecord:
        record, _ = await self.gateway.create(self.values(args or {"text": "hi"}, **kw))
        await self.gateway.submit(record, self.token(record), args or {"text": "hi"})
        return record

    async def message(self) -> ToolMessage:
        messages = await self.queue.read("ex-1", count=10, block_ms=0)
        assert messages, "no message on hub:tools"
        return messages[-1]

    async def run_next(self) -> tuple[bool, ToolCallRecord]:
        msg = await self.message()
        acked = await self.runner.handle(msg)
        row = await self.calls.get(TENANT, msg.tool_call_id)
        assert row is not None
        return acked, row


@pytest.fixture
async def h(redis: fakeredis.FakeAsyncRedis) -> Harness:
    return await Harness(redis).start()


# --- happy path and idempotency ------------------------------------------------------------


async def test_success_stores_result_replies_and_audits(h: Harness) -> None:
    await h.submit({"text": "hi"})
    acked, row = await h.run_next()
    assert acked and row.status == "succeeded"
    assert row.result == {"echo": {"text": "hi"}}
    assert row.attempt == 1 and row.duration_ms is not None and row.finished_at is not None
    assert await h.redis.llen(reply_key(row.id)) == 1
    assert 0 < await h.redis.ttl(reply_key(row.id)) <= 600
    assert h.audit.actions() == ["tool.executed"]
    assert not await h.redis.exists(lease_key(row.id))
    assert await h.redis.zcard(tenant_sem_key(TENANT)) == 0


async def test_duplicate_delivery_executes_once(h: Harness) -> None:
    await h.submit()
    msg = await h.message()
    assert await h.runner.handle(msg)
    assert await h.runner.handle(msg)
    assert h.adapter.calls == 1


async def test_replay_with_different_exec_context_is_rejected(h: Harness) -> None:
    await h.gateway.create(h.values({"text": "hi"}))
    with pytest.raises(IdempotencyKeyReused):
        await h.gateway.create(h.values({"text": "hi"}, exec_context=ExecContext(cache="bypass")))
    with pytest.raises(IdempotencyKeyReused):
        await h.gateway.create(h.values({"text": "other"}))


async def test_args_are_stored_redacted_but_executed_unredacted(redis: fakeredis.FakeAsyncRedis) -> None:
    h = await Harness(redis, spec(redact_paths=["/secret"])).start()
    record = await h.submit({"text": "hi", "secret": "s3cr3t"})
    assert record.args == {"text": "hi", "secret": "[REDACTED]"}
    _, row = await h.run_next()
    assert row.result == {"echo": {"text": "hi", "secret": "s3cr3t"}}


async def test_missing_unredacted_args_fail_closed(redis: fakeredis.FakeAsyncRedis) -> None:
    h = await Harness(redis, spec(redact_paths=["/secret"])).start()
    record = await h.submit({"secret": "x"})
    await redis.delete(f"hub:toolargs:{record.id}")
    _, row = await h.run_next()
    assert row.status == "failed" and row.error and row.error["code"] == "TOOL_ARGS_INVALID"
    assert h.adapter.calls == 0


# --- grants -------------------------------------------------------------------------------


async def test_tampered_grant_is_rejected_and_audited(h: Harness) -> None:
    record, _ = await h.gateway.create(h.values({"text": "hi"}))
    token = h.token(record)
    await h.gateway.submit(record, token[:-2] + ("AA" if not token.endswith("AA") else "BB"), {"text": "hi"})
    _, row = await h.run_next()
    assert row.status == "failed" and row.error and row.error["code"] == "TOOL_GRANT_INVALID"
    assert "tool.grant_invalid" in h.audit.actions()
    assert h.adapter.calls == 0


@pytest.mark.parametrize(
    "override",
    [{"args_hash": "0" * 64}, {"exec_context_hash": "0" * 64}, {"effect": "write"}, {"version": 9}],
)
async def test_grant_claims_must_match_the_row(h: Harness, override: dict[str, Any]) -> None:
    record, _ = await h.gateway.create(h.values({"text": "hi"}))
    await h.gateway.submit(record, h.token(record, **override), {"text": "hi"})
    _, row = await h.run_next()
    assert row.error and row.error["code"] == "TOOL_GRANT_INVALID"


async def test_grant_for_another_call_is_rejected(h: Harness) -> None:
    record, _ = await h.gateway.create(h.values({"text": "hi"}))
    await h.gateway.submit(record, h.token(record, tool_call_id="tcl_other"), {"text": "hi"})
    _, row = await h.run_next()
    assert row.error and row.error["code"] == "TOOL_GRANT_INVALID"


async def test_effect_class_is_recomputed_from_args(redis: fakeredis.FakeAsyncRedis) -> None:
    t = spec("crm.op", side_effect=SideEffect.DESTRUCTIVE, effect_classifier="m:f")
    h = await Harness(
        redis,
        t,
        classify=lambda s, a: SideEffect.DESTRUCTIVE if a.get("delete") else SideEffect.WRITE,
    ).start()
    record, _ = await h.gateway.create(h.values({"delete": True}, name="crm.op", effect=SideEffect.WRITE))
    await h.gateway.submit(record, h.token(record), {"delete": True})
    _, row = await h.run_next()
    assert row.error and row.error["code"] == "TOOL_GRANT_INVALID"
    assert h.adapter.calls == 0


# --- deadlines and retries ----------------------------------------------------------------


async def test_deadline_passed_in_queue_fails_without_calling_tool(h: Harness) -> None:
    record = await h.submit()
    await h.calls.update_fields(TENANT, record.id, {"deadline_at": utcnow() - timedelta(seconds=1)})
    _, row = await h.run_next()
    assert row.status == "failed" and row.error
    assert row.error["code"] == "TOOL_TIMEOUT" and row.error["details"]["phase"] == "queued"
    assert h.adapter.calls == 0


async def test_running_deadline_uses_seconds(redis: fakeredis.FakeAsyncRedis) -> None:
    async def slow(_s: ToolSpec, _a: dict[str, Any], _c: ToolExecContext) -> Any:
        await asyncio.sleep(10)

    h = await Harness(redis, spec(timeout_ms=200), behaviour=slow).start()
    await h.submit()
    loop = asyncio.get_running_loop()
    began = loop.time()
    _, row = await h.run_next()
    assert loop.time() - began < 2
    assert row.error and row.error["code"] == "TOOL_TIMEOUT" and row.error["details"]["phase"] == "running"
    assert row.cancel_reason == "deadline"


def flaky(failures: int, code: str = "TOOL_REMOTE_ERROR") -> Behaviour:
    state = {"n": 0}

    async def run(_s: ToolSpec, _a: dict[str, Any], _c: ToolExecContext) -> Any:
        state["n"] += 1
        if state["n"] <= failures:
            raise ToolFailure(code, "upstream 503", retryable=True)
        return {"ok": True}

    return run


async def test_executor_retries_idempotent_transient_failures(redis: fakeredis.FakeAsyncRedis) -> None:
    h = await Harness(redis, behaviour=flaky(2)).start()
    await h.submit()
    _, row = await h.run_next()
    assert row.status == "succeeded" and h.adapter.calls == 3


async def test_retry_owner_tool_is_attempted_once(redis: fakeredis.FakeAsyncRedis) -> None:
    h = await Harness(redis, spec(retry_owner="tool"), behaviour=flaky(1)).start()
    await h.submit()
    _, row = await h.run_next()
    assert row.status == "failed" and h.adapter.calls == 1


async def test_non_idempotent_tools_are_not_retried(redis: fakeredis.FakeAsyncRedis) -> None:
    h = await Harness(redis, spec(idempotent=False), behaviour=flaky(1)).start()
    await h.submit()
    _, row = await h.run_next()
    assert row.status == "failed" and h.adapter.calls == 1


async def test_non_transient_failures_are_not_retried(redis: fakeredis.FakeAsyncRedis) -> None:
    h = await Harness(redis, behaviour=flaky(1, code="TOOL_TARGET_BLOCKED")).start()
    await h.submit()
    _, row = await h.run_next()
    assert row.status == "failed" and h.adapter.calls == 1


async def test_unhandled_exception_becomes_remote_error(redis: fakeredis.FakeAsyncRedis) -> None:
    async def boom(_s: ToolSpec, _a: dict[str, Any], _c: ToolExecContext) -> Any:
        raise RuntimeError("secret detail")

    h = await Harness(redis, behaviour=boom).start()
    await h.submit()
    _, row = await h.run_next()
    assert row.error == {
        "code": "TOOL_REMOTE_ERROR",
        "message": "Tool raised RuntimeError.",
        "retryable": False,
        "details": {},
    }


async def test_failure_payload_is_kept_as_result(redis: fakeredis.FakeAsyncRedis) -> None:
    async def fail(_s: ToolSpec, _a: dict[str, Any], _c: ToolExecContext) -> Any:
        raise ToolFailure("TOOL_UNAVAILABLE", "no provider", payload={"error": "missing_key"})

    h = await Harness(redis, behaviour=fail).start()
    await h.submit()
    _, row = await h.run_next()
    assert row.status == "failed" and row.result == {"error": "missing_key"}


# --- cancellation and shutdown -----------------------------------------------------------


async def blocking(_s: ToolSpec, _a: dict[str, Any], ctx: ToolExecContext) -> Any:
    await asyncio.sleep(10)
    return {"late": True}


async def test_cancel_before_start(h: Harness) -> None:
    record = await h.submit()
    cancelled = await h.gateway.cancel(TENANT, record.id, "user", interruptible=False)
    assert cancelled.status == "cancelled" and cancelled.cancel_reason == "user"
    _, row = await h.run_next()
    assert row.status == "cancelled" and h.adapter.calls == 0


async def test_cancel_during_interruptible_execution(redis: fakeredis.FakeAsyncRedis) -> None:
    h = await Harness(redis, spec(interruptible=True), behaviour=blocking).start()
    record = await h.submit()
    msg = await h.message()
    task = asyncio.create_task(h.runner.handle(msg))
    await asyncio.wait_for(h.adapter.started.wait(), 1)
    await h.gateway.cancel(TENANT, record.id, "user", interruptible=True)
    h.cancels.signal(record.id, "user")
    assert await asyncio.wait_for(task, 2)
    row = await h.calls.get(TENANT, record.id)
    assert row is not None and row.status == "cancelled" and row.cancel_reason == "user"
    assert row.error and row.error["code"] == "TOOL_CANCELLED"
    assert "tool.cancel_requested" in h.audit.actions()


async def test_non_interruptible_running_call_cannot_be_cancelled(redis: fakeredis.FakeAsyncRedis) -> None:
    async def short(_s: ToolSpec, _a: dict[str, Any], _c: ToolExecContext) -> Any:
        await asyncio.sleep(0.1)
        return {"done": True}

    h = await Harness(redis, behaviour=short).start()
    record = await h.submit()
    msg = await h.message()
    task = asyncio.create_task(h.runner.handle(msg))
    await asyncio.wait_for(h.adapter.started.wait(), 1)
    with pytest.raises(InvalidStateTransition):
        await h.gateway.cancel(TENANT, record.id, "user", interruptible=False)
    h.cancels.signal(record.id, "run")
    await task
    row = await h.calls.get(TENANT, record.id)
    assert row is not None and row.status == "succeeded"


async def test_cancel_after_success_keeps_the_outcome(h: Harness) -> None:
    record = await h.submit()
    await h.run_next()
    with pytest.raises(InvalidStateTransition):
        await h.gateway.cancel(TENANT, record.id, "user", interruptible=True)
    row = await h.calls.get(TENANT, record.id)
    assert row is not None and row.status == "succeeded"


async def test_shutdown_abandons_without_terminal_write(redis: fakeredis.FakeAsyncRedis) -> None:
    h = await Harness(redis, behaviour=blocking).start()
    record = await h.submit()
    msg = await h.message()
    task = asyncio.create_task(h.runner.handle(msg))
    await asyncio.wait_for(h.adapter.started.wait(), 1)
    h.cancels.shutdown_all()
    assert await asyncio.wait_for(task, 2) is False
    row = await h.calls.get(TENANT, record.id)
    assert row is not None and row.status == "running" and row.finished_at is None
    assert not await redis.exists(lease_key(record.id))
    assert not await redis.exists(reply_key(record.id))


async def test_redelivery_after_crash_reruns_idempotent_tool(h: Harness) -> None:
    record = await h.submit()
    await h.calls.start_attempt(TENANT, record.id, 0)
    _, row = await h.run_next()
    assert row.status == "succeeded" and row.attempt == 2 and h.adapter.calls == 1


async def test_redelivery_after_crash_marks_non_idempotent_unknown(redis: fakeredis.FakeAsyncRedis) -> None:
    h = await Harness(redis, spec(idempotent=False)).start()
    record = await h.submit()
    await h.calls.start_attempt(TENANT, record.id, 0)
    _, row = await h.run_next()
    assert row.error and row.error["code"] == "TOOL_OUTCOME_UNKNOWN"
    assert h.adapter.calls == 0


async def test_live_lease_means_another_executor_owns_the_call(h: Harness) -> None:
    record = await h.submit()
    await h.calls.start_attempt(TENANT, record.id, 0)
    await h.queue.acquire_lease(record.id, "ex-other", 60)
    acked, row = await h.run_next()
    assert acked and row.status == "running" and h.adapter.calls == 0


# --- limits and breaker -------------------------------------------------------------------


async def test_tenant_limit_defers_instead_of_dropping(redis: fakeredis.FakeAsyncRedis) -> None:
    h = await Harness(redis, tenant={"max_concurrent_tool_calls": 1}).start()
    await h.queue.acquire_sem(tenant_sem_key(TENANT), "tcl_busy", 1, 60_000)
    record = await h.submit()
    acked, row = await h.run_next()
    assert acked and row.status == "queued" and h.adapter.calls == 0
    assert await redis.zcard(DELAYED_KEY) == 1
    await h.queue.release_sem(tenant_sem_key(TENANT), "tcl_busy")
    await redis.zadd(DELAYED_KEY, {(await redis.zrange(DELAYED_KEY, 0, 0))[0]: 0})
    assert await h.queue.move_due() == 1
    _, row = await h.run_next()
    assert row.id == record.id and row.status == "succeeded"


async def test_open_breaker_fails_fast(h: Harness) -> None:
    for _ in range(5):
        await h.breaker.record(tool_key("hub.echo"), ok=False)
    await h.submit()
    _, row = await h.run_next()
    assert row.error and row.error["code"] == "TOOL_CIRCUIT_OPEN" and h.adapter.calls == 0


async def test_transient_failures_feed_the_breaker(redis: fakeredis.FakeAsyncRedis) -> None:
    h = await Harness(redis, spec(retry_owner="tool"), behaviour=flaky(100)).start()
    for i in range(5):
        await h.submit(key=f"k{i}")
        await h.run_next()
    assert await h.breaker.state(tool_key("hub.echo")) == "open"


# --- results ------------------------------------------------------------------------------


@pytest.mark.parametrize(("size", "status"), [(65536, "succeeded"), (65537, "failed")])
async def test_inline_limit_boundary(redis: fakeredis.FakeAsyncRedis, size: int, status: str) -> None:
    # A JSON string serializes as the text plus two quote bytes.
    h = await Harness(redis, behaviour=lambda *_: _const("a" * (size - 2))).start()
    await h.submit()
    _, row = await h.run_next()
    assert row.status == status
    if status == "failed":
        assert row.error and row.error["code"] == "TOOL_RESULT_TOO_LARGE"
        assert row.error["details"] == {"size_bytes": 65537, "limit_bytes": 65536}


async def test_multibyte_characters_are_measured_in_bytes(redis: fakeredis.FakeAsyncRedis) -> None:
    h = await Harness(redis, behaviour=lambda *_: _const("é" * 32768)).start()
    await h.submit()
    _, row = await h.run_next()
    assert row.error and row.error["code"] == "TOOL_RESULT_TOO_LARGE"
    assert row.error["details"]["size_bytes"] == 65538


async def _const(value: Any) -> Any:
    return value


class FakeArtifacts:
    def __init__(self) -> None:
        self.saved: list[tuple[str, bytes, str]] = []

    async def put(self, name: str, data: bytes, content_type: str) -> str:
        self.saved.append((name, data, content_type))
        return "art_01aaaaaaaaaaaaaaaaaaaaaaaa"

    async def read(self, artifact_id: str, offset: int = 0, limit: int | None = None) -> bytes:
        return b""

    async def read_spill(self, artifact_id: str, *, offset: int, limit: int) -> tuple[str, str, str]:
        raise NotImplementedError("spill not used in this fake")


async def test_large_result_becomes_artifact_when_enabled(redis: fakeredis.FakeAsyncRedis) -> None:
    store = FakeArtifacts()
    h = await Harness(redis, behaviour=lambda *_: _const("a" * 70000), artifacts=lambda _row: store).start()
    await h.submit()
    _, row = await h.run_next()
    assert row.status == "succeeded" and row.result is None
    assert row.result_ref == "art_01aaaaaaaaaaaaaaaaaaaaaaaa"
    assert store.saved[0][0] == "result.json" and store.saved[0][2] == "application/json"


async def test_output_schema_mismatch(redis: fakeredis.FakeAsyncRedis) -> None:
    schema = {"type": "object", "properties": {"n": {"type": "integer"}}, "required": ["n"]}
    h = await Harness(redis, spec(output_schema=schema), behaviour=lambda *_: _const({"n": "x"})).start()
    await h.submit()
    _, row = await h.run_next()
    assert (
        row.error and row.error["code"] == "TOOL_OUTPUT_INVALID" and row.error["details"]["pointer"] == "/n"
    )


# --- gateway waiting ------------------------------------------------------------------------


async def test_invoke_waits_for_the_executor(h: Harness) -> None:
    subject = PolicySubject(tenant_id=TENANT, user_id="u1", roles=frozenset({"hub.user"}), scopes=frozenset())
    t = h.tool()

    async def execute_when_queued() -> None:
        while True:
            messages = await h.queue.read("ex-1", count=1, block_ms=0)
            if messages:
                await h.runner.handle(messages[0])
                return
            await asyncio.sleep(0.01)

    worker = asyncio.create_task(execute_when_queued())
    record_id = "tcl_01aaaaaaaaaaaaaaaaaaaaaaaa"
    from agent_hub.common.tool_specs import args_hash

    token = h.signer.sign(
        tenant_id=TENANT,
        tool_call_id=record_id,
        tool=t.name,
        version=t.version,
        args_hash=args_hash({"text": "x"}),
        exec_context_hash=ExecContext().hash(),
        effect="read",
        ttl_s=60,
    )
    result = await h.gateway.invoke(
        subject,
        Caller(kind="direct"),
        t,
        {"text": "x"},
        idempotency_key="direct:u1:a",
        grant_token=token,
        wait_ms=2000,
        effect=SideEffect.READ,
        tool_call_id=record_id,
    )
    await worker
    assert result.status == "succeeded" and result.result == {"echo": {"text": "x"}}
    again = await h.gateway.invoke(
        subject,
        Caller(kind="direct"),
        t,
        {"text": "x"},
        idempotency_key="direct:u1:a",
        grant_token=token,
        wait_ms=10,
        effect=SideEffect.READ,
    )
    assert again.status == "succeeded" and h.adapter.calls == 1


async def test_wait_timeout_reports_running(h: Harness) -> None:
    record = await h.submit()
    result = await h.gateway.wait(record, 50)
    assert result.status == "running"


async def test_enqueue_approved_sets_a_fresh_deadline(h: Harness) -> None:
    record, _ = await h.gateway.create(h.values({"text": "hi"}, status="pending_approval"))
    assert record.deadline_at is None
    queued = await h.gateway.enqueue_approved(
        TENANT,
        record.id,
        grant_token=h.token(record),
        tool=h.tool("hub.echo"),
        args={"text": "hi"},
        effect=SideEffect.READ,
    )
    assert queued.status == "queued" and queued.deadline_at is not None
    _, row = await h.run_next()
    assert row.status == "succeeded"


async def test_enqueue_approved_stores_edited_args(h: Harness) -> None:
    record, _ = await h.gateway.create(h.values({"text": "draft"}, status="pending_approval"))
    edited = {"text": "final"}
    expected = record.__class__(**{**record.__dict__, "args_hash": args_hash(edited)})
    queued = await h.gateway.enqueue_approved(
        TENANT,
        record.id,
        grant_token=h.token(expected),
        tool=h.tool("hub.echo"),
        args=edited,
        effect=SideEffect.READ,
    )
    assert queued.args == edited and queued.args_hash == args_hash(edited)
    _, row = await h.run_next()
    assert row.status == "succeeded" and row.result == {"echo": edited}
