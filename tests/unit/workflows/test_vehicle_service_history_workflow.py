"""The real vehicle-service-history workflow, run with fake tools, files and model."""

from __future__ import annotations

from datetime import date
from pathlib import Path
from types import SimpleNamespace
from typing import Any

from jsonschema import Draft202012Validator

from agent_hub.audit.models import NullAudit
from agent_hub.llm.errors import ModelContextExceeded
from agent_hub.policy.models import PolicySubject
from agent_hub.tools.direct import InvokeRequest
from agent_hub.tools.gateway import ToolCallResult
from agent_hub.workflows.library.vehicle_service_history import batches as batching
from agent_hub.workflows.library.vehicle_service_history.assemble import combine, document_inputs
from agent_hub.workflows.library.vehicle_service_history.checks import Evaluation, decide
from agent_hub.workflows.library.vehicle_service_history.formats import load_profiles
from agent_hub.workflows.library.vehicle_service_history.repair import page_texts, recheck, repair_requests
from agent_hub.workflows.library.vehicle_service_history.report_tools import BuildReportArgs, SaveHistoryArgs
from agent_hub.workflows.library.vehicle_service_history.tool import (
    AssembleArgs,
    _document_extractions,
    _unread_pieces,
    split_documents,
)
from agent_hub.workflows.llm import LlmAnswer, LlmRequest
from agent_hub.workflows.runner import WorkflowRunner
from agent_hub.workflows.spec import load_workflows
from fakes import principal

ROOT = Path(__file__).resolve().parents[3]
PDF_URL = "/v1/service-history/reports/VHP-20260101-001/pdf"
PARSED = {
    "fil_inv": {
        "document": "invoice.pdf",
        "file_id": "fil_inv",
        "kind": "pdf",
        "status": "success",
        "pages": [{"n": 1, "chars": 900, "tables": 1, "quality": "ok"}],
        "markdown_file_id": "fil_inv_md",
        "low_quality": [],
        "truncated": False,
    },
    "fil_photo": {
        "document": "job-card.jpg",
        "file_id": "fil_photo",
        "kind": "image",
        "status": "success",
        "pages": [{"n": 1, "chars": 3, "tables": 0, "quality": "low"}],
        "markdown_file_id": None,
        "low_quality": [
            {
                "document": "job-card.jpg",
                "file_id": "fil_photo",
                "n": 1,
                "chars": 3,
                "image_file_id": "fil_photo",
            }
        ],
        "truncated": False,
    },
}
EXTRACTIONS = {
    "invoice.pdf": {
        "document_type": "invoice",
        "vehicle": {
            "vin": "1M8GDM9AXKP042788",
            "registration_number": "DL01AB1234",
            "make": "Example",
            "model": "Hatch",
            "page": 1,
        },
        "service_visits": [
            {
                "service_date": "2025-03-14",
                "odometer_reading": 20500,
                "repair_order_number": "RO-77",
                "invoice_number": "INV-2041",
                "total_invoice_amount": 2600,
                "page": 1,
                "lines": [{"line_type": "part", "part_description": "Engine oil", "amount": 2600, "page": 1}],
            }
        ],
        "extras": [],
    },
    "job-card.jpg": {
        "document_type": "job card",
        "vehicle": {"registration_number": "DL 01 AB 1234", "page": 1},
        "service_visits": [
            {
                "service_date": "2025-03-14",
                "odometer_reading": 20500,
                "repair_order_number": "RO-77",
                "customer_complaint": "Brake noise",
                "page": 1,
                "lines": [],
            }
        ],
        "extras": [],
    },
}


# What vehicle.read_table saves for the spreadsheet upload (read by columns, no model).
DMS = {
    "document_type": "service history export",
    "vehicle": {"vin": "1M8GDM9AXKP042788", "registration_number": "DL01AB1234", "make": "Example"},
    "service_visits": [
        {
            "repair_order_number": "RO-90",
            "service_date": "02/02/2026",
            "odometer_reading": "25010",
            "total_invoice_amount": 4100.0,
            "hints": {"service_category": "Maintenance"},
            "lines": [
                {"line_type": "labour", "operation_description": "Inspection with oil change"},
                {"line_type": "part", "part_description": "OIL FILTER", "part_number": "OF-1"},
            ],
        }
    ],
    "extras": [{"name": "Sold Dealer Name", "value": "EXAMPLE MOTORS"}],
}


