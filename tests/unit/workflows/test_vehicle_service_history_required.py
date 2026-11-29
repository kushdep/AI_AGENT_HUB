"""Step E2: Tier 1 fields from canonical.yaml, with the one-of, line-type, classify and format rules."""

from __future__ import annotations

from datetime import date
from typing import Any

from agent_hub.tools.context import ToolExecContext
from agent_hub.workflows.library.vehicle_service_history.assemble import combine
from agent_hub.workflows.library.vehicle_service_history.models import (
    ServiceLine,
    ServiceVisit,
    Source,
    Vehicle,
)
from agent_hub.workflows.library.vehicle_service_history.required import E2Stats, check_required, tier1
from agent_hub.workflows.library.vehicle_service_history.tool import AssembleArgs, assemble_history
from unit.workflows.test_vehicle_service_history_table import _Files

DOC = "dms.xlsx"
SRC = Source(document=DOC)
FULL = {  # every Tier 1 visit field the checks below do not take away
    "repair_order_number": "R1",
    "service_date": "2024-01-01",
    "odometer_reading": 1000,
    "total_invoice_amount": 100.0,
    "total_parts_amount": 60.0,
    "total_labor_amount": 40.0,
    "dealer_name": "D",
    "service_type": "Regular Service",
    "settlement_type": "Customer Paid",
    "next_service_due_date": "2025-01-01",
}
VEHICLE = Vehicle(
    vin="WAUZDE8U1EY002099", make="Audi", model="Q3", model_year=2014, fuel_type="DIESEL", source=[SRC]
)


class _Review:
    def __init__(self) -> None:
        self.items: list[tuple[str, str, str, str]] = []

    def add(self, severity: Any, code: str, path: str, message: str, source: Any = ()) -> None:
        self.items.append((severity, code, path, message))

    def codes(self) -> set[tuple[str, str]]:
        return {(code, path) for _, code, path, _ in self.items}


def _visit(lines: list[ServiceLine] | None = None, **fields: Any) -> ServiceVisit:
    values = {**FULL, **fields}
    return ServiceVisit(**{k: v for k, v in values.items() if v is not None}, lines=lines or [], source=[SRC])


def _labour(**fields: Any) -> ServiceLine:
    return ServiceLine(line_type="labour", operation_description="Brake check", source=SRC, **fields)


def _part(**fields: Any) -> ServiceLine:
    values = {"part_number": "P1", "part_description": "Pad", "part_quantity": 1.0, **fields}
    return ServiceLine(line_type="part", source=SRC, **{k: v for k, v in values.items() if v is not None})


def test_tier1_comes_from_the_canonical_dictionary() -> None:
    assert "next_service_due_date" in tier1("visit") and "delivery_date" not in tier1("visit")  # Tier 2
    assert {"vin", "registration_number", "model_year", "fuel_type"} <= set(tier1("vehicle"))
    assert {"part_number", "part_quantity", "operation_description"} <= set(tier1("line"))


def test_a_complete_record_has_no_gap() -> None:
    review = _Review()
    stats = check_required(VEHICLE, [_visit([_labour(), _part()])], review, documents=[DOC])
    assert review.items == [] and not stats.tier1_missing and not stats.required_missing


def test_one_of_and_line_types() -> None:
    review = _Review()
    vehicle = VEHICLE.model_copy(update={"vin": None, "registration_number": "TN10AP9988"})
    # An invoice number stands in for the RO number; a labour line needs no part number, a part line no
    # operation.
    visit = _visit([_labour(), _part()], repair_order_number=None, invoice_number="INV-1")
    check_required(vehicle, [visit], review, documents=[DOC])
    assert review.items == []
    nothing = VEHICLE.model_copy(update={"vin": None})
    stats = check_required(nothing, [_visit(repair_order_number=None)], review, documents=[DOC])
    assert (
        "error",
        "MISSING_FIELD",
        "vehicle",
        "Neither the VIN nor the registration number was found.",
    ) in (review.items)
    assert ("MISSING_FIELD", "service_visits[0].repair_order_number") in review.codes()
    assert stats.required_missing == {"vehicle.vin": 1, "visit.repair_order_number": 1}


