"""Steps E3-E9 and A5: the central evaluator's rules, the repair decision, its requests and the re-check."""

from __future__ import annotations

import json
from datetime import date
from typing import Any

from agent_hub.tools.context import ToolExecContext
from agent_hub.workflows.library.vehicle_service_history.assemble import assemble, combine
from agent_hub.workflows.library.vehicle_service_history.checks import (
    Bounds,
    Evaluation,
    bounds,
    check_value,
    decide,
)
from agent_hub.workflows.library.vehicle_service_history.models import ServiceLine, ServiceVisit, Vehicle
from agent_hub.workflows.library.vehicle_service_history.repair import (
    MAX_RECORDS,
    page_texts,
    recheck,
    repair_requests,
    vision_texts,
)
from agent_hub.workflows.library.vehicle_service_history.tool import (
    AssembleArgs,
    RepairArgs,
    assemble_history,
    plan_repairs,
)
from unit.workflows.test_vehicle_service_history_assemble import doc
from unit.workflows.test_vehicle_service_history_table import _Files

TODAY = date(2026, 1, 1)


def _codes(problems: list[tuple[str, str, str]]) -> list[str]:
    return [code for _, code, _ in problems]


def test_e3_bounds_are_read_from_the_canonical_rules() -> None:
    assert bounds("odometer_reading") == Bounds(low=0, high=1_000_000)
    assert bounds("model_year") == Bounds(low=1980, years_ahead=1)
    assert bounds("part_quantity") == Bounds(low=0, low_open=True, high=9999.99)
    assert bounds("service_date") == Bounds(low_date="1990-01-01")
    assert bounds("repair_order_number") == Bounds(min_length=4, max_length=30)
    assert bounds("dealer_name") == Bounds(max_length=100)
    assert bounds("amount") == Bounds()  # not in the dictionary: a negative line (a return) is fine


def test_e3_e4_check_one_value() -> None:
    assert _codes(check_value(ServiceVisit, "odometer_reading", 1_500_000, TODAY)) == ["VALUE_OUT_OF_RANGE"]
    assert check_value(ServiceVisit, "odometer_reading", 0, TODAY) == []
    assert _codes(check_value(Vehicle, "model_year", 2028, TODAY)) == ["VALUE_OUT_OF_RANGE"]  # > 2026 + 1
    assert check_value(Vehicle, "model_year", 2027, TODAY) == []
    assert _codes(check_value(ServiceLine, "part_quantity", 0.0, TODAY)) == ["VALUE_OUT_OF_RANGE"]
    assert check_value(ServiceLine, "amount", -500.0, TODAY) == []
    assert _codes(check_value(ServiceVisit, "service_date", "1985-02-01", TODAY)) == ["DATE_OUT_OF_RANGE"]
    assert _codes(check_value(ServiceVisit, "repair_order_number", "R1", TODAY)) == ["VALUE_LENGTH"]
    assert _codes(check_value(Vehicle, "vin", "ABC123", TODAY)) == ["VIN_INVALID"]
    assert _codes(check_value(Vehicle, "vin", "MA3EWDE1S00123456", TODAY)) == ["VIN_CHECK_DIGIT"]
    assert _codes(check_value(Vehicle, "registration_number", "Temp 1234", TODAY)) == ["REGISTRATION_FORMAT"]
    # E4: allowed values and the make lookup ("VW" is Volkswagen; an unknown make is information only).
    assert _codes(check_value(Vehicle, "fuel_type", "LPG", TODAY)) == ["VALUE_NOT_ALLOWED"]
    assert check_value(Vehicle, "make", "VW", TODAY) == []
    assert check_value(Vehicle, "make", "Zorbo", TODAY)[0][:2] == ("info", "MAKE_UNKNOWN")


def _visit(**fields: Any) -> dict[str, Any]:
    return {
        "repair_order_number": "RO-101",
        "service_date": "2025-03-14",
        "odometer_reading": 20500,
        "total_invoice_amount": 1000,
        "lines": [{"line_type": "part", "part_description": "Oil", "part_number": "P-1", "amount": 1000}],
        "page": 1,
        **fields,
    }