class Tools:
    def __init__(self) -> None:
        self.calls: list[tuple[str, dict[str, Any]]] = []

    async def invoke(
        self,
        subject: PolicySubject,
        name: str,
        request: InvokeRequest,
        *,
        idempotency_key: str | None,
        request_id: str | None,
    ) -> ToolCallResult:
        self.calls.append((name, request.args))
        tcl = f"tcl_{len(self.calls)}"
        args = request.args
        if name == "vehicle.read_table":
            if args["file_id"] == "fil_dms":
                result: Any = {
                    "document": "dms.xlsx",
                    "file_id": "fil_dms",
                    "kind": "xlsx",
                    "tabular": True,
                    "extraction_file_id": "fil_dms_json",
                    "notes": ["make was taken from the VIN's manufacturer code."],
                    "unused_columns": ["Mileage Out"],
                    "parse": [],
                }
            else:
                found = PARSED[args["file_id"]]
                result = {
                    "document": found["document"],
                    "file_id": args["file_id"],
                    "kind": found["kind"],
                    "tabular": False,
                    "parse": [{"file_id": args["file_id"]}],
                }
        elif name == "doc.parse":
            result = PARSED[args["file_id"]]
        elif name == "vehicle.split_visits":
            result = (await _split(args)).model_dump(mode="json")
        elif name == "vehicle.plan_classification":
            extractions, _ = _document_extractions(
                args["extractions"], args.get("split"), args.get("vehicles")
            )
            pending = iter(extractions)
            documents = [
                (i, t["document"], DMS if t["tabular"] else next(pending))
                for i, t in enumerate(args["tables"])
            ]
            planned = batching.plan(documents)
            for n, batch in enumerate(planned):
                batch["text_file_id"] = f"fil_batch_{n}"
                Files.content[f"fil_batch_{n}"] = batch.pop("text").encode()
            result = {"batches": planned}
        elif name == "vehicle.plan_repairs":
            result = _plan_repairs(args)
        elif name == "vehicle.assemble_history":
            # The gateway checks the JSON schema, then the tool reads the arguments: both must take nulls.
            Draft202012Validator(AssembleArgs.model_json_schema()).validate(args)
            checked = AssembleArgs.model_validate(args)
            rechecked = recheck(checked.repairs or [], checked.repair_answers, date.today())
            extractions, unread = _document_extractions(checked.extractions, checked.split, checked.vehicles)
            history = combine(
                checked.tables,
                checked.documents,
                extractions,
                {"fil_dms_json": DMS},
                checked.batches,
                checked.classifications,
                fixes=rechecked.fixes,
            )
            history.review.extend(_unread_pieces(checked.tables, unread))
            result = history.model_dump(mode="json")
        elif name == "vehicle.save_history":  # the real tools: test_vehicle_service_history_report_tools
            SaveHistoryArgs.model_validate(args)
            result = {"vehicle_id": "veh_1", "visit_ids": [], "dropped": [], "needs_review": False}
        elif name == "vehicle.build_report":
            assert BuildReportArgs.model_validate(args).vehicle_id == "veh_1"
            result = {"report_id": "VHP-20260101-001", "pdf_url": PDF_URL}
        else:
            raise AssertionError(name)
        return ToolCallResult(tool_call_id=tcl, status="succeeded", result=result)

    async def get_call(self, subject: PolicySubject, tool_call_id: str, *, is_admin: bool) -> Any:
        raise AssertionError("every call finishes synchronously")


async def _split(args: dict[str, Any]) -> Any:
    """vehicle.split_visits with the in-memory files."""

    async def read(file_id: str) -> bytes | None:
        return Files.content.get(file_id)

    async def save(name: str, text: str) -> str:
        file_id = f"fil_piece_{len(Files.content)}"
        Files.content[file_id] = text.encode()
        return file_id

    return await split_documents(
        args["documents"], args.get("transcripts") or [], args.get("brand"), load_profiles(), read, save
    )


