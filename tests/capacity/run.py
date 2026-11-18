"""External stack capacity driver. Credentials stay in a private identities JSON file.

python tests/capacity/run.py --identities /private/path/load-identities.json --output /tmp/capacity.json
"""

from __future__ import annotations

import argparse
import asyncio
import json
import statistics
import time
import uuid
from pathlib import Path
from typing import Any

import httpx


def percentile(values: list[float], percent: float) -> float | None:
    return sorted(values)[min(len(values) - 1, int((len(values) - 1) * percent))] if values else None


async def measure(
    identities: list[dict[str, Any]],
    *,
    concurrency: int = 100,
    requests: int = 1000,
    timeout_s: float = 120,
    client: Any = None,
) -> dict[str, Any]:
    if len(identities) < 2 or not 1 <= concurrency <= 10000 or not 1 <= requests <= 100000:
        raise ValueError("Use at least two tenants and bounded concurrency/request counts")
    owned = client is None
    client = client or httpx.AsyncClient(
        timeout=timeout_s, limits=httpx.Limits(max_connections=concurrency * 2)
    )
    semaphore = asyncio.Semaphore(concurrency)
    results: dict[str, list[dict[str, Any]]] = {p["name"]: [] for p in identities}
    active = peak = 0
    started = time.perf_counter()

    async def run(index: int) -> None:
        nonlocal active, peak
        # First tenant produces 80% of offered load; the rest share the other 20%.
        p = identities[0] if index % 5 else identities[1 + (index // 5) % (len(identities) - 1)]
        async with semaphore:
            active += 1
            peak = max(peak, active)
            began = time.perf_counter()
            result: dict[str, Any] = {"ok": False, "ttft_s": None}
            try:
                async with asyncio.timeout(timeout_s):
                    base = p["base_url"].rstrip("/")
                    headers = p["headers"] | {"Idempotency-Key": str(uuid.uuid4())}
                    response = await client.post(
                        base + "/v1/runs",
                        headers=headers,
                        json={
                            "agent_id": p["agent_id"],
                            "input": {
                                "message": "Return the capacity response. Use a fixture tool if offered."
                            },
                            "mode": "async",
                        },
                    )
                    response.raise_for_status()
                    run_id = response.json()["id"]
                    async with client.stream(
                        "GET", base + "/v1/runs/" + run_id + "/events", headers=p["headers"]
                    ) as stream:
                        stream.raise_for_status()
                        async for line in stream.aiter_lines():
                            if line.startswith("data:"):
                                event = json.loads(line[5:].strip())
                                if (
                                    event["type"] in {"assistant.delta", "assistant.message"}
                                    and result["ttft_s"] is None
                                ):
                                    result["ttft_s"] = time.perf_counter() - began
                                if event["type"] in {"run.completed", "run.failed", "run.cancelled"}:
                                    result["ok"] = event["type"] == "run.completed"
                                    result["terminal"] = event["type"]
                                    break
            except (httpx.HTTPError, TimeoutError, ValueError, KeyError) as exc:
                result["error"] = type(exc).__name__
            finally:
                result["latency_s"] = time.perf_counter() - began
                results[p["name"]].append(result)
                active -= 1

    try:
        await asyncio.gather(*(run(i) for i in range(requests)))
    finally:
        if owned:
            await client.aclose()
    return {
        "concurrency_target": concurrency,
        "peak_inflight_requests": peak,
        "requests": requests,
        "elapsed_s": time.perf_counter() - started,
        "tenants": {
            name: {
                "requests": len(rows),
                "success_rate": statistics.mean(r["ok"] for r in rows),
                "p95_latency_s": percentile([r["latency_s"] for r in rows], 0.95),
                "p95_ttft_s": percentile([r["ttft_s"] for r in rows if r["ttft_s"] is not None], 0.95),
                "errors": [r for r in rows if not r["ok"]][:10],
            }
            for name, rows in results.items()
            if rows
        },
    }


if __name__ == "__main__":
    parser = argparse.ArgumentParser()
    parser.add_argument("--identities", type=Path, required=True)
    parser.add_argument("--output", type=Path, required=True)
    from agent_hub.common.targets import load_targets

    targets = load_targets()
    parser.add_argument("--concurrency", type=int, default=targets.driver_concurrency)
    parser.add_argument("--requests", type=int, default=1000)
    parser.add_argument("--min-success", type=float, default=targets.min_success_rate)
    parser.add_argument("--max-p95-ttft", type=float, default=targets.max_p95_ttft_s)
    args = parser.parse_args()
    report = asyncio.run(
        measure(json.loads(args.identities.read_text()), concurrency=args.concurrency, requests=args.requests)
    )
    args.output.write_text(json.dumps(report, indent=2) + "\n")
    passed = report["peak_inflight_requests"] >= args.concurrency and all(
        r["success_rate"] >= args.min_success
        and r["p95_ttft_s"] is not None
        and r["p95_ttft_s"] <= args.max_p95_ttft
        for r in report["tenants"].values()
    )
    print(json.dumps({"passed": passed, "report": str(args.output)}))
    raise SystemExit(0 if passed else 1)