def test_e3_to_e6_in_assemble() -> None:
    evaluation = Evaluation()
    extraction = {
        "vehicle": {"vin": "1M8GDM9AXKP042788", "make": "Example", "model": "Hatch", "model_year": 1970},
        "service_visits": [
            _visit(
                odometer_reading=2_000_000,
                delivery_date="2025-12-01",  # 262 days after the service date
                next_service_due_date="2025-01-01",  # before it
                lines=[
                    {"line_type": "part", "part_description": "Oil", "part_number": "P-1", "part_quantity": 2,
                     "part_unit_price": 100, "amount": 1000},
                ],
            ),
            _visit(repair_order_number="RO-102", service_date="2025-06-01", odometer_reading=30000),
        ],
    }  # fmt: skip
    # The job card names the second visit's RO with another date: step P2 keeps them two visits, with a
    # warning, rather than join records that disagree.
    card = {
        "service_visits": [
            _visit(repair_order_number="RO-102", service_date="2025-06-02", odometer_reading=30000)
        ]
    }
    history = assemble([doc("a.pdf"), doc("b.pdf")], [extraction, card], today=TODAY, evaluation=evaluation)
    found = {(r.code, r.path) for r in history.review}
    assert ("VALUE_OUT_OF_RANGE", "documents[0].service_visits[0].odometer_reading") in found
    assert ("VALUE_OUT_OF_RANGE", "vehicle.model_year") in found and ("MAKE_UNKNOWN", "vehicle.make") in found
    assert ("DATE_ORDER", "service_visits[0].delivery_date") in found
    assert ("DATE_ORDER", "service_visits[0].next_service_due_date") in found
    assert ("LINE_AMOUNT_MISMATCH", "service_visits[0].lines[0].amount") in found
    assert ("VALUE_CONFLICT", "documents[1].service_visits[0].service_date") in found
    assert len(history.service_visits) == 3
    assert evaluation.e3["visit.odometer_reading VALUE_OUT_OF_RANGE"] == 1
    assert evaluation.e4 == {"vehicle.make MAKE_UNKNOWN": 1}
    assert evaluation.e5 == {"DATE_ORDER": 2, "LINE_AMOUNT_MISMATCH": 1}
    assert evaluation.e6["VALUE_CONFLICT"] == 1
    # Step A5: errors first, then warnings, then information; the vehicle says who set each field.
    severities = [r.severity for r in history.review]
    assert severities == sorted(severities, key=["error", "warning", "info"].index)
    assert history.vehicle.field_origins["vin"] == "service_record"


def test_p2_records_join_only_when_no_identity_field_disagrees() -> None:
    invoice = {"service_visits": [_visit(invoice_number="INV-9", odometer_reading=None, service_date=None)]}
    card = {
        "service_visits": [
            _visit(),  # the invoice's visit: RO-101, and the invoice left date and kilometres out
            _visit(odometer_reading=41000),  # the same RO printed for another visit (a reused or misread RO)
            _visit(repair_order_number=None, service_date="2025-08-01", odometer_reading=None),
        ]
    }
    history = assemble([doc("a.pdf"), doc("b.pdf")], [invoice, card], today=TODAY)
    by_km = {v.odometer_reading: v for v in history.service_visits}
    assert set(by_km) == {20500, 41000, None}
    joined = by_km[20500]
    assert joined.invoice_number == "INV-9" and {s.document for s in joined.source} == {"a.pdf", "b.pdf"}
    assert by_km[41000].invoice_number is None  # kept apart: it takes nothing from the other record
    assert by_km[None].repair_order_number is None
    conflicts = [r for r in history.review if r.code == "VALUE_CONFLICT"]
    assert [r.path for r in conflicts] == ["documents[1].service_visits[1].odometer_reading"]
    assert "kept as two visits" in conflicts[0].message


