"""Read a stored vehicle service history report (built by the workflow's ``report`` step).

``GET /v1/service-history/reports/{id}`` returns the frozen snapshot (rulebook metrics, warnings, coverage);
``.../{id}/pdf`` draws the PDF from that snapshot. Nothing is recalculated here, so the PDF always matches the
numbers the workflow returned (rulebook DP-32). Both are scoped to the caller's tenant.
"""

from __future__ import annotations

from typing import Any

from fastapi import APIRouter, Depends
from fastapi.concurrency import run_in_threadpool
from fastapi.responses import Response

from agent_hub.api.deps import get_services, require_role
from agent_hub.api.services import Services
from agent_hub.common.errors import DependencyUnavailable, NotFound
from agent_hub.identity.principal import HubRole, Principal
from agent_hub.store.service_history import ServiceHistoryStore
from agent_hub.workflows.library.vehicle_service_history.report_pdf import render

router = APIRouter(prefix="/v1/service-history", tags=["service-history"])
invoker = require_role(HubRole.TOOL_INVOKER)  # the role that runs the workflow


def _store(services: Services = Depends(get_services)) -> ServiceHistoryStore:
    if services.service_history is None:
        raise DependencyUnavailable("Service-history storage is not configured.")
    return services.service_history


async def _report(report_id: str, principal: Principal, store: ServiceHistoryStore) -> dict[str, Any]:
    doc = await store.report(principal.tenant_id, report_id)
    if doc is None:
        raise NotFound("report", report_id)
    return doc


@router.get("/reports/{report_id}")
async def get_report(
    report_id: str, principal: Principal = Depends(invoker), store: ServiceHistoryStore = Depends(_store)
) -> dict[str, Any]:
    return await _report(report_id, principal, store)


@router.get("/reports/{report_id}/pdf", response_class=Response)
async def get_report_pdf(
    report_id: str, principal: Principal = Depends(invoker), store: ServiceHistoryStore = Depends(_store)
) -> Response:
    doc = await _report(report_id, principal, store)
    pdf = await run_in_threadpool(render, doc)  # reportlab is CPU-bound
    return Response(
        pdf,
        media_type="application/pdf",
        headers={"Content-Disposition": f'inline; filename="{doc["report_id"]}.pdf"'},
    )
