"""Steps E8 (model repair: what to ask) and E9 (re-check of the answers, one attempt).

**E8** (``repair_requests``): E7's fields, grouped by document and record, at most ``MAX_RECORDS`` records per
request and ``MAX_REQUESTS`` requests per run (the rest stay review items). Each request is a text the
``repair`` model step reads: per record its path, page and the values it already has, then each field to fix
with what is wrong and what is expected: the field's ``canonical.yaml`` type and rule and, for an enum, the
allowed values. A document record also gets the text of its page (the Docling Markdown, or the vision
transcript of a re-read page), cut to ``MAX_PAGE_CHARS``; a spreadsheet record has only its own row. The
model answers ``{fixes: [{path, value}]}`` and leaves out what it cannot find.

**E9** (``recheck``): an answer is kept only when its path was asked about, answered once, not empty, reads
as the field's kind (step E1) and passes the field's E3 / E4 rules. Two guesses are refused: 0 for an
amount that was empty (Volvo, Renault: the model wrote 0 when it found nothing), and a visit's date, km, RO
or invoice number equal to another visit's of the same document (Nissan: the other visit's km copied).
Kept values replace the document's value before the records are built (``assemble(fixes=...)``), so every
check runs on them and the review names each one (``MODEL_REPAIRED``); a rejected or missing answer leaves
the field as it was, with its review item.

TO RECONSIDER: the limits; a spreadsheet's unreadable cell is sent with its row only (no document to read);
E5 cross-field checks are not part of E9 (a repaired value that breaks a total shows up as a warning).
"""

from __future__ import annotations

import re
from collections import Counter
from collections.abc import Mapping, Sequence
from dataclasses import dataclass, field
from datetime import date
from typing import Any

from agent_hub.workflows.library.vehicle_service_history.canonical import load_canonical
from agent_hub.workflows.library.vehicle_service_history.checks import (
    MODELS,
    Decision,
    Finding,
    check_value,
    locate,
    split_path,
)
from agent_hub.workflows.library.vehicle_service_history.models import ServiceVisit
from agent_hub.workflows.library.vehicle_service_history.normalise import kind_of, normalise_value

MAX_RECORDS = 6
MAX_REQUESTS = 8
MAX_PAGE_CHARS = 4000
MAX_VALUE_CHARS = 120
PAGE_MARK = re.compile(r"^--- page (\d+) ---\s*$", re.M)
VISION_MARK = re.compile(r"^=== (.+) page (\d+) \(vision\) ===\s*$", re.M)


def page_texts(markdown: str) -> dict[int, str]:
    """The Docling Markdown of one document, per page (``--- page N ---`` markers)."""
    marks = list(PAGE_MARK.finditer(markdown))
    return {
        int(m[1]): markdown[m.end() : marks[k + 1].start() if k + 1 < len(marks) else len(markdown)].strip()
        for k, m in enumerate(marks)
    }


def vision_texts(transcripts: Sequence[Any]) -> dict[tuple[str, int], str]:
    """The vision transcripts (``=== doc page n (vision) ===`` headed), per document and page."""
    found: dict[tuple[str, int], str] = {}
    for text in transcripts:
        if isinstance(text, str) and (mark := VISION_MARK.search(text)):
            found[(mark[1], int(mark[2]))] = text[mark.end() :].strip()
    return found


def expected(finding: Finding) -> str:
    """What the field should look like: the dictionary's type and rule, and the allowed values."""
    entry = load_canonical().field(finding.field)
    kind = kind_of(MODELS[finding.section], finding.field)
    parts: list[str] = [entry.data_type, entry.rules] if entry else [kind.kind]
    if kind.kind == "date":
        parts.append("answer as YYYY-MM-DD")
    if kind.allowed:
        parts.append("answer exactly one of: " + ", ".join(kind.allowed))
    return "; ".join(p for p in parts if p)


def _known(record: dict[str, Any]) -> str:
    values = []
    for name, value in record.items():
        if name in ("lines", "page") or value in (None, "", [], {}):
            continue
        if isinstance(value, dict):
            value = ", ".join(f"{k}={v}" for k, v in value.items() if v not in (None, ""))
        text = str(value)
        values.append(f"{name}: {text[:MAX_VALUE_CHARS]}")
    return "; ".join(values) or "(none)"


def _record_text(
    path: str, findings: list[Finding], extraction: dict[str, Any] | None, spreadsheet: bool
) -> list[str]:
    record = locate(extraction or {}, path.split(".", 1)[1]) or {}
    page = findings[0].page
    where = "spreadsheet row" if spreadsheet else f"page {page}" if page else "page unknown"
    text = [f"Record {path} ({where})", f"Values it has: {_known(record)}", "Fields to fix:"]
    for finding in findings:
        text.append(f"- {finding.path}: {finding.message} Expected: {expected(finding)}.")
    return text


