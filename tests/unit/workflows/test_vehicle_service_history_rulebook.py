"""SHMS Rulebook v1.1 engine: the "Worked Calculator" sample and the "QA Acceptance Tests" sheet (QA-xxx).

The E01-E12 sample is the rulebook's own transcription of the report template PDF, not customer data.
"""

from __future__ import annotations

import copy
from datetime import date
from typing import Any

import pytest

from agent_hub.workflows.library.vehicle_service_history.rulebook import (
    check_config,
    evaluate,
    event_key,
    load_config,
    score,
)

CUTOFF = date(2026, 12, 1)
SAMPLE = [  # Worked Calculator: event, date, km, report service type, invoice INR, settlement
    ("E01", "2019-02-12", 3056, "Free Service", None, "Free"),
    ("E02", "2019-08-26", 7560, "Regular Service", 2450, "Customer Paid"),
    ("E03", "2020-02-14", 11420, "Regular Service", 2650, "Customer Paid"),
    ("E04", "2020-08-28", 15820, "Accident Repair", 22800, "Insurance Claim"),
    ("E05", "2021-02-12", 20050, "Free Service", None, "Free"),
    ("E06", "2021-08-14", 24120, "Regular Service", 3420, "Customer Paid"),
    ("E07", "2022-02-10", 28300, "Regular Service", 3650, "Customer Paid"),
    ("E08", "2022-11-18", 32410, "Free Service", None, "Free"),
    ("E09", "2023-04-10", 36520, "Regular Service", 4120, "Customer Paid"),
    ("E10", "2023-09-25", 41800, "Major Repair", 18600, "Customer Paid"),
    ("E11", "2024-02-03", 45120, "Regular Service", 4850, "Customer Paid"),
    ("E12", "2024-08-12", 48220, "Accident Repair", 28450, "Insurance Claim"),
]
VEHICLE = {
    "vin": "MA1TA2WA1N2A00001",
    "make": "Demo",
    "model": "Sample",
    "model_year": 2022,
    "registration_date": "2022-03-15",
}


def visit(
    ro: str,
    day: str | None,
    km: int | None,
    kind: str | None = "Regular Service",
    amount: float | None = None,
    settlement: str | None = "Customer Paid",
    lines: list[dict[str, Any]] | None = None,
    **extra: Any,
) -> dict[str, Any]:
    return {
        "repair_order_number": ro,
        "service_date": day,
        "odometer_reading": km,
        "service_type": kind,
        "total_invoice_amount": amount,
        "settlement_type": settlement,
        "dealer_code": "D1",
        "dealer_name": "Demo Motors",
        "dealer_city": "Pune",
        "lines": lines or [],
        **extra,
    }


def line(
    component: str | None,
    action: str | None = "Replaced",
    line_type: str = "part",
    amount: float | None = None,
    **extra: Any,
) -> dict[str, Any]:
    return {"component": component, "action": action, "line_type": line_type, "amount": amount, **extra}


def run(
    visits: list[dict[str, Any]], vehicle: dict[str, Any] | None = None, cfg: dict[str, Any] | None = None
) -> dict[str, Any]:
    return evaluate(vehicle or {"vin": "MA1TA2WA1N2A00001"}, visits, cfg=cfg, cutoff=CUTOFF)


def m(snapshot: dict[str, Any], rule: str) -> dict[str, Any]:
    return snapshot["metrics"][rule]  # type: ignore[no-any-return]


@pytest.fixture
def full_cfg() -> dict[str, Any]:
    """Every TBD parameter filled with test values, so the score engine runs end to end."""
    cfg = copy.deepcopy(load_config())
    cfg["maintenance"].update(
        schedules=[
            {"make": "Demo", "model": None, "fuel_type": None, "interval_km": 10000, "interval_months": 12}
        ],
        km_grace=1000,
        day_grace=30,
        km_delay_penalty_slope=10,
        days_delay_penalty_slope=10,
        interval_penalty_cap=20,
        min_valid_intervals=1,
    )
    cfg["odometer"].update(
        min_observations=2,
        plausible_km_per_day_limit=1000,
        rollback_penalty=30,
        jump_penalty=20,
        conflict_penalty=10,
        penalty_cap=60,
    )
    cfg["repair"].update(
        base_severity_penalty_by_class={"Accident Repair": 10, "Major Repair": 8},
        repeat_window_km=5000,
        repeat_window_days=180,
        repeat_intervention_penalty=5,
        min_intervention_coverage=0.5,
        penalty_cap=50,
    )
    return cfg


