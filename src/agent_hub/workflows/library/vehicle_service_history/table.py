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
from agent_hub.workflows.library.vehicle_service_history.columns import vin_make as make_from_vin
from agent_hub.workflows.library.vehicle_service_history.formats import (
    MATCH_THRESHOLD,
    FormatProfile,
    detect_format,
    load_profiles,
    same_brand,
)

HEADER_SCAN_ROWS = 15
SAMPLES = 3  # T4: sample values per unknown column shown to the model
SAMPLE_CHARS = 60
MAX_UNMAPPED = 40  # T4: unknown columns per sheet sent to the model
MIN_MAPPED = 3
# T6: what dealers write for "no value" (with em and en dashes). Compared in lower case, also without trailing
# dots ("N.A.", "Nil.").
EMPTY = {
    "",
    "-",
    "--",
    "---",
    "\u2014",
    "\u2013",
    "<blank>",
    "blank",
    "na",
    "n/a",
    "n.a",
    "nil",
    "null",
    "none",
}
EXCEL_ERROR = re.compile(r"#(?:N/A|VALUE!|REF!|DIV/0!|NAME\?|NUM!|NULL!|SPILL!|CALC!|GETTING_DATA)", re.I)
INVISIBLE = re.compile(r"[\u200b-\u200d\u2060\ufeff]")  # zero-width characters and byte-order marks
CURRENCY = re.compile(r"^(?:rs\.?|inr|₹|\$|usd)\s*", re.I)
VISIT_NUMBERS = {
    "total_parts_amount",
    "total_labor_amount",
    "discount_amount",
    "tax_amount",
    "total_invoice_amount",
}
LINE_NUMBERS = {"labor_hours", "part_quantity", "part_unit_price", "amount"}
# Step T11: fuel type from the model / variant name when no column gives it (canonical.yaml's fuel_type
# values). Checked in this order; TO RECONSIDER as real exports arrive (e.g. "e-tron" was also a plug-in).
FUEL_WORDS: tuple[tuple[str, re.Pattern[str]], ...] = (
    ("PHEV", re.compile(r"\bphev\b|plug[- ]?in hybrid", re.I)),
    ("HYBRID", re.compile(r"\bhybrid\b|\bhev\b|\be:hev\b", re.I)),
    ("CNG", re.compile(r"\bcng\b", re.I)),
    ("BEV", re.compile(r"\bbev\b|\bev\b|\belectric\b|\be-?tron\b", re.I)),
    (
        "DIESEL",
        re.compile(
            r"\bdiesel\b|\b(?:tdi|crdi|crde|dci|ddis|cdi|tdci|d-?4d|multijet|m-?hawk|revotorq|dicor|bluehdi|"
            r"kryotec|ecoblue)\b|\b\d{3} ?d\b",
            re.I,
        ),
    ),
    (
        "PETROL",
        re.compile(
            r"\bpetrol\b|\bgasoline\b|\b(?:tsi|tfsi|fsi|i-?vtec|vtec|revotron|mpi|t-?gdi|gdi|vvt|turbojet|ecoboost)\b|"
            r"\b\d{3} ?i\b",
            re.I,
        ),
    ),
)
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
    visit_reads: list[dict[str, Any]] = field(default_factory=list)  # T7-T10: per sheet used
    vehicle_read: dict[str, Any] = field(default_factory=dict)  # T11: where make and fuel type came from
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
    """T6: one cell as text, or None when it holds nothing (placeholders, Excel errors, only spaces)."""
    if value is None:
        return None
    text = INVISIBLE.sub("", str(value))
    text = re.sub(r"_x000D_|\s+", " ", text).strip().strip(",").strip()
    key = text.lower()
    if key in EMPTY or key.rstrip(".") in EMPTY or EXCEL_ERROR.fullmatch(text):
        return None
    return text


