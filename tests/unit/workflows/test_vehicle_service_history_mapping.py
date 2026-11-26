"""Step T4: model column mapping of unknown export formats, the guard, draft profiles and the re-read (T5)."""

from __future__ import annotations

from pathlib import Path
from typing import Any

import yaml

from agent_hub.tools.context import ToolExecContext
from agent_hub.workflows.library.vehicle_service_history.columns import NO_TARGET, TARGETS
from agent_hub.workflows.library.vehicle_service_history.formats import detect_format, load_profiles
from agent_hub.workflows.library.vehicle_service_history.mapping import (
    check_answer,
    draft_id,
    draft_profile,
    request_text,
)
from agent_hub.workflows.library.vehicle_service_history.table import read_sheets
from agent_hub.workflows.library.vehicle_service_history.tool import (
    ApplyColumnMapsArgs,
    ReadTableArgs,
    apply_column_maps,
    read_table,
)
from unit.workflows.test_vehicle_service_history_table import _Files

ROOT = Path(__file__).resolve().parents[3]
# An unknown export: RO No, Service Date and Reg No are known; "Odo Kms", "Frame ID" and "Cust Mob" are not.
HEADER = ["RO No", "Service Date", "Reg No", "Odo Kms", "Frame ID", "Cust Mob", "Blank Col"]
ROWS = [
    ["R1", "01/01/2024", "KA01AB1234", "5000", "MA3EWDE1S00123456", "9876500000", ""],
    ["R2", "01/06/2024", "KA01AB1234", "10200", "MA3EWDE1S00123456", "9876500000", ""],
]
CSV = "\n".join(",".join(row) for row in [HEADER, *ROWS]).encode()


def _request() -> dict[str, Any]:
    reading = read_sheets([{"name": "Sheet1", "rows": [HEADER, *ROWS]}])
    assert reading.formats[0]["profile"] is None and len(reading.unmapped) == 1
    return reading.unmapped[0]


class _Drafts:
    """``store.format_profiles.FormatProfileStore`` in memory."""

    def __init__(self) -> None:
        self.rows: dict[str, dict[str, Any]] = {}

    async def list(self, tenant_id: str, approvals: tuple[str, ...] = (), *, limit: int = 200) -> Any:
        return [r for r in self.rows.values() if r["approval"] in approvals]

    async def save_draft(
        self, tenant_id: str, profile_id: str, profile: dict[str, Any], source: dict[str, Any]
    ) -> Any:
        existing = self.rows.get(profile_id)
        if existing is not None and existing["approval"] != "rejected":
            return existing
        row = {"id": profile_id, "approval": "pending", "profile": profile, "source": source}
        self.rows[profile_id] = row
        return row


def test_answer_schema_lists_every_target() -> None:
    workflow = yaml.safe_load((ROOT / "config/workflows/vehicle-service-history.yaml").read_text())
    step = next(s for s in workflow["spec"]["steps"] if s["id"] == "columns")
    target = step["llm"]["output_schema"]["properties"]["columns"]["items"]["properties"]["target"]
    assert target["enum"] == [*TARGETS, NO_TARGET]


def test_unknown_columns_with_data_are_listed_with_samples() -> None:
    request = _request()
    assert request["known"] == {
        "RO No": "visit.repair_order_number",
        "Service Date": "visit.service_date",
        "Reg No": "vehicle.registration_number",
    }
    # Empty columns are not asked about; samples are distinct values.
    assert request["columns"] == [
        {"header": "Odo Kms", "samples": ["5000", "10200"]},
        {"header": "Frame ID", "samples": ["MA3EWDE1S00123456"]},
        {"header": "Cust Mob", "samples": ["9876500000"]},
    ]
    text = request_text("dms.csv", request)
    assert '- "Odo Kms": 5000 | 10200' in text and '- "RO No" -> visit.repair_order_number' in text
    assert "- visit.odometer_reading: e.g." in text and f'"{NO_TARGET}"' in text
    # A known format sends nothing to the model.
    known = read_sheets([{"name": "Sheet1", "rows": [HEADER[:3], ROWS[0][:3]]}])
    assert known.unmapped == []


