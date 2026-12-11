"""Rulebook derived metrics (sheet "Derived Metric Rules", DM-001…046) over prepared events.

Every result has the DP-34 shape: ``{rule, key, value, unit, status, reason, ...}`` with status ``ok``,
``partial`` (a value from incomplete data, labelled so), or ``unavailable`` (no value, with the reason).
Values are unrounded (DP-30); the PDF rounds for display. Missing is never turned into 0 (DP-11, DP-35).
"""

from __future__ import annotations

import itertools
from collections import Counter, OrderedDict
from datetime import date
from typing import Any

from agent_hub.workflows.library.vehicle_service_history.rulebook.prepare import (
    REPAIR_RANK,
    UNMAPPED,
    Event,
    Prepared,
    component_id,
    component_label,
)

ROUTINE = ("Regular Service", "Free Service")
VIEWS = ("front", "rear", "left", "right", "top")
NO_BODY_WORK = "No recorded body work in available records"  # DP-26 / DEC-19: never "no damage"


def result(
    rule: str,
    key: str,
    value: Any = None,
    *,
    unit: str | None = None,
    status: str = "ok",
    reason: str | None = None,
    **extra: Any,
) -> dict[str, Any]:
    return {
        "rule": rule,
        "key": key,
        "value": value,
        "unit": unit,
        "status": status,
        "reason": reason,
        **extra,
    }


def unavailable(rule: str, key: str, reason: str, unit: str | None = None) -> dict[str, Any]:
    return result(rule, key, None, unit=unit, status="unavailable", reason=reason)


def _known(values: list[float | None]) -> tuple[float, int]:
    known = [v for v in values if v is not None]
    return float(sum(known)), len(known)


def _money_total(rule: str, key: str, events: list[Event], attr: str, what: str) -> dict[str, Any]:
    """DM-017 / DM-037-039: sum once per event; unknown amounts make it partial, never 0 (DP-11)."""
    total, known = _known([getattr(e, attr) for e in events])
    if not events:
        return result(rule, key, 0.0, unit="INR", reason=None)
    if known == 0:
        return unavailable(
            rule, key, f"No {what} amount is recorded for these {len(events)} visit(s).", "INR"
        )
    missing = len(events) - known
    return result(
        rule,
        key,
        total,
        unit="INR",
        status="partial" if missing else "ok",
        reason=f"{missing} of {len(events)} visit(s) have no {what} amount" if missing else None,
        known_events=known,
        events=len(events),
    )


def _event_row(e: Event) -> dict[str, Any]:
    return {
        "event_id": e.ref(),
        "service_date": e.date.isoformat() if e.date else None,
        "odometer": e.odometer,
        "service_type": e.service_type,
        "key_work": e.key_work,
        "dealer_name": e.dealer_name,
        "dealer_city": e.dealer_city,
        "settlement_type": e.settlement,
        # Who paid lines other than the visit's payer (a warranty part on a customer-paid visit).
        "line_billing": sorted({b for ln in e.lines if (b := ln.get("billing_type")) and b != e.settlement}),
        "repair_order_number": e.ro,
        "total_invoice_amount": e.invoice,
        "total_parts_amount": e.parts,
        "total_labor_amount": e.labour,
    }


def _line_sum(lines: list[dict[str, Any]], line_type: str) -> tuple[float | None, bool]:
    """Sum of the direct line amounts of one type; (None, ...) when there are no such lines (DM-029/030)."""
    typed = [ln for ln in lines if ln.get("line_type") == line_type]
    if not typed:
        return None, False
    total, known = _known([ln.get("amount") for ln in typed])
    return (total if known else None), known < len(typed)


