"""Vehicle service history: VIN checks, merging documents, totals and other review checks."""

from __future__ import annotations

from datetime import date
from pathlib import Path
from typing import Any

import pytest
import yaml

from agent_hub.tools.context import ToolExecContext
from agent_hub.workflows.library.vehicle_service_history.assemble import (
    assemble,
    normalise_date,
    service_number_of,
)
from agent_hub.workflows.library.vehicle_service_history.checks import vin_check_digit
from agent_hub.workflows.library.vehicle_service_history.models import ServiceLine, ServiceVisit, Vehicle
from agent_hub.workflows.library.vehicle_service_history.taxonomy import (
    ACTIONS,
    BILLING_TYPES,
    COMPONENTS,
    PANELS,
    SERVICE_TYPES,
)
from agent_hub.workflows.library.vehicle_service_history.tool import AssembleArgs, assemble_history

ROOT = Path(__file__).resolve().parents[3]
TODAY = date(2026, 1, 1)


def codes(history: Any) -> list[tuple[str, str]]:
    return [(r.code, r.path) for r in history.review]


def doc(name: str, **extra: Any) -> dict[str, Any]:
    return {
        "document": name,
        "file_id": f"fil_{name}",
        "kind": "pdf",
        "status": "success",
        "pages": [{}],
        **extra,
    }


INVOICE = {
    "document_type": "invoice",
    "vehicle": {
        "vin": "1m8gdm9a-xkp042788",
        "registration_number": "dl 01 ab 1234",
        "make": "Example",
        "model": "Hatch",
        "model_year": "2019",
        "customer_name": "R. Sharma",
        "page": 1,
    },
    "service_visits": [
        {
            "service_date": "14/03/2025",
            "delivery_date": "15/03/2025",
            "odometer_reading": "20,500",
            "repair_order_number": "RO-77",
            "invoice_number": "INV-2041",
            "dealer_name": "Example Motors",
            "dealer_city": "Delhi",
            "total_parts_amount": 3000,
            "total_labor_amount": 2000,
            "tax_amount": 900,
            "discount_amount": None,
            "total_invoice_amount": 5900,
            "page": 1,
            "lines": [
                {
                    "line_type": "part",
                    "part_description": "Engine oil",
                    "part_number": "EO-1",
                    "part_quantity": 4,
                    "part_unit_price": 650,
                    "amount": 2600,
                    "page": 1,
                },
                {
                    "line_type": "Parts",
                    "part_description": "Oil filter",
                    "part_number": "OF-1",
                    "part_quantity": 1,
                    "amount": 400,
                    "page": 1,
                },
                {
                    "line_type": "labor",
                    "operation_code": "PS-10",
                    "operation_description": "Periodic service",
                    "labor_hours": 2.5,
                    "amount": 2000,
                    "page": 2,
                },
            ],
        }
    ],
    "extras": [{"name": "Next service due", "value": "30000 km", "page": 2}],
}
JOB_CARD = {
    "vehicle": {"vin": "1M8GDM9AXKP042788", "registration_number": "DL01AB1234", "make": "Example"},
    "service_visits": [
        {
            "service_date": "2025-03-14",
            "odometer_reading": 20500,
            "repair_order_number": "ro 77",
            "customer_complaint": "Noise from front brakes",
            "service_advisor": "A. Kumar",
            "page": 1,
            "lines": [
                {"part_description": "Engine oil", "part_number": "EO-1", "part_quantity": 4, "amount": 2600},
                {"operation_description": "Brake pads front", "amount": None},
            ],
        },
        {
            "service_date": "2024-09-02",
            "odometer_reading": 21000,
            "invoice_number": "INV-1900",
            "total_invoice_amount": 1200,
            "lines": [],
        },
    ],
}
LABELS = {
    "service_visits": [
        {
            "visit_index": 0,
            "service_type": "regular service",
            "settlement_type": "Customer Paid",
            "key_work": ["Periodic service", "Engine oil and filter replaced", "Brakes checked", "Wash"],
            "lines": [
                {"line_index": 0, "component": "Engine Oil", "action": "Replaced"},
                {"line_index": 1, "component": "Oil Filter", "action": "Replaced"},
                {"line_index": 2, "component": "Other", "action": "Inspected", "body_panel": "Front Bumper"},
            ],
        }
    ]
}


