"""Assemble per-document extractions into one service history, then check it.

Inputs are the workflow's per-document results, in upload order: ``documents`` (``doc.parse``),
``extractions`` (the ``events`` step) and ``classifications`` (the ``classify`` step, matched to visits and
lines by index). Visits that appear in several documents (an invoice and its job card) are merged by
repair-order number, then invoice number, then service date and odometer. Every value keeps its document
and page.

Checks never change a value; they add ``review`` items: VIN length, characters and check digit,
registration-number format, line totals against the bill, missing required fields, dates out of order,
odometer going backwards, and conflicting values.
"""

from __future__ import annotations

import re
from collections.abc import Mapping, Sequence
from datetime import date, datetime
from typing import Any, get_args

from agent_hub.workflows.library.vehicle_service_history.models import (
    DocumentCoverage,
    Extra,
    LineType,
    Position,
    ReviewItem,
    ServiceHistory,
    ServiceLine,
    ServiceVisit,
    Severity,
    Source,
    Vehicle,
)
from agent_hub.workflows.library.vehicle_service_history.rules import (
    key_work_by_rule,
    position_of,
    rule_label,
    visit_rules,
)
from agent_hub.workflows.library.vehicle_service_history.taxonomy import (
    ACTIONS,
    BILLING_TYPES,
    COMPONENTS,
    PANEL_VIEWS,
    SERVICE_TYPES,
)

VEHICLE_INTS = ("model_year", "engine_capacity_cc", "seating_capacity", "ownership_sequence")
VEHICLE_DATES = ("registration_date", "original_delivery_date")
VEHICLE_TEXT = tuple(
    f for f in Vehicle.model_fields if f not in ("source", "vin", *VEHICLE_INTS, *VEHICLE_DATES)
)
VISIT_TEXT = (
    "repair_order_number",
    "invoice_number",
    "dealer_name",
    "dealer_code",
    "dealer_city",
    "service_advisor",
    "customer_complaint",
    "service_package",
)
VISIT_DATES = ("service_date", "delivery_date", "next_service_due_date")
VISIT_AMOUNTS = (
    "total_parts_amount",
    "total_labor_amount",
    "discount_amount",
    "tax_amount",
    "total_invoice_amount",
)
LINE_TEXT = ("operation_code", "operation_description", "part_number", "part_description")
LINE_NUMBERS = ("labor_hours", "part_quantity", "part_unit_price", "amount")
VISIT_CLASSIFIED = {"service_type": SERVICE_TYPES, "settlement_type": BILLING_TYPES}
LINE_CLASSIFIED = {"component": COMPONENTS, "action": ACTIONS, "body_panel": tuple(PANEL_VIEWS)}
LINE_TYPES: tuple[str, ...] = get_args(LineType)
LINE_TYPE_ALIASES = {"labor": "labour", "parts": "part", "spare": "part", "material": "part"}
MAX_KEY_WORK = 3
MAX_SERVICE_NUMBER = 100
ORDINAL_WORDS = {
    w: n
    for n, w in enumerate(
        ("first", "second", "third", "fourth", "fifth", "sixth", "seventh", "eighth", "ninth", "tenth"), 1
    )
}
# "3rd Service", "1st Free Service", "Free Service 2", "Service No. 4", "Third paid service". A distance
# ("30,000 km service") is not a service number.
SERVICE_ORDINAL = re.compile(
    r"\b(\d{1,2})\s*(?:st|nd|rd|th)\b"
    r"|\bservice\s*(?:no\.?|number|#)?\s*(\d{1,2})\b(?!\s*,?\d|\s*k\b|\s*km)"
    r"|\b(" + "|".join(ORDINAL_WORDS) + r")\b",
    re.IGNORECASE,
)
DATE_FORMATS = (
    "%Y-%m-%d",
    "%d/%m/%Y",
    "%d-%m-%Y",
    "%d.%m.%Y",
    "%d-%b-%Y",
    "%d %b %Y",
    "%d/%m/%y",
    "%Y/%m/%d",
    "%Y-%m-%dT%H:%M:%S",
    "%Y-%m-%d %H:%M:%S",
)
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