# --- Worked Calculator ------------------------------------------------------------------------------
def test_worked_calculator_sample() -> None:
    s = run([visit(e, d, km, t, a, b) for e, d, km, t, a, b in SAMPLE], VEHICLE)
    assert m(s, "DM-001")["value"] == 12
    assert (m(s, "DM-002")["value"], m(s, "DM-003")["value"], m(s, "DM-013")["value"]) == (3056, 48220, 45164)
    assert round(m(s, "DM-004")["value"]) == 4106
    assert m(s, "DM-005")["value"] == 2008
    assert round(m(s, "DM-014")["value"]) == 183
    total = m(s, "DM-017")
    assert (total["value"], total["status"], total["known_events"]) == (90990, "partial", 9)  # 3 blank, not 0
    assert m(s, "DM-011")["value"] == pytest.approx(7582.5)
    assert round(m(s, "DM-012")["value"], 2) == 2.01
    assert (m(s, "DM-021")["value"], m(s, "DM-023")["value"]) == (3, 9)
    assert m(s, "DM-019")["accident_or_major"] == 3
    assert m(s, "DM-037")["value"] == 69850
    assert m(s, "DM-041")["value"] == 28450 and m(s, "DM-042")["value"]["service_date"] == "2024-08-12"
    # The sample fails chronology: 7 visits precede the 15 Mar 2022 registration, so nothing is scored.
    early = [w for w in s["warnings"] if w["code"] == "VISIT_BEFORE_REGISTRATION"]
    assert len(early) == 1 and len(early[0]["event_ids"]) == 7
    assert s["status"] == "needs_review"
    assert {m(s, r)["status"] for r in ("DM-047", "DM-048", "DM-049", "DM-053")} == {"not_scorable"}
    assert all(r["rule"] == key and r["status"] for key, r in s["metrics"].items())


# --- QA Acceptance Tests --------------------------------------------------------------------------
def test_qa_001_002_visit_before_registration_or_model_year() -> None:
    by_reg = run([visit("1", "2021-05-01", 100)], {"vin": "X", "registration_date": "2022-03-15"})
    by_year = run([visit("1", "2019-05-01", 100)], {"vin": "X", "model_year": 2022})
    assert by_reg["status"] == by_year["status"] == "needs_review"


def test_qa_003_same_ro_imported_twice_is_one_event_and_qa_040_later_copy_wins() -> None:
    s = run([visit("RO1", "2024-01-01", 1000, amount=100), visit("RO1", "2024-01-01", 1000, amount=120)])
    assert m(s, "DM-001")["value"] == 1 and m(s, "DM-017")["value"] == 120
    assert any(w["code"] == "DUPLICATE_EVENT" for w in s["warnings"])


def test_qa_004_same_ro_at_two_dealers_stays_two_events() -> None:
    a, b = visit("RO111", "2024-01-01", 1000), visit("RO111", "2024-02-01", 2000, dealer_code="D2")
    assert event_key(a) != event_key(b)
    assert m(run([a, b]), "DM-001")["value"] == 2


def test_qa_005_single_service() -> None:
    s = run([visit("1", "2024-01-01", 1000)])
    assert m(s, "DM-004")["status"] == "unavailable" and m(s, "DM-014")["status"] == "unavailable"
    assert m(s, "DM-005")["value"] == 0 and m(s, "DM-005")["reason"] == "Single recorded visit."


