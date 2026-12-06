"""/v1/service-history/reports: read a stored report snapshot and its PDF, tenant-scoped."""

from __future__ import annotations

from collections.abc import AsyncIterator
from datetime import date
from typing import Any

import httpx
import pytest

from agent_hub.api.app import create_app
from agent_hub.workflows.library.vehicle_service_history.rulebook import evaluate
from unit.api.test_tools_api import TENANT, Env, identity

VEHICLE = {"vin": "MA1TA2WA1N2A00001", "make": "Demo", "model": "Sample", "registration_number": "MH12AB1234"}
VISITS = [
    {
        "repair_order_number": "RO1",
        "service_date": "2023-01-10",
        "odometer_reading": 5000,
        "service_type": "Free Service",
        "dealer_code": "D1",
        "dealer_name": "Demo Motors",
        "total_invoice_amount": None,
        "lines": [],
    },
    {
        "repair_order_number": "RO2",
        "service_date": "2024-01-12",
        "odometer_reading": 15000,
        "service_type": "Regular Service",
        "dealer_code": "D1",
        "dealer_name": "Demo Motors",
        "total_invoice_amount": 4200.0,
        "lines": [],
    },
]


class MemoryReports:
    def __init__(self) -> None:
        snap = evaluate(VEHICLE, VISITS, cutoff=date(2026, 12, 1))
        row = {
            **snap,
            "report_id": "VHP-20261201-001",
            "vehicle": VEHICLE,
            "generated_at": "2026-12-01T10:00:00",
        }
        self.rows = {
            (TENANT, "VHP-20261201-001"): row,
            ("ten_other", "VHP-20261201-002"): {**row, "report_id": "VHP-20261201-002"},
        }

    async def report(self, tenant_id: str, report_id: str) -> dict[str, Any] | None:
        return self.rows.get((tenant_id, report_id))


@pytest.fixture
async def client(redis: Any) -> AsyncIterator[httpx.AsyncClient]:
    env = Env(redis)
    env.services.service_history = MemoryReports()  # type: ignore[assignment]
    transport = httpx.ASGITransport(app=create_app(env.services), raise_app_exceptions=False)
    async with httpx.AsyncClient(transport=transport, base_url="http://hub") as c:
        yield c


async def test_report_snapshot_and_pdf(client: httpx.AsyncClient) -> None:
    snap = await client.get("/v1/service-history/reports/VHP-20261201-001", headers=identity())
    assert snap.status_code == 200
    assert snap.json()["metrics"]["DM-001"]["value"] == 2
    pdf = await client.get("/v1/service-history/reports/VHP-20261201-001/pdf", headers=identity())
    assert pdf.status_code == 200
    assert pdf.headers["content-type"] == "application/pdf"
    assert pdf.content.startswith(b"%PDF")
    assert 'filename="VHP-20261201-001.pdf"' in pdf.headers["content-disposition"]


async def test_other_tenants_and_roles_get_nothing(client: httpx.AsyncClient) -> None:
    assert (
        await client.get("/v1/service-history/reports/VHP-20261201-002", headers=identity())
    ).status_code == 404
    assert (
        await client.get("/v1/service-history/reports/VHP-20261201-002/pdf", headers=identity())
    ).status_code == 404
    viewer = identity(roles="crm.viewer")
    assert (
        await client.get("/v1/service-history/reports/VHP-20261201-001", headers=viewer)
    ).status_code == 403


async def test_cors_preflight_is_answered_for_configured_origins(redis: Any) -> None:
    env = Env(redis)
    env.services.settings.cors_origins = "http://localhost:5173"
    transport = httpx.ASGITransport(app=create_app(env.services), raise_app_exceptions=False)
    async with httpx.AsyncClient(transport=transport, base_url="http://hub") as c:
        pre = {
            "origin": "http://localhost:5173",
            "access-control-request-method": "POST",
            "access-control-request-headers": "authorization,x-tenant-id",
        }
        ok = await c.options("/v1/workflows/vehicle-service-history/invoke", headers=pre)
        assert ok.status_code == 200 and ok.headers["access-control-allow-origin"] == "http://localhost:5173"
        bad = await c.options("/v1/workflows/x/invoke", headers={**pre, "origin": "http://evil.test"})
        assert "access-control-allow-origin" not in bad.headers
