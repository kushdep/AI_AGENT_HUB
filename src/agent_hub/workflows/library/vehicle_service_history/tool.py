"""The workflow's native tools: read spreadsheets, plan classification batches, assemble and check.

- ``vehicle.read_table``: reads an XLSX/XLS/CSV service-history export by its columns (no model). Other
  documents, and spreadsheets that are not a service-history table, are passed on to ``doc.parse``.
- ``vehicle.plan_classification``: splits every document's visits into small batches for ``classify``.
- ``vehicle.assemble_history``: merges, attaches the classifications and runs the checks.

Tool results that later steps template must stay under the executor's inline limit (64 KB), so the full
table extraction and each batch's text are written to the file store and passed on by file ID.
"""

from __future__ import annotations

import asyncio
import json
from typing import Any, cast

from pydantic import BaseModel, ConfigDict, Field

from agent_hub.common.tool_specs import SideEffect
from agent_hub.documents.extract import MAX_ROWS, DocumentError, extract
from agent_hub.documents.filetypes import UNUSABLE, Kind, detect, extension, extension_mismatch
from agent_hub.tools.context import ToolExecContext
from agent_hub.tools.errors import ToolFailure
from agent_hub.tools.native.decorator import hub_tool
from agent_hub.workflows.library.vehicle_service_history import batches as batching
from agent_hub.workflows.library.vehicle_service_history.assemble import assemble, combine
from agent_hub.workflows.library.vehicle_service_history.models import ServiceHistory
from agent_hub.workflows.library.vehicle_service_history.table import read_sheets

MAX_DOCUMENTS = 50
MAX_BATCHES = 200
MAX_FILE_BYTES = 50 * 1024 * 1024
FILE_TTL_S = 3600
# Spreadsheet path (T): read by columns here. Everything else goes to the document path (D, doc.parse).
TABLE_KINDS = ("xlsx", "xls", "csv", "html")
KNOWN_KINDS = (*TABLE_KINDS, "pdf", "docx", "image", "txt", "encrypted", "unsupported")


# --- file store helpers -------------------------------------------------------------------------------
def _files(ctx: ToolExecContext) -> Any:
    if ctx.files is None:
        raise ToolFailure("DEPENDENCY_UNAVAILABLE", "File storage is not configured on the tool executor.")
    return ctx.files


async def _read_file(ctx: ToolExecContext, file_id: str) -> tuple[bytes, Any]:
    files = _files(ctx)
    stored = await files.get(ctx.tenant_id, file_id)
    if stored is None:
        raise ToolFailure("FILE_NOT_FOUND", f"File {file_id} was not found or has expired.")
    try:
        data = await files.read(ctx.tenant_id, file_id, max_bytes=MAX_FILE_BYTES)
    except ValueError as exc:
        raise ToolFailure("FILE_TOO_LARGE", str(exc)) from exc
    if data is None:
        raise ToolFailure("FILE_NOT_FOUND", f"File {file_id} was not found or has expired.")
    return data, stored


async def _save(ctx: ToolExecContext, name: str, content_type: str, data: bytes) -> str:
    stored = await _files(ctx).put(ctx.tenant_id, name, content_type, data, ttl_s=FILE_TTL_S)
    return str(stored.id)


async def _read_json(ctx: ToolExecContext, file_id: str) -> dict[str, Any] | None:
    try:
        data, _ = await _read_file(ctx, file_id)
        value = json.loads(data)
    except (ToolFailure, ValueError):
        return None
    return value if isinstance(value, dict) else None


async def _table_extractions(ctx: ToolExecContext, tables: list[dict[str, Any]]) -> dict[str, dict[str, Any]]:
    found: dict[str, dict[str, Any]] = {}
    for table in tables:
        file_id = table.get("extraction_file_id")
        if not (table.get("tabular") and isinstance(file_id, str)) or file_id in found:
            continue
        if (value := await _read_json(ctx, file_id)) is not None:
            found[file_id] = value
    return found


# --- vehicle.read_table -------------------------------------------------------------------------------
class ReadTableArgs(BaseModel):
    model_config = ConfigDict(extra="forbid")

    file_id: str = Field(min_length=3, max_length=64, description="An uploaded document's file ID")
    kind: str | None = Field(
        default=None,
        description="The kind the upload router detected; when given, the file is not detected again",
    )


class ParseItem(BaseModel):
    file_id: str


