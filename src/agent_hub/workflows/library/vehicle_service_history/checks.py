"""Steps E3-E7 of the central evaluator: one rule set for the records of every path.

- **E3 type and format** (``check_value``): the VIN (17 characters without I, O, Q; check digit), the
  registration number, and each field's bounds and length **read from its** ``canonical.yaml`` **rule**, not
  listed here: "Positive integer; >= 0 and <= 1,000,000" gives the odometer 0..1,000,000, "1980 <= year <=
  Current_Year + 1" the model year, "1990-01-01 <= Date" the service date, "VARCHAR 30" / "Alphanumeric 4-30
  chars" a length. Fields the dictionary does not define (a line's ``amount``, the discount) have no bound,
  so a negative line (a return, a discount line) is fine. A date after today is E5's "in the future".
- **E4 allowed values** (``check_value``): an enum value must be one of its field's allowed values (the
  template lists for service and settlement type, the dictionary's for fuel type); the make is looked up
  among the makes the format registry and the VIN table know (an unknown make is information only).
- **E5 cross-field** (``check_visit``): parts + labour (+ tax - discount) = total, line amounts add up,
  delivery not before the service date and at most 180 days after it, next service after the service date,
  no future dates, a part line's quantity x unit price = its amount.
- **E6 across records** (``check_odometer`` and the merge in ``assemble``): the odometer never decreases;
  one visit seen with two repair-order numbers, invoice numbers, dates or odometers is a conflict.
- **E7 decide** (``decide``): a **Tier 1** field that is unreadable (E1), out of its format (E3) or not
  allowed (E4) goes to model repair (E8), and so does a Tier 1 field a *document* (not a spreadsheet) left
  empty on some of its records while others have it (the model may have missed it on that page). A field
  missing from every record of a document is not sent: the document does not print it. Tier 2 / 3 problems,
  E5 and E6 stay review items.

Every check adds review items and never changes a value. ``Evaluation`` collects what each step found, for
the monitor and for E7.

TO RECONSIDER: bounds come from free-text rules (a rule the parser does not understand checks nothing); the
VIN check digit and the registration format are not repaired (a model would only guess); the 180-day
turnaround and the 1% / Rs 1 tolerance are not from the dictionary.
"""

from __future__ import annotations

import re
from collections import Counter
from collections.abc import Callable, Sequence
from dataclasses import dataclass, field
from datetime import date
from functools import lru_cache
from typing import Any

from pydantic import BaseModel

from agent_hub.workflows.library.vehicle_service_history.canonical import load_canonical
from agent_hub.workflows.library.vehicle_service_history.columns import WMI_MAKES
from agent_hub.workflows.library.vehicle_service_history.formats import load_profiles, same_brand
from agent_hub.workflows.library.vehicle_service_history.models import (
    ServiceLine,
    ServiceVisit,
    Severity,
    Source,
    Vehicle,
)
from agent_hub.workflows.library.vehicle_service_history.normalise import kind_of
from agent_hub.workflows.library.vehicle_service_history.required import (
    CLASSIFIED,
    LINE_TYPES,
    ONE_OF,
    Section,
    tier1,
)

MODELS: dict[Section, type[BaseModel]] = {"vehicle": Vehicle, "visit": ServiceVisit, "line": ServiceLine}
SECTION_OF: dict[type[BaseModel], Section] = {model: section for section, model in MODELS.items()}
VIN_WEIGHTS = (8, 7, 6, 5, 4, 3, 2, 10, 0, 9, 8, 7, 6, 5, 4, 3, 2)
VIN_VALUES = {
    **{str(d): d for d in range(10)},
    **dict(zip("ABCDEFGH", range(1, 9), strict=True)),
    **dict(zip("JKLMN", range(1, 6), strict=True)),
    "P": 7,
    "R": 9,
    **dict(zip("STUVWXYZ", range(2, 10), strict=True)),
}
VIN_CHARS = re.compile(r"^[A-HJ-NPR-Z0-9]{17}$")
# State code, RTO number, series letters, number (MH12AB1234, DL3CAF0001) or the Bharat series (22BH1234AA).
REGISTRATION = re.compile(r"^(?:[A-Z]{2}\d{1,2}[A-Z]{0,3}\d{1,4}|\d{2}BH\d{4}[A-Z]{1,2})$")
MAX_TURNAROUND_DAYS = 180
# Problems E7 sends to model repair when they are on a Tier 1 field. The VIN check digit and the
# registration format are not: a model could only guess another character.
REPAIRABLE = {"VALUE_UNREADABLE", "DATE_UNREADABLE", "VALUE_OUT_OF_RANGE", "DATE_OUT_OF_RANGE", "VIN_INVALID"}
REPAIRABLE |= {"VALUE_NOT_ALLOWED", "MISSING_FIELD"}
# Step P2: never sent to model repair. They decide which records are one visit, and a model asked for a
# missing one copies a neighbour's (test findings P1, BYD run 2: three repaired RO numbers merged two visits
# into others). A missing one stays a review item.
NOT_REPAIRED = frozenset({"repair_order_number", "invoice_number"})

