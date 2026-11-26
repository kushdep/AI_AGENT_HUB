"""Read a DMS service-history export (XLSX, XLS, CSV) into the extraction shape, without a model.

A sheet qualifies when one of its first rows is a header row naming a visit key (repair order, invoice or
service date) and at least ``MIN_MAPPED`` known columns (``columns.py``). Two layouts are handled:

- **one row per visit** (Audi, Skoda): labour and part cells hold comma-separated lists. They are split into
  lines; a description fragment starting in lower case ("Brake pads, rear removed") is joined back. Codes
  are attached to descriptions only when the two lists are in the same order: exports that sort each list
  on its own (descriptions A-Z, codes 0-9) would otherwise pair the wrong code with a line.
- **one row per line** (Nissan, MG, Mahindra): rows sharing a repair-order or invoice number are one visit.

The result has the same shape as the ``visits`` LLM step's output (``vehicle``, ``service_visits``,
``extras``), so the assembler treats both alike. Visits also carry ``hints`` (the workshop's own service
category, billing type and warranty amounts) for the classifier; they are not contract fields.
"""

from __future__ import annotations

import re
from collections import Counter
from collections.abc import Sequence
from dataclasses import dataclass, field
from typing import Any

from agent_hub.workflows.library.vehicle_service_history.columns import (
    HINT,
    IGNORE,
    LINE,
    TAX,
    VEHICLE,
    VISIT,
    VISIT_KEYS,
    WMI_MAKES,
    normalise_header,
    role_of,
)
from agent_hub.workflows.library.vehicle_service_history.formats import (
    FormatProfile,
    detect_format,
    load_profiles,
)

HEADER_SCAN_ROWS = 15
SAMPLES = 3  # T4: sample values per unknown column shown to the model
SAMPLE_CHARS = 60
MAX_UNMAPPED = 40  # T4: unknown columns per sheet sent to the model
MIN_MAPPED = 3
EMPTY = {"", "-", "--", "<blank>", "blank", "na", "n/a", "nil", "null", "none"}
VISIT_NUMBERS = {
    "total_parts_amount",
    "total_labor_amount",
    "discount_amount",
    "tax_amount",
    "total_invoice_amount",
}
LINE_NUMBERS = {"labor_hours", "part_quantity", "part_unit_price", "amount"}
LABOUR_WORDS = {"l", "lab", "labor", "labour", "service", "operation", "job"}
PART_WORDS = {"p", "part", "parts", "spare", "spares", "material", "item"}


@dataclass
class TableReading:
    tabular: bool = False
    sheets: list[str] = field(default_factory=list)
    rows: int = 0
    mapped: dict[str, str] = field(default_factory=dict)  # header -> field
    headers: list[dict[str, Any]] = field(default_factory=list)  # T2: per sheet used
    skipped: list[dict[str, str]] = field(default_factory=list)  # T2: sheets not read, with the reason
    formats: list[dict[str, Any]] = field(default_factory=list)  # T3: detected format per sheet used
    # T4: sheets of an unknown format that still have unknown columns with data, for the model to map.
    unmapped: list[dict[str, Any]] = field(default_factory=list)
    unused: list[str] = field(default_factory=list)
    notes: list[str] = field(default_factory=list)
    extraction: dict[str, Any] | None = None

    @property
    def visits(self) -> int:
        return len((self.extraction or {}).get("service_visits") or [])

    @property
    def lines(self) -> int:
        visits = (self.extraction or {}).get("service_visits") or []
        return sum(len(v.get("lines") or []) for v in visits)


@dataclass
class _Column:
    index: int
    header: str
    role: str | None  # VEHICLE, VISIT, LINE, TAX, HINT, IGNORE, or None (unknown)
    name: str


# --- cells ---------------------------------------------------------------------------------------------
def clean(value: Any) -> str | None:
    if value is None:
        return None
    text = re.sub(r"_x000D_|\s+", " ", str(value)).strip().strip(",").strip()
    return None if text.lower() in EMPTY else text


