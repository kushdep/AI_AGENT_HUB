"""Step D5a: a PDF's tables read by the spreadsheet code (T2-T11), without the model.

Most dealer PDFs are DMS history reports: a spreadsheet printed to PDF. ``doc.parse`` keeps Docling's
tables cell by cell (``docling.tables_as_rows``: rows of cell texts plus each column's position). Here
they are made into sheets and read by ``table.read_sheets``, the code that reads Excel exports:

1. **Join** (``sheets``): a table with a header row starts a sheet, or continues an earlier sheet with the
   same header (MG prints its header on every page). A table with no header continues the previous sheet;
   its cells are lined up with the sheet's columns by position, because Docling splits the columns of
   each page differently (Renault: 20 columns on page 1, 16-19 after).
2. **Rows** (``tidy``): a visit row names the visit and its date or km reads; sub-blocks printed inside the
   table (Volvo's "Billing Remarks") and rows Docling ran into the wrong columns are left out. A row with no
   visit key but with line cells continues the visit above (MG lines after a page break).
3. **Stacked lines**: some reports print all of a visit's lines inside one row ("L L L P P P P", quantity
   "1 1 1 1 1 1 1"). Docling gives one string per cell, so those lines cannot be told apart: the visits'
   own fields are still read, their lines are not.
4. **Merge**: records with the same RO (or invoice) number become one visit (summary table + detail rows).

``read`` decides how the document goes on (``TableRead.path``):

- ``table``: visits with lines, and at least as many as the split expects: read by code only;
- ``cells``: visits found, but no lines (summary table, stacked lines): their RO, dates, km and totals
  (``FACT_FIELDS``) replace what the model reads; the model reads the lines;
- ``model``: no service-history table: the model reads the document as before.
"""

from __future__ import annotations

import re
from collections.abc import Sequence
from dataclasses import dataclass, field
from typing import Any

from agent_hub.workflows.library.vehicle_service_history.columns import (
    LINE,
    VISIT,
    normalise_header,
    role_of,
)
from agent_hub.workflows.library.vehicle_service_history.formats import FormatProfile
from agent_hub.workflows.library.vehicle_service_history.normalise import parse_date
from agent_hub.workflows.library.vehicle_service_history.table import find_header, number, read_sheets

Path = str  # "table" | "cells" | "model"

# The visit fields taken from a table when the model still reads the lines (path "cells").
FACT_FIELDS = (
    "repair_order_number",
    "invoice_number",
    "service_date",
    "delivery_date",
    "odometer_reading",
    "dealer_name",
    "total_parts_amount",
    "total_labor_amount",
    "total_invoice_amount",
)
_SHORT_TOKENS = re.compile(r"^(?:\S{1,3} ){2,}\S{1,3}$")  # "L L L P", "1 1 1 1"
_KM = re.compile(r"\d[\d,]*(?:\.\d+)?")
_IDENTITY = ("repair_order_number", "invoice_number", "service_date", "odometer_reading")


@dataclass
class TableRead:
    path: Path
    extraction: dict[str, Any] | None = None  # path "table": the document's visits and lines
    facts: list[dict[str, Any]] = field(default_factory=list)  # path "cells": per visit, FACT_FIELDS
    sheets: int = 0
    tables: int = 0
    visits: int = 0
    lines: int = 0
    stacked: bool = False
    reason: str = ""


# --- 1. tables -> sheets ------------------------------------------------------------------------------
def _header_key(row: Sequence[str]) -> list[str]:
    return [normalise_header(c) for c in row if normalise_header(c)]


def _overlap(a: Sequence[float], b: Sequence[float]) -> float:
    return min(a[1], b[1]) - max(a[0], b[0]) if len(a) == 2 and len(b) == 2 else 0.0


