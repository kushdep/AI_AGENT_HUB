"""vehicle.save_history and vehicle.build_report against an in-memory service-history store."""

from __future__ import annotations

from typing import Any

import pytest

from agent_hub.store.service_history import NoVehicleId, _to_bson_dates, fit, plain, schemas, vehicle_key
from agent_hub.tools.context import ToolExecContext
from agent_hub.tools.errors import ToolFailure
from agent_hub.workflows.library.vehicle_service_history.report_tools import (
    BuildReportArgs,
    SaveHistoryArgs,
    build_report,
    save_history,
)

VIN = "WAUZDE8U1EY002099"


class MemoryHistory:
    """Keeps the newest copy of each visit by event key, like the Mongo upsert."""

    def __init__(self) -> None:
        self.vehicles: dict[str, dict[str, Any]] = {}
        self.visits_by_key: dict[tuple[str, str], dict[str, Any]] = {}
        self.documents: list[dict[str, Any]] = []
        self.reports: dict[str, dict[str, Any]] = {}

    async def save(
        self,
        tenant_id: str,
        vehicle: dict[str, Any],
        visits: list[dict[str, Any]],
        documents: list[dict[str, Any]],
    ) -> dict[str, Any]:
        vin, reg = vehicle_key(vehicle)
        if not (vin or reg):
            raise NoVehicleId("no id")
        vehicle_id = f"veh_{vin or reg}"
        self.vehicles[vehicle_id] = {"id": vehicle_id, **vehicle}
        self.documents += documents
        ids = []
        for v in visits:
            key = (vehicle_id, v["event_key"])
            self.visits_by_key[key] = {
                **v,
                "id": self.visits_by_key.get(key, {}).get("id", f"vis_{len(self.visits_by_key)}"),
            }
            ids.append(self.visits_by_key[key]["id"])
        return {"vehicle_id": vehicle_id, "visit_ids": ids, "document_ids": {}, "dropped": []}

    async def vehicle(self, tenant_id: str, vehicle_id: str) -> dict[str, Any] | None:
        return self.vehicles.get(vehicle_id)

    async def visits(self, tenant_id: str, vehicle_id: str) -> list[dict[str, Any]]:
        return [v for (vid, _), v in self.visits_by_key.items() if vid == vehicle_id]

    async def add_report(self, tenant_id: str, report: dict[str, Any]) -> str:
        report_id = f"VHP-20261205-{len(self.reports) + 1:03d}"
        self.reports[report_id] = report
        return report_id


def history(*visits: dict[str, Any], vin: str | None = VIN) -> dict[str, Any]:
    return {
        "vehicle": {"vin": vin, "make": "Audi", "model": "Q3", "model_year": 2014},
        "service_visits": list(visits),
        "documents": [{"document": "Audi.xlsx", "file_id": "fil_1", "kind": "xlsx", "status": "success"}],
        "review": [
            {
                "severity": "error",
                "code": "BILL_TOTAL_MISMATCH",
                "path": "service_visits[0]",
                "message": "lines do not add up",
                "source": [{"document": "Audi.xlsx"}],
            }
        ],
        "extras": {},
    }


def visit(ro: str, day: str, km: int, amount: float | None = 1000.0) -> dict[str, Any]:
    return {
        "repair_order_number": ro,
        "service_date": day,
        "odometer_reading": km,
        "dealer_code": "30505",
        "service_type": "Regular Service",
        "total_invoice_amount": amount,
        "lines": [],
        "source": [{"document": "Audi.xlsx"}],
    }


@pytest.fixture
def ctx() -> ToolExecContext:
    return ToolExecContext(
        tenant_id="t1", user_id="u1", tool_call_id="tcl_1", service_history=MemoryHistory()
    )


