"""Tenant-scoped spreadsheet format profiles drafted by a model (vehicle-service-history step T4).

A row holds one ``FormatProfile`` (as a plain dict: the store does not import workflow code) and its review
state: ``pending`` when drafted, then ``approved`` or ``rejected`` by an admin. Packaged profiles (YAML in the
workflow package) are not stored here; an approved draft that many tenants need is copied there by hand.

TO RECONSIDER: whether pending drafts should be used for detection before review (they are today, so the
same export is not sent to the model twice), and whether approval should also write an audit event.
"""

from __future__ import annotations

from typing import Any

from agent_hub.common.time import utcnow
from agent_hub.store.db import MongoDatabase

APPROVALS = ("pending", "approved", "rejected")
MAX_LIST = 200


def _view(doc: dict[str, Any]) -> dict[str, Any]:
    return {k: v for k, v in doc.items() if k != "_id"}


class FormatProfileStore:
    def __init__(self, db: MongoDatabase) -> None:
        self._db = db

    def _coll(self, tenant_id: str) -> Any:
        return self._db.tenant(tenant_id).coll("format_profiles")

    async def save_draft(
        self, tenant_id: str, profile_id: str, profile: dict[str, Any], source: dict[str, Any]
    ) -> dict[str, Any]:
        """Store a pending draft. A pending or approved row with this id is kept as it is; a rejected one
        is replaced by the new draft (the model was asked again and may have answered differently)."""
        coll = self._coll(tenant_id)
        existing = await coll.find_one({"id": profile_id})
        if existing is not None and existing["approval"] != "rejected":
            return _view(existing)
        values = {
            "approval": "pending",
            "profile": profile,
            "source": source,
            "reviewed_by": None,
            "reviewed_at": None,
            "review_reason": None,
        }
        if existing is None:
            return _view(await coll.insert_one({"id": profile_id, "tenant_id": tenant_id, **values}))
        await coll.update_one({"id": profile_id, "approval": "rejected"}, {"$set": values})
        return _view(await coll.find_one({"id": profile_id}) or {})

    async def get(self, tenant_id: str, profile_id: str) -> dict[str, Any] | None:
        doc = await self._coll(tenant_id).find_one({"id": profile_id})
        return _view(doc) if doc is not None else None

    async def list(
        self, tenant_id: str, approvals: tuple[str, ...] = APPROVALS, *, limit: int = MAX_LIST
    ) -> list[dict[str, Any]]:
        docs = await self._coll(tenant_id).find(
            {"approval": {"$in": list(approvals)}}, sort=[("created_at", -1)], limit=min(limit, MAX_LIST)
        )
        return [_view(d) for d in docs]

    async def review(
        self,
        tenant_id: str,
        profile_id: str,
        approval: str,
        *,
        by: str,
        reason: str | None = None,
        brand: str | None = None,
    ) -> dict[str, Any] | None:
        """Approve or reject a pending draft; ``None`` when there is no pending draft with this id."""
        if approval not in ("approved", "rejected"):
            raise ValueError(f"approval must be approved or rejected, not {approval!r}")
        update: dict[str, Any] = {
            "approval": approval,
            "profile.approval": approval,
            "reviewed_by": by,
            "reviewed_at": utcnow(),
            "review_reason": reason,
        }
        if brand:
            update["profile.brand"] = brand
        doc = await self._coll(tenant_id).find_one_and_update(
            {"id": profile_id, "approval": "pending"}, {"$set": update}
        )
        return _view(doc) if doc is not None else None
