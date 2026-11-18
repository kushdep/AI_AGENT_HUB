"""Sessions (LLD 02 section 3.2)."""

from __future__ import annotations

from typing import Any

from fastapi import APIRouter, Depends, Header, Query, Request
from fastapi.responses import JSONResponse, Response

from agent_hub.api.deps import get_services, require_principal
from agent_hub.api.idempotency import validate_key
from agent_hub.api.routers.common import decode_cursor, page, start_run
from agent_hub.api.schemas import CreateRun, CreateSession
from agent_hub.api.serializers import session_view
from agent_hub.api.services import Services
from agent_hub.common.errors import Forbidden, NotFound
from agent_hub.common.jsonutil import request_hash
from agent_hub.common.pagination import clamp_limit
from agent_hub.common.time import to_rfc3339
from agent_hub.identity.principal import Principal
from agent_hub.store.records import SessionRecord

router = APIRouter(prefix="/v1/sessions", tags=["sessions"])


async def _owned_session(services: Services, principal: Principal, session_id: str) -> SessionRecord:
    session = await services.sessions.get(principal.tenant_id, session_id)
    if session is None or (not principal.is_admin and session.user_id != principal.user_id):
        raise NotFound("session", session_id)
    return session


async def _view(services: Services, principal: Principal, session: SessionRecord) -> dict[str, Any]:
    active = await services.run_store.active_for_session(principal.tenant_id, session.id)
    return session_view(session, active.id if active else None)


@router.post("", status_code=201)
async def create_session(
    body: CreateSession,
    principal: Principal = Depends(require_principal),
    services: Services = Depends(get_services),
    idempotency_key: str | None = Header(default=None, alias="Idempotency-Key"),
) -> JSONResponse:
    key = validate_key(idempotency_key)
    body_hash = request_hash(body.model_dump(mode="json"))
    if key:
        stored = await services.idempotency.lookup(principal.tenant_id, "sessions", key, body_hash)
        if stored is not None:
            return JSONResponse(stored.body, status_code=stored.status)
    if await services.agents.get_enabled(principal.tenant_id, body.agent_id) is None:
        raise NotFound("agent", body.agent_id)
    session = await services.sessions.create(
        tenant_id=principal.tenant_id,
        agent_id=body.agent_id,
        user_id=principal.user_id,
        title=body.title,
        metadata=body.metadata,
    )
    view = session_view(session, None)
    if key:
        await services.idempotency.save(principal.tenant_id, "sessions", key, body_hash, 201, view)
    return JSONResponse(view, status_code=201)


@router.get("")
async def list_sessions(
    principal: Principal = Depends(require_principal),
    services: Services = Depends(get_services),
    limit: int | None = Query(default=None),
    cursor: str | None = Query(default=None),
    user_id: str | None = Query(default=None),
) -> dict[str, Any]:
    if user_id is not None and not principal.is_admin and user_id != principal.user_id:
        raise Forbidden("Only tenant admins can list other users' sessions.")
    size = clamp_limit(limit)
    owner = user_id if principal.is_admin else principal.user_id
    rows = await services.sessions.list(
        principal.tenant_id, user_id=owner, before_id=decode_cursor(services, principal, cursor), limit=size
    )
    data = [session_view(s, None) for s in rows]
    return page(services, principal, data, rows[-1].id if rows else None, len(rows) == size)


@router.get("/{session_id}")
async def get_session(
    session_id: str,
    principal: Principal = Depends(require_principal),
    services: Services = Depends(get_services),
) -> dict[str, Any]:
    return await _view(services, principal, await _owned_session(services, principal, session_id))


@router.get("/{session_id}/messages")
async def session_messages(
    session_id: str,
    principal: Principal = Depends(require_principal),
    services: Services = Depends(get_services),
    limit: int | None = Query(default=None),
    cursor: str | None = Query(default=None),
) -> dict[str, Any]:
    """User inputs and final assistant messages rebuilt from runs, oldest first."""
    await _owned_session(services, principal, session_id)
    size = clamp_limit(limit)
    runs = await services.run_store.list(
        principal.tenant_id,
        session_id=session_id,
        after_id=decode_cursor(services, principal, cursor),
        ascending=True,
        limit=size,
    )
    data: list[dict[str, Any]] = []
    for run in runs:
        data.append(
            {
                "run_id": run.id,
                "role": "user",
                "content": run.input.get("message", ""),
                "created_at": to_rfc3339(run.created_at),
            }
        )
        if run.output:
            data.append(
                {
                    "run_id": run.id,
                    "role": "assistant",
                    "content": run.output.get("message", ""),
                    "created_at": to_rfc3339(run.finished_at or run.updated_at),
                }
            )
    return page(services, principal, data, runs[-1].id if runs else None, len(runs) == size)


@router.delete("/{session_id}")
async def archive_session(
    session_id: str,
    principal: Principal = Depends(require_principal),
    services: Services = Depends(get_services),
) -> dict[str, Any]:
    await _owned_session(services, principal, session_id)
    archived = await services.sessions.archive(principal.tenant_id, session_id)
    if archived is None:
        raise NotFound("session", session_id)
    return await _view(services, principal, archived)


@router.post("/{session_id}/runs", status_code=201)
async def create_session_run(
    session_id: str,
    body: CreateRun,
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
        agent_id=None,
        session_id=session_id,
        idempotency_key=validate_key(idempotency_key),
    )
