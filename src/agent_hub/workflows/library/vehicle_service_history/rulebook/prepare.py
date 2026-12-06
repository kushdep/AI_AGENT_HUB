"""Rulebook pre-calculation rules (sheet "Data Processing Rules", DP-xx): visits -> validated events.

Every metric reads ``Prepared.events``, never the raw visits, so identity, dedup, date and odometer rules are
applied once. Input visits use the workflow's output shape (``models.ServiceVisit`` as dicts, dates as
YYYY-MM-DD); a stored visit also carries ``id`` and ``event_key``.
"""

from __future__ import annotations

import itertools
from dataclasses import dataclass, field
from datetime import date
from datetime import date as Day  # Event.date shadows the type name inside the class
from typing import Any

REPAIR_RANK = {"Replaced": 3, "Repaired": 2, "Paint Work": 1, "Inspected": 0}
UNMAPPED = (None, "Other")  # DM-016 / DM-022: counted apart, never a component of their own
NOT_A_COMPONENT = (*UNMAPPED, "Washing & Cleaning")


def _day(value: Any) -> date | None:
    if not value:
        return None
    try:
        return date.fromisoformat(str(value)[:10])
    except ValueError:
        return None


def _text(value: Any) -> str:
    return " ".join(str(value or "").split()).upper()


def event_key(visit: dict[str, Any]) -> str:
    """DP-03: dealer (code, else name) + RO; without an RO, dealer + date + odometer (+ invoice number).
    The same RO at two dealers stays two events (QA-004); the same RO re-imported merges (QA-003)."""
    dealer = _text(visit.get("dealer_code")) or _text(visit.get("dealer_name"))
    ro = _text(visit.get("repair_order_number"))
    if ro:
        return f"{dealer}|RO:{ro}"[:200]
    parts = (
        visit.get("service_date") or "",
        visit.get("odometer_reading") or "",
        _text(visit.get("invoice_number")),
    )
    return f"{dealer}|" + "|".join(str(p) for p in parts)[:180]


def component_id(line: dict[str, Any]) -> str | None:
    """DP-19 / CL-12…17 on the workflow taxonomy: component plus body panel or side, so left and right
    (QA-020) and front and rear brake pads stay apart."""
    component = line.get("component")
    if component in NOT_A_COMPONENT:
        return None
    where = line.get("body_panel") or line.get("position")
    return f"{component}|{where}" if where else str(component)


def component_label(line: dict[str, Any]) -> str:
    if line.get("body_panel"):
        return f"Body Panel — {line['body_panel']}"
    return f"{line['component']} ({line['position']})" if line.get("position") else str(line.get("component"))


@dataclass
class Event:
    key: str
    visit_id: str | None
    date: Day | None
    delivery: Day | None
    odometer: int | None
    service_type: str | None
    settlement: str | None
    dealer_key: str | None
    dealer_name: str | None
    dealer_city: str | None
    ro: str | None
    invoice: float | None
    parts: float | None
    labour: float | None
    tax: float | None
    key_work: list[str]
    lines: list[dict[str, Any]]

    def ref(self) -> str:
        return self.visit_id or self.key


@dataclass
class Pair:
    """Two chronologically adjacent dated events (DP-08 / DP-09)."""

    earlier: Event
    later: Event

    @property
    def days(self) -> int:
        assert self.earlier.date and self.later.date
        return (self.later.date - self.earlier.date).days

    @property
    def km(self) -> int | None:
        if self.earlier.odometer is None or self.later.odometer is None:
            return None
        return self.later.odometer - self.earlier.odometer


@dataclass
class Prepared:
    events: list[Event]  # oldest first; undated last (DP-05)
    pairs: list[Pair]  # adjacent dated events
    warnings: list[dict[str, Any]] = field(default_factory=list)
    identity_conflict: bool = False
    coverage: dict[str, int] = field(default_factory=dict)

    @property
    def dated(self) -> list[Event]:
        return [e for e in self.events if e.date is not None]


def warning(
    code: str, severity: str, rule: str, message: str, events: list[Event] | None = None
) -> dict[str, Any]:
    return {
        "code": code,
        "severity": severity,
        "rule": rule,
        "message": message,
        "event_ids": [e.ref() for e in events or []],
    }


def _event(visit: dict[str, Any]) -> Event:
    dealer = _text(visit.get("dealer_code")) or _text(visit.get("dealer_name")) or None
    return Event(
        key=visit.get("event_key") or event_key(visit),
        visit_id=visit.get("id"),
        date=_day(visit.get("service_date")),
        delivery=_day(visit.get("delivery_date")),
        odometer=visit.get("odometer_reading"),
        service_type=visit.get("service_type"),
        settlement=visit.get("settlement_type"),
        dealer_key=dealer,
        dealer_name=visit.get("dealer_name"),
        dealer_city=visit.get("dealer_city"),
        ro=visit.get("repair_order_number"),
        invoice=visit.get("total_invoice_amount"),
        parts=visit.get("total_parts_amount"),
        labour=visit.get("total_labor_amount"),
        tax=visit.get("tax_amount"),
        key_work=list(visit.get("key_work") or []),
        lines=list(visit.get("lines") or []),
    )