def test_vin_check_digit() -> None:
    assert vin_check_digit("1M8GDM9AXKP042788") == "X"
    assert vin_check_digit("11111111111111111") == "1"


@pytest.mark.parametrize(
    ("raw", "expected"),
    [
        ("14/03/2025", "2025-03-14"),
        ("2025-03-14", "2025-03-14"),
        ("14-Mar-2025", "2025-03-14"),
        ("2025-03-14 00:00:00", "2025-03-14"),
        ("soon", None),
    ],
)
def test_dates(raw: str, expected: str | None) -> None:
    assert normalise_date(raw) == expected


def test_invoice_and_job_card_of_one_visit_are_merged() -> None:
    history = assemble(
        [doc("invoice.pdf"), doc("job-card.pdf")], [INVOICE, JOB_CARD], [LABELS, None], today=TODAY
    )
    first, visit = history.service_visits  # sorted by service date
    assert (first.service_date, first.invoice_number, first.total_invoice_amount) == (
        "2024-09-02",
        "INV-1900",
        1200,
    )
    assert (visit.service_date, visit.delivery_date) == ("2025-03-14", "2025-03-15")
    assert (visit.repair_order_number, visit.invoice_number, visit.odometer_reading) == (
        "RO-77",
        "INV-2041",
        20500,
    )
    assert (visit.dealer_name, visit.dealer_city) == ("Example Motors", "Delhi")
    assert visit.customer_complaint == "Noise from front brakes" and visit.service_advisor == "A. Kumar"
    assert (visit.service_type, visit.settlement_type) == ("Regular Service", "Customer Paid")
    assert visit.key_work == ["Periodic service", "Engine oil and filter replaced", "Brakes checked"]
    assert [
        (line.line_type, line.part_description or line.operation_description) for line in visit.lines
    ] == [
        ("part", "Engine oil"),
        ("part", "Oil filter"),
        ("labour", "Periodic service"),
        (None, "Brake pads front"),  # only on the job card; the duplicate engine-oil line is not repeated
    ]
    assert (visit.lines[0].part_quantity, visit.lines[0].part_unit_price) == (4, 650)
    assert (visit.lines[2].operation_code, visit.lines[2].labor_hours) == ("PS-10", 2.5)
    assert [(line.component, line.action) for line in visit.lines[:2]] == [
        ("Engine Oil", "Replaced"),
        ("Oil Filter", "Replaced"),
    ]
    assert (visit.lines[2].body_panel, visit.lines[2].view) == ("Front Bumper", "front")
    assert visit.lines[2].source.page == 2 and visit.lines[3].source.document == "job-card.pdf"
    assert [s.document for s in visit.source] == ["invoice.pdf", "job-card.pdf"]

    vehicle = history.vehicle
    assert vehicle.vin == "1M8GDM9AXKP042788" and vehicle.registration_number == "DL 01 AB 1234"
    assert (vehicle.model_year, vehicle.customer_name) == (2019, "R. Sharma")
    assert [s.document for s in vehicle.source] == ["invoice.pdf", "job-card.pdf"]
    assert history.extras["Next service due"].value == "30000 km"
    assert history.extras["Next service due"].source.page == 2
    found = codes(history)
    # The same registration written two ways is not a conflict; the VIN and registration are valid.
    assert not any(
        code in ("VALUE_CONFLICT", "VIN_INVALID", "VIN_CHECK_DIGIT", "REGISTRATION_FORMAT", "DATE_ORDER")
        for code, _ in found
    )
    # Odometer went backwards from 21000 km (Sep 2024) to 20500 km (Mar 2025).
    assert ("ODOMETER_DECREASE", "service_visits[1].odometer_reading") in found
    assert ("MISSING_FIELD", "service_visits[0].repair_order_number") not in found  # has an invoice number
    # Lines 2600 + 400 + 2000 = parts 3000 + labour 2000; with tax 900 that is the 5900 bill.
    assert not any(code.endswith("TOTAL_MISMATCH") for code, _ in found)
    assert ("NO_LINES", "service_visits[0].lines") in found