# --- normalisation -------------------------------------------------------------------------------------
def _text(value: Any) -> str | None:
    if value is None:
        return None
    text = str(value).strip()
    return text or None


def _number(value: Any) -> float | None:
    if isinstance(value, bool) or value is None:
        return None
    if isinstance(value, int | float):
        return float(value)
    cleaned = re.sub(r"[^\d.\-]", "", str(value).replace(",", ""))
    try:
        return float(cleaned) if cleaned not in ("", "-", ".") else None
    except ValueError:
        return None


def _integer(value: Any) -> int | None:
    number = _number(value)
    return round(number) if number is not None else None


def _page(value: Any) -> int | None:
    number = _number(value)
    return int(number) if number is not None and number >= 1 else None


def normalise_date(value: Any) -> str | None:
    """``YYYY-MM-DD`` for the common Indian and ISO layouts; ``None`` when unreadable."""
    text = _text(value)
    if text is None:
        return None
    for layout in DATE_FORMATS:
        try:
            return datetime.strptime(text, layout).date().isoformat()
        except ValueError:
            continue
    return None


def _key(value: str | None) -> str | None:
    return re.sub(r"[\s/\-_.]", "", value).upper() if value else None


def normalise_vin(value: Any) -> str | None:
    text = _text(value)
    return re.sub(r"[\s\-]", "", text).upper() if text else None


def vin_check_digit(vin: str) -> str:
    total = sum(VIN_VALUES[c] * w for c, w in zip(vin, VIN_WEIGHTS, strict=True))
    remainder = total % 11
    return "X" if remainder == 10 else str(remainder)


def _line_type(value: Any) -> LineType | None:
    text = (_text(value) or "").lower()
    text = LINE_TYPE_ALIASES.get(text, text)
    return text if text in LINE_TYPES else None  # type: ignore[return-value]


def _key_work(value: Any) -> list[str]:
    items = value if isinstance(value, list) else re.split(r"[\n;]+", str(value or ""))
    cleaned = [t.lstrip("-•* ").strip() for item in items if (t := _text(item))]
    return [t for t in cleaned if t][:MAX_KEY_WORK]


def service_number_of(package: str | None) -> int | None:
    """The scheduled-service number a package name gives: 3 for "3rd Service"; ``None`` for "30,000 km"."""
    match = SERVICE_ORDINAL.search(package or "")
    if match is None:
        return None
    digits = match.group(1) or match.group(2)
    return int(digits) if digits else ORDINAL_WORDS[match.group(3).lower()]


def _close(a: float, b: float) -> bool:
    return abs(a - b) <= max(1.0, 0.01 * max(abs(a), abs(b)))


# --- assembly ------------------------------------------------------------------------------------------
class _Review:
    def __init__(self) -> None:
        self.items: list[ReviewItem] = []

    def add(
        self, severity: Severity, code: str, path: str, message: str, source: Sequence[Source] = ()
    ) -> None:
        self.items.append(
            ReviewItem(severity=severity, code=code, path=path, message=message, source=list(source))
        )


def _classified(value: Any, allowed: Sequence[str]) -> tuple[str | None, bool]:
    """``(value, valid)``: case-insensitive match against the fixed list."""
    text = _text(value)
    if text is None:
        return None, True
    for option in allowed:
        if option.lower() == text.lower():
            return option, True
    return None, False


def _by_index(rows: Any, key: str) -> dict[int, dict[str, Any]]:
    found: dict[int, dict[str, Any]] = {}
    for position, row in enumerate(rows if isinstance(rows, list) else []):
        if not isinstance(row, dict):
            continue
        index = _number(row.get(key))
        found.setdefault(int(index) if index is not None else position, row)
    return found


def _read_date(raw: dict[str, Any], field: str, review: _Review, path: str, source: Source) -> str | None:
    value = normalise_date(raw.get(field))
    if raw.get(field) and value is None:
        review.add(
            "warning",
            "DATE_UNREADABLE",
            f"{path}.{field}",
            f"Date {raw[field]!r} could not be read.",
            [source],
        )
    return value