def test_guard_keeps_only_safe_answers() -> None:
    request = _request()
    answer = {
        "columns": [
            {"header": "Odo Kms", "target": "visit.odometer_reading"},
            {"header": "Frame ID", "target": "visit.repair_order_number"},  # a known column has it
            {"header": "Cust Mob", "target": "ignore.contact"},
            {"header": "Odo Kms", "target": "visit.service_number"},  # answered twice
            {"header": "Remarks", "target": "visit.customer_complaint"},  # not asked
            {"header": "Frame ID", "target": "vehicle.chassis"},  # not a target (and a second answer)
        ]
    }
    mapped, unmapped, rejected = check_answer(request, answer)
    assert mapped == {"Odo Kms": "visit.odometer_reading", "Cust Mob": "ignore.contact"}
    assert unmapped == ["Frame ID"]
    assert [(r["header"], r["reason"]) for r in rejected] == [
        ("Frame ID", 'already read from column "RO No"'),
        ("Odo Kms", "answered twice; the first answer was kept"),
        ("Remarks", "not one of the columns asked about"),
        ("Frame ID", "answered twice; the first answer was kept"),
    ]
    # Two unknown columns may not take the same field; "none" and garbage answers map nothing.
    twice = {"columns": [{"header": h, "target": "vehicle.vin"} for h in ("Odo Kms", "Frame ID")]}
    assert check_answer(request, twice)[0] == {"Odo Kms": "vehicle.vin"}
    assert check_answer(request, {"columns": [{"header": "Odo Kms", "target": "none"}]})[0] == {}
    assert check_answer(request, "not json")[:2] == ({}, ["Odo Kms", "Frame ID", "Cust Mob"])


def test_draft_profile_matches_the_same_export_and_fills_its_columns() -> None:
    request = _request()
    mapped = {"Odo Kms": "visit.odometer_reading", "Frame ID": "vehicle.vin"}
    draft = draft_profile("dms.csv", request, mapped, ["Cust Mob"])
    assert draft.id == draft_id(list(reversed(HEADER))) and draft.id.startswith("t4_")
    assert draft.approval == "pending" and draft.source_kind == "spreadsheet"
    odo = next(f for f in draft.fields if f.name == "Odo Kms")
    assert (odo.maps_to, odo.canonical, odo.tier) == ("visit.odometer_reading", "odometer_reading", 1)
    assert next(f for f in draft.fields if f.name == "Cust Mob").maps_to is None
    profiles = [*load_profiles(), draft]
    assert detect_format(HEADER, profiles).profile == draft.id
    reading = read_sheets([{"name": "Sheet1", "rows": [HEADER, *ROWS]}], profiles)
    assert reading.formats[0]["approval"] == "pending" and reading.unmapped == []
    extraction = reading.extraction
    assert extraction is not None and extraction["vehicle"]["vin"] == "MA3EWDE1S00123456"
    assert [v["odometer_reading"] for v in extraction["service_visits"]] == ["5000", "10200"]


async def test_read_table_and_apply_column_maps_end_to_end() -> None:
    files, drafts = _Files({"fil_csv": ("dms.csv", CSV)}), _Drafts()
    ctx = ToolExecContext(
        tenant_id="t1", user_id="u1", tool_call_id="tcl_1", files=files, format_profiles=drafts
    )
    table = await read_table(ReadTableArgs(file_id="fil_csv", kind="csv"), ctx)
    (request,) = table.column_maps
    assert request.columns == ["Odo Kms", "Frame ID", "Cust Mob"] and request.sheet == "csv"
    assert b"Columns to map" in files.saved[request.text_file_id]
    assert ctx.audit_details["column_map_requests"] == {"csv": 3}

    answer = {"columns": [{"header": "Odo Kms", "target": "visit.odometer_reading"}]}
    tables = [table.model_dump(mode="json")]
    requests = [request.model_dump(mode="json")]
    result = await apply_column_maps(
        ApplyColumnMapsArgs(tables=tables, requests=requests, answers=[answer]), ctx
    )
    (draft,) = result.drafts
    assert (
        draft.saved and draft.approval == "pending" and draft.mapped == {"Odo Kms": "visit.odometer_reading"}
    )
    assert drafts.rows[str(draft.id)]["source"]["document"] == "dms.csv"
    (again,) = result.tables
    assert again["formats"][0]["profile"] == draft.id and again["column_maps"] == []
    assert any("a model mapped" in n and "waiting for review" in n for n in again["notes"])
    assert any("not yet reviewed" in n for n in again["notes"])
    assert ctx.audit_details["columns_mapped"] == {"dms.csv/csv": 1}
    assert ctx.audit_details["draft_formats"] == [draft.id]

    # The next upload of the same export is read with the stored draft: no model call is requested.
    later = await read_table(ReadTableArgs(file_id="fil_csv", kind="csv"), ctx)
    assert later.column_maps == [] and later.formats[0].approval == "pending"
    # A rejected draft is no longer used.
    drafts.rows[str(draft.id)]["approval"] = "rejected"
    assert (await read_table(ReadTableArgs(file_id="fil_csv", kind="csv"), ctx)).column_maps


