"""The workflow's native tools: read spreadsheets, plan classification batches, assemble and check.

- ``vehicle.read_table``: reads an XLSX/XLS/CSV service-history export by its columns (no model). Other
  documents, and spreadsheets that are not a service-history table, are passed on to ``doc.parse``. Sheets
  of an unknown format with unknown columns come back in ``column_maps`` for the ``columns`` model step.
- ``vehicle.apply_column_maps`` (step T4, TO RECONSIDER): checks the model's column mappings, stores each
  sheet's draft format profile (pending review) and reads the spreadsheet again with it.
- ``vehicle.plan_classification``: splits every document's visits into small batches for ``classify``.
- ``vehicle.plan_repairs`` (steps E3-E8, TO RECONSIDER): assembles once to find the Tier 1 fields that are
  unreadable, out of format or (in a document) missed, and writes the ``repair`` model step's requests.
- ``vehicle.assemble_history``: re-checks the repair answers (E9), merges, attaches the classifications and
  runs the checks (E1-E6).

Tool results that later steps template must stay under the executor's inline limit (64 KB), so the full
table extraction and each batch's text are written to the file store and passed on by file ID.
"""

from __future__ import annotations

import asyncio
import json
from collections import Counter
from collections.abc import Awaitable, Callable, Sequence
from datetime import date
from typing import Annotated, Any, Literal, cast

from pydantic import BaseModel, BeforeValidator, ConfigDict, Field

from agent_hub.common.tool_specs import SideEffect
from agent_hub.documents.extract import MAX_ROWS, DocumentError, extract
from agent_hub.documents.filetypes import UNUSABLE, Kind, detect, extension, extension_mismatch
from agent_hub.tools.context import ToolExecContext
from agent_hub.tools.errors import ToolFailure
from agent_hub.tools.native.decorator import hub_tool
from agent_hub.workflows.library.vehicle_service_history import batches as batching
from agent_hub.workflows.library.vehicle_service_history import pdf_tables
from agent_hub.workflows.library.vehicle_service_history import pieces as pieces_of
from agent_hub.workflows.library.vehicle_service_history.assemble import assemble, combine, document_inputs
from agent_hub.workflows.library.vehicle_service_history.checks import Evaluation, decide, locate, split_path
from agent_hub.workflows.library.vehicle_service_history.columns import vin_make
from agent_hub.workflows.library.vehicle_service_history.formats import (
    MATCH_THRESHOLD,
    FormatProfile,
    load_profiles,
)
from agent_hub.workflows.library.vehicle_service_history.mapping import (
    check_answer,
    draft_profile,
    request_text,
)
from agent_hub.workflows.library.vehicle_service_history.models import ReviewItem, ServiceHistory, Source
from agent_hub.workflows.library.vehicle_service_history.normalise import E1Stats
from agent_hub.workflows.library.vehicle_service_history.repair import (
    page_texts,
    recheck,
    repair_requests,
    vision_texts,
)
from agent_hub.workflows.library.vehicle_service_history.required import E2Stats
from agent_hub.workflows.library.vehicle_service_history.rules import (
    key_work_by_rule,
    leftovers,
    rule_label,
    visit_rules,
)
from agent_hub.workflows.library.vehicle_service_history.split import split_sections, vehicle_ids
from agent_hub.workflows.library.vehicle_service_history.table import TableReading, read_sheets

MAX_DOCUMENTS = 50
MAX_BATCHES = 200
MAX_PIECES = 200  # step P1: visit pieces per run (each is one model call)
MAX_FILE_BYTES = 100 * 1024 * 1024
FILE_TTL_S = 3600
# Spreadsheet path (T): read by columns here. Everything else goes to the document path (D, doc.parse).
TABLE_KINDS = ("xlsx", "xls", "csv", "html")
KNOWN_KINDS = (*TABLE_KINDS, "pdf", "docx", "image", "txt", "encrypted", "unsupported")


def _skipped_step(value: Any) -> Any:
    """A skipped step's result is null: read it as nothing, so the output is still built."""
    return [] if value is None else value


