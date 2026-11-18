from __future__ import annotations

import asyncio
from collections.abc import AsyncIterator
from typing import Any

import pytest
from pydantic import ValidationError

from agent_hub.common.errors import DependencyUnavailable
from agent_hub.events.archiver import EventArchiver
from agent_hub.events.envelope import Event, EventType, parse_stream_entry, seq_key, stream_key
from agent_hub.events.fanout import EventFanout, SubscriberOverflow
from agent_hub.events.publisher import DeltaWriter, RedisEventPublisher
from agent_hub.events.reader import EventReader
from fakes import TENANT, FakeEventSink

RUN = "run_01aaaaaaaaaaaaaaaaaaaaaaaa"


@pytest.fixture
def sink() -> FakeEventSink:
    return FakeEventSink()


@pytest.fixture
def publisher(redis: Any, sink: FakeEventSink) -> RedisEventPublisher:
    return RedisEventPublisher(redis, EventArchiver(sink, flush_interval_s=60), ttl_s=100)


async def drain(iterator: AsyncIterator[Event], timeout: float = 3.0) -> list[Event]:
    async def collect() -> list[Event]:
        return [event async for event in iterator]

    return await asyncio.wait_for(collect(), timeout)


class TestEnvelope:
    def test_wire_format(self) -> None:
        _, event = parse_stream_entry(
            RUN,
            b"0-3",
            {
                b"tenant_id": TENANT,
                b"type": b"usage",
                b"ts": b"2026-01-01T00:00:00.000Z",
                b"payload": b'{"a":1}',
            },
        )
        assert event.seq == 3 and event.id == f"{RUN}:3"
        wire = event.to_wire()
        assert wire["ts"] == "2026-01-01T00:00:00.000Z"
        assert "tenant_id" not in wire

    def test_terminal_types(self) -> None:
        assert Event(run_id=RUN, seq=1, type="run.completed", ts="2026-01-01T00:00:00Z", payload={}).terminal
        assert not Event(run_id=RUN, seq=1, type="usage", ts="2026-01-01T00:00:00Z", payload={}).terminal


class TestPublisher:
    async def test_sequential_ids_and_archive(
        self, publisher: RedisEventPublisher, sink: FakeEventSink, redis: Any
    ) -> None:
        assert (
            await publisher.publish(TENANT, RUN, EventType.RUN_QUEUED, {"mode": "stream", "attempt": 1}) == 1
        )
        assert (
            await publisher.publish(TENANT, RUN, EventType.RUN_STARTED, {"attempt": 1, "agent_version": 1})
            == 2
        )
        entries = await redis.xrange(stream_key(RUN))
        assert [e[0] for e in entries] == [b"0-1", b"0-2"]
        tenant, event = parse_stream_entry(RUN, *entries[1])
        assert tenant == TENANT and event.payload == {"attempt": 1, "agent_version": 1}
        await publisher._archiver.flush()  # type: ignore[union-attr]
        assert [r.seq for r in sink.records] == [1, 2]

    async def test_deltas_not_archived(self, publisher: RedisEventPublisher, sink: FakeEventSink) -> None:
        await publisher.publish(TENANT, RUN, EventType.ASSISTANT_DELTA, {"message_id": "m", "text": "hi"})
        await publisher._archiver.flush()  # type: ignore[union-attr]
        assert sink.records == []

    async def test_terminal_flushes_archive_and_sets_ttl(
        self, publisher: RedisEventPublisher, sink: FakeEventSink, redis: Any
    ) -> None:
        await publisher.publish(TENANT, RUN, EventType.RUN_QUEUED, {"mode": "stream", "attempt": 1})
        await publisher.publish(TENANT, RUN, EventType.RUN_CANCELLED, {"reason": "user"})
        assert [r.type for r in sink.records] == ["run.queued", "run.cancelled"]
        assert 0 < await redis.ttl(stream_key(RUN)) <= 100
        assert 0 < await redis.ttl(seq_key(RUN)) <= 100

    async def test_unknown_payload_field_rejected(self, publisher: RedisEventPublisher) -> None:
        with pytest.raises(ValidationError):
            await publisher.publish(TENANT, RUN, EventType.RUN_CANCELLED, {"reason": "x", "extra": 1})

    async def test_redis_outage_raises_dependency_unavailable(self, redis: Any) -> None:
        from redis.exceptions import ConnectionError as RedisConnectionError

        publisher = RedisEventPublisher(redis, None, retry_budget_s=0.05)

        async def broken(**_: Any) -> Any:
            raise RedisConnectionError("down")

        publisher._script = broken  # type: ignore[assignment]
        with pytest.raises(DependencyUnavailable):
            await publisher.publish(TENANT, RUN, EventType.WARNING, {"code": "X", "message": "y"})