def test_qa_006_same_day_visits_are_left_out_of_the_day_average() -> None:
    s = run([visit("1", "2024-01-01", 1000), visit("2", "2024-01-01", 1000), visit("3", "2024-03-01", 3000)])
    assert m(s, "DM-014")["value"] == 60 and m(s, "DM-014")["status"] == "partial"


def test_qa_007_odometer_decrease_is_flagged_not_bridged() -> None:
    s = run([visit("1", "2024-01-01", 30000), visit("2", "2024-06-01", 28000)])
    assert any(w["code"] == "ODOMETER_DECREASE" and w["severity"] == "critical" for w in s["warnings"])
    assert m(s, "DM-004")["status"] == "unavailable" and m(s, "DM-013")["status"] == "unavailable"


def test_qa_008_latest_reading_is_by_date_not_the_maximum() -> None:
    s = run([visit("1", "2024-01-01", 45000), visit("2", "2024-06-01", 44900)])
    assert m(s, "DM-003")["value"] == 44900


def test_qa_009_zero_distance_gives_no_cost_per_km() -> None:
    s = run([visit("1", "2024-01-01", 5000, amount=100), visit("2", "2024-06-01", 5000, amount=100)])
    assert m(s, "DM-013")["value"] == 0 and m(s, "DM-012")["status"] == "unavailable"


def test_qa_010_unrealistic_jump_is_flagged_once_the_limit_is_set(full_cfg: dict[str, Any]) -> None:
    s = run([visit("1", "2024-01-01", 1000), visit("2", "2024-01-02", 11000)], cfg=full_cfg)
    assert any(w["code"] == "ODOMETER_JUMP" for w in s["warnings"])
    assert [a["kind"] for a in m(s, "DM-048")["anomalies"]] == ["jump"]


def test_qa_011_latest_visit_without_odometer() -> None:
    s = run([visit("1", "2024-01-01", 1000), visit("2", "2024-06-01", None)])
    assert m(s, "DM-007")["status"] == "unavailable"
    assert m(s, "DM-003")["value"] == 1000 and m(s, "DM-003")["status"] == "partial"


def test_qa_012_013_unknown_amount_is_not_zero_but_a_recorded_zero_is() -> None:
    unknown = run([visit("1", "2024-01-01", 1000, amount=None), visit("2", "2024-06-01", 2000, amount=500)])
    zero = run([visit("1", "2024-01-01", 1000, amount=0.0), visit("2", "2024-06-01", 2000, amount=500)])
    assert (m(unknown, "DM-017")["value"], m(unknown, "DM-017")["status"]) == (500, "partial")
    assert (m(zero, "DM-017")["value"], m(zero, "DM-017")["status"]) == (500, "ok")


def test_qa_014_017_total_cost_uses_the_invoice_total_whoever_paid() -> None:
    s = run(
        [
            visit("1", "2024-01-01", 1000, "Accident Repair", 28450, "Insurance Claim"),
            visit(
                "2",
                "2024-06-01",
                2000,
                amount=354,
                total_parts_amount=100,
                total_labor_amount=200,
                tax_amount=54,
            ),
        ]
    )
    assert m(s, "DM-017")["value"] == 28450 + 354


def test_qa_016_one_bill_is_never_copied_onto_each_component() -> None:
    lines = [
        line("Body Panel", body_panel="Front Bumper", view="front", amount=9000),
        line("Lights & Bulbs", position="LH", amount=4000),
    ]
    s = run([visit("1", "2024-01-01", 1000, "Accident Repair", 28450, lines=lines)])
    rows = m(s, "DM-027")["value"]
    assert sorted(r["total_amount"] for r in rows) == [4000, 9000]
    assert m(s, "DM-027")["unallocated_by_event"] == {event_key(visit("1", "2024-01-01", 1000)): 15450}


def test_qa_018_fluids_are_not_parts() -> None:
    lines = [line("Engine Oil", part_quantity=4.2), line("Oil Filter", part_quantity=1)]
    assert m(run([visit("1", "2024-01-01", 1000, lines=lines)]), "DM-015")["value"] == 1


