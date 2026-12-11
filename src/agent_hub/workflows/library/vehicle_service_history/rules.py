"""Line labels decided by wording alone, before and instead of the ``classify`` model.

A small local model mislabels lines whose wording already names the component (a 5W30 oil as "Engine", a
speed sensor as "Wheel Alignment & Balancing"). Lines matching a rule here are shown to the model as already
labelled (``batches``), and the rule's label wins over the model's (``assemble``). Generic consumables
(PASTE, BOLT, SCREW, OIL) match nothing and stay with the model, which sees the whole visit.

``label_lines`` labels a whole visit's lines and adds what one line cannot tell: refit labour ("Brake pads,
front removed+reinstalled") is a replacement only when the visit fits a part of that component, else, when
every part on the bill is identified, it was taken off and put back (Inspected); a bare VW "FILTERELEM"
next to the engine oil is the oil filter.

``rule_label`` returns ``None`` for no match, else ``{"component", "action", "body_panel"}``; a line that
needs no component (charges, software checks) gets all three ``None``.

``position_of`` reads the side or end of the car a line names ("BRAKE PAD SET REAR" -> Rear, "Wiper blade LH"
-> LH, "Headlamp front right" -> Front RH), so front and rear brake pads count as different components.
"""

from __future__ import annotations

import re
from collections import Counter
from typing import Any, cast

from agent_hub.workflows.library.vehicle_service_history.models import Position

# (pattern on the lower-cased description, component or None for "no component"). First match wins, so
# the more specific wording comes first.
_RULES: tuple[tuple[str, str | None], ...] = (
    (r"pick ?up|drop (off )?charges|\bgff\b|guided functions?|software update|protective kit", None),
    # Oil-change sundries (VW "PLUG" + "WASHER" = drain plug and its sealing washer), treatments sold with a
    # service, and access labour: none is a component of its own. A cover removed to reach something else is
    # not that thing replaced ("Toothed belt cover remove+install" is not a timing belt job).
    (r"^(plug|washer|seal ?ring|sealing ring)$|\bsyl\b|synthetic lubrication|lub\. spray|engine coat", None),
    (r"belt cover|engine cover", None),
    (r"[05]w[ -]?[234]0(?!\d)|engine oil|edge pro|oil change|magnatec|mag\. ?pro", "Engine Oil"),
    (r"oil filter", "Oil Filter"),
    (r"activated carbon|charcoal filter", "Cabin / AC Filter"),  # before "air filter": a cabin filter
    (r"air ?filter|air cleaner", "Air Filter"),
    (r"dust (and pollen )?filt|pollen ?filt|cabin filter|filter insert with odour", "Cabin / AC Filter"),
    (r"fuel filter|fuel bled", "Fuel Filter"),
    (r"spark ?plug", "Spark Plugs"),
    (r"brake ?fluid", "Brake Fluid"),
    (r"brake ?pads?|brk lining", "Brake Pads"),
    (r"brake ?(discs?|drums?)", "Brake Discs / Drums"),
    (r"gear oil|awd coupling", "Transmission / Gear Oil"),
    (r"antifreeze|coolant|water pump|radiator", "Coolant"),
    (r"battery", "Battery"),
    (r"ribbed ?belt|poly ?v|\bv[- ]?belt|drive belt|fan belt|alternator belt", "Drive Belt"),
    (r"toothed belt|timing (belt|chain)", "Timing Belt / Chain"),
    (r"clutch|flywheel", "Clutch"),
    (r"wishbone|shock ?absor|\bstrut\b|lower arm|link rod|ball joint|coil spring", "Suspension"),
    (r"wheel alignment|wheel balanc|wheel weight|balance wt", "Wheel Alignment & Balancing"),
    (r"\btyres?\b|\btires?\b", "Tyres"),
    (r"wip(er|\.) ?blade", "Wiper Blades"),
    (r"\bbulb\b|tail light|head ?lamp|head ?light|tail lamp|^lights?$", "Lights & Bulbs"),
    (r"speed sensor|wiring|wire set|\bfuse\b|connector", "Electrical"),
    (
        r"wash|clean|saniti[sz]|disinfect|neutrali[sz]er|leather protection|wax spray|windowclea|water bottle"
        r"|bisleri|germ ?kleen|upholstery|surface refinement|polish|d\.?m\.? ?water",
        "Washing & Cleaning",
    ),
    # The service package's own labour line ("Polo Petrol 15000 Maintenance Service"), a general check-up or
    # an inspection fee: the visit's service type says it, it is no component. Last, so "Inspection with oil
    # change" or "Free Inspection Service, tail light remove + reinstall" still name their component first.
    (r"maintenance service|paid service|general check ?up|inspection (service|charges)|\[unlocali", None),
)
_NO_ACTION = ("Washing & Cleaning", "Wheel Alignment & Balancing")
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