class SheetRead(BaseModel):
    """What step T1 read from one sheet (or HTML table / CSV file)."""

    name: str
    rows: int = Field(description="Non-empty rows read")
    truncated: bool = Field(default=False, description="Rows past the per-sheet limit were not read")
    hidden: bool = False


class SheetHeader(BaseModel):
    """Step T2: where a used sheet's header row is."""

    sheet: str
    row: int = Field(description="0-based, counting only rows with data")
    known: int = Field(description="Distinct known fields the header names")
    anchors: list[str] = Field(default_factory=list, description="Visit keys the header names")
    repeated: int = Field(0, description="Copies of the header found further down and dropped")


class SkippedSheet(BaseModel):
    sheet: str
    reason: str


class FormatCandidate(BaseModel):
    profile: str
    brand: str
    score: float


class SheetFormat(BaseModel):
    """Step T3: the known export format a used sheet's header matches."""

    sheet: str
    profile: str | None = Field(description="Format profile id; null when the format is unknown")
    brand: str | None = None
    score: float = Field(description="Share of the best profile's signature headers found (0-1)")
    candidates: list[FormatCandidate] = Field(default_factory=list, description="Best profiles, best first")


class ReadTableResult(BaseModel):
    document: str
    file_id: str
    kind: str
    tabular: bool
    size: int = 0
    sha256: str | None = None
    extension: str = ""
    extension_mismatch: bool = False
    path: str = Field(default="D", description='"T" when read here as a spreadsheet, "D" for doc.parse')
    sheets: list[str] = Field(default_factory=list)
    sheet_reads: list[SheetRead] = Field(default_factory=list, description="Step T1: every sheet read")
    truncated: bool = False
    headers: list[SheetHeader] = Field(default_factory=list, description="Step T2: header row per sheet used")
    skipped_sheets: list[SkippedSheet] = Field(
        default_factory=list, description="Step T2: sheets with no usable header row, with the reason"
    )
    formats: list[SheetFormat] = Field(default_factory=list, description="Step T3: format per sheet used")
    rows: int = 0
    visits: int = 0
    lines: int = 0
    extraction_file_id: str | None = None
    mapped_columns: dict[str, str] = Field(default_factory=dict)
    unused_columns: list[str] = Field(default_factory=list)
    notes: list[str] = Field(default_factory=list)
    parse: list[ParseItem] = Field(
        default_factory=list, description="[{file_id}] when the document still needs doc.parse, else []"
    )


def _unknown_format_note(found: dict[str, Any]) -> str:
    best = found["candidates"][0] if found["candidates"] else None
    closest = f" (closest: {best['brand']}, score {best['score']})" if best else ""
    return (
        f"Sheet {found['sheet']}: export format not recognised{closest}; read with the general column list."
    )


