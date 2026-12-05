"""Step E1: one normaliser for every path (spreadsheet, document, model), driven by each field's type.

A field's **kind** is found, not listed: the contract model's annotation says integer or number; for text
fields the canonical dictionary's ``data_type`` says date or enum (its ``rules`` give the allowed values);
a name ending in ``_date`` is a date; ``vin`` and ``registration_number`` have their own shape, and the
repair-order and invoice numbers are identifiers; anything else is text. Adding a field to the contract or to
``canonical.yaml`` needs no change here.

Each value gets a **status**: ``ok`` (read), ``missing`` (empty or a placeholder such as "-" / "N/A") or
``invalid`` (something is there but it does not read as its kind; the raw value is kept for the review item
and for step E8).

- numbers: ``table.number`` (step T6), so both paths read "Rs. 1,080/-", "12,345 km" and "(500)" = -500 alike;
- dates: ``YYYY-MM-DD`` from ISO (with or without a time), day-month-year with any of ``/ - .`` and a 2- or
  4-digit year, month names ("29-Apr-2014", "Apr 29, 2014"), ``YYYYMMDD`` and Excel serial numbers. The
  **day/month order is decided per document** (``date_order``): month-first only when some date can only be
  month-first (04/29/2014) and none can only be day-first; otherwise day-first, as Indian exports write it;
- enums: compared case- and punctuation-insensitively with the allowed values, plus ``ENUM_ALIASES``;
- identifiers (RO, invoice number): a printed report wraps a long number inside its cell, so the PDF gives
  "RODL8 B26000 627"; the pieces are joined, and a date or time glued on from the next cell is dropped.
  A date whose year was wrapped the same way ("14/06/20 25 09:20") is joined back to 14/06/2025, and a
  date followed by other text ("04/03/2020 KIFS Motors") reads as its date.

TO RECONSIDER: text length limits (``VARCHAR n``) are not checked; a mixed-order document is read day-first.
"""

from __future__ import annotations

import re
from collections import Counter
from dataclasses import dataclass, field
from datetime import date, timedelta
from functools import lru_cache
from typing import Any, Literal, get_args

from pydantic import BaseModel

from agent_hub.workflows.library.vehicle_service_history.canonical import load_canonical
from agent_hub.workflows.library.vehicle_service_history.columns import normalise_header
from agent_hub.workflows.library.vehicle_service_history.table import clean, number
from agent_hub.workflows.library.vehicle_service_history.taxonomy import BILLING_TYPES, SERVICE_TYPES

Kind = Literal["text", "date", "number", "integer", "enum", "vin", "registration", "identifier"]
Status = Literal["ok", "missing", "invalid"]
Order = Literal["dmy", "mdy"]

SPECIAL: dict[str, Kind] = {
    "vin": "vin",
    "registration_number": "registration",
    "repair_order_number": "identifier",
    "invoice_number": "identifier",
}
# The report template's lists win over the canonical dictionary's own enums for these (see ``taxonomy``).
TEMPLATE_ENUMS: dict[str, tuple[str, ...]] = {"service_type": SERVICE_TYPES, "settlement_type": BILLING_TYPES}
# Other words exports use for an allowed enum value (normalised as headers are).
ENUM_ALIASES: dict[str, dict[str, str]] = {
    "fuel_type": {
        "gasoline": "PETROL",
        "gas": "PETROL",
        "petrol cng": "CNG",
        "cng petrol": "CNG",
        "bi fuel": "CNG",
        "ev": "BEV",
        "electric": "BEV",
        "battery electric": "BEV",
        "hev": "HYBRID",
        "strong hybrid": "HYBRID",
        "plug in hybrid": "PHEV",
    }
}
MONTHS = {
    name: n
    for n, names in enumerate(
        (
            ("jan", "january"),
            ("feb", "february"),
            ("mar", "march"),
            ("apr", "april"),
            ("may",),
            ("jun", "june"),
            ("jul", "july"),
            ("aug", "august"),
            ("sep", "sept", "september"),
            ("oct", "october"),
            ("nov", "november"),
            ("dec", "december"),
        ),
        1,
    )
    for name in names
}
_TIME = r"(?:[ T,]+\d{1,2}:\d{2}(?::\d{2}(?:\.\d+)?)?\s*(?:[ap]\.?m\.?)?(?:z|[+-]\d{2}:?\d{2})?)?"
_ISO = re.compile(r"(\d{4})[-/.](\d{1,2})[-/.](\d{1,2})" + _TIME, re.I)
_NUMERIC = re.compile(r"(\d{1,2})[-/.](\d{1,2})[-/.](\d{4}|\d{2})" + _TIME, re.I)
_DAY_NAME = re.compile(r"(\d{1,2})(?:st|nd|rd|th)?[-/. ]+([a-z]{3,9})\.?[-/., ]+(\d{4}|\d{2})" + _TIME, re.I)
_NAME_DAY = re.compile(r"([a-z]{3,9})\.?[-/. ]+(\d{1,2})(?:st|nd|rd|th)?,?[-/. ]+(\d{4})" + _TIME, re.I)
_COMPACT = re.compile(r"(\d{4})(\d{2})(\d{2})")
_SERIAL = re.compile(r"(\d{5})(?:\.0+)?")
EXCEL_EPOCH = date(1899, 12, 30)  # Excel's 1900 date system, leap-year bug included
SERIAL_RANGE = (32874, 73050)  # 1990-01-01 .. 2099-12-31: a bare number outside it is not a date