# Volkswagen-group part numbers (Skoda, VW, Audi): "5JL 845 011 A", "04E115561T", "000979025EA". The middle
# block is the part's group, so a part number names its component even when the export lists codes and
# descriptions in separate sorted orders (table.pair leaves such codes without a description). The first
# block holds a letter or is 000, so other makes' all-digit numbers do not match.
_VW_PART = re.compile(
    r"^(?=[0-9A-Z]{3}\s?\d)(?:[0-9]*[A-Z][0-9A-Z]*|000)\s?(\d{3})\s?(\d{3})(?:\s?[A-Z]{1,2})?(?:\s[A-Z0-9]{3})?$"
)
# group -> (component, body panel); a body panel only for outside body parts.
_VW_GROUPS: dict[str, tuple[str, str | None]] = {
    "109": ("Timing Belt / Chain", None),
    "115": ("Oil Filter", None),
    "127": ("Fuel Filter", None),
    "129": ("Air Filter", None),
    "141": ("Clutch", None),
    "615": ("Brake Discs / Drums", None),
    "698": ("Brake Pads", None),
    "807": ("Body Panel", "Front Bumper"),  # 807 4xx-7xx: rear bumper (below)
    "823": ("Body Panel", "Bonnet"),
    "827": ("Body Panel", "Tailgate / Boot Lid"),
    "845": ("Glass", None),  # 845 011: windscreen, 845 051: rear window (below)
    "915": ("Battery", None),
    "941": ("Lights & Bulbs", None),
    "945": ("Lights & Bulbs", None),
    "955": ("Wiper Blades", None),
    "959": ("Electrical", None),  # window lifter motor, control units
    "971": ("Electrical", None),
    "972": ("Electrical", None),
    "973": ("Electrical", None),
    "979": ("Electrical", None),  # wiring repair parts
}


def part_group_label(line: dict[str, Any]) -> dict[str, Any] | None:
    """The component a Volkswagen-group part number's group names; None for other numbers."""
    found = _VW_PART.match(str(line.get("part_number") or "").strip().upper())
    if not found or not _is_part(line):
        return None
    group, item = found.groups()
    if group == "819" and item.startswith("6"):  # 819 644 / 653: dust and pollen filter
        return {"component": "Cabin / AC Filter", "action": "Replaced", "body_panel": None}
    if group == "853" and "600" <= item < "680":  # 853 6xx: radiator grille and its badge (68x: lettering)
        return {"component": "Body Panel", "action": "Replaced", "body_panel": "Front Grille"}
    if group not in _VW_GROUPS:
        return None
    component, panel = _VW_GROUPS[group]
    if group == "807" and item[0] in "4567":
        panel = "Rear Bumper"
    if group == "845" and item[:2] in ("01", "05"):
        component, panel = "Body Panel", "Windshield" if item[:2] == "01" else "Rear Windshield"
    return {"component": component, "action": "Replaced", "body_panel": panel}


def rule_label(line: dict[str, Any]) -> dict[str, Any] | None:
    text = _description(line)
    if not text:
        return part_group_label(line)
    for pattern, component in _COMPILED:
        if not pattern.search(text):
            continue
        if component is None:
            return {"component": None, "action": None, "body_panel": None}
        if component in _NO_ACTION:  # balance weights are not a component "replaced"
            action = None
        elif _is_part(line):
            action = "Replaced"
        else:
            action = next((a for p, a in _LABOUR_ACTIONS if p.search(text)), None)
        return {"component": component, "action": action, "body_panel": None}
    return part_group_label(line)  # "5JL807217A COVER": the number names what the word does not