Problem = tuple[Severity, str, str]  # severity, code, message


# --- the dictionary's rules --------------------------------------------------------------------------
@dataclass(frozen=True)
class Bounds:
    low: float | None = None
    high: float | None = None
    low_open: bool = False  # "> 0.00": zero is not allowed
    years_ahead: int | None = None  # "<= Current_Year + 1"
    low_date: str | None = None  # "1990-01-01 <= Date"
    min_length: int | None = None
    max_length: int | None = None


def _num(text: str) -> float:
    return float(text.replace(",", ""))


@lru_cache(maxsize=256)
def bounds(name: str) -> Bounds:
    """The bounds ``canonical.yaml`` gives field ``name`` in its rule and data type (empty when none)."""
    entry = load_canonical().field(name)
    if entry is None:
        return Bounds()
    rules, data_type = entry.rules, entry.data_type
    found: dict[str, Any] = {}
    if data_type.lower().startswith(("date", "string", "enum")):
        if low := re.search(r"(\d{4}-\d{2}-\d{2})\s*<=", rules):
            found["low_date"] = low[1]
    else:
        number = r"(\d[\d,]*(?:\.\d+)?)"
        if low := re.search(number + r"\s*<=", rules) or re.search(r">=\s*" + number, rules):
            found["low"] = _num(low[1])
        elif low := re.search(r"(?<![<>=])>\s*" + number, rules):
            found["low"], found["low_open"] = _num(low[1]), True
        if ahead := re.search(r"<=\s*current_year\s*\+\s*(\d+)", rules, re.I):
            found["years_ahead"] = int(ahead[1])
        elif high := re.search(r"<=\s*" + number, rules):
            found["high"] = _num(high[1])
    if data_type.lower().startswith("string") and name not in ("vin", "registration_number"):
        if span := re.search(r"(?:length\s*)?(\d+)\s*-\s*(\d+)\s*char", rules, re.I) or re.search(
            r"length\s*(\d+)\s*-\s*(\d+)", rules, re.I
        ):
            found["min_length"], found["max_length"] = int(span[1]), int(span[2])
        elif size := re.search(r"varchar\s*(\d+)", data_type, re.I):
            found["max_length"] = int(size[1])
    return Bounds(**found)


@lru_cache(maxsize=1)
def known_makes() -> tuple[str, ...]:
    """Makes the VIN table and the format registry know (E4's lookup for ``make``)."""
    names = {*WMI_MAKES.values(), *(p.brand for p in load_profiles() if p.brand and p.brand != "Unknown")}
    return tuple(sorted(names))


def vin_check_digit(vin: str) -> str:
    total = sum(VIN_VALUES[c] * w for c, w in zip(vin, VIN_WEIGHTS, strict=True))
    remainder = total % 11
    return "X" if remainder == 10 else str(remainder)


def _key(value: str | None) -> str:
    return re.sub(r"[\s/\-_.]", "", value or "").upper()


def _show(value: float) -> str:
    return f"{value:,.0f}" if float(value).is_integer() else f"{value:,}"