def _plan_repairs(args: dict[str, Any]) -> dict[str, Any]:
    """What vehicle.plan_repairs does, with the in-memory files (steps E7, E8)."""
    evaluation = Evaluation()
    tables, parsed = args["tables"], args["documents"]
    extractions, _ = _document_extractions(args["extractions"], args.get("split"), args.get("vehicles"))
    combine(tables, parsed, extractions, {"fil_dms_json": DMS}, args["batches"], args["classifications"],
            evaluation=evaluation)  # fmt: skip
    inputs = document_inputs(tables, parsed, extractions)
    spreadsheets = {i for i, (_, tabular, _, _) in enumerate(inputs) if tabular}
    records = {i: DMS if tabular else found for i, (_, tabular, _, found) in enumerate(inputs)}
    decision = decide(evaluation, lambda i: i in spreadsheets, lambda record: 1)
    pages = {
        i: page_texts(Files.content.get(str(found.get("markdown_file_id")), b"").decode())
        for i, (_, _, found, _) in enumerate(inputs)
        if found
    }
    names = {i: name for i, (name, *_) in enumerate(inputs)}
    planned, _ = repair_requests(decision, names, records, pages, spreadsheets)
    for n, request in enumerate(planned):
        request["text_file_id"] = f"fil_repair_{n}"
        Files.content[f"fil_repair_{n}"] = request.pop("text").encode()
    return {"requests": planned}


class Files:
    content = {
        "fil_inv_md": b"# Document: invoice.pdf\n\n--- page 1 ---\n| Engine oil | 2600 |",
        "fil_photo": b"\xff\xd8\xffjpeg",
    }

    async def get(self, tenant_id: str, file_id: str) -> Any:
        return SimpleNamespace(content_type="image/jpeg" if file_id == "fil_photo" else "text/markdown")

    async def read(self, tenant_id: str, file_id: str, *, max_bytes: int | None = None) -> bytes | None:
        return self.content.get(file_id)


class Model:
    def __init__(self) -> None:
        self.requests: list[LlmRequest] = []

    async def call(self, principal: Any, request: LlmRequest) -> LlmAnswer:
        self.requests.append(request)
        usage = {"input_tokens": 10, "output_tokens": 5, "llm_calls": 1, "cost_usd": 0.0}
        if request.model == "vision":
            return LlmAnswer("=== job-card.jpg page 1 (vision) ===\nRO-77 Brake noise", usage)
        assert request.output_schema is not None
        if "fixes" in request.output_schema["properties"]:
            return LlmAnswer(self.repair(request), usage)
        if "vehicle" in request.output_schema["properties"]:  # the vehicle step: once per document
            name = "invoice.pdf" if "Document: invoice.pdf" in request.prompt else "job-card.jpg"
            found = EXTRACTIONS[name]
            result = {k: found[k] for k in ("document_type", "vehicle", "extras")}
        elif "window 1 of" in request.prompt:  # the visits step: no format, so one window per document
            name = "invoice.pdf" if "window 1 of invoice.pdf" in request.prompt else "job-card.jpg"
            result = {"service_visits": EXTRACTIONS[name]["service_visits"]}
        elif "Service visits from dms.xlsx" in request.prompt:
            result = {
                "service_visits": [
                    {
                        "visit_index": 0,
                        "service_type": "Regular Service",
                        "settlement_type": "Customer Paid",
                        "key_work": ["Periodic service", "Oil filter replaced"],
                        "components": [{"component": "Oil Filter", "action": "Replaced", "lines": [1]}],
                    }
                ]
            }
        elif "Service visits from invoice.pdf" in request.prompt:
            result = {
                "service_visits": [
                    {
                        "visit_index": 0,
                        "service_type": "Regular Service",
                        "settlement_type": None,
                        "key_work": ["Oil change"],
                        "components": [{"component": "Engine Oil", "action": "Replaced", "lines": [0]}],
                    }
                ]
            }
        else:
            result = {"service_visits": []}
        return LlmAnswer(result, usage)

    def repair(self, request: LlmRequest) -> dict[str, Any]:
        raise AssertionError("no field needs repair")


