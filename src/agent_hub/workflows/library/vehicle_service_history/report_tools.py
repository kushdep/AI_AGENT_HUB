"""The workflow's last two steps: file the history (``store``) and build the rulebook report (``report``).

- ``vehicle.save_history``: saves the ``checks`` result in the service-history database: the vehicle, one
  row per uploaded file, and each visit under its rulebook event key (a re-upload replaces the visit).
- ``vehicle.build_report``: reads every saved visit of the vehicle (earlier uploads too), runs the SHMS
  rulebook (``rulebook.evaluate``), stores the frozen snapshot and returns its Report ID, the page-2
  numbers and the PDF link. The PDF itself is drawn from the snapshot by ``GET /v1/service-history/reports``.
"""

from __future__ import annotations

from typing import Any

from pydantic import BaseModel, ConfigDict, Field

from agent_hub.common.tool_specs import SideEffect
from agent_hub.store.service_history import NoVehicleId
from agent_hub.tools.context import ToolExecContext
from agent_hub.tools.errors import ToolFailure
from agent_hub.tools.native.decorator import hub_tool
from agent_hub.workflows.library.vehicle_service_history.rulebook import evaluate, event_key

WORKFLOW = "vehicle-service-history"
SUMMARY_RULES = (  # page 2 plus the headline repair and score numbers, returned inline
    "DM-001",
    "DM-002",
    "DM-003",
    "DM-004",
    "DM-005",
    "DM-006",
    "DM-007",
    "DM-008",
    "DM-009",
    "DM-011",
    "DM-012",
    "DM-013",
    "DM-014",
    "DM-015",
    "DM-016",
    "DM-017",
    "DM-018",
    "DM-019",
    "DM-021",
    "DM-023",
    "DM-037",
    "DM-043",
    "DM-053",
)


def _store(ctx: ToolExecContext) -> Any:
    if ctx.service_history is None:
        raise ToolFailure(
            "DEPENDENCY_UNAVAILABLE", "Service-history storage is not configured on the tool executor."
        )
    return ctx.service_history


def source_documents(
    history: dict[str, Any], uploads: list[dict[str, Any]], request_id: str | None
) -> list[dict[str, Any]]:
    """One ``source_documents`` row per file the workflow read, with the review items that name it."""
    by_file = {u.get("file_id"): u for u in uploads if u.get("file_id")}
    visits = history.get("service_visits") or []
    review = history.get("review") or []
    rows = []
    for doc in history.get("documents") or []:
        name = doc.get("document") or "upload"
        upload = by_file.get(doc.get("file_id")) or {}
        items = [
            {k: r.get(k) for k in ("severity", "code", "path", "message")}
            for r in review
            if not r.get("source") or any(s.get("document") == name for s in r["source"])
        ]
        failed = doc.get("status") not in (None, "success", "partial_success")
        rows.append(
            {
                "file_name": name,
                "content_type": upload.get("content_type"),
                "size_bytes": upload.get("size"),
                "sha256": doc.get("sha256") or upload.get("sha256"),
                "kind": doc.get("kind") or upload.get("kind"),
                "status": "failed"
                if failed
                else "needs_review"
                if any(i["severity"] == "error" for i in items)
                else "stored",
                "ai_workflow": WORKFLOW,
                "ai_request_id": request_id,
                "visits_found": sum(
                    1 for v in visits if any(s.get("document") == name for s in v.get("source") or [])
                ),
                "review": items,
            }
        )
    return rows


class SaveHistoryArgs(BaseModel):
    model_config = ConfigDict(extra="forbid")

    history: dict[str, Any] = Field(description="vehicle.assemble_history result (the checks step)")
    uploads: list[dict[str, Any]] = Field(
        default_factory=list,
        max_length=50,
        description="The workflow input's documents (file name, size, type)",
    )


@hub_tool(
    "vehicle.save_history",
    title="Save a vehicle service history",
    description=(
        "Save the assembled service history in the service-history database: the vehicle (matched by VIN, "
        "else registration number), one source_documents row per file with its review items, and each visit "
        "under its rulebook event key (dealer + RO), so a re-upload replaces the visit. Fails with "
        "NO_VEHICLE_ID when the history has neither a valid VIN nor a registration number."
    ),
    side_effect=SideEffect.WRITE,
    timeout_ms=30_000,
    tags=["vehicle", "service-history", "storage"],
)
async def save_history(args: SaveHistoryArgs, ctx: ToolExecContext) -> dict[str, Any]:
    history = args.history
    visits = [{**v, "event_key": event_key(v)} for v in history.get("service_visits") or []]
    documents = source_documents(history, args.uploads, ctx.request_id)
    try:
        saved = await _store(ctx).save(ctx.tenant_id, history.get("vehicle") or {}, visits, documents)
    except NoVehicleId as exc:
        raise ToolFailure("NO_VEHICLE_ID", str(exc)) from exc
    needs_review = any(d["status"] == "needs_review" for d in documents)
    ctx.report(
        visits=len(visits),
        documents=len(documents),
        values_dropped=len(saved["dropped"]),
        needs_review=needs_review,
    )
    return {**saved, "needs_review": needs_review}


class BuildReportArgs(BaseModel):
    model_config = ConfigDict(extra="forbid")

    vehicle_id: str = Field(
        min_length=1, max_length=64, description="vehicle.save_history result's vehicle_id"
    )


@hub_tool(
    "vehicle.build_report",
    title="Build the vehicle service history report",
    description=(
        "Read every saved visit of the vehicle, calculate the report with the SHMS Rulebook v1.1 (derived "
        "metrics DM-001…046, health score DM-047…054), store the frozen snapshot under a new Report ID "
        "(VHP-YYYYMMDD-NNN) and return the page-2 numbers, the warnings and the PDF link."
    ),
    side_effect=SideEffect.WRITE,
    timeout_ms=30_000,
    tags=["vehicle", "service-history", "report"],
)
async def build_report(args: BuildReportArgs, ctx: ToolExecContext) -> dict[str, Any]:
    store = _store(ctx)
    vehicle = await store.vehicle(ctx.tenant_id, args.vehicle_id)
    if vehicle is None:
        raise ToolFailure("NOT_FOUND", f"Vehicle {args.vehicle_id} is not saved.")
    visits = await store.visits(ctx.tenant_id, args.vehicle_id)
    snapshot = evaluate(vehicle, visits)
    printed = {k: v for k, v in vehicle.items() if k not in ("id", "tenant_id", "created_at", "updated_at")}
    report_id = await store.add_report(
        ctx.tenant_id,
        {
            **snapshot,
            "vehicle_id": args.vehicle_id,
            "visit_ids": [v["id"] for v in visits],
            "vehicle": printed,
        },
    )
    metrics = snapshot["metrics"]
    ctx.report(
        report_id=report_id, visits=len(visits), status=snapshot["status"], warnings=len(snapshot["warnings"])
    )
    return {
        "report_id": report_id,
        "status": snapshot["status"],
        "rule_version": snapshot["rule_version"],
        "pdf_url": f"/v1/service-history/reports/{report_id}/pdf",
        "report_url": f"/v1/service-history/reports/{report_id}",
        "metrics": {
            r: {k: metrics[r].get(k) for k in ("key", "value", "unit", "status", "reason")}
            for r in SUMMARY_RULES
        },
        "warnings": [w for w in snapshot["warnings"] if w["severity"] != "info"],
    }