def test_totals_vin_dates_and_missing_fields_are_flagged() -> None:
    extraction = {
        "vehicle": {"vin": "MA3EWDE1S00123456", "registration_number": "Temp 1234", "make": None},
        "service_visits": [
            {
                "service_date": "2025-01-10",
                "delivery_date": "2025-01-08",
                "total_parts_amount": 1000,
                "total_labor_amount": 500,
                "tax_amount": 270,
                "total_invoice_amount": 2500,
                "lines": [{"part_description": "Clutch plate", "amount": 900}, {"amount": 100}],
            },
            {"service_date": "2026-06-01", "invoice_number": "INV-9", "odometer_reading": 1000},
        ],
    }
    history = assemble(
        [doc("bill.pdf", truncated=True, low_quality=[{"n": 2}])], [extraction], [], today=TODAY
    )
    found = codes(history)
    assert ("VIN_CHECK_DIGIT", "vehicle.vin") in found
    assert ("REGISTRATION_FORMAT", "vehicle.registration_number") in found
    assert ("MISSING_FIELD", "vehicle.model") in found
    # Fix 6: no document gave the make, so the VIN's manufacturer code (MA3) does.
    assert ("MISSING_FIELD", "vehicle.make") not in found
    assert (history.vehicle.make, history.vehicle.field_origins["make"]) == ("Maruti Suzuki", "vin_decode")
    assert ("BILL_TOTAL_MISMATCH", "service_visits[0].total_invoice_amount") in found
    # Lines add up to 1000, but parts + labour is 1500: the labour lines are missing.
    assert ("LINE_TOTAL_MISMATCH", "service_visits[0].lines") in found
    for field in ("odometer_reading", "repair_order_number"):
        assert ("MISSING_FIELD", f"service_visits[0].{field}") in found
    assert ("MISSING_FIELD", "service_visits[0].lines[1]") in found
    assert ("DATE_ORDER", "service_visits[0].delivery_date") in found  # delivered before it came in
    assert ("DATE_ORDER", "service_visits[1].service_date") in found  # in the future
    assert ("DOCUMENT_TRUNCATED", "documents[0]") in found and ("PAGES_RE_READ", "documents[0]") in found
    assert history.documents[0].low_quality_pages == [2]

    bad = assemble([doc("x.pdf")], [{"vehicle": {"vin": "ABC123"}, "service_visits": []}])
    assert ("VIN_INVALID", "vehicle.vin") in codes(bad)
    assert ("NO_SERVICE_VISITS", "service_visits") in codes(bad)


@pytest.mark.parametrize("registration", ["MH12AB1234", "DL 3C AF 0001", "KA-01-1234", "22 BH 1234 AA"])
def test_registration_formats_accepted(registration: str) -> None:
    history = assemble([doc("x.pdf")], [{"vehicle": {"registration_number": registration}}])
    assert not any(code == "REGISTRATION_FORMAT" for code, _ in codes(history))


def test_conflicts_invalid_labels_and_missing_extractions() -> None:
    other = {
        "vehicle": {"vin": "11111111111111111"},
        "service_visits": [
            {
                "repair_order_number": "RO-77",
                "total_invoice_amount": 6400,
                "service_date": "2025-03-14",
                "odometer_reading": 20500,
            }
        ],
    }
    labels = {"service_visits": [{"visit_index": 0, "service_type": "Tune-up"}]}
    history = assemble(
        [doc("a.pdf"), doc("b.pdf"), doc("c.pdf")], [INVOICE, other, None], [None, labels], today=TODAY
    )
    found = codes(history)
    assert ("VALUE_CONFLICT", "vehicle.vin") in found
    assert ("VALUE_CONFLICT", "documents[1].service_visits[0].total_invoice_amount") in found
    assert ("CLASSIFICATION_INVALID", "documents[1].service_visits[0].service_type") in found
    assert ("EXTRACTION_MISSING", "documents[2]") in found
    assert len(history.service_visits) == 1
    assert history.service_visits[0].total_invoice_amount == 5900  # first document's value kept