def test_qa_019_two_lines_on_one_component_in_one_visit_are_one_intervention() -> None:
    lines = [
        line("Brake Pads", position="Front", amount=2000),
        line("Brake Pads", "Replaced", "labour", 500, position="Front"),
    ]
    rows = m(run([visit("1", "2024-01-01", 1000, lines=lines)]), "DM-027")["value"]
    assert len(rows) == 1 and (rows[0]["parts_amount"], rows[0]["labour_amount"]) == (2000, 500)


def test_line_billing_names_who_paid_each_component() -> None:
    """Citroën: a warranty shock absorber on a customer-paid visit is Warranty in the register, and the
    timeline row says which other payers the visit's lines name."""
    lines = [
        line("Suspension", billing_type="Warranty"),
        line("Cabin / AC Filter", billing_type="Customer Paid"),
        line("Lights & Bulbs"),
    ]
    snapshot = run([visit("1", "2024-01-01", 1000, lines=lines)])
    paid = {r["component"]: r["settlement_type"] for r in m(snapshot, "DM-027")["value"]}
    assert paid == {
        "Suspension": "Warranty",
        "Cabin / AC Filter": "Customer Paid",
        "Lights & Bulbs": "Customer Paid",
    }
    assert m(snapshot, "DM-020")["value"][0]["line_billing"] == ["Warranty"]


def test_qa_020_left_and_right_stay_apart() -> None:
    lines = [line("Body Panel", body_panel="Headlamp LH"), line("Body Panel", body_panel="Headlamp RH")]
    assert m(run([visit("1", "2024-01-01", 1000, lines=lines)]), "DM-016")["value"] == 2


def test_qa_021_routine_brake_pad_replacement_is_not_a_repair_event() -> None:
    s = run([visit("1", "2024-01-01", 1000, "Regular Service", lines=[line("Brake Pads", position="Front")])])
    assert m(s, "DM-021")["value"] == 0 and m(s, "DM-023")["value"] == 1


def test_qa_025_conflicting_panel_actions_are_shown_as_such() -> None:
    s = run(
        [
            visit(
                "1",
                "2024-01-01",
                1000,
                "Accident Repair",
                lines=[line("Body Panel", body_panel="Front Bumper", view="front")],
            ),
            visit(
                "2",
                "2024-06-01",
                5000,
                "Accident Repair",
                lines=[line("Body Panel", "Repaired", "labour", body_panel="Front Bumper", view="front")],
            ),
        ]
    )
    assert m(s, "DM-045")["value"] == [
        {"panel": "Front Bumper", "actions": ["Replaced", "Repaired"], "conflicting": True}
    ]
    assert m(s, "DM-032")["value"][0]["actions"] == ["Replaced", "Repaired"]


def test_qa_030_031_no_body_work_is_not_no_damage_and_one_ro_is_one_event() -> None:
    lines = [
        line("Body Panel", body_panel="Front Bumper", view="front"),
        line("Body Panel", body_panel="Bonnet", view="top"),
    ]
    s = run([visit("1", "2024-01-01", 1000, "Accident Repair", lines=lines)])
    assert m(s, "DM-043")["value"] == 1
    assert m(s, "DM-046")["value"]["rear"] == "No recorded body work in available records"
    assert "front" not in m(s, "DM-046")["value"]


def test_qa_032_no_oem_schedule_means_maintenance_is_not_scorable(full_cfg: dict[str, Any]) -> None:
    s = run(
        [visit("1", "2024-01-01", 1000), visit("2", "2025-01-01", 11000)],
        {"vin": "X", "make": "Other"},
        full_cfg,
    )
    assert m(s, "DM-047")["status"] == "not_scorable" and "DEC-02" in m(s, "DM-047")["reason"]


def test_qa_033_no_odometer_observations(full_cfg: dict[str, Any]) -> None:
    s = run([visit("1", "2024-01-01", None), visit("2", "2025-01-01", None)], cfg=full_cfg)
    assert m(s, "DM-048")["status"] == "not_scorable"


