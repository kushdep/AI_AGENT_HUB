"""Step P1: per-visit pieces of a document in the workflow, and their answers joined back per document.

``vehicle.split_visits`` (tool.py) cuts each parsed document with ``split.split_visits`` and writes every
piece to the file store. The ``vehicle`` model step reads each document's header once (``vehicle_text``) and
the ``visits`` step reads one piece per call (``note`` tells the model what the piece is). ``regroup`` then
joins the answers into one extraction per document, the shape the ``visits`` step used to answer for a whole
document, so batching, repair and assembly read documents as before.

Step D5a (``pdf_tables``): a document whose tables were read by code (``status: table``) comes in whole
(``tables``), with no pieces; for one read in part (``read_by: cells``) the table's RO, dates, km and totals
(``facts``) replace the model's for the same visit (``overlay``). Last, an RO number that is the split's
label ("Visit 5") or a value of the document's header (a Customer ID) is dropped (``_drop_false_ros``).
"""

from __future__ import annotations

import re
from collections import Counter
from collections.abc import Mapping, Sequence
from typing import Any

from agent_hub.workflows.library.vehicle_service_history.columns import role_of
from agent_hub.workflows.library.vehicle_service_history.models import ServiceVisit
from agent_hub.workflows.library.vehicle_service_history.normalise import kind_of, normalise_value
from agent_hub.workflows.library.vehicle_service_history.repair import page_texts
from agent_hub.workflows.library.vehicle_service_history.split import Piece, Split

# The vehicle call reads the header and the start of the first visit: Docling puts some formats' vehicle block
# inside the first visit's text (Mahindra, Volvo). Kept at its size before pieces grew to 16,000 characters.
VEHICLE_TEXT_CHARS = 10000
EMPTY_LINE_FIELDS = ("lines",)


def document_text(markdown: str, vision: Mapping[int, str]) -> str:
    """The parsed Markdown with the pages a vision model re-read replaced by their transcripts."""
    if not vision:
        return markdown
    pages = page_texts(markdown)
    if not pages:  # no page markers: the transcripts go after the text
        return "\n\n".join([markdown, *(f"--- page {n} ---\n{t}" for n, t in sorted(vision.items()))])
    pages.update(vision)
    return "\n\n".join(f"--- page {n} ---\n{pages[n]}" for n in sorted(pages))


def vehicle_text(split: Split) -> str:
    header = next((p.text for p in split.pieces if p.kind == "header"), "")
    # The first visit, else the first window (split_sections may put another section's windows first).
    first = next((p.text for p in split.pieces if p.kind == "visit"), "") or next(
        (p.text for p in split.pieces if p.kind == "window"), ""
    )
    text = "\n\n".join(t for t in (header, first) if t)
    return text[:VEHICLE_TEXT_CHARS]


def note(piece: Piece, document: str, visits: int, parts: int) -> str:
    """What the piece is, for the visits prompt."""
    if piece.kind == "window":
        return (
            f"This text is window {piece.n} of {document}; windows overlap. Return every service visit that "
            "starts or continues in it, each with only the lines this text shows."
        )
    key = f" Its repair order number is {piece.key}." if piece.key else ""
    if piece.part == 1:
        more = (
            f" The text continues in {parts - 1} more part(s); return the lines shown here."
            if parts > 1
            else ""
        )
        return (
            f"This text is visit {piece.n} of {visits} in {document}.{key}{more} "
            "Return it as one service visit."
        )
    return (
        f"This text continues visit {piece.n} of {visits} in {document} (part {piece.part} of {parts}).{key} "
        "Return one service visit with the labour and part lines in this text; copy its RO number, date or "
        "kilometres only if this text prints them."
    )


def _fill(into: dict[str, Any], other: Mapping[str, Any]) -> None:
    """A continuation part's answer added to the visit's first part: its lines, and the values it lacks."""
    into["lines"] = [*(into.get("lines") or []), *(other.get("lines") or [])]
    for key, value in other.items():
        if key not in EMPTY_LINE_FIELDS and into.get(key) in (None, "") and value not in (None, ""):
            into[key] = value


