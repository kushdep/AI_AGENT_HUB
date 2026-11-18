"""Runs, events and cancellation (LLD 02 sections 3.3-3.6)."""

from __future__ import annotations

from typing import Any

from fastapi import APIRouter, Body, Depends, Header, Query, Request
from fastapi.responses import JSONResponse, Response

from agent_hub.api.deps import get_services, require_principal
from agent_hub.api.idempotency import validate_key
from agent_hub.api.routers.common import decode_cursor, page, start_run
from agent_hub.api.schemas import CancelRun, CreateSessionlessRun
from agent_hub.api.serializers import run_view
from agent_hub.api.services import Services
from agent_hub.api.sse import parse_last_event_id, stream_run_events, wants_sse
from agent_hub.common.errors import ValidationError
from agent_hub.common.pagination import clamp_limit
from agent_hub.common.run_types import RunStatus
from agent_hub.identity.principal import Principal

router = APIRouter(prefix="/v1/runs", tags=["runs"])

MAX_EVENTS_PAGE = 500


@router.post("", status_code=201)
async def create_run(
    body: CreateSessionlessRun,
    request: Request,
    principal: Principal = Depends(require_principal),
    services: Services = Depends(get_services),
    idempotency_key: str | None = Header(default=None, alias="Idempotency-Key"),
) -> Response:
    return await start_run(
        request,
        services,
        principal,
        body,
        agent_id=body.agent_id,
        session_id=None,
        idempotency_key=validate_key(idempotency_key),
    )


@router.get("")
async def list_runs(
    principal: Principal = Depends(require_principal),
    services: Services = Depends(get_services),
    session_id: str | None = Query(default=None),
    status: RunStatus | None = Query(default=None),
    agent_id: str | None = Query(default=None),
    limit: int | None = Query(default=None),
    cursor: str | None = Query(default=None),
) -> dict[str, Any]:
    size = clamp_limit(limit)
    rows = await services.run_store.list(
        principal.tenant_id,
        user_id=None if principal.is_admin else principal.user_id,
        session_id=session_id,
        status=status.value if status else None,
        agent_id=agent_id,
        before_id=decode_cursor(services, principal, cursor),
        limit=size,
    )
    return page(
        services, principal, [run_view(r) for r in rows], rows[-1].id if rows else None, len(rows) == size
    )


@router.get("/{run_id}")
async def get_run(
    run_id: str,
    principal: Principal = Depends(require_principal),
    services: Services = Depends(get_services),
) -> dict[str, Any]:
    return run_view(await services.runs.get_owned(principal, run_id))


@router.get("/{run_id}/events")
async def run_events(
    run_id: str,
    request: Request,
    principal: Principal = Depends(require_principal),
    services: Services = Depends(get_services),
    after_seq: int = Query(default=0, ge=0),
    limit: int = Query(default=MAX_EVENTS_PAGE, ge=1, le=MAX_EVENTS_PAGE),
    last_event_id: str | None = Header(default=None, alias="Last-Event-ID"),
) -> Any:
    run = await services.runs.get_owned(principal, run_id)
    if wants_sse(request.headers.get("accept")):
        resume = parse_last_event_id(last_event_id)
        if last_event_id is not None and resume is None:
            raise ValidationError("Last-Event-ID must be an event seq.")
        return stream_run_events(services, principal, run.id, resume if resume is not None else after_seq)
    events = await services.events.read_range(principal.tenant_id, run.id, after_seq, limit)
    terminal = any(e.terminal for e in events)
    return {
        "data": [e.to_wire() for e in events],
        "next_after_seq": events[-1].seq if events else after_seq,
        "terminal": terminal,
    }


@router.post("/{run_id}/cancel")
async def cancel_run(
    run_id: str,
    principal: Principal = Depends(require_principal),
    services: Services = Depends(get_services),
    body: CancelRun | None = Body(default=None),
) -> JSONResponse:
    result = await services.runs.cancel_run(principal, run_id, body.reason if body else None)
    if result.cancel_requested:
        return JSONResponse(run_view(result.run, cancel_requested=True), status_code=202)
    return JSONResponse(run_view(result.run), status_code=200)
