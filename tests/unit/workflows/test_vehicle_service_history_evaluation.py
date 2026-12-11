"""Phase 4 scoring: field-level accuracy, visit pairing and timings from saved workflow responses."""

from __future__ import annotations

import json
from pathlib import Path

from typer.testing import CliRunner

from agent_hub.cli import app
from agent_hub.workflows.library.vehicle_service_history.evaluation import (
    contract_of,
    report,
    same,
    score_case,
)

ROOT = Path(__file__).resolve().parents[3]
EXPECTED = {
    "vehicle": {"vin": "1M8GDM9AXKP042788", "registration_number": "DL 01 AB 1234", "make": None},
    "service_visits": [
        {
            "repair_order_number": "RO-77",
            "service_date": "2025-03-14",
            "total_invoice_amount": 5900,
            "service_type": "Regular Service",
            "lines": [
                {
                    "part_number": "EO-1",
                    "part_description": "Engine oil",
                    "amount": 2600,
                    "component": "Engine Oil",
                },
                {"part_description": "Oil filter", "amount": 400},
            ],
        },
        {"invoice_number": "INV-9", "total_invoice_amount": 100},
    ],
}
ACTUAL = {
    "vehicle": {"vin": "1M8GDM9AXKP042788", "registration_number": "DL01AB1234"},
    "service_visits": [
        {"service_date": "2024-01-01", "invoice_number": "INV-1", "total_invoice_amount": 50, "lines": []},
        {
            "repair_order_number": "ro 77",
            "service_date": "2025-03-14",
            "total_invoice_amount": 5905,
            "service_type": "Free Service",
            "lines": [
                {
                    "part_description": "ENGINE OIL 5W30",
                    "part_number": "EO-1",
                    "amount": 2600,
                    "component": "Engine Oil",
                },
            ],
        },
    ],
}
RESPONSE = {
    "workflow": "vehicle-service-history",
    "status": "succeeded",
    "output": ACTUAL,
    "duration_ms": 120_000,
    "steps": {
        "parse": {"status": "succeeded", "duration_ms": 30_000, "items": [{"duration_ms": 30_000}]},
        "visits": {"status": "succeeded", "duration_ms": 80_000, "items": [{"duration_ms": 80_000}]},
    },
}


def test_comparisons() -> None:
    assert same("DL 01 AB 1234", "dl01ab1234") and same(5900, 5905) and not same(5900, 5980)
    assert not same("x", None) and same("2025-03-14", "2025-03-14")


def test_case_score_pairs_visits_and_lines() -> None:
    score = score_case("c1", EXPECTED, ACTUAL)
    fields = {name: (t.correct, t.total) for name, t in score.fields.items()}
    assert fields["vehicle.vin"] == (1, 1) and fields["vehicle.registration_number"] == (1, 1)
    assert "vehicle.make" not in fields  # null in expected: not scored
    assert fields["service_visit.repair_order_number"] == (1, 1)
    assert fields["service_visit.total_invoice_amount"] == (1, 2)  # INV-9 was missed
    assert fields["service_visit.service_type"] == (0, 1)
    # EO-1 paired by part number (description differs); the oil filter line was missed.
    assert fields["line.part_number"] == (1, 1) and fields["line.part_description"] == (0, 2)
    assert (score.visits_expected, score.visits_found, score.visits_matched) == (2, 2, 1)
    assert {"path": "service_visits[1]", "expected": "a visit", "actual": None} in score.mismatches


def test_report_and_cli(tmp_path: Path) -> None:
    dataset = {
        "id": "vsh",
        "revision": 1,
        "cases": [{"id": "c1", "kind": "scanned_pdf", "expected": EXPECTED}, {"id": "c2", "expected": {}}],
    }
    result = report(dataset, {"c1": RESPONSE})
    assert result["visit_recall"] == 0.5 and result["visit_precision"] == 0.5
    assert result["duration_ms"] == {"mean": 120_000, "median": 120_000, "max": 120_000}
    [first, second] = result["cases"]
    assert first["timing"]["items_ms"] == {"parse": [30_000], "visits": [80_000]}
    assert second == {"id": "c2", "missing_response": True}
    assert result["cases_missing"] == 1

    (tmp_path / "dataset.json").write_text(json.dumps(dataset))
    (tmp_path / "responses").mkdir()
    (tmp_path / "responses" / "c1.json").write_text(json.dumps(RESPONSE))
    out = tmp_path / "report.json"
    run = CliRunner().invoke(
        app, ["eval-extraction", str(tmp_path / "dataset.json"), str(tmp_path / "responses"), str(out)]
    )
    assert run.exit_code == 0, run.output
    assert "visit_recall=0.5" in run.output and json.loads(out.read_text())["accuracy"] == result["accuracy"]
    assert "missing=1" in run.output


def test_visit_pairs_on_a_date_found_once_on_each_side() -> None:
    expected = {
        "service_visits": [
            {"repair_order_number": "000403", "service_date": "2019-02-11", "odometer_reading": 1657},
            {"repair_order_number": "A1", "service_date": "2020-05-01", "odometer_reading": 10},
            {"repair_order_number": "A2", "service_date": "2020-05-01", "odometer_reading": 20},
        ]
    }
    actual = {
        "service_visits": [
            {"service_date": "2019-02-11"},  # no RO, invoice or km: paired on its date
            {"service_date": "2020-05-01"},  # the date is on two expected visits: not paired
        ]
    }
    score = score_case("c", expected, actual)
    fields = {name: (t.correct, t.total) for name, t in score.fields.items()}
    assert (score.visits_matched, fields["service_visit.service_date"]) == (1, (1, 3))
    assert fields["service_visit.repair_order_number"] == (0, 3)


def test_two_visits_on_one_day_with_one_km_pair_on_their_ro() -> None:
    # Volvo: two ROs on 2021-02-02 at 9464 km; date + km must not pair the first one with the wrong RO.
    visit = lambda ro: {"repair_order_number": ro, "service_date": "2021-02-02", "odometer_reading": 9464}  # noqa: E731
    score = score_case(
        "c",
        {"service_visits": [visit("2610"), visit("2612")]},
        {"service_visits": [visit("2612"), visit("2610")]},
    )
    assert score.fields["service_visit.repair_order_number"].correct == 2 and not score.mismatches


def test_dataset_template_is_scorable() -> None:
    dataset = json.loads((ROOT / "config/evals/vehicle-service-history.json").read_text())
    result = report(dataset, {"example-template": {"vehicle": {}, "service_visits": []}})
    # The template's expected values are all null, so nothing is scored and no visit is "missed".
    assert (result["accuracy"], result["visit_recall"]) == (None, None)


def test_contract_of_reads_the_history_of_the_new_output_shape() -> None:
    history = {"vehicle": {}, "service_visits": []}
    assert contract_of({"output": {"history": history, "stored": None, "report": None}}) is history
    assert contract_of({"output": history}) is history  # responses saved before the store step
    assert contract_of(history) is history