def number(value: Any) -> float | None:
    """T6: an amount or count. Currency marks ("Rs.", "INR", "₹", a trailing "/-"), thousands separators and
    units ("5,000 km", "12.5%") are dropped; "(500)" is -500. None when it is not one number ("1e3", "1.2.3").
    """
    text = clean(value)
    if text is None:
        return None
    text = CURRENCY.sub("", text.replace(",", "")).removesuffix("/-").strip()
    if re.search(r"\d[^\d.\s]+\d", text):  # digits split by letters: not one number
        return None
    negative = text.startswith("(") and text.endswith(")")
    cleaned = re.sub(r"[^\d.\-]", "", text)
    try:
        found = round(float(cleaned), 2) if cleaned not in ("", "-", ".") else None
    except ValueError:
        return None
    return -abs(found) if negative and found is not None else found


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
    position does not pair them, so codes are not attached to the wrong line: each description is a line
    without a code and each code a line without a description (the printed codes are kept; accuracy-speed
    plan R6).
    """
    if not codes:
        return [(d, None) for d in descriptions], False
    if not descriptions:
        return [(None, c) for c in codes], False
    independently_sorted = _sorted(codes) and (_sorted(descriptions) or len(codes) >= 3)
    # one distinct value on either side ("FOOTMATS, FOOTMATS"): every order gives the same pairs
    same_everywhere = len(set(descriptions)) == 1 or len(set(codes)) == 1
    aligned = len(descriptions) == len(codes) and (
        len(codes) == 1 or same_everywhere or not independently_sorted
    )
    if aligned:
        return list(zip(descriptions, codes, strict=True)), False
    return [(d, None) for d in descriptions] + [(None, c) for c in codes], True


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


_DATE_LIKE = re.compile(r"\d{1,4}[-/.]\d{1,2}[-/.]\d{1,4}")


def _visit_row(header: list[str], row: list[str]) -> bool:
    """A row of the visits table: an RO / invoice cell with 3+ digits, and a date-like service date cell
    when the header has one (a part number under the RO column is not a visit)."""
    fields = [(role_of(h) or (None, None))[1] if h else None for h in header]
    cell = lambda i: str(row[i] or "") if i < len(row) else ""  # noqa: E731
    keys = [i for i, f in enumerate(fields) if f in VISIT_KEYS and f != "service_date"]
    dates = [i for i, f in enumerate(fields) if f == "service_date"]
    has_key = any(sum(c.isdigit() for c in cell(i)) >= 3 for i in keys)
    return has_key and (not dates or any(_DATE_LIKE.search(cell(i)) for i in dates))


_TOTALS = re.compile(r"^(grand |sub ?)?totals?:?$", re.I)


def _totals_row(values: Row) -> bool:
    """A sums row under the header (Skoda: "Totals" in the VIN column, nothing else): no visit key, and a
    cell that says total."""
    keyless = not any(values.get((VISIT, k)) for k in VISIT_KEYS)
    return keyless and any(v and _TOTALS.match(v.strip()) for v in values.values())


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
Row = dict[tuple[str | None, str], str | None]  # (role, field) -> clean cell value


def _row_values(row: list[str], columns: list[_Column]) -> dict[tuple[str | None, str], str | None]:
    return {(c.role, c.name): clean(row[c.index]) if c.index < len(row) else None for c in columns}


def _visit_key(values: Row, position: int) -> tuple[Any, ...]:
    for name in ("repair_order_number", "invoice_number"):
        if value := values.get((VISIT, name)):
            return (name, _norm_key(value))
    date, km = values.get((VISIT, "service_date")), values.get((VISIT, "odometer_reading"))
    if date and km:
        return ("visit", date, km)
    return ("row", position)


def _norm_key(value: str) -> str:
    return re.sub(r"\W", "", value).upper()


KEY_NAMES = {"repair_order_number": "ro", "invoice_number": "invoice", "visit": "date_km", "row": "row"}


def _group(body: list[Row]) -> tuple[dict[tuple[Any, ...], list[Row]], Counter[str], int]:
    """T7: rows -> visits. ``(groups, keys used per visit, continuation rows)``.

    A row without a repair order, invoice or service date but with line data continues the visit above it
    (exports that print the visit's cells only on its first row, like merged cells). Rows that carry only the
    invoice number join the repair order that another row pairs with that invoice.
    """
    alias: dict[tuple[Any, ...], tuple[Any, ...]] = {}
    for values in body:
        ro, invoice = values.get((VISIT, "repair_order_number")), values.get((VISIT, "invoice_number"))
        if ro and invoice:
            alias.setdefault(("invoice_number", _norm_key(invoice)), ("repair_order_number", _norm_key(ro)))
    numbered = any((VISIT, n) in body[0] for n in ("repair_order_number", "invoice_number"))
    groups: dict[tuple[Any, ...], list[Row]] = {}
    continued, last = 0, None
    for position, values in enumerate(body):
        keyless = not any(values.get((VISIT, k)) for k in VISIT_KEYS)
        has_line = any(v is not None for (role, _), v in values.items() if role == LINE)
        if last is not None and numbered and keyless and has_line:
            groups[last].append(values)
            continued += 1
            continue
        key = _visit_key(values, position)
        last = key = alias.get(key, key)
        groups.setdefault(key, []).append(values)
    return groups, Counter(KEY_NAMES[str(k[0])] for k in groups), continued


def _line_type(value: str | None) -> str | None:
    word = (value or "").strip().lower().rstrip(".")
    if word in LABOUR_WORDS:
        return "labour"
    if word in PART_WORDS:
        return "part"
    return "other" if word else None


# F1: one "Description" cell holding the code first ("C00067850 -BLADE-RR WPR", "H1250200 -Brake cleaning").
# "SBLT0120- Sublet MISC". A space on one side of the dash: "5Q0-615-601G" is one part number.
_CODE_FIRST = re.compile(r"^(?=[A-Z0-9]{6,}\s*-)([A-Z0-9]*\d[A-Z0-9]*)(?:\s+-\s*|-\s+)(\S.*)$")


def _row_line(values: dict[tuple[str | None, str], str | None]) -> list[dict[str, Any]]:
    """One row of a line-per-row table: a labour line, a part line, or both when it has both."""
    get = lambda name: values.get((LINE, name))  # noqa: E731
    kind = _line_type(get("line_type"))
    description = get("description")
    lines: list[dict[str, Any]] = []
    # A quantity alone on a labour row is the labour's (one "Qty" column for both), not a part.
    has_part = any(get(f) for f in ("part_number", "part_description", "part_unit_price")) or bool(
        get("part_quantity") and kind != "labour"
    )
    has_labour = any(get(f) for f in ("operation_code", "operation_description", "labor_hours"))
    if kind is None and description:
        kind = "part" if has_part else "labour"
    code = None
    if description and (found := _CODE_FIRST.match(description)):
        code, description = found.group(1), found.group(2)
    if kind == "labour" or (kind is None and has_labour) or (kind == "other" and not has_part):
        lines.append(
            {
                "line_type": kind or "labour",
                "operation_code": get("operation_code") or (code if kind != "part" else None),
                "operation_description": get("operation_description") or description,
                "labor_hours": number(get("labor_hours")),
                "amount": number(get("amount")),
            }
        )
    if kind == "part" or has_part:
        lines.append(
            {
                "line_type": "part",
                "part_number": get("part_number") or (code if kind == "part" else None),
                "part_description": get("part_description") or (description if kind == "part" else None),
                "part_quantity": number(get("part_quantity")),
                "part_unit_price": number(get("part_unit_price")),
                # The row's amount belongs to its part line when the row is a part or made no labour line
                # (e.g. line type "Sublet" with a part number).
                "amount": number(get("amount")) if kind == "part" or not lines else None,
            }
        )
    return [line for line in lines if any(v is not None for k, v in line.items() if k != "line_type")]


def _list_row(values: dict[tuple[str | None, str], str | None]) -> bool:
    """Fix 7 (test findings E1): a row of a line-per-row sheet whose part numbers or labour codes are a
    comma-separated list (Volkswagen: one row holds a visit's parts). Codes, not descriptions, decide: a
    part name may hold a comma ("BUTT CONNECTOR, WATERTIGHT")."""
    return any(len(split_codes(values.get((LINE, name)))) > 1 for name in ("part_number", "operation_code"))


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


def _per_line_columns(groups: Sequence[list[Row]]) -> tuple[set[str], bool]:
    """T8/T9, line-per-row sheets: visit amount columns (and the tax columns) whose value differs between the
    rows of any one visit hold each line's own value. Decided for the whole sheet, so a one-line visit is read
    the same way as the others."""
    fields = {
        name
        for name in VISIT_NUMBERS
        for group in groups
        if len({n for row in group if (n := number(row.get((VISIT, name)))) is not None}) > 1
    }
    tax = any(len({t for row in group if (t := _taxes(row)) is not None}) > 1 for group in groups)
    return fields, tax


def _per_line_amounts(
    group: list[Row], fields: set[str], notes: Counter[str], stats: Counter[str]
) -> list[Row]:
    """Sum each per-line visit amount for the visit; the invoice amount also becomes each line's amount."""
    group = [dict(row) for row in group]
    for name in sorted(fields):
        found = [(row, n) for row in group if (n := number(row.get((VISIT, name)))) is not None]
        if not found:
            continue
        for row, n in found:
            if name == "total_invoice_amount" and row.get((LINE, "amount")) is None:
                row[(LINE, "amount")] = str(n)
            row[(VISIT, name)] = None
        group[0][(VISIT, name)] = str(round(sum(n for _, n in found), 2))
        stats[f"summed:{name}"] += 1
        notes[
            f"{name} differs between the lines of a visit, so it was read per line and summed per visit."
        ] += 1
    return group


def _build_visit(
    group: list[Row],
    per_line: bool,
    notes: Counter[str],
    stats: Counter[str],
    line_fields: set[str] | None = None,
    line_tax: bool = False,
) -> dict[str, Any]:
    if per_line and line_fields:
        group = _per_line_amounts(group, line_fields, notes, stats)
    first = group[0]

    def value(role: str, name: str) -> str | None:
        return next((v for row in group if (v := row.get((role, name))) is not None), None)

    names = {name for row in group for (role, name) in row if role == VISIT}
    visit: dict[str, Any] = {
        name: number(value(VISIT, name)) if name in VISIT_NUMBERS else value(VISIT, name) for name in names
    }
    if visit.get("tax_amount") is None:
        # T9: tax columns per row. Rows of one visit with different tax each carry their own line's tax.
        per_row = [t for row in group if (t := _taxes(row)) is not None]
        if per_line and line_tax and len(per_row) > 1:
            visit["tax_amount"] = round(sum(per_row), 2)
            stats["tax_from_lines"] += 1
            notes["Tax differs between the lines of a visit, so the lines' tax was summed."] += 1
        else:
            visit["tax_amount"] = per_row[0] if per_row else None
    parts, labour, total, tax = (
        visit.get("total_parts_amount"),
        visit.get("total_labor_amount"),
        visit.get("total_invoice_amount"),
        visit.get("tax_amount"),
    )
    discount = visit.get("discount_amount") or 0.0
    if (
        total is not None
        and parts is not None
        and labour is not None
        and tax
        and (_close(total, parts + labour) or (discount and _close(total, parts + labour - discount)))
    ):
        visit["total_invoice_amount"] = round(total + tax, 2)
        stats["tax_added"] += 1
        notes[
            "The amount column equals parts + labour (less discount) before tax, so tax was added to give "
            "the invoice total."
        ] += 1
    hints = {name: v for (role, name) in first if role == HINT and (v := value(role, name)) is not None}
    if hints:
        visit["hints"] = hints
    lines: list[dict[str, Any]] = []
    unpaired = False
    if per_line:
        seen: list[dict[Any, Any]] = []
        for row in group:
            if _list_row(row):
                # Skoda prints a repair order once per invoice (PIB, PWIB) with the same part and labour
                # lists: the second copy is not more work.
                row_lines = {k: v for k, v in row.items() if k[0] == LINE}
                if row_lines in seen:
                    continue
                seen.append(row_lines)
                found, row_unpaired = _list_lines(row)
                lines.extend(found)
                unpaired = unpaired or row_unpaired
                stats["list_rows"] += 1
                notes[
                    "A row listed several parts or labour codes in one cell; they were split into lines."
                ] += 1
            else:
                lines.extend(_row_line(row))
    else:
        lines, unpaired = _list_lines(first)
    if unpaired:
        stats["codes_unattached"] += 1
        notes[
            "Labour/part descriptions and codes are listed in separate sorted orders, so codes were "
            "not attached to lines."
        ] += 1
    visit["lines"] = lines
    return visit


# Fix 6 (test findings D3): makes whose cars in India have one fuel type, for a vehicle no word names it for
# (BYD sells only battery-electric cars). TO RECONSIDER when a make adds another kind.
LINEUP_FUEL = {"BYD": "BEV"}


def lineup_fuel(make: str | None) -> str | None:
    return next((fuel for name, fuel in LINEUP_FUEL.items() if make and same_brand(name, make)), None)


def fuel_of(text: str | None) -> str | None:
    """T11: the fuel type a model or variant name names ("Q3 quattro 35 TDI" -> DIESEL), if any."""
    return next((fuel for fuel, words in FUEL_WORDS if text and words.search(text)), None)


def _vehicle(
    rows: list[dict[tuple[str | None, str], str | None]], notes: Counter[str], brand: str | None = None
) -> tuple[dict[str, Any], dict[str, Any]]:
    """T11: the vehicle block (most frequent value per field) and where make and fuel type came from.

    Make: a make column; else the VIN's manufacturer code (it names the vehicle; a profile names an export
    format that several makes of one group share, e.g. a Volkswagen read with the Audi format; accuracy-speed
    plan R12); else the trusted profile ``brand``. Fuel type: a fuel column; else the variant or model name
    (``FUEL_WORDS``).
    """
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
    vin_make = make_from_vin(vin, brand, vehicle.get("model"), vehicle.get("variant"))
    read: dict[str, Any] = {"make_source": None, "fuel_source": None, "make_conflict": None}
    if vehicle.get("make"):
        read["make_source"] = "column"
    elif brand and vin_make and same_brand(brand, vin_make):
        vehicle["make"], read["make_source"] = vin_make, "vin_and_profile"
        notes["make was taken from the VIN's manufacturer code, which agrees with the export format."] += 1
    elif vin_make:
        vehicle["make"], read["make_source"] = vin_make, "vin"
        notes["make was taken from the VIN's manufacturer code (first three characters)."] += 1
        if brand:
            notes[f"The export format is {brand}'s; the VIN's make was kept."] += 1
    elif brand:
        vehicle["make"], read["make_source"] = brand, "profile"
        notes[f"make was taken from the export format's brand ({brand})."] += 1
    if vin_make and vehicle.get("make") and not same_brand(vin_make, vehicle["make"]):
        read["make_conflict"] = vin_make
        notes[
            f"The VIN's manufacturer code names {vin_make}, but the make read is {vehicle['make']}; "
            "check the VIN and the make."
        ] += 1
    if vehicle.get("fuel_type"):
        read["fuel_source"] = "column"
    elif fuel := fuel_of(vehicle.get("variant")) or fuel_of(vehicle.get("model")):
        vehicle["fuel_type"], read["fuel_source"] = fuel, "model_name"
        notes[f"fuel type {fuel} was read from the model name."] += 1
    elif fuel := lineup_fuel(vehicle.get("make")):
        vehicle["fuel_type"], read["fuel_source"] = fuel, "make"
        notes[f"fuel type {fuel}: {vehicle['make']} sells no other kind in India."] += 1
    return vehicle, read


def _apply_value_maps(
    profile: FormatProfile,
    columns: list[_Column],
    groups: list[list[Row]],
    visits: list[dict[str, Any]],
    notes: Counter[str],
) -> dict[str, Any]:
    """T10: fill each visit's contract fields from the workshop's own words, with the profile's value maps.

    A visit takes the first value its rows give in a mapped column; the first map that fills a field wins.
    Returns ``{values_mapped: {field: visits}, values_left: visits,
    values_unmapped: {header: {word: visits}}}``.
    """
    lookup = profile.value_lookup
    mapped: Counter[str] = Counter()
    unmapped: dict[str, Counter[str]] = {}
    left = 0
    used = [(c, lookup[k]) for c in columns if (k := normalise_header(c.header)) in lookup]
    for group, visit in zip(groups, visits, strict=True):
        for column, vm in used:
            word = next((v for row in group if (v := row.get((column.role, column.name))) is not None), None)
            if word is None:
                continue
            name = vm.target.split(".", 1)[1]
            known, value = vm.lookup(word)
            if not known:
                unmapped.setdefault(column.header, Counter())[word] += 1
                notes[
                    f'"{column.header}" value "{word}" is not in the {profile.id} value map; the classifier '
                    "decides."
                ] += 1
            elif value is None:
                left += 1
            elif not visit.get(name):
                visit[name] = value
                mapped[name] += 1
                notes[f'{name} was taken from "{column.header}" with the {profile.id} value map.'] += 1
    return {
        "values_mapped": dict(mapped),
        "values_left": left,
        "values_unmapped": {h: dict(c) for h, c in unmapped.items()},
    }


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


def vin_brand(header: list[str], rows: list[list[str]]) -> str | None:
    """T3 brand hint: the make the VIN column's manufacturer code (first 3 characters) names most often."""
    indexes = [c.index for c in _columns(header) if (c.role, c.name) == (VEHICLE, "vin")]
    makes = Counter(
        make
        for row in rows
        for i in indexes
        if i < len(row) and (vin := clean(row[i])) and (make := WMI_MAKES.get(_norm_key(vin)[:3]))
    )
    return makes.most_common(1)[0][0] if makes else None


_COUNT_CELL = re.compile(r"^count\s*:\s*\d+$", re.I)


def _block_title(row: Sequence[Any]) -> str | None:
    """A block's title row ("Visit Details", "Parts Details | count : 3"): one text cell, maybe a count."""
    cells = [str(c).strip() for c in row if str(c or "").strip()]
    if len(cells) == 1 or (len(cells) == 2 and _COUNT_CELL.match(cells[1])):
        title = cells[0]
        return title.casefold() if re.search(r"[A-Za-z]", title) and not role_of(title) else None
    return None


def read_blocks(rows: Sequence[Sequence[Any]]) -> tuple[list[dict[str, Any]], dict[Any, Any]] | None:
    """B6 (accuracy-speed plan R7): a sheet that prints each visit as a block (KIA, Maruti DMS reports)::

        Visit Details
        Repair Order Number | R202207459      <- label | value rows, read by the column names
        Repair Order Date   | 2022-11-26
        Parts Details | count : 1
        Index | Part Number | Description | Qty   <- a table: its header names the columns
        1     | 28113C7000  | FILTER-AIR  | 1
        Labour Details
        ...

    ``(visits, vehicle row)``, or None when the sheet has fewer than two "visit" blocks or no visit key.
    A table's "Description" is the part's in a parts block and the operation's in a labour block; a row
    that repeats the column names ("1 | Part Description | Quantity") is not a line.
    """
    titles = [(i, t) for i, row in enumerate(rows) if (t := _block_title(row))]
    if sum(1 for _, t in titles if "visit" in t) < 2:
        return None
    vehicle: dict[Any, Any] = {}
    visits: list[dict[str, Any]] = []
    ends = [i for i, _ in titles[1:]] + [len(rows)]
    for (start, title), end in zip(titles, ends, strict=True):
        body = [[str(c).strip() for c in r] for r in rows[start + 1 : end]]
        body = [r for r in body if any(r)]
        if "visit" in title or "vehicle" in title:
            target: dict[str, Any] = {"lines": []} if "visit" in title else {}
            for r in body:
                cells = [c for c in r if c]
                found = role_of(cells[0]) if len(cells) == 2 else None
                if found is None:
                    continue
                role, field_name = found
                if role == VEHICLE:
                    vehicle.setdefault((VEHICLE, field_name), cells[1])
                elif role == VISIT and "visit" in title:
                    target.setdefault(field_name, cells[1])
                elif role == HINT and "visit" in title:
                    target.setdefault("hints", {})[field_name] = cells[1]
            if "visit" in title:
                visits.append(target)
            continue
        kind = (
            "part"
            if re.search(r"\bparts?\b", title)
            else "labour"
            if re.search(r"\blabou?r\b", title)
            else None
        )
        if kind is None or not visits or not body:
            continue
        header = [normalise_header(c) for c in body[0]]
        for r in body[1:]:
            named = dict(zip(header, r, strict=False))
            description = (
                named.get("description") or named.get("part description") or named.get("labour description")
            )
            if not description or role_of(description):  # a row of column names, not a line
                continue
            quantity = number(named.get("qty") or named.get("quantity"))
            if kind == "part":
                line = {"line_type": "part", "part_number": named.get("part number") or None,
                        "part_description": description, "part_quantity": quantity}  # fmt: skip
            else:
                line = {"line_type": "labour", "operation_code": named.get("labour code") or None,
                        "operation_description": description}  # fmt: skip
            visits[-1]["lines"].append(line)
    visits = [v for v in visits if any(v.get(k) for k in VISIT_KEYS)]
    return (visits, vehicle) if visits else None


def read_sheets(
    sheets: Sequence[dict[str, Any]],
    profiles: Sequence[FormatProfile] | None = None,
    brand: str | None = None,
) -> TableReading:
    """Read every qualifying sheet (``{"name", "rows"}`` as ``documents.extract`` returns them).

    ``profiles`` are the formats to detect (default: the packaged ones; the tool adds the tenant's drafts).
    ``brand`` is the caller's brand hint for T3; without it, each sheet's VIN gives one when it can.
    """
    brand = (brand or "").strip() or None
    profiles = load_profiles() if profiles is None else profiles
    by_id = {p.id: p for p in profiles}
    reading = TableReading()
    all_rows: list[dict[tuple[str | None, str], str | None]] = []
    visits: list[dict[str, Any]] = []
    extras: dict[str, str] = {}
    notes: Counter[str] = Counter()
    brands: Counter[str] = Counter()  # T11: trusted profile brand -> visits read with it
    for n, sheet in enumerate(sheets, 1):
        rows = [list(r) for r in sheet.get("rows") or []]
        name = str(sheet.get("name") or f"sheet {n}")
        found = find_header(rows)
        if found.row is None and (blocked := read_blocks(rows)) is not None:
            block_visits, vehicle_row = blocked
            visits.extend(block_visits)
            all_rows.append(vehicle_row)
            kinds = Counter(str(line.get("line_type")) for v in block_visits for line in v["lines"])
            reading.visit_reads.append(
                {
                    "sheet": name,
                    "layout": "blocks",
                    "visits": len(block_visits),
                    "keys": {"block": len(block_visits)},
                    "lines": {k: kinds[k] for k in ("labour", "part", "other")},
                }
            )
            notes["Each visit is a block of label/value rows with its own parts and labour tables."] += 1
            continue
        if found.row is None:
            reading.skipped.append({"sheet": name, "reason": found.reason or "no header row"})
            continue
        header = rows[found.row]
        # T3: which known export format the header belongs to (None = unknown, read with columns.py).
        # The brand hint is the caller's, else the make the sheet's VINs name.
        from_vin = None if brand else vin_brand(header, rows[found.row + 1 :])
        hint, hint_source = (brand, "input") if brand else (from_vin, "vin") if from_vin else (None, None)
        match = detect_format(header, profiles, hint)
        profile = by_id.get(match.profile) if match.profile else None
        columns = _columns(header, profile)
        below = rows[found.row + 1 :]
        # Another table further down the sheet (Ford: a parts list with its own header and no RO column)
        # is not this table's visits: the rows from its header on are left out. Only when no visit row
        # follows it: a lines sub-header under each visit must not cut off the visits after it.
        end = next(
            (
                i
                for i, r in enumerate(below)
                if not _is_header_again(r, header)
                and len(names := _known_fields(r)) >= MIN_MAPPED
                and not names & VISIT_KEYS
                and not any(_visit_row(header, later) for later in below[i + 1 :])
            ),
            len(below),
        )
        if end < len(below):
            first = found.row + end + 2  # 1-based sheet row of the other table's header
            notes[f"Sheet {name}: rows {first}-{len(rows)} are another table (no RO column), not read."] += 1
        below = below[:end]
        data_rows = [r for r in below if not _is_header_again(r, header)]
        body = [_row_values(r, columns) for r in data_rows]
        body = [
            r
            for r in body
            if any(v is not None for (role, _), v in r.items() if role not in (None, IGNORE))
            and not _totals_row(r)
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
                # T6: data rows kept, and rows dropped because no known column holds a value in them.
                "kept": len(body),
                "dropped": len(data_rows) - len(body),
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
                "hint": hint,
                "hint_source": hint_source,
                "hint_matched": match.hint_matched,
                "hinted": match.hinted,
            }
        )
        # T4 runs for an unknown format, and for one the brand hint let through under MATCH_THRESHOLD: such
        # a profile's signature is unchecked (rough), so its unknown columns go to the model, not to extras.
        weak = profile is not None and bool(match.hint_matched) and match.score < MATCH_THRESHOLD
        if (profile is None or weak) and (request := _unmapped(name, header, columns, body)) is not None:
            # T4 context: the hinted brand's profile when there is one, else the closest profile.
            request["closest"] = match.hinted or (match.candidates[0] if match.candidates else None)
            request["brand"] = match.hinted["brand"] if match.hinted else hint
            request["reason"] = "weak_match" if weak else "unknown_format"
            reading.unmapped.append(request)
        reading.sheets.append(name)
        reading.rows += len(body)
        reading.mapped.update({c.header: c.name for c in columns if c.role not in (None, IGNORE)})
        # T7: group rows into visits and choose the layout.
        groups, keys, continued = _group(body)
        per_line = any(len(g) > 1 for g in groups.values()) or any(
            c.role == LINE and c.name in ("line_type", "description", "amount") for c in columns
        )
        stats: Counter[str] = Counter()
        line_fields, line_tax = _per_line_columns(list(groups.values())) if per_line else (set(), False)
        built = [
            _build_visit(group, per_line, notes, stats, line_fields, line_tax) for group in groups.values()
        ]
        # T10: the workshop's own words -> contract values, with the chosen profile's value maps.
        values = (
            _apply_value_maps(profile, columns, list(groups.values()), built, notes)
            if profile is not None and profile.value_maps
            else {"values_mapped": {}, "values_left": 0, "values_unmapped": {}}
        )
        # T11: the profile's brand may name the make, unless the hint disagreed with the export or the
        # brand is not one make ("Unknown" draft, "Nissan & Datsun").
        if profile is not None and match.hint_matched is not False and profile.make:
            brands[profile.make] += len(built)
        visits.extend(built)
        kinds = Counter(str(line.get("line_type")) for v in built for line in v["lines"])
        reading.visit_reads.append(
            {
                "sheet": name,
                "layout": "line_per_row" if per_line else "visit_per_row",  # T7
                "visits": len(built),
                "keys": dict(keys),  # T7: visits per key used (ro, invoice, date_km, row)
                "continued": continued,  # T7: rows joined to the visit above them
                "lines": {k: kinds[k] for k in ("labour", "part", "other")},  # T8
                "codes_unattached": stats["codes_unattached"],  # T8: visits whose codes were not attached
                "tax_added": stats["tax_added"],  # T9
                "tax_from_lines": stats["tax_from_lines"],  # T9
                "summed": sorted(k.split(":", 1)[1] for k in stats if k.startswith("summed:")),  # T8/T9
                **values,  # T10
            }
        )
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
    brand = brands.most_common(1)[0][0] if brands else None
    vehicle, reading.vehicle_read = _vehicle(all_rows, notes, brand)
    reading.vehicle_read["profile_brand"] = brand
    reading.extraction = {
        "document_type": "service history export",
        "vehicle": vehicle,
        "service_visits": visits,
        "extras": [{"name": name, "value": value} for name, value in extras.items()],
    }
    reading.notes = [f"{text} ({count} visits)" if count > 1 else text for text, count in notes.items()]
    return reading
