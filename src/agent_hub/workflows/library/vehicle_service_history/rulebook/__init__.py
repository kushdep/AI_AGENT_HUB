"""SHMS Rulebook v1.1: vehicle service history -> report metrics and health score.

``evaluate(vehicle, visits)`` runs the rulebook's order (START HERE note 1): prepare (DP rules) -> metrics
(DM-001…046) -> score (SC rules, DM-047…054), and returns the snapshot the report is frozen from (DP-32).
Parameters come from ``rulebook.yaml`` (Configuration Master). Rule ids in the code match the workbook
``docs/implementation/rulebook/SHMS_Rulebook_v1.1.xlsm``.
"""

from __future__ import annotations

from datetime import date
from functools import cache
from pathlib import Path
from typing import Any

import yaml

from agent_hub.workflows.library.vehicle_service_history.rulebook import metrics, score
from agent_hub.workflows.library.vehicle_service_history.rulebook.prepare import event_key, prepare

CONFIG_FILE = Path(__file__).with_name("rulebook.yaml")
WEIGHTS = ("maintenance_weight", "odometer_weight", "repair_weight")

__all__ = ["CONFIG_FILE", "evaluate", "event_key", "load_config"]


def check_config(cfg: dict[str, Any]) -> dict[str, Any]:
    """QA-036: the three weights are decimals between 0 and 1 that add up to 1."""
    weights = [cfg["score"][k] for k in WEIGHTS]
    if any(not 0 <= w <= 1 for w in weights) or abs(sum(weights) - 1) > 1e-9:
        raise ValueError(f"score weights must be decimals that add up to 1, got {weights}")
    return cfg


@cache
def load_config(path: Path = CONFIG_FILE) -> dict[str, Any]:
    return check_config(yaml.safe_load(path.read_text()))


def evaluate(
    vehicle: dict[str, Any],
    visits: list[dict[str, Any]],
    *,
    cfg: dict[str, Any] | None = None,
    cutoff: date | None = None,
) -> dict[str, Any]:
    """The report snapshot: ``{status, rule_version, config_version, cutoff, coverage, warnings, metrics}``.
    ``status`` is ``needs_review`` when a critical warning was raised (DEC-23: the report is still built)."""
    cfg = cfg or load_config()
    configured = (cfg.get("audit") or {}).get("snapshot_report_cutoff")
    cutoff = cutoff or (date.fromisoformat(str(configured)) if configured else date.today())
    prepared = prepare(vehicle, visits, cfg, cutoff)
    results = metrics.compute(prepared, cfg) | score.compute(prepared, vehicle, cfg)
    critical = any(w["severity"] == "critical" for w in prepared.warnings)
    return {
        "status": "needs_review" if critical else "ok",
        "rule_version": cfg["rule_version"],
        "config_version": str(cfg["config_version"]),
        "calculator_version": str((cfg.get("audit") or {}).get("metric_calculation_version") or "1"),
        "cutoff": cutoff.isoformat(),
        "weights": {k: cfg["score"][k] for k in WEIGHTS},  # printed on the methodology page (CFG-001…003)
        "coverage": prepared.coverage,
        "warnings": prepared.warnings,
        "metrics": results,
    }
