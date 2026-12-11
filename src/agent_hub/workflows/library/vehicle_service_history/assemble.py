"""Assemble per-document extractions into one service history, then check it.

Inputs are the workflow's per-document results, in upload order: ``documents`` (``doc.parse``),
``extractions`` (the ``events`` step) and ``classifications`` (the ``classify`` step, matched to visits and
lines by index). Visits that appear in several documents (an invoice and its job card) are merged by
repair-order number, then invoice number, then service date and odometer, and only when none of those
disagree (step P2: otherwise they stay two visits, with a ``VALUE_CONFLICT`` warning). Every value keeps its
document and page.

Checks never change a value; they add ``review`` items. They are the central evaluator's (``normalise``: E1,
``required``: E2, ``checks``: E3-E7): E1-E4 run on each record as its document gave it (paths
``documents[i]...``), E5-E6 on the merged visits (paths ``service_visits[k]...``). The only values that change
are the ones step E9 accepted from model repair (``fixes``): they replace the document's value before the
records are built, and the review says so (``MODEL_REPAIRED``). Step A5: review items are sorted errors first,
and the vehicle carries ``field_origins``.
"""

from __future__ import annotations

import copy
import re
from collections.abc import Mapping, Sequence
from dataclasses import dataclass
from datetime import date
from typing import Any, get_args

from pydantic import BaseModel

from agent_hub.workflows.library.vehicle_service_history.checks import (
    SECTION_OF,
    Counted,
    Evaluation,
    Finding,
    check_odometer,
    check_value,
    check_visit,
    close,
    identity_conflicts,
    locate,
    split_path,
)
from agent_hub.workflows.library.vehicle_service_history.columns import vin_make, vin_model_year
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
from agent_hub.workflows.library.vehicle_service_history.normalise import (
    E1Stats,
    Normalised,
    Order,
    date_order,
    document_dates,
    kind_of,
    normalise,
    parse_date,
)
from agent_hub.workflows.library.vehicle_service_history.required import E2Stats, check_required
from agent_hub.workflows.library.vehicle_service_history.rules import (
    billing_of,
    key_work_by_rule,
    label_lines,
    position_of,
    visit_rules,
)
from agent_hub.workflows.library.vehicle_service_history.table import fuel_of, lineup_fuel
from agent_hub.workflows.library.vehicle_service_history.taxonomy import (
    ACTIONS,
    BILLING_TYPES,
    COMPONENTS,
    PANEL_VIEWS,
    SERVICE_TYPES,
)

VEHICLE_INTS = ("model_year", "engine_capacity_cc", "seating_capacity", "ownership_sequence")
VEHICLE_DATES = (
    "registration_date",
    "original_delivery_date",
    "warranty_start_date",
    "warranty_end_date",
    "extended_warranty_start_date",
    "extended_warranty_end_date",
    "rsa_start_date",
    "rsa_end_date",
)
VEHICLE_TEXT = tuple(
    f for f in Vehicle.model_fields if f not in ("source", "vin", *VEHICLE_INTS, *VEHICLE_DATES)
)
VEHICLE_FIELDS = ("vin", *VEHICLE_TEXT, *VEHICLE_INTS, *VEHICLE_DATES)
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
VISIT_FIELDS = (*VISIT_TEXT, *VISIT_DATES, *VISIT_AMOUNTS, "odometer_reading")  # normalised by step E1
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


def normalise_date(value: Any, order: Order = "dmy") -> str | None:
    """``YYYY-MM-DD`` (step E1, ``normalise.parse_date``); ``None`` when unreadable."""
    return parse_date(value, order)


def _key(value: str | None) -> str | None:
    return re.sub(r"[\s/\-_.]", "", value).upper() if value else None


def normalise_vin(value: Any) -> str | None:
    text = _text(value)
    return re.sub(r"[\s\-]", "", text).upper() if text else None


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


