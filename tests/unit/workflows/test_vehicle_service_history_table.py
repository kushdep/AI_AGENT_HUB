"""Spreadsheet exports read by column (no model), classification batches and mapping their answers back."""

from __future__ import annotations

import hashlib
from datetime import date
from types import SimpleNamespace
from typing import Any

import pytest

from agent_hub.tools.context import ToolExecContext
from agent_hub.tools.errors import ToolFailure
from agent_hub.workflows.library.vehicle_service_history import batches as batching
from agent_hub.workflows.library.vehicle_service_history.assemble import combine, labels_for
from agent_hub.workflows.library.vehicle_service_history.columns import role_of
from agent_hub.workflows.library.vehicle_service_history.table import (
    find_header,
    pair,
    read_sheets,
    split_items,
)
from agent_hub.workflows.library.vehicle_service_history.tool import ReadTableArgs, read_table

# An Audi-style export: one row per visit, labour and parts as comma-separated lists sorted separately.
AUDI_HEADER = [
    "VIN", "Corporate VIN", "Reg. No.", "RO No", "RO Type", "RO Creation Date", "RO Closed Date",
    "Model", "Model Description", "Mileage In", "Mileage Out", "SA", "Customer Name", "E-Mail id",
    "Customer Voice", "Sold Dealer Name", "Service Dealer Name", "Service Dealer", "Labor Description",
    "Labor Code", "Part Description", "Part No", "Labor Amount", "Item Amount", "Amount", "VAT",
    "Service Tax", "Warranty Items", "CGST", "GST Total",
]  # fmt: skip
AUDI_ROWS = [
    [
        "WAUZDE8U1EY002099", "-", "", "MAA140313", "PDI", "29/04/2014", "30/04/2014", "Q3",
        "Audi Q3 quattro  35 TDI", "16", "20", "Advisor One", "Test Customer", "x@example.com", "DO PDI",
        "AUDI CHENNAI", "AUDI CHENNAI", "30505", "Delivery inspection .", "67024999", "", "", "1080", "0",
        "1080", "0", "132.19", "0", "-", "0",
    ],
    [
        "WAUZDE8U1EY002099", "-", "TN10AP9988", "CHE198384", "Routine Repair", "22/02/2019", "25/02/2019",
        "Q3", "Audi Q3 quattro  35 TDI", "30977", "30989", "Advisor Two", "Test Customer",
        "x@example.com", "INSPECT ALL BRAKE CONDITION", "AUDI CHENNAI", "AUDI CHENNAI", "30505",
        "Brake pads, rear removed+reinstalled, Rear brake discs removed+reinstalled", "46382050, 46532050",
        "BRAKE DISC, BRK LINING", "3AA698451A, 5Q0615601G", "6000", "16713.99", "22713.99", "0", "0", "0",
        "-", "5494.84",
    ],
]  # fmt: skip


def sheet(header: list[str], rows: list[list[str]], *, above: int = 0) -> dict[str, Any]:
    return {"name": "Sheet1", "rows": [["Service history export"]] * above + [header, *rows]}


def test_headers_map_to_contract_fields() -> None:
    assert role_of("Reg. No.") == ("vehicle", "registration_number")
    assert role_of("RO Creation Date") == ("visit", "service_date")
    assert role_of("Mileage In") == ("visit", "odometer_reading")
    assert role_of("R/O No") == ("visit", "repair_order_number")
    assert role_of("E-Mail id") == ("ignore", "contact")
    # Audi's "Nadcon" date is the new car's handover to its first owner, not the visit's delivery.
    assert role_of("Delivery Date (Nadcon)") == ("vehicle", "original_delivery_date")
    assert role_of("Delivery Date") == ("visit", "delivery_date")
    assert role_of("Service Package") == ("visit", "service_package")


def test_split_and_pair() -> None:
    assert split_items("Brake pads, rear removed+reinstalled, GFF/Guided Functions,") == [
        "Brake pads, rear removed+reinstalled",
        "GFF/Guided Functions",
    ]
    # Each list sorted on its own (descriptions A-Z, codes 0-9): position does not pair them.
    assert pair(["Battery loaded", "GFF/Guided functions"], ["01500000", "27061900"]) == (
        [("Battery loaded", None), ("GFF/Guided functions", None)],
        True,
    )
    # Codes sorted on their own while descriptions are only nearly sorted (case): still not paired.
    assert pair(
        ["EDGE PRO 5W30", "ADDITIVE", "DUST FILT.", "Distill Water", "SCREW"],
        ["03L115562", "1K0129620D", "D 00940104", "G 000115A2", "OL3395802"],
    )[1]
    assert pair(["Oil change", "Air filter"], ["OC-1", "AF-2"]) == (
        [("Oil change", "OC-1"), ("Air filter", "AF-2")],
        False,
    )