async def test_vehicle_service_history_workflow_end_to_end() -> None:
    workflows = load_workflows(ROOT / "config/workflows")
    tools, model = Tools(), Model()
    runner = WorkflowRunner(workflows, tools=tools, audit=NullAudit(), llm=model, files=Files())
    documents = [
        {"file_id": "fil_inv", "name": "invoice.pdf", "kind": "pdf"},
        {"file_id": "fil_dms", "name": "dms.xlsx", "kind": "xlsx"},
        {"file_id": "fil_photo", "name": "job-card.jpg", "kind": "image"},
    ]
    result = await runner.invoke(
        principal(), "vehicle-service-history", {"documents": documents}, idempotency_key=None
    )
    assert result.status == "succeeded", result.view()
    # The spreadsheet is read by columns: it is never sent to Docling or to the extraction model.
    assert [(name, args.get("file_id")) for name, args in tools.calls] == [
        ("vehicle.read_table", "fil_inv"),
        ("vehicle.read_table", "fil_dms"),
        ("vehicle.read_table", "fil_photo"),
        ("doc.parse", "fil_inv"),
        ("doc.parse", "fil_photo"),
        ("vehicle.split_visits", None),
        ("vehicle.plan_classification", None),
        ("vehicle.plan_repairs", None),  # nothing to repair: the repair step is skipped
        ("vehicle.assemble_history", None),
        ("vehicle.save_history", None),
        ("vehicle.build_report", None),
    ]

    vision = model.requests[0]
    assert vision.model == "vision" and vision.images == ["data:image/jpeg;base64,/9j/anBlZw=="]
    assert "=== job-card.jpg page 1 (vision) ===" in vision.prompt
    # Step P1: one vehicle call per document and one visits call per piece (an unknown format: one window).
    vehicles = [r for r in model.requests if r.output_schema and "vehicle" in r.output_schema["properties"]]
    pieces = [r for r in model.requests if "window 1 of" in r.prompt]
    assert len(vehicles) == len(pieces) == 2 and all(r.max_tokens for r in [*vehicles, *pieces])
    invoice_visits = next(r for r in pieces if "invoice.pdf" in r.prompt)
    photo_visits = next(r for r in pieces if "job-card.jpg" in r.prompt)
    assert "| Engine oil | 2600 |" in invoice_visits.prompt  # the stored Markdown is appended
    assert "RO-77 Brake noise" in photo_visits.prompt  # the vision transcription reaches the extractor
    # One small batch per document; the batch text file is appended to the classify prompt.
    classify = [r for r in model.requests if "Service visits from" in r.prompt]
    assert len(classify) == 3
    dms_batch = next(r for r in classify if "dms.xlsx" in r.prompt)
    assert "workshop service type: Maintenance" in dms_batch.prompt
    assert "line 1 part: OIL FILTER [OF-1]" in dms_batch.prompt

    assert result.output["stored"]["vehicle_id"] == "veh_1"
    assert result.output["report"]["pdf_url"].endswith("/VHP-20260101-001/pdf")
    saved = dict(tools.calls)["vehicle.save_history"]
    assert saved["history"] == result.output["history"]
    assert saved["uploads"][0]["file_id"] == "fil_inv"
    output = result.output["history"]
    assert set(output) == {"vehicle", "service_visits", "extras", "review", "documents"}
    first, second = output["service_visits"]  # sorted by service date
    # The invoice and the job card describe one visit.
    assert (first["repair_order_number"], first["customer_complaint"], first["service_type"]) == (
        "RO-77",
        "Brake noise",
        "Regular Service",
    )
    assert first["lines"][0]["component"] == "Engine Oil" and first["key_work"] == ["Oil change"]
    assert [s["document"] for s in first["source"]] == ["invoice.pdf", "job-card.jpg"]
    # The spreadsheet visit, with its classification mapped back onto its lines.
    assert (second["repair_order_number"], second["service_date"], second["odometer_reading"]) == (
        "RO-90",
        "2026-02-02",
        25010,
    )
    assert second["settlement_type"] == "Customer Paid"
    assert [(line["component"], line["action"]) for line in second["lines"]] == [
        ("Engine Oil", "Replaced"),  # named by its wording ("oil change"), see rules.py
        ("Oil Filter", "Replaced"),
    ]
    assert [d["document"] for d in output["documents"]] == ["invoice.pdf", "dms.xlsx", "job-card.jpg"]
    assert output["documents"][2]["low_quality_pages"] == [1]
    assert output["extras"]["Sold Dealer Name"]["value"] == "EXAMPLE MOTORS"
    codes = {(r["code"], r["path"]) for r in output["review"]}
    assert ("TABLE_READ", "documents[1]") in codes and ("PAGES_RE_READ", "documents[2]") in codes