def _apply_classes(
    target: ServiceVisit | ServiceLine,
    label: dict[str, Any],
    classes: dict[str, tuple[str, ...]],
    review: _Review,
    path: str,
) -> None:
    for field, allowed in classes.items():
        value, valid = _classified(label.get(field), allowed)
        setattr(target, field, value)
        if not valid:
            review.add(
                "warning",
                "CLASSIFICATION_INVALID",
                f"{path}.{field}",
                f"{label.get(field)!r} is not allowed.",
            )


def _build_line(
    raw: dict[str, Any], label: dict[str, Any], source: Source, review: _Review, path: str
) -> ServiceLine:
    values: dict[str, Any] = {f: _text(raw.get(f)) for f in LINE_TEXT}
    values.update({f: _number(raw.get(f)) for f in LINE_NUMBERS})
    line = ServiceLine(line_type=_line_type(raw.get("line_type")), source=source, **values)
    _apply_classes(line, label, LINE_CLASSIFIED, review, path)
    line.view = PANEL_VIEWS.get(line.body_panel) if line.body_panel else None
    if line.body_panel is None:  # a body panel already names its side ("Front Door LH")
        line.position = position_of(raw)
    return line


def _share_positions(lines: list[ServiceLine]) -> None:
    """Give a visit's unpositioned lines of a component the position its other lines agree on.

    "Brake pads, rear removed" (labour) and "BRAKE PAD SET" (part) are one rear-pad job; without this the
    report would count a rear and an unpositioned brake-pad intervention. Two positions stay as they are.
    """
    by_component: dict[str, set[Position]] = {}
    for line in lines:
        if line.component and line.position:
            by_component.setdefault(line.component, set()).add(line.position)
    for line in lines:
        positions = by_component.get(line.component or "", set())
        if line.position is None and line.body_panel is None and len(positions) == 1:
            line.position = next(iter(positions))


def _service_number(raw: dict[str, Any], package: str | None, review: _Review, path: str) -> int | None:
    number = _integer(raw.get("service_number"))
    if number is None:
        return service_number_of(package)
    if not 1 <= number <= MAX_SERVICE_NUMBER:
        review.add(
            "warning",
            "SERVICE_NUMBER_INVALID",
            f"{path}.service_number",
            f"Service number {raw.get('service_number')!r} is not a scheduled-service number (1-100), "
            "so it was ignored.",
        )
        return service_number_of(package)
    return number


def _build_visit(
    raw: dict[str, Any], label: dict[str, Any], document: str, review: _Review, path: str
) -> ServiceVisit:
    page = _page(raw.get("page"))
    source = Source(document=document, page=page)
    values: dict[str, Any] = {f: _text(raw.get(f)) for f in VISIT_TEXT}
    values.update({f: _read_date(raw, f, review, path, source) for f in VISIT_DATES})
    values.update({f: _number(raw.get(f)) for f in VISIT_AMOUNTS})
    # The document's own package name wins; else the classifier's reading of the lines.
    values["service_package"] = values["service_package"] or _text(label.get("service_package"))
    visit = ServiceVisit(
        odometer_reading=_integer(raw.get("odometer_reading")),
        service_number=_service_number(raw, values["service_package"], review, path),
        key_work=_key_work(label.get("key_work")),
        source=[source],
        **values,
    )
    # Classes: the export's own words (T10 value map) > C2's strong rules > the classifier > C2's weak rule.
    by_rule = visit_rules(raw)
    weak = {f: v for f, (v, _, strong) in by_rule.items() if not strong and _text(label.get(f)) is None}
    strong = {f: v for f, (v, _, firm) in by_rule.items() if firm}
    known = {f: raw[f] for f in VISIT_CLASSIFIED if _text(raw.get(f))}
    _apply_classes(visit, {**label, **weak, **strong, **known}, VISIT_CLASSIFIED, review, path)
    if not visit.key_work:  # C3: the classifier's key work, else phrases from the rule-labelled lines
        visit.key_work = key_work_by_rule(raw.get("lines") or [])
    raw_lines = raw.get("lines") or []
    ruled = {j: rl for j, line in enumerate(raw_lines) if isinstance(line, dict) and (rl := rule_label(line))}
    line_labels = _by_index(label.get("lines"), "line_index")
    _check_line_labels(label.get("lines"), len(raw_lines), set(ruled), review, path)
    for j, line in enumerate(raw_lines):
        if isinstance(line, dict):
            line_source = Source(document=document, page=_page(line.get("page")) or page)
            line_label = ruled.get(j) or line_labels.get(j, {})  # wording rules win over the model
            visit.lines.append(_build_line(line, line_label, line_source, review, f"{path}.lines[{j}]"))
    _share_positions(visit.lines)
    return visit