async def test_tool_returns_the_contract() -> None:
    ctx = ToolExecContext(tenant_id="t1", user_id="u1", tool_call_id="tcl_1")
    args = AssembleArgs(documents=[doc("invoice.pdf")], extractions=[INVOICE], classifications=[LABELS])
    history = await assemble_history(args, ctx)
    body = history.model_dump(mode="json")
    assert set(body) == {"vehicle", "service_visits", "extras", "review", "documents"}
    assert ctx.audit_details["service_visits"] == 1


def _steps() -> dict[str, Any]:
    spec = yaml.safe_load((ROOT / "config/workflows/vehicle-service-history.yaml").read_text())
    return {s["id"]: s for s in spec["spec"]["steps"]}


def test_workflow_enums_match_the_taxonomy() -> None:
    classify = _steps()["classify"]
    visit = classify["llm"]["output_schema"]["properties"]["service_visits"]["items"]["properties"]
    line = visit["components"]["items"]["properties"]
    assert tuple(visit["service_type"]["enum"]) == SERVICE_TYPES
    assert tuple(visit["settlement_type"]["enum"]) == BILLING_TYPES
    assert tuple(line["component"]["enum"]) == COMPONENTS
    assert tuple(line["action"]["enum"]) == ACTIONS
    assert tuple(line["body_panel"]["enum"]) == PANELS


def test_classify_limits_fit_its_batches() -> None:
    from agent_hub.workflows.library.vehicle_service_history.batches import MAX_LINES, MAX_VISITS

    visits = _steps()["classify"]["llm"]["output_schema"]["properties"]["service_visits"]
    groups = visits["items"]["properties"]["components"]
    # A batch's every visit and line fit the lists; only a repeating answer reaches the limits.
    assert visits["maxItems"] == MAX_VISITS
    assert groups["items"]["properties"]["lines"]["maxItems"] >= 2 * MAX_LINES
    assert groups["maxItems"] >= 20


def test_required_lists_name_real_fields() -> None:
    def walk(schema: dict[str, Any]) -> list[tuple[str, ...]]:
        found = []
        properties = schema.get("properties") or {}
        if missing := set(schema.get("required") or ()) - set(properties):
            found.append(tuple(sorted(missing)))
        for prop in properties.values():
            found += walk(prop)
            found += walk(prop.get("items") or {})
        return found

    for step in _steps().values():
        if "llm" in step and step["llm"].get("output_schema"):
            assert walk(step["llm"]["output_schema"]) == [], step["id"]


def test_extraction_schema_covers_the_contract() -> None:
    """Every contract field is read by ``vehicle`` / ``visits`` or set by ``classify`` / the assembler."""
    schema = _steps()["visits"]["llm"]["output_schema"]["properties"]
    vehicle = set(_steps()["vehicle"]["llm"]["output_schema"]["properties"]["vehicle"]["properties"])
    visit = schema["service_visits"]["items"]["properties"]
    line = set(visit["lines"]["items"]["properties"])
    classified_visit = {"service_type", "settlement_type", "key_work"}
    classified_line = {"component", "action", "body_panel", "view", "position"}
    assert vehicle == {*Vehicle.model_fields} - {"source", "field_origins"} | {"page"}  # origins: set by A5
    hints = {"workshop_service_type", "workshop_billing"}  # read into the visit's hints (pieces), not saved
    assert set(visit) == {*ServiceVisit.model_fields} - {"source"} - classified_visit | {"page"} | hints
    assert line == {*ServiceLine.model_fields} - {"source"} - classified_line | {"page"}