def number(value: Any) -> float | None:
    text = clean(value)
    if text is None:
        return None
    cleaned = re.sub(r"[^\d.\-]", "", text.replace(",", ""))
    try:
        return round(float(cleaned), 2) if cleaned not in ("", "-", ".") else None
    except ValueError:
        return None


def split_items(text: str | None) -> list[str]:
    """Comma-separated list items; a fragment starting in lower case continues the previous item."""
    items: list[str] = []
    for part in (text or "").split(","):
        part = part.strip()
        if not part:
            continue
        if items and part[0].islower():
            items[-1] = f"{items[-1]}, {part}"
        else:
            items.append(part)
    return items


def split_codes(text: str | None) -> list[str]:
    return [p.strip() for p in (text or "").split(",") if p.strip()]


def _sorted(values: Sequence[str]) -> bool:
    return list(values) == sorted(values, key=str.casefold)


def pair(descriptions: list[str], codes: list[str]) -> tuple[list[tuple[str | None, str | None]], bool]:
    """``(pairs, unpaired)``. Codes are attached only when both lists are positionally aligned.

    DMS exports often sort each list on its own. Both lists sorted, or three or more codes in sorted order
    (descriptions are only nearly sorted when case differs: "DUST FILT." before "Distill Water"), means
    position does not pair them, so codes are left off rather than attached to the wrong line.
    """
    if not codes:
        return [(d, None) for d in descriptions], False
    if not descriptions:
        return [(None, c) for c in codes], False
    independently_sorted = _sorted(codes) and (_sorted(descriptions) or len(codes) >= 3)
    aligned = len(descriptions) == len(codes) and (len(codes) == 1 or not independently_sorted)
    if aligned:
        return list(zip(descriptions, codes, strict=True)), False
    return [(d, None) for d in descriptions], True


# --- header and columns --------------------------------------------------------------------------------
@dataclass
class HeaderFind:
    """Step T2's answer for one sheet: the header row, or why the sheet has none."""

    row: int | None
    known: int = 0  # distinct known fields in the chosen (or best) row
    anchors: list[str] = field(default_factory=list)  # visit keys the row names
    reason: str | None = None  # set when row is None


def _known_fields(row: list[str]) -> set[str]:
    roles = [role_of(cell) for cell in row if cell]
    return {r[1] for r in roles if r is not None and r[0] != IGNORE}


def find_header(rows: list[list[str]]) -> HeaderFind:
    """Pick the row, among the first ``HEADER_SCAN_ROWS``, naming the most known fields and a visit key.

    Ties go to the earlier row. Contact columns (``ignore``) do not count. Fewer than ``MIN_MAPPED`` known
    fields means the sheet is not a service-history table.
    """
    if not rows:
        return HeaderFind(None, reason="the sheet is empty")
    best = HeaderFind(None)
    most_without_anchor = 0
    for i, row in enumerate(rows[:HEADER_SCAN_ROWS]):
        names = _known_fields(row)
        anchors = names & VISIT_KEYS
        if not anchors:
            most_without_anchor = max(most_without_anchor, len(names))
            continue
        if len(names) > best.known:
            best = HeaderFind(i, len(names), sorted(anchors))
    if best.row is None:
        reason = (
            f"no row in the first {HEADER_SCAN_ROWS} names a repair order, invoice or service date column"
        )
        return HeaderFind(None, known=most_without_anchor, reason=reason)
    if best.known < MIN_MAPPED:
        reason = f"only {best.known} known column(s) in the header row; at least {MIN_MAPPED} are needed"
        return HeaderFind(None, known=best.known, anchors=best.anchors, reason=reason)
    return best


def _is_header_again(row: list[str], header: list[str]) -> bool:
    """A copy of the header further down (exports that repeat it on every printed page)."""

    def key(cells: list[str]) -> list[str]:
        out = [normalise_header(c or "") for c in cells]
        while out and not out[-1]:
            out.pop()
        return out

    return key(row) == key(header)