def test_visit_per_row_export() -> None:
    reading = read_sheets([sheet(AUDI_HEADER, AUDI_ROWS, above=2)])
    assert reading.tabular and reading.rows == 2 and reading.visits == 2
    assert reading.mapped["Mileage In"] == "odometer_reading" and "E-Mail id" not in reading.mapped
    assert reading.unused == ["Mileage Out"]  # varies by row; constant unknown columns become extras
    extraction = reading.extraction
    assert extraction is not None
    vehicle = extraction["vehicle"]
    assert (vehicle["vin"], vehicle["registration_number"], vehicle["make"]) == (
        "WAUZDE8U1EY002099",
        "TN10AP9988",
        "Audi",  # from the VIN's manufacturer code; the sheet has no make column
    )
    assert "x@example.com" not in str(extraction)
    assert extraction["extras"] == [{"name": "Sold Dealer Name", "value": "AUDI CHENNAI"}]
    pdi, brakes = extraction["service_visits"]
    assert pdi["hints"]["service_category"] == "PDI"
    assert pdi["lines"][0]["operation_code"] == "67024999"  # a single line keeps its code
    # Amount is parts + labour before tax, so the taxes (VAT + service tax + GST) are added.
    assert (pdi["tax_amount"], pdi["total_invoice_amount"]) == (132.19, 1212.19)
    assert (brakes["total_parts_amount"], brakes["total_labor_amount"], brakes["tax_amount"]) == (
        16713.99,
        6000.0,
        5494.84,
    )
    assert [(line["line_type"], line.get("operation_description") or line.get("part_description"))
            for line in brakes["lines"]] == [
        ("labour", "Brake pads, rear removed+reinstalled"),
        ("labour", "Rear brake discs removed+reinstalled"),
        ("part", "BRAKE DISC"),
        ("part", "BRK LINING"),
    ]  # fmt: skip
    assert any("codes were not attached" in note for note in reading.notes)


def test_line_per_row_export() -> None:
    header = ["Job No", "Job Dt", "Kms", "Dealer Name", "Lab/Part", "Description", "Qty", "P/L Amount",
              "Total Amt", "Issue Type"]  # fmt: skip
    rows = [
        ["J-1", "10/01/2024", "12000", "Example Motors", "Lab", "Service", "", "1500", "4100", "Paid"],
        ["J-1", "10/01/2024", "12000", "Example Motors", "Part", "Oil filter", "1", "600", "4100", "Paid"],
        ["J-2", "05/07/2024", "18500", "Example Motors", "Lab", "Wheel alignment", "", "900", "900", "Paid"],
    ]  # fmt: skip
    reading = read_sheets([sheet(header, rows)])
    extraction = reading.extraction
    assert reading.tabular and extraction is not None
    first, second = extraction["service_visits"]
    assert (first["repair_order_number"], first["odometer_reading"], first["total_invoice_amount"]) == (
        "J-1",
        "12000",
        4100.0,
    )
    assert first["lines"] == [
        {"line_type": "labour", "operation_code": None, "operation_description": "Service",
         "labor_hours": None, "amount": 1500.0},
        {"line_type": "part", "part_number": None, "part_description": "Oil filter", "part_quantity": 1.0,
         "part_unit_price": None, "amount": 600.0},
    ]  # fmt: skip
    assert len(second["lines"]) == 1 and first["hints"] == {"service_category": "Paid"}


def test_sheets_that_are_not_service_tables_are_left_to_the_model() -> None:
    assert not read_sheets([sheet(["Item", "Qty", "Price"], [["Bolt", "2", "10"]])]).tabular
    assert not read_sheets([{"name": "Invoice", "rows": [["TAX INVOICE"], ["Bill No", "INV-1"]]}]).tabular


