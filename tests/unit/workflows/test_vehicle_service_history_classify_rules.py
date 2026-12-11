"""Steps C2-C4: visit rules, key work from labelled lines, and only the leftovers sent to the classifier."""

from __future__ import annotations

import json
from datetime import date
from typing import Any

from agent_hub.tools.context import ToolExecContext
from agent_hub.workflows.library.vehicle_service_history import batches as batching
from agent_hub.workflows.library.vehicle_service_history.assemble import assemble
from agent_hub.workflows.library.vehicle_service_history.rules import (
    billing_of,
    key_work_by_rule,
    label_lines,
    leftovers,
    part_group_label,
    visit_rules,
)
from agent_hub.workflows.library.vehicle_service_history.tool import PlanArgs, plan_classification
from unit.workflows.test_vehicle_service_history_assemble import doc
from unit.workflows.test_vehicle_service_history_table import _Files

OIL = {"line_type": "part", "part_description": "EDGE PRO 5W30", "amount": "3000"}
PADS = {"line_type": "part", "part_description": "BRAKE PAD SET REAR", "amount": "6000"}
WASH = {"line_type": "labour", "operation_description": "Car wash and vacuum", "amount": "9000"}
DROP = {"line_type": "labour", "operation_description": "Pick Up & Drop Charges", "amount": "500"}
PASTE = {"line_type": "part", "part_description": "PASTE", "amount": "50"}  # matches no rule


def _visit(**fields: Any) -> dict[str, Any]:
    return {"repair_order_number": "R1", "service_date": "2024-01-01", "lines": [OIL], **fields}


def test_c2_visit_rules() -> None:
    billed = {"total_invoice_amount": "1200"}
    # Strong: a warranty amount, a free service; the service type from the package's wording.
    assert visit_rules(_visit(hints={"warranty_parts_amount": "250"})) == {
        "settlement_type": ("Warranty", "warranty_amount", True)
    }
    assert visit_rules(_visit(service_package="1st Free Service", **billed)) == {
        "service_type": ("Free Service", "free_package", True),
        "settlement_type": ("Free", "free_service", True),
    }
    assert visit_rules(_visit(service_package="30,000 km Service"))["service_type"] == (
        "Regular Service",
        "numbered_package",
        True,
    )
    assert visit_rules(_visit(service_package="Kept for observation")) == {}  # no service named
    # Fix 6 (test findings D1, D2): the workshop's words, in the package or its service category column.
    rules = {
        "3rd Free Service": "Free Service",
        "504-Preventive Maintenance-Paid Service": "Regular Service",
        "PAID SERVICE 30000 KM": "Regular Service",
        "Campaign": "Other",
        "Body & Paint": "Accident Repair",
        "Running Repair": "Major Repair",
        "Breakdown": "Major Repair",
    }
    for words, service in rules.items():
        assert visit_rules(_visit(service_package=words))["service_type"][0] == service, words
        assert visit_rules(_visit(hints={"service_category": words}))["service_type"][0] == service, words
    assert visit_rules(_visit(hints={"service_category": "3rd Free Service"}))["settlement_type"] == (
        "Free",
        "free_service",
        True,
    )
    billing = {
        "Warranty Claim": "Warranty",
        "Insurance Settlement": "Insurance Claim",
        "Customer Paid": "Customer Paid",
    }
    for words, paid_by in billing.items():
        assert visit_rules(_visit(hints={"billing": words}))["settlement_type"] == (
            paid_by,
            "billing_words",
            True,
        )
    # Weak: a known type and a billed amount -> Customer Paid ...
    assert visit_rules(_visit(service_type="Major Repair", **billed)) == {
        "settlement_type": ("Customer Paid", "billed", False)
    }
    # ... but not for accident work, a billing word the map did not know, no amount or no type.
    assert visit_rules(_visit(service_type="Accident Repair", **billed)) == {}
    assert visit_rules(_visit(service_type="Major Repair", hints={"billing": "Goodwill"}, **billed)) == {}
    # Nothing billed (paise left by rounding count as nothing): Free, whatever the billing words say.
    for total in ("0", "0.09"):
        assert visit_rules(
            _visit(service_type="Major Repair", total_invoice_amount=total, hints={"billing": "Customer"})
        ) == {"settlement_type": ("Free", "nothing_billed", True)}
    assert visit_rules(_visit(**billed)) == {}
    # A value map's settlement (T10) is kept as it is.
    assert visit_rules(_visit(service_type="Major Repair", settlement_type="Warranty", **billed)) == {}