def _columns(header: list[str], profile: FormatProfile | None = None) -> list[_Column]:
    """Each header cell's role. T5, profile-first: the matched (or drafted) profile's column map, then
    ``columns.py`` for headers the profile does not name. First column wins when two claim one field."""
    columns: list[_Column] = []
    claimed: set[tuple[str, str]] = set()
    by_profile = profile.column_map if profile is not None else {}
    for i, text in enumerate(header):
        text = (text or "").strip()
        if not text:
            continue
        key = normalise_header(text)
        found = by_profile[key] if key in by_profile else role_of(text)
        if found is None or (found[0] != IGNORE and found in claimed):
            columns.append(_Column(i, text, None, text))
            continue
        claimed.add(found)
        columns.append(_Column(i, text, found[0], found[1]))
    return columns


# --- rows -> visits -----------------------------------------------------------------------------------
def _row_values(row: list[str], columns: list[_Column]) -> dict[tuple[str | None, str], str | None]:
    return {(c.role, c.name): clean(row[c.index]) if c.index < len(row) else None for c in columns}


def _visit_key(values: dict[tuple[str | None, str], str | None], position: int) -> tuple[Any, ...]:
    for name in ("repair_order_number", "invoice_number"):
        if value := values.get((VISIT, name)):
            return (name, re.sub(r"\W", "", value).upper())
    date, km = values.get((VISIT, "service_date")), values.get((VISIT, "odometer_reading"))
    if date and km:
        return ("visit", date, km)
    return ("row", position)


def _line_type(value: str | None) -> str | None:
    word = (value or "").strip().lower().rstrip(".")
    if word in LABOUR_WORDS:
        return "labour"
    if word in PART_WORDS:
        return "part"
    return "other" if word else None


def _row_line(values: dict[tuple[str | None, str], str | None]) -> list[dict[str, Any]]:
    """One row of a line-per-row table: a labour line, a part line, or both when it has both."""
    get = lambda name: values.get((LINE, name))  # noqa: E731
    kind = _line_type(get("line_type"))
    description = get("description")
    lines: list[dict[str, Any]] = []
    has_part = any(get(f) for f in ("part_number", "part_description", "part_quantity", "part_unit_price"))
    has_labour = any(get(f) for f in ("operation_code", "operation_description", "labor_hours"))
    if kind is None and description:
        kind = "part" if has_part else "labour"
    if kind == "labour" or (kind is None and has_labour) or (kind == "other" and not has_part):
        lines.append(
            {
                "line_type": kind or "labour",
                "operation_code": get("operation_code"),
                "operation_description": get("operation_description") or description,
                "labor_hours": number(get("labor_hours")),
                "amount": number(get("amount")),
            }
        )
    if kind == "part" or has_part:
        lines.append(
            {
                "line_type": "part",
                "part_number": get("part_number"),
                "part_description": get("part_description") or (description if kind == "part" else None),
                "part_quantity": number(get("part_quantity")),
                "part_unit_price": number(get("part_unit_price")),
                "amount": number(get("amount")) if kind == "part" else None,
            }
        )
    return [line for line in lines if any(v is not None for k, v in line.items() if k != "line_type")]


def _list_lines(values: dict[tuple[str | None, str], str | None]) -> tuple[list[dict[str, Any]], bool]:
    """Lines from one visit row whose labour and part cells are comma-separated lists."""
    get = lambda name: values.get((LINE, name))  # noqa: E731
    lines: list[dict[str, Any]] = []
    labour, labour_unpaired = pair(
        split_items(get("operation_description")), split_codes(get("operation_code"))
    )
    for description, code in labour:
        lines.append({"line_type": "labour", "operation_code": code, "operation_description": description})
    parts, parts_unpaired = pair(split_items(get("part_description")), split_codes(get("part_number")))
    for description, code in parts:
        lines.append({"line_type": "part", "part_number": code, "part_description": description})
    if len(lines) == 1:  # a single line can take the row's own hours, quantity, price and amount
        for name in LINE_NUMBERS:
            lines[0].setdefault(name, number(get(name)))
    return lines, labour_unpaired or parts_unpaired