# The gateway checks arguments against the JSON schema before Pydantic runs, so it must allow null too.
_StepResults = Annotated[
    list[dict[str, Any] | None],
    BeforeValidator(_skipped_step, json_schema_input_type=list[dict[str, Any] | None] | None),
]
_StepItems = Annotated[
    list[dict[str, Any]],
    BeforeValidator(_skipped_step, json_schema_input_type=list[dict[str, Any]] | None),
]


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
    brand: str | None = Field(
        default=None,
        max_length=100,
        description="Step T3 brand hint (e.g. Audi): that brand's formats match at a lower score. Without "
        "it, the sheet's VIN gives one when its manufacturer code is known.",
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
    kept: int = Field(0, description="Step T6: data rows kept")
    dropped: int = Field(0, description="Step T6: rows dropped because no known column holds a value")


class LineCounts(BaseModel):
    labour: int = 0
    part: int = 0
    other: int = 0


class SheetVisits(BaseModel):
    """Steps T7 to T9 for one used sheet: how rows became visits and lines, and what was derived."""

    sheet: str
    layout: str = Field(description="T7: visit_per_row (lines in comma lists) or line_per_row")
    visits: int
    keys: dict[str, int] = Field(description="T7: visits per key used: ro, invoice, date_km, row")
    continued: int = Field(0, description="T7: rows with no visit key joined to the visit above them")
    lines: LineCounts = Field(description="T8: lines by type")
    codes_unattached: int = Field(
        0, description="T8: visits whose codes were not attached (lists sorted apart)"
    )
    tax_added: int = Field(0, description="T9: visits whose pre-tax amount got the tax added")
    tax_from_lines: int = Field(0, description="T9: visits whose tax was summed from their lines")
    summed: list[str] = Field(
        default_factory=list, description="T8/T9: visit amount columns read per line and summed per visit"
    )
    values_mapped: dict[str, int] = Field(
        default_factory=dict, description="T10: visits per field filled by the format's value maps"
    )
    values_left: int = Field(0, description="T10: known words that say nothing certain, left to classify")
    values_unmapped: dict[str, dict[str, int]] = Field(
        default_factory=dict, description="T10: header -> new word -> visits (words to add to the map)"
    )


class VehicleRead(BaseModel):
    """Step T11: where the vehicle's make and fuel type came from."""

    make_source: str | None = Field(
        default=None, description="column, profile, vin_and_profile (they agree) or vin; null: not found"
    )
    profile_brand: str | None = Field(default=None, description="The trusted format brand, if any")
    make_conflict: str | None = Field(
        default=None, description="The VIN's make when it disagrees with the make read"
    )
    fuel_source: str | None = Field(default=None, description="column or model_name; null: not found")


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
    approval: str | None = Field(
        default=None, description="approved, or pending for a format drafted by step T4 and not yet reviewed"
    )
    hint: str | None = Field(default=None, description="Brand hint used (given, or the VIN's make)")
    hint_source: str | None = Field(default=None, description="input or vin")
    hint_matched: bool | None = Field(
        default=None, description="The chosen format is the hinted brand's (false: another brand's)"
    )
    hinted: FormatCandidate | None = Field(default=None, description="The hinted brand's best profile")


class ColumnMapRequest(BaseModel):
    """Step T4: one sheet whose unknown columns the ``columns`` model step is asked to map."""

    file_id: str
    document: str
    kind: str
    sheet: str
    text_file_id: str = Field(description="What the model reads: columns, samples, allowed targets")
    header: list[str]
    known: dict[str, str] = Field(description="header -> role.field already known to columns.py")
    columns: list[str] = Field(description="The unknown headers asked about")
    closest: FormatCandidate | None = None
    brand: str | None = Field(default=None, description="The brand hint, used as the draft's brand")
    reason: Literal["unknown_format", "weak_match"] = Field(
        default="unknown_format",
        description="unknown_format: no profile matched; weak_match: the brand hint chose one under 0.8",
    )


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
    brand_hint: str | None = Field(default=None, description="The brand hint the caller gave (T3)")
    sheets: list[str] = Field(default_factory=list)
    sheet_reads: list[SheetRead] = Field(default_factory=list, description="Step T1: every sheet read")
    truncated: bool = False
    headers: list[SheetHeader] = Field(default_factory=list, description="Step T2: header row per sheet used")
    skipped_sheets: list[SkippedSheet] = Field(
        default_factory=list, description="Step T2: sheets with no usable header row, with the reason"
    )
    formats: list[SheetFormat] = Field(default_factory=list, description="Step T3: format per sheet used")
    visit_reads: list[SheetVisits] = Field(default_factory=list, description="Steps T7-T10 per sheet used")
    vehicle_read: VehicleRead = Field(default_factory=VehicleRead, description="Step T11")
    rows: int = 0
    visits: int = 0
    lines: int = 0
    extraction_file_id: str | None = None
    mapped_columns: dict[str, str] = Field(default_factory=dict)
    unused_columns: list[str] = Field(default_factory=list)
    notes: list[str] = Field(default_factory=list)
    column_maps: list[ColumnMapRequest] = Field(
        default_factory=list, description="Step T4: sheets of an unknown format for the columns model step"
    )
    parse: list[ParseItem] = Field(
        default_factory=list, description="[{file_id}] when the document still needs doc.parse, else []"
    )


async def _profiles(ctx: ToolExecContext) -> list[FormatProfile]:
    """The packaged profiles plus the tenant's approved and pending T4 drafts (rejected ones are left out).

    TO RECONSIDER: pending drafts are used before review, so one export is not sent to the model twice.
    """
    profiles = list(load_profiles())
    if ctx.format_profiles is None:
        return profiles
    for doc in await ctx.format_profiles.list(ctx.tenant_id, ("approved", "pending")):
        try:
            profiles.append(FormatProfile.model_validate(doc.get("profile") or {}))
        except ValueError:
            continue  # a stored draft that no longer validates is skipped, not fatal
    return profiles


def _draft_note(found: dict[str, Any]) -> str:
    return (
        f"Sheet {found['sheet']}: read with format {found['profile']}, drafted by a model and not yet "
        "reviewed; check the mapped columns."
    )


def _unknown_format_note(found: dict[str, Any]) -> str:
    best = found["candidates"][0] if found["candidates"] else None
    closest = f" (closest: {best['brand']}, score {best['score']})" if best else ""
    note = (
        f"Sheet {found['sheet']}: export format not recognised{closest}; read with the general column list."
    )
    if found.get("hint") and not found.get("hinted"):
        note += f" There is no format profile for {found['hint']} yet."
    return note


def _hint_note(found: dict[str, Any]) -> str | None:
    """T3: say when the brand hint and the export disagree, or when the hint let a weak match through."""
    hint, sheet = found.get("hint"), found["sheet"]
    where = "brand given" if found.get("hint_source") == "input" else "VIN"
    if not hint or found["profile"] is None:
        return None
    if found.get("hint_matched") is False:
        return (
            f"Sheet {sheet}: the {where} says {hint}, but the export matches {found['brand']}'s format "
            f"({found['profile']}, score {found['score']}); check the brand or the file."
        )
    if found["score"] < MATCH_THRESHOLD:
        return (
            f"Sheet {sheet}: read as {found['brand']}'s format at score {found['score']}, accepted because "
            f"the {where} names {hint} (without it {MATCH_THRESHOLD} is needed)."
        )
    return None


async def _read_document(
    ctx: ToolExecContext,
    file_id: str,
    kind_hint: str | None,
    profiles: list[FormatProfile],
    brand: str | None = None,
) -> ReadTableResult:
    """Steps S1/S2 and T1 to T5 for one document; T4 requests are listed, not answered."""
    data, stored = await _read_file(ctx, file_id)
    name = str(stored.name)
    kind = cast(Kind, kind_hint) if kind_hint in KNOWN_KINDS else detect(data, name)[0]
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
        "file_id": file_id,
        "kind": kind,
        "size": len(data),
        "sha256": getattr(stored, "sha256", None),
        "extension": extension(name),
        "extension_mismatch": extension_mismatch(name, kind),
        "brand_hint": brand,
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
        reading = await asyncio.to_thread(read_sheets, extraction.sheets, profiles, brand)
        intake.update(
            headers=[SheetHeader(**h) for h in reading.headers],
            skipped_sheets=[SkippedSheet(**k) for k in reading.skipped],
            formats=[SheetFormat(**f) for f in reading.formats],
            visit_reads=[SheetVisits(**v) for v in reading.visit_reads],
            vehicle_read=VehicleRead(**reading.vehicle_read),
        )
        result = ReadTableResult(**intake, tabular=False)
        if reading.tabular and reading.extraction is not None:
            body = json.dumps(reading.extraction, ensure_ascii=False).encode()
            notes = list(reading.notes)
            if cut := [r.name for r in sheet_reads if r.truncated]:
                notes.append(f"Only the first {MAX_ROWS:,} rows were read from: {', '.join(cut)}.")
            notes.extend(f"Sheet {k['sheet']} was not read: {k['reason']}." for k in reading.skipped)
            notes.extend(_unknown_format_note(f) for f in reading.formats if f["profile"] is None)
            notes.extend(n for f in reading.formats if (n := _hint_note(f)) is not None)
            notes.extend(_draft_note(f) for f in reading.formats if f.get("approval") == "pending")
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
                column_maps=await _column_maps(ctx, name, file_id, kind, reading),
            )
    return result


