"""Step E2: are the data dictionary's Tier 1 (core) fields there? One check for every path.

The Tier 1 list is ``canonical.yaml``'s, not a list here: every Tier 1 field the contract carries is checked
on the record it belongs to (vehicle, visit or line). Four rules keep it to real gaps:

1. **one of** (``ONE_OF``): the VIN or the registration number; the repair-order or the invoice number;
2. **only where it applies** (``LINE_TYPES``): part fields on part lines, the operation on labour lines;
3. **filled later**: service and settlement type come from the classify stage, so E2 runs after it (in
   ``assemble``, on the merged visits);
4. **what the export format carries**: a field missing from *every* record of a document is one item for
   that document, not one per record. When the document's format profile (step T3) carries the field, it is
   a warning ("the audi_dms_v1 export format carries next_service_due_date, but ..."); when the profile does
   not carry it, nothing is wrong with the file (counted for the monitor only); with no known profile (a PDF,
   an unknown or drafted format) it is a warning.

``CORE`` fields keep their per-record warning (each visit without a service date is named). A field missing
from only some records of a document is one warning naming how many and the first record.

TO RECONSIDER: severities (only a vehicle without VIN and registration is an error); a T4 draft counts as "no
known profile"; whether a Tier 1 field missing everywhere should go to step E8 (only where a model could find
it: a document, not a spreadsheet without the column).
"""

from __future__ import annotations

from collections import Counter
from collections.abc import Mapping, Sequence
from dataclasses import dataclass, field
from functools import lru_cache
from typing import Any, Literal, Protocol

from pydantic import BaseModel

from agent_hub.workflows.library.vehicle_service_history.canonical import load_canonical
from agent_hub.workflows.library.vehicle_service_history.formats import FormatProfile, load_profiles
from agent_hub.workflows.library.vehicle_service_history.models import (
    ServiceLine,
    ServiceVisit,
    Source,
    Vehicle,
)

Section = Literal["vehicle", "visit", "line"]
MODELS: dict[Section, type[BaseModel]] = {"vehicle": Vehicle, "visit": ServiceVisit, "line": ServiceLine}
ONE_OF: dict[Section, tuple[tuple[str, ...], ...]] = {
    "vehicle": (("vin", "registration_number"),),
    "visit": (("repair_order_number", "invoice_number"),),
}
# Checked on every record, as the assembler always did.
CORE: dict[Section, tuple[str, ...]] = {
    "vehicle": ("make", "model"),
    "visit": ("service_date", "odometer_reading", "total_invoice_amount"),
    "line": (),
}
LINE_TYPES: dict[str, tuple[str, ...]] = {
    "part_number": ("part",),
    "part_description": ("part",),
    "part_quantity": ("part",),
    "operation_description": ("labour",),
}
CLASSIFIED = ("service_type", "settlement_type")  # from the classify stage, not the export
PLURAL = {"vehicle": "vehicle", "visit": "visits", "line": "lines"}


class Review(Protocol):
    def add(
        self, severity: Any, code: str, path: str, message: str, source: Sequence[Source] = ()
    ) -> None: ...


@dataclass
class E2Stats:
    """What step E2 found, for the monitor."""

    tier1_missing: Counter[str] = field(default_factory=Counter)  # "visit.next_service_due_date" -> records
    required_missing: Counter[str] = field(default_factory=Counter)  # core and one-of gaps -> records
    format_absent: dict[str, list[str]] = field(default_factory=dict)  # document -> fields its format carries
    not_in_format: dict[str, list[str]] = field(default_factory=dict)  # document -> fields its format lacks


@lru_cache(maxsize=4)
def tier1(section: Section) -> tuple[str, ...]:
    """The Tier 1 fields of ``canonical.yaml`` that the contract carries on ``section``'s records."""
    names = MODELS[section].model_fields
    return tuple(f.name for f in load_canonical().tier(1) if f.name in names)


def _grouped(section: Section) -> set[str]:
    return {name for group in ONE_OF.get(section, ()) for name in group}


def _carried(profiles: Sequence[FormatProfile], section: Section, name: str) -> bool | None:
    """Whether the document's format carries the field; None when no known profile was matched."""
    if not profiles:
        return None
    return any((section, name) in set(p.column_map.values()) for p in profiles)


def _record_checks(
    section: Section, path: str, record: Any, source: list[Source], review: Review, stats: E2Stats
) -> None:
    for group in ONE_OF.get(section, ()):
        if all(getattr(record, name) is None for name in group):
            stats.required_missing[f"{section}.{group[0]}"] += 1
            if section == "vehicle":
                review.add(
                    "error",
                    "MISSING_FIELD",
                    "vehicle",
                    "Neither the VIN nor the registration number was found.",
                )
            else:
                review.add(
                    "warning",
                    "MISSING_FIELD",
                    f"{path}.{group[0]}",
                    "Neither a repair-order nor an invoice number was found.",
                    source,
                )
    for name in CORE[section]:
        if getattr(record, name) is None:
            stats.required_missing[f"{section}.{name}"] += 1
            message = f"Vehicle {name} was not found." if section == "vehicle" else f"{name} was not found."
            review.add("warning", "MISSING_FIELD", f"{path}.{name}", message, source)