def _taxes(values: dict[tuple[str | None, str], str | None]) -> float | None:
    tax = {name: number(v) for (role, name), v in values.items() if role == TAX}
    if tax.get("gst_total"):
        gst = tax["gst_total"]
    else:
        gst = sum(tax.get(k) or 0.0 for k in ("cgst", "sgst", "igst", "utgst"))
    total = (gst or 0.0) + (tax.get("vat") or 0.0) + (tax.get("service_tax") or 0.0)
    present = any(v is not None for v in tax.values())
    return round(total, 2) if present else None


def _close(a: float, b: float) -> bool:
    return abs(a - b) <= max(1.0, 0.01 * max(abs(a), abs(b)))


def _build_visit(
    group: list[dict[tuple[str | None, str], str | None]], per_line: bool, notes: Counter[str]
) -> dict[str, Any]:
    first = group[0]

    def value(role: str, name: str) -> str | None:
        return next((v for row in group if (v := row.get((role, name))) is not None), None)

    names = {name for row in group for (role, name) in row if role == VISIT}
    visit: dict[str, Any] = {
        name: number(value(VISIT, name)) if name in VISIT_NUMBERS else value(VISIT, name) for name in names
    }
    if visit.get("tax_amount") is None:
        visit["tax_amount"] = _taxes(first)
    parts, labour, total, tax = (
        visit.get("total_parts_amount"),
        visit.get("total_labor_amount"),
        visit.get("total_invoice_amount"),
        visit.get("tax_amount"),
    )
    if (
        total is not None
        and parts is not None
        and labour is not None
        and tax
        and _close(total, parts + labour)
    ):
        visit["total_invoice_amount"] = round(total + tax, 2)
        notes[
            "The amount column equals parts + labour before tax, so tax was added to give the invoice total."
        ] += 1
    hints = {name: v for (role, name) in first if role == HINT and (v := value(role, name)) is not None}
    if hints:
        visit["hints"] = hints
    lines: list[dict[str, Any]] = []
    if per_line:
        for row in group:
            lines.extend(_row_line(row))
    else:
        lines, unpaired = _list_lines(first)
        if unpaired:
            notes[
                "Labour/part descriptions and codes are listed in separate sorted orders, so codes were "
                "not attached to lines."
            ] += 1
    visit["lines"] = lines
    return visit


def _vehicle(rows: list[dict[tuple[str | None, str], str | None]], notes: Counter[str]) -> dict[str, Any]:
    vehicle: dict[str, Any] = {}
    names = {name for row in rows for (role, name) in row if role == VEHICLE}
    for name in sorted(names):
        counts = Counter(v for row in rows if (v := row.get((VEHICLE, name))) is not None)
        if not counts:
            continue
        vehicle[name] = counts.most_common(1)[0][0]
        if len({re.sub(r"\W", "", v).upper() for v in counts}) > 1:
            notes[f"The sheet has more than one {name}; the most frequent value was used."] += 1
    vin = re.sub(r"\W", "", vehicle.get("vin") or "").upper()
    if not vehicle.get("make") and (make := WMI_MAKES.get(vin[:3])):
        vehicle["make"] = make
        notes["make was taken from the VIN's manufacturer code (first three characters)."] += 1
    return vehicle


def _unmapped(
    name: str, header: list[str], columns: list[_Column], body: list[dict[tuple[str | None, str], str | None]]
) -> dict[str, Any] | None:
    """T4: the sheet's unknown columns that hold data, with sample values, and the columns already known."""
    unknown: list[dict[str, Any]] = []
    for column in columns:
        if column.role is not None:
            continue
        samples: list[str] = []
        for row in body:
            value = row.get((None, column.name))
            if value is not None and value[:SAMPLE_CHARS] not in samples:
                samples.append(value[:SAMPLE_CHARS])
            if len(samples) == SAMPLES:
                break
        if samples:
            unknown.append({"header": column.header, "samples": samples})
    if not unknown:
        return None
    return {
        "sheet": name,
        "header": [(h or "").strip() for h in header if (h or "").strip()],
        "known": {c.header: f"{c.role}.{c.name}" for c in columns if c.role is not None},
        "columns": unknown[:MAX_UNMAPPED],
    }