def _line_up(
    row: Sequence[str], columns: Sequence[Sequence[float]], target: Sequence[Sequence[float]]
) -> list[str]:
    """``row``'s cells moved to the ``target`` column each overlaps most (cells sharing one are joined)."""
    out = [""] * len(target)
    for i, cell in enumerate(row):
        if not cell:
            continue
        span = columns[i] if i < len(columns) else []
        scores = [_overlap(span, t) for t in target]
        j = max(range(len(target)), key=scores.__getitem__) if target and max(scores, default=0) > 0 else i
        if j < len(out):
            out[j] = f"{out[j]} {cell}".strip()
    return out


def sheets(tables: Sequence[dict[str, Any]]) -> list[dict[str, Any]]:
    """Docling tables (``docling.tables_as_rows``) joined into sheets ``{"name", "rows", "columns"}``."""
    out: list[dict[str, Any]] = []
    for table in tables:
        rows = [[str(c or "") for c in r] for r in table.get("rows") or []]
        columns = table.get("columns") or []
        if not rows:
            continue
        found = find_header(rows)
        if found.row is not None:
            key = _header_key(rows[found.row])
            same = next((s for s in out if s["key"] == key), None)
            if same is not None:
                same["rows"].extend(_line_up(r, columns, same["columns"]) for r in rows[found.row + 1 :])
                same["name"] += f"+{table.get('name')}"
                continue
            out.append(
                {"name": str(table.get("name")), "key": key, "columns": columns, "rows": rows[found.row :]}
            )
        elif out:
            last = out[-1]
            last["rows"].extend(_line_up(r, columns, last["columns"]) for r in rows)
            last["name"] += f"+{table.get('name')}"
        elif guessed := guess_header(rows):
            out.append(
                {"name": str(table.get("name")), "key": guessed, "columns": columns, "rows": [guessed, *rows]}
            )
        else:
            out.append({"name": str(table.get("name")), "key": [], "columns": columns, "rows": rows})
    return [{"name": s["name"], "rows": s["rows"], "columns": s["columns"]} for s in out]


_VIN_CELL = re.compile(r"[A-HJ-NPR-Z0-9]{17}")
_REG_CELL = re.compile(r"[A-Z]{2}\s?\d{1,2}\s?[A-Z]{0,3}\s?\d{3,4}")
_KM_CELL = re.compile(r"\d{1,3}(?:,\d{2,3})+|\d{1,7}")


def guess_header(rows: Sequence[Sequence[str]], share: float = 0.6) -> list[str] | None:
    """B5 (accuracy-speed plan R8): a header for a table printed without one (Hyundai.docx: "1 | E1401 |
    Dealer | R202200029 | 03/01/2022 | MALAM51BLEM551871 | 35,102 | Paid Service | WB02AF1382"), named from
    what most of each column's cells read as: VIN, registration, date, RO number, km. None unless it finds
    an RO number and a date column."""
    body = [list(r) for r in rows if any(str(c).strip() for c in r)]
    width = max((len(r) for r in body), default=0)
    if len(body) < 2 or width < 3:
        return None

    def most(col: int, test: Any) -> bool:
        cells = [str(r[col]).strip() for r in body if col < len(r) and str(r[col]).strip()]
        return len(cells) >= share * len(body) and sum(1 for c in cells if test(c)) >= share * len(cells)

    header = [""] * width
    dates: list[int] = []
    ids: list[tuple[float, int]] = []
    for col in range(width):
        cells = [str(r[col]).strip() for r in body if col < len(r) and str(r[col]).strip()]
        if most(col, lambda c: bool(_VIN_CELL.fullmatch(c))):
            header[col] = "VIN"
        elif most(col, lambda c: bool(_REG_CELL.fullmatch(c.upper()))):
            header[col] = "Registration Number"
        elif most(col, lambda c: parse_date(c) is not None and not c.isdigit()):
            dates.append(col)
        elif most(col, lambda c: len(c) >= 6 and _id_like(c) and bool(re.search(r"[A-Za-z]", c))):
            ids.append((sum(map(len, cells)) / len(cells), col))
        elif most(col, lambda c: bool(_KM_CELL.fullmatch(c))) and not _counts_rows(cells):
            header[col] = header[col] or "Odometer"
    if not dates or not ids:
        return None
    header[max(ids)[1]] = "RO Number"  # the longest ids (a dealer code "E1401" is shorter)
    for col, name in zip(dates, ("Service Date", "Delivery Date"), strict=False):
        header[col] = name
    kms = [i for i, h in enumerate(header) if h == "Odometer"]
    for col in kms[1:]:  # one km column: the first
        header[col] = ""
    return header