def _check_line_labels(rows: Any, count: int, ruled: set[int], review: _Review, path: str) -> None:
    """Flag model line labels naming lines the visit does not have, or one line under different groups."""
    unknown: set[int] = set()
    seen: dict[int, tuple[Any, ...]] = {}
    conflicting: set[int] = set()
    for row in rows if isinstance(rows, list) else []:
        index = _number(row.get("line_index")) if isinstance(row, dict) else None
        if index is None:
            continue
        j = int(index)
        if not 0 <= j < count:
            unknown.add(j)
            continue
        labels = (row.get("component"), row.get("action"), row.get("body_panel"))
        if j not in ruled and seen.setdefault(j, labels) != labels:
            conflicting.add(j)
    if unknown:
        review.add(
            "warning",
            "CLASSIFICATION_LINE_UNKNOWN",
            f"{path}.lines",
            f"The classifier named line(s) {sorted(unknown)} but the visit has {count} lines; ignored.",
        )
    if conflicting:
        review.add(
            "warning",
            "CLASSIFICATION_LINE_CONFLICT",
            f"{path}.lines",
            f"The classifier put line(s) {sorted(conflicting)} under different components; "
            "the first was used.",
        )


def _visit_keys(visit: ServiceVisit) -> list[tuple[Any, ...]]:
    keys: list[tuple[Any, ...]] = []
    if visit.repair_order_number:
        keys.append(("ro", _key(visit.repair_order_number)))
    if visit.invoice_number:
        keys.append(("invoice", _key(visit.invoice_number)))
    if visit.service_date and visit.odometer_reading is not None:
        keys.append(("visit", visit.service_date, visit.odometer_reading))
    return keys


def _line_key(line: ServiceLine) -> tuple[Any, ...]:
    description = line.operation_description or line.part_description or ""
    return (
        description.lower().strip(),
        _key(line.operation_code),
        _key(line.part_number),
        line.amount,
    )


def _merge(into: ServiceVisit, other: ServiceVisit, review: _Review, path: str) -> None:
    fill = ("odometer_reading", "service_number", *VISIT_TEXT, *VISIT_DATES, *VISIT_CLASSIFIED)
    for field in fill:
        if getattr(into, field) is None:
            setattr(into, field, getattr(other, field))
    if not into.key_work:
        into.key_work = other.key_work
    for field in VISIT_AMOUNTS:
        mine, theirs = getattr(into, field), getattr(other, field)
        if mine is None:
            setattr(into, field, theirs)
        elif theirs is not None and not _close(mine, theirs):
            review.add(
                "warning",
                "VALUE_CONFLICT",
                f"{path}.{field}",
                f"Documents disagree on {field}: {mine} and {theirs}.",
                [*into.source, *other.source],
            )
    seen = {_line_key(line) for line in into.lines}
    for line in other.lines:
        if _line_key(line) not in seen:
            into.lines.append(line)
            seen.add(_line_key(line))
    into.source.extend(s for s in other.source if s not in into.source)


def _vehicle_value(raw: dict[str, Any], field: str) -> Any:
    if field == "vin":
        return normalise_vin(raw.get(field))
    if field in VEHICLE_INTS:
        return _integer(raw.get(field))
    if field in VEHICLE_DATES:
        return normalise_date(raw.get(field))
    if field == "registration_number":
        text = _text(raw.get(field))
        return re.sub(r"\s+", " ", text).upper() if text else None
    return _text(raw.get(field))