@dataclass
class _Record:
    """Where one record sits in its document, for steps E1-E4 and E7 (findings keep the document's path)."""

    position: int  # document position in upload order
    path: str  # documents[i].service_visits[j]... (the vehicle: documents[i].vehicle)
    page: int | None
    today: date
    evaluation: Evaluation | None = None
    reported: set[tuple[str, str, str]] | None = None  # (code, path, value) already reported (vehicle)


def _report_invalid(
    model: type[BaseModel],
    found: Normalised,
    review: _Review,
    path: str,
    source: list[Source],
    record: _Record | None = None,
) -> None:
    """Step E1: a review item for every value that is there but does not read as its field's kind."""
    for name, raw in found.invalid.items():
        kind = kind_of(model, name)
        if kind.kind == "date":
            code, message = "DATE_UNREADABLE", f"Date {raw!r} could not be read."
        else:
            expected = f"one of {', '.join(kind.allowed)}" if kind.allowed else f"a {kind.kind}"
            code = "VALUE_UNREADABLE"
            message = f"{name} {raw!r} could not be read as {expected}, so it was left empty."
        review.add("warning", code, f"{path}.{name}", message, source)
        _found(model, name, code, raw, message, record)


def _found(
    model: type[BaseModel], name: str, code: str, raw: Any, message: str, record: _Record | None
) -> None:
    if record is None or record.evaluation is None:
        return
    section = SECTION_OF[model]
    finding = Finding(
        f"{record.path}.{name}", section, name, record.position, record.page, code, raw, message
    )
    record.evaluation.findings.append(finding)


def _check_values(
    model: type[BaseModel],
    found: Normalised,
    raw: dict[str, Any],
    review: _Review,
    path: str,
    source: list[Source],
    record: _Record | None,
    line_type: Any = None,
) -> None:
    """Steps E3 and E4 on one record's normalised values; E7 is told which Tier 1 fields it has."""
    if record is None:
        return
    for name, value in found.values.items():
        for severity, code, message in check_value(model, name, value, record.today):
            key = (code, f"{path}.{name}", str(value))
            if record.reported is not None and key in record.reported:
                continue
            if record.reported is not None:
                record.reported.add(key)
            review.add(severity, code, f"{path}.{name}", message, source)
            if record.evaluation is not None:
                record.evaluation.count(SECTION_OF[model], name, code)
            _found(model, name, code, raw.get(name), message, record)
    if record.evaluation is not None:
        record.evaluation.seen(record.position, SECTION_OF[model], record.path, found.values, line_type)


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
    raw: dict[str, Any],
    label: dict[str, Any],
    source: Source,
    review: _Review,
    path: str,
    stats: E1Stats | None = None,
    record: _Record | None = None,
) -> ServiceLine:
    found = normalise(ServiceLine, raw, (*LINE_TEXT, *LINE_NUMBERS))  # step E1
    _report_invalid(ServiceLine, found, review, path, [source], record)
    if stats is not None:
        stats.add("line", raw, found)
    line_type = _line_type(raw.get("line_type"))
    _check_values(ServiceLine, found, raw, review, path, [source], record, line_type)  # steps E3, E4
    values: dict[str, Any] = found.values
    line = ServiceLine(
        line_type=line_type, source=source, billing_type=billing_of(raw.get("billing_type")), **values
    )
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
    raw: dict[str, Any],
    label: dict[str, Any],
    document: str,
    review: _Review,
    path: str,
    order: Order = "dmy",
    stats: E1Stats | None = None,
    record: _Record | None = None,
) -> ServiceVisit:
    page = _page(raw.get("page"))
    source = Source(document=document, page=page)
    if record is not None:
        record.page = page
    # Step E1: every field by its kind (text, date in the document's day/month order, amount, integer).
    found = normalise(ServiceVisit, raw, VISIT_FIELDS, order)
    _report_invalid(ServiceVisit, found, review, path, [source], record)
    if stats is not None:
        stats.add("visit", raw, found)
    _check_values(ServiceVisit, found, raw, review, path, [source], record)  # steps E3, E4
    values: dict[str, Any] = dict(found.values)
    odometer = values.pop("odometer_reading")
    # The document's own package name wins; else the classifier's reading of the lines.
    values["service_package"] = values["service_package"] or _text(label.get("service_package"))
    visit = ServiceVisit(
        odometer_reading=odometer,
        service_number=_service_number(raw, values["service_package"], review, path),
        key_work=_key_work(label.get("key_work")),
        source=[source],
        **values,
    )
    # Classes: C2's strong rules > the export's own words (T10 value map) > the classifier > C2's weak rule.
    # Only no_repair_work fires on a field the export filled; the other strong rules decide empty fields.
    by_rule = visit_rules(raw)
    weak = {f: v for f, (v, _, strong) in by_rule.items() if not strong and _text(label.get(f)) is None}
    strong = {f: v for f, (v, _, firm) in by_rule.items() if firm}
    known = {f: raw[f] for f in VISIT_CLASSIFIED if _text(raw.get(f))}
    _apply_classes(visit, {**label, **weak, **known, **strong}, VISIT_CLASSIFIED, review, path)
    if not visit.key_work:  # C3: the classifier's key work, else phrases from the rule-labelled lines
        visit.key_work = key_work_by_rule(raw.get("lines") or [])
    raw_lines = raw.get("lines") or []
    ruled = {j: rl for j, rl in enumerate(label_lines(raw_lines)) if rl}
    line_labels = _by_index(label.get("lines"), "line_index")
    _check_line_labels(label.get("lines"), len(raw_lines), set(ruled), review, path)
    for j, line in enumerate(raw_lines):
        if isinstance(line, dict):
            line_source = Source(document=document, page=_page(line.get("page")) or page)
            line_label = ruled.get(j) or line_labels.get(j, {})  # wording rules win over the model
            line_record = None
            if record is not None:
                line_record = _Record(
                    record.position,
                    f"{record.path}.lines[{j}]",
                    line_source.page,
                    record.today,
                    record.evaluation,
                )
            visit.lines.append(
                _build_line(line, line_label, line_source, review, f"{path}.lines[{j}]", stats, line_record)
            )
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


