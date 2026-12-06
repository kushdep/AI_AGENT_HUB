"""Rulebook health score (sheet "Score Engine Rules", SC-01…17 -> DM-047…054).

Each dimension runs only when its Configuration Master values are set; otherwise it is ``not_scorable`` and
names the CFG keys it waits for, so no score is invented (START HERE note 5). Missing records never lower a
score by themselves, and absence of repairs never earns a perfect one without the coverage check (SC-13).
"""

from __future__ import annotations

import itertools
from datetime import date
from typing import Any

from agent_hub.workflows.library.vehicle_service_history.rulebook.metrics import (
    ROUTINE,
    interventions,
    result,
)
from agent_hub.workflows.library.vehicle_service_history.rulebook.prepare import Prepared

DAYS_PER_MONTH = 30.4375
DIMENSIONS = (  # rule, key, config section, weight key, contribution rule
    ("DM-047", "maintenance_consistency", "maintenance", "maintenance_weight", "DM-050"),
    ("DM-048", "odometer_consistency", "odometer", "odometer_weight", "DM-051"),
    ("DM-049", "repair_indicators", "repair", "repair_weight", "DM-052"),
)


def _clamp(value: float) -> float:
    return max(0.0, min(100.0, value))  # QA-038: a dimension is always within 0-100


def not_scorable(rule: str, key: str, reason: str) -> dict[str, Any]:
    return result(rule, key, None, unit="points", status="not_scorable", reason=reason)


def _missing(section: dict[str, Any], keys: tuple[str, ...]) -> list[str]:
    return [k for k in keys if section.get(k) is None]


def _schedule(vehicle: dict[str, Any], schedules: list[dict[str, Any]]) -> dict[str, Any] | None:
    """SC-02: the most specific schedule for the make, model and fuel (a null model or fuel matches any)."""

    def same(a: Any, b: Any) -> bool:
        return a is None or (b is not None and str(a).casefold() == str(b).casefold())

    fits = [
        s
        for s in schedules
        if same(s.get("make"), vehicle.get("make"))
        and s.get("make")
        and same(s.get("model"), vehicle.get("model"))
        and same(s.get("fuel_type"), vehicle.get("fuel_type"))
    ]
    return max(fits, key=lambda s: (s.get("model") is not None, s.get("fuel_type") is not None), default=None)


def maintenance(p: Prepared, vehicle: dict[str, Any], cfg: dict[str, Any]) -> dict[str, Any]:
    rule, key = "DM-047", "maintenance_consistency"
    schedule = _schedule(vehicle, cfg.get("schedules") or [])
    if schedule is None:
        return not_scorable(
            rule,
            key,
            f"No OEM service schedule for {vehicle.get('make') or 'this make'} "
            f"{vehicle.get('model') or ''} (CFG-007…009, DEC-02).".replace("  ", " "),
        )
    need = (
        "km_grace",
        "day_grace",
        "km_delay_penalty_slope",
        "days_delay_penalty_slope",
        "interval_penalty_cap",
        "min_valid_intervals",
    )
    if missing := _missing(cfg, need):
        return not_scorable(rule, key, f"Not approved yet: {', '.join(missing)} (DEC-03).")
    km_step, day_step = schedule["interval_km"], schedule["interval_months"] * DAYS_PER_MONTH
    routine = [e for e in p.dated if e.service_type in ROUTINE and e.odometer is not None]
    penalties = []
    for a, b in itertools.pairwise(routine):  # SC-03…05 between consecutive maintenance visits
        km_over = max(0.0, b.odometer - a.odometer - km_step - cfg["km_grace"])  # type: ignore[operator]
        day_over = max(0.0, (b.date - a.date).days - day_step - cfg["day_grace"])  # type: ignore[operator]
        points = min(
            cfg["interval_penalty_cap"],
            cfg["km_delay_penalty_slope"] * km_over / km_step
            + cfg["days_delay_penalty_slope"] * day_over / day_step,
        )
        if points:
            penalties.append(
                {"event_ids": [a.ref(), b.ref()], "km_over": km_over, "days_over": day_over, "points": points}
            )
    intervals = max(0, len(routine) - 1)
    if intervals < cfg["min_valid_intervals"]:  # SC-06: too little history is a coverage gap, not a penalty
        return not_scorable(
            rule, key, f"{intervals} maintenance interval(s); at least {cfg['min_valid_intervals']} needed."
        )
    return result(
        rule,
        key,
        _clamp(100 - sum(x["points"] for x in penalties)),
        unit="points",
        penalties=penalties,
        intervals=intervals,
    )