async def _column_maps(
    ctx: ToolExecContext, document: str, file_id: str, kind: str, reading: TableReading
) -> list[ColumnMapRequest]:
    requests: list[ColumnMapRequest] = []
    for request in reading.unmapped:
        text = request_text(document, request)
        text_file_id = await _save(
            ctx, f"{document}.{request['sheet']}.columns.txt", "text/plain; charset=utf-8", text.encode()
        )
        requests.append(
            ColumnMapRequest(
                file_id=file_id,
                document=document,
                kind=kind,
                sheet=request["sheet"],
                text_file_id=text_file_id,
                header=request["header"],
                known=request["known"],
                columns=[c["header"] for c in request["columns"]],
                closest=request.get("closest"),
                brand=request.get("brand"),
                reason=request.get("reason", "unknown_format"),
            )
        )
    return requests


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
    result = await _read_document(ctx, args.file_id, args.kind, await _profiles(ctx), args.brand)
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
        # T6 event: rows kept and dropped (empty, or values only in unknown / contact columns) per sheet.
        rows_kept={h.sheet: h.kept for h in result.headers},
        rows_dropped={h.sheet: h.dropped for h in result.headers},
        # T3 event: chosen format, its score and the runner-up per sheet.
        format_profiles={f.sheet: f.profile for f in result.formats},
        format_scores={f.sheet: f.score for f in result.formats},
        format_brand_hint={f.sheet: f.hint for f in result.formats},
        format_hint_source={f.sheet: f.hint_source for f in result.formats},
        format_hint_matched={f.sheet: f.hint_matched for f in result.formats},
        format_runner_up={
            f.sheet: f.candidates[1].model_dump() if len(f.candidates) > 1 else None for f in result.formats
        },
        draft_formats=[f.profile for f in result.formats if f.approval == "pending"],
        # T7 event: layout, key used and rows continued per sheet.
        layouts={v.sheet: v.layout for v in result.visit_reads},
        visit_keys={v.sheet: v.keys for v in result.visit_reads},
        rows_continued={v.sheet: v.continued for v in result.visit_reads},
        # T8 event: lines by type, visits whose codes were not attached.
        lines_by_type={
            k: sum(getattr(v.lines, k) for v in result.visit_reads) for k in ("labour", "part", "other")
        },
        visits_codes_unattached=sum(v.codes_unattached for v in result.visit_reads),
        # T9 event: visits with tax added or summed from lines, amounts summed from lines.
        visits_tax_added=sum(v.tax_added for v in result.visit_reads),
        visits_tax_from_lines=sum(v.tax_from_lines for v in result.visit_reads),
        amounts_summed_from_lines={v.sheet: v.summed for v in result.visit_reads if v.summed},
        # T10 event: visits filled by value maps, known words left to classify, new words per header.
        values_mapped={v.sheet: v.values_mapped for v in result.visit_reads if v.values_mapped},
        values_left=sum(v.values_left for v in result.visit_reads),
        values_unmapped={v.sheet: v.values_unmapped for v in result.visit_reads if v.values_unmapped},
        # T11 event: where make and fuel type came from, and a VIN that disagrees with the make.
        vehicle_make_source=result.vehicle_read.make_source,
        vehicle_make_conflict=result.vehicle_read.make_conflict,
        vehicle_fuel_source=result.vehicle_read.fuel_source,
        # T4 event (request side): sheets sent to the columns model step and how many columns each.
        column_map_requests={r.sheet: len(r.columns) for r in result.column_maps},
        column_map_reasons={r.sheet: r.reason for r in result.column_maps},  # unknown_format / weak_match
        kind=result.kind,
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


# --- vehicle.apply_column_maps (step T4, TO RECONSIDER) -----------------------------------------------
class ApplyColumnMapsArgs(BaseModel):
    model_config = ConfigDict(extra="forbid")

    tables: list[dict[str, Any]] = Field(
        min_length=1, max_length=MAX_DOCUMENTS, description="vehicle.read_table results, in upload order"
    )
    requests: list[dict[str, Any]] = Field(
        default_factory=list,
        max_length=MAX_DOCUMENTS * 10,
        description="Every table's column_maps, flattened in order",
    )
    answers: list[dict[str, Any] | None] | None = Field(
        default=None, description="columns step results, same order as requests (null for a failed call)"
    )


class RejectedMapping(BaseModel):
    header: str
    target: str
    reason: str


class DraftFormat(BaseModel):
    """One sheet's T4 outcome: the draft profile (pending review) and what the guard kept."""

    id: str | None = Field(description="Draft profile id; null when the model gave no answer")
    document: str
    sheet: str
    approval: str | None = None
    saved: bool = Field(default=False, description="Stored for review (false when storage is missing)")
    mapped: dict[str, str] = Field(default_factory=dict, description="header -> role.field the guard kept")
    unmapped: list[str] = Field(default_factory=list)
    rejected: list[RejectedMapping] = Field(default_factory=list)


class ApplyColumnMapsResult(BaseModel):
    tables: list[dict[str, Any]] = Field(description="The read_table results, re-read where drafts apply")
    drafts: list[DraftFormat] = Field(default_factory=list)


def _mapped_note(draft: DraftFormat) -> str:
    columns = ", ".join(f'"{h}" as {t}' for h, t in draft.mapped.items())
    stored = "waiting for review" if draft.saved else "not stored (format storage is not configured)"
    return f"Sheet {draft.sheet}: a model mapped {columns}; draft format {draft.id} is {stored}."