def _vehicle(extractions: list[tuple[str, dict[str, Any]]], review: _Review) -> Vehicle:
    vehicle = Vehicle()
    seen: dict[str, tuple[str, Source]] = {}
    for document, extraction in extractions:
        raw = extraction.get("vehicle")
        if not isinstance(raw, dict):
            continue
        source = Source(document=document, page=_page(raw.get("page")))
        used = False
        for field in ("vin", *VEHICLE_TEXT, *VEHICLE_INTS, *VEHICLE_DATES):
            if raw.get(field) and field in VEHICLE_DATES and normalise_date(raw[field]) is None:
                review.add(
                    "warning",
                    "DATE_UNREADABLE",
                    f"vehicle.{field}",
                    f"Date {raw[field]!r} could not be read.",
                    [source],
                )
            value = _vehicle_value(raw, field)
            if value is None:
                continue
            compare = _key(str(value))
            used = True  # the document mentions the vehicle, whether it adds, repeats or contradicts
            if field not in seen:
                setattr(vehicle, field, value)
                seen[field] = (compare or "", source)
            elif compare != seen[field][0]:
                review.add(
                    "warning",
                    "VALUE_CONFLICT",
                    f"vehicle.{field}",
                    f"Documents disagree on {field}: {getattr(vehicle, field)!r} and {value!r}.",
                    [seen[field][1], source],
                )
        if used and source not in vehicle.source:
            vehicle.source.append(source)
    return vehicle


# --- checks --------------------------------------------------------------------------------------------
def _check_vehicle(vehicle: Vehicle, review: _Review) -> None:
    if vehicle.vin is not None:
        if not VIN_CHARS.match(vehicle.vin):
            review.add(
                "error",
                "VIN_INVALID",
                "vehicle.vin",
                f"VIN {vehicle.vin!r} must be 17 characters of A-Z (no I, O, Q) and 0-9.",
                vehicle.source,
            )
        elif vin_check_digit(vehicle.vin) != vehicle.vin[8]:
            review.add(
                "warning",
                "VIN_CHECK_DIGIT",
                "vehicle.vin",
                "The VIN check digit (position 9) does not match; it is mandatory only for North American "
                "VINs, so compare the VIN with the registration certificate.",
                vehicle.source,
            )
    if vehicle.registration_number is not None and not REGISTRATION.match(
        _key(vehicle.registration_number) or ""
    ):
        review.add(
            "warning",
            "REGISTRATION_FORMAT",
            "vehicle.registration_number",
            f"{vehicle.registration_number!r} does not look like an Indian registration number "
            "(MH12AB1234 or 22BH1234AA).",
            vehicle.source,
        )
    if vehicle.vin is None and vehicle.registration_number is None:
        review.add(
            "error", "MISSING_FIELD", "vehicle", "Neither the VIN nor the registration number was found."
        )
    for field in ("make", "model"):
        if getattr(vehicle, field) is None:
            review.add("warning", "MISSING_FIELD", f"vehicle.{field}", f"Vehicle {field} was not found.")


def _check_totals(visit: ServiceVisit, review: _Review, path: str) -> None:
    tax, discount = visit.tax_amount or 0.0, visit.discount_amount or 0.0
    total = visit.total_invoice_amount
    amounts = [line.amount for line in visit.lines if line.amount is not None]
    lines_sum = sum(amounts)

    def matches(base: float, target: float) -> bool:
        return any(_close(c, target) for c in (base, base + tax - discount, base - discount, base + tax))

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
        if amounts and not matches(lines_sum, subtotal) and not _close(lines_sum, subtotal + tax - discount):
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


def _check_dates(visit: ServiceVisit, review: _Review, path: str, today: date) -> None:
    if visit.service_date and visit.delivery_date and visit.delivery_date < visit.service_date:
        review.add(
            "warning",
            "DATE_ORDER",
            f"{path}.delivery_date",
            f"Delivery date {visit.delivery_date} is before the service date {visit.service_date}.",
            visit.source,
        )
    for field in ("service_date", "delivery_date"):
        value = getattr(visit, field)
        if value and date.fromisoformat(value) > today:
            review.add(
                "warning", "DATE_ORDER", f"{path}.{field}", f"{field} {value} is in the future.", visit.source
            )