def _start(document: Mapping[str, Any], table: Mapping[str, Any] | None) -> dict[str, Any] | None:
    if document.get("status") == "table" and isinstance(table, Mapping):
        return {
            "document_type": table.get("document_type"),
            "vehicle": dict(table.get("vehicle") or {}),
            "service_visits": [dict(v) for v in table.get("service_visits") or [] if isinstance(v, dict)],
            "extras": list(table.get("extras") or []),
        }
    if document.get("status") in ("split", "table"):  # a table whose file is gone: an empty document
        return {"document_type": None, "vehicle": {}, "service_visits": [], "extras": []}
    return None


_FULL_VIN = re.compile(r"[A-HJ-NPR-Z0-9]{17}")


def _ids_by_code(vehicle: dict[str, Any], header: Mapping[str, Any]) -> None:
    """E1 (accuracy-speed plan R11): the VIN and registration the split step found in the text by code fill
    a VIN the model left out or cut short ("MBJUYMM1S"), and a missing registration."""
    vin = re.sub(r"\W", "", str(vehicle.get("vin") or "")).upper()
    if header.get("vin") and not _FULL_VIN.fullmatch(vin):
        vehicle["vin"] = header["vin"]
    if header.get("registration_number") and not vehicle.get("registration_number"):
        vehicle["registration_number"] = header["registration_number"]


def regroup(
    split: Mapping[str, Any],
    vehicles: Sequence[Any],
    visits: Sequence[Any],
    tables: Mapping[int, Mapping[str, Any]] | None = None,
) -> tuple[list[dict[str, Any] | None], list[dict[str, Any]]]:
    """One extraction per parsed document, and the pieces whose call gave no answer.

    ``split`` is ``vehicle.split_visits``'s result, ``vehicles`` the ``vehicle`` step's answers (one per
    header) and ``visits`` the ``visits`` step's (one per piece; null: the call failed). ``tables``: per
    document position, the extraction its tables gave (step D5a, ``status: table``). A document that could
    not be split stays null, as a failed ``visits`` call was before.
    """
    documents = [d for d in split.get("documents") or [] if isinstance(d, dict)]
    out: list[dict[str, Any] | None] = [
        _start(d, (tables or {}).get(int(d.get("document_index", i)))) for i, d in enumerate(documents)
    ]
    failed: list[dict[str, Any]] = []
    dealers: dict[int, str] = {}  # E4: document position -> the dealer its header names
    for k, header in enumerate(split.get("headers") or []):
        answer = vehicles[k] if k < len(vehicles) else None
        i = header.get("document_index")
        found = out[i] if isinstance(i, int) and 0 <= i < len(out) else None
        if found is None:
            continue
        if not isinstance(answer, dict):
            failed.append({**header, "kind": "header"})
            _ids_by_code(found["vehicle"], header)  # a failed vehicle call still keeps the VIN found by code
            continue
        # A table's own vehicle values (read by code) win over the model's.
        found["vehicle"] = {
            **(answer.get("vehicle") or {}),
            **{k: v for k, v in found["vehicle"].items() if v},
        }
        _ids_by_code(found["vehicle"], header)
        if isinstance(dealer := answer.get("dealer_name"), str) and dealer.strip() and isinstance(i, int):
            dealers[i] = dealer.strip()
        found["extras"] = [*found["extras"], *(e for e in answer.get("extras") or [] if isinstance(e, dict))]
        found["document_type"] = found["document_type"] or answer.get("document_type")
    firsts: dict[tuple[int, int], dict[str, Any]] = {}
    pieces = split.get("pieces") or []
    for k, piece in enumerate(pieces):
        answer = visits[k] if k < len(visits) else None
        i = piece.get("document_index")
        found = out[i] if isinstance(i, int) and 0 <= i < len(out) else None
        if found is None:
            continue
        if not isinstance(answer, dict):
            failed.append(piece)
            continue
        read = [v for v in answer.get("service_visits") or [] if isinstance(v, dict)]
        pages = piece.get("pages") or []
        for visit in read:
            if visit.get("page") is None and pages:
                visit["page"] = pages[0]
            _workshop_hints(visit)
        key = piece.get("key")
        if piece.get("kind") == "visit" and key and read and read[0].get("repair_order_number") in (None, ""):
            # The split found the visit by its RO number (the summary's or the format's RO pattern); a model
            # answer that leaves it out would merge the visit into another (test findings P1, BYD run 2).
            read[0]["repair_order_number"] = key
        facts = piece.get("facts") or {}
        if piece.get("kind") == "visit" and isinstance(facts, dict) and facts:
            # Step P4: the summary table's values, read in code, replace the model's (BYD run 1: km 77000 for
            # the summary's 77574; run 2: no km at all). A visit the model did not answer is still left out.
            if not read and int(piece.get("part") or 1) == 1:  # answered with no visit: the summary has one
                read = [{"repair_order_number": key, "lines": [], "page": (piece.get("pages") or [None])[0]}]
            if read:
                own = (read[0].get("hints") or {}).get("service_category")
                read[0].update({k: v for k, v in facts.items() if v not in (None, "") and k not in _WORKSHOP})
                if summary := facts.get("workshop_service_type"):
                    # The summary's RO type and the visit's own words (Citroën: "Visit Type: Towed Vehicle").
                    words = " / ".join(dict.fromkeys(w for w in (summary, own) if w))
                    read[0].setdefault("hints", {})["service_category"] = words
        n = int(piece.get("n") or 0)
        if piece.get("kind") == "visit" and int(piece.get("part") or 1) > 1 and (first := firsts.get((i, n))):
            for visit in read:
                if _another_order(first, visit):
                    # C4/C5 (R19, R29): a part printing its own dated RO or invoice is a visit the split did
                    # not cut (VOLVO lost 11 ROs merged into one visit); the parts after it continue it.
                    found["service_visits"].append(visit)
                    first = firsts[(i, n)] = visit
                else:
                    _fill(first, visit)
            continue
        if piece.get("kind") == "visit" and read:
            firsts[(i, n)] = read[0]
        found["service_visits"].extend(read)
    for d in documents:
        i = d.get("document_index")
        found = out[i] if isinstance(i, int) and 0 <= i < len(out) else None
        if found is None:
            continue
        if d.get("read_by") == "cells" and d.get("facts"):
            overlay(found, [_clean_keys(dict(f)) for f in d["facts"] if isinstance(f, dict)])
        _drop_false_ros(found)
        _clean_lines(found)
        if isinstance(i, int) and (
            dealer := dealers.get(i)
        ):  # E4 (R13): a visit that names no dealer was serviced by the issuer
            for visit in found["service_visits"]:
                if visit.get("dealer_name") in (None, ""):
                    visit["dealer_name"] = dealer
    return out, failed