def test_batches_stay_small_and_labels_map_back() -> None:
    visits = [{"service_date": f"2024-0{i + 1}-01", "lines": [{"line_type": "part"}] * 20} for i in range(5)]
    planned = batching.plan([(0, "dms.xlsx", {"service_visits": visits})])
    # At most 48 lines per batch: two visits of 20 lines each.
    assert [b["visit_indexes"] for b in planned] == [[0, 1], [2, 3], [4]]
    assert planned[0]["text"].startswith("Visit 0; date 2024-01-01")

    answers = [
        {
            "service_visits": [
                {"visit_index": 1, "service_type": "Major Repair", "components": [
                    {"component": "Clutch", "action": "Replaced", "lines": [0, 2]},
                    {"component": "Brake Pads", "action": "Replaced", "lines": [2]},
                ]},
                {"service_type": "Regular Service"},  # no visit_index: the second visit of the batch
            ]
        },
        None,  # a failed batch leaves its visits unclassified
    ]  # fmt: skip
    labels = labels_for(planned[:2], answers)
    first, second = labels[0]["service_visits"]
    assert (first["visit_index"], second["visit_index"]) == (1, 0)
    assert [(line["line_index"], line["component"]) for line in first["lines"]] == [
        (0, "Clutch"),
        (2, "Clutch"),
        (2, "Brake Pads"),  # the assembler keeps the first label of a line
    ]


def test_combine_puts_documents_back_in_upload_order() -> None:
    table = {
        "document": "dms.xlsx",
        "file_id": "fil_dms",
        "kind": "xlsx",
        "tabular": True,
        "extraction_file_id": "fil_json",
        "notes": ["note"],
    }
    scanned = {"document": "bill.pdf", "file_id": "fil_pdf", "tabular": False}
    parsed = {"document": "bill.pdf", "file_id": "fil_pdf", "kind": "pdf", "status": "success", "pages": [{}]}
    dms = {"vehicle": {"vin": "WAUZDE8U1EY002099"}, "service_visits": [{"repair_order_number": "RO-1"}]}
    bill = {"service_visits": [{"invoice_number": "INV-1", "service_date": "2024-01-01"}]}
    history = combine(
        [scanned, table],
        [parsed],
        [bill],
        {"fil_json": dms},
        [{"document_index": 1, "visit_indexes": [0]}],
        [{"service_visits": [{"visit_index": 0, "service_type": "Other"}]}],
        today=date(2026, 1, 1),
    )
    assert [d.document for d in history.documents] == ["bill.pdf", "dms.xlsx"]
    by_ro = {v.repair_order_number or v.invoice_number: v for v in history.service_visits}
    assert by_ro["RO-1"].service_type == "Other" and by_ro["INV-1"].service_type is None
    assert ("TABLE_READ", "documents[1]") in {(r.code, r.path) for r in history.review}
    missing = combine([table], [], [], {}, today=date(2026, 1, 1))  # the table file expired
    assert ("EXTRACTION_MISSING", "documents[0]") in {(r.code, r.path) for r in missing.review}


def test_delivery_date_position_and_service_package() -> None:
    from agent_hub.workflows.library.vehicle_service_history.assemble import assemble

    header = [*AUDI_HEADER, "Delivery Date (Nadcon)"]
    rows = [[*row, "2014-05-05 00:00:00"] for row in AUDI_ROWS]  # openpyxl gives a datetime here
    extraction = read_sheets([sheet(header, rows)]).extraction
    assert extraction is not None
    document = {"document": "Audi.xlsx", "status": "success", "pages": []}
    labels = {"service_visits": [{"visit_index": 1, "service_package": "3rd Service"}]}
    history = assemble([document], [extraction], [labels], today=date(2026, 1, 1))

    assert history.vehicle.original_delivery_date == "2014-05-05"
    pdi, brakes = history.service_visits
    assert (pdi.service_package, pdi.service_number) == (None, None)
    assert (brakes.service_package, brakes.service_number) == ("3rd Service", 3)
    # "BRAKE DISC" and "BRK LINING" name no side; they take Rear from their visit's labour lines.
    assert [(line.component, line.position) for line in brakes.lines] == [
        ("Brake Pads", "Rear"),
        ("Brake Discs / Drums", "Rear"),
        ("Brake Discs / Drums", "Rear"),
        ("Brake Pads", "Rear"),
    ]


class _Files:
    """The file store, for ``vehicle.read_table``."""

    def __init__(self, files: dict[str, tuple[str, bytes]]) -> None:
        self.files = files
        self.saved: dict[str, bytes] = {}

    async def get(self, tenant_id: str, file_id: str) -> Any:
        name, data = self.files[file_id]
        return SimpleNamespace(name=name, sha256=hashlib.sha256(data).hexdigest())

    async def read(self, tenant_id: str, file_id: str, *, max_bytes: int | None = None) -> bytes:
        return self.files[file_id][1] if file_id in self.files else self.saved[file_id]

    async def put(self, tenant_id: str, name: str, content_type: str, data: bytes, **_: Any) -> Any:
        file_id = f"fil_saved_{len(self.saved)}"
        self.saved[file_id] = data
        return SimpleNamespace(id=file_id)


