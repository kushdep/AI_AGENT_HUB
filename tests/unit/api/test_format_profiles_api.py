"""/v1/format-profiles: admins list, read, approve and reject step T4's drafted formats."""

from __future__ import annotations

from collections.abc import AsyncIterator
from typing import Any

import httpx
import pytest

from agent_hub.api.app import create_app
from unit.api.test_tools_api import ADMIN, TENANT, Env, identity


class MemoryDrafts:
    def __init__(self) -> None:
        self.rows: dict[tuple[str, str], dict[str, Any]] = {}

    def add(self, tenant_id: str, profile_id: str, approval: str = "pending") -> None:
        profile = {"id": profile_id, "brand": "Unknown", "fields": [{"name": "Odo Kms"}]}
        self.rows[(tenant_id, profile_id)] = {
            "id": profile_id,
            "approval": approval,
            "profile": profile,
            "source": {"document": "dms.csv", "sheet": "csv"},
        }

    async def list(self, tenant_id: str, approvals: tuple[str, ...], *, limit: int = 200) -> Any:
        return [r for (t, _), r in self.rows.items() if t == tenant_id and r["approval"] in approvals][:limit]

    async def get(self, tenant_id: str, profile_id: str) -> Any:
        return self.rows.get((tenant_id, profile_id))

    async def review(
        self,
        tenant_id: str,
        profile_id: str,
        approval: str,
        *,
        by: str,
        reason: Any = None,
        brand: Any = None,
    ) -> Any:
        row = self.rows.get((tenant_id, profile_id))
        if row is None or row["approval"] != "pending":
            return None
        row.update(approval=approval, reviewed_by=by, review_reason=reason)
        if brand:
            row["profile"]["brand"] = brand
        return row


@pytest.fixture
async def setup(redis: Any) -> AsyncIterator[tuple[httpx.AsyncClient, MemoryDrafts]]:
    env, drafts = Env(redis), MemoryDrafts()
    drafts.add(TENANT, "t4_one")
    drafts.add(TENANT, "t4_done", "approved")
    drafts.add("other", "t4_theirs")
    env.services.format_profiles = drafts  # type: ignore[assignment]
    transport = httpx.ASGITransport(app=create_app(env.services), raise_app_exceptions=False)
    async with httpx.AsyncClient(transport=transport, base_url="http://hub") as client:
        yield client, drafts


async def test_admins_list_and_read_drafts(setup: tuple[httpx.AsyncClient, MemoryDrafts]) -> None:
    client, _ = setup
    listed = await client.get("/v1/format-profiles", headers=ADMIN)
    assert listed.status_code == 200
    assert sorted(d["id"] for d in listed.json()["data"]) == ["t4_done", "t4_one"]  # never another tenant's
    pending = await client.get("/v1/format-profiles?approval=pending", headers=ADMIN)
    assert [(d["id"], d["columns"]) for d in pending.json()["data"]] == [("t4_one", 1)]
    one = await client.get("/v1/format-profiles/t4_one", headers=ADMIN)
    assert one.json()["profile"]["fields"] == [{"name": "Odo Kms"}]
    assert (await client.get("/v1/format-profiles/t4_theirs", headers=ADMIN)).status_code == 404
    assert (await client.get("/v1/format-profiles", headers=identity())).status_code == 403


async def test_approve_and_reject(setup: tuple[httpx.AsyncClient, MemoryDrafts]) -> None:
    client, drafts = setup
    approved = await client.post(
        "/v1/format-profiles/t4_one/approve", json={"brand": "Acme Motors"}, headers=ADMIN
    )
    assert approved.status_code == 200 and approved.json()["approval"] == "approved"
    assert approved.json()["brand"] == "Acme Motors" and drafts.rows[(TENANT, "t4_one")]["reviewed_by"]
    again = await client.post("/v1/format-profiles/t4_one/reject", headers=ADMIN)
    assert again.status_code == 409
    assert (await client.post("/v1/format-profiles/t4_nope/reject", headers=ADMIN)).status_code == 404
    drafts.add(TENANT, "t4_two")
    rejected = await client.post(
        "/v1/format-profiles/t4_two/reject", json={"reason": "km column is wrong"}, headers=ADMIN
    )
    assert (
        rejected.json()["approval"] == "rejected" and rejected.json()["review_reason"] == "km column is wrong"
    )
    forbidden = await client.post("/v1/format-profiles/t4_two/approve", headers=identity())
    assert forbidden.status_code == 403