@hub_tool(
    "vehicle.read_table",
    title="Read a service-history spreadsheet",
    description=(
        "Read an XLSX, XLS or CSV dealer (DMS) service-history export by its column headers, without a "
        "model: vehicle details, one visit per repair order, and its labour and part lines. Column names "
        "follow the service-history data dictionary. Other documents come back with parse=[{file_id}] so "
        "the workflow sends them to doc.parse instead."
    ),
    side_effect=SideEffect.READ,
    timeout_ms=60_000,
    sync_timeout_ms=28_000,
    idempotent=True,
    tags=["vehicle", "document", "extraction"],
)
async def read_table(args: ReadTableArgs, ctx: ToolExecContext) -> ReadTableResult:
    data, stored = await _read_file(ctx, args.file_id)
    name = str(stored.name)
    kind = cast(Kind, args.kind) if args.kind in KNOWN_KINDS else detect(data, name)[0]
    if kind in UNUSABLE:
        message = (
            "The file is password-protected. Save it without a password and upload again."
            if kind == "encrypted"
            else "The file is not a supported document type."
        )
        raise ToolFailure(
            "DOCUMENT_ENCRYPTED" if kind == "encrypted" else "UNSUPPORTED_TYPE", f"{name}: {message}"
        )
    intake: dict[str, Any] = {
        "document": name,
        "file_id": args.file_id,
        "kind": kind,
        "size": len(data),
        "sha256": getattr(stored, "sha256", None),
        "extension": extension(name),
        "extension_mismatch": extension_mismatch(name, kind),
    }
    result = ReadTableResult(**intake, tabular=False)
    if kind in TABLE_KINDS:
        # T1: read every sheet as text cells.
        try:
            extraction = await asyncio.to_thread(extract, data, kind)
        except DocumentError as exc:
            raise ToolFailure(exc.code, str(exc)) from exc
        sheet_reads = [
            SheetRead(
                name=str(sheet.get("name") or f"sheet {n}"),
                rows=int(sheet.get("rows_read") or len(sheet.get("rows") or [])),
                truncated=bool(sheet.get("truncated")),
                hidden=bool(sheet.get("hidden")),
            )
            for n, sheet in enumerate(extraction.sheets, 1)
        ]
        intake.update(sheet_reads=sheet_reads, truncated=extraction.truncated)
        result = ReadTableResult(**intake, tabular=False)
        # T2 onwards: header, columns, visits, lines.
        reading = await asyncio.to_thread(read_sheets, extraction.sheets)
        intake.update(
            headers=[SheetHeader(**h) for h in reading.headers],
            skipped_sheets=[SkippedSheet(**k) for k in reading.skipped],
            formats=[SheetFormat(**f) for f in reading.formats],
        )
        result = ReadTableResult(**intake, tabular=False)
        if reading.tabular and reading.extraction is not None:
            body = json.dumps(reading.extraction, ensure_ascii=False).encode()
            notes = list(reading.notes)
            if cut := [r.name for r in sheet_reads if r.truncated]:
                notes.append(f"Only the first {MAX_ROWS:,} rows were read from: {', '.join(cut)}.")
            notes.extend(f"Sheet {k['sheet']} was not read: {k['reason']}." for k in reading.skipped)
            notes.extend(_unknown_format_note(f) for f in reading.formats if f["profile"] is None)
            result = ReadTableResult(
                **intake,
                tabular=True,
                path="T",
                sheets=reading.sheets,
                rows=reading.rows,
                visits=reading.visits,
                lines=reading.lines,
                extraction_file_id=await _save(ctx, f"{name}.table.json", "application/json", body),
                mapped_columns=reading.mapped,
                unused_columns=reading.unused,
                notes=notes,
            )
    if not result.tabular:
        result.parse = [ParseItem(file_id=args.file_id)]
    # The S1/S2 (intake) and T events of this document, in the step's audit details.
    ctx.report(
        # T1 event: sheets, rows per sheet, truncated.
        sheets_read=len(result.sheet_reads),
        rows_read=sum(r.rows for r in result.sheet_reads),
        truncated_sheets=[r.name for r in result.sheet_reads if r.truncated],
        hidden_sheets=[r.name for r in result.sheet_reads if r.hidden],
        # T2 event: header row, known-column count, skipped sheets.
        header_rows={h.sheet: h.row for h in result.headers},
        known_columns={h.sheet: h.known for h in result.headers},
        repeated_headers=sum(h.repeated for h in result.headers),
        skipped_sheets=[k.model_dump() for k in result.skipped_sheets],
        # T3 event: chosen format, its score and the runner-up per sheet.
        format_profiles={f.sheet: f.profile for f in result.formats},
        format_scores={f.sheet: f.score for f in result.formats},
        format_runner_up={
            f.sheet: f.candidates[1].model_dump() if len(f.candidates) > 1 else None for f in result.formats
        },
        kind=kind,
        detected_by="router" if args.kind in KNOWN_KINDS else "read_table",
        size=result.size,
        sha256=result.sha256,
        extension=result.extension,
        extension_mismatch=result.extension_mismatch,
        path=result.path,
        tabular=result.tabular,
        visits=result.visits,
        lines=result.lines,
    )
    return result


# --- vehicle.plan_classification ----------------------------------------------------------------------
class PlanArgs(BaseModel):
    model_config = ConfigDict(extra="forbid")

    tables: list[dict[str, Any]] = Field(
        min_length=1, max_length=MAX_DOCUMENTS, description="vehicle.read_table results, in upload order"
    )
    extractions: list[dict[str, Any] | None] = Field(
        default_factory=list,
        max_length=MAX_DOCUMENTS,
        description="visits step results for the documents read by the model (tabular=false), same order",
    )


class Batch(BaseModel):
    document_index: int
    document: str
    visit_indexes: list[int]
    lines: int
    text_file_id: str


class PlanResult(BaseModel):
    batches: list[Batch]