# Refit labour: the part came off and went back on; a part line of the same component makes it a replacement.
_REFIT = re.compile(r"r\s*\+\s*r|remove(d)?\s*\+\s*(re)?install|rem\s*\+\s*reins")
_FILTER_ELEMENT = re.compile(r"^filter ?elem(ent)?$")


def _is_part(line: dict[str, Any]) -> bool:
    return str(line.get("line_type") or "").strip().lower() in _PART_TYPES


def label_lines(lines: list[Any]) -> list[dict[str, Any] | None]:
    """``rule_label`` for each line, corrected by what the rest of the visit shows (see the module notes)."""
    labels = [rule_label(line) if isinstance(line, dict) else None for line in lines]
    parts = [isinstance(line, dict) and _is_part(line) for line in lines]

    def fitted() -> set[str]:
        return {
            lab["component"]
            for lab, part in zip(labels, parts, strict=True)
            if lab and part and lab["component"]
        }

    # Codes and descriptions listed apart (Skoda): once the part numbers name their components, a bare
    # description no rule knows ("HOOD", "COVER") is one of those same parts, not more work for the model.
    coded = [j for j, line in enumerate(lines) if parts[j] and labels[j] and not _description(line)]
    if coded and any(labels[j] and labels[j]["component"] for j in coded):  # type: ignore[index]
        for j, line in enumerate(lines):
            if labels[j] is None and parts[j] and _description(line) and not line.get("part_number"):
                labels[j] = {"component": None, "action": None, "body_panel": None}
    if "Engine Oil" in (done := fitted()) and "Oil Filter" not in done:
        for j, line in enumerate(lines):
            if labels[j] is None and parts[j] and _FILTER_ELEMENT.match(_description(line)):
                labels[j] = {"component": "Oil Filter", "action": "Replaced", "body_panel": None}
    # An unlabelled part ("SENSOR") may be the one the refit labour fitted: then the labour stays Replaced.
    if any(lab is None and part for lab, part in zip(labels, parts, strict=True)):
        return labels
    done = fitted()
    for j, line in enumerate(lines):
        lab = labels[j]
        if (
            lab
            and lab["action"] == "Replaced"
            and not parts[j]
            and lab["component"] not in done
            and _REFIT.search(_description(line))
        ):
            labels[j] = {**lab, "action": "Inspected"}
    return labels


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
        re.compile(
            r"\b(?:running|general|routine|mechanical) repairs?\b|\bbreak ?down\b|\btow(?:ed|ing)?\b", re.I
        ),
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


# Who paid, read from the complaint and line wording when no billing column says it (Skoda "REMOVE/REFITTING
# CHARGES AS PER INS.", "ACC JOB AS PER INS (ICICI), CLAIM NO - MOT17031438"; "Paid Service with SMP Claim":
# the customer's prepaid Service Maintenance Package, so the customer paid, not the maker's warranty).
_TEXT_BILLING: tuple[tuple[str, re.Pattern[str]], ...] = (
    (
        "Insurance Claim",
        re.compile(
            r"\bas per ins\b|\binsurance\b|\bins(?:urance)?\.? claim\b|\bclaim no\b|\bins\.? liab", re.I
        ),
    ),
    ("Customer Paid", re.compile(r"\bsmp\b", re.I)),
)


def _text_billing(visit: dict[str, Any]) -> str | None:
    texts = [str(visit.get("customer_complaint") or "")] + [
        str(line.get("operation_description") or line.get("part_description") or "")
        for line in visit.get("lines") or []
        if isinstance(line, dict)
    ]
    words = " | ".join(t for t in texts if t)
    return next((value for value, pattern in _TEXT_BILLING if words and pattern.search(words)), None)


def billing_of(text: Any) -> str | None:
    """The settlement type a billing word names ("Warranty", "Insurance", "Customer Paid", "FOC")."""
    words = str(text or "")
    return next((value for value, pattern in BILLING_WORDS if words and pattern.search(words)), None)