def check_required(
    vehicle: Vehicle,
    visits: Sequence[ServiceVisit],
    review: Review,
    *,
    formats: Mapping[str, Sequence[str]] | None = None,
    documents: Sequence[str] = (),
    stats: E2Stats | None = None,
) -> E2Stats:
    """Step E2 on the assembled history. ``formats``: document -> profile ids it was read with (T3)."""
    stats = stats if stats is not None else E2Stats()
    known = {p.id: p for p in load_profiles()}
    profiles = {doc: [known[i] for i in ids if i in known] for doc, ids in (formats or {}).items()}
    index = {name: i for i, name in reversed(list(enumerate(documents)))}

    _record_checks("vehicle", "vehicle", vehicle, list(vehicle.source), review, stats)
    records: dict[Section, list[tuple[str, Any, str | None, list[Source]]]] = {"visit": [], "line": []}
    for i, visit in enumerate(visits):
        path = f"service_visits[{i}]"
        _record_checks("visit", path, visit, list(visit.source), review, stats)
        document = visit.source[0].document if visit.source else None
        records["visit"].append((path, visit, document, list(visit.source)))
        for j, line in enumerate(visit.lines):
            records["line"].append((f"{path}.lines[{j}]", line, line.source.document, [line.source]))

    # The vehicle's other Tier 1 fields: the vehicle is one record over all documents.
    vehicle_docs = list(dict.fromkeys(s.document for s in vehicle.source)) or list(documents)
    for name in tier1("vehicle"):
        if name in CORE["vehicle"] or name in _grouped("vehicle") or getattr(vehicle, name) is not None:
            continue
        stats.tier1_missing[f"vehicle.{name}"] += 1
        carried = [_carried(profiles.get(doc, []), "vehicle", name) for doc in vehicle_docs]
        if True in carried:
            for doc, says in zip(vehicle_docs, carried, strict=True):
                if says:
                    stats.format_absent.setdefault(doc, []).append(f"vehicle.{name}")
            review.add(
                "warning",
                "FORMAT_FIELD_ABSENT",
                f"vehicle.{name}",
                f"The export format carries the vehicle's {name}, but it was not found.",
                list(vehicle.source),
            )
        elif None in carried or not carried:
            review.add("warning", "MISSING_FIELD", f"vehicle.{name}", f"Vehicle {name} was not found.")
        else:
            for doc in vehicle_docs:
                stats.not_in_format.setdefault(doc, []).append(f"vehicle.{name}")

    sections: tuple[Section, ...] = ("visit", "line")
    for section in sections:
        for name in tier1(section):
            if name in CORE[section] or name in _grouped(section):
                continue
            by_doc: dict[str | None, tuple[int, list[tuple[str, list[Source]]]]] = {}
            for path, record, document, source in records[section]:
                if section == "line" and name in LINE_TYPES and record.line_type not in LINE_TYPES[name]:
                    continue
                count, missing = by_doc.get(document, (0, []))
                if getattr(record, name) is None:
                    missing.append((path, source))
                by_doc[document] = (count + 1, missing)
            for document, (count, missing) in by_doc.items():
                if missing:
                    _report_gap(section, name, document, count, missing, profiles, index, review, stats)
    return stats


def _report_gap(
    section: Section,
    name: str,
    document: str | None,
    count: int,
    missing: list[tuple[str, list[Source]]],
    profiles: Mapping[str, list[FormatProfile]],
    index: Mapping[str, int],
    review: Review,
    stats: E2Stats,
) -> None:
    stats.tier1_missing[f"{section}.{name}"] += len(missing)
    doc = document or "the documents"
    what = PLURAL[section]
    if section == "line" and name in LINE_TYPES:
        what = f"{LINE_TYPES[name][0]} lines"
    first_path, first_source = missing[0]
    first_path = f"{first_path}.{name}"
    if len(missing) < count:
        review.add(
            "warning",
            "MISSING_FIELD",
            first_path,
            f"{doc}: {name} is missing in {len(missing)} of {count} {what} (first: {first_path}).",
            first_source,
        )
        return
    carried = None if name in CLASSIFIED else _carried(profiles.get(document or "", []), section, name)
    if carried is False:
        stats.not_in_format.setdefault(doc, []).append(f"{section}.{name}")
        return
    path = first_path if count == 1 else f"documents[{index.get(doc, 0)}].{PLURAL[section]}.{name}"
    if carried:
        ids = ", ".join(p.id for p in profiles.get(doc, []))
        stats.format_absent.setdefault(doc, []).append(f"{section}.{name}")
        message = f"{doc}: the {ids} export format carries {name}, but none of its {count} {what} has it."
        review.add("warning", "FORMAT_FIELD_ABSENT", path, message, first_source)
        return
    suffix = " (not classified)" if name in CLASSIFIED else ""
    message = f"{doc}: none of its {count} {what} has {name}{suffix}."
    if count == 1:
        message = f"{name} was not found{suffix}."
    review.add("warning", "MISSING_FIELD", path, message, first_source)
