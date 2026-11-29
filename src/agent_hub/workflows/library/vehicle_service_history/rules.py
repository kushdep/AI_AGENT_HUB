"""Line labels decided by wording alone, before and instead of the ``classify`` model.

A small local model mislabels lines whose wording already names the component (a 5W30 oil as "Engine", a
speed sensor as "Wheel Alignment & Balancing"). Lines matching a rule here are shown to the model as already
labelled (``batches``), and the rule's label wins over the model's (``assemble``). Generic consumables
(PASTE, BOLT, SCREW, OIL, FILTERELEM) match nothing and stay with the model, which sees the whole visit.

``rule_label`` returns ``None`` for no match, else ``{"component", "action", "body_panel"}``; a line that
needs no component (charges, software checks) gets all three ``None``.

``position_of`` reads the side or end of the car a line names ("BRAKE PAD SET REAR" -> Rear, "Wiper blade LH"
-> LH, "Headlamp front right" -> Front RH), so front and rear brake pads count as different components.
"""

from __future__ import annotations

import re
from typing import Any, cast

from agent_hub.workflows.library.vehicle_service_history.models import Position

# (pattern on the lower-cased description, component or None for "no component"). First match wins, so
# the more specific wording comes first.
_RULES: tuple[tuple[str, str | None], ...] = (
    (r"pick ?up|drop (off )?charges|\bgff\b|guided functions?|software update|protective kit", None),
    (r"[05]w[ -]?[234]0\b|engine oil|edge pro|oil change", "Engine Oil"),
    (r"oil filter", "Oil Filter"),
    (r"air ?filter|air cleaner", "Air Filter"),
    (r"dust (and pollen )?filt|pollen filter|cabin filter|filter insert with odour", "Cabin / AC Filter"),
    (r"fuel filter|fuel bled", "Fuel Filter"),
    (r"spark ?plug", "Spark Plugs"),
    (r"brake ?fluid", "Brake Fluid"),
    (r"brake pads?|brk lining", "Brake Pads"),
    (r"brake discs?", "Brake Discs / Drums"),
    (r"gear oil|awd coupling", "Transmission / Gear Oil"),
    (r"antifreeze|coolant|water pump", "Coolant"),
    (r"battery", "Battery"),
    (r"toothed belt|timing (belt|chain)", "Timing Belt / Chain"),
    (r"wishbone|shock absorber", "Suspension"),
    (r"wheel alignment|wheel balanc", "Wheel Alignment & Balancing"),
    (r"\btyres?\b|\btires?\b", "Tyres"),
    (r"wip(er|\.) ?blade", "Wiper Blades"),
    (r"\bbulb\b|tail light|head ?lamp|tail lamp", "Lights & Bulbs"),
    (r"speed sensor|wiring|wire set|\bfuse\b|connector", "Electrical"),
    (
        r"wash|clean|sanitizer|disinfect|neutrali[sz]er|leather protection|wax spray|windowclea|water bottle"
        r"|bisleri",
        "Washing & Cleaning",
    ),
)
_COMPILED = tuple((re.compile(pattern), component) for pattern, component in _RULES)

# Labour wording -> action. "Removed+reinstalled" labour in a DMS export comes with the new part it fits.
_LABOUR_ACTIONS: tuple[tuple[re.Pattern[str], str], ...] = (
    (re.compile(r"repair"), "Repaired"),
    (
        re.compile(
            r"replace|renew|r\s*\+\s*r|remove(d)?\s*\+\s*(re)?install|rem\s*\+\s*reins|service|change"
        ),
        "Replaced",
    ),
    (re.compile(r"inspect|check|measured|diagnos"), "Inspected"),
)


_PART_TYPES = {"part", "parts", "spare", "spares", "material"}


def _description(line: dict[str, Any]) -> str:
    return str(line.get("operation_description") or line.get("part_description") or "").lower()


def rule_label(line: dict[str, Any]) -> dict[str, Any] | None:
    text = _description(line)
    if not text:
        return None
    for pattern, component in _COMPILED:
        if not pattern.search(text):
            continue
        if component is None:
            return {"component": None, "action": None, "body_panel": None}
        if component == "Washing & Cleaning":
            action = None
        elif str(line.get("line_type") or "").strip().lower() in _PART_TYPES:
            action = "Replaced"
        else:
            action = next((a for p, a in _LABOUR_ACTIONS if p.search(text)), None)
        return {"component": component, "action": action, "body_panel": None}
    return None