# --- kinds ----------------------------------------------------------------------------------------------
@dataclass(frozen=True)
class FieldKind:
    kind: Kind
    allowed: tuple[str, ...] = ()


def _allowed(rules: str) -> tuple[str, ...]:
    """The values a canonical rule lists: "Allowed: ['PETROL', 'DIESEL']; ..." -> ("PETROL", "DIESEL")."""
    found = re.search(r"allowed:\s*\[([^\]]*)\]", rules, re.I)
    if found is None:
        return ()
    return tuple(a or b for a, b in re.findall(r"'([^']+)'|\"([^\"]+)\"", found.group(1)))


@lru_cache(maxsize=256)
def kind_of(model: type[BaseModel], name: str) -> FieldKind:
    """The kind of ``model``'s field ``name``: the annotation, else the canonical data type, else the name."""
    if name in SPECIAL:
        return FieldKind(SPECIAL[name])
    if name in TEMPLATE_ENUMS:
        return FieldKind("enum", TEMPLATE_ENUMS[name])
    types = set(get_args(model.model_fields[name].annotation)) or {model.model_fields[name].annotation}
    if int in types:
        return FieldKind("integer")
    if float in types:
        return FieldKind("number")
    entry = load_canonical().field(name)
    data_type = (entry.data_type if entry else "").lower()
    if data_type.startswith("date") or name.endswith("_date"):
        return FieldKind("date")
    if data_type == "enum" and entry is not None and (allowed := _allowed(entry.rules)):
        return FieldKind("enum", allowed)
    return FieldKind("text")


# --- values ---------------------------------------------------------------------------------------------
def _year(text: str) -> int:
    year = int(text)
    return year if len(text) == 4 else 2000 + year if year < 70 else 1900 + year


def _date(year: int, month: int, day: int) -> str | None:
    try:
        return date(year, month, day).isoformat()
    except ValueError:
        return None


# "14/06/20 25 09:20": a year wrapped after its century in a printed report's narrow date column.
_WRAPPED_YEAR = re.compile(r"^(\d{1,2}[-/.]\d{1,2}[-/.])(19|20) (\d{2})(?![\d:])")
_TIME_OR_DATE = re.compile(r"\d{1,2}:\d|\d{1,2}[-/.]\d{1,2}[-/.]?|^[-/.:]")


def parse_date(value: Any, order: Order = "dmy") -> str | None:
    """``YYYY-MM-DD``, or None when ``value`` is not one date (see the module docstring)."""
    text = clean(value)
    if text is None:
        return None
    text = _WRAPPED_YEAR.sub(r"\1\2\3", text)
    head = text.split(" ", 1)[0]
    # "04/03/2020 KIFS Motors": the date and text from the next column; a date with its time reads whole.
    whole = _ISO.fullmatch(text) or _NUMERIC.fullmatch(text)
    if " " in text and not whole and (_ISO.fullmatch(head) or _NUMERIC.fullmatch(head)):
        text = head
    if found := _ISO.fullmatch(text):
        return _date(int(found[1]), int(found[2]), int(found[3]))
    if found := _NUMERIC.fullmatch(text):
        first, second = int(found[1]), int(found[2])
        day, month = (second, first) if order == "mdy" else (first, second)
        return _date(_year(found[3]), month, day)
    if (found := _DAY_NAME.fullmatch(text)) and (named := MONTHS.get(found[2].lower())):
        return _date(_year(found[3]), named, int(found[1]))
    if (found := _NAME_DAY.fullmatch(text)) and (named := MONTHS.get(found[1].lower())):
        return _date(int(found[3]), named, int(found[2]))
    if found := _COMPACT.fullmatch(text):
        return _date(int(found[1]), int(found[2]), int(found[3]))
    if (found := _SERIAL.fullmatch(text)) and SERIAL_RANGE[0] <= int(found[1]) <= SERIAL_RANGE[1]:
        return (EXCEL_EPOCH + timedelta(days=int(found[1]))).isoformat()
    return None