def _check_visit(visit: ServiceVisit, review: _Review, path: str, today: date) -> None:
    for field in ("service_date", "odometer_reading", "total_invoice_amount"):
        if getattr(visit, field) is None:
            review.add("warning", "MISSING_FIELD", f"{path}.{field}", f"{field} was not found.", visit.source)
    if visit.repair_order_number is None and visit.invoice_number is None:
        review.add(
            "warning",
            "MISSING_FIELD",
            f"{path}.repair_order_number",
            "Neither a repair-order nor an invoice number was found.",
            visit.source,
        )
    if not visit.lines:
        review.add("info", "NO_LINES", f"{path}.lines", "No parts or labour lines were found.", visit.source)
    for j, line in enumerate(visit.lines):
        if line.operation_description is None and line.part_description is None:
            review.add(
                "warning",
                "MISSING_FIELD",
                f"{path}.lines[{j}]",
                "Line has neither an operation nor a part description.",
                [line.source],
            )
    _check_dates(visit, review, path, today)
    _check_totals(visit, review, path)


def _check_odometer(visits: list[ServiceVisit], review: _Review) -> None:
    previous: ServiceVisit | None = None
    for i, visit in enumerate(visits):
        if visit.service_date is None or visit.odometer_reading is None:
            continue
        if previous is not None and visit.odometer_reading < previous.odometer_reading:  # type: ignore[operator]
            review.add(
                "warning",
                "ODOMETER_DECREASE",
                f"service_visits[{i}].odometer_reading",
                f"Odometer {visit.odometer_reading} on {visit.service_date} is lower than "
                f"{previous.odometer_reading} on {previous.service_date}.",
                [*previous.source, *visit.source],
            )
        previous = visit


def _sort_key(visit: ServiceVisit) -> tuple[date, float]:
    day = date.fromisoformat(visit.service_date) if visit.service_date else date.max
    return day, visit.odometer_reading if visit.odometer_reading is not None else float("inf")


def _coverage(documents: Sequence[dict[str, Any]], review: _Review) -> list[DocumentCoverage]:
    coverage: list[DocumentCoverage] = []
    for i, doc in enumerate(documents):
        name = _text(doc.get("document")) or f"document {i + 1}"
        low = [int(p["n"]) for p in doc.get("low_quality") or [] if isinstance(p, dict) and "n" in p]
        coverage.append(
            DocumentCoverage(
                document=name,
                file_id=_text(doc.get("file_id")),
                kind=_text(doc.get("kind")),
                status=_text(doc.get("status")),
                pages=len(doc.get("pages") or []),
                low_quality_pages=low,
                sha256=_text(doc.get("sha256")),
                path=_text(doc.get("path")),
            )
        )
        if doc.get("extension_mismatch"):
            review.add(
                "info",
                "EXTENSION_MISMATCH",
                f"documents[{i}]",
                f"{name} is named like another file type; it was read as "
                f"{_text(doc.get('kind')) or 'its content'}.",
            )
        if doc.get("status") == "partial_success":
            review.add("warning", "DOCUMENT_PARTIAL", f"documents[{i}]", f"{name} was only partly converted.")
        if doc.get("truncated"):
            sheets = [str(n) for n in doc.get("truncated_sheets") or []]
            message = (
                f"{name}: only the first rows of {', '.join(sheets)} were read (row limit per sheet); "
                "visits in later rows are missing."
                if sheets
                else f"{name} was cut to the size limit."
            )
            review.add("warning", "DOCUMENT_TRUNCATED", f"documents[{i}]", message)
        if low:
            review.add(
                "info",
                "PAGES_RE_READ",
                f"documents[{i}]",
                f"{name}: pages {low} were read poorly and transcribed by the vision model.",
                [Source(document=name, page=n) for n in low],
            )
    return coverage


SKIP_REASONS = {
    "empty": "is empty",
    "unsupported": "is not a supported file type",
    "encrypted": "is password-protected",
}