# "rear view mirror" and "rear-view camera" name a part, not the rear of the car.
_NOT_A_SIDE = re.compile(r"rear[ -]?view")
_ENDS = (("Front", re.compile(r"\b(front|frt)\b")), ("Rear", re.compile(r"\brear\b")))
_SIDES = (
    ("LH", re.compile(r"\b(lh|l/h|left( hand)?)\b")),
    ("RH", re.compile(r"\b(rh|r/h|right( hand)?)\b")),
)


def position_of(line: dict[str, Any]) -> Position | None:
    """Front / Rear / LH / RH or a pair such as "Front LH"; ``None`` when the line names none or both ends."""
    text = _NOT_A_SIDE.sub(" ", _description(line))
    ends = [name for name, pattern in _ENDS if pattern.search(text)]
    sides = [name for name, pattern in _SIDES if pattern.search(text)]
    end = ends[0] if len(ends) == 1 else None
    side = sides[0] if len(sides) == 1 else None
    if len(ends) > 1 and side is None:  # "front and rear brake pads": no single position
        return None
    return cast(Position, " ".join(p for p in (end, side) if p)) if end or side else None


def describe(label: dict[str, Any]) -> str:
    """How a rule label is shown to the model next to its line."""
    if label["component"] is None:
        return "labelled: no component"
    return "labelled: " + ", ".join(v for v in (label["component"], label["action"]) if v)


# --- C2: visit rules -----------------------------------------------------------------------------------
# TO RECONSIDER as labelled exports arrive. A *strong* rule wins over the classifier; the one *weak* rule
# ("billed" -> Customer Paid) only fills what the classifier left empty, but still lets a visit skip it (C4).
WARRANTY_HINTS = ("warranty_parts_amount", "warranty_labor_amount")
BILLED_AMOUNTS = ("total_invoice_amount", "total_parts_amount", "total_labor_amount")
_FREE_PACKAGE = re.compile(r"\bfree\b|\bfoc\b", re.I)
# "3rd Service", "30,000 km Service", "PMS-10K", "1st Paid Service".
_NUMBERED_PACKAGE = re.compile(r"\b\d+ ?(?:st|nd|rd|th)\b|\b\d[\d,]* ?k(?:m|ms)?\b", re.I)
# Fix 6 (test findings D1, D2): the workshop's own words for a visit, in the package it names or its
# service-category and billing columns. Checked in order: a "3rd Free Service" is free before it is
# numbered; a campaign or body job is not a regular service.
SERVICE_WORDS: tuple[tuple[str, str, re.Pattern[str]], ...] = (
    ("Free Service", "free_package", _FREE_PACKAGE),
    ("Other", "campaign_words", re.compile(r"\bcampaign\b|\brecall\b|\bpdi\b|\bpre[- ]?delivery\b", re.I)),
    (
        "Accident Repair",
        "body_words",
        re.compile(r"\baccident\b|\bbody ?(?:&|and)? ?paint\b|\bbody ?shop\b|\binsurance\b", re.I),
    ),
    (
        "Major Repair",
        "repair_words",
        re.compile(r"\b(?:running|general|routine|mechanical) repairs?\b|\bbreak ?down\b", re.I),
    ),
    (
        "Regular Service",
        "maintenance_words",
        re.compile(
            r"\bpaid service\b|\b(?:preventive|periodic|scheduled) (?:maintenance|service)\b|\bpms\b", re.I
        ),
    ),
)
BILLING_WORDS: tuple[tuple[str, re.Pattern[str]], ...] = (
    ("Warranty", re.compile(r"\bwarranty\b", re.I)),
    ("Insurance Claim", re.compile(r"\binsurance\b|\binsurer\b", re.I)),
    ("Free", _FREE_PACKAGE),
    ("Customer Paid", re.compile(r"\bpaid\b|\bcustomer\b|\bcash\b", re.I)),
)


def _amount(value: Any) -> float | None:
    try:
        return float(str(value).replace(",", "").strip())
    except (TypeError, ValueError):
        return None