def identity_floor(vehicle: dict[str, Any]) -> tuple[date | None, str]:
    """DP-02 / CFG-040: the earliest date a real visit can have, and what it came from."""
    registered = _day(vehicle.get("registration_date"))
    if registered:
        return registered, f"registration date {registered.isoformat()}"
    year = vehicle.get("model_year")
    if isinstance(year, int) and 1980 <= year <= 2100:
        return date(year - 1, 1, 1), f"model year {year}"  # a model-year car can be built the year before
    return None, ""


def prepare(
    vehicle: dict[str, Any], visits: list[dict[str, Any]], cfg: dict[str, Any], cutoff: date
) -> Prepared:
    warnings: list[dict[str, Any]] = []
    # DP-04: one active version per event; a later visit with the same key (a re-upload) replaces it.
    by_key: dict[str, Event] = {}
    for visit in visits:
        event = _event(visit)
        if event.key in by_key:
            warnings.append(
                warning(
                    "DUPLICATE_EVENT",
                    "info",
                    "DP-04",
                    f"Visit {event.ro or event.key} appears twice; the later copy is used.",
                    [event],
                )
            )
        by_key[event.key] = event
    events = list(by_key.values())

    # DP-06: a future date cannot be used for chronology.
    future = [e for e in events if e.date and e.date > cutoff]
    for e in future:
        e.date = None
    if future:
        warnings.append(
            warning(
                "FUTURE_SERVICE_DATE",
                "warning",
                "DP-06",
                f"{len(future)} visit(s) are dated after {cutoff.isoformat()} and are treated as undated.",
                future,
            )
        )

    # DP-05: date, then delivery date, then a stable id; undated visits last.
    events.sort(key=lambda e: (e.date is None, e.date or date.max, e.delivery or date.max, e.key))

    # DP-02 / SC-01 / QA-001-002: visits before the vehicle could exist mean the identity is unresolved.
    floor, why = identity_floor(vehicle)
    early = [e for e in events if floor and e.date and e.date < floor]
    if early:
        warnings.append(
            warning(
                "VISIT_BEFORE_REGISTRATION",
                "critical",
                "DP-02",
                f"{len(early)} visit(s) are dated before the {why}: "
                f"the vehicle identity must be resolved before "
                "the history can be scored (DEC-01).",
                early,
            )
        )
    if not (vehicle.get("vin") or "").strip():
        warnings.append(
            warning(
                "NO_VIN",
                "warning",
                "DP-02",
                "The vehicle has no VIN; visits are joined by registration number only.",
            )
        )

    dated = [e for e in events if e.date]
    pairs = [Pair(a, b) for a, b in itertools.pairwise(dated)]
    # DP-08: decreases (and, once CFG-019 is set, implausible jumps) are flagged, never silently dropped.
    threshold = (cfg.get("odometer") or {}).get("negative_delta_threshold_km") or 0
    drops = [p for p in pairs if p.km is not None and p.km < -threshold]
    for p in drops:
        warnings.append(
            warning(
                "ODOMETER_DECREASE",
                "critical",
                "DP-08",
                f"Odometer went from {p.earlier.odometer:,} km ({p.earlier.date}) to {p.later.odometer:,} km "
                f"({p.later.date}).",
                [p.earlier, p.later],
            )
        )
    limit = (cfg.get("odometer") or {}).get("plausible_km_per_day_limit")
    if limit:
        for p in pairs:
            if p.km is not None and p.days > 0 and p.km / p.days > limit:
                warnings.append(
                    warning(
                        "ODOMETER_JUMP",
                        "warning",
                        "DP-08",
                        f"{p.km:,} km in {p.days} day(s) between {p.earlier.date} and {p.later.date}.",
                        [p.earlier, p.later],
                    )
                )

    lines = [ln for e in events for ln in e.lines]
    coverage = {
        "events": len(events),
        "dated": len(dated),
        "undated": len(events) - len(dated),
        "with_odometer": sum(1 for e in events if e.odometer is not None),
        "with_invoice_amount": sum(1 for e in events if e.invoice is not None),
        "with_part_lines": sum(1 for e in events if any(ln.get("line_type") == "part" for ln in e.lines)),
        "with_labour_lines": sum(1 for e in events if any(ln.get("line_type") == "labour" for ln in e.lines)),
        "unclassified": sum(1 for e in events if not e.service_type),
        "lines": len(lines),
        "unmapped_lines": sum(1 for ln in lines if ln.get("action") and ln.get("component") in UNMAPPED),
        "lines_without_action": sum(1 for ln in lines if ln.get("component") and not ln.get("action")),
        "odometer_decreases": len(drops),
    }
    return Prepared(events, pairs, warnings, identity_conflict=bool(early), coverage=coverage)