def test_e7_decides_what_a_model_may_repair() -> None:
    evaluation = Evaluation()
    document = {
        "vehicle": {"vin": "1M8GDM9AXKP042788", "make": "Example", "model": "Hatch"},
        "service_visits": [
            _visit(odometer_reading="2O5OO"),  # unreadable Tier 1 value -> repair
            _visit(repair_order_number="RO-102", odometer_reading=None, page=2),  # missed here only -> repair
            # Too long for the dictionary (100): a warning, but nothing a model should re-read.
            _visit(repair_order_number="RO-103", odometer_reading=31000, dealer_name="X" * 120),
        ],
    }
    sheet = {"service_visits": [_visit(odometer_reading=None), _visit(repair_order_number="R-2")]}
    assemble([doc("bill.pdf"), doc("dms.xlsx")], [document, sheet], today=TODAY, evaluation=evaluation)
    decision = decide(evaluation, lambda i: i == 1, lambda record: 2)
    paths = {f.path: f.code for findings in decision.repair.values() for f in findings}
    assert paths == {
        "documents[0].service_visits[0].odometer_reading": "VALUE_UNREADABLE",
        "documents[0].service_visits[1].odometer_reading": "MISSING_FIELD",
        # Visit 2 has a dealer name, so visits 0 and 1 may have had one the model missed.
        "documents[0].service_visits[0].dealer_name": "MISSING_FIELD",
        "documents[0].service_visits[1].dealer_name": "MISSING_FIELD",
    }
    # A spreadsheet's empty cell is not sent (nothing to re-read); a field no record has is not either
    # (next_service_due_date); classified fields are the classifier's.
    assert decision.records_to_repair == 2 and decision.records_passed > 0


def test_p2_ro_and_invoice_numbers_are_never_sent_to_repair() -> None:
    evaluation = Evaluation()
    document = {
        "service_visits": [
            _visit(invoice_number="INV-1", odometer_reading="2O5OO"),
            # Other visits have an RO number: before P2 this one's went to repair as MISSING_FIELD.
            _visit(repair_order_number=None, service_date="2025-05-01", odometer_reading=25000),
        ]
    }
    history = assemble([doc("bill.pdf")], [document], today=TODAY, evaluation=evaluation)
    decision = decide(evaluation, lambda i: False, lambda record: 1)
    paths = {f.path for findings in decision.repair.values() for f in findings}
    assert "documents[0].service_visits[0].odometer_reading" in paths
    assert not any(p.endswith(("repair_order_number", "invoice_number")) for p in paths)
    assert len(history.service_visits) == 2  # the visit without an RO number is not lost


def test_e8_requests() -> None:
    evaluation = Evaluation()
    visits = [_visit(repair_order_number=f"RO-{n}", odometer_reading="x") for n in range(MAX_RECORDS + 1)]
    assemble([doc("bill.pdf")], [{"service_visits": visits}], today=TODAY, evaluation=evaluation)
    decision = decide(evaluation, lambda i: False, lambda record: 1)
    pages = page_texts("# bill\n--- page 1 ---\nRO-0 KM 20500\n--- page 2 ---\nother")
    assert pages == {1: "RO-0 KM 20500", 2: "other"}
    requests, left = repair_requests(
        decision, {0: "bill.pdf"}, {0: {"service_visits": visits}}, {0: pages}, set()
    )
    assert [len(r["fields"]) for r in requests] == [MAX_RECORDS, 1] and left == 0
    text = requests[0]["text"]
    assert text.startswith("Document: bill.pdf") and text.count("Text of page 1:") == 1
    assert "Values it has: repair_order_number: RO-0; service_date: 2025-03-14" in text
    assert "Expected: Integer (INTEGER); Positive integer; >= 0 and <= 1,000,000" in text
    assert vision_texts(["=== job.jpg page 2 (vision) ===\nRO-77"]) == {("job.jpg", 2): "RO-77"}