def test_c2_citroen_ro_type_words() -> None:
    """Citroën's RO Type / RO Sub Type words decide the type; a payer the category names settles it, and a
    free service whose labour the maker pays as warranty stays free."""
    lines = {"lines": [{"line_type": "part", "part_description": "TAIL GATE ASSY"}]}
    insurance = _visit(hints={"service_category": "BP / Insurance Claim"}, **lines)
    assert visit_rules(insurance) == {
        "service_type": ("Accident Repair", "body_words", True),
        "settlement_type": ("Insurance Claim", "billing_words", True),
    }
    towed = _visit(hints={"service_category": "GR / Towed Vehicle"}, **lines)
    assert visit_rules(towed)["service_type"] == ("Major Repair", "repair_words", True)
    free = _visit(hints={"service_category": "PM / Second Free Service", "billing": "Warranty"}, **lines)
    assert visit_rules(free)["settlement_type"] == ("Free", "free_service", True)


def test_c2_settlement_from_the_billing_most_lines_print() -> None:
    lines = [
        {"line_type": "part", "part_description": "TAIL GATE ASSY", "billing_type": "Insurance"},
        {"line_type": "part", "part_description": "REAR SKID PLATE", "billing_type": "Insurance"},
        {"line_type": "labour", "operation_description": "POLISH", "billing_type": "Customer Paid"},
    ]
    assert visit_rules(_visit(lines=lines))["settlement_type"] == ("Insurance Claim", "billing_words", True)
    assert [billing_of(w) for w in ("Warranty", "INSURANCE", "Customer Paid", "FOC", "Internal")] == [
        "Warranty",
        "Insurance Claim",
        "Customer Paid",
        "Free",
        None,
    ]


def test_c3_key_work_from_labelled_lines() -> None:
    labour_pads = {
        "line_type": "labour",
        "operation_description": "Brake pads rear inspected",
        "amount": "100",
    }
    # Highest amount first, washing last, the strongest action per component, "no component" lines out.
    assert key_work_by_rule([WASH, OIL, labour_pads, PADS, DROP, PASTE]) == [
        "Brake Pads replaced",
        "Engine Oil replaced",
        "Washing & Cleaning",
    ]
    assert key_work_by_rule([DROP, PASTE]) == []


def test_c4_leftovers_and_batches() -> None:
    done = _visit(service_type="Major Repair", total_invoice_amount="3000")
    assert leftovers(done) == {}
    assert leftovers(_visit(lines=[OIL, PASTE, PASTE])) == {
        "service_type": 1,
        "settlement_type": 1,
        "lines": 2,
    }
    assert leftovers({**done, "lines": [OIL, PASTE]}) == {"lines": 1}
    visits = [done, {**done, "lines": [PASTE]}, done]
    planned = batching.plan([(0, "dms.xlsx", {"service_visits": visits})])
    assert [b["visit_indexes"] for b in planned] == [[1]]  # only the visit with an unlabelled line
    assert batching.plan([(0, "dms.xlsx", {"service_visits": [done, done]})]) == []
    # The classify text says what code already decided firmly.
    text = batching.visit_text(0, _visit(service_package="1st Free Service", lines=[PASTE]))
    assert "known: service type Free Service, settlement type Free" in text