# --- E3 / E4: one value -------------------------------------------------------------------------------
def check_value(model: type[BaseModel], name: str, value: Any, today: date) -> list[Problem]:
    """Steps E3 and E4 for one normalised value (``None`` is E2's business)."""
    if value is None:
        return []
    if name == "vin":
        if not VIN_CHARS.match(str(value)):
            return [
                ("error", "VIN_INVALID", f"VIN {value!r} must be 17 characters of A-Z (no I, O, Q) and 0-9.")
            ]
        if vin_check_digit(str(value)) != str(value)[8]:
            message = (
                "The VIN check digit (position 9) does not match; it is mandatory only for North American "
                "VINs, so compare the VIN with the registration certificate."
            )
            return [("warning", "VIN_CHECK_DIGIT", message)]
        return []
    if name == "registration_number":
        if not REGISTRATION.match(_key(str(value))):
            message = (
                f"{value!r} does not look like an Indian registration number (MH12AB1234 or 22BH1234AA)."
            )
            return [("warning", "REGISTRATION_FORMAT", message)]
        return []
    problems: list[Problem] = []
    kind = kind_of(model, name)
    rule = bounds(name)
    if kind.kind in ("number", "integer") and isinstance(value, int | float):
        high = today.year + rule.years_ahead if rule.years_ahead is not None else rule.high
        too_low = rule.low is not None and (value <= rule.low if rule.low_open else value < rule.low)
        if too_low or (high is not None and value > high):
            low = "" if rule.low is None else f"{'above' if rule.low_open else 'from'} {_show(rule.low)}"
            span = " and ".join(p for p in (low, "" if high is None else f"up to {_show(high)}") if p)
            problems.append(("warning", "VALUE_OUT_OF_RANGE", f"{name} {_show(value)} is outside {span}."))
    if kind.kind == "date" and rule.low_date and str(value) < rule.low_date:
        problems.append(("warning", "DATE_OUT_OF_RANGE", f"{name} {value} is before {rule.low_date}."))
    too_long = bool(rule.max_length) and len(str(value)) > (rule.max_length or 0)
    too_short = bool(rule.min_length) and len(str(value)) < (rule.min_length or 0)
    if kind.kind in ("text", "identifier") and isinstance(value, str) and (too_long or too_short):
        span = f"{rule.min_length}-{rule.max_length}" if rule.min_length else f"at most {rule.max_length}"
        problems.append(("warning", "VALUE_LENGTH", f"{name} {value!r} should be {span} characters long."))
    if kind.kind == "enum" and kind.allowed and value not in kind.allowed:
        allowed = ", ".join(kind.allowed)
        problems.append(("warning", "VALUE_NOT_ALLOWED", f"{name} {value!r} is not one of {allowed}."))
    if name == "make" and not any(same_brand(str(value), make) for make in known_makes()):
        problems.append(
            ("info", "MAKE_UNKNOWN", f"Make {value!r} is not a make the format registry or VIN table knows.")
        )
    return problems


# --- what the evaluator found -------------------------------------------------------------------------
@dataclass
class Finding:
    """A problem on one field of one record as the document gave it (before visits are merged)."""

    path: str  # documents[i].service_visits[j].lines[k].field
    section: Section
    field: str
    document: int  # position in upload order
    page: int | None
    code: str
    raw: Any  # the value as the document wrote it (None when missing)
    message: str


@dataclass
class Evaluation:
    """What steps E3-E7 found, for the monitor and for step E7."""

    e3: Counter[str] = field(default_factory=Counter)  # "visit.odometer_reading VALUE_OUT_OF_RANGE" -> n
    e4: Counter[str] = field(default_factory=Counter)
    e5: Counter[str] = field(default_factory=Counter)  # code -> n
    e6: Counter[str] = field(default_factory=Counter)
    findings: list[Finding] = field(default_factory=list)
    records: Counter[int] = field(default_factory=Counter)  # document position -> records checked
    # (document position, section, field) -> [records it applies to, paths of those without it]
    presence: dict[tuple[int, Section, str], list[Any]] = field(default_factory=dict)
    repaired: dict[str, Any] = field(default_factory=dict)  # path -> value accepted from the model (E9)

    def count(self, section: Section, name: str, code: str) -> None:
        step = self.e4 if code in ("VALUE_NOT_ALLOWED", "MAKE_UNKNOWN", "CLASSIFICATION_INVALID") else self.e3
        step[f"{section}.{name} {code}"] += 1

    def seen(
        self, position: int, section: Section, record: str, values: dict[str, Any], line_type: Any
    ) -> None:
        """Note which Tier 1 fields one record has (for E7's "some records lack it" rule)."""
        self.records[position] += 1
        grouped = {n: group for group in ONE_OF.get(section, ()) for n in group}
        for name in tier1(section):
            if name in CLASSIFIED or (name in grouped and name != grouped[name][0]):
                continue
            if section == "line" and name in LINE_TYPES and line_type not in LINE_TYPES[name]:
                continue
            present = any(values.get(n) is not None for n in grouped.get(name, (name,)))
            entry = self.presence.setdefault((position, section, name), [0, []])
            entry[0] += 1
            if not present:
                entry[1].append(f"{record}.{name}")