_WORKSHOP = {"workshop_service_type": "service_category", "workshop_billing": "billing"}


def _workshop_hints(visit: dict[str, Any]) -> None:
    """The workshop's own type and billing words go where the visit rules read a spreadsheet's (``hints``)."""
    for key, hint in _WORKSHOP.items():
        value = visit.pop(key, None)
        if isinstance(value, str) and value.strip():
            visit.setdefault("hints", {})[hint] = value.strip()


def _same(a: Any, b: Any, name: str) -> bool:
    kind = kind_of(ServiceVisit, name)
    x, y = normalise_value(name, kind, a)[0], normalise_value(name, kind, b)[0]
    if x is None or y is None:
        return False
    return _ro(x) == _ro(y) if kind.kind == "identifier" else x == y


def _keys(visit: Mapping[str, Any]) -> set[str]:
    """The visit's RO and invoice numbers, cleaned: the model sometimes puts the RO in the invoice field."""
    names = ("repair_order_number", "invoice_number")
    return {_ro(normalise_value(n, kind_of(ServiceVisit, n), visit.get(n))[0]) for n in names} - {""}


def _another_order(first: Mapping[str, Any], visit: Mapping[str, Any]) -> bool:
    """A continuation part's visit is another order when it is dated and shares no RO or invoice number with
    the visit it would continue (which has one)."""
    mine, theirs = _keys(visit), _keys(first)
    return bool(visit.get("service_date") and mine and theirs and not mine & theirs)


_ALONE = ("service_date", "odometer_reading", "total_invoice_amount")


def _match(
    fact: Mapping[str, Any], visits: Sequence[dict[str, Any]], taken: set[int], strong: bool, alone: set[str]
) -> int | None:
    """The model's visit for one table row. ``strong``: an RO or invoice number in common (either field).
    Else the same date and km; else the same date, km or invoice total (in that order), when only this row
    (``alone``) and one visit have it: the model misread the year (Renault "14/05/20 25" as 2020), or its
    call failed and the visit holds only the split's RO and total (Volvo)."""
    free = [k for k in range(len(visits)) if k not in taken]
    if strong:
        keys = _keys(fact)
        return next((k for k in free if keys & _keys(visits[k])), None)
    same = {n: [k for k in free if _value(n, fact) and _same(fact[n], visits[k].get(n), n)] for n in _ALONE}
    both = [k for k in same["service_date"] if k in same["odometer_reading"]]
    if both:
        return both[0]
    return next((same[n][0] for n in _ALONE if n in alone and len(same[n]) == 1), None)