def _kept_apart(first: ServiceVisit, other: ServiceVisit, review: Any, path: str) -> None:
    """Step E6/P2: two records share a key but an identity field disagrees, so they stay two visits."""
    for name, mine, theirs in identity_conflicts(first, other):
        review.add(
            "warning",
            "VALUE_CONFLICT",
            f"{path}.{name}",
            f"Two records look like one visit but differ on {name}: {mine!r} and {theirs!r}; they are kept "
            "as two visits.",
            [*first.source, *other.source],
        )


def _merge(into: ServiceVisit, other: ServiceVisit, review: Any, path: str) -> None:
    """Join a record into the visit it matched (no identity field disagrees): fill what is missing."""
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
        elif theirs is not None and not close(mine, theirs):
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


def _order(extraction: dict[str, Any]) -> Order:
    """Step E1: one document's day/month order, from all of its dates."""
    return date_order(document_dates(extraction, {"vehicle": VEHICLE_DATES, "visit": VISIT_DATES}))


def _vehicle(
    extractions: list[tuple[int, str, dict[str, Any]]],
    review: _Review,
    stats: E1Stats | None = None,
    *,
    today: date | None = None,
    evaluation: Evaluation | None = None,
    origins: Mapping[str, Mapping[str, str]] | None = None,
    repaired: Mapping[str, Any] | None = None,
) -> Vehicle:
    """One vehicle over all documents (step A2), with E1-E4 on each document's block and ``field_origins``."""
    vehicle = Vehicle()
    seen: dict[str, tuple[str, Source]] = {}
    reported: set[tuple[str, str, str]] = set()
    for position, document, extraction in extractions:
        raw = extraction.get("vehicle")
        if not isinstance(raw, dict):
            continue
        source = Source(document=document, page=_page(raw.get("page")))
        record = _Record(
            position, f"documents[{position}].vehicle", source.page, today or date.today(), evaluation
        )
        record.reported = reported
        # Step E1: every vehicle field by its kind (VIN, registration, enum such as fuel type, date, integer).
        found = normalise(Vehicle, raw, VEHICLE_FIELDS, _order(extraction))
        _report_invalid(Vehicle, found, review, "vehicle", [source], record)
        if stats is not None:
            stats.add("vehicle", raw, found)
        _check_values(Vehicle, found, raw, review, "vehicle", [source], record)  # steps E3, E4
        used = False
        for field in VEHICLE_FIELDS:
            value = found.values[field]
            if value is None:
                continue
            compare = _key(str(value))
            used = True  # the document mentions the vehicle, whether it adds, repeats or contradicts
            if field not in seen:
                setattr(vehicle, field, value)
                seen[field] = (compare or "", source)
                # Step A5: who set the field (the backend adds "vahan" and "manual").
                vehicle.field_origins[field] = (
                    "model_repair"
                    if f"{record.path}.{field}" in (repaired or {})
                    else (origins or {}).get(document, {}).get(field, "service_record")
                )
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