def test_wording_rules_win_and_bad_line_numbers_are_flagged() -> None:
    from agent_hub.workflows.library.vehicle_service_history.batches import visit_text
    from agent_hub.workflows.library.vehicle_service_history.rules import rule_label

    lines = [
        {"line_type": "part", "part_description": "3395802 EDGE PRO LL3 5W30 208L"},
        {"line_type": "labour", "operation_description": "Rear speed sensor removed+reinstalled"},
        {"line_type": "labour", "operation_description": "Pick Up & Drop Charges"},
        {"line_type": "part", "part_description": "PASTE"},
    ]
    assert rule_label(lines[0]) == {"component": "Engine Oil", "action": "Replaced", "body_panel": None}
    assert rule_label(lines[1])["component"] == "Electrical"
    assert rule_label(lines[2]) == {"component": None, "action": None, "body_panel": None}
    assert rule_label(lines[3]) is None
    text = visit_text(0, {"lines": lines})
    assert "(labelled: Engine Oil, Replaced)" in text and "(labelled: no component)" in text
    assert "PASTE" in text and "PASTE (labelled" not in text

    extraction = {
        "service_visits": [{"repair_order_number": "RO-1", "service_date": "2025-01-02", "lines": lines}]
    }
    model_lines = [
        {"line_index": 0, "component": "Engine", "action": "Replaced"},  # rule wins
        {"line_index": 3, "component": "Electrical", "action": "Replaced"},
        {"line_index": 3, "component": "Other", "action": "Replaced"},  # conflict: first kept
        {"line_index": 9, "component": "Other", "action": "Replaced"},  # no such line
    ]
    labels = {"service_visits": [{"visit_index": 0, "lines": model_lines}]}
    history = assemble([doc("a.xlsx")], [extraction], [labels], today=TODAY)
    got = [(line.component, line.action) for line in history.service_visits[0].lines]
    assert got == [
        ("Engine Oil", "Replaced"),
        ("Electrical", "Replaced"),
        (None, None),
        ("Electrical", "Replaced"),
    ]
    found = {code for code, _ in codes(history)}
    assert {"CLASSIFICATION_LINE_UNKNOWN", "CLASSIFICATION_LINE_CONFLICT"} <= found


@pytest.mark.parametrize(
    ("text", "expected"),
    [
        ("BRAKE PAD SET REAR", "Rear"),
        ("Wiring Repair Front", "Front"),
        ("Wiper blade LH", "LH"),
        ("Headlamp front right", "Front RH"),
        ("L/H tail lamp", "LH"),
        ("front and rear brake pads", None),
        ("REAR VIEW MIRROR", None),
        ("Battery loaded", None),
    ],
)
def test_position_from_wording(text: str, expected: str | None) -> None:
    from agent_hub.workflows.library.vehicle_service_history.rules import position_of

    assert position_of({"part_description": text}) == expected


@pytest.mark.parametrize(
    ("package", "expected"),
    [
        ("3rd Service", 3),
        ("1st Free Service", 1),
        ("Free Service 2", 2),
        ("Service No. 4", 4),
        ("Third paid service", 3),
        ("30,000 km service", None),
        ("Service 10k", None),
        (None, None),
    ],
)
def test_service_number_from_package(package: str | None, expected: int | None) -> None:
    assert service_number_of(package) == expected


def test_service_number_column_wins_and_out_of_range_is_flagged() -> None:
    visits = [
        {"repair_order_number": "A", "service_date": "2024-01-01", "service_number": "2",
         "service_package": "3rd Service"},
        {"repair_order_number": "B", "service_date": "2024-06-01", "service_number": "45210",
         "service_package": "4th Service"},
    ]  # fmt: skip
    history = assemble([doc("a.xlsx")], [{"service_visits": visits}], today=TODAY)
    assert [v.service_number for v in history.service_visits] == [2, 4]
    assert ("SERVICE_NUMBER_INVALID", "documents[0].service_visits[1].service_number") in codes(history)


def test_original_delivery_date_is_read_and_checked() -> None:
    vehicle = {"vin": "WAUZDE8U1EY002099", "original_delivery_date": "05/05/2014"}
    history = assemble([doc("a.pdf")], [{"vehicle": vehicle, "service_visits": []}], today=TODAY)
    assert history.vehicle.original_delivery_date == "2014-05-05"
    bad = assemble(
        [doc("a.pdf")], [{"vehicle": {"original_delivery_date": "soon"}, "service_visits": []}], today=TODAY
    )
    assert ("DATE_UNREADABLE", "vehicle.original_delivery_date") in codes(bad)


