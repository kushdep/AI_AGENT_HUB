"""Field-level accuracy and timing for document extraction workflows (vehicle-service-history).

A dataset (``config/evals/vehicle-service-history.json``) lists cases with hand-checked ``expected``
contracts. Each case is run through ``POST /v1/workflows/vehicle-service-history/invoke`` and the response
is saved as ``<responses>/<case id>.json``; this module compares the two.

Only values present (non-null) in ``expected`` are scored, so a partially labelled case is fine. Visits are
paired by repair-order number, then invoice number, then service date and odometer, then the service date
alone when it is on one visit only on each side; lines by part number, operation code, then description. A
missed visit or line counts every expected field in it as wrong; visits the workflow invented lower
``visit_precision``. Cases with no saved response are not scored and are counted in ``cases_missing``. Text
compares case- and spacing-insensitively; numbers within 1% (at least 1).
"""

from __future__ import annotations

import re
from collections import Counter
from collections.abc import Mapping, Sequence
from dataclasses import dataclass, field
from statistics import mean, median
from typing import Any

from agent_hub.workflows.library.vehicle_service_history.models import ServiceLine, ServiceVisit, Vehicle

VEHICLE_FIELDS = tuple(f for f in Vehicle.model_fields if f not in ("source", "field_origins"))
VISIT_FIELDS = tuple(f for f in ServiceVisit.model_fields if f not in ("key_work", "lines", "source"))
LINE_FIELDS = tuple(f for f in ServiceLine.model_fields if f not in ("view", "source"))


@dataclass
class Tally:
    correct: int = 0
    total: int = 0

    def add(self, ok: bool) -> None:
        self.total += 1
        self.correct += int(ok)

    @property
    def accuracy(self) -> float | None:
        return round(self.correct / self.total, 4) if self.total else None


@dataclass
class CaseScore:
    case_id: str
    fields: dict[str, Tally] = field(default_factory=dict)
    visits_expected: int = 0
    visits_found: int = 0
    visits_matched: int = 0
    mismatches: list[dict[str, Any]] = field(default_factory=list)

    def tally(self, name: str) -> Tally:
        return self.fields.setdefault(name, Tally())


def _norm_text(value: Any) -> str:
    return re.sub(r"[\s\-_/.,:]", "", str(value)).casefold()


def _number(value: Any) -> float | None:
    if isinstance(value, bool) or value is None:
        return None
    if isinstance(value, int | float):
        return float(value)
    try:
        return float(re.sub(r"[^\d.\-]", "", str(value)))
    except ValueError:
        return None


def same(expected: Any, actual: Any) -> bool:
    if actual is None:
        return False
    a, b = _number(expected), _number(actual)
    if (
        isinstance(expected, int | float)
        and not isinstance(expected, bool)
        and a is not None
        and b is not None
    ):
        return abs(a - b) <= max(1.0, 0.01 * abs(a))
    return _norm_text(expected) == _norm_text(actual)


def _visit_keys(visit: Mapping[str, Any]) -> list[tuple[Any, ...]]:
    keys: list[tuple[Any, ...]] = []
    if visit.get("repair_order_number"):
        keys.append(("ro", _norm_text(visit["repair_order_number"])))
    if visit.get("invoice_number"):
        keys.append(("invoice", _norm_text(visit["invoice_number"])))
    if visit.get("service_date") and _number(visit.get("odometer_reading")) is not None:
        keys.append(("visit", str(visit["service_date"]), round(_number(visit["odometer_reading"]) or 0)))
    return keys


def _pair(
    expected: Sequence[Mapping[str, Any]],
    actual: Sequence[Mapping[str, Any]],
    keys: Any,
) -> list[tuple[Mapping[str, Any], Mapping[str, Any] | None]]:
    free = list(range(len(actual)))
    pairs: list[tuple[Mapping[str, Any], Mapping[str, Any] | None]] = []
    for item in expected:
        # keys are strongest first (RO, invoice, then date + km): two visits on one day with the same km
        # must pair on their RO, not on whichever came first
        match = None
        for key in keys(item):
            match = next((i for i in free if key in keys(actual[i])), None)
            if match is not None:
                break
        if match is not None:
            free.remove(match)
        pairs.append((item, actual[match] if match is not None else None))
    return pairs


def _pair_by_date(
    pairs: list[tuple[Mapping[str, Any], Mapping[str, Any] | None]], actual: Sequence[Mapping[str, Any]]
) -> list[tuple[Mapping[str, Any], Mapping[str, Any] | None]]:
    """Visits still unpaired join on the service date alone when that date is on one visit only, on each
    side: a visit found without its RO, invoice and km is scored field by field instead of missed twice."""
    dates = lambda visits: Counter(str(v["service_date"]) for v in visits if v.get("service_date"))  # noqa: E731
    once = {d for d, n in dates([w for w, _ in pairs]).items() if n == 1}
    once &= {d for d, n in dates(actual).items() if n == 1}
    used = {id(g) for _, g in pairs if g is not None}
    free = {
        str(v["service_date"]): v for v in actual if id(v) not in used and str(v.get("service_date")) in once
    }
    return [(w, g if g is not None else free.get(str(w.get("service_date")))) for w, g in pairs]


def _line_keys(line: Mapping[str, Any]) -> list[tuple[str, str]]:
    keys = []
    if line.get("part_number"):
        keys.append(("part", _norm_text(line["part_number"])))
    if line.get("operation_code"):
        keys.append(("operation", _norm_text(line["operation_code"])))
    if description := line.get("operation_description") or line.get("part_description"):
        keys.append(("text", _norm_text(description)))
    return keys