def _service_fuel(visits: Sequence[ServiceVisit]) -> str | None:
    """The one fuel type the visits' service names give ("XUV300 GASOLINE AMT 20000 KM SERVICE", "30K SERVICE
    (PETROL)"): the package, or a labour line naming a service. None when they name none or disagree."""
    texts = [v.service_package for v in visits] + [
        line.operation_description
        for v in visits
        for line in v.lines
        if line.operation_description and re.search(r"\bservice\b", line.operation_description, re.I)
    ]
    fuels = {fuel for text in texts if (fuel := fuel_of(text))}
    return fuels.pop() if len(fuels) == 1 else None


def _derive(vehicle: Vehicle, visits: Sequence[ServiceVisit], today: date) -> None:
    """Fix 6 (test findings D3, D4): what the VIN, the model name and the service names say, for fields no
    document gave.

    The spreadsheet path does the same for make and fuel (``table._vehicle``, with notes); this covers the
    model path, the model year for both, and the fuel named in the visits' service names.
    """
    if vehicle.vin and not vehicle.make and (make := vin_make(vehicle.vin, vehicle.model, vehicle.variant)):
        vehicle.make, vehicle.field_origins["make"] = make, "vin_decode"
    if vehicle.vin and vehicle.model_year is None and (year := vin_model_year(vehicle.vin, today.year + 1)):
        vehicle.model_year, vehicle.field_origins["model_year"] = year, "vin_decode"
    if not vehicle.fuel_type:
        if fuel := fuel_of(vehicle.variant) or fuel_of(vehicle.model):
            vehicle.fuel_type, vehicle.field_origins["fuel_type"] = fuel, "model_name"
        elif fuel := lineup_fuel(vehicle.make):
            vehicle.fuel_type, vehicle.field_origins["fuel_type"] = fuel, "make_lineup"
        elif fuel := _service_fuel(visits):
            vehicle.fuel_type, vehicle.field_origins["fuel_type"] = fuel, "service_text"


def _check_lines_present(visit: ServiceVisit, review: _Review, path: str) -> None:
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


SEVERITY_ORDER = {"error": 0, "warning": 1, "info": 2}
# Step T11's make / fuel sources -> step A5's field origins ("column" is "service_record", the default).
VEHICLE_ORIGINS = {
    "profile": "format_profile",
    "vin_and_profile": "format_profile",
    "vin": "vin_decode",
    "model_name": "model_name",
    "make": "make_lineup",
}