def test_a_gap_in_some_records_is_one_warning() -> None:
    review = _Review()
    visits = [_visit(next_service_due_date=None), _visit(), _visit(next_service_due_date=None)]
    stats = check_required(VEHICLE, visits, review, documents=[DOC])
    (item,) = review.items
    assert item[:3] == ("warning", "MISSING_FIELD", "service_visits[0].next_service_due_date")
    assert "next_service_due_date is missing in 2 of 3 visits" in item[3]
    assert stats.tier1_missing == {"visit.next_service_due_date": 2}


def test_a_field_missing_everywhere_depends_on_the_format() -> None:
    visits = [_visit([_part(part_quantity=None)], next_service_due_date=None) for _ in range(2)]
    # The Audi format carries next_service_due_date but not part_quantity.
    review, stats = _Review(), E2Stats()
    check_required(VEHICLE, visits, review, formats={DOC: ["audi_dms_v1"]}, documents=[DOC], stats=stats)
    assert review.codes() == {("FORMAT_FIELD_ABSENT", "documents[0].visits.next_service_due_date")}
    assert "the audi_dms_v1 export format carries next_service_due_date" in review.items[0][3]
    assert stats.format_absent == {DOC: ["visit.next_service_due_date"]}
    assert stats.not_in_format == {DOC: ["line.part_quantity"]}
    # No known format (a PDF, an unknown or drafted export): both are warnings, once per document.
    review = _Review()
    check_required(VEHICLE, visits, review, formats={DOC: ["t4_0123456789ab"]}, documents=[DOC])
    assert review.codes() == {
        ("MISSING_FIELD", "documents[0].visits.next_service_due_date"),
        ("MISSING_FIELD", "documents[0].lines.part_quantity"),
    }
    # The vehicle: a field the format does not carry is not a gap; with no format it is.
    review = _Review()
    vehicle = VEHICLE.model_copy(update={"model_year": None})
    check_required(vehicle, [_visit()], review, formats={DOC: ["audi_dms_v1"]}, documents=[DOC])
    assert review.items == []
    check_required(vehicle, [_visit()], review, documents=[DOC])
    assert ("MISSING_FIELD", "vehicle.model_year") in review.codes()


def test_unclassified_visits_are_named() -> None:
    review = _Review()
    check_required(VEHICLE, [_visit(service_type=None, settlement_type=None)], review, documents=[DOC])
    assert {
        ("MISSING_FIELD", "service_visits[0].service_type"),
        ("MISSING_FIELD", "service_visits[0].settlement_type"),
    } == review.codes()
    assert all("(not classified)" in item[3] for item in review.items)


async def test_assemble_history_reports_e2() -> None:
    import json

    extraction = {
        "vehicle": {"vin": "WAUZDE8U1EY002099", "make": "Audi", "model": "Q3"},
        "service_visits": [
            {"repair_order_number": "R1", "service_date": "2024-01-01", "odometer_reading": "1000",
             "total_invoice_amount": "100", "lines": []},
        ],
    }  # fmt: skip
    files = _Files({"fil_json": ("dms.json", json.dumps(extraction).encode())})
    ctx = ToolExecContext(tenant_id="t1", user_id="u1", tool_call_id="tcl_1", files=files)
    table = {
        "document": DOC,
        "file_id": "fil_dms",
        "kind": "xlsx",
        "tabular": True,
        "extraction_file_id": "fil_json",
        "formats": [{"sheet": "S", "profile": "audi_dms_v1"}],
    }
    await assemble_history(AssembleArgs(tables=[table]), ctx)
    details = ctx.audit_details
    assert details["tier1_missing"]["visit.next_service_due_date"] == 1
    # The Audi profile has no model-year column, but the VIN gives it (Fix 6: "E" at position 10 is 2014).
    assert "vehicle.fuel_type" in details["tier1_not_in_format"][DOC]
    assert "vehicle.model_year" not in details["tier1_not_in_format"][DOC]
    assert details["required_missing"] == {}
    # combine passes each table's formats on.
    history = combine([table], [], [], {"fil_json": extraction}, today=date(2026, 1, 1))
    assert not any(r.path == "vehicle.model_year" for r in history.review)