async def test_read_table_routes_and_reports_intake_facts() -> None:
    tsv = "\n".join("\t".join(row) for row in [AUDI_HEADER, *AUDI_ROWS]).encode()
    files = _Files({"fil_tsv": ("Audi.xls", tsv), "fil_pdf": ("bill.pdf", b"%PDF-1.4 bill")})
    ctx = ToolExecContext(tenant_id="t1", user_id="u1", tool_call_id="tcl_1", files=files)

    table = await read_table(ReadTableArgs(file_id="fil_tsv", kind="csv"), ctx)
    assert (table.kind, table.tabular, table.path, table.visits) == ("csv", True, "T", 2)
    assert table.extension_mismatch and table.sha256 == hashlib.sha256(tsv).hexdigest()
    assert ctx.audit_details["detected_by"] == "router" and ctx.audit_details["path"] == "T"

    bill = await read_table(ReadTableArgs(file_id="fil_pdf"), ctx)  # no kind: detected here
    assert (bill.kind, bill.path, bill.parse[0].file_id) == ("pdf", "D", "fil_pdf")
    assert ctx.audit_details["detected_by"] == "read_table"

    files.files["fil_locked"] = ("locked.xlsx", b"x")
    with pytest.raises(ToolFailure) as info:
        await read_table(ReadTableArgs(file_id="fil_locked", kind="encrypted"), ctx)
    assert info.value.code == "DOCUMENT_ENCRYPTED"


def test_combine_reports_skipped_uploads_and_intake_facts() -> None:
    table = {
        "document": "Audi.xls",
        "file_id": "fil_dms",
        "kind": "csv",
        "tabular": True,
        "extraction_file_id": "fil_json",
        "sha256": "abc",
        "path": "T",
        "extension_mismatch": True,
    }
    dms = {"service_visits": [{"repair_order_number": "RO-1", "service_date": "2024-01-01"}]}
    skipped = [
        {
            "name": "copy.xls",
            "reason": "duplicate",
            "duplicate_of": "Audi.xls",
            "sha256": "abc",
            "kind": "csv",
        },
        {"name": "locked.xlsx", "reason": "encrypted", "kind": "encrypted"},
    ]
    history = combine([table], [], [], {"fil_json": dms}, skipped=skipped, today=date(2026, 1, 1))
    assert [(d.document, d.status, d.path, d.sha256) for d in history.documents] == [
        ("Audi.xls", "success", "T", "abc"),
        ("copy.xls", "duplicate", None, "abc"),
        ("locked.xlsx", "encrypted", None, None),
    ]
    found = {(r.code, r.path, r.severity) for r in history.review}
    assert ("EXTENSION_MISMATCH", "documents[0]", "info") in found
    assert ("UPLOAD_DUPLICATE", "documents[1]", "info") in found
    assert ("UPLOAD_SKIPPED", "documents[2]", "warning") in found
    assert not any(r.code == "EXTRACTION_MISSING" for r in history.review)  # skipped uploads are not read


def test_t1_sheet_reads_and_truncation_reach_review() -> None:
    table = {
        "document": "Audi.xlsx",
        "file_id": "fil_dms",
        "kind": "xlsx",
        "tabular": True,
        "extraction_file_id": "fil_json",
        "path": "T",
        "truncated": True,
        "sheet_reads": [
            {"name": "Sheet1", "rows": 2000, "truncated": True, "hidden": False},
            {"name": "Lookup", "rows": 4, "truncated": False, "hidden": True},
        ],
    }
    dms = {"service_visits": [{"repair_order_number": "RO-1", "service_date": "2024-01-01"}]}
    history = combine([table], [], [], {"fil_json": dms}, today=date(2026, 1, 1))
    cut = [r for r in history.review if r.code == "DOCUMENT_TRUNCATED"]
    assert len(cut) == 1 and cut[0].severity == "warning" and "Sheet1" in cut[0].message


async def test_read_table_reports_the_t1_event() -> None:
    csv_text = "\n".join(",".join(f'"{c}"' for c in row) for row in [AUDI_HEADER, *AUDI_ROWS]).encode()
    files = _Files({"fil_csv": ("Audi.csv", csv_text)})
    ctx = ToolExecContext(tenant_id="t1", user_id="u1", tool_call_id="tcl_1", files=files)
    table = await read_table(ReadTableArgs(file_id="fil_csv", kind="csv"), ctx)
    assert [(r.name, r.rows, r.truncated) for r in table.sheet_reads] == [("csv", 3, False)]
    assert not table.truncated
    assert (ctx.audit_details["sheets_read"], ctx.audit_details["rows_read"]) == (1, 3)
    assert ctx.audit_details["truncated_sheets"] == [] and ctx.audit_details["hidden_sheets"] == []