def interventions(events: list[Event], actions: tuple[str, ...]) -> list[dict[str, Any]]:
    """DM-027…031: one row per (event, component); several lines on one component in one visit are one
    intervention (DP-21, QA-019). The row keeps every action (DM-028) and the strongest as ``action``."""
    rows: list[dict[str, Any]] = []
    for e in events:
        groups: OrderedDict[str, list[dict[str, Any]]] = OrderedDict()
        for ln in e.lines:
            cid = component_id(ln)
            if cid is not None and ln.get("action") in actions:
                groups.setdefault(cid, []).append(ln)
        for cid, lines in groups.items():
            acts = sorted({ln["action"] for ln in lines}, key=lambda a: -REPAIR_RANK.get(a, 0))
            parts, parts_partial = _line_sum(lines, "part")
            labour, labour_partial = _line_sum(lines, "labour")
            costed = [x for x in (parts, labour) if x is not None]
            first = lines[0]
            billed = Counter(b for ln in lines if (b := ln.get("billing_type")))
            rows.append(
                {
                    **_event_row(e),
                    # The component's own lines say who paid it when they print it; else the visit's payer.
                    "settlement_type": billed.most_common(1)[0][0] if billed else e.settlement,
                    "component_id": cid,
                    "component": first.get("component"),
                    "label": component_label(first),
                    "body_panel": first.get("body_panel"),
                    "position": first.get("position"),
                    "view": next((ln.get("view") for ln in lines if ln.get("view")), None),
                    "actions": acts,
                    "action": acts[0],
                    "parts_amount": parts,
                    "labour_amount": labour,
                    "total_amount": sum(costed) if costed else None,
                    # DM-031: a component's cost is never the whole bill; unnamed amounts stay unallocated.
                    "cost_status": "unavailable"
                    if not costed
                    else "partial"
                    if parts_partial or labour_partial
                    else "ok",
                }
            )
    return rows