def read_sheets(
    sheets: Sequence[dict[str, Any]], profiles: Sequence[FormatProfile] | None = None
) -> TableReading:
    """Read every qualifying sheet (``{"name", "rows"}`` as ``documents.extract`` returns them).

    ``profiles`` are the formats to detect (default: the packaged ones; the tool adds the tenant's drafts).
    """
    profiles = load_profiles() if profiles is None else profiles
    by_id = {p.id: p for p in profiles}
    reading = TableReading()
    all_rows: list[dict[tuple[str | None, str], str | None]] = []
    visits: list[dict[str, Any]] = []
    extras: dict[str, str] = {}
    notes: Counter[str] = Counter()
    for n, sheet in enumerate(sheets, 1):
        rows = [list(r) for r in sheet.get("rows") or []]
        name = str(sheet.get("name") or f"sheet {n}")
        found = find_header(rows)
        if found.row is None:
            reading.skipped.append({"sheet": name, "reason": found.reason or "no header row"})
            continue
        header = rows[found.row]
        # T3: which known export format the header belongs to (None = unknown, read with columns.py).
        match = detect_format(header, profiles)
        profile = by_id.get(match.profile) if match.profile else None
        columns = _columns(header, profile)
        below = rows[found.row + 1 :]
        data_rows = [r for r in below if not _is_header_again(r, header)]
        body = [_row_values(r, columns) for r in data_rows]
        body = [
            r for r in body if any(v is not None for (role, _), v in r.items() if role not in (None, IGNORE))
        ]
        if not body:
            reading.skipped.append({"sheet": name, "reason": "no data rows under the header row"})
            continue
        reading.headers.append(
            {
                "sheet": name,
                "row": found.row,
                "known": found.known,
                "anchors": found.anchors,
                "repeated": len(below) - len(data_rows),
            }
        )
        reading.formats.append(
            {
                "sheet": name,
                "profile": match.profile,
                "brand": match.brand,
                "score": match.score,
                "candidates": match.candidates,
                "approval": profile.approval if profile is not None else None,
            }
        )
        if profile is None and (request := _unmapped(name, header, columns, body)) is not None:
            request["closest"] = match.candidates[0] if match.candidates else None
            reading.unmapped.append(request)
        reading.sheets.append(name)
        reading.rows += len(body)
        reading.mapped.update({c.header: c.name for c in columns if c.role not in (None, IGNORE)})
        groups: dict[tuple[Any, ...], list[dict[tuple[str | None, str], str | None]]] = {}
        for position, values in enumerate(body):
            groups.setdefault(_visit_key(values, position), []).append(values)
        per_line = any(len(g) > 1 for g in groups.values()) or any(
            c.role == LINE and c.name in ("line_type", "description", "amount") for c in columns
        )
        visits.extend(_build_visit(group, per_line, notes) for group in groups.values())
        all_rows.extend(body)
        for column in columns:
            if column.role is not None:
                continue
            distinct = {v for r in body if (v := r.get((None, column.name))) is not None}
            if not distinct:  # empty everywhere: nothing to report
                continue
            if len(distinct) == 1:
                extras.setdefault(column.header, distinct.pop())
            elif column.header not in reading.unused:
                reading.unused.append(column.header)
    if not visits:
        return reading
    reading.tabular = True
    reading.extraction = {
        "document_type": "service history export",
        "vehicle": _vehicle(all_rows, notes),
        "service_visits": visits,
        "extras": [{"name": name, "value": value} for name, value in extras.items()],
    }
    reading.notes = [f"{text} ({count} visits)" if count > 1 else text for text, count in notes.items()]
    return reading