def _counts_rows(cells: Sequence[str]) -> bool:
    """A serial-number column (1, 2, 3 ...)."""
    numbers = [int(c) for c in cells if c.isdigit()]
    return len(numbers) == len(cells) and numbers == list(range(numbers[0], numbers[0] + len(numbers)))


# --- 2-3. rows ------------------------------------------------------------------------------------------
def _roles(header: Sequence[str]) -> list[tuple[str, str] | None]:
    return [role_of(c) if c else None for c in header]


def _reads(roles: Sequence[tuple[str, str] | None], row: Sequence[str], names: tuple[str, ...]) -> bool:
    for i, role in enumerate(roles):
        if not role or role[0] != VISIT or role[1] not in names or i >= len(row) or not row[i]:
            continue
        if role[1].endswith("_date") and parse_date(row[i]) is not None:
            return True
        if role[1] == "odometer_reading" and number(row[i]) is not None:
            return True
    return False


def tidy(rows: list[list[str]]) -> tuple[list[list[str]], bool]:
    """A sheet's rows, keeping visit rows and the line rows under them, and whether its lines are stacked
    inside cells.

    A **visit row** names the visit (RO or invoice number) and its date or km reads as one: Volvo's
    "Billing Remarks" and parts sub-rows, and rows Docling ran into the wrong columns, do not. A row with
    no visit key but with line cells continues the visit above: its visit cells are copied from it (MG lines
    after a page break). Anything else is left out.
    """
    found = find_header(rows)
    if found.row is None:
        return rows, False
    roles = _roles(rows[found.row])
    keys = [
        i
        for i, r in enumerate(roles)
        if r and r[0] == VISIT and r[1] in ("repair_order_number", "invoice_number")
    ]
    checks = ("service_date", "delivery_date", "odometer_reading")
    checked = any(r and r[0] == VISIT and r[1] in checks for r in roles)
    visit_cols = {i for i, r in enumerate(roles) if r and r[0] == VISIT}
    line_cols = [i for i, r in enumerate(roles) if r and r[0] == LINE]
    stack_cols = [
        i for i, r in enumerate(roles) if r and r[1] in ("line_type", "part_quantity", "labor_hours")
    ]
    out = rows[: found.row + 1]
    stacked = False
    previous: list[str] | None = None
    for row in rows[found.row + 1 :]:
        cells = [c.strip() for c in row]
        has = lambda i, cells=cells: i < len(cells) and bool(cells[i])  # noqa: E731
        if any(has(i) for i in keys) or (not keys and _reads(roles, cells, checks)):
            if checked and not _reads(roles, cells, checks):
                continue
            stacked |= any(_SHORT_TOKENS.fullmatch(cells[i]) for i in stack_cols if has(i))
            out.append(cells)
            previous = cells
        elif previous is not None and any(has(i) for i in line_cols):
            out.append(
                [
                    previous[i] if i in visit_cols and i < len(previous) and not c else c
                    for i, c in enumerate(cells)
                ]
            )
    return out, stacked


# --- 4. merge -----------------------------------------------------------------------------------------
def _key(visit: dict[str, Any]) -> str | None:
    for name in ("repair_order_number", "invoice_number"):
        if value := visit.get(name):
            return f"{name}:{re.sub(r'\W', '', str(value)).upper()}"
    return None


