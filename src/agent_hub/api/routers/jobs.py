"""Async jobs API: runs with ``mode = async`` (LLD 17 section 3.1)."""

from __future__ import annotations

from typing import Any

from fastapi import APIRouter, Body, Depends, Header, Query, Request
from fastapi.responses import JSONResponse, Response

from agent_hub.api.deps import get_services, require_principal
from agent_hub.api.idempotency import validate_key
from agent_hub.api.routers.common import InputTooLarge, decode_cursor, page
from agent_hub.api.schemas import MAX_MESSAGE_CHARS, CancelRun, CreateJob
from agent_hub.api.serializers import run_view
from agent_hub.api.services import Services
from agent_hub.common.jsonutil import request_hash
from agent_hub.common.pagination import clamp_limit
from agent_hub.common.run_types import RunMode, RunStatus
from agent_hub.identity.principal import Principal

router = APIRouter(prefix="/v1/jobs", tags=["jobs"])


@router.post("", status_code=202)
async def create_job(
    body: CreateJob,
    request: Request,
    principal: Principal = Depends(require_principal),
    services: Services = Depends(get_services),
    idempotency_key: str | None = Header(default=None, alias="Idempotency-Key"),
) -> Response:
    if len(body.input.message) > MAX_MESSAGE_CHARS:
        raise InputTooLarge(f"input.message is limited to {MAX_MESSAGE_CHARS} characters.")
    key = validate_key(idempotency_key)
    body_hash = request_hash(
        {"agent_id": body.agent_id, "session_id": body.session_id, "body": body.model_dump(mode="json")}
    )
    if key:
        stored = await services.idempotency.lookup(principal.tenant_id, "jobs", key, body_hash)
        if stored is not None:
            run_id = stored.body.get("id", "")
            response = JSONResponse(stored.body, status_code=stored.status)
            if run_id:
                response.headers["Location"] = f"/v1/jobs/{run_id}"
            return response
    result = await services.runs.create_job(
        principal,
        agent_id=body.agent_id,
        session_id=body.session_id,
        input=body.input.model_dump(),
        labels=body.labels,
        priority=body.priority,
        deadline_s=body.deadline_s,
        metadata=body.metadata,
        idempotency_key=key,
        request_hash=body_hash,
    )
    view = run_view(result.run)
    status = 200 if result.replayed else 202
    if key and not result.replayed:
        await services.idempotency.save(principal.tenant_id, "jobs", key, body_hash, status, view)
    response = JSONResponse(view, status_code=status)
    response.headers["Location"] = f"/v1/jobs/{result.run.id}"
    return response


@router.get("")
async def list_jobs(
    principal: Principal = Depends(require_principal),
    services: Services = Depends(get_services),
    status: RunStatus | None = Query(default=None),
    agent_id: str | None = Query(default=None),
    label: str | None = Query(default=None),
    limit: int | None = Query(default=None),
    cursor: str | None = Query(default=None),
) -> dict[str, Any]:
    size = clamp_limit(limit)
    rows = await services.run_store.list(
        principal.tenant_id,
        user_id=None if principal.is_admin else principal.user_id,
        status=status.value if status else None,
        agent_id=agent_id,
        mode=RunMode.ASYNC.value,
        label=label,
        before_id=decode_cursor(services, principal, cursor),
        limit=size,
    )
    return page(
        services, principal, [run_view(r) for r in rows], rows[-1].id if rows else None, len(rows) == size
    )


@router.get("/{run_id}")
async def get_job(
    run_id: str,
    principal: Principal = Depends(require_principal),
    services: Services = Depends(get_services),
) -> dict[str, Any]:
    run = await services.runs.get_owned(principal, run_id)
    if run.mode != RunMode.ASYNC.value:
        from agent_hub.common.errors import NotFound

        raise NotFound("job", run_id)
    return run_view(run)


@router.post("/{run_id}/cancel")
async def cancel_job(
    run_id: str,
    principal: Principal = Depends(require_principal),
    services: Services = Depends(get_services),
    body: CancelRun | None = Body(default=None),
) -> JSONResponse:
    run = await services.runs.get_owned(principal, run_id)
    if run.mode != RunMode.ASYNC.value:
        from agent_hub.common.errors import NotFound

        raise NotFound("job", run_id)
    result = await services.runs.cancel_run(principal, run_id, body.reason if body else None)
    if result.cancel_requested:
        return JSONResponse(run_view(result.run, cancel_requested=True), status_code=202)
    return JSONResponse(run_view(result.run), status_code=200)