class TestDeltaWriter:
    async def test_buffers_until_size_threshold(self, publisher: RedisEventPublisher, redis: Any) -> None:
        writer = DeltaWriter(publisher, TENANT, RUN, "m1", flush_ms=60_000)
        await writer.write("a" * 10)
        assert await redis.xlen(stream_key(RUN)) == 0
        await writer.write("b" * 60)
        assert await redis.xlen(stream_key(RUN)) == 1
        await writer.write("tail")
        await writer.flush()
        entries = await redis.xrange(stream_key(RUN))
        texts = [parse_stream_entry(RUN, *e)[1].payload["text"] for e in entries]
        assert texts == ["a" * 10 + "b" * 60, "tail"]


class TestArchiver:
    async def test_retries_then_succeeds(self, sink: FakeEventSink, publisher: RedisEventPublisher) -> None:
        archiver = EventArchiver(sink, retries=3, retry_delay_s=0)
        sink.fail_times = 2
        publisher._archiver = archiver
        await publisher.publish(TENANT, RUN, EventType.WARNING, {"code": "X", "message": "y"})
        await archiver.flush()
        assert len(sink.records) == 1

    async def test_drops_batch_after_retries(
        self, sink: FakeEventSink, publisher: RedisEventPublisher
    ) -> None:
        archiver = EventArchiver(sink, retries=1, retry_delay_s=0)
        sink.fail_times = 5
        publisher._archiver = archiver
        await publisher.publish(TENANT, RUN, EventType.WARNING, {"code": "X", "message": "y"})
        await archiver.flush()
        assert sink.records == []


class TestReader:
    async def test_reads_from_redis(
        self, publisher: RedisEventPublisher, redis: Any, sink: FakeEventSink
    ) -> None:
        for i in range(3):
            await publisher.publish(TENANT, RUN, EventType.WARNING, {"code": f"W{i}", "message": "m"})
        reader = EventReader(redis, sink)
        events = await reader.read_range(TENANT, RUN, 1)
        assert [e.seq for e in events] == [2, 3]
        assert await reader.read_range(TENANT, RUN, 3) == []

    async def test_other_tenant_sees_nothing(
        self, publisher: RedisEventPublisher, redis: Any, sink: Any
    ) -> None:
        await publisher.publish(TENANT, RUN, EventType.WARNING, {"code": "W", "message": "m"})
        assert await EventReader(redis, sink).read_range("ten_other", RUN, 0) == []

    async def test_falls_back_to_archive_when_trimmed(
        self, publisher: RedisEventPublisher, redis: Any, sink: FakeEventSink
    ) -> None:
        for i in range(4):
            await publisher.publish(TENANT, RUN, EventType.WARNING, {"code": f"W{i}", "message": "m"})
        await publisher._archiver.flush()  # type: ignore[union-attr]
        await redis.xtrim(stream_key(RUN), maxlen=2)  # seq 1-2 gone from Redis
        events = await EventReader(redis, sink).read_range(TENANT, RUN, 0)
        assert [e.seq for e in events] == [1, 2, 3, 4]

    async def test_falls_back_to_archive_when_expired(self, redis: Any, sink: FakeEventSink) -> None:
        publisher = RedisEventPublisher(redis, EventArchiver(sink))
        await publisher.publish(TENANT, RUN, EventType.RUN_CANCELLED, {"reason": None})
        await redis.delete(stream_key(RUN))
        events = await EventReader(redis, sink).read_range(TENANT, RUN, 0)
        assert [e.type for e in events] == ["run.cancelled"]