def test_c2_c3_in_assemble() -> None:
    visits = [
        _visit(repair_order_number="R1", hints={"warranty_labor_amount": "400"}, service_type="Major Repair"),
        _visit(repair_order_number="R2", service_type="Major Repair", total_invoice_amount="900"),
        _visit(repair_order_number="R3", service_type="Major Repair", total_invoice_amount="900"),
    ]
    labels = {
        "service_visits": [
            {"visit_index": 0, "settlement_type": "Customer Paid"},  # a strong rule wins: Warranty
            {"visit_index": 1, "settlement_type": "Insurance Claim", "key_work": ["Insurance job"]},
            # visit 2 not answered: the weak rule fills Customer Paid, key work comes from the lines
        ]
    }
    history = assemble([doc("a.xlsx")], [{"service_visits": visits}], [labels], today=date(2026, 1, 1))
    got = {v.repair_order_number: (v.settlement_type, v.key_work) for v in history.service_visits}
    assert got == {
        "R1": ("Warranty", ["Engine Oil replaced"]),
        "R2": ("Insurance Claim", ["Insurance job"]),
        "R3": ("Customer Paid", ["Engine Oil replaced"]),
    }


async def test_plan_classification_reports_code_decisions() -> None:
    done = _visit(service_type="Major Repair", total_invoice_amount="3000")
    extraction = {"service_visits": [done, {**done, "lines": [OIL, PASTE]}, _visit(lines=[DROP])]}
    files = _Files({"fil_json": ("dms.json", json.dumps(extraction).encode())})
    ctx = ToolExecContext(tenant_id="t1", user_id="u1", tool_call_id="tcl_1", files=files)
    table = {"document": "dms.xlsx", "tabular": True, "extraction_file_id": "fil_json"}
    result = await plan_classification(PlanArgs(tables=[table]), ctx)
    assert [b.visit_indexes for b in result.batches] == [[1, 2]]
    code = result.code
    assert (code.visits, code.decided, code.leftover_visits, code.leftover_lines) == (3, 1, 2, 1)
    # The third visit only has a pick-up charge: no repair work, so Other by rule; who paid is still open.
    assert code.left == {"lines": 1, "settlement_type": 1}
    assert code.rules == {"billed": 2, "no_repair_work": 1}
    assert code.key_work_by_rule == 2 and code.lines_by_rule == 3
    details = ctx.audit_details
    assert details["visits_decided_by_code"] == 1 and details["leftover_lines"] == 1
    assert (
        details["visit_rules"] == {"billed": 2, "no_repair_work": 1} and details["classify_skipped"] is False
    )
    # Everything decided by code: no batch, the classify step has nothing to do.
    files.files["fil_json"] = ("dms.json", json.dumps({"service_visits": [done]}).encode())
    result = await plan_classification(PlanArgs(tables=[table]), ctx)
    assert result.batches == [] and ctx.audit_details["classify_skipped"] is True


def _part(text: str) -> dict[str, Any]:
    return {"line_type": "part", "part_description": text}


def _labour(text: str) -> dict[str, Any]:
    return {"line_type": "labour", "operation_description": text}