def merge(visits: Sequence[dict[str, Any]]) -> list[dict[str, Any]]:
    """Records of one visit (same RO or invoice number) joined: values filled in, lines added."""
    out: list[dict[str, Any]] = []
    by_key: dict[str, dict[str, Any]] = {}
    for visit in visits:
        key = _key(visit)
        if key is None or key not in by_key:
            out.append(dict(visit))
            if key is not None:
                by_key[key] = out[-1]
            continue
        into = by_key[key]
        into["lines"] = [*(into.get("lines") or []), *(visit.get("lines") or [])]
        for name, value in visit.items():
            if name != "lines" and into.get(name) in (None, "", [], {}) and value not in (None, "", [], {}):
                into[name] = value
    return out


def _id_like(value: Any) -> bool:
    """An RO or invoice number, possibly wrapped in its cell ("RODL8 B26000 627"), not a sentence that
    Docling ran into the column ("system 4 wheels bleeding ... F00643E20240411")."""
    tokens = str(value or "").split()
    joined = "".join(tokens)
    return 0 < len(tokens) <= 3 and len(joined) <= 25 and sum(ch.isdigit() for ch in joined) >= 3


def _checked(visit: dict[str, Any]) -> dict[str, Any]:
    """The visit with identity values that do not read as their kind left out: then a visit needs two of
    RO / invoice number, date and km (TATA prints no RO in its table, only date and km)."""
    out = dict(visit)
    for name in ("repair_order_number", "invoice_number"):
        if out.get(name) and not _id_like(out[name]):
            out[name] = None
    if out.get("service_date") and parse_date(out["service_date"]) is None:
        out["service_date"] = None
    if out.get("odometer_reading"):
        # Nissan's km cell runs into the next column ("2630 1FI", "1FS"): only a leading plain number is km.
        head = str(out["odometer_reading"]).split()[0]
        km = number(head) if _KM.fullmatch(head) else None
        out["odometer_reading"] = head if km is not None and km > 0 else None
    return out


# --- decide -------------------------------------------------------------------------------------------
def read(
    tables: Sequence[dict[str, Any]],
    profiles: Sequence[FormatProfile] | None = None,
    brand: str | None = None,
    expected: Sequence[str] = (),
) -> TableRead:
    """Step D5a for one document: its Docling tables read by code, and the path the document takes."""
    joined = sheets(tables)
    tidied = [(s, *tidy(s["rows"])) for s in joined]
    stacked = any(st for _, _, st in tidied)
    reading = read_sheets([{"name": s["name"], "rows": rows} for s, rows, _ in tidied], profiles, brand)
    extraction = reading.extraction or {}
    visits = merge([v for v in extraction.get("service_visits") or [] if isinstance(v, dict)])
    visits = [v for v in (_checked(v) for v in visits) if sum(1 for name in _IDENTITY if v.get(name)) >= 2]
    lines = sum(len(v.get("lines") or []) for v in visits)
    out = TableRead(
        "model", sheets=len(joined), tables=len(tables), visits=len(visits), lines=lines, stacked=stacked
    )
    if not visits:
        out.reason = "no service-history table" if not reading.skipped else reading.skipped[0]["reason"]
        return out
    have = {re.sub(r"\W", "", str(v.get("repair_order_number") or "")).upper() for v in visits}
    covered = all(re.sub(r"\W", "", k).upper() in have for k in expected)
    if not stacked and all(v.get("lines") for v in visits) and covered and len(visits) >= len(expected):
        out.path = "table"
        out.extraction = {**extraction, "service_visits": visits}
        return out
    out.path = "cells"
    out.facts = [{k: v[k] for k in FACT_FIELDS if v.get(k) not in (None, "")} for v in visits]
    out.reason = (
        "lines are stacked inside cells"
        if stacked
        else "some visits have no lines"
        if not all(v.get("lines") for v in visits)
        else "the table misses visits the document lists"
    )
    return out