def _apply_fixes(
    documents: list[tuple[int, str, dict[str, Any]]], fixes: Mapping[str, Any], review: _Review
) -> list[tuple[int, str, dict[str, Any]]]:
    """Step E9: put the repaired values into copies of the documents' records, before they are read."""
    if not fixes:
        return documents
    out = [(i, name, copy.deepcopy(extraction)) for i, name, extraction in documents]
    by_position = {i: (name, extraction) for i, name, extraction in out}
    for path, value in fixes.items():
        found = split_path(path)
        if found is None or found[0] not in by_position:
            continue
        name, extraction = by_position[found[0]]
        target = locate(extraction, found[1])
        if target is None:
            continue
        before = target.get(found[2])
        target[found[2]] = value
        was = "it was empty" if before in (None, "") else f"the document gave {before!r}"
        review.add(
            "info",
            "MODEL_REPAIRED",
            path,
            f"{found[2]} was read again by a model as {value!r} and passed the checks ({was}).",
            [Source(document=name)],
        )
    return out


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
    stats: E1Stats | None = None,
    formats: Mapping[str, Sequence[str]] | None = None,
    required: E2Stats | None = None,
    evaluation: Evaluation | None = None,
    fixes: Mapping[str, Any] | None = None,
    origins: Mapping[str, Mapping[str, str]] | None = None,
) -> ServiceHistory:
    """Merge, classify and check the documents' extractions.

    ``formats``: document name -> the format profiles it was read with (T3), for step E2. ``stats``,
    ``required`` and ``evaluation`` collect what steps E1, E2 and E3-E7 did, for the monitor and E7.
    ``fixes``: values step E9 accepted from model repair, by the document's own path
    (``documents[i].service_visits[j].odometer_reading``); they replace what the document gave before the
    records are built, so every check sees them. ``origins``: document -> field -> who set a vehicle field.
    """
    today = today or date.today()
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
    per_document = _apply_fixes(per_document, fixes or {}, review)

    vehicle = _vehicle(
        per_document,
        review,
        stats,
        today=today,
        evaluation=evaluation,
        origins=origins,
        repaired=fixes,
    )
    visits: list[ServiceVisit] = []
    index: dict[tuple[Any, ...], ServiceVisit] = {}
    extras: dict[str, Extra] = {}
    for position, name, extraction in per_document:
        label = classifications[position] if position < len(classifications) else None
        labels = _by_index(label.get("service_visits") if isinstance(label, dict) else None, "visit_index")
        order = _order(extraction)
        if stats is not None:
            stats.date_orders[f"documents[{position}]"] = order
        for j, raw in enumerate(extraction.get("service_visits") or []):
            if not isinstance(raw, dict):
                continue
            path = f"documents[{position}].service_visits[{j}]"
            record = _Record(position, path, None, today, evaluation)
            visit = _build_visit(raw, labels.get(j, {}), name, review, path, order, stats, record)
            found = [index[k] for k in _visit_keys(visit) if k in index]
            # Step P2: records join only when no identity field disagrees (RO, invoice, date, kilometres);
            # one shared key is not enough (test findings: TATA's 3 visits became 1).
            match = next((m for m in found if not identity_conflicts(m, visit)), None)
            if match is None:
                if found:
                    _kept_apart(found[0], visit, Counted(review, evaluation.e6 if evaluation else None), path)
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
    _derive(vehicle, visits, today)
    e5 = Counted(review, evaluation.e5 if evaluation else None)
    for i, visit in enumerate(visits):
        _check_lines_present(visit, review, f"service_visits[{i}]")
        check_visit(visit, e5, f"service_visits[{i}]", today)  # step E5
    check_odometer(visits, Counted(review, evaluation.e6 if evaluation else None))  # step E6
    check_required(
        vehicle,
        visits,
        review,
        formats=formats,
        documents=[d.document for d in coverage],
        stats=required,
    )
    if not visits:
        review.add(
            "error", "NO_SERVICE_VISITS", "service_visits", "No service visits were found in the documents."
        )
    return ServiceHistory(
        vehicle=vehicle,
        service_visits=visits,
        extras=extras,
        review=sorted(review.items, key=lambda r: SEVERITY_ORDER[r.severity]),  # step A5: errors first
        documents=[*coverage, *skipped_coverage],
    )