@hub_tool(
    "vehicle.apply_column_maps",
    title="Apply model column mappings to unknown spreadsheet formats",
    description=(
        "Step T4: check the columns step's mapping of each unknown-format sheet's unknown columns (allowed "
        "target, asked-about header, no target used twice), store a draft format profile pending review, "
        "and read the spreadsheet again with it. Returns the read_table results in the same order."
    ),
    # It stores a draft profile, so it is a WRITE tool: under a stricter autonomy level the workflow waits for
    # approval at this step (TO RECONSIDER with the tenants that run this workflow).
    side_effect=SideEffect.WRITE,
    timeout_ms=60_000,
    sync_timeout_ms=28_000,
    idempotent=True,
    tags=["vehicle", "document", "extraction"],
)
async def apply_column_maps(args: ApplyColumnMapsArgs, ctx: ToolExecContext) -> ApplyColumnMapsResult:
    answers = list(args.answers or [])
    by_file: dict[str, list[tuple[dict[str, Any], dict[str, Any] | None]]] = {}
    for i, request in enumerate(args.requests):
        by_file.setdefault(str(request.get("file_id")), []).append(
            (request, answers[i] if i < len(answers) else None)
        )
    profiles = await _profiles(ctx)
    tables: list[dict[str, Any]] = []
    drafts: list[DraftFormat] = []
    for table in args.tables:
        pending = by_file.get(str(table.get("file_id")), [])
        new: list[FormatProfile] = []
        notes: list[str] = []
        for request, answer in pending:
            document, sheet = str(request.get("document") or ""), str(request.get("sheet") or "")
            if not isinstance(answer, dict):
                drafts.append(DraftFormat(id=None, document=document, sheet=sheet))
                notes.append(
                    f"Sheet {sheet}: the column-mapping model gave no answer; unknown columns stay unread."
                )
                continue
            asked = {
                "sheet": sheet,
                "header": list(request.get("header") or []),
                "known": dict(request.get("known") or {}),
                "columns": [{"header": h} for h in request.get("columns") or []],
                "closest": request.get("closest"),
                "brand": request.get("brand"),
            }
            mapped, unmapped, rejected = check_answer(asked, answer)
            draft = DraftFormat(
                id=None,
                document=document,
                sheet=sheet,
                mapped=mapped,
                unmapped=unmapped,
                rejected=[RejectedMapping(**r) for r in rejected],
            )
            drafts.append(draft)
            if not mapped:
                notes.append(f"Sheet {sheet}: the column-mapping model mapped no further column.")
                continue
            profile = draft_profile(document, asked, mapped, unmapped)
            draft.id, draft.approval = profile.id, profile.approval
            if ctx.format_profiles is not None:
                stored = await ctx.format_profiles.save_draft(
                    ctx.tenant_id,
                    profile.id,
                    profile.model_dump(mode="json"),
                    {"document": document, "sheet": sheet, "run_id": ctx.run_id, "rejected": rejected},
                )
                draft.saved, draft.approval = True, str(stored.get("approval") or profile.approval)
            new.append(profile)
            notes.append(_mapped_note(draft))
        if not new:
            tables.append({**table, "notes": [*(table.get("notes") or []), *notes]})
            continue
        # Read again with the drafts: T3 now matches each sheet to its draft and T5 reads it profile-first.
        known = {p.id for p in new}
        again = await _read_document(
            ctx,
            str(table["file_id"]),
            table.get("kind"),
            [p for p in profiles if p.id not in known] + new,
            table.get("brand_hint"),
        )
        again.notes = [*again.notes, *notes]
        tables.append(again.model_dump(mode="json"))
    ctx.report(
        # T4 event: per sheet, mapped / unmapped / rejected (by reason) and the draft id.
        column_map_sheets=len(drafts),
        column_maps_unanswered=sum(1 for d in drafts if not d.mapped and not d.unmapped),
        columns_mapped={f"{d.document}/{d.sheet}": len(d.mapped) for d in drafts},
        columns_unmapped={f"{d.document}/{d.sheet}": len(d.unmapped) for d in drafts},
        mappings_rejected=[r.reason for d in drafts for r in d.rejected],
        draft_formats=[d.id for d in drafts if d.id],
        drafts_saved=sum(1 for d in drafts if d.saved),
    )
    return ApplyColumnMapsResult(tables=tables, drafts=drafts)


# --- vehicle.split_visits -----------------------------------------------------------------------------
class SplitArgs(BaseModel):
    model_config = ConfigDict(extra="forbid")

    documents: _StepResults = Field(
        default_factory=list, max_length=MAX_DOCUMENTS, description="doc.parse results (null: parse failed)"
    )
    transcripts: list[Any] | None = Field(
        default=None, max_length=MAX_DOCUMENTS * 50, description="vision step results (re-read pages)"
    )
    brand: str | None = Field(default=None, max_length=100, description="Optional brand hint (e.g. BYD)")
    trace: bool | None = Field(default=False, description="Debug run: return why each document was cut so")


class SplitPiece(BaseModel):
    document_index: int = Field(description="Position in the doc.parse results")
    document: str
    kind: Literal["visit", "window"]
    n: int = Field(description="Visit (or window) number in its document, from 1")
    part: int = Field(description="Part of an over-long visit, from 1")
    parts: int
    key: str | None = Field(default=None, description="The summary key (RO number) that started the visit")
    pages: list[int]
    text_file_id: str
    note: str = Field(description="What the piece is, for the visits prompt")
    facts: dict[str, str] = Field(
        default_factory=dict,
        description="Step P4: visit values the document's summary table prints, read in code (part 1 only)",
    )


class SplitHeader(BaseModel):
    document_index: int
    document: str
    text_file_id: str = Field(description="The document's header and first visit, for the vehicle step")
    vin: str | None = Field(
        default=None,
        description="E1: the VIN the text prints (by code); used when the model gives none or a short one",
    )
    registration_number: str | None = Field(
        default=None, description="E1: the labelled registration (by code)"
    )


class SplitDocument(BaseModel):
    document_index: int
    document: str
    status: Literal["split", "table", "failed"] = Field(
        description="table: read from its tables by code (step D5a), no pieces"
    )
    profile: str | None = None
    score: float = 0.0
    mode: str | None = None
    visits: int = 0
    pieces: int = 0
    expected: list[str] = Field(default_factory=list, description="Summary keys: the visits it lists")
    missing: list[str] = Field(default_factory=list, description="Summary keys not found after the summary")
    chars: int = 0
    sections: list[dict[str, Any]] = Field(
        default_factory=list, description="Per doc.parse section: pages, format, mode and visits"
    )
    # Step D5a: the document's tables read by code (pdf_tables).
    read_by: Literal["table", "cells", "model"] = "model"
    table_visits: int = 0
    table_lines: int = 0
    table_reason: str = ""
    facts: list[dict[str, Any]] = Field(
        default_factory=list, description="read_by cells: per visit, the table's RO, dates, km and totals"
    )
    extraction_file_id: str | None = Field(default=None, description="read_by table: the visits and lines")
    trace: dict[str, Any] | None = Field(
        default=None, description="Debug run only: format scores, each visit start found, each piece"
    )