def test_vw_dms_wording() -> None:
    """A VW DMS export's part names (made-up visits in the shape of a real one, test findings 2026-12-05)."""
    service = [
        _labour("Brake pads, front removed+reinstalled"),  # no pad on the bill: taken off and put back
        _labour("Dust and pollen filter remove+reinstall"),  # POLLENFILT fitted: replaced
        _labour("Toothed belt cover remove+install"),  # access to something else, not a timing belt job
        _labour("ENGINE COATING"),
        _labour("Standard Maintenance Service ."),
        _part("POLLENFILT"),
        _part("VWGRSpecG5W 40 1 209L A795"),
        _part("FILTERELEM"),  # next to the engine oil: the oil filter
        _part("PLUG"),  # drain plug and its washer, not spark plugs or washing
        _part("WASHER"),
        _part("RIBBEDBELT"),
    ]
    got = [(lab["component"], lab["action"]) if lab else None for lab in label_lines(service)]
    assert got == [
        ("Brake Pads", "Inspected"),
        ("Cabin / AC Filter", "Replaced"),
        (None, None),
        (None, None),
        (None, None),
        ("Cabin / AC Filter", "Replaced"),
        ("Engine Oil", "Replaced"),
        ("Oil Filter", "Replaced"),
        (None, None),
        (None, None),
        ("Drive Belt", "Replaced"),
    ]
    # An unidentified part may be the one refitted: the refit labour then stays a replacement.
    assert (
        label_lines([_labour("Brake pads, front removed+reinstalled"), _part("SENSOR")])[0]["action"]
        == "Replaced"
    )
    assert label_lines([_part("FILTERELEM")]) == [None]  # no oil change: left to the model

    # A repair order that only washed or checked the car is no repair, whatever the export's type.
    for lines in (
        [_labour("Washing & Cleaning")],
        [_labour("Interior Enrichment Upholstery")],
        [_labour("INSPECTION CHARGES")],
    ):
        rules = visit_rules(_visit(service_type="Major Repair", lines=lines))
        assert rules["service_type"] == ("Other", "no_repair_work", True), lines
    assert "service_type" not in visit_rules(
        _visit(service_type="Regular Service", lines=[_labour("Washing")])
    )
    assert "service_type" not in visit_rules(_visit(service_type="Major Repair", lines=[_part("CLUTCHDISC")]))
    assert "service_type" not in visit_rules(_visit(service_type="Major Repair", lines=[_part("BOLT")]))
    # ... and the rule beats the export's value in assemble.
    visits = [_visit(service_type="Major Repair", total_invoice_amount="0", lines=[_labour("Washing")])]
    history = assemble([doc("a.xlsx")], [{"service_visits": visits}], [], today=date(2026, 1, 1))
    visit = history.service_visits[0]
    assert (visit.service_type, visit.settlement_type) == ("Other", "Free")


def test_vw_part_number_groups_name_the_component() -> None:
    def part(number: str) -> dict[str, Any]:
        return {"line_type": "part", "part_number": number}

    assert part_group_label(part("5JL807217A")) == {
        "component": "Body Panel",
        "action": "Replaced",
        "body_panel": "Front Bumper",
    }
    assert part_group_label(part("5JL 845 011 A NVB"))["body_panel"] == "Windshield"  # type: ignore[index]
    assert part_group_label(part("5QP819644"))["component"] == "Cabin / AC Filter"  # type: ignore[index]
    assert part_group_label(part("04E115561T"))["component"] == "Oil Filter"  # type: ignore[index]
    # Other makes' numbers and VW numbers of no known group stay with the model.
    for number in ("123456789", "16510M68K00", "A0004770302", "N 0138158", "5JL713203A WZI"):
        assert part_group_label(part(number)) is None, number
    # Codes and descriptions listed apart: once the codes name their components, a bare description no
    # rule knows is one of those parts.
    labels = label_lines([part("5JL823031"), {"line_type": "part", "part_description": "HOOD"}])
    assert labels[0]["component"] == "Body Panel"  # type: ignore[index]
    assert labels[1] == {"component": None, "action": None, "body_panel": None}


def test_insurance_and_smp_words_decide_who_paid() -> None:
    claim = "ACC JOB AS PER INS (ICICI),CLAIM NO - MOT17031438,CUST LAIBILITY.RS.1000/-"
    assert visit_rules(_visit(customer_complaint=claim))["settlement_type"][0] == "Insurance Claim"
    refit = {"line_type": "labour", "operation_description": "REMOVE/REFITTING CHARGES AS PER INS."}
    assert visit_rules(_visit(lines=[refit]))["settlement_type"][0] == "Insurance Claim"
    smp = {"line_type": "labour", "operation_description": "3 Yrs/45K KMS Paid Service with SMP Claim"}
    assert visit_rules(_visit(lines=[smp]))["settlement_type"][0] == "Customer Paid"
    assert "settlement_type" not in visit_rules(_visit())  # no evidence: the classifier (or nobody) says
