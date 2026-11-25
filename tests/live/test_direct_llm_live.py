"""Opt-in live check of the direct LLM backend (skipped without HUB_TEST_LLM_BASE_URL).

Phase 1 acceptance of the local-LLM plan: ``platform:document-extractor`` answers a structured-output
request through a local OpenAI-compatible server (Ollama) with no LiteLLM running.

    HUB_TEST_LLM_BASE_URL=http://localhost:11434/v1 \
        uv run python -m pytest tests/live/test_direct_llm_live.py -v

``HUB_TEST_MODEL_ALIASES_PATH`` (default ``config/model_aliases.local.yaml``) and ``HUB_TEST_LLM_API_KEY``
are optional. A first call can take minutes while the model loads.
"""

from __future__ import annotations

import os
from pathlib import Path
from types import SimpleNamespace
from typing import Any

import httpx
import pytest
import yaml

pytestmark = pytest.mark.skipif(
    not os.getenv("HUB_TEST_LLM_BASE_URL"), reason="HUB_TEST_LLM_BASE_URL not set"
)

from agent_hub.common.specs import AgentSpec, TenantSettings  # noqa: E402
from agent_hub.llm.aliases import AliasResolver  # noqa: E402
from agent_hub.llm.client import DirectModelClient  # noqa: E402
from agent_hub.workflows.llm import LlmRequest, ModelLlmCaller  # noqa: E402
from fakes import FakeSettings, principal  # noqa: E402

ROOT = Path(__file__).resolve().parents[2]
ALIASES = Path(os.getenv("HUB_TEST_MODEL_ALIASES_PATH", str(ROOT / "config/model_aliases.local.yaml")))
INVOICE = """TAX INVOICE
Invoice No: INV-2041                 Invoice Date: 14/03/2025
Sold by: Example Motors Service Centre

| Description                  | Qty | Rate    | Amount  |
|------------------------------|-----|---------|---------|
| Engine oil 5W-30 (litre)     | 4   | 650.00  | 2600.00 |
| Oil filter                   | 1   | 400.00  | 400.00  |
| Labour - periodic service    | 1   | 2000.00 | 2000.00 |

Subtotal: 5000.00
GST 18%: 900.00
Total: 5900.00
"""
SCHEMA = {
    "type": "object",
    "properties": {
        "invoice_number": {"type": "string"},
        "invoice_date": {"type": "string", "description": "YYYY-MM-DD"},
        "vendor_name": {"type": "string"},
        "total_amount": {"type": "number"},
        "line_items": {
            "type": "array",
            "items": {
                "type": "object",
                "properties": {
                    "description": {"type": "string"},
                    "quantity": {"type": "number"},
                    "amount": {"type": "number"},
                },
            },
        },
    },
}


def client() -> DirectModelClient:
    return DirectModelClient(
        base_url=os.environ["HUB_TEST_LLM_BASE_URL"],
        api_key=os.getenv("HUB_TEST_LLM_API_KEY"),
        aliases=AliasResolver.load(ALIASES),
        settings=FakeSettings(allowed_model_aliases=["default", "fast", "vision"]),
    )


async def test_models_endpoint_lists_the_fast_model() -> None:
    models = client()
    try:
        probe = models.readiness_probe()
        async with httpx.AsyncClient(timeout=10) as http:
            response = await http.get(probe.url, headers=probe.headers)
    finally:
        await models.aclose()
    assert response.status_code == 200, response.text
    served = {item["id"].split(":")[0] for item in response.json()["data"]}
    tenant = TenantSettings(allowed_model_aliases=["fast"])
    assert AliasResolver.load(ALIASES).resolve("fast", tenant=tenant).model.split(":")[0] in served


async def test_document_extractor_structured_output() -> None:
    spec = AgentSpec.parse(yaml.safe_load((ROOT / "config/agents/document-extractor.yaml").read_text()))

    class Agents:
        async def get_enabled(self, tenant_id: str, agent_id: str) -> Any:
            return SimpleNamespace(
                agent=SimpleNamespace(id="agt_document_extractor"), version=1, spec=spec.document()
            )

    models = client()
    try:
        answer = await ModelLlmCaller(models, Agents()).call(
            principal(),
            LlmRequest(
                agent="platform:document-extractor",
                model="fast",
                system="Extract the requested fields. Return null for absent fields. Dates as YYYY-MM-DD.",
                prompt=INVOICE,
                output_schema=SCHEMA,
            ),
        )
    finally:
        await models.aclose()
    result = answer.result
    assert result["invoice_number"] == "INV-2041"
    assert result["invoice_date"] == "2025-03-14"
    assert result["total_amount"] == pytest.approx(5900.0)
    assert len(result["line_items"]) == 3
    assert answer.usage["cost_usd"] == 0.0 and answer.usage["output_tokens"] > 0