class SplitResult(BaseModel):
    pieces: list[SplitPiece] = Field(default_factory=list)
    headers: list[SplitHeader] = Field(default_factory=list)
    documents: list[SplitDocument] = Field(default_factory=list)
    pieces_dropped: int = Field(default=0, description="Pieces over MAX_PIECES, not read")


async def split_documents(
    documents: Sequence[dict[str, Any] | None],
    transcripts: Sequence[Any],
    brand: str | None,
    profiles: Sequence[FormatProfile],
    read: Callable[[str], Awaitable[bytes | None]],
    save: Callable[[str, str], Awaitable[str]],
    trace: bool = False,
) -> SplitResult:
    """``vehicle.split_visits`` without the tool context: ``read`` gives a stored file's bytes (None: gone),
    ``save(name, text)`` stores a text file and gives its ID. ``trace``: a debug run, each document's result
    says why it was cut so."""
    vision = vision_texts(list(transcripts))
    result = SplitResult()
    several: list[str] = []  # documents that hold more than one vehicle's history
    for i, parsed in enumerate(documents):
        name = str((parsed or {}).get("document") or f"document {i + 1}")
        pages = {n: text for (document, n), text in vision.items() if document == name}
        file_id = (parsed or {}).get("markdown_file_id")
        data = await read(file_id) if isinstance(file_id, str) else None
        markdown = data.decode("utf-8", errors="replace") if data is not None else ""
        # A photo has no Markdown of its own, only its vision transcript.
        if not isinstance(parsed, dict) or parsed.get("status") == "failure" or not (markdown or pages):
            result.documents.append(SplitDocument(document_index=i, document=name, status="failed"))
            continue
        text = pieces_of.document_text(markdown, pages)
        vins, registrations = vehicle_ids(text)
        if len(vins) > 1 or len(registrations) > 1:
            several.append(
                f"{name} (VIN {', '.join(vins) or '-'}; registration {', '.join(registrations) or '-'})"
            )
            continue
        sections = parsed.get("sections")
        # B10: without a brand from the caller, the VIN's maker names the format's brand, as for spreadsheets.
        hint = brand or (vin_make(vins[0]) if vins else None)
        split, match = split_sections(text, sections if isinstance(sections, list) else [], profiles, hint)
        tables_id = parsed.get("tables_file_id")
        raw = await read(tables_id) if isinstance(tables_id, str) else None
        try:
            tables = json.loads(raw) if raw is not None else []
        except ValueError:
            tables = []
        if pages and isinstance(tables, list):
            # B11 (R28): a page the vision model re-read was a poor OCR read; its Docling tables are not
            # read by code (the model reads the vision text instead).
            tables = [t for t in tables if not (isinstance(t, dict) and t.get("page") in pages)]
        tread = pdf_tables.read(tables if isinstance(tables, list) else [], profiles, hint, split.expected)
        extraction_file_id = None
        if tread.path == "table" and tread.extraction is not None:
            extraction_file_id = await save(f"{name}.tables-read.json", json.dumps(tread.extraction))
        result.headers.append(
            SplitHeader(
                document_index=i,
                document=name,
                text_file_id=await save(f"{name}.vehicle.txt", pieces_of.vehicle_text(split)),
                vin=vins[0] if vins else None,
                registration_number=registrations[0] if registrations else None,
            )
        )
        # Read by code (step D5a): no visit pieces; the header still goes to the vehicle step.
        body = [] if extraction_file_id else [p for p in split.pieces if p.kind != "header"]
        parts = Counter(p.n for p in body if p.kind == "visit")
        for piece in body:
            if len(result.pieces) >= MAX_PIECES:
                result.pieces_dropped += 1
                continue
            label = f"{piece.kind}-{piece.n}" + (f".{piece.part}" if piece.part > 1 else "")
            result.pieces.append(
                SplitPiece(
                    document_index=i,
                    document=name,
                    kind=cast(Literal["visit", "window"], piece.kind),
                    n=piece.n,
                    part=piece.part,
                    parts=parts.get(piece.n, 1) if piece.kind == "visit" else 1,
                    key=piece.key,
                    pages=piece.pages,
                    text_file_id=await save(f"{name}.{label}.txt", piece.text),
                    note=pieces_of.note(piece, name, split.visits, parts.get(piece.n, 1)),
                    facts=piece.facts,
                )
            )
        result.documents.append(
            SplitDocument(
                document_index=i,
                document=name,
                status="table" if extraction_file_id else "split",
                profile=match.profile,
                score=match.score,
                mode=split.mode,
                visits=split.visits,
                pieces=len(body),
                expected=split.expected,
                missing=split.missing,
                chars=split.chars,
                sections=split.sections,
                read_by=cast(Literal["table", "cells", "model"], tread.path),
                table_visits=tread.visits,
                table_lines=tread.lines,
                table_reason=tread.reason,
                facts=tread.facts,
                extraction_file_id=extraction_file_id,
                trace=(
                    {
                        "format": {
                            "chosen": match.profile,
                            "score": match.score,
                            "candidates": match.candidates,
                            "hint": match.hint,
                            "hint_matched": match.hint_matched,
                        },
                        "tables": {"path": tread.path, "reason": tread.reason, "visits": tread.visits},
                        **split.trace,
                    }
                    if trace
                    else None
                ),
            )
        )
    if several:
        raise ToolFailure(
            "MULTIPLE_VEHICLES",
            "A file holds the service history of more than one vehicle: "
            + "; ".join(several)
            + ". Upload one vehicle's history per file.",
            details={"documents": several},
        )
    return result


