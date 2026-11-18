"""Offline replay and a provider-free CI quality gate; optional Langfuse dataset import."""

from __future__ import annotations

import asyncio
import json
import os
from pathlib import Path
from typing import Any

import httpx
import yaml

from agent_hub.common.jsonutil import canonical_json, sha256_hex
from agent_hub.common.specs import AgentSpec
from agent_hub.evaluation.replay import replay_graph
from agent_hub.evaluation.service import EvalService, regression


def gate(candidate: dict[str, Any], baseline: dict[str, Any]) -> bool:
    return (
        candidate["dataset_id"] == baseline["dataset_id"]
        and candidate["dataset_revision"] == baseline["dataset_revision"]
        and candidate["recording_hash"] == baseline["recording_hash"]
        and regression(
            candidate["score"],
            baseline["score"],
            baseline.get("min_score", 0.85),
            baseline.get("max_drop", 0),

        )
    )


async def offline(spec_path: Path, dataset_path: Path, output: Path) -> dict[str, Any]:
    spec = AgentSpec.parse(yaml.safe_load(await asyncio.to_thread(spec_path.read_text)))
    dataset = json.loads(await asyncio.to_thread(dataset_path.read_text))
    report = await EvalService(None, None).evaluate(
        "offline",
        spec.metadata.name,
        spec,
        [],
        dataset,
        replay_graph,
        persist=False,
    )
    await asyncio.to_thread(output.write_text, json.dumps(report, indent=2) + "\n")
    return report


async def import_langfuse(name: str, *, client: Any = None) -> dict[str, Any]:
    host = os.environ["HUB_LANGFUSE_HOST"].rstrip("/")
    if not host.startswith("https://") and not host.startswith(("http://localhost:", "http://127.0.0.1:")):
        raise ValueError("Langfuse import requires HTTPS or a local tunnel")
    owned = client is None
    client = client or httpx.AsyncClient(
        base_url=host,
        auth=(os.environ["HUB_LANGFUSE_PUBLIC_KEY"], os.environ["HUB_LANGFUSE_SECRET_KEY"]),
        timeout=30,
        trust_env=False,
    )
    cases: list[dict[str, Any]] = []
    try:
        for page in range(1, 7):
            response = await client.get(
                "/api/public/dataset-items", params={"datasetName": name, "limit": 100, "page": page}
            )
            response.raise_for_status()
            items = response.json()["data"]
            for item in items:
                if item.get("status", "ACTIVE") != "ACTIVE":
                    continue
                expected = item.get("expectedOutput")
                case = {
                    "id": item["id"],
                    "input": item["input"],
                    **(item.get("metadata") or {}).get("hub", {}),
                }
                if expected is not None:
                    case["expected"] = (
                        expected.get("message", "") if isinstance(expected, dict) else str(expected)
                    )
                cases.append(case)
            if len(cases) > 500:
                raise ValueError("Split Langfuse datasets larger than 500 cases")
            if len(items) < 100:
                break
        else:
            raise ValueError("Dataset pagination exceeds the import bound")
    finally:
        if owned:
            await client.aclose()
    if not cases:
        raise ValueError("The Langfuse dataset is empty")
    return {
        "id": "langfuse:" + name,
        "name": name,
        "revision": 1,
        "cases": cases,
        "source_hash": sha256_hex(canonical_json(cases)),
    }