def repair_requests(
    decision: Decision,
    names: Mapping[int, str],
    extractions: Mapping[int, dict[str, Any] | None],
    pages: Mapping[int, dict[int, str]],
    spreadsheets: set[int],
) -> tuple[list[dict[str, Any]], int]:
    """Step E8: ``(requests, fields not sent because of the limits)``. Each request: ``document``,
    ``document_index``, ``text`` and ``fields`` (``path``, ``section``, ``field``, ``code``)."""
    requests: list[dict[str, Any]] = []
    left = 0
    for position in sorted(decision.repair):
        by_record: dict[str, list[Finding]] = {}
        for finding in sorted(decision.repair[position], key=lambda f: f.path):
            if finding.section == "line":
                # E3 (R9, R16): line gaps come from the reading (split, token limits), and a model asked
                # about a line rewrote its description; only visit and vehicle fields are re-read.
                continue
            by_record.setdefault(finding.path.rsplit(".", 1)[0], []).append(finding)
        records = list(by_record.items())
        for start in range(0, len(records), MAX_RECORDS):
            chunk = records[start : start + MAX_RECORDS]
            if len(requests) >= MAX_REQUESTS:
                left += sum(len(found) for _, found in chunk)
                continue
            text = [f"Document: {names.get(position, f'document {position + 1}')}", ""]
            shown: set[int] = set()
            for path, found in chunk:
                text += [*_record_text(path, found, extractions.get(position), position in spreadsheets), ""]
                if (
                    (page := found[0].page)
                    and page not in shown
                    and (body := pages.get(position, {}).get(page))
                ):
                    shown.add(page)
                    text += [f"Text of page {page}:", body[:MAX_PAGE_CHARS], ""]
            requests.append(
                {
                    "document": names.get(position, ""),
                    "document_index": position,
                    "text": "\n".join(text).strip() + "\n",
                    "fields": [
                        {"path": f.path, "section": f.section, "field": f.field, "code": f.code}
                        for _, found in chunk
                        for f in found
                    ],
                }
            )
    return requests, left


@dataclass
class Recheck:
    """Step E9's outcome."""

    fixes: dict[str, Any] = field(default_factory=dict)  # path -> accepted value
    rejected: dict[str, str] = field(default_factory=dict)  # path -> reason
    unanswered: int = 0  # requests whose model call gave no answer
    asked: int = 0

    @property
    def reasons(self) -> Counter[str]:
        return Counter(self.rejected.values())


# A repaired visit value equal to another visit's in the same document is a copy, not a reading.
NOT_COPIED = ("service_date", "odometer_reading", "repair_order_number", "invoice_number")


def _copied(path: str, value: Any, extractions: Sequence[Any]) -> bool:
    found = split_path(path)
    if found is None or not found[1].startswith("service_visits[") or found[2] not in NOT_COPIED:
        return False
    position, record, name = found
    extraction = extractions[position] if position < len(extractions) else None
    if not isinstance(extraction, dict):
        return False
    kind = kind_of(ServiceVisit, name)
    for k, other in enumerate(extraction.get("service_visits") or []):
        if (
            f"service_visits[{k}]" != record
            and isinstance(other, dict)
            and normalise_value(name, kind, other.get(name))[0] == value
        ):
            return True
    return False


def _compact(text: str) -> str:
    return re.sub(r"[\W_]+", "", text).casefold()


def recheck(
    requests: Sequence[dict[str, Any]],
    answers: Sequence[Any] | None,
    today: date,
    extractions: Sequence[Any] = (),
) -> Recheck:
    """Step E9: keep a proposed value only when it was asked for, reads as its kind and passes E3 / E4.
    ``extractions``: the documents as read (per position), to refuse values copied from another visit."""
    out = Recheck()
    asked = {str(f.get("path")): f for r in requests for f in r.get("fields") or [] if isinstance(f, dict)}
    # E3: the page text each path was asked with (None for a spreadsheet row: no text to compare).
    texts = {
        str(f.get("path")): _compact(r["text"]) if "Text of page" in str(r.get("text") or "") else None
        for r in requests
        for f in r.get("fields") or []
        if isinstance(f, dict)
    }
    out.asked = len(asked)
    answers = list(answers or [])
    for i in range(len(requests)):
        answer = answers[i] if i < len(answers) else None
        if not isinstance(answer, dict):
            out.unanswered += 1
            continue
        for fix in answer.get("fixes") or []:
            if not isinstance(fix, dict):
                continue
            path, value = str(fix.get("path") or ""), fix.get("value")
            if path not in asked:
                out.rejected[path or "(no path)"] = "not asked"
                continue
            if path in out.fixes or path in out.rejected:
                out.rejected[path] = "answered twice"
                out.fixes.pop(path, None)
                continue
            section, name = asked[path].get("section"), str(asked[path].get("field"))
            if section not in MODELS or split_path(path) is None:
                out.rejected[path] = "not asked"
                continue
            model = MODELS[section]
            found, status = normalise_value(name, kind_of(model, name), value)
            if status == "missing":
                out.rejected[path] = "not found"
                continue
            if status == "invalid":
                out.rejected[path] = "unreadable"
                continue
            if (
                found == 0
                and asked[path].get("code") == "MISSING_FIELD"
                and kind_of(model, name).kind
                in (
                    "number",
                    "integer",
                )
            ):
                out.rejected[path] = "zero for an empty value"
                continue
            if section == "visit" and _copied(path, found, extractions):
                out.rejected[path] = "same as another visit"
                continue
            page = texts.get(path)
            if (
                page is not None
                and kind_of(model, name).kind in ("text", "identifier", "vin", "registration")
                and isinstance(value, str)
                and _compact(value) not in page
            ):
                out.rejected[path] = "not in the page text"  # E3: a reading, never a rewrite
                continue
            problems = [
                code for severity, code, _ in check_value(model, name, found, today) if severity != "info"
            ]
            if problems:
                out.rejected[path] = f"fails {problems[0]}"
                continue
            out.fixes[path] = found
    for path in asked:
        if path not in out.fixes and path not in out.rejected:
            out.rejected[path] = "not answered"
    return out
