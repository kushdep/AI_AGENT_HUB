"""The shared Redis client must outlast every consumer's XREADGROUP/XREAD block."""

from __future__ import annotations

import inspect

import pytest

from agent_hub.common.redis_client import REDIS_CONNECT_TIMEOUT_S, REDIS_SOCKET_TIMEOUT_S, connect_redis
from agent_hub.events.fanout import EventFanout
from agent_hub.tools.executor.consumer import ToolConsumer
from agent_hub.webhooks.dispatcher.consumer import WebhookConsumer
from agent_hub.worker.consumer import Consumer as RunConsumer


async def test_connect_redis_sets_timeouts() -> None:
    client = connect_redis("redis://localhost:6379/0")
    try:
        kwargs = client.connection_pool.connection_kwargs
        assert kwargs["socket_timeout"] == REDIS_SOCKET_TIMEOUT_S
        assert kwargs["socket_connect_timeout"] == REDIS_CONNECT_TIMEOUT_S
    finally:
        await client.aclose()


@pytest.mark.parametrize("consumer", [RunConsumer, ToolConsumer, WebhookConsumer, EventFanout])
def test_socket_timeout_exceeds_default_block(consumer: type) -> None:
    block_ms = inspect.signature(consumer.__init__).parameters["block_ms"].default
    # Leave headroom for network and server latency on top of the block itself.
    assert block_ms * 2 <= REDIS_SOCKET_TIMEOUT_S * 1000
