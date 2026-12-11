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
    clean,
    find_header,
    number,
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
    # Each list sorted on its own (descriptions A-Z, codes 0-9): position does not pair them, so each
    # code is kept as a line of its own.
    assert pair(["Battery loaded", "GFF/Guided functions"], ["01500000", "27061900"]) == (
        [("Battery loaded", None), ("GFF/Guided functions", None), (None, "01500000"), (None, "27061900")],
        True,
    )
    # Codes sorted on their own while descriptions are only nearly sorted (case): still not paired.
    assert pair(
        ["EDGE PRO 5W30", "ADDITIVE", "DUST FILT.", "Distill Water", "SCREW"],
        ["03L115562", "1K0129620D", "D 00940104", "G 000115A2", "OL3395802"],
    )[1]
    # One distinct value on a side (VW "FOOTMATS, FOOTMATS"): every order pairs the same, so pair.
    assert pair(["FOOTMATS", "FOOTMATS"], ["5NA061512A 82V", "5NC061502  82V"]) == (
        [("FOOTMATS", "5NA061512A 82V"), ("FOOTMATS", "5NC061502  82V")],
        False,
    )
    assert pair(["REMOVE CHARGES", "REFIT CHARGES"], ["80000", "80000"])[1] is False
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
    assert extraction["extras"] == []
    assert vehicle["selling_dealer_name"] == "AUDI CHENNAI"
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
    # The codes are sorted apart from the descriptions, so each is kept as a line of its own.
    assert [(line["line_type"], line.get("operation_description") or line.get("part_description")
             or line.get("operation_code") or line.get("part_number"))
            for line in brakes["lines"]] == [
        ("labour", "Brake pads, rear removed+reinstalled"),
        ("labour", "Rear brake discs removed+reinstalled"),
        ("labour", "46382050"),
        ("labour", "46532050"),
        ("part", "BRAKE DISC"),
        ("part", "BRK LINING"),
        ("part", "3AA698451A"),
        ("part", "5Q0615601G"),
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


def test_fix7_a_row_listing_several_parts_is_split() -> None:
    header = ["Repair order no", "RO Date", "Kms", "Labour Description", "Part Number", "Part Description"]
    rows = [
        # Two rows for RO-1, so the sheet is read line per row; the first row lists the visit's parts.
        ["RO-1", "10/01/2024", "12000", "Maintenance Service, WHEEL ALIGNMENT", "P-30, P-10, P-20",
         "OIL FILTER, ENGINE OIL 5W40, BUTT CONNECTOR, WATERTIGHT"],
        ["RO-1", "10/01/2024", "12000", "Washing", "", ""],
        # In the same order: each code goes with its part.
        ["RO-2", "05/07/2024", "18500", "", "P-30, P-10", "OIL FILTER, AIR FILTER"],
    ]  # fmt: skip
    reading = read_sheets([sheet(header, rows)])
    assert reading.extraction is not None
    first, second = reading.extraction["service_visits"]
    parts = [
        (line["part_number"], line["part_description"])
        for line in first["lines"]
        if line["line_type"] == "part"
    ]
    # A comma inside a part name makes 4 descriptions for 3 codes: the codes are kept apart, not mispaired.
    assert parts == [
        (None, "OIL FILTER"),
        (None, "ENGINE OIL 5W40"),
        (None, "BUTT CONNECTOR"),
        (None, "WATERTIGHT"),
        ("P-30", None),
        ("P-10", None),
        ("P-20", None),
    ]
    labour = [line["operation_description"] for line in first["lines"] if line["line_type"] == "labour"]
    assert labour == ["Maintenance Service", "WHEEL ALIGNMENT", "Washing"]
    assert [(line["part_number"], line["part_description"]) for line in second["lines"]] == [
        ("P-30", "OIL FILTER"),
        ("P-10", "AIR FILTER"),
    ]
    assert any("split into lines" in note for note in reading.notes)


def test_skoda_totals_row_and_repeated_invoice_rows() -> None:
    header = ["VIN", "RO No", "RO Creation Date", "KMS", "Invoice No", "Part No", "Part Description"]
    rows = [
        ["Totals", "", "", "", "", "", ""],  # a sums row right under the header is no visit
        # One repair order printed once per invoice with the same lists: its parts are counted once.
        ["V1", "RO-1", "10/01/2024", "100", "PIB1", "5JL807217A, 5JL823031", "COVER, HOOD"],
        ["V1", "RO-1", "10/01/2024", "100", "PWIB1", "5JL807217A, 5JL823031", "COVER, HOOD"],
    ]  # fmt: skip
    reading = read_sheets([sheet(header, rows)])
    assert reading.extraction is not None
    (visit,) = reading.extraction["service_visits"]
    # Both lists sorted: 2 descriptions and 2 codes kept apart, once each (not 8).
    assert len([line for line in visit["lines"] if line["line_type"] == "part"]) == 4


def test_sheets_that_are_not_service_tables_are_left_to_the_model() -> None:
    assert not read_sheets([sheet(["Item", "Qty", "Price"], [["Bolt", "2", "10"]])]).tabular
    assert not read_sheets([{"name": "Invoice", "rows": [["TAX INVOICE"], ["Bill No", "INV-1"]]}]).tabular


def test_batches_stay_small_and_labels_map_back() -> None:
    visits = [{"service_date": f"2024-0{i + 1}-01", "lines": [{"line_type": "part"}] * 12} for i in range(5)]
    planned = batching.plan([(0, "dms.xlsx", {"service_visits": visits})])
    # At most 30 lines per batch: two visits of 12 lines each.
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
    described = [line for line in brakes.lines if line.operation_description or line.part_description]
    assert [(line.component, line.position) for line in described] == [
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


def test_t6_cells() -> None:
    assert clean("  Brake   pad,  ") == "Brake pad" and clean("Oil_x000D_filter") == "Oil filter"
    assert clean("\ufeffVIN\u200b") == "VIN" and clean("\xa0Kms\xa0") == "Kms"
    empty = ["-", "--", "—", "NA", "N.A.", "n/a", "Nil.", "NULL", "none", "<blank>", ".", " ", None]
    assert [clean(v) for v in empty] == [None] * len(empty)
    assert [clean(v) for v in ("#N/A", "#VALUE!", "#REF!", "#DIV/0!", "#NAME?")] == [None] * 5
    assert clean("NA Motors") == "NA Motors" and clean("Brake pad.") == "Brake pad."  # words stay


def test_t6_numbers() -> None:
    cases = {
        "1,080.50": 1080.5,
        "1,08,050.00": 108050.0,  # Indian grouping
        "Rs. 500": 500.0,  # the dot of "Rs." is not a decimal point
        "Rs.1,080.50": 1080.5,
        "INR 1,200": 1200.0,
        "₹ 5,494.84": 5494.84,
        "₹1,080/-": 1080.0,
        "(500)": -500.0,
        "-500": -500.0,
        "5,000 km": 5000.0,
        "12.5%": 12.5,
        "0": 0.0,
    }
    assert {text: number(text) for text in cases} == cases
    assert [number(v) for v in ("1e3", "1.2.3", "abc", "-", "#N/A", None)] == [None] * 6
    assert number(3) == 3.0


def test_t6_rows_kept_and_dropped() -> None:
    blank = ["-", "NA", "", "nil"] + [""] * (len(AUDI_HEADER) - 4)  # placeholders only
    contact_only = [""] * len(AUDI_HEADER)
    contact_only[AUDI_HEADER.index("E-Mail id")] = "x@example.com"  # a contact column is not data
    rows = [AUDI_HEADER, AUDI_ROWS[0], blank, contact_only, AUDI_ROWS[1]]
    reading = read_sheets([{"name": "Sheet1", "rows": rows}])
    assert [(h["kept"], h["dropped"], h["repeated"]) for h in reading.headers] == [(2, 2, 0)]
    assert reading.rows == 2 and reading.visits == 2


async def test_read_table_reports_the_t6_event() -> None:
    blank = ",".join(["-"] * len(AUDI_HEADER))
    rows = [",".join(f'"{c}"' for c in row) for row in [AUDI_HEADER, AUDI_ROWS[0], AUDI_ROWS[1]]]
    files = _Files({"fil_csv": ("Audi.csv", "\n".join([rows[0], rows[1], blank, rows[2]]).encode())})
    ctx = ToolExecContext(tenant_id="t1", user_id="u1", tool_call_id="tcl_1", files=files)
    table = await read_table(ReadTableArgs(file_id="fil_csv", kind="csv"), ctx)
    assert (table.headers[0].kept, table.headers[0].dropped) == (2, 1)
    assert ctx.audit_details["rows_kept"] == {"csv": 2} and ctx.audit_details["rows_dropped"] == {"csv": 1}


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


LINE_HEADER = ["RO No", "Invoice No", "RO Date", "Reg No", "Description", "Line Type", "Amount", "GST Total"]


def _visits(rows: list[list[str]], header: list[str] = LINE_HEADER) -> tuple[list[dict[str, Any]], Any]:
    reading = read_sheets([{"name": "Sheet1", "rows": [header, *rows]}], [])
    assert reading.extraction is not None
    return reading.extraction["service_visits"], reading


def test_t7_continuation_rows_and_invoice_aliases() -> None:
    visits, reading = _visits(
        [
            ["R1", "I1", "01/01/2024", "KA01", "Oil change", "Labour", "500", ""],
            [
                "",
                "",
                "",
                "",
                "Oil filter",
                "Part",
                "300",
                "",
            ],  # merged cells: visit cells on the first row only
            ["", "I1", "01/01/2024", "KA01", "Wash", "Labour", "100", ""],  # only the invoice number
            ["R2", "", "01/06/2024", "KA01", "Brake pad", "Part", "2000", ""],
        ]
    )
    assert [(v["repair_order_number"], len(v["lines"])) for v in visits] == [("R1", 3), ("R2", 1)]
    (sheet,) = reading.visit_reads
    assert (sheet["layout"], sheet["keys"], sheet["continued"]) == ("line_per_row", {"ro": 2}, 1)
    # Without a repair order or invoice column, a keyless row is its own visit (nothing to continue).
    alone, _ = _visits(
        [["01/01/2024", "KA01", "5000", "Oil"], ["", "", "", "Wash"]],
        ["RO Date", "Reg No", "Kms In", "Customer Voice"],
    )
    assert len(alone) == 2


def test_t8_per_line_amounts_and_sublet_lines() -> None:
    visits, reading = _visits(
        [
            ["R1", "", "01/01/2024", "KA01", "Oil change", "Labour", "500", ""],
            ["R1", "", "01/01/2024", "KA01", "Oil filter", "Part", "300", ""],
            ["R2", "", "01/06/2024", "KA01", "Brake pad", "Part", "2000", ""],
        ]
    )
    # "Amount" differs between a visit's rows: it is each line's amount, summed for the visit; the one-line
    # visit is read the same way.
    assert [(v["total_invoice_amount"], [line["amount"] for line in v["lines"]]) for v in visits] == [
        (800.0, [500.0, 300.0]),
        (2000.0, [2000.0]),
    ]
    assert reading.visit_reads[0]["summed"] == ["total_invoice_amount"]
    assert reading.visit_reads[0]["lines"] == {"labour": 1, "part": 2, "other": 0}
    # A repeated visit total stays the visit total.
    same, reading = _visits(
        [
            ["R1", "", "01/01/2024", "KA01", "Oil change", "Labour", "944", ""],
            ["R1", "", "01/01/2024", "KA01", "Oil filter", "Part", "944", ""],
        ]
    )
    assert same[0]["total_invoice_amount"] == 944.0 and reading.visit_reads[0]["summed"] == []
    # A "Sublet" row with part data keeps its amount on the part line.
    sublet, _ = _visits(
        [["R1", "01/01/2024", "KA01", "Sublet", "P1", "Glass work", "4000"]],
        ["RO No", "RO Date", "Reg No", "Line Type", "Part No", "Part Description", "Line Amount"],
    )
    assert [(line["line_type"], line["amount"]) for line in sublet[0]["lines"]] == [("part", 4000.0)]


def test_t9_tax_per_line_and_discount() -> None:
    visits, reading = _visits(
        [
            ["R1", "", "01/01/2024", "KA01", "Oil change", "Labour", "944", "90"],
            ["R1", "", "01/01/2024", "KA01", "Oil filter", "Part", "944", "54"],
            ["R2", "", "01/06/2024", "KA01", "Wash", "Labour", "118", "18"],
        ]
    )
    assert [v["tax_amount"] for v in visits] == [144.0, 18.0]  # lines' tax summed, one-line visit as is
    assert reading.visit_reads[0]["tax_from_lines"] == 1
    # The amount is parts + labour less discount, before tax: tax is added.
    header = [
        "RO No",
        "RO Date",
        "Reg No",
        "Parts Amount",
        "Labour Amount",
        "Discount",
        "Total Amount",
        "GST Total",
    ]
    discounted, reading = _visits([["R1", "01/01/2024", "KA01", "1000", "500", "100", "1400", "252"]], header)
    assert discounted[0]["total_invoice_amount"] == 1652.0 and reading.visit_reads[0]["tax_added"] == 1


async def test_read_table_reports_the_t7_to_t9_events() -> None:
    csv_text = "\n".join(",".join(f'"{c}"' for c in row) for row in [AUDI_HEADER, *AUDI_ROWS]).encode()
    files = _Files({"fil_csv": ("Audi.csv", csv_text)})
    ctx = ToolExecContext(tenant_id="t1", user_id="u1", tool_call_id="tcl_1", files=files)
    table = await read_table(ReadTableArgs(file_id="fil_csv", kind="csv"), ctx)
    (sheet,) = table.visit_reads
    assert (sheet.layout, sheet.visits, sheet.keys) == ("visit_per_row", 2, {"ro": 2})
    details = ctx.audit_details
    assert details["layouts"] == {"csv": "visit_per_row"} and details["visit_keys"] == {"csv": {"ro": 2}}
    assert details["rows_continued"] == {"csv": 0}
    assert details["lines_by_type"] == {"labour": 5, "part": 4, "other": 0}  # 4 codes kept on their own
    assert details["visits_codes_unattached"] == sheet.codes_unattached
    assert details["visits_tax_added"] == sheet.tax_added and details["visits_tax_from_lines"] == 0


async def test_read_table_reports_the_brand_hint() -> None:
    audi_csv = "\n".join(",".join(f'"{c}"' for c in row) for row in [AUDI_HEADER, *AUDI_ROWS]).encode()
    files = _Files({"fil_audi": ("Audi.csv", audi_csv)})
    ctx = ToolExecContext(tenant_id="t1", user_id="u1", tool_call_id="tcl_1", files=files)
    table = await read_table(ReadTableArgs(file_id="fil_audi", kind="csv", brand="Maruti"), ctx)
    (found,) = table.formats
    assert (found.profile, found.hint, found.hint_source, found.hint_matched) == (
        "audi_dms_v1",
        "Maruti",
        "input",
        False,
    )
    assert any("the brand given says Maruti, but the export matches Audi's format" in n for n in table.notes)
    assert ctx.audit_details["format_brand_hint"] == {"csv": "Maruti"}
    assert ctx.audit_details["format_hint_source"] == {"csv": "input"}
    assert ctx.audit_details["format_hint_matched"] == {"csv": False}
    # Without a brand, the VIN gives the hint (and it agrees).
    table = await read_table(ReadTableArgs(file_id="fil_audi", kind="csv"), ctx)
    assert (table.formats[0].hint, table.formats[0].hint_source, table.formats[0].hint_matched) == (
        "Audi",
        "vin",
        True,
    )
    assert not any("says" in n for n in table.notes)


def _audi(**cells: Any) -> list[str]:
    row = dict(zip(AUDI_HEADER, AUDI_ROWS[1], strict=True))
    row.update({k.replace("_", " "): v for k, v in cells.items()})
    return [row[h] for h in AUDI_HEADER]


def test_t10_value_maps_fill_service_type() -> None:
    rows = [AUDI_ROWS[0], AUDI_ROWS[1], _audi(**{"RO No": "R3", "RO Type": "Bodyshop"})]
    reading = read_sheets([{"name": "Sheet1", "rows": [AUDI_HEADER, *rows]}])
    visits = reading.extraction["service_visits"]
    assert [(v["hints"]["service_category"], v.get("service_type")) for v in visits] == [
        ("PDI", "Other"),
        ("Routine Repair", "Major Repair"),
        ("Bodyshop", None),  # a new word: left to the classifier, and reported
    ]
    (read,) = reading.visit_reads
    assert read["values_mapped"] == {"service_type": 2} and read["values_unmapped"] == {
        "RO Type": {"Bodyshop": 1}
    }
    assert any('"RO Type" value "Bodyshop" is not in the audi_dms_v1 value map' in n for n in reading.notes)
    # The classify text says what is already known.
    assert "known: service type Other" in batching.visit_text(0, visits[0])
    # Without a profile (unknown format) nothing is mapped.
    plain = read_sheets([{"name": "S", "rows": [["RO No", "Service Date", "Reg No", "RO Type"],
                                                 ["R1", "01/01/2024", "KA01AB1234", "PDI"]]}])  # fmt: skip
    assert "service_type" not in plain.extraction["service_visits"][0]


def test_t10_mapped_value_wins_over_the_classifier() -> None:
    from agent_hub.workflows.library.vehicle_service_history.assemble import assemble
    from unit.workflows.test_vehicle_service_history_assemble import doc

    visits = [
        {"repair_order_number": "R1", "service_date": "2024-01-01", "service_type": "Other", "lines": []},
        {"repair_order_number": "R2", "service_date": "2024-02-01", "lines": []},
    ]
    extraction = {"service_visits": visits}
    labels = {"service_visits": [{"visit_index": i, "service_type": "Major Repair"} for i in (0, 1)]}
    history = assemble([doc("a.xlsx")], [extraction], [labels], today=date(2026, 1, 1))
    assert [v.service_type for v in history.service_visits] == ["Other", "Major Repair"]


@pytest.mark.parametrize(
    ("name", "fuel"),
    [
        ("Audi Q3 quattro 35 TDI", "DIESEL"),
        ("Creta 1.5 CRDi SX", "DIESEL"),
        ("BMW 320d Luxury", "DIESEL"),
        ("Octavia 1.4 TSI", "PETROL"),
        ("City i-VTEC", "PETROL"),
        ("Nexon EV Max", "BEV"),
        ("Q8 e-tron", "BEV"),
        ("Ertiga CNG", "CNG"),
        ("Camry Hybrid", "HYBRID"),
        ("XC90 PHEV", "PHEV"),
        ("Q3", None),
    ],
)
def test_t11_fuel_from_the_model_name(name: str, fuel: str | None) -> None:
    from agent_hub.workflows.library.vehicle_service_history.table import fuel_of

    assert fuel_of(name) == fuel


def test_t11_make_from_column_profile_or_vin() -> None:
    def read(rows: list[list[str]], brand: str | None = None) -> tuple[Any, dict[str, Any]]:
        reading = read_sheets([{"name": "Sheet1", "rows": [AUDI_HEADER, *rows]}], brand=brand)
        return reading.extraction["vehicle"], reading.vehicle_read

    # The VIN agrees with the Audi format: the VIN's name, from both.
    vehicle, how = read(AUDI_ROWS)
    assert (vehicle["make"], how["make_source"], vehicle["fuel_type"], how["fuel_source"]) == (
        "Audi",
        "vin_and_profile",
        "DIESEL",
        "model_name",
    )
    # No VIN: the format's brand.
    no_vin = [_audi(VIN="")]
    vehicle, how = read(no_vin)
    assert (vehicle["make"], how["make_source"], how["profile_brand"]) == ("Audi", "profile", "Audi")
    # The brand given disagrees with the export (hint_matched false): the brand is not used, the VIN is.
    vehicle, how = read(AUDI_ROWS, brand="Maruti")
    assert (vehicle["make"], how["make_source"], how["profile_brand"]) == ("Audi", "vin", None)
    # Brand given and format agree, the VIN names another make of the group: the VIN's make (R12).
    skoda = [_audi(VIN="TMBJJ7NE0L0000001")]
    reading = read_sheets([{"name": "Sheet1", "rows": [AUDI_HEADER, *skoda]}], brand="Audi")
    assert (reading.extraction["vehicle"]["make"], reading.vehicle_read["make_source"]) == ("Skoda", "vin")
    assert any("The export format is Audi's; the VIN's make was kept." in n for n in reading.notes)


async def test_t10_t11_events() -> None:
    audi_csv = "\n".join(",".join(f'"{c}"' for c in row) for row in [AUDI_HEADER, *AUDI_ROWS]).encode()
    files = _Files({"fil_audi": ("Audi.csv", audi_csv)})
    ctx = ToolExecContext(tenant_id="t1", user_id="u1", tool_call_id="tcl_1", files=files)
    table = await read_table(ReadTableArgs(file_id="fil_audi", kind="csv"), ctx)
    assert table.visit_reads[0].values_mapped == {"service_type": len(AUDI_ROWS)}
    details = ctx.audit_details
    assert details["values_mapped"] == {"csv": {"service_type": len(AUDI_ROWS)}}
    assert details["values_left"] == 0 and details["values_unmapped"] == {}
    assert (details["vehicle_make_source"], details["vehicle_fuel_source"]) == (
        "vin_and_profile",
        "model_name",
    )
    assert details["vehicle_make_conflict"] is None


def test_a_repeated_group_is_read_once() -> None:
    visits = [{"service_date": "2024-01-01", "lines": [{"line_type": "part"}] * 3}]
    planned = batching.plan([(0, "a.pdf", {"service_visits": visits})])
    group = {"component": "Fuel Filter", "action": "Replaced", "lines": [1, 1]}
    answer = {
        "service_visits": [{"visit_index": 0, "key_work": ["filter", "filter"], "components": [group] * 102}]
    }
    [row] = labels_for(planned, [answer])[0]["service_visits"]
    assert [(line["line_index"], line["component"]) for line in row["lines"]] == [(1, "Fuel Filter")]
    assert row["key_work"] == ["filter"]


def test_a_second_table_under_the_visits_is_not_read_as_visits() -> None:
    """Ford: a parts list with its own header (no RO column) printed under the RO list. Made-up values."""
    rows = [
        ["Dealer Name", "Repair Order", "Repair Order Date", "Odometer Reading", "Invoice Amount"],
        ["Dealer A", "RO1000001", "2024-05-28", "8631", "0"],
        ["Dealer A", "RO1000002", "2024-01-30", "8029", "0"],
        ["", "", "", "", ""],
        ["Part Number", "Part Name", "UOM", "Contract Type", "Qty", "Rate", "Amount"],
        ["P-100", "BOLT", "Numbers", "Mechanical", "4", "0", "0"],
    ]
    reading = read_sheets([{"name": "Sheet1", "rows": rows}])
    visits = (reading.extraction or {})["service_visits"]
    assert [v["repair_order_number"] for v in visits] == ["RO1000001", "RO1000002"]


def test_a_lines_sub_header_under_each_visit_does_not_cut_off_the_visits_after_it() -> None:
    """Each visit followed by its own lines header (no RO column): every visit is still read. Made up."""
    rows = [
        ["Repair Order", "Repair Order Date", "Odometer Reading", "Invoice Amount"],
        ["RO1000001", "2024-01-30", "8029", "100"],
        ["Part Number", "Part Name", "Qty", "Amount"],
        ["P-100", "BOLT", "4", "40"],
        ["RO1000002", "2024-05-28", "8631", "200"],
        ["Part Number", "Part Name", "Qty", "Amount"],
        ["P-200", "FILTER", "1", "200"],
    ]
    visits = (read_sheets([{"name": "Sheet1", "rows": rows}]).extraction or {})["service_visits"]
    # Not cut off at the first sub-header. (This layout's lines are not read as lines yet.)
    assert {"RO1000001", "RO1000002"} <= {v.get("repair_order_number") for v in visits}


def test_b6_a_sheet_of_visit_blocks_is_read_block_by_block() -> None:
    def visit(ro: str, day: str, km: str, parts: list[list[str]], labour: list[list[str]]) -> list[list[str]]:
        return [
            ["Visit Details"], ["Repair Order Number", ro], ["Repair Order Date", day], ["Mileage", km],
            ["Service Recommendations", "count : 1"], ["1", "1ST FREE SERVICE"],
            ["Parts Details", f"count : {len(parts)}"], ["Index", "Part Number", "Description", "Qty"],
            ["1", "Part Number", "Part Description", "Quantity"], *parts,
            ["Labour Details", f"count : {len(labour)}"], ["Index", "Description", "Qty"], *labour,
        ]  # fmt: skip

    rows = [
        ["Vehicle Details"], ["VIN", "MZBFF811VNN174584"], ["Registration Number", "UP14FC0842"],
        *visit("R202208727", "2022-07-08 09:41:04", "518", [], [["1", "FREE SERVICE", "1"]]),
        *visit("R202207459", "26-Nov-2022", "5402", [["1", "28113C7000", "FILTER-AIR CLEANER", "1.00"]],
               [["1", "Washing", "1"], ["2", "ROAD TEST", "1"]]),
    ]  # fmt: skip
    reading = read_sheets([{"name": "Service Reports", "rows": rows}])
    assert reading.extraction is not None and reading.visit_reads[0]["layout"] == "blocks"
    vehicle = reading.extraction["vehicle"]
    assert (vehicle["vin"], vehicle["registration_number"], vehicle["make"]) == (
        "MZBFF811VNN174584",
        "UP14FC0842",
        "Kia",
    )
    first, second = reading.extraction["service_visits"]
    assert (first["repair_order_number"], first["odometer_reading"], first["lines"]) == (
        "R202208727",
        "518",
        [{"line_type": "labour", "operation_code": None, "operation_description": "FREE SERVICE"}],
    )
    assert second["lines"][0] == {
        "line_type": "part",
        "part_number": "28113C7000",
        "part_description": "FILTER-AIR CLEANER",
        "part_quantity": 1.0,
    }
    assert [line["operation_description"] for line in second["lines"][1:]] == ["Washing", "ROAD TEST"]


def test_f1_broken_header_words_and_a_code_before_the_description() -> None:
    assert role_of("Descripti on") == role_of("Description") and role_of("Technicia n Name") is None
    header = ["RO Num", "Created On", "Mileage", "Descripti on", "P/L", "Qty", "P/L Amount"]
    rows = [
        header,
        ["SW1", "15.12.2025", "29401", "C00067850 -BLADE-RR WPR", "P", "1", "969.99"],
        ["SW1", "15.12.2025", "29401", "SBLT0120- Sublet MISC", "L", "1", "604.16"],
        ["SW1", "15.12.2025", "29401", "GLOST4PM4 5-Paid Service/4 5000 KM Diesel", "L", "1", "4661"],
    ]
    reading = read_sheets([{"name": "Sheet1", "rows": rows}])
    assert reading.extraction is not None
    lines = reading.extraction["service_visits"][0]["lines"]
    assert [(line.get("part_number") or line.get("operation_code"),
             line.get("part_description") or line.get("operation_description")) for line in lines] == [
        ("C00067850", "BLADE-RR WPR"),
        ("SBLT0120", "Sublet MISC"),
        (None, "GLOST4PM4 5-Paid Service/4 5000 KM Diesel"),  # a wrapped code, no dash after it
    ]  # fmt: skip