@hub_tool(
    "vehicle.split_visits",
    title="Split service documents into visits",
    description=(
        "Step P1: find each parsed document's export format from its labels and cut its text into one "
        "piece per service visit (or overlapping windows when the format is unknown), with no model. Each "
        "piece and each document's header are written to files for the vehicle and visits model steps."
    ),
    side_effect=SideEffect.READ,
    timeout_ms=60_000,
    idempotent=True,
    tags=["vehicle", "document", "extraction"],
)
async def split_document_visits(args: SplitArgs, ctx: ToolExecContext) -> SplitResult:
    async def read(file_id: str) -> bytes | None:
        try:
            data, _ = await _read_file(ctx, file_id)
        except ToolFailure:
            return None
        return data

    async def save(name: str, text: str) -> str:
        return await _save(ctx, name, "text/plain; charset=utf-8", text.encode())

    result = await split_documents(
        args.documents, args.transcripts or [], args.brand, await _profiles(ctx), read, save, bool(args.trace)
    )
    ctx.report(
        documents=len(result.documents),
        pieces=len(result.pieces),
        pieces_dropped=result.pieces_dropped,
        visits=sum(d.visits for d in result.documents),
        modes=dict(Counter(d.mode or d.status for d in result.documents)),
        section_modes=dict(Counter(s["mode"] for d in result.documents for s in d.sections)),
        profiles=[d.profile for d in result.documents],
        # Step D5a event: how each document is read, and what its tables gave.
        read_by={d.document: d.read_by for d in result.documents},
        table_visits={d.document: d.table_visits for d in result.documents},
        table_lines={d.document: d.table_lines for d in result.documents},
        table_reasons={d.document: d.table_reason for d in result.documents if d.table_reason},
    )
    return result


async def _table_reads(ctx: ToolExecContext, split: dict[str, Any] | None) -> dict[int, dict[str, Any]]:
    """Step D5a: per parsed document read from its tables by code, the extraction the split stored."""
    tables: dict[int, dict[str, Any]] = {}
    for d in (split or {}).get("documents") or []:
        file_id = d.get("extraction_file_id") if isinstance(d, dict) else None
        if isinstance(file_id, str) and (value := await _read_json(ctx, file_id)) is not None:
            tables[int(d.get("document_index") or 0)] = value
    return tables


def _document_extractions(
    extractions: list[dict[str, Any] | None],
    split: dict[str, Any] | None,
    vehicles: list[Any] | None,
    tables: dict[int, dict[str, Any]] | None = None,
) -> tuple[list[dict[str, Any] | None], list[dict[str, Any]]]:
    """Per parsed document: the visits step's answers as given, or (with split) joined from its pieces and
    the extractions its tables gave (``tables``, step D5a)."""
    if split is None:
        return extractions, []
    return pieces_of.regroup(split, vehicles or [], extractions, tables)


# --- vehicle.plan_classification ----------------------------------------------------------------------
class PlanArgs(BaseModel):
    model_config = ConfigDict(extra="forbid")

    tables: list[dict[str, Any]] = Field(
        min_length=1, max_length=MAX_DOCUMENTS, description="vehicle.read_table results, in upload order"
    )
    extractions: _StepResults = Field(
        default_factory=list,
        max_length=MAX_PIECES,
        description="visits step results for the documents read by the model (tabular=false), same order; "
        "with split, one per piece",
    )
    split: dict[str, Any] | None = Field(default=None, description="vehicle.split_visits result (step P1)")
    vehicles: _StepResults | None = Field(
        default=None, max_length=MAX_DOCUMENTS, description="vehicle step results, one per split header"
    )


class Batch(BaseModel):
    document_index: int
    document: str
    visit_indexes: list[int]
    lines: int
    text_file_id: str


class CodeDecisions(BaseModel):
    """Steps C2-C4: what code decided before the classifier, and what is left for it."""

    visits: int = Field(default=0, description="Visits in all documents")
    decided: int = Field(default=0, description="C4: visits decided completely by code, not sent to classify")
    leftover_visits: int = Field(default=0, description="C4: visits sent to classify")
    leftover_lines: int = Field(default=0, description="C4: lines no wording rule labels (visits sent)")
    lines_by_rule: int = Field(default=0, description="C1: lines labelled by a wording rule")
    left: dict[str, int] = Field(
        default_factory=dict, description="C4: visits left for classify per reason (service_type, ...)"
    )
    rules: dict[str, int] = Field(default_factory=dict, description="C2: visits per visit rule applied")
    key_work_by_rule: int = Field(default=0, description="C3: visits with key work from labelled lines")


class PlanResult(BaseModel):
    batches: list[Batch]
    code: CodeDecisions = Field(default_factory=CodeDecisions)


def _code_decisions(documents: list[tuple[int, str, dict[str, Any]]]) -> CodeDecisions:
    found = CodeDecisions()
    left: Counter[str] = Counter()
    rules: Counter[str] = Counter()
    for _, _, extraction in documents:
        for visit in extraction.get("service_visits") or []:
            if not isinstance(visit, dict):
                continue
            lines = [line for line in visit.get("lines") or [] if isinstance(line, dict)]
            found.visits += 1
            found.lines_by_rule += sum(1 for line in lines if rule_label(line) is not None)
            rules.update(rule for _, rule, _ in visit_rules(visit).values())
            found.key_work_by_rule += bool(key_work_by_rule(lines))
            if reasons := leftovers(visit):
                found.leftover_visits += 1
                found.leftover_lines += reasons.get("lines", 0)
                left.update(reasons.keys())
            else:
                found.decided += 1
    found.left, found.rules = dict(left), dict(rules)
    return found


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
    per_document, _ = _document_extractions(
        args.extractions, args.split, args.vehicles, await _table_reads(ctx, args.split)
    )
    documents: list[tuple[int, str, dict[str, Any]]] = []
    pending = 0
    for i, table in enumerate(args.tables):
        name = str(table.get("document") or f"document {i + 1}")
        extraction: dict[str, Any] | None
        if table.get("tabular"):
            extraction = from_tables.get(str(table.get("extraction_file_id")))
        else:
            extraction = per_document[pending] if pending < len(per_document) else None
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
    code = _code_decisions(documents)
    ctx.report(
        batches=len(batches),
        visits=sum(len(b.visit_indexes) for b in batches),
        # C2-C4 events: visits decided by code, what is left for the classifier and why, rules applied.
        visits_total=code.visits,
        visits_decided_by_code=code.decided,
        leftover_visits=code.leftover_visits,
        leftover_lines=code.leftover_lines,
        leftover_reasons=code.left,
        lines_labelled_by_rule=code.lines_by_rule,
        visit_rules=code.rules,
        key_work_by_rule=code.key_work_by_rule,
        classify_skipped=code.visits > 0 and not batches,
    )
    return PlanResult(batches=batches, code=code)


# --- vehicle.assemble_history -------------------------------------------------------------------------