def test_sale_warranty_and_line_billing_are_read() -> None:
    """Citroën's vehicle block (selling dealer, basic / extended warranty, RSA) and its line Issue Type."""
    vehicle = {
        "vin": "MZZCBZKCZPV013837",
        "selling_dealer_name": "PPS MOTORS PRIVATE LIMITED",
        "selling_dealer_city": "MUMBAI SUBURBAN",
        "warranty_start_date": "23/08/2023",
        "warranty_end_date": "23/08/2026",
        "extended_warranty_start_date": "24/08/2026",
        "extended_warranty_end_date": "23/08/2028",
        "rsa_start_date": "23/08/2023",
    }
    lines = [
        {"line_type": "part", "part_description": "SHOCK ABSORBER RR RH ENS", "billing_type": "Warranty"},
        {"line_type": "part", "part_description": "P21/5W BULB", "billing_type": "Customer Paid"},
        {"line_type": "part", "part_description": "MUD FLAP", "billing_type": "Internal"},
    ]
    visit = {"repair_order_number": "RO1", "service_date": "27/02/2026", "lines": lines}
    history = assemble([doc("a.pdf")], [{"vehicle": vehicle, "service_visits": [visit]}], today=TODAY)
    v = history.vehicle
    assert (v.selling_dealer_name, v.selling_dealer_city) == ("PPS MOTORS PRIVATE LIMITED", "MUMBAI SUBURBAN")
    assert (v.warranty_start_date, v.warranty_end_date) == ("2023-08-23", "2026-08-23")
    assert (v.extended_warranty_start_date, v.extended_warranty_end_date) == ("2026-08-24", "2028-08-23")
    assert (v.rsa_start_date, v.rsa_end_date) == ("2023-08-23", None)
    assert [ln.billing_type for ln in history.service_visits[0].lines] == ["Warranty", "Customer Paid", None]


def test_fix6_the_vin_and_model_name_fill_what_no_document_gave() -> None:
    def vehicle(**fields: Any) -> Any:
        extraction = {"vehicle": fields, "service_visits": []}
        return assemble([doc("a.pdf")], [extraction], [], today=TODAY).vehicle

    # LC0 is BYD; "P" at position 10 is 2023; BYD sells only battery-electric cars in India.
    byd = vehicle(vin="LC0CE4CB0P0000001", model="All New E6")
    assert (byd.make, byd.model_year, byd.fuel_type) == ("BYD", 2023, "BEV")
    assert byd.field_origins == {"vin": "service_record", "model": "service_record"} | {
        "make": "vin_decode",
        "model_year": "vin_decode",
        "fuel_type": "make_lineup",
    }
    # MEX is shared by Volkswagen and Skoda India: the model name decides, else the VIN names no make.
    assert vehicle(vin="MEXC16600GT000001", model="Virtus").make == "Volkswagen"
    assert vehicle(vin="MEXC16600GT000001", model="Slavia", variant="1.5 TSI").fuel_type == "PETROL"
    assert vehicle(vin="MEXC16600GT000001").make is None
    # A make no document gave is not overwritten, and a year is read only for makes that print it there.
    assert vehicle(vin="LC0CE4CB0P0000001", make="Other").make == "Other"
    assert vehicle(vin="MA3EWDE1S00123456").model_year is None


def test_fix6_fuel_from_the_service_names() -> None:
    def fuel(*descriptions: str, package: str | None = None) -> Any:
        visits = [
            {"repair_order_number": f"R{i}", "service_package": package if i == 0 else None,
             "lines": [{"line_type": "labour", "operation_description": d}]}
            for i, d in enumerate(descriptions)
        ]  # fmt: skip
        history = assemble(
            [doc("a.pdf")], [{"vehicle": {"model": "XUV300"}, "service_visits": visits}], [], today=TODAY
        )
        return history.vehicle.fuel_type, history.vehicle.field_origins.get("fuel_type")

    assert fuel("WASHING", "XUV300 GASOLINE AMT BS6_20000 KM SERVICE") == ("PETROL", "service_text")
    assert fuel("Wheel alignment", package="5-Paid Service/45000 KM Diesel") == ("DIESEL", "service_text")
    # Only service names count ("DIESEL FILTER" is a part), and names that disagree give none.
    assert fuel("Replace DIESEL FILTER") == (None, None)
    assert fuel("30K SERVICE (PETROL)", "40K SERVICE (DIESEL)") == (None, None)