def test_e9_recheck() -> None:
    fields = [
        {"path": f"documents[0].service_visits[{i}].{name}", "section": "visit", "field": name}
        for i, name in enumerate(("odometer_reading", "service_date", "service_date", "odometer_reading"))
    ]
    fields.append({"path": "documents[0].vehicle.fuel_type", "section": "vehicle", "field": "fuel_type"})
    answers = [
        {
            "fixes": [
                {"path": "documents[0].service_visits[0].odometer_reading", "value": "20,500 km"},
                {"path": "documents[0].service_visits[1].service_date", "value": "14/03/1985"},
                {"path": "documents[0].service_visits[2].service_date", "value": "soon"},
                {"path": "documents[0].service_visits[9].odometer_reading", "value": "1"},
                {"path": "documents[0].vehicle.fuel_type", "value": "Diesel"},
            ]
        }
    ]
    out = recheck([{"fields": fields}], answers, TODAY)
    assert out.fixes == {
        "documents[0].service_visits[0].odometer_reading": 20500,
        "documents[0].vehicle.fuel_type": "DIESEL",
    }
    assert out.rejected == {
        "documents[0].service_visits[1].service_date": "fails DATE_OUT_OF_RANGE",
        "documents[0].service_visits[2].service_date": "unreadable",
        "documents[0].service_visits[9].odometer_reading": "not asked",
        "documents[0].service_visits[3].odometer_reading": "not answered",
    }
    assert recheck([{"fields": fields}], [None], TODAY).unanswered == 1
    # E3: with the page text in the request, a text value is kept only when the page prints it.
    dealer = [
        {"path": f"documents[0].service_visits[{i}].dealer_name", "section": "visit", "field": "dealer_name"}
        for i in (0, 1)
    ]
    request = {"fields": dealer, "text": "Record ...\nText of page 1:\nServiced at GARNET MOTORS (India)\n"}
    said = [{"fixes": [{"path": dealer[0]["path"], "value": "Garnet Motors"},
                       {"path": dealer[1]["path"], "value": "Landmark Cars"}]}]  # fmt: skip
    out = recheck([request], said, TODAY)
    assert out.fixes == {dealer[0]["path"]: "Garnet Motors"}
    assert out.rejected == {dealer[1]["path"]: "not in the page text"}


async def test_tools_report_e3_to_e9() -> None:
    sheet = {"service_visits": [_visit(odometer_reading="2O5OO"), _visit(repair_order_number="RO-102")]}
    files = _Files({"fil_json": ("dms.json", json.dumps(sheet).encode())})
    ctx = ToolExecContext(tenant_id="t1", user_id="u1", tool_call_id="tcl_1", files=files)
    table = {
        "document": "dms.xlsx",
        "file_id": "fil_dms",
        "kind": "xlsx",
        "tabular": True,
        "extraction_file_id": "fil_json",
        "vehicle_read": {"make_source": "vin", "fuel_source": "model_name"},
    }
    plan = await plan_repairs(RepairArgs(tables=[table]), ctx)
    (request,) = plan.requests
    assert [f.path for f in request.fields] == ["documents[0].service_visits[0].odometer_reading"]
    assert (
        "Record documents[0].service_visits[0] (spreadsheet row)"
        in files.saved[request.text_file_id].decode()
    )
    details = ctx.audit_details
    assert details["records_to_repair"] == 1 and details["repair_reasons"] == {"VALUE_UNREADABLE": 1}
    answer = {"fixes": [{"path": "documents[0].service_visits[0].odometer_reading", "value": "20500"}]}
    args = AssembleArgs(tables=[table], repairs=[request.model_dump()], repair_answers=[answer])
    history = await assemble_history(args, ctx)
    visit = next(v for v in history.service_visits if v.repair_order_number == "RO-101")
    assert visit.odometer_reading == 20500
    details = ctx.audit_details
    assert (details["repair_fields_fixed"], details["repair_fields_failing"]) == (1, 0)
    assert "format_failures" in details and "cross_field_failures" in details
    # A failed repair call keeps the value as read, with a note.
    history = await assemble_history(AssembleArgs(tables=[table], repairs=[request.model_dump()]), ctx)
    visit = next(v for v in history.service_visits if v.repair_order_number == "RO-101")
    assert visit.odometer_reading is None
    assert any(r.code == "REPAIR_UNANSWERED" for r in history.review)


def test_a5_field_origins_from_t11() -> None:
    extraction = {
        "vehicle": {"make": "Audi", "fuel_type": "DIESEL", "model": "Q3"},
        "service_visits": [_visit()],
    }
    table = {
        "document": "dms.xlsx",
        "tabular": True,
        "extraction_file_id": "fil_json",
        "vehicle_read": {"make_source": "vin_and_profile", "fuel_source": "model_name"},
    }
    history = combine([table], [], [], {"fil_json": extraction}, today=TODAY)
    assert history.vehicle.field_origins == {
        "make": "format_profile",
        "model": "service_record",
        "fuel_type": "model_name",
    }