def odometer(p: Prepared, cfg: dict[str, Any]) -> dict[str, Any]:
    rule, key = "DM-048", "odometer_consistency"
    readings = [e for e in p.dated if e.odometer is not None]
    anomalies = []
    threshold, limit = cfg.get("negative_delta_threshold_km") or 0, cfg.get("plausible_km_per_day_limit")
    for x in p.pairs:  # SC-07…09
        if x.km is None:
            continue
        if x.km < -threshold:
            kind = "rollback"
        elif limit and x.days > 0 and x.km / x.days > limit:
            kind = "jump"
        elif x.days == 0 and x.km != 0:
            kind = "conflict"
        else:
            continue
        anomalies.append(
            {"kind": kind, "event_ids": [x.earlier.ref(), x.later.ref()], "km": x.km, "days": x.days}
        )
    need = (
        "min_observations",
        "plausible_km_per_day_limit",
        "rollback_penalty",
        "jump_penalty",
        "conflict_penalty",
        "penalty_cap",
    )
    if missing := _missing(cfg, need):
        out = not_scorable(rule, key, f"Not approved yet: {', '.join(missing)} (DEC-04).")
        return out | {"anomalies": anomalies}  # still shown: detection needs no approval
    if len(readings) < cfg["min_observations"]:
        return not_scorable(
            rule,
            key,
            f"{len(readings)} dated odometer reading(s); at least {cfg['min_observations']} needed.",
        )
    points = sum(cfg[f"{a['kind']}_penalty"] for a in anomalies)
    return result(
        rule, key, _clamp(100 - min(cfg["penalty_cap"], points)), unit="points", anomalies=anomalies
    )


def repair(p: Prepared, cfg: dict[str, Any], repairs_cfg: dict[str, Any]) -> dict[str, Any]:
    rule, key = "DM-049", "repair_indicators"
    need = (
        "base_severity_penalty_by_class",
        "repeat_window_km",
        "repeat_window_days",
        "repeat_intervention_penalty",
        "min_intervention_coverage",
        "penalty_cap",
    )
    if missing := _missing(cfg, need):
        return not_scorable(rule, key, f"Not approved yet: {', '.join(missing)} (DEC-05, DEC-13).")
    events = p.events
    detailed = sum(1 for e in events if e.lines)
    coverage = detailed / len(events) if events else 0.0
    if coverage < cfg["min_intervention_coverage"]:  # SC-13: missing detail is not a healthy history
        return not_scorable(rule, key, f"Only {detailed} of {len(events)} visit(s) have line detail.")
    scope = tuple(repairs_cfg.get("repair_classification_scope") or ())
    severity = [
        {
            "event_id": e.ref(),
            "class": e.service_type,
            "points": cfg["base_severity_penalty_by_class"].get(e.service_type, 0),
        }
        for e in events
        if e.service_type in scope
    ]
    wear = set(cfg.get("routine_wear_exclusions") or ())
    rows = [
        r
        for r in interventions(events, tuple(repairs_cfg.get("intervention_actions") or ()))
        if r["component"] not in wear and r["service_type"] in scope and r["service_date"]
    ]
    repeats = []
    last: dict[str, dict[str, Any]] = {}
    for r in sorted(rows, key=lambda r: r["service_date"]):  # SC-12: early repeat of the same component
        prev = last.get(r["component_id"])
        if prev is not None:
            days = (date.fromisoformat(r["service_date"]) - date.fromisoformat(prev["service_date"])).days
            km = (
                r["odometer"] - prev["odometer"]
                if r["odometer"] is not None and prev["odometer"] is not None
                else None
            )
            if days <= cfg["repeat_window_days"] or (km is not None and km <= cfg["repeat_window_km"]):
                repeats.append(
                    {
                        "component": r["label"],
                        "event_ids": [prev["event_id"], r["event_id"]],
                        "days": days,
                        "km": km,
                        "points": cfg["repeat_intervention_penalty"],
                    }
                )
        last[r["component_id"]] = r
    points = sum(s["points"] for s in severity) + sum(x["points"] for x in repeats)
    return result(
        rule,
        key,
        _clamp(100 - min(cfg["penalty_cap"], points)),
        unit="points",
        severity=[s for s in severity if s["points"]],
        repeats=repeats,
    )