def _value(name: str, visit: Mapping[str, Any]) -> Any:
    return normalise_value(name, kind_of(ServiceVisit, name), visit.get(name))[0]


def overlay(extraction: dict[str, Any], facts: Sequence[Mapping[str, Any]]) -> None:
    """Step D5a, path ``cells``: each table row's values that read as their kind replace the model's for the
    same visit (Renault's RO "ROPUM A220040 76" and year 2020 become ROPUMA22004076 and 2025). Rows are
    matched by RO / invoice number first, then by date. Rows the model missed, on a date it has no visit for
    (Volvo's last pages, cut off by the split), are added as visits without lines."""
    visits = extraction["service_visits"]
    goods = [
        {
            n: v
            for n, v in fact.items()
            if n in ServiceVisit.model_fields and normalise_value(n, kind_of(ServiceVisit, n), v)[1] == "ok"
        }
        for fact in facts
    ]
    counts = {n: Counter(_value(n, g) for g in goods) for n in _ALONE}
    taken: set[int] = set()
    done: set[int] = set()
    for strong in (True, False):
        for i, good in enumerate(goods):
            if i in done:
                continue
            alone = {n for n in _ALONE if counts[n][_value(n, good)] == 1}
            k = _match(good, visits, taken, strong, alone)
            if k is not None:
                taken.add(k)
                done.add(i)
                visits[k].update(good)
    seen = {_value("service_date", v) for v in visits}
    visits.extend(
        {**m, "lines": []}
        for i, m in enumerate(goods)
        if i not in done
        and m.get("service_date")
        and _value("service_date", m) not in seen
        and (m.get("repair_order_number") or m.get("invoice_number"))
    )


_SPLIT_LABEL = re.compile(r"^(visit|window|piece)\s*\d+$", re.I)


def _drop_false_ros(extraction: dict[str, Any]) -> None:
    """An RO or invoice number that is the split's label ("Visit 5"), a value of the document's header
    (Mahindra's Customer ID, test findings A5), the visit's km (Renault) or one of its own part numbers (E5)
    is not the visit's: left empty. Nor is a registration number that is the VIN (E5)."""
    vehicle = extraction.get("vehicle") or {}
    if vehicle.get("registration_number") and _ro(vehicle["registration_number"]) == _ro(vehicle.get("vin")):
        vehicle["registration_number"] = None
    header = {
        _ro(v)
        for v in [
            *(extraction.get("vehicle") or {}).values(),
            *(e.get("value") for e in extraction.get("extras") or []),
        ]
        if isinstance(v, str) and len(_ro(v)) >= 5
    }
    for visit in extraction.get("service_visits") or []:
        _clean_keys(visit)
        for name in ("repair_order_number", "invoice_number"):
            value = visit.get(name)
            km = _ro(visit.get("odometer_reading"))
            if isinstance(value, str) and km and len(_ro(value)) > len(km) + 4 and _ro(value).startswith(km):
                value = visit[name] = _ro(value)[len(km) :]  # km run into the number: "53473 F00643D2023…"
            parts = {
                _ro(line.get("part_number")) for line in visit.get("lines") or [] if isinstance(line, dict)
            }
            if isinstance(value, str) and (
                _SPLIT_LABEL.fullmatch(value.strip())
                or _ro(value) in header
                or (km and _ro(value) == km)
                or _ro(value) in parts
            ):
                visit[name] = None


_NOT_A_CODE = re.compile(r"\d{1,2}|[A-Za-z]|JOB", re.I)  # a row index or the P/L type column (R10, R24)