def test_qa_034_routine_consumables_only_do_not_lower_the_repair_score(full_cfg: dict[str, Any]) -> None:
    oil = [line("Engine Oil", part_quantity=4), line("Oil Filter", part_quantity=1)]
    s = run(
        [visit("1", "2024-01-01", 1000, lines=oil), visit("2", "2024-07-01", 9000, lines=oil)], cfg=full_cfg
    )
    assert m(s, "DM-049")["value"] == 100


def test_qa_035_missing_dimension_suppresses_the_overall_score(full_cfg: dict[str, Any]) -> None:
    s = run(
        [visit("1", "2024-01-01", 1000), visit("2", "2025-01-01", 11000)],
        {"vin": "X", "make": "Other"},
        full_cfg,
    )
    assert m(s, "DM-048")["status"] == "ok" and m(s, "DM-053")["status"] == "not_scorable"
    assert m(s, "DM-054")["status"] == "not_scorable"


def test_qa_036_weights_must_add_up_to_one() -> None:
    cfg = copy.deepcopy(load_config())
    cfg["score"]["repair_weight"] = 0.25
    with pytest.raises(ValueError, match="add up to 1"):
        check_config(cfg)


def test_qa_037_sample_dimension_scores_give_75_6(
    monkeypatch: pytest.MonkeyPatch, full_cfg: dict[str, Any]
) -> None:
    for name, value, rule in (
        ("maintenance", 82, "DM-047"),
        ("odometer", 76, "DM-048"),
        ("repair", 68, "DM-049"),
    ):
        monkeypatch.setattr(score, name, lambda *_, v=value, r=rule: {"rule": r, "value": v, "status": "ok"})
    full_cfg["score"]["score_bands"] = [
        {"min": 70, "label": "Generally positive recorded indicators"},
        {"min": 0, "label": "Low"},
    ]
    s = run([visit("1", "2024-01-01", 1000)], cfg=full_cfg)
    assert m(s, "DM-053")["display"] == 75.6
    assert (m(s, "DM-050")["value"], m(s, "DM-051")["value"]) == (pytest.approx(32.8), pytest.approx(19.0))
    assert m(s, "DM-054")["value"] == "Generally positive recorded indicators"


def test_qa_038_dimension_scores_stay_within_0_and_100(full_cfg: dict[str, Any]) -> None:
    drops = [visit(str(i), f"2024-0{i}-01", 9000 - i * 1000) for i in range(1, 6)]
    full_cfg["odometer"]["penalty_cap"] = 500
    assert m(run(drops, cfg=full_cfg), "DM-048")["value"] == 0


def test_qa_039_no_component_detail_means_repair_is_not_scorable(full_cfg: dict[str, Any]) -> None:
    s = run([visit("1", "2024-01-01", 1000, "Accident Repair"), visit("2", "2025-01-01", 9000)], cfg=full_cfg)
    assert m(s, "DM-049")["status"] == "not_scorable"


def test_repeat_failure_within_the_window_is_penalised(full_cfg: dict[str, Any]) -> None:
    clutch = [line("Clutch")]
    s = run(
        [
            visit("1", "2024-01-01", 1000, "Major Repair", lines=clutch),
            visit("2", "2024-03-01", 3000, "Major Repair", lines=clutch),
        ],
        cfg=full_cfg,
    )
    dim = m(s, "DM-049")
    assert len(dim["repeats"]) == 1 and dim["value"] == 100 - (8 + 8 + 5)


@pytest.mark.parametrize(
    "qa, waits_for",
    [
        ("QA-015 two invoices for one visit", "DEC-10: the workflow returns one invoice per visit"),
        (
            "QA-022…024, 026, 027, 029 the sample PDF's own contradictions",
            "checks of the template text, not the engine",
        ),
    ],
)
def test_not_covered_yet(qa: str, waits_for: str) -> None:
    pytest.skip(f"{qa}: {waits_for}")