class MappingTools(Tools):
    """The DMS export comes back with one T4 request; apply_column_maps adds a note to it."""

    async def invoke(
        self, subject: PolicySubject, name: str, request: InvokeRequest, **kw: Any
    ) -> ToolCallResult:
        if name == "vehicle.apply_column_maps":
            self.calls.append((name, request.args))
            tables = [
                {**t, "notes": [*t.get("notes", []), "mapped by a model"], "column_maps": []}
                for t in request.args["tables"]
            ]
            return ToolCallResult(tool_call_id="tcl_maps", status="succeeded", result={"tables": tables})
        result = await super().invoke(subject, name, request, **kw)
        if name == "vehicle.read_table" and request.args["file_id"] == "fil_dms":
            assert isinstance(result.result, dict)
            result.result["column_maps"] = [
                {"file_id": "fil_dms", "sheet": "Sheet1", "text_file_id": "fil_cols", "columns": ["Odo Kms"]}
            ]
        return result


async def test_unknown_format_sheets_go_through_the_column_mapping_steps() -> None:
    workflows = load_workflows(ROOT / "config/workflows")
    tools, model = MappingTools(), Model()
    Files.content["fil_cols"] = b'Columns to map (header: sample values):\n- "Odo Kms": 5000\n'
    runner = WorkflowRunner(workflows, tools=tools, audit=NullAudit(), llm=model, files=Files())
    documents = [{"file_id": "fil_dms", "name": "dms.xlsx", "kind": "xlsx"}]
    result = await runner.invoke(
        principal(), "vehicle-service-history", {"documents": documents}, idempotency_key=None
    )
    assert result.status == "succeeded", result.view()
    columns = next(r for r in model.requests if "Map the unknown columns" in r.prompt)
    assert '"Odo Kms": 5000' in columns.prompt
    maps = dict(tools.calls)["vehicle.apply_column_maps"]
    assert maps["requests"][0]["sheet"] == "Sheet1" and len(maps["answers"]) == 1
    # Later steps use the re-read tables.
    assert "mapped by a model" in dict(tools.calls)["vehicle.plan_classification"]["tables"][0]["notes"]
    assert "mapped by a model" in dict(tools.calls)["vehicle.assemble_history"]["tables"][0]["notes"]


class RepairModel(Model):
    """The invoice's odometer is read as "2O5OO" (letter O); the repair model reads it again."""

    async def call(self, principal: Any, request: LlmRequest) -> LlmAnswer:
        answer = await super().call(principal, request)
        if "window 1 of" in request.prompt and isinstance(answer.result, dict):
            visit = {**answer.result["service_visits"][0], "odometer_reading": "2O5OO"}
            return LlmAnswer({**answer.result, "service_visits": [visit]}, answer.usage)
        return answer

    def repair(self, request: LlmRequest) -> dict[str, Any]:
        return {"fixes": [{"path": "documents[0].service_visits[0].odometer_reading", "value": "20,500 km"}]}