def compute(p: Prepared, vehicle: dict[str, Any], cfg: dict[str, Any]) -> dict[str, dict[str, Any]]:
    weights = cfg["score"]
    if p.identity_conflict:  # SC-01: score nothing for an unresolved vehicle identity
        reason = "Vehicle identity conflict: visits dated before the vehicle existed (SC-01, DEC-01)."
        dims = {rule: not_scorable(rule, key, reason) for rule, key, *_ in DIMENSIONS}
        dims["DM-048"]["anomalies"] = odometer(p, cfg.get("odometer") or {}).get("anomalies", [])
    else:
        dims = {
            "DM-047": maintenance(p, vehicle, cfg.get("maintenance") or {}),
            "DM-048": odometer(p, cfg.get("odometer") or {}),
            "DM-049": repair(p, cfg.get("repair") or {}, cfg.get("repairs") or {}),
        }
    out = dict(dims)
    for rule, key, _, weight_key, contribution in DIMENSIONS:  # DM-050…052
        dim = dims[rule]
        out[contribution] = (
            result(
                contribution,
                f"{key}_weighted",
                dim["value"] * weights[weight_key],
                unit="points",
                weight=weights[weight_key],
            )
            if dim["status"] == "ok"
            else not_scorable(contribution, f"{key}_weighted", f"{key} is not scorable.")
        )
    # DM-053: by default (SUPPRESS, DEC-06) no overall score unless all three dimensions are scorable.
    scored = [(dims[r]["value"], weights[w]) for r, _, _, w, _ in DIMENSIONS if dims[r]["status"] == "ok"]
    policy = weights.get("missing_dimension_policy") or "SUPPRESS"
    precision = int(weights.get("score_precision") or 1)
    if len(scored) == len(DIMENSIONS) or (policy == "REWEIGHT" and scored):
        overall = sum(v * w for v, w in scored) / sum(w for _, w in scored)
        out["DM-053"] = result(
            "DM-053",
            "overall_health_score",
            overall,
            unit="points",
            display=round(overall, precision),
            status="ok" if len(scored) == len(DIMENSIONS) else "partial",
            reason=None if len(scored) == len(DIMENSIONS) else "Reweighted over scorable dimensions.",
        )
    else:
        out["DM-053"] = not_scorable(
            "DM-053", "overall_health_score", "Score unavailable / insufficient evidence."
        )
    bands = weights.get("score_bands")
    overall_value = out["DM-053"]["value"]
    band = next(
        (
            b["label"]
            for b in sorted(bands or [], key=lambda b: -b["min"])
            if overall_value is not None and overall_value >= b["min"]
        ),
        None,
    )
    out["DM-054"] = (
        result("DM-054", "health_score_band", band)
        if band
        else not_scorable(
            "DM-054",
            "health_score_band",
            "No score." if overall_value is None else "Score bands not approved (CFG-006, DEC-07).",
        )
    )
    return out
