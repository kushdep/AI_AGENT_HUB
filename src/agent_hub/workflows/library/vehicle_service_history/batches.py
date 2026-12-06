"""Small classification batches, so each ``classify`` call fits an 8k-token local model and returns fast.

A batch holds up to ``MAX_VISITS`` visits of one document and about ``MAX_LINES`` lines (a bigger visit gets a
batch of its own). Each visit is written as compact text, not JSON: the date, odometer, the workshop's own
service category and billing words, amounts and complaint, then one numbered line per labour or part line.
Lines whose wording names their component (``rules``) are marked "(labelled: ...)", so the model groups only
the rest.
Visits that code decided completely (value maps, visit rules, line rules: step C4) are not sent at all.
The model answers per visit with the service and settlement type, up to three key-work phrases and the
components worked on, each naming the line numbers it covers; ``assemble.labels_for`` maps that back.
"""

from __future__ import annotations

from collections.abc import Sequence
from typing import Any

from agent_hub.workflows.library.vehicle_service_history.rules import (
    describe,
    label_lines,
    leftovers,
    visit_rules,
)

MAX_VISITS = 4
# Test findings P1: a 40-line batch answered in about 1,350 tokens, close to what a local model writes in
# the 300 s per-call limit with 4 calls at once; smaller batches answer well inside it and run side by side.
MAX_LINES = 30
MAX_COMPLAINT_CHARS = 300
MAX_LINE_CHARS = 120


def _short(value: Any, limit: int) -> str:
    text = " ".join(str(value).split())
    return text if len(text) <= limit else text[: limit - 1] + "…"


def _line_text(line: dict[str, Any], label: dict[str, Any] | None) -> str:
    kind = line.get("line_type") or "line"
    description = line.get("operation_description") or line.get("part_description") or ""
    code = line.get("part_number") or line.get("operation_code")
    text = _short(description, MAX_LINE_CHARS) if description else "(no description)"
    if code:
        text += f" [{code}]"
    if line.get("amount") is not None:
        text += f" {line['amount']}"
    if label is not None:
        text += f" ({describe(label)})"
    return f"{kind}: {text}"


def visit_text(index: int, visit: dict[str, Any]) -> str:
    facts = [f"Visit {index}"]
    if visit.get("service_date"):
        facts.append(f"date {visit['service_date']}")
    if visit.get("odometer_reading") is not None:
        facts.append(f"odometer {visit['odometer_reading']} km")
    raw_hints = visit.get("hints")
    hints: dict[str, Any] = raw_hints if isinstance(raw_hints, dict) else {}
    # T10 (the workshop's own words) and C2's strong rules: the classifier's answer for these is not used.
    strong = {field: value for field, (value, _, firm) in visit_rules(visit).items() if firm}
    known = [
        f"{label} {value}"
        for key, label in (("service_type", "service type"), ("settlement_type", "settlement type"))
        if (value := strong.get(key) or visit.get(key))
    ]
    if known:
        facts.append("known: " + ", ".join(known))
    if hints.get("service_category"):
        facts.append(f"workshop service type: {hints['service_category']}")
    if hints.get("billing"):
        facts.append(f"workshop billing: {hints['billing']}")
    warranty = [hints.get("warranty_parts_amount"), hints.get("warranty_labor_amount")]
    if any(w not in (None, "0", "0.0", 0) for w in warranty):
        facts.append(f"warranty parts {warranty[0] or 0}, labour {warranty[1] or 0}")
    amounts = [
        f"{label} {visit[key]}"
        for key, label in (
            ("total_parts_amount", "parts"),
            ("total_labor_amount", "labour"),
            ("total_invoice_amount", "total"),
        )
        if visit.get(key) is not None
    ]
    if amounts:
        facts.append("amounts: " + ", ".join(amounts))
    if visit.get("customer_complaint"):
        facts.append(f"complaint: {_short(visit['customer_complaint'], MAX_COMPLAINT_CHARS)}")
    raw_lines = visit.get("lines") or []
    lines = [
        f"  line {j} {_line_text(line, label)}"
        for j, (line, label) in enumerate(zip(raw_lines, label_lines(raw_lines), strict=True))
        if isinstance(line, dict)
    ]
    return "; ".join(facts) + ("\n" + "\n".join(lines) if lines else "\n  (no lines)")


def plan(documents: Sequence[tuple[int, str, dict[str, Any]]]) -> list[dict[str, Any]]:
    """Batches for ``(document_index, document name, extraction)`` triples, in document and visit order.

    ``visit_indexes`` are positions in the extraction's ``service_visits`` list, as the assembler counts them.
    Step C4: a visit code decided completely (``rules.leftovers`` is empty) is not sent.
    """
    batches: list[dict[str, Any]] = []
    for document_index, name, extraction in documents:
        current: list[tuple[int, dict[str, Any]]] = []
        lines = 0
        for index, visit in enumerate(extraction.get("service_visits") or []):
            if not isinstance(visit, dict) or not leftovers(visit):
                continue
            count = len(visit.get("lines") or [])
            if current and (len(current) >= MAX_VISITS or lines + count > MAX_LINES):
                batches.append(_batch(document_index, name, current))
                current, lines = [], 0
            current.append((index, visit))
            lines += count
        if current:
            batches.append(_batch(document_index, name, current))
    return batches


def _batch(document_index: int, name: str, visits: list[tuple[int, dict[str, Any]]]) -> dict[str, Any]:
    return {
        "document_index": document_index,
        "document": name,
        "visit_indexes": [index for index, _ in visits],
        "lines": sum(len(v.get("lines") or []) for _, v in visits),
        "text": "\n\n".join(visit_text(index, visit) for index, visit in visits),
    }
