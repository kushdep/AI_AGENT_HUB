"""Load owner-approved engineering targets from ``config/targets.yaml`` (D-048 to D-053)."""

from __future__ import annotations

from dataclasses import dataclass
from functools import lru_cache
from pathlib import Path
from typing import Any

import yaml

from agent_hub.common.settings import get_settings


@dataclass(frozen=True)
class EngineeringTargets:
    router_min_score: float
    router_label_owner: str
    router_dataset: str
    max_concurrent_runs_default: int
    driver_concurrency: int
    min_success_rate: float
    max_p95_ttft_s: float
    first_domains: tuple[str, ...]
    sql_source_name: str
    sql_fixture: str
    crm_openapi_fixture: str
    sandbox_default_runtime: str
    sandbox_optional_runtime: str
    dedicated_database_tier: str
    rpo_minutes: int
    rto_hours: int


def _path() -> Path:
    configured = get_settings().model_aliases_path.parent / "targets.yaml"
    if configured.is_file():
        return configured
    return Path("config/targets.yaml")


def _require(data: dict[str, Any], *keys: str) -> Any:
    cur: Any = data
    for key in keys:
        if not isinstance(cur, dict) or key not in cur:
            raise ValueError(f"config/targets.yaml missing {'/'.join(keys)}")
        cur = cur[key]
    return cur


@lru_cache(maxsize=1)
def load_targets() -> EngineeringTargets:
    raw = yaml.safe_load(_path().read_text()) or {}
    domains = _require(raw, "domains")
    return EngineeringTargets(
        router_min_score=float(_require(raw, "router", "min_score")),
        router_label_owner=str(_require(raw, "router", "label_owner")),
        router_dataset=str(_require(raw, "router", "dataset")),
        max_concurrent_runs_default=int(_require(raw, "capacity", "max_concurrent_runs_default")),
        driver_concurrency=int(_require(raw, "capacity", "driver_concurrency")),
        min_success_rate=float(_require(raw, "capacity", "min_success_rate")),
        max_p95_ttft_s=float(_require(raw, "capacity", "max_p95_ttft_s")),
        first_domains=tuple(str(d) for d in domains["first"]),
        sql_source_name=str(domains["sql_source_name"]),
        sql_fixture=str(domains["sql_fixture"]),
        crm_openapi_fixture=str(domains["crm_openapi_fixture"]),
        sandbox_default_runtime=str(_require(raw, "sandbox", "default_runtime")),
        sandbox_optional_runtime=str(_require(raw, "sandbox", "optional_runtime")),
        dedicated_database_tier=str(_require(raw, "tenancy", "dedicated_database_tier")),
        rpo_minutes=int(_require(raw, "recovery", "rpo_minutes")),
        rto_hours=int(_require(raw, "recovery", "rto_hours")),
    )