@hub_tool(
    "vehicle.plan_classification",
    title="Plan service-visit classification batches",
    description=(
        "Split every document's service visits into small batches (a few visits, about 50 lines) so each "
        "classification call fits a small local model. Each batch's visits are written as compact text to "
        "a file (text_file_id)."
    ),
    side_effect=SideEffect.READ,
    timeout_ms=30_000,
    idempotent=True,
    tags=["vehicle", "document", "extraction"],
)
async def plan_classification(args: PlanArgs, ctx: ToolExecContext) -> PlanResult:
    from_tables = await _table_extractions(ctx, args.tables)
    documents: list[tuple[int, str, dict[str, Any]]] = []
    pending = 0
    for i, table in enumerate(args.tables):
        name = str(table.get("document") or f"document {i + 1}")
        extraction: dict[str, Any] | None
        if table.get("tabular"):
            extraction = from_tables.get(str(table.get("extraction_file_id")))
        else:
            extraction = args.extractions[pending] if pending < len(args.extractions) else None
            pending += 1
        if isinstance(extraction, dict):
            documents.append((i, name, extraction))
    planned = batching.plan(documents)[:MAX_BATCHES]
    batches: list[Batch] = []
    for n, planned_batch in enumerate(planned, 1):
        text_file_id = await _save(
            ctx,
            f"{planned_batch['document']}.classify-{n}.txt",
            "text/plain; charset=utf-8",
            planned_batch["text"].encode(),
        )
        batches.append(
            Batch(
                document_index=planned_batch["document_index"],
                document=planned_batch["document"],
                visit_indexes=planned_batch["visit_indexes"],
                lines=planned_batch["lines"],
                text_file_id=text_file_id,
            )
        )
    ctx.report(batches=len(batches), visits=sum(len(b.visit_indexes) for b in batches))
    return PlanResult(batches=batches)


# --- vehicle.assemble_history -------------------------------------------------------------------------
class AssembleArgs(BaseModel):
    model_config = ConfigDict(extra="forbid")

    documents: list[dict[str, Any]] = Field(
        default_factory=list, max_length=MAX_DOCUMENTS, description="doc.parse results, in upload order"
    )
    extractions: list[dict[str, Any] | None] = Field(
        default_factory=list,
        max_length=MAX_DOCUMENTS,
        description="Per-document vehicle and service-visit extractions, same order as documents",
    )
    classifications: list[dict[str, Any] | None] = Field(
        default_factory=list,
        max_length=MAX_BATCHES,
        description=(
            "classify results: one per batch when batches is given, else one per document (matched to "
            "service visits and lines by index)"
        ),
    )
    tables: list[dict[str, Any]] = Field(
        default_factory=list,
        max_length=MAX_DOCUMENTS,
        description="vehicle.read_table results, in upload order; documents/extractions then list the rest",
    )
    batches: list[dict[str, Any]] = Field(
        default_factory=list, max_length=MAX_BATCHES, description="vehicle.plan_classification batches"
    )
    skipped: list[dict[str, Any]] | None = Field(
        default=None,
        max_length=MAX_DOCUMENTS,
        description="Uploads the router did not store (empty, unsupported, password-protected, repeated)",
    )


@hub_tool(
    "vehicle.assemble_history",
    title="Assemble vehicle service history",
    description=(
        "Merge per-document vehicle service extractions (visits seen in several documents are joined), "
        "attach classifications, and check them: VIN length and check digit, registration format, line "
        "totals against the bill, missing required fields, date and odometer order. Findings are returned "
        "in review; values are not changed."
    ),
    side_effect=SideEffect.READ,
    timeout_ms=30_000,
    idempotent=True,
    tags=["vehicle", "document", "extraction"],
)
async def assemble_history(args: AssembleArgs, ctx: ToolExecContext) -> ServiceHistory:
    if args.tables:
        history = combine(
            args.tables,
            args.documents,
            args.extractions,
            await _table_extractions(ctx, args.tables),
            args.batches,
            args.classifications,
            skipped=args.skipped or [],
        )
    elif args.documents:
        history = assemble(args.documents, args.extractions, args.classifications)
    else:
        raise ToolFailure("TOOL_ARGS_INVALID", "Give tables (workflow use) or documents.")
    ctx.report(
        documents=len(history.documents),
        service_visits=len(history.service_visits),
        review=len(history.review),
        errors=sum(1 for r in history.review if r.severity == "error"),
    )
    return history