def compute(p: Prepared, cfg: dict[str, Any]) -> dict[str, dict[str, Any]]:
    repairs_cfg = cfg.get("repairs") or {}
    repair_types = tuple(repairs_cfg.get("repair_classification_scope") or ())
    actions = tuple(repairs_cfg.get("intervention_actions") or ("Replaced", "Repaired", "Paint Work"))
    fluids = set((cfg.get("parts") or {}).get("fluid_components") or ())
    events, dated, cov = p.events, p.dated, p.coverage
    m: dict[str, dict[str, Any]] = {}

    def put(r: dict[str, Any]) -> None:
        m[r["rule"]] = r

    n = len(events)
    # ---- page 2: service summary -------------------------------------------------------------------
    put(
        result("DM-001", "total_services", n) if n else unavailable("DM-001", "total_services", "No records.")
    )
    with_km = [e for e in dated if e.odometer is not None]
    first, latest_km = (with_km[0], with_km[-1]) if with_km else (None, None)
    if first and latest_km:
        put(
            result(
                "DM-002",
                "first_odometer",
                first.odometer,
                unit="km",
                event_id=first.ref(),
                status="ok" if first is dated[0] else "partial",
                reason=None if first is dated[0] else "The first dated visit has no odometer reading.",
            )
        )
        put(
            result(
                "DM-003",
                "latest_odometer",
                latest_km.odometer,
                unit="km",
                event_id=latest_km.ref(),
                status="ok" if latest_km is dated[-1] else "partial",
                reason=None
                if latest_km is dated[-1]
                else "The latest visit has no odometer; this is the latest reading.",
            )
        )
    else:
        for rule, key in (("DM-002", "first_odometer"), ("DM-003", "latest_odometer")):
            put(unavailable(rule, key, "No dated visit has an odometer reading.", "km"))

    # DM-004: adjacent pairs only, no bridging over a visit without km (DEC-15).
    km_pairs = [x.km for x in p.pairs if x.km is not None]
    good = [k for k in km_pairs if k >= 0]
    skipped = len(p.pairs) - len(good)
    if good:
        put(
            result(
                "DM-004",
                "average_service_interval_km",
                sum(good) / len(good),
                unit="km",
                numerator=sum(good),
                denominator=len(good),
                status="partial" if skipped else "ok",
                reason=f"{skipped} of {len(p.pairs)} intervals left out (no reading or a decrease)"
                if skipped
                else None,
            )
        )
    else:
        put(
            unavailable(
                "DM-004", "average_service_interval_km", "Fewer than two comparable odometer readings.", "km"
            )
        )

    if len(dated) >= 2:
        days = (dated[-1].date - dated[0].date).days  # type: ignore[operator]
        put(
            result(
                "DM-005",
                "history_span_days",
                days,
                unit="days",
                first_date=dated[0].date.isoformat(),  # type: ignore[union-attr]
                latest_date=dated[-1].date.isoformat(),  # type: ignore[union-attr]
            )
        )
    elif dated:
        put(result("DM-005", "history_span_days", 0, unit="days", reason="Single recorded visit."))
    else:
        put(unavailable("DM-005", "history_span_days", "No dated visits.", "days"))

    latest = dated[-1] if dated else None
    if latest is None:
        for rule, key in (
            ("DM-006", "latest_service_date"),
            ("DM-007", "latest_service_odometer"),
            ("DM-008", "latest_service_type"),
            ("DM-009", "latest_service_centre"),
            ("DM-010", "latest_work_performed"),
        ):
            put(unavailable(rule, key, "No dated visits."))
    else:
        put(result("DM-006", "latest_service_date", latest.date.isoformat(), event_id=latest.ref()))  # type: ignore[union-attr]
        put(
            result("DM-007", "latest_service_odometer", latest.odometer, unit="km")
            if latest.odometer is not None
            else unavailable(
                "DM-007", "latest_service_odometer", "The latest visit has no odometer reading.", "km"
            )
        )
        put(
            result(
                "DM-008",
                "latest_service_type",
                latest.service_type or "Not classified",
                status="ok" if latest.service_type else "partial",
                reason=None if latest.service_type else "The latest visit is not classified.",
            )
        )
        centre = ", ".join(x for x in (latest.dealer_name, latest.dealer_city) if x)
        put(
            result("DM-009", "latest_service_centre", centre)
            if centre
            else unavailable("DM-009", "latest_service_centre", "The latest visit names no workshop.")
        )
        top = int(repairs_cfg.get("latest_work_lines") or 3)
        work = (
            latest.key_work[:top]
            or list(
                OrderedDict.fromkeys(
                    ln.get("operation_description") or ln.get("part_description")
                    for ln in latest.lines
                    if ln.get("action") in actions
                    and (ln.get("operation_description") or ln.get("part_description"))
                )
            )[:top]
        )
        put(
            result("DM-010", "latest_work_performed", work)
            if work
            else unavailable("DM-010", "latest_work_performed", "Work details unavailable.")
        )

    total = _money_total("DM-017", "total_service_cost", events, "invoice", "invoice")
    put(total)
    # DM-011: the PDF divides the known spend by all visits (7,582.50); the costed-only average is kept too.
    if total["value"] is None or not n:
        put(unavailable("DM-011", "average_service_cost", total["reason"] or "No records.", "INR"))
    else:
        known = total.get("known_events", n)
        put(
            result(
                "DM-011",
                "average_service_cost",
                total["value"] / n,
                unit="INR",
                numerator=total["value"],
                denominator=n,
                status=total["status"],
                reason=total["reason"],
                average_of_costed_visits=total["value"] / known if known else None,
            )
        )

    if first and latest_km and latest_km is not first:
        distance = latest_km.odometer - first.odometer  # type: ignore[operator]
        put(
            result("DM-013", "total_distance_km", distance, unit="km")
            if distance >= 0
            else unavailable(
                "DM-013",
                "total_distance_km",
                "The latest reading is below the first (odometer anomaly).",
                "km",
            )
        )
    else:
        put(unavailable("DM-013", "total_distance_km", "Fewer than two dated odometer readings.", "km"))
    distance_value = m["DM-013"]["value"]
    if total["value"] is None or not distance_value:
        put(
            unavailable("DM-012", "cost_per_km", "Needs a recorded cost and a distance above 0 km.", "INR/km")
        )
    else:
        put(
            result(
                "DM-012",
                "cost_per_km",
                total["value"] / distance_value,
                unit="INR/km",
                numerator=total["value"],
                denominator=distance_value,
                status=total["status"],
                reason=total["reason"],
            )
        )

    # DM-014: same-day pairs are left out of the day average (CFG-036 EXCLUDE_ZERO_DAY, DEC-16).
    gaps = [x.days for x in p.pairs]
    positive = [g for g in gaps if g > 0]
    if positive:
        zero = len(gaps) - len(positive)
        put(
            result(
                "DM-014",
                "average_service_interval_days",
                sum(positive) / len(positive),
                unit="days",
                numerator=sum(positive),
                denominator=len(positive),
                status="partial" if zero else "ok",
                reason=f"{zero} same-day interval(s) left out" if zero else None,
            )
        )
    else:
        put(
            unavailable(
                "DM-014", "average_service_interval_days", "Fewer than two visits on different dates.", "days"
            )
        )

    # DM-015 / DM-016: replaced parts; fluids are not parts (QA-018); a missing quantity is not 1.
    replaced = [ln for e in events for ln in e.lines if ln.get("action") == "Replaced"]
    part_lines = [
        ln
        for ln in replaced
        if ln.get("line_type") == "part" and component_id(ln) and ln.get("component") not in fluids
    ]
    qty, known_qty = _known([ln.get("part_quantity") for ln in part_lines])
    if not cov.get("lines"):
        put(unavailable("DM-015", "total_parts_replaced", "No labour or part lines are recorded."))
    elif part_lines and not known_qty:  # no quantity anywhere: a sum of 0 would read as "no parts"
        put(
            unavailable(
                "DM-015",
                "total_parts_replaced",
                f"{len(part_lines)} replaced part line(s) are recorded, none with a quantity.",
            )
        )
    else:
        missing = len(part_lines) - known_qty
        put(
            result(
                "DM-015",
                "total_parts_replaced",
                qty,
                status="partial" if missing else "ok",
                reason=f"{missing} replaced part line(s) have no quantity" if missing else None,
                part_lines=len(part_lines),
            )
        )
    unique = {component_id(ln) for ln in replaced if component_id(ln)}
    unmapped = sum(1 for ln in replaced if ln.get("component") in UNMAPPED)
    put(
        result("DM-016", "unique_components_replaced", len(unique), unmapped_replacements=unmapped)
        if cov.get("lines")
        else unavailable("DM-016", "unique_components_replaced", "No labour or part lines are recorded.")
    )

    unknown_dealer = sum(1 for e in events if not e.dealer_key)
    centres = {e.dealer_key for e in events if e.dealer_key}
    put(
        result(
            "DM-018",
            "distinct_service_centres",
            len(centres),
            status="partial" if unknown_dealer else "ok",
            reason=f"{unknown_dealer} visit(s) name no workshop" if unknown_dealer else None,
        )
        if centres
        else unavailable("DM-018", "distinct_service_centres", "No visit names a workshop.")
    )

    by_type: OrderedDict[str, int] = OrderedDict(
        (t, 0) for t in ("Regular Service", "Free Service", "Major Repair", "Accident Repair", "Other")
    )
    for e in events:
        label = e.service_type or "Unclassified"
        by_type[label] = by_type.get(label, 0) + 1
    put(
        result(
            "DM-019",
            "service_type_distribution",
            dict(by_type),
            accident_or_major=by_type["Major Repair"] + by_type["Accident Repair"],
            status="partial" if cov["unclassified"] else "ok",
            reason=f"{cov['unclassified']} visit(s) unclassified" if cov["unclassified"] else None,
        )
    )

    # ---- page 3: timeline (DM-020), newest first, undated rows in their own bucket ----------------------
    rows = [_event_row(e) for e in reversed(dated)]
    for row in rows:
        row["year"] = int(row["service_date"][:4])
    put(result("DM-020", "timeline", rows, undated=[_event_row(e) for e in events if e.date is None]))

    # ---- page 4: repair and component intelligence -------------------------------------------------------
    repair_events = [e for e in events if e.service_type in repair_types]
    unclassified = cov["unclassified"]
    note = f"{unclassified} visit(s) unclassified and not counted" if unclassified else None
    status = "partial" if unclassified else "ok"
    put(result("DM-021", "total_repair_events", len(repair_events), status=status, reason=note))
    register = interventions(events, actions)
    unmapped_lines = cov["unmapped_lines"]
    put(
        result(
            "DM-022",
            "distinct_components_with_intervention",
            len({r["component_id"] for r in register}),
            unmapped_lines=unmapped_lines,
        )
    )
    put(
        result(
            "DM-023",
            "routine_maintenance_events",
            sum(1 for e in events if e.service_type in ROUTINE),
            status=status,
            reason=note,
        )
    )
    put(result("DM-024", "non_routine_repair_events", len(repair_events), status=status, reason=note))
    scope = repair_events if repairs_cfg.get("parts_labour_event_scope", "REPAIRS") == "REPAIRS" else events
    put(
        result(
            "DM-025",
            "events_with_parts_records",
            sum(1 for e in scope if any(ln.get("line_type") == "part" for ln in e.lines)),
            scope="repair events" if scope is repair_events else "all visits",
        )
    )
    put(
        result(
            "DM-026",
            "events_with_labour_records",
            sum(1 for e in scope if any(ln.get("line_type") == "labour" for ln in e.lines)),
            scope="repair events" if scope is repair_events else "all visits",
        )
    )
    by_event: dict[str, list[dict[str, Any]]] = {}
    for row in register:
        by_event.setdefault(row["event_id"], []).append(row)
    unallocated = {}
    for e in events:
        allocated = sum(r["total_amount"] or 0 for r in by_event.get(e.ref(), []))
        if e.invoice is not None:
            unallocated[e.ref()] = round(e.invoice - allocated, 2)
    put(
        result(
            "DM-027",
            "component_register",
            list(reversed(register)),
            unallocated_by_event=unallocated,
            rules=["DM-027", "DM-028", "DM-029", "DM-030", "DM-031"],
        )
    )

    # DM-032…036: components with two or more interventions, in date order.
    groups: OrderedDict[str, list[dict[str, Any]]] = OrderedDict()
    for row in register:
        groups.setdefault(row["component_id"], []).append(row)
    patterns = []
    for cid, items in groups.items():
        if len(items) < 2:
            continue
        odos = [r["odometer"] for r in items]
        patterns.append(
            {
                "component_id": cid,
                "label": items[0]["label"],
                "count": len(items),
                "dates": [r["service_date"] for r in items],
                "odometers": odos,
                "mileage_between": [
                    b - a if a is not None and b is not None else None for a, b in itertools.pairwise(odos)
                ],
                "actions": [r["action"] for r in items],
                "billing": [r["settlement_type"] or "Unknown" for r in items],
                "event_ids": [r["event_id"] for r in items],
            }
        )
    patterns.sort(key=lambda x: -x["count"])
    put(
        result(
            "DM-032",
            "repeat_repair_patterns",
            patterns,
            interventions_per_component={g[0]["label"]: len(g) for g in groups.values()},
            rules=["DM-032", "DM-033", "DM-034", "DM-035", "DM-036"],
        )
    )

    # ---- page 5: repair expenditure (repairs only) ---------------------------------------------------------
    rep_total = _money_total("DM-037", "repair_total_expenditure", repair_events, "invoice", "invoice")
    rep_total["events"] = [_event_row(e) for e in reversed(repair_events)]
    put(rep_total)
    put(_money_total("DM-038", "repair_parts_cost", repair_events, "parts", "parts"))
    put(_money_total("DM-039", "repair_labour_cost", repair_events, "labour", "labour"))
    if not repair_events:
        put(unavailable("DM-040", "average_repair_cost", "No repair events.", "INR"))
        put(unavailable("DM-041", "highest_repair_amount", "No repair events.", "INR"))
        put(unavailable("DM-042", "highest_repair_event", "No repair events."))
    elif rep_total["value"] is None:
        for rule, key in (
            ("DM-040", "average_repair_cost"),
            ("DM-041", "highest_repair_amount"),
            ("DM-042", "highest_repair_event"),
        ):
            put(unavailable(rule, key, rep_total["reason"]))
    else:
        put(
            result(
                "DM-040",
                "average_repair_cost",
                rep_total["value"] / len(repair_events),
                unit="INR",
                numerator=rep_total["value"],
                denominator=len(repair_events),
                status=rep_total["status"],
                reason=rep_total["reason"],
            )
        )
        top_event = max(
            (e for e in repair_events if e.invoice is not None),
            key=lambda e: (e.invoice or 0.0, e.date or date.min),
        )
        put(
            result(
                "DM-041",
                "highest_repair_amount",
                top_event.invoice,
                unit="INR",
                event_id=top_event.ref(),
                status=rep_total["status"],
                reason=rep_total["reason"],
            )
        )
        put(result("DM-042", "highest_repair_event", _event_row(top_event)))

    # ---- page 6: accident and body (DM-043…046) ------------------------------------------------------------
    body = [r for r in register if r["body_panel"]]
    put(result("DM-043", "body_repair_events", len({r["event_id"] for r in body})))
    by_view: dict[str, list[dict[str, Any]]] = {v: [] for v in VIEWS}
    not_mapped: list[dict[str, Any]] = []
    panels: OrderedDict[str, dict[str, Any]] = OrderedDict()
    for r in body:
        entry = panels.setdefault(
            r["body_panel"],
            {"panel": r["body_panel"], "actions": [], "event_ids": [], "dates": [], "view": r["view"]},
        )
        entry["actions"] += [a for a in r["actions"] if a not in entry["actions"]]
        entry["event_ids"].append(r["event_id"])
        entry["dates"].append(r["service_date"])
    for entry in panels.values():
        (by_view.get(entry["view"], not_mapped)).append(entry)
    put(result("DM-044", "body_panels_by_view", by_view, location_not_mapped=not_mapped))
    put(
        result(
            "DM-045",
            "panel_work_type",
            [
                {"panel": e["panel"], "actions": e["actions"], "conflicting": len(e["actions"]) > 1}
                for e in panels.values()
            ],
        )
    )
    if not events:
        put(unavailable("DM-046", "views_without_body_work", "Insufficient records."))
    else:
        put(
            result(
                "DM-046",
                "views_without_body_work",
                {v: NO_BODY_WORK for v, items in by_view.items() if not items},
            )
        )
    return m