def _lines_billing(visit: dict[str, Any]) -> str | None:
    """The billing most of the visit's lines print (Citroën "Issue Type"); None when no line prints one."""
    found = Counter(
        b
        for line in visit.get("lines") or []
        if isinstance(line, dict) and (b := billing_of(line.get("billing_type")))
    )
    return found.most_common(1)[0][0] if found else None


def _amount(value: Any) -> float | None:
    try:
        return float(str(value).replace(",", "").strip())
    except (TypeError, ValueError):
        return None


_REPAIRS = ("Major Repair", "Accident Repair")
_NO_REPAIR = (None, "Washing & Cleaning")


def _no_repair_work(visit: dict[str, Any]) -> bool:
    """Every line is labelled, and only washing, cleaning, checks or charges: no component was worked on."""
    lines = [line for line in visit.get("lines") or [] if isinstance(line, dict)]
    labels = label_lines(lines)
    return bool(lines) and all(lab is not None and lab["component"] in _NO_REPAIR for lab in labels)


def visit_rules(visit: dict[str, Any]) -> dict[str, tuple[str, str, bool]]:
    """C2: ``{field: (value, rule, strong)}`` for the visit classes the record decides by itself.

    Only fields the export left empty are decided (a value-map value from T10 stays as it is), with one
    exception: a repair (or untyped) visit whose lines are all washing, cleaning, checks or charges -> Other
    (``no_repair_work``), whatever the export says.
    - service type, from the package or the workshop's service category (``SERVICE_WORDS``): a free service
      -> Free Service (``free_package``), a campaign or recall -> Other, body and paint -> Accident Repair,
      a running repair or a towed vehicle -> Major Repair, a paid or preventive maintenance service ->
      Regular Service; else a numbered or km service ("3rd Service", "30,000 km") -> Regular Service
      (``numbered_package``);
    - settlement type: a warranty amount above 0 -> Warranty (``warranty_amount``); an invoice total under 1
      -> Free (``nothing_billed``); the workshop's billing
      words (``BILLING_WORDS``: warranty, insurance, free, paid), else the billing most lines print, else
      a warranty or insurance word in the
      service category; a free service -> Free (``free_service``, also when its billing says warranty);
      else, with no billing word, a known service type other than Accident Repair and an amount billed ->
      Customer Paid (``billed``, weak: an insurer may still be billed).
    """
    found: dict[str, tuple[str, str, bool]] = {}
    raw_hints = visit.get("hints")
    hints: dict[str, Any] = raw_hints if isinstance(raw_hints, dict) else {}
    service = str(visit.get("service_type") or "").strip() or None
    if service in (None, *_REPAIRS) and _no_repair_work(visit):
        # Beats even the export's own type: a "General Repair" order that only washed the car is no repair.
        service = "Other"
        found["service_type"] = ("Other", "no_repair_work", True)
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
    paid_by = billing_of(hints.get("billing")) or _lines_billing(visit)
    if paid_by is None and (category := str(hints.get("service_category") or "")):
        # A category that names its payer ("BP / Insurance Claim", "Warranty Repair") settles it too.
        paid_by = next((v for v, pattern in BILLING_WORDS[:2] if pattern.search(category)), None)
    if paid_by is None and service != "Free Service":  # "FIRST FREE SERVICE UNDER SMP" stays free
        paid_by = _text_billing(visit)
    total = _amount(visit.get("total_invoice_amount"))
    if any((_amount(hints.get(k)) or 0) > 0 for k in WARRANTY_HINTS):
        found["settlement_type"] = ("Warranty", "warranty_amount", True)
    elif total is not None and 0 <= total < 1:  # nothing billed (paise left by rounding): no one paid
        found["settlement_type"] = ("Free", "nothing_billed", True)
    elif service == "Free Service" and paid_by in (None, "Free", "Warranty"):
        # The maker pays a free service's labour as warranty (Citroën "SupplyLbr ... Warranty"): still free.
        found["settlement_type"] = ("Free", "free_service", True)
    elif paid_by is not None:
        found["settlement_type"] = (paid_by, "billing_words", True)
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
    for line, label in zip(lines, label_lines(lines), strict=True):
        if label is None or not label["component"]:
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
    if unlabelled := sum(1 for label in label_lines(lines) if label is None):
        left["lines"] = unlabelled
    return left