def identifier(text: str) -> str | None:
    """A repair-order or invoice number wrapped inside its cell, joined: "RODL8 B26000 627" ->
    "RODL8B26000627"; a date or time glued on from the next column is dropped ("00635A201900585 04/0").
    The model writes some with spaces ("SIN PDL 8B2 6000 152"). Over 25 characters, or with words after the
    first part, it is two numbers or a sentence, not one wrapped number: kept as written, or the one
    number inside it."""
    tokens = text.split()
    kept = tokens[:1] + [t for t in tokens[1:] if not _TIME_OR_DATE.search(t)]
    joined = "".join(kept)
    words = any(t.isalpha() and len(t) > 3 for t in kept[1:])  # "FREE INSPECTION": a sentence
    if len(joined) <= 25 and not words:
        return joined or None
    # A sentence around one number ("system 4 wheels bleeding ... F00643E20240411"): the number.
    numbers = [t for t in tokens if len(t) >= 8 and sum(c.isdigit() for c in t) >= 5]
    return numbers[0] if len(numbers) == 1 else " ".join(tokens)


def date_order(values: list[Any]) -> Order:
    """Month-first only when some numeric date can only be month-first and none can only be day-first."""
    day_first = month_first = False
    for value in values:
        if (text := clean(value)) and (found := _NUMERIC.fullmatch(text)):
            first, second = int(found[1]), int(found[2])
            day_first |= first > 12 >= second
            month_first |= second > 12 >= first
    return "mdy" if month_first and not day_first else "dmy"


def enum_value(value: Any, allowed: tuple[str, ...], aliases: dict[str, str] | None = None) -> str | None:
    key = normalise_header(clean(value) or "")
    if not key:
        return None
    for option in allowed:
        if normalise_header(option) == key:
            return option
    return (aliases or {}).get(key)


def normalise_value(name: str, kind: FieldKind, value: Any, order: Order = "dmy") -> tuple[Any, Status]:
    """``(value, status)`` for one field."""
    text = clean(value) if not isinstance(value, int | float) or isinstance(value, bool) else str(value)
    if text is None:
        return None, "missing"
    found: Any
    if kind.kind == "date":
        found = parse_date(text, order)
    elif kind.kind == "number":
        found = number(text)
    elif kind.kind == "integer":
        found = None if (n := number(text)) is None else round(n)
    elif kind.kind == "enum":
        found = enum_value(text, kind.allowed, ENUM_ALIASES.get(name))
    elif kind.kind == "vin":
        found = re.sub(r"[\s\-]", "", text).upper()
    elif kind.kind == "registration":
        found = re.sub(r"\s+", " ", text).upper()
    elif kind.kind == "identifier":
        found = identifier(text)
    else:
        found = text
    return found, "ok" if found is not None else "invalid"


# --- records --------------------------------------------------------------------------------------------
@dataclass
class Normalised:
    values: dict[str, Any] = field(default_factory=dict)
    status: dict[str, Status] = field(default_factory=dict)
    invalid: dict[str, Any] = field(default_factory=dict)  # field -> the raw value that did not read


@dataclass
class E1Stats:
    """What step E1 did, for the monitor."""

    ok: Counter[str] = field(default_factory=Counter)  # "visit.service_date" -> values read
    invalid: Counter[str] = field(default_factory=Counter)  # "visit.service_date" -> values that did not read
    rewritten: Counter[str] = field(default_factory=Counter)  # values whose text changed ("29/04/2014")
    date_orders: dict[str, Order] = field(default_factory=dict)  # document -> dmy / mdy

    def add(self, section: str, raw: dict[str, Any], found: Normalised) -> None:
        for name, status in found.status.items():
            if status == "ok":
                self.ok[f"{section}.{name}"] += 1
                if str(found.values[name]) != str(raw.get(name)).strip():
                    self.rewritten[f"{section}.{name}"] += 1
            elif status == "invalid":
                self.invalid[f"{section}.{name}"] += 1


def normalise(
    model: type[BaseModel], raw: dict[str, Any], fields: tuple[str, ...], order: Order = "dmy"
) -> Normalised:
    """Step E1 for one record: every one of ``fields`` normalised by its kind, with a status."""
    out = Normalised()
    for name in fields:
        value, status = normalise_value(name, kind_of(model, name), raw.get(name), order)
        out.values[name], out.status[name] = value, status
        if status == "invalid":
            out.invalid[name] = raw.get(name)
    return out


def document_dates(extraction: dict[str, Any], fields: dict[str, tuple[str, ...]]) -> list[Any]:
    """Every raw date value of one extraction (vehicle and visits), for ``date_order``."""
    found: list[Any] = []
    vehicle = extraction.get("vehicle")
    if isinstance(vehicle, dict):
        found += [vehicle.get(f) for f in fields.get("vehicle", ())]
    for visit in extraction.get("service_visits") or []:
        if isinstance(visit, dict):
            found += [visit.get(f) for f in fields.get("visit", ())]
    return [v for v in found if v is not None]
