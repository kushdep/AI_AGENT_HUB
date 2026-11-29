"""Step P1: per-visit pieces of a document in the workflow, and their answers joined back per document.

``vehicle.split_visits`` (tool.py) cuts each parsed document with ``split.split_visits`` and writes every
piece to the file store. The ``vehicle`` model step reads each document's header once (``vehicle_text``) and
the ``visits`` step reads one piece per call (``note`` tells the model what the piece is). ``regroup`` then
joins the answers into one extraction per document, the shape the ``visits`` step used to answer for a whole
document, so batching, repair and assembly read documents as before.
"""

from __future__ import annotations

import re
from collections.abc import Mapping, Sequence
from typing import Any

from agent_hub.workflows.library.vehicle_service_history.repair import page_texts
from agent_hub.workflows.library.vehicle_service_history.split import MAX_PIECE_CHARS, Piece, Split

# The vehicle call reads the header and the first visit: Docling puts some formats' vehicle block inside
# the first visit's text (Mahindra, Volvo).
VEHICLE_TEXT_CHARS = MAX_PIECE_CHARS + 2000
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
    first = next((p.text for p in split.pieces if p.kind != "header"), "")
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


def regroup(
    split: Mapping[str, Any], vehicles: Sequence[Any], visits: Sequence[Any]
) -> tuple[list[dict[str, Any] | None], list[dict[str, Any]]]:
    """One extraction per parsed document, and the pieces whose call gave no answer.

    ``split`` is ``vehicle.split_visits``'s result, ``vehicles`` the ``vehicle`` step's answers (one per
    header) and ``visits`` the ``visits`` step's (one per piece; null: the call failed). A document that could
    not be split stays null, as a failed ``visits`` call was before.
    """
    documents = [d for d in split.get("documents") or [] if isinstance(d, dict)]
    out: list[dict[str, Any] | None] = [
        {"document_type": None, "vehicle": {}, "service_visits": [], "extras": []}
        if d.get("status") == "split"
        else None
        for d in documents
    ]
    failed: list[dict[str, Any]] = []
    for k, header in enumerate(split.get("headers") or []):
        answer = vehicles[k] if k < len(vehicles) else None
        i = header.get("document_index")
        found = out[i] if isinstance(i, int) and 0 <= i < len(out) else None
        if found is None:
            continue
        if not isinstance(answer, dict):
            failed.append({**header, "kind": "header"})
            continue
        found["vehicle"] = answer.get("vehicle") or {}
        found["extras"] = [e for e in answer.get("extras") or [] if isinstance(e, dict)]
        found["document_type"] = answer.get("document_type")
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
                read[0].update({k: v for k, v in facts.items() if v not in (None, "")})
        n = int(piece.get("n") or 0)
        if piece.get("kind") == "visit" and int(piece.get("part") or 1) > 1 and (first := firsts.get((i, n))):
            for visit in read:
                _fill(first, visit)
            continue
        if piece.get("kind") == "visit" and read:
            firsts[(i, n)] = read[0]
        found["service_visits"].extend(read)
    return out, failed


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