def _skipped(skipped: Sequence[dict[str, Any]], start: int, review: _Review) -> list[DocumentCoverage]:
    """Coverage rows and review items for uploads the router did not store (they are not read)."""
    coverage: list[DocumentCoverage] = []
    for j, upload in enumerate(skipped):
        i = start + j
        name = _text(upload.get("name")) or f"upload {j + 1}"
        reason = _text(upload.get("reason")) or "unsupported"
        coverage.append(
            DocumentCoverage(
                document=name,
                kind=_text(upload.get("kind")),
                status=reason,
                sha256=_text(upload.get("sha256")),
            )
        )
        if reason == "duplicate":
            first = _text(upload.get("duplicate_of")) or "another upload"
            review.add(
                "info",
                "UPLOAD_DUPLICATE",
                f"documents[{i}]",
                f"{name} is the same file as {first}; read once.",
            )
        else:
            text = SKIP_REASONS.get(reason, "could not be read")
            review.add("warning", "UPLOAD_SKIPPED", f"documents[{i}]", f"{name} {text} and was not read.")
    return coverage


def assemble(
    documents: Sequence[dict[str, Any]],
    extractions: Sequence[dict[str, Any] | None],
    classifications: Sequence[dict[str, Any] | None] = (),
    *,
    notes: Sequence[tuple[int, str]] = (),
    skipped: Sequence[dict[str, Any]] = (),
    today: date | None = None,
) -> ServiceHistory:
    review = _Review()
    coverage = _coverage(documents, review)
    skipped_coverage = _skipped(skipped, len(coverage), review)
    for position, text in notes:
        review.add("info", "TABLE_READ", f"documents[{position}]", text)
    per_document: list[tuple[int, str, dict[str, Any]]] = []
    for i, doc in enumerate(coverage):
        extraction = extractions[i] if i < len(extractions) else None
        if not isinstance(extraction, dict):
            review.add("error", "EXTRACTION_MISSING", f"documents[{i}]", f"No extraction for {doc.document}.")
            continue
        per_document.append((i, doc.document, extraction))

    vehicle = _vehicle([(name, extraction) for _, name, extraction in per_document], review)
    visits: list[ServiceVisit] = []
    index: dict[tuple[Any, ...], ServiceVisit] = {}
    extras: dict[str, Extra] = {}
    for position, name, extraction in per_document:
        label = classifications[position] if position < len(classifications) else None
        labels = _by_index(label.get("service_visits") if isinstance(label, dict) else None, "visit_index")
        for j, raw in enumerate(extraction.get("service_visits") or []):
            if not isinstance(raw, dict):
                continue
            path = f"documents[{position}].service_visits[{j}]"
            visit = _build_visit(raw, labels.get(j, {}), name, review, path)
            match = next((index[k] for k in _visit_keys(visit) if k in index), None)
            if match is None:
                visits.append(visit)
                match = visit
            else:
                _merge(match, visit, review, path)
            for key in _visit_keys(match):
                index.setdefault(key, match)
        for item in extraction.get("extras") or []:
            if isinstance(item, dict) and (extra := _text(item.get("name"))) and extra not in extras:
                extras[extra] = Extra(
                    value=item.get("value"), source=Source(document=name, page=_page(item.get("page")))
                )

    visits.sort(key=_sort_key)
    _check_vehicle(vehicle, review)
    for i, visit in enumerate(visits):
        _check_visit(visit, review, f"service_visits[{i}]", today or date.today())
    _check_odometer(visits, review)
    if not visits:
        review.add(
            "error", "NO_SERVICE_VISITS", "service_visits", "No service visits were found in the documents."
        )
    return ServiceHistory(
        vehicle=vehicle,
        service_visits=visits,
        extras=extras,
        review=review.items,
        documents=[*coverage, *skipped_coverage],
    )


