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
