"""Review spreadsheet format profiles drafted by a model (vehicle-service-history step T4).

``GET /v1/format-profiles`` lists the tenant's drafts (``?approval=pending`` to filter), ``GET .../{id}``
shows one with its column mapping, and ``POST .../{id}/approve`` or ``.../{id}/reject`` decides a pending one.
Approved and pending drafts are used by ``vehicle.read_table`` for that tenant; rejected ones are not.

TO RECONSIDER: approve/reject are not written to the audit log yet, and there is no edit endpoint (a wrong
column mapping is rejected and the next upload drafts it again).
"""

from __future__ import annotations

from typing import Any, Literal

from fastapi import APIRouter, Depends, Query
from pydantic import BaseModel, ConfigDict, Field

from agent_hub.api.deps import get_services, require_role
from agent_hub.api.services import Services
from agent_hub.common.errors import Conflict, DependencyUnavailable, NotFound
from agent_hub.identity.principal import HubRole, Principal
from agent_hub.store.format_profiles import APPROVALS, MAX_LIST, FormatProfileStore

router = APIRouter(prefix="/v1", tags=["format-profiles"])
admin = require_role(HubRole.ADMIN)


class ReviewBody(BaseModel):
    model_config = ConfigDict(extra="forbid")

    reason: str | None = Field(default=None, max_length=1000)
    brand: str | None = Field(default=None, min_length=1, max_length=100, description="Set on approval")


def _store(services: Services = Depends(get_services)) -> FormatProfileStore:
    if services.format_profiles is None:
        raise DependencyUnavailable("Format profile storage is not configured.")
    return services.format_profiles


def _view(doc: dict[str, Any], *, full: bool = False) -> dict[str, Any]:
    profile = doc.get("profile") or {}
    view = {
        "id": doc["id"],
        "approval": doc["approval"],
        "brand": profile.get("brand"),
        "title": profile.get("title"),
        "columns": len(profile.get("fields") or []),
        "source": doc.get("source") or {},
        "created_at": doc.get("created_at"),
        "reviewed_by": doc.get("reviewed_by"),
        "reviewed_at": doc.get("reviewed_at"),
        "review_reason": doc.get("review_reason"),
    }
    if full:
        view["profile"] = profile
    return view


@router.get("/format-profiles")
async def list_format_profiles(
    approval: Literal["pending", "approved", "rejected"] | None = Query(default=None),
    limit: int = Query(default=50, ge=1, le=MAX_LIST),
    principal: Principal = Depends(admin),
    store: FormatProfileStore = Depends(_store),
) -> dict[str, Any]:
    docs = await store.list(principal.tenant_id, (approval,) if approval else APPROVALS, limit=limit)
    return {"data": [_view(d) for d in docs]}


@router.get("/format-profiles/{profile_id}")
async def get_format_profile(
    profile_id: str, principal: Principal = Depends(admin), store: FormatProfileStore = Depends(_store)
) -> dict[str, Any]:
    doc = await store.get(principal.tenant_id, profile_id)
    if doc is None:
        raise NotFound("format_profile", profile_id)
    return _view(doc, full=True)


async def _review(
    store: FormatProfileStore, principal: Principal, profile_id: str, approval: str, body: ReviewBody
) -> dict[str, Any]:
    doc = await store.review(
        principal.tenant_id,
        profile_id,
        approval,
        by=principal.user_id,
        reason=body.reason,
        brand=body.brand if approval == "approved" else None,
    )
    if doc is not None:
        return _view(doc, full=True)
    existing = await store.get(principal.tenant_id, profile_id)
    if existing is None:
        raise NotFound("format_profile", profile_id)
    raise Conflict(f"Format profile {profile_id} is already {existing['approval']}.")


@router.post("/format-profiles/{profile_id}/approve")
async def approve_format_profile(
    profile_id: str,
    body: ReviewBody | None = None,
    principal: Principal = Depends(admin),
    store: FormatProfileStore = Depends(_store),
) -> dict[str, Any]:
    return await _review(store, principal, profile_id, "approved", body or ReviewBody())


@router.post("/format-profiles/{profile_id}/reject")
async def reject_format_profile(
    profile_id: str,
    body: ReviewBody | None = None,
    principal: Principal = Depends(admin),
    store: FormatProfileStore = Depends(_store),
) -> dict[str, Any]:
    return await _review(store, principal, profile_id, "rejected", body or ReviewBody())