# --- workflow wiring: spreadsheet and model paths, classification batches ----------------------------
def labels_for(
    batches: Sequence[dict[str, Any]], classifications: Sequence[dict[str, Any] | None]
) -> dict[int, dict[str, Any]]:
    """Per document position: ``{"service_visits": [...]}`` labels from the ``classify`` batch answers.

    A batch answer names its visits by ``visit_index`` (else the batch's next unanswered visit) and groups
    lines under components (``components[].lines``); each line in a group gets that component, action and
    body panel. The first group naming a line wins.
    """
    labels: dict[int, dict[str, Any]] = {}
    for batch, answer in zip(batches, classifications, strict=False):
        if not isinstance(batch, dict) or not isinstance(answer, dict):
            continue
        indexes = [int(i) for i in batch.get("visit_indexes") or [] if _number(i) is not None]
        position_of_doc = int(_number(batch.get("document_index")) or 0)
        rows = labels.setdefault(position_of_doc, {"service_visits": []})["service_visits"]
        answered: set[int] = set()
        for row in answer.get("service_visits") or []:
            if not isinstance(row, dict):
                continue
            index = _number(row.get("visit_index"))
            if index is None or int(index) not in indexes or int(index) in answered:
                # A missing or unknown number goes to the batch's first visit not answered yet.
                index = next((i for i in indexes if i not in answered), None)
                if index is None:
                    continue
            answered.add(int(index))
            lines = [line for line in row.get("lines") or [] if isinstance(line, dict)]
            for group in row.get("components") or []:
                if not isinstance(group, dict):
                    continue
                for number in group.get("lines") or []:
                    if (line_index := _number(number)) is not None:
                        lines.append(
                            {
                                "line_index": int(line_index),
                                "component": group.get("component"),
                                "action": group.get("action"),
                                "body_panel": group.get("body_panel"),
                            }
                        )
            rows.append({**row, "visit_index": int(index), "lines": lines})
    return labels


def combine(
    tables: Sequence[dict[str, Any]],
    parsed: Sequence[dict[str, Any]],
    extractions: Sequence[dict[str, Any] | None],
    table_extractions: Mapping[str, dict[str, Any]],
    batches: Sequence[dict[str, Any]] = (),
    classifications: Sequence[dict[str, Any] | None] = (),
    *,
    skipped: Sequence[dict[str, Any]] = (),
    today: date | None = None,
) -> ServiceHistory:
    """Put the workflow's per-document results back in upload order and assemble them.

    ``tables`` has one ``vehicle.read_table`` result per uploaded document. Spreadsheets it read take their
    extraction from ``table_extractions`` (by ``extraction_file_id``); the other documents went through
    ``doc.parse`` and the ``visits`` model step, so ``parsed`` and ``extractions`` list them in the same
    order. ``skipped`` lists the uploads the router did not store; they are reported after the others.
    """
    documents: list[dict[str, Any]] = []
    per_document: list[dict[str, Any] | None] = []
    notes: list[tuple[int, str]] = []
    pending = 0
    for i, table in enumerate(tables):
        name = _text(table.get("document")) or f"document {i + 1}"
        intake: dict[str, Any] = {k: table[k] for k in ("sha256", "path", "extension_mismatch") if k in table}
        if table.get("tabular"):
            documents.append(
                {
                    "document": name,
                    "file_id": table.get("file_id"),
                    "kind": table.get("kind"),
                    "status": "success",
                    "pages": [],
                    "low_quality": [],
                    "truncated": bool(table.get("truncated")),
                    "truncated_sheets": [
                        str(r.get("name"))
                        for r in table.get("sheet_reads") or []
                        if isinstance(r, dict) and r.get("truncated")
                    ],
                    **intake,
                }
            )
            per_document.append(table_extractions.get(_text(table.get("extraction_file_id")) or ""))
            notes.extend((i, f"{name}: {note}") for note in table.get("notes") or [])
            if unused := table.get("unused_columns"):
                notes.append((i, f"{name}: columns not used: {', '.join(map(str, unused))}."))
            continue
        if pending < len(parsed) and isinstance(parsed[pending], dict):
            documents.append({**parsed[pending], **intake})
        else:
            documents.append(
                {"document": name, "file_id": table.get("file_id"), "status": "failure", **intake}
            )
        per_document.append(extractions[pending] if pending < len(extractions) else None)
        pending += 1
    labels = labels_for(batches, classifications)
    return assemble(
        documents,
        per_document,
        [labels.get(i) for i in range(len(documents))],
        notes=notes,
        skipped=skipped,
        today=today,
    )