async def test_save_then_report_counts_earlier_uploads_once(ctx: ToolExecContext) -> None:
    first = await save_history(
        SaveHistoryArgs(
            history=history(visit("RO1", "2024-01-01", 10000)),
            uploads=[{"file_id": "fil_1", "size": 10, "content_type": "x"}],
        ),
        ctx,
    )
    assert first["needs_review"] is True  # the error review item names this file
    doc = ctx.service_history.documents[0]  # type: ignore[union-attr]
    assert (doc["status"], doc["visits_found"], doc["size_bytes"]) == ("needs_review", 1, 10)
    # A second file for the same car repeats RO1 (with a corrected amount) and adds RO2.
    second = await save_history(
        SaveHistoryArgs(
            history=history(visit("RO1", "2024-01-01", 10000, 1200.0), visit("RO2", "2024-07-01", 20000))
        ),
        ctx,
    )
    assert second["vehicle_id"] == first["vehicle_id"]
    report = await build_report(BuildReportArgs(vehicle_id=second["vehicle_id"]), ctx)
    assert report["report_id"] == "VHP-20261205-001"
    assert report["pdf_url"] == "/v1/service-history/reports/VHP-20261205-001/pdf"
    assert report["metrics"]["DM-001"]["value"] == 2
    assert report["metrics"]["DM-017"]["value"] == 2200  # RO1's corrected amount, not both copies
    stored = ctx.service_history.reports["VHP-20261205-001"]  # type: ignore[union-attr]
    assert len(stored["visit_ids"]) == 2 and stored["vehicle"]["make"] == "Audi"
    assert set(stored["metrics"]) >= {"DM-001", "DM-027", "DM-054"}


async def test_no_vehicle_id_fails_the_step(ctx: ToolExecContext) -> None:
    with pytest.raises(ToolFailure) as caught:
        await save_history(
            SaveHistoryArgs(history=history(visit("RO1", "2024-01-01", 1), vin="NOT-A-VIN")), ctx
        )
    assert caught.value.code == "NO_VEHICLE_ID"


async def test_unknown_vehicle_and_missing_store(ctx: ToolExecContext) -> None:
    with pytest.raises(ToolFailure) as caught:
        await build_report(BuildReportArgs(vehicle_id="veh_missing"), ctx)
    assert caught.value.code == "NOT_FOUND"
    bare = ToolExecContext(tenant_id="t1", user_id="u1", tool_call_id="tcl_1")
    with pytest.raises(ToolFailure) as caught:
        await build_report(BuildReportArgs(vehicle_id="x"), bare)
    assert caught.value.code == "DEPENDENCY_UNAVAILABLE"


def test_fit_keeps_the_save_from_failing_on_one_bad_value() -> None:
    dropped: list[str] = []
    visit_schema = schemas()["service_visits"]["schema"]
    doc = fit(
        visit_schema,
        {
            "service_type": "Tune-up",
            "dealer_city": "x" * 80,
            "odometer_reading": -5,
            "key_work": ["a", "b", "c", "d"],
            "lines": [{"component": "Flux Capacitor"}],
        },
        "service_visits",
        dropped,
    )
    assert doc == {
        "service_type": None,
        "dealer_city": "x" * 50,
        "odometer_reading": None,
        "key_work": ["a", "b", "c"],
        "lines": [{"component": None}],
    }
    assert len(dropped) == 5
    assert vehicle_key({"vin": "wauzde8u1ey00209i", "registration_number": "mh 12-ab 1234"}) == (
        None,
        "MH12AB1234",
    )


def test_plain_turns_bson_values_into_json() -> None:
    from datetime import UTC, datetime

    from bson import ObjectId

    oid = ObjectId()
    when = datetime(2024, 1, 2, tzinfo=UTC)
    assert plain({"_id": oid, "service_date": when, "created_at": when, "visit_ids": [oid]}) == {
        "id": str(oid),
        "service_date": "2024-01-02",
        "created_at": when.isoformat(),
        "visit_ids": [str(oid)],
    }


def test_field_origins_survive_fit_and_date_conversion() -> None:
    """A real file gave fuel_type an origin outside the list and an origin for registration_date: neither may
    become null, or the validator refuses the whole vehicle."""
    dropped: list[str] = []
    vehicle = {
        "vin": "MA1TA2WA1N2A00001",
        "registration_date": "2021-03-04",
        "field_origins": {"registration_date": "service_record", "fuel_type": "model_name"},
    }
    out = _to_bson_dates(fit(schemas()["vehicles"]["schema"], vehicle, "vehicles", dropped))
    assert out["field_origins"] == {"registration_date": "service_record"}
    assert out["registration_date"].year == 2021
    assert dropped == ["vehicles.field_origins.fuel_type: 'model_name' is not an allowed value"]