def test_t2_header_row_is_the_best_row_with_a_visit_key() -> None:
    # Title rows above; a vehicle-only row (no RO, invoice or date) does not count however many fields it has.
    rows = [["Audi Chennai service history"], ["VIN", "Model", "Reg. No.", "Colour"], AUDI_HEADER, *AUDI_ROWS]
    found = find_header(rows)
    assert (found.row, found.reason) == (2, None)
    assert found.known >= 20 and found.anchors == ["repair_order_number", "service_date"]
    # Contact columns do not make a row look like a header.
    weak = find_header([["RO No", "Mobile No", "E-Mail id", "Address"], ["RO-1", "98", "x@y", "z"]])
    assert weak.row is None and "only 1 known column" in (weak.reason or "")
    assert "no row in the first 15" in (find_header([["VIN", "Model", "Reg. No."]]).reason or "")
    assert find_header([]).reason == "the sheet is empty"
    # Beyond the 15 scanned rows a header is not found.
    assert find_header([["title"]] * 15 + [AUDI_HEADER]).row is None


def test_t2_skipped_sheets_and_repeated_headers() -> None:
    lookup = {"name": "Lookup", "rows": [["Code", "Meaning"], ["PDI", "Pre-delivery"]]}
    empty_body = {"name": "Template", "rows": [AUDI_HEADER]}
    paged = {"name": "Sheet1", "rows": [AUDI_HEADER, AUDI_ROWS[0], AUDI_HEADER, AUDI_ROWS[1]]}
    reading = read_sheets([lookup, empty_body, paged])
    assert reading.visits == 2 and reading.rows == 2  # the repeated header is not read as a visit
    assert [(h["sheet"], h["row"], h["repeated"]) for h in reading.headers] == [("Sheet1", 0, 1)]
    assert [k["sheet"] for k in reading.skipped] == ["Lookup", "Template"]
    assert reading.skipped[1]["reason"] == "no data rows under the header row"


async def test_read_table_reports_the_t2_event() -> None:
    csv_text = "\n".join(",".join(f'"{c}"' for c in row) for row in [AUDI_HEADER, *AUDI_ROWS]).encode()
    files = _Files({"fil_csv": ("Audi.csv", csv_text)})
    ctx = ToolExecContext(tenant_id="t1", user_id="u1", tool_call_id="tcl_1", files=files)
    table = await read_table(ReadTableArgs(file_id="fil_csv", kind="csv"), ctx)
    assert [(h.sheet, h.row) for h in table.headers] == [("csv", 0)] and table.skipped_sheets == []
    assert ctx.audit_details["header_rows"] == {"csv": 0}
    assert ctx.audit_details["known_columns"]["csv"] == table.headers[0].known
    assert ctx.audit_details["skipped_sheets"] == [] and ctx.audit_details["repeated_headers"] == 0


async def test_read_table_reports_the_t3_event() -> None:
    audi_csv = "\n".join(",".join(f'"{c}"' for c in row) for row in [AUDI_HEADER, *AUDI_ROWS]).encode()
    other_csv = b"RO No,Service Date,KM,Amount\nR1,01/01/2024,5000,900\n"
    files = _Files({"fil_audi": ("Audi.csv", audi_csv), "fil_other": ("other.csv", other_csv)})
    ctx = ToolExecContext(tenant_id="t1", user_id="u1", tool_call_id="tcl_1", files=files)

    audi = await read_table(ReadTableArgs(file_id="fil_audi", kind="csv"), ctx)
    assert [(f.sheet, f.profile, f.brand, f.score) for f in audi.formats] == [
        ("csv", "audi_dms_v1", "Audi", 1.0)
    ]
    assert ctx.audit_details["format_profiles"] == {"csv": "audi_dms_v1"}
    assert ctx.audit_details["format_scores"] == {"csv": 1.0}
    assert "format not recognised" not in " ".join(audi.notes)

    other = await read_table(ReadTableArgs(file_id="fil_other", kind="csv"), ctx)
    assert other.tabular and other.formats[0].profile is None
    assert ctx.audit_details["format_profiles"] == {"csv": None}
    closest, runner_up = (c.model_dump() for c in other.formats[0].candidates[:2])
    assert ctx.audit_details["format_runner_up"] == {"csv": runner_up}
    assert ctx.audit_details["format_scores"]["csv"] == closest["score"] < 0.8
    assert any(f"export format not recognised (closest: {closest['brand']}" in n for n in other.notes)
