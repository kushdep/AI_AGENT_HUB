"""Helpers shared by routers: run creation response and pagination."""

from __future__ import annotations

from typing import Any

from fastapi import Request
from fastapi.responses import JSONResponse, Response

from agent_hub.api.schemas import MAX_MESSAGE_CHARS, CreateRun
from agent_hub.api.serializers import run_view
from agent_hub.api.services import Services
from agent_hub.api.sse import stream_run_events, wants_sse
from agent_hub.common.errors import HubError
from agent_hub.common.jsonutil import request_hash
from agent_hub.common.pagination import Cursor
from agent_hub.common.run_types import RunMode
from agent_hub.identity.principal import Principal


class InputTooLarge(HubError):
    code = "INPUT_TOO_LARGE"
    status = 422


def decode_cursor(services: Services, principal: Principal, cursor: str | None) -> str | None:
    return services.cursors.decode(principal.tenant_id, cursor).id if cursor else None


def page(
    services: Services, principal: Principal, data: list[dict[str, Any]], last_id: str | None, full: bool
) -> dict[str, Any]:
    next_cursor = (
        services.cursors.encode(principal.tenant_id, Cursor(id=last_id)) if full and last_id else None
    )
    return {"data": data, "next_cursor": next_cursor}


async def start_run(
    request: Request,
    services: Services,
    principal: Principal,
    body: CreateRun,
    *,
    agent_id: str | None,
    session_id: str | None,
    idempotency_key: str | None,
) -> Response:
    if len(body.input.message) > MAX_MESSAGE_CHARS:
        raise InputTooLarge(f"input.message is limited to {MAX_MESSAGE_CHARS} characters.")
    body_hash = request_hash(
        {"session_id": session_id, "agent_id": agent_id, "body": body.model_dump(mode="json")}
    )
    result = await services.runs.create_run(
        principal,
        agent_id=agent_id,
        session_id=session_id,
        input=body.input.model_dump(),
        mode=RunMode.STREAM,
        metadata=body.metadata,
        idempotency_key=idempotency_key,
        request_hash=body_hash,
    )
    if wants_sse(request.headers.get("accept")):
        # A replay streams the original run from seq 0.
        return stream_run_events(
            services, principal, result.run.id, 0, cancel_on_disconnect=body.options.cancel_on_disconnect
        )
    return JSONResponse(run_view(result.run), status_code=200 if result.replayed else 201)