def visit_rules(visit: dict[str, Any]) -> dict[str, tuple[str, str, bool]]:
    """C2: ``{field: (value, rule, strong)}`` for the visit classes the record decides by itself.

    Only fields the export left empty are decided (a value-map value from T10 stays as it is):
    - service type, from the package or the workshop's service category (``SERVICE_WORDS``): a free service
      -> Free Service (``free_package``), a campaign or recall -> Other, body and paint -> Accident Repair,
      a running repair -> Major Repair, a paid or preventive maintenance service -> Regular Service; else a
      numbered or km service ("3rd Service", "30,000 km") -> Regular Service (``numbered_package``);
    - settlement type: a warranty amount above 0 -> Warranty (``warranty_amount``); the workshop's billing
      words (``BILLING_WORDS``: warranty, insurance, free, paid); a free service -> Free (``free_service``);
      else, with no billing word, a known service type other than Accident Repair and an amount billed ->
      Customer Paid (``billed``, weak: an insurer may still be billed).
    """
    found: dict[str, tuple[str, str, bool]] = {}
    raw_hints = visit.get("hints")
    hints: dict[str, Any] = raw_hints if isinstance(raw_hints, dict) else {}
    service = str(visit.get("service_type") or "").strip() or None
    package = str(visit.get("service_package") or "").strip()
    words = " | ".join(str(w) for w in (package, hints.get("service_category")) if w)
    if service is None and words:
        rule = next(((value, name) for value, name, pattern in SERVICE_WORDS if pattern.search(words)), None)
        if (
            rule is None
            and re.search(r"\bservice\b|\bpms\b", package, re.I)
            and _NUMBERED_PACKAGE.search(package)
        ):
            rule = ("Regular Service", "numbered_package")
        if rule is not None:
            service = rule[0]
            found["service_type"] = (rule[0], rule[1], True)
    if str(visit.get("settlement_type") or "").strip():
        return found
    billing = str(hints.get("billing") or "")
    paid_by = next((value for value, pattern in BILLING_WORDS if billing and pattern.search(billing)), None)
    if any((_amount(hints.get(k)) or 0) > 0 for k in WARRANTY_HINTS):
        found["settlement_type"] = ("Warranty", "warranty_amount", True)
    elif paid_by is not None:
        found["settlement_type"] = (paid_by, "billing_words", True)
    elif service == "Free Service":
        found["settlement_type"] = ("Free", "free_service", True)
    elif (
        service not in (None, "Accident Repair")
        and not hints.get("billing")
        and any((_amount(visit.get(k)) or 0) > 0 for k in BILLED_AMOUNTS)
    ):
        found["settlement_type"] = ("Customer Paid", "billed", False)
    return found


# --- C3: key work from labelled lines -------------------------------------------------------------------
KEY_WORK = 3
_ACTION_WORDS = {
    "Replaced": "replaced",
    "Repaired": "repaired",
    "Paint Work": "painted",
    "Inspected": "inspected",
}
_ACTION_RANK = ("Replaced", "Repaired", "Paint Work", "Inspected")
_MINOR_WORK = {"Washing & Cleaning", "Other"}  # named last, whatever they cost


def key_work_by_rule(lines: list[Any]) -> list[str]:
    """C3: up to three phrases from the rule-labelled lines ("Engine Oil replaced", "Brake Pads replaced").

    One phrase per component, with its strongest action (replaced > repaired > painted > inspected); the
    components with the highest line amounts first, then in line order, washing and "Other" last. Lines
    needing no component are left out. TO RECONSIDER: the classifier's own key work is used whenever it
    gives one.
    """
    weight: dict[str, float] = {}
    actions: dict[str, set[str]] = {}
    for line in lines:
        if not isinstance(line, dict) or (label := rule_label(line)) is None or not label["component"]:
            continue
        component = str(label["component"])
        weight[component] = weight.get(component, 0.0) + max(_amount(line.get("amount")) or 0.0, 0.0)
        actions.setdefault(component, set()).update([label["action"]] if label["action"] else [])
    order = sorted(weight, key=lambda c: (c in _MINOR_WORK, -weight[c]))  # stable: ties keep line order
    phrases = []
    for component in order[:KEY_WORK]:
        action = next((a for a in _ACTION_RANK if a in actions[component]), None)
        phrases.append(f"{component} {_ACTION_WORDS[action]}" if action else component)
    return phrases


# --- C4: what is left for the classifier ----------------------------------------------------------------
def leftovers(visit: dict[str, Any]) -> dict[str, int]:
    """C4: what the classifier still has to decide for one visit; empty = decided by code, not sent.

    ``{"service_type": 1}`` / ``{"settlement_type": 1}`` when no value map (T10) or visit rule (C2) gave it,
    ``{"lines": n}`` for lines no wording rule (C1) labels. TO RECONSIDER: a skipped visit also gets no
    ``service_package`` read from its text by the model (only the export's own package column).
    """
    left: dict[str, int] = {}
    decided = visit_rules(visit)
    for field in ("service_type", "settlement_type"):
        if not str(visit.get(field) or "").strip() and field not in decided:
            left[field] = 1
    lines = [line for line in visit.get("lines") or [] if isinstance(line, dict)]
    if unlabelled := sum(1 for line in lines if rule_label(line) is None):
        left["lines"] = unlabelled
    return left