class Counted:
    """A review that also counts every item it is given by code (the E5 / E6 monitor)."""

    def __init__(self, review: Any, counter: Counter[str] | None) -> None:
        self.review, self.counter = review, counter

    def add(
        self, severity: Severity, code: str, path: str, message: str, source: Sequence[Source] = ()
    ) -> None:
        if self.counter is not None:
            self.counter[code] += 1
        self.review.add(severity, code, path, message, source)


# --- E5: one visit ------------------------------------------------------------------------------------
def close(a: float, b: float) -> bool:
    return abs(a - b) <= max(1.0, 0.01 * max(abs(a), abs(b)))


def check_totals(visit: ServiceVisit, review: Any, path: str) -> None:
    tax, discount = visit.tax_amount or 0.0, visit.discount_amount or 0.0
    total = visit.total_invoice_amount
    amounts = [line.amount for line in visit.lines if line.amount is not None]
    lines_sum = sum(amounts)

    def matches(base: float, target: float) -> bool:
        return any(close(c, target) for c in (base, base + tax - discount, base - discount, base + tax))

    if visit.total_parts_amount is not None and visit.total_labor_amount is not None:
        subtotal = visit.total_parts_amount + visit.total_labor_amount
        if total is not None and not matches(subtotal, total):
            review.add(
                "warning",
                "BILL_TOTAL_MISMATCH",
                f"{path}.total_invoice_amount",
                f"Parts {visit.total_parts_amount} + labour {visit.total_labor_amount} (tax {tax}, discount "
                f"{discount}) does not give the invoice total {total}.",
                visit.source,
            )
        if amounts and not matches(lines_sum, subtotal) and not close(lines_sum, subtotal + tax - discount):
            review.add(
                "warning",
                "LINE_TOTAL_MISMATCH",
                f"{path}.lines",
                f"Line amounts add up to {round(lines_sum, 2)}, not parts + labour {round(subtotal, 2)}.",
                visit.source,
            )
    elif amounts and total is not None and not matches(lines_sum, total):
        review.add(
            "warning",
            "LINE_TOTAL_MISMATCH",
            f"{path}.lines",
            f"Line amounts add up to {round(lines_sum, 2)}, not the invoice total {total}.",
            visit.source,
        )


def check_dates(visit: ServiceVisit, review: Any, path: str, today: date) -> None:
    service = date.fromisoformat(visit.service_date) if visit.service_date else None
    if service and visit.delivery_date:
        delivery = date.fromisoformat(visit.delivery_date)
        if delivery < service:
            review.add(
                "warning",
                "DATE_ORDER",
                f"{path}.delivery_date",
                f"Delivery date {visit.delivery_date} is before the service date {visit.service_date}.",
                visit.source,
            )
        elif (delivery - service).days > MAX_TURNAROUND_DAYS:
            review.add(
                "warning",
                "DATE_ORDER",
                f"{path}.delivery_date",
                f"Delivery date {visit.delivery_date} is more than {MAX_TURNAROUND_DAYS} days after the "
                f"service date {visit.service_date}.",
                visit.source,
            )
    if service and visit.next_service_due_date and date.fromisoformat(visit.next_service_due_date) <= service:
        review.add(
            "warning",
            "DATE_ORDER",
            f"{path}.next_service_due_date",
            f"Next service due {visit.next_service_due_date} is not after the service date "
            f"{visit.service_date}.",
            visit.source,
        )
    for name in ("service_date", "delivery_date"):
        value = getattr(visit, name)
        if value and date.fromisoformat(value) > today:
            review.add(
                "warning", "DATE_ORDER", f"{path}.{name}", f"{name} {value} is in the future.", visit.source
            )


def check_lines(visit: ServiceVisit, review: Any, path: str) -> None:
    """A part line's quantity x unit price should give its amount, give or take tax (up to 30% more) or a
    discount (down to half)."""
    for j, line in enumerate(visit.lines):
        quantity, price, amount = line.part_quantity, line.part_unit_price, line.amount
        if quantity is None or price is None or amount is None or line.line_type == "labour":
            continue
        expected = quantity * price
        if not close(expected, amount) and not 0.5 * expected <= amount <= 1.3 * expected:
            review.add(
                "info",
                "LINE_AMOUNT_MISMATCH",
                f"{path}.lines[{j}].amount",
                f"Quantity {quantity} x unit price {price} is {round(expected, 2)}, not the line amount "
                f"{amount}.",
                [line.source],
            )


def check_visit(visit: ServiceVisit, review: Any, path: str, today: date) -> None:
    """Step E5 for one merged visit."""
    check_dates(visit, review, path, today)
    check_totals(visit, review, path)
    check_lines(visit, review, path)