class AssembleArgs(BaseModel):
    model_config = ConfigDict(extra="forbid")

    documents: _StepResults = Field(
        default_factory=list,
        max_length=MAX_DOCUMENTS,
        description="doc.parse results, in upload order (null: that parse failed)",
    )
    extractions: _StepResults = Field(
        default_factory=list,
        max_length=MAX_PIECES,
        description="Per-document vehicle and service-visit extractions, same order as documents; with "
        "split, the visits step's answers, one per piece",
    )
    split: dict[str, Any] | None = Field(default=None, description="vehicle.split_visits result (step P1)")
    vehicles: _StepResults | None = Field(
        default=None, max_length=MAX_DOCUMENTS, description="vehicle step results, one per split header"
    )
    classifications: _StepResults = Field(
        default_factory=list,
        max_length=MAX_BATCHES,
        description=(
            "classify results: one per batch when batches is given, else one per document (matched to "
            "service visits and lines by index)"
        ),
    )
    tables: _StepItems = Field(
        default_factory=list,
        max_length=MAX_DOCUMENTS,
        description="vehicle.read_table results, in upload order; documents/extractions then list the rest",
    )
    batches: _StepItems = Field(
        default_factory=list, max_length=MAX_BATCHES, description="vehicle.plan_classification batches"
    )
    skipped: list[dict[str, Any]] | None = Field(
        default=None,
        max_length=MAX_DOCUMENTS,
        description="Uploads the router did not store (empty, unsupported, password-protected, repeated)",
    )
    repairs: list[dict[str, Any]] | None = Field(
        default=None, max_length=MAX_BATCHES, description="vehicle.plan_repairs requests (step E8)"
    )
    repair_answers: list[dict[str, Any] | None] | None = Field(
        default=None,
        max_length=MAX_BATCHES,
        description="repair step results, same order (null: failed call)",
    )


def _unread_pieces(tables: list[dict[str, Any]], failed: list[dict[str, Any]]) -> list[ReviewItem]:
    """Step P1: a review item for every piece whose model call gave no answer (on_item_error: continue)."""
    parsed_at = [i for i, t in enumerate(tables) if not t.get("tabular")]  # parse position -> upload position
    items = []
    for piece in failed:
        k = piece.get("document_index")
        at = parsed_at[k] if isinstance(k, int) and 0 <= k < len(parsed_at) else 0
        name = str(piece.get("document") or "")
        pages = piece.get("pages") or []
        if piece.get("kind") == "header":
            what, code = "the vehicle details were not read", "VEHICLE_NOT_READ"
        else:
            label = f"visit {piece.get('n')}" if piece.get("kind") == "visit" else f"window {piece.get('n')}"
            part = f" (part {piece.get('part')})" if int(piece.get("part") or 1) > 1 else ""
            key = f", RO {piece.get('key')}" if piece.get("key") else ""
            what, code = f"{label}{part}{key} was not read", "VISIT_NOT_READ"
        items.append(
            ReviewItem(
                severity="warning",
                code=code,
                path=f"documents[{at}]",
                message=f"{name}: {what} (the model call failed); check the pages {pages} by hand.",
                source=[Source(document=name, page=pages[0] if pages else None)] if name else [],
            )
        )
    return items


def _missing_visits(
    tables: list[dict[str, Any]], split: dict[str, Any] | None, history: ServiceHistory
) -> list[ReviewItem]:
    """Step P2: a warning for every document whose history has fewer visits than the split found."""
    if split is None:
        return []
    parsed_at = [i for i, t in enumerate(tables) if not t.get("tabular")]  # parse position -> upload position
    visits = [(v.repair_order_number, [s.document for s in v.source]) for v in history.service_visits]
    items = []
    for short in pieces_of.missing_visits(split, visits):
        k = short["document_index"]
        at = parsed_at[k] if isinstance(k, int) and 0 <= k < len(parsed_at) else 0
        name, pages = short["document"], short["pages"]
        named = f"; not found: RO {', '.join(short['missing'])}" if short["missing"] else ""
        items.append(
            ReviewItem(
                severity="warning",
                code="MISSING_VISITS",
                path=f"documents[{at}]",
                message=f"{name}: the document has {short['expected']} visits, the history "
                f"{short['found']}{named}. Check them by hand.",
                source=[Source(document=name, page=pages[0] if pages else None)],
            )
        )
    return items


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
    e1, e2, evaluation = E1Stats(), E2Stats(), Evaluation()
    repairs = args.repairs or []
    extractions, unread = _document_extractions(
        args.extractions, args.split, args.vehicles, await _table_reads(ctx, args.split)
    )
    # Repair paths name document positions (combine's order); without tables, the parsed documents' own.
    as_read = (
        [x for (*_, x) in document_inputs(args.tables, args.documents, extractions)]
        if args.tables
        else extractions
    )
    rechecked = recheck(repairs, args.repair_answers, date.today(), as_read)  # step E9
    if args.tables:
        history = combine(
            args.tables,
            args.documents,
            extractions,
            await _table_extractions(ctx, args.tables),
            args.batches,
            args.classifications,
            skipped=args.skipped or [],
            stats=e1,
            required=e2,
            evaluation=evaluation,
            fixes=rechecked.fixes,
        )
    elif args.documents:
        history = assemble(
            [d if d is not None else {"status": "failure"} for d in args.documents],  # null: parse failed
            extractions,
            args.classifications,
            stats=e1,
            required=e2,
            evaluation=evaluation,
            fixes=rechecked.fixes,
        )
    else:
        raise ToolFailure("TOOL_ARGS_INVALID", "Give tables (workflow use) or documents.")
    history.review.extend(_unread_pieces(args.tables, unread))
    history.review.extend(_missing_visits(args.tables, args.split, history))
    for i, request in enumerate(repairs):
        answers = args.repair_answers or []
        if not isinstance(answers[i] if i < len(answers) else None, dict):
            name = str(request.get("document") or "")
            history.review.append(
                ReviewItem(
                    severity="info",
                    code="REPAIR_UNANSWERED",
                    path=f"documents[{request.get('document_index', 0)}]",
                    message=f"{name}: the repair model gave no answer; "
                    f"{len(request.get('fields') or [])} field(s) keep their review items.",
                    source=[Source(document=name)] if name else [],
                )
            )
    ctx.report(
        documents=len(history.documents),
        service_visits=len(history.service_visits),
        review=len(history.review),
        errors=sum(1 for r in history.review if r.severity == "error"),
        # E1 event: values read per field, values that did not read, values rewritten, day/month order.
        fields_normalised=sum(e1.ok.values()),
        values_rewritten=dict(e1.rewritten),
        values_unreadable=dict(e1.invalid),
        date_orders=e1.date_orders,
        # E2 event: Tier 1 gaps per field, core / one-of gaps, fields a format carries but the file lacks,
        # and Tier 1 fields the document's format does not carry at all.
        tier1_missing=dict(e2.tier1_missing),
        required_missing=dict(e2.required_missing),
        format_fields_absent=e2.format_absent,
        tier1_not_in_format=e2.not_in_format,
        # E3-E6 events on the final values: problems by field and rule (E3, E4) and by rule (E5, E6).
        format_failures=dict(evaluation.e3),
        values_not_allowed=dict(evaluation.e4),
        cross_field_failures=dict(evaluation.e5),
        record_failures=dict(evaluation.e6),
        # E9 event: proposed values accepted, still failing (by reason), requests without an answer.
        repair_fields_asked=rechecked.asked,
        repair_fields_fixed=len(rechecked.fixes),
        repair_fields_failing=len(rechecked.rejected),
        repair_rejected=dict(rechecked.reasons),
        repair_unanswered=rechecked.unanswered,
    )
    return history