class TestFanout:
    @pytest.fixture
    async def fanout(self, redis: Any, sink: FakeEventSink) -> AsyncIterator[EventFanout]:
        fanout = EventFanout(redis, EventReader(redis, sink), readers=2, buffer=5, block_ms=50)
        fanout.start()
        yield fanout
        await fanout.stop()

    async def test_backlog_then_live_until_terminal(
        self, fanout: EventFanout, publisher: RedisEventPublisher
    ) -> None:
        await publisher.publish(TENANT, RUN, EventType.RUN_QUEUED, {"mode": "stream", "attempt": 1})
        task = asyncio.create_task(drain(fanout.subscribe(TENANT, RUN, 0)))
        await asyncio.sleep(0.1)
        await publisher.publish(TENANT, RUN, EventType.RUN_STARTED, {"attempt": 1, "agent_version": 1})
        await publisher.publish(TENANT, RUN, EventType.ASSISTANT_DELTA, {"message_id": "m", "text": "hi"})
        await publisher.publish(TENANT, RUN, EventType.RUN_CANCELLED, {"reason": None})
        await publisher.publish(TENANT, RUN, EventType.WARNING, {"code": "late", "message": "after terminal"})
        events = await task
        assert [e.seq for e in events] == [1, 2, 3, 4]
        assert events[-1].type == "run.cancelled"

    async def test_resume_after_seq(self, fanout: EventFanout, publisher: RedisEventPublisher) -> None:
        for _ in range(3):
            await publisher.publish(TENANT, RUN, EventType.WARNING, {"code": "W", "message": "m"})
        await publisher.publish(TENANT, RUN, EventType.RUN_CANCELLED, {"reason": None})
        events = await drain(fanout.subscribe(TENANT, RUN, 2))
        assert [e.seq for e in events] == [3, 4]

    async def test_two_subscribers_same_run(
        self, fanout: EventFanout, publisher: RedisEventPublisher
    ) -> None:
        first = asyncio.create_task(drain(fanout.subscribe(TENANT, RUN, 0)))
        second = asyncio.create_task(drain(fanout.subscribe(TENANT, RUN, 0)))
        await asyncio.sleep(0.1)
        await publisher.publish(TENANT, RUN, EventType.WARNING, {"code": "W", "message": "m"})
        await publisher.publish(TENANT, RUN, EventType.RUN_CANCELLED, {"reason": None})
        assert [e.seq for e in await first] == [1, 2]
        assert [e.seq for e in await second] == [1, 2]

    async def test_other_tenant_receives_nothing(
        self, fanout: EventFanout, publisher: RedisEventPublisher
    ) -> None:
        task = asyncio.create_task(drain(fanout.subscribe("ten_other", RUN, 0), timeout=0.6))
        await asyncio.sleep(0.1)
        await publisher.publish(TENANT, RUN, EventType.RUN_CANCELLED, {"reason": None})
        with pytest.raises(TimeoutError):
            await task

    async def test_slow_subscriber_overflows(
        self, fanout: EventFanout, publisher: RedisEventPublisher
    ) -> None:
        received: list[int] = []

        async def slow_consumer() -> None:
            async for event in fanout.subscribe(TENANT, RUN, 0):
                received.append(event.seq)
                await asyncio.sleep(1)

        task = asyncio.create_task(slow_consumer())
        await asyncio.sleep(0.1)
        for _ in range(20):
            await publisher.publish(TENANT, RUN, EventType.WARNING, {"code": "W", "message": "m"})
        with pytest.raises(SubscriberOverflow):
            await asyncio.wait_for(task, 5)
        assert len(received) < 20