# --- E6: across records -------------------------------------------------------------------------------
def check_odometer(visits: list[ServiceVisit], review: Any) -> None:
    previous: ServiceVisit | None = None
    for i, visit in enumerate(visits):
        if visit.service_date is None or visit.odometer_reading is None:
            continue
        if previous is not None and visit.odometer_reading < (previous.odometer_reading or 0):
            review.add(
                "warning",
                "ODOMETER_DECREASE",
                f"service_visits[{i}].odometer_reading",
                f"Odometer {visit.odometer_reading} on {visit.service_date} is lower than "
                f"{previous.odometer_reading} on {previous.service_date}.",
                [*previous.source, *visit.source],
            )
        previous = visit


IDENTITY = ("repair_order_number", "invoice_number", "service_date", "odometer_reading")


def identity_conflicts(into: ServiceVisit, other: ServiceVisit) -> list[tuple[str, Any, Any]]:
    """Step E6: the fields that name one visit and differ between two records merged as that visit."""
    conflicts = []
    for name in IDENTITY:
        mine, theirs = getattr(into, name), getattr(other, name)
        if mine is None or theirs is None:
            continue
        same = _key(str(mine)) == _key(str(theirs)) if isinstance(mine, str) else mine == theirs
        if not same:
            conflicts.append((name, mine, theirs))
    return conflicts


# --- E7: decide ---------------------------------------------------------------------------------------
@dataclass
class Decision:
    """Step E7: what goes to model repair (E8), per document position."""

    repair: dict[int, list[Finding]] = field(default_factory=dict)
    records_passed: int = 0
    records_to_repair: int = 0
    reasons: Counter[str] = field(default_factory=Counter)  # code -> fields sent


def _record(path: str) -> str:
    return path.rsplit(".", 1)[0]


def decide(
    evaluation: Evaluation, spreadsheet: Callable[[int], bool], pages: Callable[[str], int | None]
) -> Decision:
    """Step E7. ``spreadsheet(position)``: the document was read by columns (nothing a model could re-read
    for a missing value). ``pages(record path)``: the page a record is on."""
    decision = Decision()
    chosen: dict[str, Finding] = {}
    for finding in evaluation.findings:
        if (
            finding.code in REPAIRABLE
            and finding.field in tier1(finding.section)
            and finding.field not in CLASSIFIED
            and finding.field not in NOT_REPAIRED
        ):
            chosen.setdefault(finding.path, finding)
    for (position, section, name), (count, missing) in evaluation.presence.items():
        # Missing on some records of a document that other records of it have: the model may have missed it.
        if spreadsheet(position) or not missing or len(missing) == count or name in NOT_REPAIRED:
            continue
        for path in missing:
            chosen.setdefault(
                path,
                Finding(
                    path=path,
                    section=section,
                    field=name,
                    document=position,
                    page=pages(_record(path)),
                    code="MISSING_FIELD",
                    raw=None,
                    message=f"{name} was not found, though other records of this document have it.",
                ),
            )
    for finding in chosen.values():
        decision.repair.setdefault(finding.document, []).append(finding)
        decision.reasons[finding.code] += 1
    records = {_record(f.path) for f in chosen.values()}
    decision.records_to_repair = len(records)
    decision.records_passed = sum(evaluation.records.values()) - len(records)
    return decision


# --- paths: a field of a record as the document gave it ---------------------------------------------
FIELD_PATH = re.compile(r"documents\[(\d+)\]\.(.+)\.([a-z_]+)")
_STEP = re.compile(r"([a-z_]+)(?:\[(\d+)\])?")


def locate(extraction: dict[str, Any], record: str) -> dict[str, Any] | None:
    """The record ``record`` (``vehicle``, ``service_visits[2]``, ``service_visits[2].lines[0]``) of one
    document's extraction, or None."""
    target: Any = extraction
    for step in record.split("."):
        part = _STEP.fullmatch(step)
        if part is None or not isinstance(target, dict):
            return None
        target = target.get(part[1])
        if part[2] is not None:
            index = int(part[2])
            target = target[index] if isinstance(target, list) and index < len(target) else None
    return target if isinstance(target, dict) else None


def split_path(path: str) -> tuple[int, str, str] | None:
    """A field path -> (document position, record path, field name), or None."""
    found = FIELD_PATH.fullmatch(path)
    return (int(found[1]), found[2], found[3]) if found else None