def _clean_lines(extraction: dict[str, Any]) -> None:
    """C2, C3: a table's header row read as a line ("Part Description | Quantity") is dropped; a row index or
    a type letter is not an operation code; a part line's copy of its own name is not an operation."""
    for visit in extraction.get("service_visits") or []:
        kept = []
        for line in visit.get("lines") or []:
            if not isinstance(line, dict):
                kept.append(line)
                continue
            text = line.get("operation_description") or line.get("part_description")
            role = role_of(text) if isinstance(text, str) else None
            if role and role[0] == "line" and _number(line.get("amount")) is None:
                continue
            if _NOT_A_CODE.fullmatch(str(line.get("operation_code") or "").strip()):
                line["operation_code"] = None
            if line.get("line_type") == "part":
                if _ro(line.get("operation_description")) == _ro(line.get("part_description")):
                    line["operation_description"] = line["operation_code"] = None
                elif line.get("operation_description") and not line.get("part_description"):
                    # R22: the part's name and number given as an operation (Kia "FILTER-AIR CLEANER").
                    line["part_description"], line["operation_description"] = (
                        line["operation_description"],
                        None,
                    )
                    if line.get("operation_code") and not line.get("part_number"):
                        line["part_number"], line["operation_code"] = line["operation_code"], None
            elif (
                line.get("line_type") == "labour"
                and line.get("part_number")
                and not line.get("part_description")
                and not line.get("operation_code")
            ):  # R22: the operation's code given as a part number (BYD)
                line["operation_code"], line["part_number"] = line["part_number"], None
            kept.append(line)
        visit["lines"] = kept


def _number(value: Any) -> float | None:
    try:
        return float(str(value).replace(",", "")) if value not in (None, "") else None
    except ValueError:
        return None


def _clean_keys(record: dict[str, Any]) -> dict[str, Any]:
    """C5 (R29): an RO or invoice cell joined with its neighbours ("12 F0061DD202201456" with the row index,
    "53473 F00643D20230411" with the km, "00635A201900585 04/03/2020" with the date) keeps its one word that
    holds both letters and digits. Numbers after it stay: an RO wrapped onto a second line ("RO27IC0700040023
    74") is one number."""
    for name in ("repair_order_number", "invoice_number"):
        value = record.get(name)
        if isinstance(value, str) and len(words := value.split()) > 1:
            keys = [
                i
                for i, w in enumerate(words)
                if len(w) >= 5 and re.search(r"[A-Za-z]", w) and re.search(r"\d", w)
            ]
            if len(keys) != 1:
                continue
            k = keys[0]
            before, after = words[:k], words[k + 1 :]
            if all(w.isdigit() for w in before) and all(
                re.fullmatch(r"\d{1,4}[/.\-]\d{1,2}[/.\-]\d{1,4}", w) for w in after
            ):
                record[name] = words[k]
    return record


def _ro(value: Any) -> str:
    return re.sub(r"[\s/\-_.]", "", str(value)).upper() if value else ""


def missing_visits(
    split: Mapping[str, Any], visits: Sequence[tuple[Any, Sequence[str]]]
) -> list[dict[str, Any]]:
    """Step P2: the documents whose assembled history has fewer visits than the split found.

    The split is the checklist: a summary table's RO numbers (``expected``), else the RO numbers its visit
    pieces were found by, and the number of visits it cut. ``visits``: each assembled visit's RO number and
    the documents it came from. One entry per short document: ``document_index``, ``document``,
    ``expected`` (count), ``found`` (count), ``missing`` (RO numbers not in the history) and ``pages``.
    """
    pieces = [p for p in split.get("pieces") or [] if isinstance(p, dict) and p.get("kind") == "visit"]
    out = []
    for doc in split.get("documents") or []:
        if not isinstance(doc, dict) or doc.get("status") != "split":
            continue
        i, name = doc.get("document_index"), str(doc.get("document") or "")
        mine = [p for p in pieces if p.get("document_index") == i]
        keys = [str(k) for k in doc.get("expected") or []] or list(
            dict.fromkeys(str(p["key"]) for p in mine if p.get("key"))
        )
        found = [ro for ro, documents in visits if name in documents]
        have = {_ro(ro) for ro in found}
        missing = [k for k in keys if _ro(k) not in have]
        expected = max(len(keys), int(doc.get("visits") or 0))
        if missing or len(found) < expected:
            pages = sorted({p["pages"][0] for p in mine if p.get("pages") and (p.get("key") in missing)})
            out.append(
                {
                    "document_index": i,
                    "document": name,
                    "expected": expected,
                    "found": len(found),
                    "missing": missing,
                    "pages": pages,
                }
            )
    return out