# --- vehicle.plan_repairs -----------------------------------------------------------------------------
class RepairArgs(AssembleArgs):
    transcripts: list[Any] | None = Field(
        default=None, max_length=MAX_DOCUMENTS * 50, description="vision step results (re-read pages)"
    )


class RepairField(BaseModel):
    path: str = Field(description="documents[i].service_visits[j].field, as the document gave the record")
    section: str
    field: str
    code: str = Field(
        description="What E1-E4 found: VALUE_UNREADABLE, VALUE_OUT_OF_RANGE, MISSING_FIELD, ..."
    )


class RepairRequest(BaseModel):
    document: str
    document_index: int
    text_file_id: str
    fields: list[RepairField]


class RepairPlan(BaseModel):
    requests: list[RepairRequest] = Field(default_factory=list)
    records_passed: int = Field(default=0, description="E7: records with no Tier 1 problem a model could fix")
    records_to_repair: int = Field(default=0, description="E7: records sent to repair")
    fields_by_reason: dict[str, int] = Field(default_factory=dict, description="E7: fields sent per problem")
    fields_not_sent: int = Field(default=0, description="E8: fields over the request limits")


async def _pages(
    ctx: ToolExecContext, parsed: dict[str, Any] | None, name: str, vision: Any
) -> dict[int, str]:
    pages: dict[int, str] = {}
    if parsed and isinstance(file_id := parsed.get("markdown_file_id"), str):
        try:
            data, _ = await _read_file(ctx, file_id)
            pages = page_texts(data.decode("utf-8", errors="replace"))
        except ToolFailure:
            pages = {}
    pages.update({n: text for (document, n), text in vision.items() if document == name})
    return pages


@hub_tool(
    "vehicle.plan_repairs",
    title="Plan model repair of failing service-history fields",
    description=(
        "Steps E3-E8: assemble the history once, find the Tier 1 fields that are unreadable, out of their "
        "format or not allowed (and, in a document, missed on some records), and write one repair request "
        "per document and few records (text_file_id) for the repair model step. Nothing is changed here."
    ),
    side_effect=SideEffect.READ,
    timeout_ms=30_000,
    idempotent=True,
    tags=["vehicle", "document", "extraction"],
)
async def plan_repairs(args: RepairArgs, ctx: ToolExecContext) -> RepairPlan:
    if not args.tables:
        raise ToolFailure("TOOL_ARGS_INVALID", "Give tables (the workflow's read_table results).")
    from_tables = await _table_extractions(ctx, args.tables)
    per_document, _ = _document_extractions(
        args.extractions, args.split, args.vehicles, await _table_reads(ctx, args.split)
    )
    evaluation = Evaluation()
    combine(
        args.tables,
        args.documents,
        per_document,
        from_tables,
        args.batches,
        args.classifications,
        skipped=args.skipped or [],
        evaluation=evaluation,
    )
    inputs = document_inputs(args.tables, args.documents, per_document)
    extractions: dict[int, dict[str, Any] | None] = {}
    for i, (_, tabular, _, extraction) in enumerate(inputs):
        found = from_tables.get(str(args.tables[i].get("extraction_file_id"))) if tabular else extraction
        extractions[i] = found if isinstance(found, dict) else None
    spreadsheets = {i for i, (_, tabular, _, _) in enumerate(inputs) if tabular}

    def page_of(record: str) -> int | None:
        found = split_path(f"{record}.x")
        if found is None:
            return None
        rows = locate(extractions.get(found[0]) or {}, found[1]) or {}
        page = rows.get("page")
        if page is None and ".lines[" in found[1]:
            page = (locate(extractions.get(found[0]) or {}, found[1].split(".lines[")[0]) or {}).get("page")
        return int(page) if isinstance(page, int | float) and page >= 1 else None

    decision = decide(evaluation, lambda i: i in spreadsheets, page_of)  # step E7
    vision = vision_texts(args.transcripts or [])
    pages = {
        i: await _pages(ctx, parsed, name, vision)
        for i, (name, tabular, parsed, _) in enumerate(inputs)
        if not tabular and i in decision.repair
    }
    planned, left = repair_requests(  # step E8
        decision, {i: name for i, (name, *_) in enumerate(inputs)}, extractions, pages, spreadsheets
    )
    requests = []
    for n, request in enumerate(planned, 1):
        text_file_id = await _save(
            ctx,
            f"{request['document']}.repair-{n}.txt",
            "text/plain; charset=utf-8",
            request["text"].encode(),
        )
        requests.append(
            RepairRequest(
                document=request["document"],
                document_index=request["document_index"],
                text_file_id=text_file_id,
                fields=[RepairField(**f) for f in request["fields"]],
            )
        )
    plan = RepairPlan(
        requests=requests,
        records_passed=decision.records_passed,
        records_to_repair=decision.records_to_repair,
        fields_by_reason=dict(decision.reasons),
        fields_not_sent=left,
    )
    ctx.report(
        # E3-E6 events on the values as read (before repair).
        format_failures=dict(evaluation.e3),
        values_not_allowed=dict(evaluation.e4),
        cross_field_failures=dict(evaluation.e5),
        record_failures=dict(evaluation.e6),
        # E7 event: records passed / sent to repair, fields per problem. E8: requests, fields over limits.
        records_passed=plan.records_passed,
        records_to_repair=plan.records_to_repair,
        repair_reasons=plan.fields_by_reason,
        repair_requests=len(requests),
        repair_fields=sum(len(r.fields) for r in requests),
        repair_fields_not_sent=left,
        repair_skipped=not requests,
    )
    return plan