def _score_fields(
    score: CaseScore,
    prefix: str,
    names: Sequence[str],
    expected: Mapping[str, Any],
    actual: Mapping[str, Any] | None,
    path: str,
) -> None:
    for name in names:
        want = expected.get(name)
        if want is None:
            continue
        got = (actual or {}).get(name)
        ok = same(want, got)
        score.tally(f"{prefix}.{name}").add(ok)
        if not ok:
            score.mismatches.append({"path": f"{path}.{name}", "expected": want, "actual": got})


def _labelled(visit: Mapping[str, Any]) -> bool:
    """An expected visit with no value at all (a template row) is not scored."""
    lines = [line for line in visit.get("lines") or [] if isinstance(line, Mapping)]
    return any(visit.get(f) is not None for f in VISIT_FIELDS) or any(
        line.get(f) is not None for line in lines for f in LINE_FIELDS
    )


def contract_of(response: Mapping[str, Any]) -> Mapping[str, Any]:
    """The output contract from a saved workflow response, or the contract itself."""
    output = response.get("output")
    if isinstance(output, Mapping) and isinstance(output.get("history"), Mapping):
        output = output["history"]  # {history, stored, report} since the store and report steps
    return output if isinstance(output, Mapping) and "service_visits" in output else response


def score_case(case_id: str, expected: Mapping[str, Any], actual: Mapping[str, Any]) -> CaseScore:
    score = CaseScore(case_id)
    _score_fields(
        score, "vehicle", VEHICLE_FIELDS, expected.get("vehicle") or {}, actual.get("vehicle"), "vehicle"
    )
    want_visits = [v for v in expected.get("service_visits") or [] if isinstance(v, Mapping) and _labelled(v)]
    got_visits = [v for v in actual.get("service_visits") or [] if isinstance(v, Mapping)]
    score.visits_expected, score.visits_found = len(want_visits), len(got_visits)
    for i, (want, got) in enumerate(_pair_by_date(_pair(want_visits, got_visits, _visit_keys), got_visits)):
        path = f"service_visits[{i}]"
        if got is not None:
            score.visits_matched += 1
        else:
            score.mismatches.append({"path": path, "expected": "a visit", "actual": None})
        _score_fields(score, "service_visit", VISIT_FIELDS, want, got, path)
        want_lines = [line for line in want.get("lines") or [] if isinstance(line, Mapping)]
        got_lines = [line for line in (got or {}).get("lines") or [] if isinstance(line, Mapping)]
        for j, (line, found) in enumerate(_pair(want_lines, got_lines, _line_keys)):
            _score_fields(score, "line", LINE_FIELDS, line, found, f"{path}.lines[{j}]")
    return score


def _timings(response: Mapping[str, Any]) -> dict[str, Any] | None:
    steps = response.get("steps")
    if not isinstance(steps, Mapping) or "duration_ms" not in response:
        return None
    per_step = {name: step.get("duration_ms") for name, step in steps.items() if isinstance(step, Mapping)}
    items = {
        name: [i.get("duration_ms") for i in step.get("items") or [] if isinstance(i, Mapping)]
        for name, step in steps.items()
        if isinstance(step, Mapping) and step.get("items")
    }
    return {"total_ms": response.get("duration_ms"), "steps_ms": per_step, "items_ms": items}


def report(dataset: Mapping[str, Any], responses: Mapping[str, Mapping[str, Any]]) -> dict[str, Any]:
    """Accuracy per field and overall, visit recall and precision, and timings, over every case."""
    totals: dict[str, Tally] = {}
    cases: list[dict[str, Any]] = []
    expected_visits = found_visits = matched_visits = 0
    durations: list[float] = []
    for case in dataset.get("cases") or []:
        case_id = str(case["id"])
        response = responses.get(case_id)
        if response is None:
            cases.append({"id": case_id, "missing_response": True})
            continue
        score = score_case(case_id, case.get("expected") or {}, contract_of(response))
        for name, tally in score.fields.items():
            total = totals.setdefault(name, Tally())
            total.correct += tally.correct
            total.total += tally.total
        expected_visits += score.visits_expected
        found_visits += score.visits_found
        matched_visits += score.visits_matched
        timing = _timings(response)
        if timing and isinstance(timing["total_ms"], int | float):
            durations.append(float(timing["total_ms"]))
        correct = sum(t.correct for t in score.fields.values())
        scored = sum(t.total for t in score.fields.values())
        cases.append(
            {
                "id": case_id,
                "kind": case.get("kind"),
                "status": response.get("status"),
                "accuracy": round(correct / scored, 4) if scored else None,
                "service_visits": {
                    "expected": score.visits_expected,
                    "found": score.visits_found,
                    "matched": score.visits_matched,
                },
                "timing": timing,
                "mismatches": score.mismatches[:50],
            }
        )
    correct = sum(t.correct for t in totals.values())
    scored = sum(t.total for t in totals.values())
    return {
        "dataset": dataset.get("id"),
        "revision": dataset.get("revision"),
        "accuracy": round(correct / scored, 4) if scored else None,
        "cases_missing": sum(1 for c in cases if c.get("missing_response")),
        "fields": {
            name: {"accuracy": t.accuracy, "correct": t.correct, "total": t.total}
            for name, t in sorted(totals.items())
        },
        "visit_recall": round(matched_visits / expected_visits, 4) if expected_visits else None,
        "visit_precision": round(matched_visits / found_visits, 4) if found_visits else None,
        "duration_ms": {
            "mean": round(mean(durations)) if durations else None,
            "median": round(median(durations)) if durations else None,
            "max": round(max(durations)) if durations else None,
        },
        "cases": cases,
    }