# --- workflow wiring: spreadsheet and model paths, classification batches ----------------------------
def labels_for(
    batches: Sequence[dict[str, Any]], classifications: Sequence[dict[str, Any] | None]
) -> dict[int, dict[str, Any]]:
    """Per document position: ``{"service_visits": [...]}`` labels from the ``classify`` batch answers.

    A batch answer names its visits by ``visit_index`` (else the batch's next unanswered visit) and groups
    lines under components (``components[].lines``); each line in a group gets that component, action and
    body panel. The first group naming a line wins. A group or key-work phrase the answer repeats is read
    once (test findings C1: one answer listed "Fuel Filter" 102 times).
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
            seen: set[tuple[Any, ...]] = set()
            for group in row.get("components") or []:
                if not isinstance(group, dict):
                    continue
                for number in group.get("lines") or []:
                    if (line_index := _number(number)) is None:
                        continue
                    label = {
                        "line_index": int(line_index),
                        "component": group.get("component"),
                        "action": group.get("action"),
                        "body_panel": group.get("body_panel"),
                    }
                    if (key := tuple(label.values())) not in seen:
                        seen.add(key)
                        lines.append(label)
            out = {**row, "visit_index": int(index), "lines": lines}
            if isinstance(row.get("key_work"), list):
                out["key_work"] = list(dict.fromkeys(w for w in row["key_work"] if isinstance(w, str)))
            rows.append(out)
    return labels


def combine(
    tables: Sequence[dict[str, Any]],
    parsed: Sequence[dict[str, Any] | None],
    extractions: Sequence[dict[str, Any] | None],
    table_extractions: Mapping[str, dict[str, Any]],
    batches: Sequence[dict[str, Any]] = (),
    classifications: Sequence[dict[str, Any] | None] = (),
    *,
    skipped: Sequence[dict[str, Any]] = (),
    today: date | None = None,
    stats: E1Stats | None = None,
    required: E2Stats | None = None,
    evaluation: Evaluation | None = None,
    fixes: Mapping[str, Any] | None = None,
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
    formats: dict[str, list[str]] = {}  # step E2: document -> the profiles its sheets were read with
    origins: dict[str, dict[str, str]] = {}  # step A5: document -> vehicle field -> who set it (T11)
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
            formats[name] = [
                str(f["profile"])
                for f in table.get("formats") or []
                if isinstance(f, dict) and f.get("profile")
            ]
            read: dict[str, Any] = table.get("vehicle_read") or {}
            origins[name] = {
                f: VEHICLE_ORIGINS[source]
                for f, source in (("make", read.get("make_source")), ("fuel_type", read.get("fuel_source")))
                if source in VEHICLE_ORIGINS
            }
            notes.extend((i, f"{name}: {note}") for note in table.get("notes") or [])
            if unused := table.get("unused_columns"):
                notes.append((i, f"{name}: columns not used: {', '.join(map(str, unused))}."))
            continue
        found = parsed[pending] if pending < len(parsed) else None
        if isinstance(found, dict):
            documents.append({**found, **intake})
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
        stats=stats,
        formats=formats,
        required=required,
        evaluation=evaluation,
        fixes=fixes,
        origins=origins,
    )


def document_inputs(
    tables: Sequence[dict[str, Any]], parsed: Sequence[dict[str, Any] | None], extractions: Sequence[Any]
) -> list[tuple[str, bool, dict[str, Any] | None, Any]]:
    """Per document position, as ``combine`` orders them: ``(name, spreadsheet, parse result, extraction)``
    (the extraction is the model's for a document; a spreadsheet's is read from the file store)."""
    out: list[tuple[str, bool, dict[str, Any] | None, Any]] = []
    pending = 0
    for i, table in enumerate(tables):
        name = _text(table.get("document")) or f"document {i + 1}"
        if table.get("tabular"):
            out.append((name, True, None, None))
            continue
        found = parsed[pending] if pending < len(parsed) and isinstance(parsed[pending], dict) else None
        out.append((name, False, found, extractions[pending] if pending < len(extractions) else None))
        pending += 1
    return out