async def test_failed_model_call_keeps_the_first_reading() -> None:
    files = _Files({"fil_csv": ("dms.csv", CSV)})
    ctx = ToolExecContext(tenant_id="t1", user_id="u1", tool_call_id="tcl_1", files=files)  # no draft store
    table = await read_table(ReadTableArgs(file_id="fil_csv", kind="csv"), ctx)
    args = ApplyColumnMapsArgs(
        tables=[table.model_dump(mode="json")],
        requests=[r.model_dump(mode="json") for r in table.column_maps],
        answers=[None],
    )
    result = await apply_column_maps(args, ctx)
    assert result.drafts[0].id is None and result.tables[0]["visits"] == table.visits
    assert any("gave no answer" in n for n in result.tables[0]["notes"])
    # Without storage a mapping is still applied to this run, and the note says it was not stored.
    answer = {"columns": [{"header": "Odo Kms", "target": "visit.odometer_reading"}]}
    stored = await apply_column_maps(args.model_copy(update={"answers": [answer]}), ctx)
    assert not stored.drafts[0].saved and any("not stored" in n for n in stored.tables[0]["notes"])


def test_brand_hint_is_the_draft_brand_and_its_profile_the_context() -> None:
    reading = read_sheets([{"name": "Sheet1", "rows": [HEADER, *ROWS]}], brand="Tata")
    (request,) = reading.unmapped
    assert request["brand"] == "Tata Motors" and request["closest"]["profile"] == "tata_pdf_v1"
    assert "Closest known export format: Tata Motors" in request_text("dms.csv", request)
    draft = draft_profile("dms.csv", request, {"Odo Kms": "visit.odometer_reading"}, [])
    assert draft.brand == "Tata Motors"
    # The VIN column (MA3... = Maruti Suzuki) gives the hint when none is given.
    by_vin = read_sheets([{"name": "Sheet1", "rows": [HEADER, *ROWS]}])
    assert by_vin.formats[0]["hint"] is None  # "Frame ID" is not a known VIN column, so no hint


def test_weak_hinted_match_still_sends_unknown_columns_to_the_model() -> None:
    from unit.workflows.test_vehicle_service_history_formats import AUDI_PART

    header = [*AUDI_PART, "Odo Reading X"]
    row = ["WAUZZZ8V0JA000001", "KA01AB1234", "R1", "Paid", "01/01/2024", "5000", "noise", "Oil change", "",
           "1200", "", "5010"]  # fmt: skip
    sheet = [{"name": "Sheet1", "rows": [header, row]}]
    reading = read_sheets(sheet, brand="Audi")
    (found,) = reading.formats
    assert (found["profile"], found["score"], found["hint_matched"]) == ("audi_dms_v1", 0.69, True)
    (request,) = reading.unmapped
    assert request["reason"] == "weak_match" and request["columns"] == [
        {"header": "Odo Reading X", "samples": ["5010"]}
    ]
    assert request["brand"] == "Audi" and request["closest"]["profile"] == "audi_dms_v1"
    assert "read as Audi's export format (score 0.69)" in request_text("audi.csv", request)
    # The draft has the whole header, so the next read picks it at 1.0 and asks nothing.
    draft = draft_profile("audi.csv", request, {"Odo Reading X": "visit.odometer_reading"}, [])
    assert draft.brand == "Audi"
    # T10: the draft carries the Audi value map for the "RO Type" header it has.
    (vm,) = draft.value_maps
    assert (vm.headers, vm.target, vm.lookup("PDI")) == (("RO Type",), "visit.service_type", (True, "Other"))
    again = read_sheets(sheet, [*load_profiles(), draft], brand="Audi")
    assert (again.formats[0]["profile"], again.formats[0]["score"], again.unmapped) == (draft.id, 1.0, [])
    # Another brand's hint: no profile is chosen, so it is an unknown format (as before).
    assert read_sheets(sheet, brand="Tata").unmapped[0]["reason"] == "unknown_format"
    # A full match (>= 0.8) needs no hint, and its unknown columns still go to extras, not to the model.
    audi = next(p for p in load_profiles() if p.id == "audi_dms_v1")
    full = [*audi.signature, "Odo Reading X"]
    cells = {"VIN": "WAUZZZ8V0JA000001", "RO No": "R1", "Odo Reading X": "5010"}
    strong = read_sheets([{"name": "Sheet1", "rows": [full, [cells.get(h, "x") for h in full]]}])
    assert strong.formats[0]["score"] == 1.0 and strong.unmapped == []