async def test_unreadable_tier1_value_is_repaired_and_rechecked() -> None:
    workflows = load_workflows(ROOT / "config/workflows")
    tools, model = Tools(), RepairModel()
    runner = WorkflowRunner(workflows, tools=tools, audit=NullAudit(), llm=model, files=Files())
    documents = [{"file_id": "fil_inv", "name": "invoice.pdf", "kind": "pdf"}]
    result = await runner.invoke(
        principal(), "vehicle-service-history", {"documents": documents}, idempotency_key=None
    )
    assert result.status == "succeeded", result.view()
    (repair,) = [r for r in model.requests if "Fix the listed fields of invoice.pdf" in r.prompt]
    # E8: the record, what is wrong, what is expected and the page text.
    assert "documents[0].service_visits[0].odometer_reading: odometer_reading '2O5OO' could not be read" in (
        repair.prompt
    )
    assert ">= 0 and <= 1,000,000" in repair.prompt and "| Engine oil | 2600 |" in repair.prompt
    checks = dict(tools.calls)["vehicle.assemble_history"]
    assert len(checks["repairs"]) == 1 and len(checks["repair_answers"]) == 1
    # E9: "20,500 km" reads as 20500 and is within 0..1,000,000, so it replaces the document's value.
    (visit,) = result.output["history"]["service_visits"]
    assert visit["odometer_reading"] == 20500
    codes = {(r["code"], r["path"]) for r in result.output["history"]["review"]}
    assert ("MODEL_REPAIRED", "documents[0].service_visits[0].odometer_reading") in codes
    assert not any(code == "VALUE_UNREADABLE" for code, _ in codes)


class TooLongModel(Model):
    """The model calls do not fit the model's context, as for a long report-layout document."""

    async def call(self, principal: Any, request: LlmRequest) -> LlmAnswer:
        assert request.output_schema is not None
        if "vehicle" in request.output_schema["properties"] or "window 1 of" in request.prompt:
            raise ModelContextExceeded("The input is longer than the fast model's context window.")
        return await super().call(principal, request)


async def test_failed_piece_calls_leave_review_items_not_a_failed_run() -> None:
    workflows = load_workflows(ROOT / "config/workflows")
    tools = Tools()
    runner = WorkflowRunner(workflows, tools=tools, audit=NullAudit(), llm=TooLongModel(), files=Files())
    documents = [{"file_id": "fil_inv", "name": "invoice.pdf", "kind": "pdf"}]
    result = await runner.invoke(
        principal(), "vehicle-service-history", {"documents": documents}, idempotency_key=None
    )
    # on_item_error: continue: the failed calls are null results, and the run still finishes.
    assert result.status == "succeeded", result.view()
    visits = result.steps["visits"]
    assert visits.result == [None] and visits.items and visits.items[0].status == "failed"
    output = result.output["history"]
    assert output["service_visits"] == [] and [d["document"] for d in output["documents"]] == ["invoice.pdf"]
    codes = {(r["code"], r["path"]) for r in output["review"]}
    assert ("VISIT_NOT_READ", "documents[0]") in codes and ("VEHICLE_NOT_READ", "documents[0]") in codes
    # An unknown format is cut into windows, which count no visits: there is no checklist to miss (step P2).
    assert not any(code == "MISSING_VISITS" for code, _ in codes)


class SplitFailsTools(Tools):
    async def invoke(
        self, subject: PolicySubject, name: str, request: InvokeRequest, **kw: Any
    ) -> ToolCallResult:
        if name == "vehicle.split_visits":
            self.calls.append((name, request.args))
            return ToolCallResult(tool_call_id="tcl_split", status="failed", result=None)
        return await super().invoke(subject, name, request, **kw)


async def test_a_failed_document_step_still_gives_an_output() -> None:
    workflows = load_workflows(ROOT / "config/workflows")
    tools = SplitFailsTools()
    runner = WorkflowRunner(workflows, tools=tools, audit=NullAudit(), llm=Model(), files=Files())
    documents = [{"file_id": "fil_inv", "name": "invoice.pdf", "kind": "pdf"}]
    result = await runner.invoke(
        principal(), "vehicle-service-history", {"documents": documents}, idempotency_key=None
    )
    steps = {name: step.status for name, step in result.steps.items()}
    assert result.status == "failed"
    assert (
        steps["split"] == "failed" and steps["visits"] == steps["batches"] == steps["classify"] == "skipped"
    )
    # checks runs whatever failed before it (when: always): skipped steps are null, not an error.
    assert steps["checks"] == "succeeded", result.view()
    checks = dict(tools.calls)["vehicle.assemble_history"]
    assert checks["batches"] is None and checks["classifications"] is None and checks["split"] is None
    output = result.output["history"]
    assert output["service_visits"] == [] and [d["document"] for d in output["documents"]] == ["invoice.pdf"]
    assert output["review"], "the review says the document gave nothing"
