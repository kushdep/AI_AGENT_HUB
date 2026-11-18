"""Owner-approved engineering targets (D-048 to D-053)."""

from __future__ import annotations

import json
from pathlib import Path

import yaml

from agent_hub.common.specs import AgentSpec, TenantSettings
from agent_hub.common.targets import load_targets

ROOT = Path(__file__).resolve().parents[3]


def test_targets_match_owner_recommendations() -> None:
    load_targets.cache_clear()
    t = load_targets()
    assert t.router_min_score == 0.85
    assert t.router_label_owner == "platform-engineering"
    assert t.max_concurrent_runs_default == 20
    assert t.driver_concurrency == 100
    assert t.min_success_rate == 0.99
    assert t.max_p95_ttft_s == 5.0
    assert t.first_domains == ("knowledge", "crm")
    assert t.sql_source_name == "crm_readonly"
    assert t.sandbox_default_runtime == "runsc"
    assert t.sandbox_optional_runtime == "kata-runtime"
    assert t.dedicated_database_tier == "none"
    assert t.rpo_minutes == 15
    assert t.rto_hours == 2


def test_router_eval_and_tenant_defaults_align() -> None:
    data = json.loads((ROOT / "config/evals/router.json").read_text())
    assert data["min_score"] == 0.85
    assert data["label_owner"] == "platform-engineering"
    assert TenantSettings().eval_min_score == 0.85
    assert TenantSettings().max_concurrent_runs == 20


def test_first_domain_agents_and_fixtures_parse() -> None:
    for name in (
        "hub-router",
        "knowledge-assistant",
        "crm-assistant",
        "crm-orchestrator",
        "knowledge-orchestrator",
        "hospital-discovery-workflow",
        "hospital-research-assistant",
        "hospital-consolidator",
    ):
        AgentSpec.parse(yaml.safe_load((ROOT / f"config/agents/{name}.yaml").read_text()))
    sql = yaml.safe_load((ROOT / "config/fixtures/sql_crm_readonly.yaml").read_text())
    assert sql["name"] == "crm_readonly"
    assert "accounts" in sql["tables"]
    crm = json.loads((ROOT / "config/fixtures/crm_openapi.json").read_text())
    assert crm["paths"]["/accounts/{account_id}"]["get"]["operationId"] == "get_account"
