"""SSE relay of run events (LLD 02 section 3.5)."""

from __future__ import annotations

import contextlib
from collections.abc import AsyncIterator
from typing import Any

from sse_starlette import EventSourceResponse, ServerSentEvent

from agent_hub.api.services import Services
from agent_hub.common.errors import DependencyUnavailable
from agent_hub.events.fanout import SubscriberOverflow
from agent_hub.identity.principal import Principal
from agent_hub.observability.logging import get_logger
from agent_hub.observability.metrics import sse_connections, sse_events_sent_total
from agent_hub.observability.tracing import span

log = get_logger(__name__)

SSE_HEADERS = {"Cache-Control": "no-cache", "X-Accel-Buffering": "no", "Connection": "keep-alive"}


def wants_sse(accept: str | None) -> bool:
    return bool(accept and "text/event-stream" in accept)


def parse_last_event_id(value: str | None) -> int | None:
    if value is None:
        return None
    candidate = value.rsplit(":", 1)[-1].strip()
    return int(candidate) if candidate.isdigit() else None


def stream_run_events(
    services: Services,
    principal: Principal,
    run_id: str,
    after_seq: int,
    *,
    cancel_on_disconnect: bool = False,
    status_code: int = 200,
) -> EventSourceResponse:
    if services.sse_open >= services.settings.sse_max_connections:
        raise DependencyUnavailable("Too many open event streams on this replica.")

    async def generator() -> AsyncIterator[ServerSentEvent | dict[str, Any]]:
        services.sse_open += 1
        sse_connections.inc()
        terminal = False
        sent = 0
        with span(
            "hub.sse.stream", tenant_id=principal.tenant_id, run_id=run_id, request_id=principal.request_id
        ) as current:
            try:
                async for event in services.fanout.subscribe(principal.tenant_id, run_id, after_seq):
                    sent += 1
                    sse_events_sent_total.inc()
                    yield ServerSentEvent(id=str(event.seq), event=event.type, data=event.to_json())
                    if event.terminal:
                        terminal = True
            except SubscriberOverflow:
                yield ServerSentEvent(comment="overflow")
            finally:
                current.set_attribute("hub.events_sent", sent)
                services.sse_open -= 1
                sse_connections.dec()
                if cancel_on_disconnect and not terminal:
                    with contextlib.suppress(Exception):
                        await services.runs.cancel_run(principal, run_id, "client disconnected")

    return EventSourceResponse(
        generator(),
        status_code=status_code,
        headers=SSE_HEADERS,
        ping=int(services.settings.sse_heartbeat_s),
        ping_message_factory=lambda: ServerSentEvent(comment="ping"),
    )
